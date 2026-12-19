#!/usr/bin/env python3
"""P1 自检：只读聚类索引的层次、主题、契约合规与禁止项。"""
from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import info_cluster_contract as C  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("  FAIL", name)


p = ROOT / "data" / "registry" / "info_cluster_index.json"
ok(p.exists(), "P1 索引已生成")
doc = json.loads(p.read_text(encoding="utf-8"))
entries = doc.get("entries", [])
ok(len(entries) > 30000, f"索引条目数 {len(entries)} > 30000")
ok(doc["summary"]["invalid"] == 0, "无契约校验失败条目")
ok(set(doc["summary"]["by_topic"]) == set(C.CODE_BY_TOPIC),
   "五个主题都有条目")
ok(set(doc["summary"]["by_tier"]) <= set(C.TIERS), "层次只有 A/B/C")
ok(doc["summary"]["by_tier"].get("B", 0) > 0 and doc["summary"]["by_tier"].get("C", 0) > 0,
   "B/C 层都有条目（不是只有权威层）")

bad = []
for e in entries:
    errs = C.validate_record(e)
    if errs:
        bad.append((e.get("cluster_key"), errs[:2]))
ok(not bad, f"每条索引都过契约校验（失败 {len(bad)}）")
ok(all(not e["engine_eligible"] or
       (e["source_tier"] == "A" and e["display_state"] == "authoritative")
       for e in entries), "只有 A+authoritative 可进引擎")
ok(all(not e["engine_eligible"] for e in entries if e["source_tier"] == "B"),
   "B 层全部 engine_eligible=false")
ok(all(bool(e["note"].strip()) for e in entries), "每条都有口径说明")
ok(all(e["display_state"] == "unknown" for e in entries
       if e["source_tier"] == "C"), "C 层统一 unknown（我们不知道）")

rep = [e for e in entries if "ref_school_reputation" in e["cluster_key"]]
ok(rep and all(e["source_tier"] == "B" for e in rep),
   f"D 级社会评价全部落 B 层（{len(rep)} 条）")
dual = [e for e in entries if "ref_dual_high_plan" in e["cluster_key"]]
ok(dual and all("建设身份" in e["note"] or "不是排名" in e["note"] for e in dual),
   "双高计划标注为建设身份而非排名")
emp = [e for e in entries if e["topic"] == "employment_salary"]
ok(emp and any(e["source_tier"] == "C" for e in emp),
   "就业主题含隔离/待核实的 C 层条目")
heat = [e for e in entries if e["topic"] == "major_heat"]
ok(heat and all("代理" in e["note"] or "热度" in e["note"] for e in heat),
   "专业热度全部标注为代理指标")

src = (ROOT / "tools" / "info_cluster_build.py").read_text(encoding="utf-8")
ok("mode=ro" in src and "INSERT INTO" not in src and "UPDATE " not in src,
   "P1 构建脚本只读，不写业务表")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
