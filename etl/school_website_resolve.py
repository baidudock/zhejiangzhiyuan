#!/usr/bin/env python3
"""G-WEB 最终收口：逐个招生院校给出「官网 / 明确无公开官网 / 待查」结论。

与 `school_website_nonedu.py`（只收可通过首页自证的域）不同，本脚本处理三类
前序未覆盖的硬骨头：
  1) 章程写了官网但首页被本机代理 403/502/超时挡住 —— 记 selfreported，
     `website_verify='unverified'`，不冒充已自证；
  2) 章程里的网址被空格/换行拆坏（「www.jzlg.e du.cn」）—— 只在标签同句、
     且规范化后是合法域名时接受；
  3) 校区/分校行 —— 只继承已挂接母体的官网，独立学院一律不继承。

用法：
  python -m etl.school_website_resolve --dry-run [--only-2026]
  python -m etl.school_website_resolve --apply [--only-2026]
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
from school_website_nonedu import parent_cores, variants  # noqa: E402
from school_website_reverify import (  # noqa: E402
    core_name, decode_body, norm_name, verify,
)

DB = ROOT / "data" / "gaokao.db"
REPORT = ROOT / "data" / "registry" / "school_website_resolve.json"

# 先去标签再抽 URL：章程里「网址：h<a href=...>ttp://...」被空格拆开会失效
TAG_RE = re.compile(r"<[^>]+>")
DOMAIN_RE = re.compile(
    r"(?:https?\s*:\s*/\s*/)?(?:www\s*\.\s*)?"
    r"[a-z0-9][a-z0-9\-]*(?:\s*\.\s*[a-z0-9\-]+)+"
    r"(?:\s*/\s*[^\s'\"<>）)]*)?", re.I)
MAIN_LABEL = re.compile(
    r"(学校网址|学院网址|院校网址|学校官网|学院官网|官方网站|官\s*网|网\s*址|网站|主页|网址及联系)", re.I)
# ★ 只能按「域名的子域前缀」判招生/就业子站，不能按上下文里出现「招生」二字判：
#   章程常写「招生网站：www.school.com」，这是学校自有主域，不是招生子系统。
SUB_HOST = re.compile(
    r"^(?:zs|zsb|zhaosheng|zhaoshengban|join|admit|admission|yzfwpt|zsw?|csjyc|zjc|jy|jiuye|job|career|employment|jyb|zyxy)\.",
    re.I)
# 仅当标签是明确的「招生网址/招生网/就业网」且域名不是根域时才算子站。
SUB_LABEL_STRICT = re.compile(r"(招生网址|招生网站|招生网|就业网|研究生院|继续教育网)", re.I)
BAD = ("dxsbb", "chsi", "moe.gov", "gov.cn", "baidu", "qq.com", "weixin",
       "weibo", "163.com", "126.com", "sina", "alipay", "jd.com", "taobao",
       "cnki", "sohu", "xinhua", "people.com", "360", "bing", "google",
       "zhaokao.net")


def normalize_domain(raw: str) -> str | None:
    """去掉域名内空白、协议空白；只收合法 host。"""
    u = re.sub(r"\s+", "", raw).strip().rstrip(".;，,；;）)")
    u = re.sub(r"^https?:/{2}", "", u, flags=re.I)
    u = re.sub(r"^www\.", "", u, flags=re.I)
    host = urllib.parse.urlparse("//" + u).hostname or ""
    host = host.lower().rstrip(".")
    if not host or any(x in host for x in BAD):
        return None
    if not re.fullmatch(r"[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9\-]+)+", host):
        return None
    parts = host.split(".")
    if len(parts) < 2 or not re.fullmatch(r"[a-z]{2,6}", parts[-1]):
        return None
    return host


def candidates(text: str) -> list[dict]:
    joined = TAG_RE.sub("", text or "").replace("&nbsp;", " ").replace("\xa0", " ")
    out: dict[str, dict] = {}
    for m in DOMAIN_RE.finditer(joined):
        host = normalize_domain(m.group(0))
        if not host:
            continue
        ctx = joined[max(0, m.start() - 55):m.end() + 12]
        if not MAIN_LABEL.search(ctx):
            continue
        parts = host.split(".")
        root = ".".join(parts[-3:] if parts[-2] in ("com", "net", "org", "edu", "gov") else parts[-2:])
        # 三级以上且前缀是招生/就业语义 → 子站；其余（含 zs.school.com 的根 school.com）按主域处理
        is_sub = bool(SUB_HOST.match(host)) or (
            host != root and bool(SUB_LABEL_STRICT.search(ctx)))
        rec = out.setdefault(root, {"sub": True, "ctx": ctx, "hosts": set()})
        rec["hosts"].add(host)
        if not is_sub:
            rec["sub"] = False
            rec["ctx"] = ctx
    rows = [dict(host=h, **{k: v for k, v in v.items() if k != "hosts"},
                 hosts=sorted(v["hosts"]))
            for h, v in sorted(out.items(),
                               key=lambda kv: (kv[1]["sub"], len(kv[0]), kv[0]))]
    return rows


def work(s: dict) -> dict:
    fp = Path(s["local_path"])
    if not fp.is_absolute():
        fp = ROOT / fp
    if not fp.exists():
        return dict(s, decision="unresolved", reason="章程本地文件缺失")
    cands = candidates(decode_body(fp.read_bytes()))
    if not cands:
        return dict(s, decision="unresolved", reason="章程正文无带标签的网址")
    tried = []
    for c in cands:
        for url in variants(c["host"]):
            r = verify(url, set(s["names"]), set(s["cores"]),
                       branch_guard=set(s["branch_guard"]))
            tried.append({"url": url, "ok": r.get("ok", False),
                          "reason": r.get("reason", ""), "title": r.get("title", "")})
            if r.get("ok"):
                return dict(s, decision="verified", url=url,
                            source=f"charter:{s['charter_id']}|selfverified",
                            reason="首页命中校名", candidates=cands[:5], tried=tried)
    main = [c for c in cands if not c["sub"]]
    if main:
        c = main[0]
        return dict(s, decision="selfreported", url=f"https://www.{c['host']}/",
                    source=f"charter:{s['charter_id']}|selfreported-unverified",
                    reason="章程同句自报官网；本机代理无法回源自证，不冒充 verified",
                    candidates=main[:5], tried=tried[:6])
    return dict(s, decision="unresolved", reason="仅找到招生/就业等子站，非学校主页",
                candidates=cands[:5], tried=tried[:6])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only-2026", action="store_true")
    ap.add_argument("--pool", type=int, default=12)
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    q = """SELECT s.school_id,s.name,s.short_name,s.name_raw,s.match_status,
                  ch.local_path,ch.charter_id,ch.year
             FROM core_school s JOIN school_charter ch ON ch.school_id=s.school_id
            WHERE (s.website IS NULL OR s.website='') AND ch.local_path IS NOT NULL
              AND ch.year=(SELECT MAX(year) FROM school_charter WHERE school_id=s.school_id)"""
    if args.only_2026:
        q += " AND EXISTS (SELECT 1 FROM core_program p WHERE p.school_id=s.school_id AND p.year=2026)"
    rows = [dict(r) for r in con.execute(q)]
    for s in rows:
        names = {v for k in ("name", "short_name", "name_raw") if (v := (s.get(k) or "").strip())}
        s["names"], s["cores"] = names, {core_name(n) for n in names if len(n) >= 4}
        s["branch_guard"] = parent_cores(con, s["name"])
    con.close()
    print("待查", len(rows), flush=True)
    if not rows:
        return 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.pool) as ex:
        results = list(ex.map(work, rows))
    from collections import Counter
    print("判定:", Counter(r["decision"] for r in results), flush=True)
    for r in results:
        r["names"] = sorted(r["names"])
        r["cores"] = sorted(r["cores"])
        r["branch_guard"] = sorted(r["branch_guard"])
    payload = {"generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
               "policy": "主页标签同句 + 回源自证；失败只记 selfreported/unresolved，绝不升 verified",
               "rows": results}
    REPORT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print("报告:", REPORT.relative_to(ROOT))
    if not args.apply:
        return 0
    con = sqlite3.connect(DB)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    n = 0
    for r in results:
        if r["decision"] in ("verified", "selfreported"):
            n += con.execute(
                """UPDATE core_school SET website=?,website_source=?,website_verify=?,
                          website_checked_at=?
                     WHERE school_id=? AND (website IS NULL OR website='')""",
                (r["url"], r["source"],
                 "verified" if r["decision"] == "verified" else "unverified",
                 now, r["school_id"])).rowcount
    con.commit()
    con.close()
    print("写库:", n)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
