#!/usr/bin/env python3
"""用 EduCN（按学校标识码）补官网线索，逐条回源自证后写库。

EduCN 是第三方整理的数据集，**只作候选源**：
  - 用教育部 10 位学校标识码精确挂接，不按名称模糊匹配；
  - 候选 URL 必须回校方首页，title/meta 命中本校名才算 verified；
  - 本机代理连不上但域名与既有章程自报一致时，保留候选不覆盖；
  - 不碰 provisional/manual 的 SX 行（没有官方标识码）。

用法：python -m etl.school_website_educn [--dry-run|--apply] [--pool 12]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import sqlite3
import sys
import urllib.parse
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from school_website_reverify import core_name, norm_name, verify  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
REG = ROOT / "data" / "registry" / "educn_websites.json"
REPORT = ROOT / "data" / "registry" / "school_website_educn.json"


def variants(url: str) -> list[str]:
    p = urllib.parse.urlparse(url)
    host = (p.hostname or "").lower()
    out = []
    for h in (("www." + host[4:] if host.startswith("www.") else "www." + host), host):
        u = f"https://{h}/"
        if u not in out:
            out.append(u)
    return out


def work(s: dict) -> dict:
    names = {s["name"], s.get("short_name") or "", s.get("name_raw") or ""}
    names = {n for n in names if n}
    cores = {core_name(n) for n in names if len(n) >= 4}
    tried = []
    for url in variants(s["candidate"]):
        r = verify(url, names, cores)
        tried.append({"url": url, "ok": r.get("ok", False),
                      "reason": r.get("reason", ""), "title": r.get("title", "")})
        if r.get("ok"):
            return dict(s, ok=True, url=url, tried=tried)
    return dict(s, ok=False, tried=tried[:4])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--pool", type=int, default=10)
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")
    idx = {}
    for r in json.loads(REG.read_text(encoding="utf-8"))["rows"]:
        u = r.get("学校官网")
        if u and u != "-" and r.get("学校标识码"):
            idx[r["学校标识码"]] = u
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = []
    for r in con.execute("""SELECT school_id,moe_code,name,short_name,name_raw
                              FROM core_school WHERE moe_code IS NOT NULL
                                AND (website IS NULL OR website='')"""):
        d = dict(r)
        if d["moe_code"] in idx:
            d["candidate"] = idx[d["moe_code"]]
            rows.append(d)
    con.close()
    print("按标识码命中", len(rows), "校", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.pool) as ex:
        results = list(ex.map(work, rows))
    ok = [r for r in results if r["ok"]]
    print("自证通过", len(ok), "校", flush=True)
    for r in ok[:10]:
        print("  ✓", r["school_id"], r["name"], r["url"])
    REPORT.write_text(json.dumps({
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "policy": "EduCN 第三方候选 + 学校标识码精确挂接 + 首页校名自证",
        "total": len(results), "verified": len(ok), "rows": results},
        ensure_ascii=False, indent=2), encoding="utf-8")
    if not args.apply:
        return 0
    con = sqlite3.connect(DB)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    n = 0
    for r in ok:
        n += con.execute(
            """UPDATE core_school SET website=?,website_source=?,website_verify='verified',
                      website_checked_at=?
                 WHERE school_id=? AND (website IS NULL OR website='')""",
            (r["url"], f"educn:{r['moe_code']}|selfverified", now, r["school_id"])).rowcount
    con.commit()
    con.close()
    print("写库:", n)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
