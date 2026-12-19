#!/usr/bin/env python3
"""P2：构建与指标库物理隔离的 B 层参考来源索引。

输入（全部只读）：
  - data/gaokao.db：D 级社会评价、专业→职业定性整理、第三方薪酬；
  - data/employment/employment_discovered_gate_log.json：官方原件但未过口径闸门的候选；
  - data/research/surveys/*.json：自有问卷/访谈（当前为空，有文件时才接入）。

输出（仅文件，不写业务库）：
  - data/research/b_layer_index.json
  - data/research/b_layer_sources.json

每条记录强制带：非权威、仅参考、不可与 A 层比较、样本量说明、接入时间、采集方式。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import info_cluster_contract as C  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
GATE_LOG = ROOT / "data" / "employment" / "employment_discovered_gate_log.json"
OUT_DIR = ROOT / "data" / "research"
INDEX = OUT_DIR / "b_layer_index.json"
REGISTRY = OUT_DIR / "b_layer_sources.json"
SURVEY_DIR = OUT_DIR / "surveys"

B_FLAGS = {
    "source_tier": "B",
    "display_state": "reference",
    "engine_eligible": False,
    "reference_only": True,
    "non_authoritative": True,
    "comparable_to_authoritative": False,
}


def short_hash(*parts: Any) -> str:
    raw = "|".join(str(p or "") for p in parts)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:10]


def load_school_index(con: sqlite3.Connection) -> dict[str, str]:
    """校名 → canonical school_id。

    ★ 2026-12-17：并入 `core_school_alias`（更名旧称 → 现行院校）。
      此前只读 core_school，参考层条目里的旧校名匹配不上 → 被丢弃。
    """
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "etl"))
    from school_alias_index import build_school_name_index
    return build_school_name_index(con)


def make_entry(
    *,
    cluster_key: str,
    topic_code: str,
    source_title: str,
    source_url: str | None,
    source_type: str,
    grad_year: int | None,
    level_scope: str | None,
    sample_n: int | None,
    sample_note: str,
    collection_method: str,
    collected_at: str,
    display_policy: str,
    note: str,
    confidence: str | None = None,
    reference_value: Any = None,
    unit: str | None = None,
    metric_code: str | None = None,
    source_id: str = "",
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "cluster_key": cluster_key,
        **B_FLAGS,
        "topic": C.TOPIC_BY_CODE[topic_code],
        "source_title": source_title,
        "source_url": source_url,
        "source_type": source_type,
        "grad_year": grad_year,
        "level_scope": level_scope,
        "sample_n": sample_n,
        "sample_note": sample_note,
        "confidence": confidence if confidence in ("high", "medium", "low") else "low",
        "verified_at": None,
        "note": note,
        "collection_method": collection_method,
        "collected_at": collected_at,
        "display_policy": display_policy,
        "source_id": source_id,
    }
    if reference_value is not None:
        entry["reference_value"] = reference_value
    if unit:
        entry["unit"] = unit
    if metric_code:
        entry["metric_code"] = metric_code
    return entry


def from_gate_log(path: Path, schools: dict[str, str], collected_at: str
                  ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    rows = json.loads(path.read_text(encoding="utf-8"))
    entries: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for r in rows:
        school = str(r.get("school") or "").strip()
        sid = schools.get(school)
        if not sid:
            invalid.append({"source_id": "official_gate_reject", "reason": "校名未匹配", "school": school})
            continue
        url = r.get("source_url") or None
        host = (urlparse(url).hostname or "") if url else ""
        source_type = "official_edu" if host.endswith(".gov.cn") else "official_school"
        note = (f"官方原件但未过口径闸门：{r.get('gate') or '原因未记录'}；"
                "非权威值，不可与 A 层指标比较，不入引擎")
        entry = make_entry(
            cluster_key=f"T3:gate_reject:{sid}:{r.get('grad_year')}:"
                        f"{r.get('metric_code')}:{short_hash(url, r.get('value'), r.get('gate'))}",
            topic_code="T3",
            source_title=str(r.get("source_title") or f"{school} 就业质量报告"),
            source_url=url,
            source_type=source_type,
            grad_year=r.get("grad_year") if isinstance(r.get("grad_year"), int) else None,
            level_scope=r.get("level_scope") if r.get("level_scope") not in (None, "") else None,
            sample_n=None,
            sample_note="未披露（闸门日志未记录该项样本量）",
            collection_method="official_gate_reject_log",
            collected_at=collected_at,
            display_policy="reference_only_no_compare",
            note=note,
            confidence=r.get("confidence"),
            reference_value=r.get("value"),
            unit=r.get("unit"),
            metric_code=r.get("metric_code"),
            source_id="official_gate_reject",
        )
        errs = C.validate_record(entry)
        if errs:
            invalid.append({"source_id": "official_gate_reject", "reason": errs[:3], "school": school})
            continue
        entries.append(entry)
    return entries, invalid


def from_reputation(con: sqlite3.Connection, collected_at: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    con.row_factory = sqlite3.Row
    entries: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for r in con.execute("SELECT * FROM ref_school_reputation"):
        row = dict(r)
        sid = row.get("school_id")
        if not sid:
            invalid.append({"source_id": "school_reputation", "reason": "school_id 为空"})
            continue
        value = row.get("score") if row.get("score") is not None else row.get("rank_no")
        entry = make_entry(
            cluster_key=f"T1:reputation:{sid}:{row.get('provider')}:{row.get('year')}:"
                        f"{short_hash(row.get('label_type'), value)}",
            topic_code="T1",
            source_title=f"{C.TOPICS['T1']['label']} / {row.get('provider') or '民间榜单'}",
            source_url=row.get("source_url") if isinstance(row.get("source_url"), str) else None,
            source_type="third_party",
            grad_year=row.get("year") if isinstance(row.get("year"), int) else None,
            level_scope=None,
            sample_n=None,
            sample_note="未披露（榜单未给样本量；不得按 0 处理）",
            collection_method="readonly_db_snapshot:ref_school_reputation",
            collected_at=collected_at,
            display_policy="trend_only_no_cross_school",
            note="非官方调研：D 级民间榜单，仅可做同校年度趋势；不露绝对分数、不跨校比较、不入引擎",
            reference_value=value,
            source_id="school_reputation",
        )
        errs = C.validate_record(entry)
        if errs:
            invalid.append({"source_id": "school_reputation", "reason": errs[:3]})
            continue
        entries.append(entry)
    return entries, invalid


def from_outlook(con: sqlite3.Connection, collected_at: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    con.row_factory = sqlite3.Row
    entries: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for r in con.execute("SELECT * FROM ref_major_outlook"):
        row = dict(r)
        entry = make_entry(
            cluster_key=f"T3:outlook:{row.get('major_name')}:{row.get('occupation')}",
            topic_code="T3",
            source_title=f"专业职业对应：{row.get('major_name')} → {row.get('occupation')}",
            source_url=None,
            source_type="derived",
            grad_year=None,
            level_scope=None,
            sample_n=None,
            sample_note="不适用（定性整理，无样本量）",
            collection_method="readonly_db_snapshot:ref_major_outlook",
            collected_at=collected_at,
            display_policy="reference_only_no_compare",
            note="非官方调研：专业→职业定性整理，不是就业率，不与 A 层落实率/升学率比较",
            source_id="major_outlook",
        )
        errs = C.validate_record(entry)
        if errs:
            invalid.append({"source_id": "major_outlook", "reason": errs[:3]})
            continue
        entries.append(entry)
    return entries, invalid


def from_salary(con: sqlite3.Connection, collected_at: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    con.row_factory = sqlite3.Row
    entries: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for r in con.execute("SELECT * FROM ref_occupation_salary"):
        row = dict(r)
        entry = make_entry(
            cluster_key=f"T3:salary:{row.get('occupation')}:{row.get('grad_year')}:"
                        f"{short_hash(row.get('salary_month'))}",
            topic_code="T3",
            source_title=f"第三方薪酬：{row.get('occupation')}",
            source_url=row.get("source_url") if isinstance(row.get("source_url"), str) else None,
            source_type="third_party",
            grad_year=row.get("grad_year") if isinstance(row.get("grad_year"), int) else None,
            level_scope=None,
            sample_n=None,
            sample_note="未披露（第三方薪资来源未给样本量）",
            collection_method="readonly_db_snapshot:ref_occupation_salary",
            collected_at=collected_at,
            display_policy="reference_only_no_compare",
            note="非官方调研：媒体/招聘平台薪资口径，非官方就业质量报告；不与 A 层校级薪资或落实率比较",
            reference_value=row.get("salary_month"),
            unit="元/月",
            source_id="occupation_salary",
        )
        errs = C.validate_record(entry)
        if errs:
            invalid.append({"source_id": "occupation_salary", "reason": errs[:3]})
            continue
        entries.append(entry)
    return entries, invalid


def from_surveys(survey_dir: Path, collected_at: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    entries: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    if not survey_dir.exists():
        return entries, invalid
    for p in sorted(survey_dir.glob("*.json")):
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            invalid.append({"source_id": "survey", "file": p.name, "reason": f"JSON 解析失败: {exc}"})
            continue
        items = doc.get("items") or [doc.get("item") or {}]
        sample_n = doc.get("sample_n")
        method = doc.get("collection_method") or "survey_form"
        for item in items:
            if not isinstance(item, dict):
                continue
            question = str(item.get("question") or doc.get("title") or p.stem)
            value = item.get("value", doc.get("value"))
            if not isinstance(sample_n, int) or sample_n <= 0:
                invalid.append({"source_id": "survey", "file": p.name, "reason": "sample_n 必须是正整数"})
                continue
            if not doc.get("collected_at"):
                invalid.append({"source_id": "survey", "file": p.name, "reason": "缺 collected_at"})
                continue
            entry = make_entry(
                cluster_key=f"T3:survey:{short_hash(p.name, question)}:{doc.get('school') or 'unknown'}",
                topic_code="T3",
                source_title=str(doc.get("title") or question),
                source_url=doc.get("source_url") if isinstance(doc.get("source_url"), str) else None,
                source_type="survey",
                grad_year=doc.get("grad_year") if isinstance(doc.get("grad_year"), int) else None,
                level_scope=doc.get("level_scope") if isinstance(doc.get("level_scope"), str) else None,
                sample_n=sample_n,
                sample_note=f"自有问卷样本 {sample_n} 份；对象：{doc.get('respondents') or '未说明'}",
                collection_method=method,
                collected_at=str(doc.get("collected_at")),
                display_policy="reference_only_no_compare",
                note="非官方调研：自有问卷/访谈结果，不进家长报告结论区、不进方案引擎、不与 A 层官方值比较",
                reference_value=value,
                unit=item.get("unit") or doc.get("unit"),
                source_id="survey",
            )
            errs = C.validate_record(entry)
            if errs:
                invalid.append({"source_id": "survey", "file": p.name, "reason": errs[:3]})
                continue
            entries.append(entry)
    return entries, invalid


def build(con: sqlite3.Connection, gate_log: Path, survey_dir: Path,
          collected_at: str) -> dict[str, Any]:
    schools = load_school_index(con)
    batches: list[tuple[str, list[dict[str, Any]], list[dict[str, Any]]]] = [
        ("official_gate_reject", *from_gate_log(gate_log, schools, collected_at)),
        ("school_reputation", *from_reputation(con, collected_at)),
        ("major_outlook", *from_outlook(con, collected_at)),
        ("occupation_salary", *from_salary(con, collected_at)),
        ("survey", *from_surveys(survey_dir, collected_at)),
    ]
    entries: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    registry: list[dict[str, Any]] = []
    for source_id, good, bad in batches:
        entries.extend(good)
        invalid.extend(bad)
        registry.append({
            "source_id": source_id,
            "entries": len(good),
            "invalid": len(bad),
            "storage": ("file:" + str(gate_log.relative_to(ROOT))) if source_id == "official_gate_reject"
                       else ("file:" + str(survey_dir.relative_to(ROOT)) + "/*.json") if source_id == "survey"
                       else "readonly_db_snapshot:" + {
                           "school_reputation": "ref_school_reputation",
                           "major_outlook": "ref_major_outlook",
                           "occupation_salary": "ref_occupation_salary",
                       }[source_id],
        })
    doc = {
        "generated_at": collected_at,
        "basis": "read-only B-layer build; contract v0.2; physically isolated from data/gaokao.db metric tables",
        "policy": ("B 层仅参考：非权威、不与 A 层比较、不进家长报告结论区、不进方案引擎；"
                   "样本量未披露要明写「未披露」，不得按 0 处理"),
        "summary": {
            "entries": len(entries),
            "invalid": len(invalid),
            "by_source": dict(Counter(e["source_id"] for e in entries)),
            "by_topic": dict(Counter(e["topic"] for e in entries)),
            "by_type": dict(Counter(e["source_type"] for e in entries)),
        },
        "sources": registry,
        "invalid_samples": invalid[:20],
        "entries": entries,
    }
    return doc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--gate-log", type=Path, default=GATE_LOG)
    ap.add_argument("--survey-dir", type=Path, default=SURVEY_DIR)
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR)
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args()

    collected_at = datetime.now().astimezone().isoformat(timespec="seconds")
    con = sqlite3.connect(f"file:{Path(args.db).resolve()}?mode=ro", uri=True)
    try:
        doc = build(con, args.gate_log, args.survey_dir, collected_at)
    finally:
        con.close()

    print(json.dumps(doc["summary"], ensure_ascii=False))
    if doc["invalid_samples"]:
        print("invalid samples:", json.dumps(doc["invalid_samples"][:5], ensure_ascii=False))
    if doc["summary"]["invalid"]:
        return 1
    if not args.check_only:
        args.out_dir.mkdir(parents=True, exist_ok=True)
        (args.out_dir / "b_layer_index.json").write_text(
            json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        (args.out_dir / "b_layer_sources.json").write_text(
            json.dumps({
                "generated_at": collected_at,
                "policy": doc["policy"],
                "sources": doc["sources"],
                "summary": doc["summary"],
            }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"B 层索引写入 {args.out_dir.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
