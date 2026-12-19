#!/usr/bin/env python3
"""P0 自检：信息聚类元数据契约、A/B/C 分层规则、只读表映射。

只读：不写业务库、不改前端；只读取契约 JSON 产物与数据库 PRAGMA。
"""
from __future__ import annotations

import json
import sqlite3
import sys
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


# 1. 主题与层次常量
ok(len(C.TOPICS) == 5, "五个主题 T1–T5")
ok(C.TOPIC_BY_CODE == {"T1": "school", "T2": "major_heat",
                       "T3": "employment_salary", "T4": "fit_gate",
                       "T5": "other"}, "主题名与代码一一对应")
ok(set(C.TIERS) == {"A", "B", "C"}, "三层来源 A/B/C")
ok(set(C.TIER_RULES) == set(C.RULE_FUNCS), "规则码都有可执行实现")
ok(set(C.SOURCE_TYPES) >= {"official_school", "third_party", "survey", "derived"},
   "来源类型覆盖官方/第三方/问卷/推导")
ok(C.DISPLAY_STATES == {"authoritative", "reference", "unknown",
                        "insufficient", "pending_verification"}, "展示状态五态")
ok({f["name"] for f in C.FIELDS if f["required"]} >=
   {"cluster_key", "source_tier", "topic", "display_state",
    "source_type", "engine_eligible", "note"}, "必填字段齐全")

# 2. A/B/C 分层可执行
ok(C.resolve_tier("A") == "A" and C.resolve_tier("B") == "B", "固定层规则")
ok(C.resolve_tier("A_if_verified_else_B",
                  {"decision": "verified_homepage"}) == "A", "首页自证→A")
ok(C.resolve_tier("A_if_verified_else_B",
                  {"decision": "parent_shared"}) == "A", "同法人共用主页→A")
ok(C.resolve_tier("A_if_verified_else_B",
                  {"decision": "no_public_site"}) == "C", "无公开主页→C")
ok(C.resolve_tier("A_if_verified_else_B",
                  {"decision": "unverified_existing"}) == "B", "待核验官网→B")
ok(C.resolve_tier("A_if_official_else_B",
                  {"source_type": "official_school"}) == "A", "校方原件→A")
ok(C.resolve_tier("A_if_official_else_B",
                  {"source_type": "media_quote"}) == "B", "媒体引用→B")
ok(C.resolve_tier("A_if_official_else_B",
                  {"source_type": "third_party"}) == "B", "第三方→B")
ok(C.resolve_tier("A_if_official_else_B",
                  {"source_type": "official_school",
                   "note": "[QUARANTINED] 原confidence=high"}) == "C", "隔离行→C")
ok(C.resolve_tier("C_if_superseded_quarantined_else_A",
                  {"note": "[SUPERSEDED] 覆盖"}) == "C", "同表冗余→C")
ok(C.resolve_tier("C_if_superseded_quarantined_else_A",
                  {}) == "A", "活跃专业级行→A")
try:
    C.resolve_tier("UNKNOWN_RULE")
    ok(False, "未知规则码必须报错")
except ValueError:
    ok(True, "未知规则码必须报错")

# 3. 记录校验
base = {"cluster_key": "T3:school:S4133010353:2025:employment_rate",
        "source_tier": "A", "topic": "employment_salary",
        "display_state": "authoritative", "source_type": "official_school",
        "source_title": "浙江工商大学2025届毕业生就业质量年度报告",
        "source_url": "https://www.zjgsu.edu.cn/x", "grad_year": 2025,
        "level_scope": "全体", "confidence": "high",
        "verified_at": "2026-12-17", "engine_eligible": True,
        "note": "校方原件，总量锚点一致"}
ok(C.validate_record(base) == [], "合规 A 层记录通过")
b = {**base, "cluster_key": "T3:school:S4133010353:2025:salary",
     "source_tier": "B", "topic": "employment_salary",
     "display_state": "reference", "source_type": "third_party",
     "source_title": "某招聘平台薪酬报告", "source_url": "https://x.example.com",
     "engine_eligible": False, "note": "非官方调研，仅供区间参考"}
ok(C.validate_record(b) == [], "合规 B 层记录通过")
c = {"cluster_key": "T3:school:S4133010353:2025:employment_rate",
     "source_tier": "C", "topic": "employment_salary",
     "display_state": "unknown", "source_type": "derived",
     "engine_eligible": False, "note": "未采集到该届校方原件"}
ok(C.validate_record(c) == [], "合规 C 层记录通过（无来源字段也可）")
cases = [
    ({**base, "engine_eligible": False}, "A 层 authoritative 必须可进引擎"),
    ({**b, "engine_eligible": True}, "B 层不得 engine_eligible=true"),
    ({**base, "source_url": None}, "A 层必须有 source_url"),
    ({**base, "grad_year": 2036}, "届次越界被拒"),
    ({**base, "cluster_key": "T1:school:S4133010353:2025:x"}, "前缀与主题不符被拒"),
    ({**b, "note": ""}, "B 层缺说明被拒"),
    ({**c, "display_state": "authoritative"}, "C 层不得标权威"),
    ({**c, "source_tier": "X"}, "非法层次被拒"),
]
for rec, name in cases:
    ok(bool(C.validate_record(rec)), name)

# 4. 映射的只读核对
con = sqlite3.connect(f"file:{ROOT / 'data' / 'gaokao.db'}?mode=ro", uri=True)
try:
    errs = C.check_mappings(con)
finally:
    con.close()
ok(errs == [], f"33 条映射表/字段全部真实存在（错误 {len(errs)}）")
ok(len(C.MAPPINGS) >= 30, "覆盖至少 30 条库表映射")
keys = [(m["table"], m["topic"]) for m in C.MAPPINGS]
ok(len(set(keys)) == len(keys), "同一表同一主题不重复映射")
ok(all(m["entity_key"] and m["evidence_fields"] and m["note"] for m in C.MAPPINGS),
   "每条映射都有实体键/证据字段/口径说明")
ok(all(m["tier_rule"] in C.RULE_FUNCS for m in C.MAPPINGS),
   "每条映射的分层规则可执行")
reputation = [m for m in C.MAPPINGS if m["table"] == "ref_school_reputation"]
ok(len(reputation) == 1 and reputation[0]["tier_rule"] == "B",
   "D 级社会评价固定落 B 层")
ok(any(m["table"] == "ref_major_employment" and
       m["tier_rule"] == "C_if_superseded_quarantined_else_A"
       for m in C.MAPPINGS), "专业级就业隔离行按规则降 C")

# 5. 契约产物
payload = C.contract_payload()
ok(isinstance(json.dumps(payload, ensure_ascii=False), str), "契约可 JSON 序列化")
ok(payload["version"] == "0.2", "契约版本 0.2（含 P2 参考层扩展字段）")
art = C.OUT
ok(art.exists(), "契约产物 info_cluster_contract.json 已生成")
if art.exists():
    disk = json.loads(art.read_text(encoding="utf-8"))
    ok(len(disk.get("mappings", [])) == len(C.MAPPINGS), "产物映射条数与源码一致")
    ok("数字不上模型" in disk.get("policy", ""), "产物写明数字不上模型")
src = (ROOT / "tools" / "info_cluster_contract.py").read_text(encoding="utf-8")
ok("sqlite3.connect(f\"file:" in src and "mode=ro" in src, "契约模块只读连接数据库")
ok("INSERT INTO" not in src and "UPDATE " not in src, "契约模块不写业务表")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
