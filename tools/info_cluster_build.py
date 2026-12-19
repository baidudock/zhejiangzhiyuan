#!/usr/bin/env python3
"""P1：按 P0 契约把现有库表只读聚合成信息中心索引（不写库、不改前端）。

输入：data/gaokao.db（只读）、tools/info_cluster_contract.py
输出：data/registry/info_cluster_index.json
每条记录都过 C.validate_record()；无效条目不写入，并在汇总里列出。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import info_cluster_contract as C  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
OUT = ROOT / "data" / "registry" / "info_cluster_index.json"

LABELS = {
    "core_school": "院校主档", "ref_school_website_decision": "官网决策",
    "ref_moe_school_list": "教育部高校名单", "ref_dual_high_plan": "双高建设计划",
    "ref_discipline_eval": "学科评估", "ref_school_reputation": "社会评价标签",
    "school_fee_range": "校级学费区间", "school_location": "办学地点",
    "core_program": "招生单元计划", "core_major": "本科专业目录",
    "ref_major_catalog_vocational": "职教专业目录", "core_subject_req": "选考科目要求",
    "core_program_subject": "单元选科映射", "ref_employment_indicator": "就业指标字典",
    "ref_employment_metric": "校级就业指标", "ref_major_employment": "专业级就业指标",
    "ref_major_target": "专业毕业去向", "ref_major_outlook": "专业职业对应",
    "ref_occupation_salary": "职业薪酬", "ref_physical_rule": "国家体检规则",
    "school_physical_rule": "校级体检规则", "cached_physical_gate": "体检门禁缓存",
    "ref_special_rule": "特殊类型规则", "ref_civil_servant_rule": "公务员体检规则",
    "charter_clause": "章程条款", "charter_scoped_clause": "专业级章程条款",
    "admit_record": "投档录取记录", "admit_score_rank": "一分一段表",
    "admit_control_line": "批次控制线", "ref_admission_mode": "投档规则",
    "school_charter": "招生章程",
}

THIRD_PARTY = {"ref_school_reputation", "ref_major_outlook", "ref_occupation_salary"}
DERIVED = {"cached_physical_gate"}
OFFICIAL_PLATFORM = {"ref_moe_school_list", "ref_discipline_eval", "school_charter"}

GROUP_COLS = ("school_id", "charter_id", "year", "grad_year", "basis_year",
              "version", "source_year", "eval_round", "batch", "segment",
              "metric_code", "scope")
EVIDENCE_COLS = ("source_url", "source", "website", "decided_at",
                 "website_checked_at", "fetched_at", "created_at",
                 "computed_at", "loaded_at")
YEAR_COLS = ("grad_year", "year", "basis_year", "source_year")
LEVEL_COLS = ("level_scope", "level", "enroll_level")


def pick(row: dict[str, Any], names: tuple[str, ...]) -> Any:
    for n in names:
        v = row.get(n)
        if v not in (None, ""):
            return v
    return None


def group_key(table: str, row: dict[str, Any]) -> str:
    parts = [table]
    for n in GROUP_COLS:
        v = row.get(n)
        if v not in (None, ""):
            parts.append(f"{n}-{v}")
    return ":".join(parts)


def evidence_of(row: dict[str, Any]) -> tuple[str | None, str | None]:
    url = pick(row, ("source_url", "website")) or None
    if url and isinstance(url, str) and not url.startswith(("http://", "https://")):
        s = pick(row, ("source",)) or ""
        url = s if isinstance(s, str) and s.startswith(("http://", "https://")) else None
    title = pick(row, ("source_title", "name", "school_name", "official_name",
                       "discipline_name", "major_name", "title")) or None
    return (str(title) if title else None, str(url) if url else None)


def source_type_of(table: str, row: dict[str, Any], tier: str) -> str:
    st = row.get("source_type")
    if st in C.SOURCE_TYPES:
        return str(st)
    if table in THIRD_PARTY or tier == "B":
        return "third_party"
    if table in DERIVED:
        return "derived"
    if table in OFFICIAL_PLATFORM:
        return "official_platform"
    return "official_edu"


def build_entry(m: dict[str, Any], row: dict[str, Any], n: int) -> dict[str, Any]:
    table = m["table"]
    topic_code = m["topic"]
    tier = C.resolve_tier(m["tier_rule"], row)
    title, url = evidence_of(row)
    gy = pick(row, YEAR_COLS)
    if isinstance(gy, str) and gy.isdigit():
        gy = int(gy)
    if not isinstance(gy, int):
        gy = None
    level = pick(row, LEVEL_COLS)
    conf = row.get("confidence")
    if conf not in ("high", "medium", "low"):
        conf = None
    verified = pick(row, ("decided_at", "website_checked_at", "fetched_at",
                          "created_at", "computed_at", "loaded_at"))
    has_evidence = all(x is not None for x in (title, url, gy, level, conf))
    if tier == "A":
        state = "authoritative" if has_evidence else "insufficient"
    elif tier == "B":
        state = "reference"
    else:
        state = "unknown"
    eligible = tier == "A" and state == "authoritative"
    note = (f"主题={C.TOPICS[topic_code]['label']}；{m['note']}；"
            f"聚合 {n} 行，取代表行展示")
    return {
        "cluster_key": f"{topic_code}:{group_key(table, row)}",
        "source_tier": tier,
        "topic": C.TOPIC_BY_CODE[topic_code],
        "display_state": state,
        "source_title": title or f"{LABELS.get(table, table)}（库内记录）",
        "source_url": url,
        "source_type": source_type_of(table, row, tier),
        "grad_year": gy,
        "level_scope": str(level) if level else None,
        "sample_n": n if table in ("ref_employment_metric", "ref_major_employment") else None,
        "confidence": conf,
        "verified_at": str(verified) if verified else None,
        "engine_eligible": eligible,
        "note": note,
        "row_count": n,
    }


def build(con: sqlite3.Connection) -> dict[str, Any]:
    con.row_factory = sqlite3.Row
    entries: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for m in C.MAPPINGS:
        table = m["table"]
        cols = sorted(set(list(m["entity_key"]) + list(m["evidence_fields"]) +
                          list(GROUP_COLS) + list(EVIDENCE_COLS) +
                          list(YEAR_COLS) + list(LEVEL_COLS) +
                          ["source_type", "source_title", "name", "school_name",
                           "official_name", "discipline_name", "major_name"]))
        actual = {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
        cols = [c for c in cols if c and c in actual]
        sql = "SELECT " + ",".join(f'"{c}"' for c in cols) + f' FROM "{table}"'
        groups: dict[str, dict[str, Any]] = {}
        for r in con.execute(sql):
            row = dict(r)
            gk = group_key(table, row)
            score = sum(1 for k, v in row.items() if v not in (None, ""))
            if gk not in groups or score > groups[gk][0]:
                groups[gk] = (score, row, 1)
            else:
                groups[gk] = (groups[gk][0], groups[gk][1], groups[gk][2] + 1)
        for _score, row, n in groups.values():
            entry = build_entry(m, row, n)
            errs = C.validate_record(entry)
            if errs:
                invalid.append({"cluster_key": entry["cluster_key"],
                                "errors": errs[:4]})
                continue
            entries.append(entry)
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "basis": "read-only build from data/gaokao.db; contract v0.1",
        "summary": {
            "entries": len(entries),
            "invalid": len(invalid),
            "by_topic": dict(Counter(e["topic"] for e in entries)),
            "by_tier": dict(Counter(e["source_tier"] for e in entries)),
            "by_state": dict(Counter(e["display_state"] for e in entries)),
        },
        "invalid_samples": invalid[:20],
        "entries": entries,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args()
    con = sqlite3.connect(f"file:{Path(args.db).resolve()}?mode=ro", uri=True)
    try:
        doc = build(con)
    finally:
        con.close()
    print(json.dumps(doc["summary"], ensure_ascii=False))
    if doc["invalid_samples"]:
        print("invalid samples:", json.dumps(doc["invalid_samples"][:5],
                                              ensure_ascii=False))
    if doc["summary"]["invalid"]:
        return 1
    if not args.check_only:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n",
                            encoding="utf-8")
        print(f"索引写入 {args.out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
