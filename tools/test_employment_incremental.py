#!/usr/bin/env python3
"""P1b 自检：增量发现只读、候选权威、阻断分类诚实。"""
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


p = ROOT / "data" / "employment" / "incremental_discovery_20261217.json"
ok(p.exists(), "P1b 台账已生成")
d = json.loads(p.read_text(encoding="utf-8"))
cands = d["candidates"]
ledger = d["blocked_ledger"]
s = d["summary"]
ok(s["new_candidates"] == len(cands) and len(cands) > 0, "候选计数一致且非空")
ok(s["candidate_schools"] == len({c["school"] for c in cands}), "候选校数一致")
ok(s["blocked_rows"] == len(ledger) and len(ledger) > 0, "阻断台账计数一致")

ok(all(isinstance(c["grad_year"], int) and c["grad_year"] >= 2021 for c in cands),
   "候选届次合法")
ok(all(B.looks_like_report(c["title"]) for c in cands),
   "候选标题都是报告，不是通知/招聘会")


def host(u: str) -> str:
    return (urllib.parse.urlparse(u).hostname or "").lower()


ok(all(host(c["url"]).endswith(".edu.cn") or
       any(host(c["url"]) == x or host(c["url"]).endswith("." + x)
           for x in ("wzvtc.cn", "zjyxxy.com.cn", "guangshaxy.com"))
       for c in cands), "候选全部来自校方域名")
ok(not any(k in c["url"] for c in cands for k in
           ("huaue.com", "eol.cn", "mp.weixin.qq.com", "baijiahao")),
   "第三方转载/官微不作权威原件")

status = json.loads((ROOT / "data" / "employment" /
                     "employment_report_status.json").read_text(encoding="utf-8"))
known = {B.norm(s2.get(k)) for s2 in status
         for k in ("official_url", "pdf_url", "index_url") if s2.get(k)}
idx = json.loads((ROOT / "data" / "employment" /
                  "employment_report_index.json").read_text(encoding="utf-8"))
known |= {B.norm(r.get("url")) for r in idx if r.get("url")}
ok(not any(B.norm(c["url"]) in known for c in cands), "候选不含已入队/已索引 URL")

ok(set(s["channel_coverage"]) == {
    "ncss_topic", "zjzs", "school_site", "school_wechat",
    "quality_report", "manual_supplement"}, "六条渠道都有覆盖统计")
ok(all("取不到" in r["category"] or "解析不出" in r["category"]
       or "人工" in r["category"] for r in ledger),
   "阻断记录按取不到/解析不出/人工分类，无凭空推断")
ok(all(r["school"] and r["grad_year"] and r["evidence"] for r in ledger),
   "阻断台账逐条有学校/届次/证据")

src = (ROOT / "tools" / "employment_incremental_discover.py").read_text(encoding="utf-8")
ok("employment_report_status.json" in src and ".write_text" in src and
   "STATUS.write_text" not in src and "CANDIDATES.write_text" not in src,
   "P1b 只写自己的台账，不回写 status/candidates")
ok("INSERT INTO" not in src and "UPDATE " not in src, "P1b 不写数据库")
ok("huaue.com" in src and "THIRD_PARTY" in src, "显式排除第三方来源")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
