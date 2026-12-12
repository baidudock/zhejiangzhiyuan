#!/usr/bin/env python3
"""G-WEB 补漏：给「章程正文里没有自报官网域名」的院校补 homepage。

背景（2026-12-12）：
  章程线索覆盖在浙本科 1009/1117；剩下 108 校分两类：
    1) SX 临时 ID（校区/医学部/教学点）：应**继承母体官网**，不能自己乱认域名。
       例：北京大学医学部 → www.pku.edu.cn（官方同域），而不是独立域名。
    2) 正式 ID 的独立设置院校（多为新建/民办/独立学院/军队院校/港澳高校）：
       章程正文没写网址，只能另找线索。

策略（严守 A 级口径）：
  - SX 继承：父校名去括号 → 精确匹配 core_school.name → 父校必须 verified。
    落 website_source='inherit:<父校ID>'，verify 保持父校状态（不升级为独立自证）。
  - 独立院校：从 WebSearch 结果页里提候选域名（**只作发现，不作依据**），
    只接受 *.edu.cn 或 authority_sources 已登记的校方自有域；然后回源
    title/meta 命中校名才算 verified，否则留 unverified 候选。
  - 军队院校（SX9xxxx）、港澳高校（SX00128+）：一律不猜域名，如实留空。

用法：
  python etl/school_website_gapfill.py --dry-run
  python etl/school_website_gapfill.py --apply --from-report
  python etl/school_website_gapfill.py --discover --apply   # 联网搜候选后直接核验写库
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
DB = ROOT / "data" / "gaokao.db"
REPORT = ROOT / "data" / "registry" / "school_website_gapfill.json"

from school_website_reverify import (  # noqa: E402
    norm_name, core_name, verify, www_variant,
)

# 允许的非 edu.cn 校方自有域（与 AUTH-SCHOOL-ALT-001 同口径）
ALT_DOMAINS = ("wzvtc.cn", "zjyxxy.com.cn", "guangshaxy.com")


def domain_ok(host: str) -> bool:
    h = (host or "").lower()
    return h.endswith(".edu.cn") or any(h == d or h.endswith("." + d) for d in ALT_DOMAINS)


def inherit_parents(con: sqlite3.Connection) -> list[dict]:
    """SX 校区/医学部 → 继承母体官网。只认精确父校名，不猜。"""
    rows = con.execute(
        "SELECT school_id,name FROM core_school "
        "WHERE in_zj=1 AND level='本科' AND website IS NULL AND school_id LIKE 'SX%'"
    ).fetchall()
    out = []
    for sid, name in rows:
        base = re.sub(r"[（(][^）)]*[）)]", "", name).strip()
        cands = [base]
        b2 = re.sub(r"(医学部|医学院|分校|校区)$", "", base)
        if b2 and b2 != base:
            cands.append(b2)
        hit = None
        for c in cands:
            hit = con.execute(
                "SELECT school_id,name,website,website_verify FROM core_school "
                "WHERE name=? AND website IS NOT NULL AND website_verify='verified'",
                (c,)).fetchone()
            if hit:
                break
        if hit:
            out.append({"school_id": sid, "school_name": name, "mode": "inherit",
                        "new_url": hit[2], "parent_id": hit[0], "parent_name": hit[1],
                        "ok": True, "reason": f"继承母体官网（{hit[1]}，已自证）"})
        else:
            out.append({"school_id": sid, "school_name": name, "mode": "inherit",
                        "new_url": None, "ok": False,
                        "reason": "未找到已自证的母体校（军队/港澳/合并更名）"})
    return out


HOST_RE = re.compile(r"https?://([a-z0-9\-]+(?:\.[a-z0-9\-]+)+)", re.I)
CITE_RE = re.compile(r"<cite[^>]*>(.*?)</cite>", re.I | re.S)
BLOCK_HOSTS = ("baidu.com", "zhihu.com", "sohu.com", "sina.com", "qq.com",
               "163.com", "cnxiaoyuan.com", "guanwangdaquan.com", "dxsbb.com",
               "gaokao.cn", "chsi.com.cn", "eol.cn", "wikipedia.org", "bing.com",
               "google.com", "jysd.com", "huaue.com", "zizzs.com",
               "gaoxiaoji.com", "chashouye.com", "baike.", "douyin.com")

SEARCH_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def search_web(query: str) -> str:
    """必应搜索结果页（只用于发现候选域名，绝不作权威依据）。"""
    import ssl
    import urllib.request
    ctx = ssl._create_unverified_context()
    url = "https://cn.bing.com/search?q=" + urllib.parse.quote(query)
    req = urllib.request.Request(url, headers={
        "User-Agent": SEARCH_UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    with urllib.request.urlopen(req, timeout=15, context=ctx) as r:
        return r.read(400_000).decode("utf-8", "ignore")


def discover_hosts(con: sqlite3.Connection, limit: int = 0) -> list[dict]:
    """对无官网的正式 ID 院校，联网搜索候选域名（只作发现）。"""
    rows = con.execute(
        "SELECT school_id,name FROM core_school "
        "WHERE in_zj=1 AND level='本科' AND website IS NULL AND school_id NOT LIKE 'SX%'"
    ).fetchall()
    if limit:
        rows = rows[:limit]
    out = []
    for i, (sid, name) in enumerate(rows, 1):
        try:
            text = search_web(f"{name} 官网")
        except Exception as e:  # noqa: BLE001
            out.append({"school_id": sid, "school_name": name, "mode": "discover",
                        "ok": False, "reason": f"搜索失败 {type(e).__name__}", "hosts": []})
            continue
        raw = " ".join(CITE_RE.findall(text))
        hosts = []
        for h in HOST_RE.findall(raw):
            h = h.lower()
            h = h[4:] if h.startswith("www.") else h
            if any(b in h for b in BLOCK_HOSTS):
                continue
            if domain_ok(h) and h not in hosts:
                hosts.append(h)
        out.append({"school_id": sid, "school_name": name, "mode": "discover",
                    "hosts": hosts[:4], "ok": False, "reason": "待核验"})
        if i % 10 == 0:
            print(f"  已搜索 {i}/{len(rows)}")
    return out


def verify_discovered(rows: list[dict], pool: int = 6) -> list[dict]:
    def work(r):
        if not r.get("hosts"):
            r["reason"] = "无可信候选域名"
            return r
        names = {r["school_name"]}
        cores = {core_name(r["school_name"])}
        for h in r["hosts"]:
            v = verify(f"https://www.{h}/", names, cores)
            if v["ok"]:
                r.update(ok=True, new_url=f"https://www.{h}/", **{k: v[k] for k in ("reason", "title")})
                return r
        r["reason"] = "候选域名均未自证"
        return r
    with concurrent.futures.ThreadPoolExecutor(max_workers=pool) as p:
        return list(p.map(work, rows))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--discover", action="store_true", help="联网搜索候选域名（慢）")
    ap.add_argument("--from-report", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    if args.from_report and REPORT.exists():
        rows = json.loads(REPORT.read_text(encoding="utf-8"))["rows"]
        print(f"复用补漏报告: {len(rows)} 校")
    else:
        rows = inherit_parents(con)
        print(f"SX 继承: 成功 {sum(1 for r in rows if r['ok'])}/{len(rows)}")
        if args.discover:
            disc = discover_hosts(con, args.limit)
            print(f"独立院校待搜: {len(disc)} 校，开始核验…")
            rows += verify_discovered(disc)
        con.close()
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text(json.dumps({
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "policy": "SX 只继承已自证母体；独立院校候选域名只作发现，回源命中校名才采信",
            "rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8")

    ok = [r for r in rows if r.get("ok") and r.get("new_url")]
    print(f"可写库: {len(ok)} 校")
    if args.dry_run:
        for r in ok[:20]:
            print(f"   {r['school_name'][:22]:24s} {r['mode']:8s} {r['new_url']}")
        print("dry-run：未写库。")
        return 0

    from schema_guard import emergency_snapshot
    print(f"快照: {emergency_snapshot(DB, label='pre_website_gapfill')}")
    w = sqlite3.connect(DB)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    n = 0
    for r in ok:
        cur = w.execute("SELECT website,website_verify FROM core_school WHERE school_id=?",
                        (r["school_id"],)).fetchone()
        if not cur or cur[0]:
            continue  # 已有值不动
        if r["mode"] == "inherit":
            src, ver = f"inherit:{r['parent_id']}", "verified"
        else:
            src, ver = "websearch-discovered+selfverified", "verified"
        w.execute("UPDATE core_school SET website=?,website_source=?,website_verify=?,"
                  "website_checked_at=? WHERE school_id=?",
                  (r["new_url"], src, ver, now, r["school_id"]))
        n += 1
    w.commit()
    w.close()
    print(f"已写库: {n} 校")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
