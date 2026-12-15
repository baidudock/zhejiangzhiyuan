#!/usr/bin/env python3
"""G-WEB 补漏（第二类）：章程正文里自报的非 edu.cn 校方官网。

背景（2026-12-14）：
  `school_website_collect.py` 的 `EDU_RE` 只认 `*.edu.cn`，而民办本科/高职
  大量使用自建域（www.csuedu.com / www.gengdan.cn / www.hju.net.cn …）。
  2026 在浙招生 353 所无官网的学校里，305 所章程正文明确写了自己的网址，
  但被这条正则整批丢掉 —— 不是取不到，是采集器看不见。

纪律：
  1. 线索只来自本校招生章程正文（A 级文件），第三方站只负责定位原文；
  2. 网址必须与「网址/官网/学校网站/学院网址」等标签同句，且排除第三方
     平台（dxsbb/chsi/baidu/qq/…）与教务/邮箱子系统；
  3. 每条候选都要回源自证：首页 title/meta 命中本校名或去后缀核心名，
     独立学院只命中母体名一律拒收；
  4. 只填 website 为空的行，不覆盖既有的 edu.cn 官网；
  5. `website_source` 记 `charter:<id>|nonedu-selfverified`，可回溯。

用法：
  python -m etl.school_website_nonedu --dry-run
  python -m etl.school_website_nonedu --apply --pool 12
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import sqlite3
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from school_website_reverify import (  # noqa: E402
    core_name, decode_body, is_branch_of, norm_name, verify, www_variant,
)

DB = ROOT / "data" / "gaokao.db"
REPORT = ROOT / "data" / "registry" / "school_website_nonedu.json"

URL_RE = re.compile(
    r"(?:https?://|www\.)[A-Za-z0-9][A-Za-z0-9\-.]*"
    r"\.(?:com\.cn|net\.cn|org\.cn|edu\.cn|gov\.cn|ac\.cn|com|net|org|cn|edu)(?:/[^\s'\"<>）)]*)?",
    re.I)
LABEL_RE = re.compile(
    r"(?:学校|学院|本校|我校|官方|官\s*网|网\s*址|网站|主页|校园网)", re.I)
TAG_RE = re.compile(r"<[^>]*>")

# 第三方平台/公共桶：章程里出现不代表这是学校官网
THIRD_PARTY = (
    "dxsbb", "chsi", "moe.gov", "gov.cn", "edu.cn/516", "baidu", "qq.com",
    "weixin", "weibo", "163.com", "126.com", "sina", "alipay", "jd.com",
    "taobao", "cnki", "sohu", "xinhua", "people.com", "360.cn", "bing.com",
    "google.", "zhaokao.net", "gaokao.", "gov.cn", "moe.gov.cn",
)
ADMISSION_RE = re.compile(r"(^|[.\-])(zs|zsb|zhaosheng|admission|join|admit)([.\-]|$)", re.I)
WWW_RE = re.compile(r"^www\.", re.I)


def clean_host(raw: str) -> tuple[str, str] | None:
    """从 URL 片段取 (host, path)；返回 None 表示非校方候选。"""
    u = raw.strip().rstrip(".;，,；;）)")
    if u.lower().startswith("www."):
        u = "http://" + u
    elif not u.lower().startswith("http"):
        u = "http://" + u
    p = urllib.parse.urlparse(u)
    host = (p.hostname or "").lower()
    if not host or host.endswith(".gov.cn"):
        return None
    if any(x in host for x in THIRD_PARTY):
        return None
    if not re.fullmatch(r"[a-z0-9][a-z0-9\-.]*\.[a-z]{2,6}(\.cn)?", host):
        return None
    return host, p.path or "/"


def candidates_from_charter(text: str) -> dict[str, dict]:
    """标签同句（前后 45 字）筛选，按校方主页优先排序。"""
    plain = TAG_RE.sub(" ", text or "").replace("&nbsp;", " ").replace("\xa0", " ")
    out: dict[str, dict] = {}
    for m in URL_RE.finditer(plain):
        ctx = plain[max(0, m.start() - 45):m.end() + 15]
        if not LABEL_RE.search(ctx):
            continue
        got = clean_host(m.group(0))
        if not got:
            continue
        host, path = got
        adm = bool(ADMISSION_RE.search(host))
        rec = out.setdefault(host, {"admission": adm, "path": path})
        if not adm:
            rec["admission"] = False
    # 主页优先；同样条件下短域优先（去掉 www 后比较）
    return dict(sorted(out.items(),
                       key=lambda kv: (kv[1]["admission"],
                                       len(re.sub(r"^www\.", "", kv[0])), kv[0])))


def variants(host: str) -> list[str]:
    """代理对裸域 CONNECT 常报 502，www 前缀优先；同时试根域。"""
    bare = re.sub(r"^www\.", "", host)
    out: list[str] = []
    for h in ("www." + bare, bare, host):
        h = h.lower()
        if h not in out:
            out.append(h)
    return [f"https://{h}/" for h in out]


def parent_cores(con: sqlite3.Connection, name: str) -> set[str]:
    """当前校名若以另一所学校的去后缀核心名开头，视为潜在母体。"""
    n = norm_name(name)
    out: set[str] = set()
    for (other,) in con.execute("SELECT name FROM core_school WHERE name<>?", (name,)):
        c = norm_name(core_name(other))
        if len(c) >= 4 and is_branch_of(n, c):
            out.add(c)
    return out


def work(s: dict) -> dict:
    fp = Path(s["local_path"])
    if not fp.is_absolute():
        fp = ROOT / fp
    if not fp.exists():
        return dict(s, ok=False, reason="章程本地文件缺失")
    text = decode_body(fp.read_bytes())
    cands = candidates_from_charter(text)
    if not cands:
        return dict(s, ok=False, reason="章程正文无合规官网候选")
    tried: list[dict] = []
    for host, meta in cands.items():
        for url in variants(host):
            r = verify(url, set(s["names"]), set(s["cores"]),
                       branch_guard=set(s["branch_guard"]))
            tried.append({"url": url, "ok": r.get("ok", False),
                          "reason": r.get("reason", ""), "title": r.get("title", "")})
            if r.get("ok"):
                return dict(s, ok=True, url=url, host=host,
                            admission=meta["admission"], tried=tried)
    return dict(s, ok=False, reason="候选均未通过回源自证", tried=tried[:6])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--pool", type=int, default=10)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only-2026", action="store_true")
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    sql = """SELECT s.school_id,s.name,s.short_name,s.name_raw,ch.local_path,ch.charter_id,ch.year
               FROM core_school s JOIN school_charter ch ON ch.school_id=s.school_id
              WHERE (s.website IS NULL OR s.website='') AND ch.local_path IS NOT NULL
                AND ch.year=(SELECT MAX(year) FROM school_charter WHERE school_id=s.school_id)"""
    if args.only_2026:
        sql += """ AND EXISTS (SELECT 1 FROM core_program p
                   WHERE p.school_id=s.school_id AND p.year=2026)"""
    sql += " ORDER BY s.school_id"
    rows = [dict(r) for r in con.execute(sql)]
    if args.limit:
        rows = rows[:args.limit]
    for s in rows:
        names = {v for k in ("name", "short_name", "name_raw") if (v := (s.get(k) or "").strip())}
        s["names"] = names
        s["cores"] = {core_name(n) for n in names if len(n) >= 4}
        s["branch_guard"] = parent_cores(con, s["name"])
    con.close()
    print(f"待查 {len(rows)} 校（章程线索 + 回源自证）", flush=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.pool) as ex:
        results = list(ex.map(work, rows))
    ok = [r for r in results if r["ok"]]
    print(f"自证通过 {len(ok)} 校；未通过 {len(results)-len(ok)} 校", flush=True)
    for r in ok[:12]:
        print("  ✓", r["school_id"], r["name"], r["url"], "|", r["tried"][-1]["title"])

    for r in results:  # set 不可 JSON 化；报告只留可复核的候选列表
        r["names"] = sorted(r["names"])
        r["cores"] = sorted(r["cores"])
        r["branch_guard"] = sorted(r["branch_guard"])
    payload = {"generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
               "policy": "章程自报非 edu.cn 域 + 首页 title/meta 命中校名；母体域拒收",
               "total": len(results), "verified": len(ok), "rows": results}
    REPORT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("报告:", REPORT.relative_to(ROOT))

    if not args.apply:
        print("dry-run，未写库")
        return 0
    con = sqlite3.connect(DB)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    n = 0
    for r in ok:
        cur = con.execute(
            """UPDATE core_school SET website=?,website_source=?,website_verify='verified',
                      website_checked_at=?
                 WHERE school_id=? AND (website IS NULL OR website='')""",
            (r["url"], f"charter:{r['charter_id']}|nonedu-selfverified", now, r["school_id"]))
        n += cur.rowcount
    con.commit()
    con.close()
    print("写库:", n)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
