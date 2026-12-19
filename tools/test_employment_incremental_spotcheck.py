#!/usr/bin/env python3
"""候选抽检报告自检：只读、失败如实记录、无第三方来源。"""
from __future__ import annotations

import json
import sys
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
import blocked_link_rediscover as B  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("  FAIL", name)


p = ROOT / "data" / "employment" / "incremental_spotcheck_20261217.json"
ok(p.exists(), "抽检报告已生成")
d = json.loads(p.read_text(encoding="utf-8"))
rows = d["rows"]
ok(d["summary"]["sampled"] == len(rows) == 18, "抽样 18 条且计数一致")
ok(sum(d["summary"]["by_verdict"].values()) == len(rows), "判定分类计数闭合")
ok(set(d["summary"]["by_year"]) == {"2024", "2025", "2026"}, "覆盖 2024–2026 三届")
ok(all(r["grad_year"] >= 2024 for r in rows), "抽检只取近年候选")
ok(all(B.looks_like_report(r["title"]) for r in rows), "候选标题都是报告")


def host(u: str) -> str:
    return (urllib.parse.urlparse(u).hostname or "").lower()


ok(all(host(r["url"]).endswith(".edu.cn") or
       any(host(r["url"]) == x or host(r["url"]).endswith("." + x)
           for x in ("wzvtc.cn", "zjyxxy.com.cn", "guangshaxy.com"))
       for r in rows), "抽检候选全部来自校方域名")
ok(not any(k in r["url"] for r in rows for k in
           ("huaue", "eol.cn", "mp.weixin", "baijiahao")), "无第三方转载")
pass_rows = [r for r in rows if r["verdict"].startswith("pass")]
ok(len(pass_rows) >= 10, f"抽检通过 {len(pass_rows)} 条")
ok(all(r["http_status"] == 200 and r["title_ok"] and r["year_ok"]
       for r in pass_rows), "通过条目状态 200 且校名/届次命中")
err_rows = [r for r in rows if r["verdict"] == "fetch_error"]
ok(all(not r["http_status"] and r["error"] for r in err_rows),
   "抓取失败如实记录，不伪造状态")
rev_rows = [r for r in rows if r["verdict"] == "review_title_or_year"]
ok(all(r["http_status"] == 200 and r["year_ok"] and not r["title_ok"]
       for r in rev_rows), "标题未含校名的条目标人工复核，不直接判通过")

src = (ROOT / "tools" / "employment_incremental_spotcheck.py").read_text(encoding="utf-8")
ok("STATUS.write_text" not in src and "CANDIDATES.write_text" not in src and
   "INSERT INTO" not in src and "UPDATE " not in src,
   "抽检脚本不写 status/candidates/指标库")
ok("不绕验证码/WAF/403" in src, "抽检脚本写明不绕行")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
