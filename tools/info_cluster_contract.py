#!/usr/bin/env python3
"""P0：高考信息聚类的元数据契约与只读表映射（框架文档 43 节 3）。

只做两件事：
  1. 定义 A/B/C 来源层、T1–T5 主题、统一字段与校验规则；
  2. 把现有库表按主题做只读映射，并逐字段核对真实存在。

**不写业务库、不改指标库、不碰前端。** 运行只生成一个只读契约 JSON 产物：
    data/registry/info_cluster_contract.json

用法：
    python tools/info_cluster_contract.py                 # 校验并写出契约 JSON
    python tools/info_cluster_contract.py --check-only    # 只校验，不写任何文件
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
OUT = ROOT / "data" / "registry" / "info_cluster_contract.json"

TOPICS: dict[str, dict[str, str]] = {
    "T1": {"name": "school", "label": "院校认知",
           "desc": "办学身份、学科评估、双高身份、社会认可度趋势、官网/章程/学费/校址"},
    "T2": {"name": "major_heat", "label": "专业热度",
           "desc": "计划数变化、目录新增撤销、选科要求变化等专业热度代理指标（不是就业率）"},
    "T3": {"name": "employment_salary", "label": "就业与薪资",
           "desc": "落实率/升学率/月薪、毕业去向、专业→行业/职业映射"},
    "T4": {"name": "fit_gate", "label": "适配与门槛",
           "desc": "当届选考要求、体检限制、单科/语种/口试、适合人群（推导）"},
    "T5": {"name": "other", "label": "其它高考信息",
           "desc": "投档线/位次、批次规则、一分一段、政策原文"},
}

TIERS = {
    "A": "权威：官方原件过口径闸门，可进引擎",
    "B": "参考：官方未过闸/第三方/问卷/D 级榜单，不进引擎",
    "C": "未知：未采集/隔离/待核实/明确无公开数据，写「我们不知道」",
}
AUTHORITY_LEVELS = {"A", "B+", "B", "C", "D"}
SOURCE_TYPES = {"official_edu", "official_school", "official_platform",
                "school_wechat", "third_party", "survey", "derived", "user"}
DISPLAY_STATES = {"authoritative", "reference", "unknown",
                  "insufficient", "pending_verification"}

# 元数据契约字段：name, type, required, note
FIELDS: list[dict[str, object]] = [
    {"name": "cluster_key", "type": "str", "required": True,
     "note": "T1..T5 + 实体键，如 T3:school:S4133010353:2025:employment_rate"},
    {"name": "source_tier", "type": "A|B|C", "required": True, "note": "来源分层"},
    {"name": "authority_level", "type": "A|B+|B|C|D|null", "required": False,
     "note": "来自 authority_sources.csv"},
    {"name": "topic", "type": "school|major_heat|employment_salary|fit_gate|other",
     "required": True, "note": "主题聚类"},
    {"name": "display_state", "type": "authoritative|reference|unknown|insufficient|pending_verification",
     "required": True, "note": "展示状态"},
    {"name": "source_title", "type": "str|null", "required": False, "note": "原文标题"},
    {"name": "source_url", "type": "str|null", "required": False,
     "note": "原文链接；A 层必须是校方/官方原件"},
    {"name": "source_type", "type": "|".join(sorted(SOURCE_TYPES)), "required": True,
     "note": "来源性质"},
    {"name": "grad_year", "type": "int|null", "required": False, "note": "届次，无则 NULL"},
    {"name": "level_scope", "type": "str|null", "required": False,
     "note": "全体/研究生/本科生/专科生 等，不清则 NULL"},
    {"name": "sample_n", "type": "int|null", "required": False, "note": "样本量"},
    {"name": "confidence", "type": "high|medium|low", "required": False,
     "note": "来源置信度"},
    {"name": "verified_at", "type": "str|null", "required": False,
     "note": "核验时间"},
    {"name": "engine_eligible", "type": "bool", "required": True,
     "note": "仅 A 层且 display_state=authoritative 才为 true"},
    {"name": "note", "type": "str", "required": True,
     "note": "口径/限制/为什么是代理指标；B/C 层必填说明"},
    # P2 参考层专用扩展字段：对 A/C 层可选，B 层独立索引必须逐条带齐
    {"name": "reference_only", "type": "bool|null", "required": False,
     "note": "P2：B 层必须为 true，仅作参考不进引擎"},
    {"name": "non_authoritative", "type": "bool|null", "required": False,
     "note": "P2：B 层必须为 true，明确非权威"},
    {"name": "comparable_to_authoritative", "type": "bool|null", "required": False,
     "note": "P2：B 层必须为 false，禁止与 A 层数值比较"},
    {"name": "collection_method", "type": "str|null", "required": False,
     "note": "P2：采集/接入方式，如 readonly_db_snapshot / official_gate_reject_log / survey_form"},
    {"name": "collected_at", "type": "str|null", "required": False,
     "note": "P2：本参考层索引接入时间；不等同于原始报告发布日期"},
    {"name": "sample_note", "type": "str|null", "required": False,
     "note": "P2：样本量说明；未披露要写「未披露」，不得留空假装为 0"},
    {"name": "display_policy", "type": "str|null", "required": False,
     "note": "P2：展示策略，如 reference_only_no_compare / trend_only_no_cross_school"},
]

TOPIC_BY_CODE = {code: v["name"] for code, v in TOPICS.items()}
CODE_BY_TOPIC = {v["name"]: code for code, v in TOPICS.items()}

# 规则码：由 resolve_tier() 实现为可执行函数，契约 JSON 只存字符串
TIER_RULES: dict[str, str] = {
    "A": "固定权威层（官方主数据）",
    "B": "固定参考层（民间榜单/定性整理/第三方薪酬）",
    "A_if_verified_else_B": "官网决策：verified_homepage/parent_shared→A；"
                            "no_public_site→C；其余→B",
    "A_if_official_else_B": "就业指标：official_* 且无隔离/待核实→A；"
                            "media_quote/third_party→B；隔离/待核实→C",
    "C_if_superseded_quarantined_else_A": "专业级就业：SUPERSEDED/QUARANTINED→C；其余→A",
}


def _verified_decision(row: dict[str, Any]) -> str:
    decision = (row.get("decision") or "")
    if decision in ("verified_homepage", "parent_shared"):
        return "A"
    if decision in ("no_public_site", "rejected"):
        return "C"
    return "B"


def _official_metric(row: dict[str, Any]) -> str:
    note = (row.get("note") or "")
    if "QUARANTINED" in note or "SUPERSEDED" in note or "待核实" in note:
        return "C"
    if (row.get("source_type") or "") in ("official_edu", "official_school",
                                          "official_platform", "school_wechat"):
        return "A"
    return "B"


def _major_metric(row: dict[str, Any]) -> str:
    note = (row.get("note") or "")
    if "SUPERSEDED" in note or "QUARANTINED" in note or "待核实" in note:
        return "C"
    return "A"


RULE_FUNCS: dict[str, Callable[[dict[str, Any]], str]] = {
    "A": lambda row: "A",
    "B": lambda row: "B",
    "A_if_verified_else_B": _verified_decision,
    "A_if_official_else_B": _official_metric,
    "C_if_superseded_quarantined_else_A": _major_metric,
}


def resolve_tier(rule_code: str, row: dict[str, Any] | None = None) -> str:
    """按规则码把一条库内行判到 A/B/C（可执行，不只是文档描述）。"""
    if rule_code not in RULE_FUNCS:
        raise ValueError(f"未知分层规则: {rule_code}")
    return RULE_FUNCS[rule_code](dict(row or {}))


def _m(table: str, topic: str, rule: str, key: list[str],
       evidence: list[str], note: str) -> dict[str, Any]:
    return {"table": table, "topic": topic, "tier_rule": rule,
            "entity_key": key, "evidence_fields": evidence, "note": note}


# 现有库表 → 主题/层次映射（字段均已用 PRAGMA 核对；详见契约自检）
MAPPINGS: list[dict[str, Any]] = [
    # T1 院校认知
    _m("core_school", "T1", "A", ["school_id"],
       ["name", "moe_code", "level", "school_type", "ownership", "authority",
        "website", "website_source", "website_verify", "website_checked_at"],
       "院校身份为主数据 A；website_verify=unverified 的官网字段按字段降 B，不整体降级"),
    _m("ref_school_website_decision", "T1", "A_if_verified_else_B", ["school_id"],
       ["scope", "decision", "url", "evidence", "source", "decided_at"],
       "逐校官网决策；no_public_site 的 URL 归 C，空值也要有归因"),
    _m("ref_moe_school_list", "T1", "A", ["school_id"],
       ["moe_code", "name", "category", "level", "authority", "link_status",
        "source_url", "source_sha256", "as_of"],
       "教育部 2026 官方名单；成人教育 out_of_scope 不进引擎"),
    _m("ref_dual_high_plan", "T1", "A", ["school_id"],
       ["official_name", "plan_type", "grade", "major_groups", "match_status",
        "doc_no", "source_url"],
       "双高是建设身份不是排名；未挂接行 school_id 留 NULL 照实"),
    _m("ref_discipline_eval", "T1", "A", ["school_id"],
       ["eval_round", "discipline_code", "discipline_name", "grade", "source",
        "confidence"],
       "学科评估是等级不是排名，不做跨校分数比较"),
    _m("ref_school_reputation", "T1", "B", ["school_id"],
       ["label_type", "provider", "rank_no", "score", "year", "source_url",
        "authority_level", "is_official", "use_in_engine"],
       "D 级民间榜单：只做同校趋势，不露分数、不跨校比较、不入引擎"),
    _m("school_fee_range", "T1", "A", ["school_id", "year"],
       ["tuition_lo", "tuition_hi", "n_amounts", "n_dropped", "source"],
       "校级学费区间；缺值不拿同类校顶替"),
    _m("school_location", "T1", "A", ["school_id", "year"],
       ["province", "city", "campus_name", "raw"],
       "校级校址；campus_name NULL 是校级口径，不冒充校区级"),

    # T2 专业热度
    _m("core_program", "T2", "A", ["program_id"],
       ["year", "school_id", "enroll_name", "plan_total", "tuition",
        "enroll_level", "lineage_key"],
       "招生计划数年度变化是报考/办学热度代理，不是就业率"),
    _m("core_major", "T2", "A", ["major_id"],
       ["name", "category", "major_class", "degree", "first_year",
        "last_year", "program_count"],
       "program_count 由 core_major_agg.refresh() 唯一维护"),
    _m("ref_major_catalog_vocational", "T2", "A", ["code"],
       ["name", "level", "category", "major_class", "source_year",
        "source_kind", "source_url"],
       "职教专业目录；目录外不硬分类"),
    _m("core_subject_req", "T2", "A", ["req_id"],
       ["version", "effective_from", "effective_to", "major_name", "req_text",
        "req_mode", "subjects", "eligible_mask", "raw_page"],
       "2024 版管 2024–2026、2027 版管 2027 起，分届不可互顶"),
    _m("core_program_subject", "T2", "A", ["program_id", "req_id"],
       ["basis_year", "match_method", "confidence"],
       "basis_year 必须与考生届次一致"),

    # T3 就业与薪资
    _m("ref_employment_indicator", "T3", "A", ["metric_code"],
       ["name_cn", "official_term", "value_kind", "unit_canonical",
        "valid_min", "valid_max", "definition"],
       "就业指标唯一字典：毕业率宽口径/就业率窄口径不混"),
    _m("ref_employment_metric", "T3", "A_if_official_else_B", ["metric_id"],
       ["school_id", "metric_code", "grad_year", "level_scope", "value_num",
        "unit", "source_type", "source_title", "source_url", "confidence",
        "note"],
       "校级就业指标；隔离/待核实归 C，媒体引用与第三方归 B"),
    _m("ref_major_employment", "T3", "C_if_superseded_quarantined_else_A", ["id"],
       ["school_id", "major_id", "major_name", "metric_code", "value_num",
        "grad_count", "grad_year", "source_type", "source_title", "source_url",
        "source_caption", "source_line", "confidence", "note"],
       "活跃行 A；SUPERSEDED/QUARANTINED 行 C；样本<10 标不足"),
    _m("ref_major_target", "T3", "A", ["id"],
       ["school_id", "major_id", "target_type", "target_value", "grad_year",
        "level_scope", "source_type", "source_title", "source_url",
        "confidence", "note"],
       "毕业去向；境内/境外升学口径分列"),
    _m("ref_major_outlook", "T3", "B", ["major_name", "occupation"],
       ["relation", "note"],
       "专业→职业定性整理，不给就业率数值"),
    _m("ref_occupation_salary", "T3", "B", ["occupation", "grad_year"],
       ["salary_month", "source_type", "source_url", "note"],
       "第三方薪酬只作区间参考并标非官方调研"),

    # T4 适配与门槛
    _m("core_subject_req", "T4", "A", ["req_id"],
       ["version", "effective_from", "subjects", "eligible_mask", "req_mode"],
       "当届选考硬门槛；2科/3科是同时选考（AND）"),
    _m("core_program_subject", "T4", "A", ["program_id", "req_id"],
       ["basis_year", "match_method", "confidence"],
       "招生单元↔选科要求；basis_year 判届"),
    _m("ref_physical_rule", "T4", "A", ["rule_id"],
       ["part", "severity", "condition_key", "condition_cn", "rule_text",
        "major_list", "source"],
       "国家体检基线"),
    _m("school_physical_rule", "T4", "A", ["rule_id"],
       ["school_id", "charter_year", "condition_key", "severity", "major_list",
        "raw_text", "source", "threshold_min", "threshold_max"],
       "校级章程体检限制；NULL ≠ 无风险"),
    _m("cached_physical_gate", "T4", "A", ["program_id", "profile_id"],
       ["decision", "rule_id", "condition_cn", "reason", "computed_at"],
       "按考生画像派生的门禁结果，不改写原始规则"),
    _m("ref_special_rule", "T4", "A", ["rule_id"],
       ["scope", "special_type", "severity", "condition_key", "condition_cn",
        "applies_to", "rule_text", "source", "source_url", "post_scope"],
       "特殊类型体检/门槛规则"),
    _m("ref_civil_servant_rule", "T4", "A", ["rule_id"],
       ["standard", "part", "article", "condition_key", "condition_cn",
        "applies_to", "rule_text", "severity", "source", "source_url"],
       "公务员录用体检规则"),
    _m("charter_clause", "T4", "A", ["clause_id"],
       ["charter_id", "category", "subject", "operator", "value", "unit",
        "scope", "raw_text", "confidence"],
       "章程条款；scope='all' 全校，作用域判不出不落硬约束"),
    _m("charter_scoped_clause", "T4", "A", ["clause_id"],
       ["charter_id", "school_id", "category", "operator", "subject", "value",
        "scope", "raw_text"],
       "专业级作用域条款"),

    # T5 其它高考信息
    _m("admit_record", "T5", "A", ["record_id"],
       ["year", "program_id", "batch", "segment", "min_score", "min_rank",
        "source", "confidence", "verified"],
       "一段/二段不可混；压线单元 min_rank NULL 不造位次"),
    _m("admit_score_rank", "T5", "A", ["year", "score"],
       ["category", "count_at_score", "cumulative", "source", "confidence"],
       "一分一段表是位次换算唯一依据"),
    _m("admit_control_line", "T5", "A", ["year", "category", "line_name"],
       ["score", "rank_at", "source"],
       "批次控制线"),
    _m("ref_admission_mode", "T5", "A", ["batch"],
       ["mode", "school_vol", "major_vol", "ratio", "adjust", "note", "source"],
       "普通类 1:1 无专业服从调剂；提前批不混"),
    _m("school_charter", "T5", "A", ["charter_id"],
       ["school_id", "year", "source_url", "source_id", "local_path",
        "content_sha1", "parse_status", "fetched_at"],
       "章程原件与解析状态"),
]


def check_mappings(con: sqlite3.Connection) -> list[str]:
    """逐条核对映射里的表/字段是否真实存在（只读 PRAGMA）。"""
    errors: list[str] = []
    existing = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    for i, m in enumerate(MAPPINGS):
        t = m["table"]
        if t not in existing:
            errors.append(f"MAPPINGS[{i}] 表不存在: {t}")
            continue
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({t})")}
        for f in m["entity_key"] + m["evidence_fields"]:
            if f not in cols:
                errors.append(f"MAPPINGS[{i}] {t}.{f} 字段不存在")
        if m["topic"] not in TOPIC_BY_CODE:
            errors.append(f"MAPPINGS[{i}] 未知主题: {m['topic']}")
        if m["tier_rule"] not in RULE_FUNCS:
            errors.append(f"MAPPINGS[{i}] 未知分层规则: {m['tier_rule']}")
        if not m.get("note"):
            errors.append(f"MAPPINGS[{i}] 缺口径说明")
    return errors


def validate_record(rec: dict[str, Any]) -> list[str]:
    """校验一条待展示记录的契约合规（P1 生成索引时逐条调用）。"""
    errors: list[str] = []
    required = {f["name"] for f in FIELDS if f["required"]}
    for k in required:
        if k not in rec:
            errors.append(f"缺必填字段: {k}")
    key = str(rec.get("cluster_key") or "")
    topic = rec.get("topic")
    if not key.startswith("T") or ":" not in key:
        errors.append("cluster_key 格式应为 T1..T5:实体键")
    elif topic in CODE_BY_TOPIC and not key.startswith(CODE_BY_TOPIC[topic] + ":"):
        errors.append("cluster_key 前缀与 topic 不一致")
    if topic not in CODE_BY_TOPIC:
        errors.append(f"topic 非法: {topic}")
    tier = rec.get("source_tier")
    if tier not in TIERS:
        errors.append(f"source_tier 非法: {tier}")
    state = rec.get("display_state")
    if state not in DISPLAY_STATES:
        errors.append(f"display_state 非法: {state}")
    stype = rec.get("source_type")
    if stype not in SOURCE_TYPES:
        errors.append(f"source_type 非法: {stype}")
    gy = rec.get("grad_year")
    if gy is not None and not (isinstance(gy, int) and 2000 <= gy <= 2035):
        errors.append("grad_year 必须是 2000–2035 的整数或 NULL")
    eligible = rec.get("engine_eligible")
    if not isinstance(eligible, bool):
        errors.append("engine_eligible 必须是布尔值")
    elif eligible and not (tier == "A" and state == "authoritative"):
        errors.append("只有 A 层且 authoritative 才可 engine_eligible=true")
    elif (not eligible) and tier == "A" and state == "authoritative":
        errors.append("A 层 authoritative 记录必须 engine_eligible=true")
    if tier == "A" and state == "authoritative":
        for k in ("source_title", "source_url", "grad_year", "level_scope",
                  "confidence"):
            if rec.get(k) is None:
                errors.append(f"A 层权威记录缺字段: {k}")
    if tier in ("B", "C") and not (rec.get("note") or "").strip():
        errors.append("B/C 层必须写 note 说明来源性质或未知原因")
    if tier == "C" and state not in ("unknown", "insufficient", "pending_verification"):
        errors.append("C 层 display_state 只能是 unknown/insufficient/pending_verification")
    # P2 扩展：一旦写入参考层标记，就必须是「非权威/不可比较」；A/C 层可缺省。
    if "reference_only" in rec and rec["reference_only"] is not True:
        errors.append("reference_only 一旦出现必须为 true")
    if "non_authoritative" in rec and rec["non_authoritative"] is not True:
        errors.append("non_authoritative 一旦出现必须为 true")
    if "comparable_to_authoritative" in rec and rec["comparable_to_authoritative"] is not False:
        errors.append("comparable_to_authoritative 一旦出现必须为 false")
    return errors


def contract_payload() -> dict[str, Any]:
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "version": "0.2",
        "policy": ("来源三层 A/B/C 不混算；数字不上模型；D 级榜单不跨校比较、不入引擎；"
                   "专业热度只做可核验代理；写库必须人工拍板"),
        "topics": TOPICS,
        "tiers": TIERS,
        "tier_rules": TIER_RULES,
        "source_types": sorted(SOURCE_TYPES),
        "display_states": sorted(DISPLAY_STATES),
        "fields": FIELDS,
        "mappings": MAPPINGS,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data" / "gaokao.db"))
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{Path(args.db).resolve()}?mode=ro", uri=True)
    try:
        errors = check_mappings(con)
    finally:
        con.close()
    print(f"映射 {len(MAPPINGS)} 条，表/字段核对错误 {len(errors)} 条")
    for e in errors:
        print("  FAIL", e)
    if errors:
        return 1
    if not args.check_only:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(contract_payload(), ensure_ascii=False,
                                       indent=1) + "\n", encoding="utf-8")
        print(f"契约写入 {args.out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
