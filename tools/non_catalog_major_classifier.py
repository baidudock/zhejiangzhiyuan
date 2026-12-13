#!/usr/bin/env python3
"""Build an evidence-bearing classification ledger for catalog-external names.

This tool is read-only. It explains why a name that is absent from the MoE
2026 undergraduate catalog still appears in admission records. It never turns
those names into official majors and never writes to the database.

Evidence is deliberately conservative:
  * database level values come from core_program.enroll_level;
  * school facts come from core_school;
  * class names come from the official 2026 undergraduate catalog sidecar;
  * pattern evidence is labelled as such and is never upgraded to authority.
"""
from __future__ import annotations

import argparse
import collections
import csv
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / "data" / "audit" / "major_catalog_2026_name_audit.json"
REGISTRY = ROOT / "data" / "registry" / "non_catalog_major_registry.json"
UG_CATALOG = ROOT / "data" / "registry" / "major_catalog_2026.json"
VOC_CATALOG = ROOT / "data" / "registry" / "major_catalog_vocational.json"
DB = ROOT / "data" / "gaokao.db"
OUT_JSON = ROOT / "data" / "registry" / "non_catalog_major_classification.json"
OUT_CSV = ROOT / "data" / "audit" / "non_catalog_major_classification.csv"

CLASS_NOTES = {
    "parse_artifact": "招生计划/OCR 夹带表头、投档字样或括号未闭合，不是规范专业名",
    "non_major_unit": "院系/学院/学部名称，不是专业名",
    "military_special": "军队院校专门目录，不能用普通本科目录判错",
    "experimental_class": "试验班/实验班/创新班等培养项目，不是本科专业目录条目",
    "enrollment_category": "招生大类/专业类，不是具体专业；可与本科目录专业类同名",
    "vocational_bachelor_official": "教育部职教目录中的职业本科专业名，可由官方代码与层次证明",
    "junior_college_official": "教育部职教目录中的高职专科专业名，可由官方代码与层次证明",
    "dual_level_official": "同一名称在高职专科与职业本科目录中均存在，层次须按当年招生记录判定",
    "unconfirmed_name": "未命中本科目录专业类与教育部职教目录，保持待核；不得据此造专业",
}

VOCATIONAL_SCHOOL_RE = re.compile(r"职业(技术)?大学|职业技术大学|职业学院|职业技术学院")
PARSE_MARKERS = ("投档单", "投档", "小计", "合计")
CLASS_MARKERS = ("试验班", "实验班", "创新班", "卓越班", "求真实验班")


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def evidence(kind: str, value: str, source: str, detail: str = "") -> dict[str, str]:
    row = {"kind": kind, "value": value, "source": source}
    if detail:
        row["detail"] = detail
    return row


def classify(name: str, row: dict[str, Any], registry_row: dict[str, Any],
             ug_classes: set[str], school_meta: dict[str, dict[str, str]],
             voc_entries: dict[str, list[dict[str, Any]]]) -> tuple[str, list[dict[str, str]]]:
    ev: list[dict[str, str]] = []
    levels = row.get("levels") or []
    ev.append(evidence("database_level", "/".join(levels) or "unknown",
                       "data/audit/major_catalog_2026_name_audit.json"))
    samples = row.get("school_samples") or registry_row.get("school_samples") or []
    if samples:
        ev.append(evidence("school_sample", "、".join(samples[:5]),
                           "data/audit/major_catalog_2026_name_audit.json"))

    cls = registry_row.get("classification")
    if cls == "parse_artifact" or any(m in name for m in PARSE_MARKERS):
        ev.append(evidence("name_pattern", "含解析夹带标记", "本地规则", "=".join(PARSE_MARKERS)))
        return "parse_artifact", ev
    if cls == "non_major_unit" or name.endswith(("学院", "学部", "系")):
        ev.append(evidence("name_pattern", "院系类名称", "本地规则"))
        return "non_major_unit", ev
    if cls == "military_special":
        ev.append(evidence("registry", "军队院校专门目录", "data/registry/non_catalog_major_registry.json"))
        return "military_special", ev
    if any(m in name for m in CLASS_MARKERS):
        ev.append(evidence("name_pattern", "培养项目班型", "本地规则", "=".join(CLASS_MARKERS)))
        return "experimental_class", ev
    if name.endswith("类") or name in ug_classes:
        source = "data/registry/major_catalog_2026.json:major_class"
        ev.append(evidence("official_catalog_class", name, source) if name in ug_classes
                  else evidence("name_pattern", "招生大类后缀「类」", "本地规则"))
        return "enrollment_category", ev

    official = voc_entries.get(name, [])
    official_levels = {e["level"] for e in official}
    if official_levels & {"高职专科", "职业本科"}:
        shown = [f"{e['code']}/{e['level']}/{e['source_year']}" for e in official[:5]]
        ev.append(evidence(
            "official_vocational_catalog",
            "；".join(shown),
            "data/registry/major_catalog_vocational.json",
            "source_url=" + official[0]["source_url"],
        ))
        if {"高职专科", "职业本科"} <= official_levels:
            return "dual_level_official", ev
        if "高职专科" in official_levels:
            return "junior_college_official", ev
        return "vocational_bachelor_official", ev

    voc_schools = [s for s in samples if VOCATIONAL_SCHOOL_RE.search(s)]
    if voc_schools:
        metas = [school_meta[s] for s in voc_schools if s in school_meta]
        ev.append(evidence("school_type", "、".join(voc_schools[:5]),
                           "data/gaokao.db:core_school",
                           ";".join(f"{m['name']}={m['level']}" for m in metas[:5])))
        if "本科" in levels:
            ev.append(evidence("negative_check", "命中职教院校但未命中教育部职教目录的同名条目", "本地规则"))
            return "unconfirmed_name", ev
        ev.append(evidence("negative_check", "命中职教院校但未命中教育部职教目录的同名条目", "本地规则"))
        return "unconfirmed_name", ev
    if "专科" in levels and "本科" not in levels:
        ev.append(evidence("negative_check", "专科层次但未命中教育部职教目录", "本地规则"))
        return "unconfirmed_name", ev
    ev.append(evidence("negative_check", "未命中本科目录专业类/职教院校/班型/解析标记", "本地规则"))
    return "unconfirmed_name", ev


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只校验现有台账，不写文件")
    args = ap.parse_args()

    audit = load_json(AUDIT)
    registry = load_json(REGISTRY)
    ug = load_json(UG_CATALOG)
    ug_classes = {p["major_class"] for p in ug["pairs"] if p.get("major_class")}
    voc = load_json(VOC_CATALOG)
    voc_entries: dict[str, list[dict[str, Any]]] = {}
    for e in voc["entries"]:
        voc_entries.setdefault(e["name"], []).append(e)

    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    school_meta: dict[str, dict[str, str]] = {}
    for r in con.execute("SELECT name, level, school_type FROM core_school"):
        school_meta[r["name"]] = {"name": r["name"], "level": r["level"] or "", "school_type": r["school_type"] or ""}
    major_rows = {r["name"]: r["n"] for r in con.execute(
        "SELECT name, COUNT(*) AS n FROM core_major WHERE category IS NULL GROUP BY name")}
    db_names: dict[str, dict[str, Any]] = {}
    for r in con.execute(
        """SELECT m.name,
                  COUNT(p.program_id) AS program_rows,
                  GROUP_CONCAT(DISTINCT p.enroll_level) AS levels,
                  COUNT(DISTINCT p.school_id) AS schools
             FROM core_major m
             LEFT JOIN core_program p ON p.major_id = m.major_id
            WHERE m.category IS NULL
            GROUP BY m.name"""
    ):
        db_names[r["name"]] = {
            "name": r["name"],
            "program_rows": r["program_rows"],
            "levels": [x for x in (r["levels"] or "").split(",") if x],
            "schools": r["schools"],
            "school_samples": [],
        }
    con.close()

    reg_by_name = {r["name"]: r for r in registry["names"]}
    audit_by_name = {r["name"]: r for r in audit["non_official_all"]}
    source_rows = dict(db_names)
    source_rows.update(audit_by_name)
    missing = set(audit_by_name) - set(reg_by_name)
    if missing:
        raise SystemExit(f"审计台账中的名字未进入注册表: {sorted(missing)[:10]}")

    rows: list[dict[str, Any]] = []
    for name, arow in source_rows.items():
        reg = reg_by_name.get(name, {"classification": "", "school_samples": arow.get("school_samples", [])})
        cls, ev = classify(name, arow, reg, ug_classes, school_meta, voc_entries)
        if name not in audit_by_name:
            ev.append(evidence("database_only", "core_major.category IS NULL", "data/gaokao.db:core_major"))
        rows.append({
            "name": name,
            "classification": cls,
            "classification_source": (
                "official_vocational_catalog" if cls.endswith("_official")
                else "registry" if cls == "military_special"
                else "audit+database+name_pattern"
            ),
            "authority_status": "unverified",
            "program_rows": arow.get("program_rows"),
            "core_major_rows": major_rows.get(name, 0),
            "levels": arow.get("levels", []),
            "schools": arow.get("schools"),
            "school_samples": arow.get("school_samples", []),
            "evidence": ev,
            "note": CLASS_NOTES[cls],
        })
    rows.sort(key=lambda r: (r["classification"], -(r["program_rows"] or 0), r["name"]))
    counts = collections.Counter(r["classification"] for r in rows)
    program_rows = sum(r["program_rows"] or 0 for r in rows)
    core_major_rows = sum(r["core_major_rows"] for r in rows)

    if args.check:
        if not OUT_JSON.exists():
            raise SystemExit("分类台账尚未生成")
        old = load_json(OUT_JSON)
        if (old.get("total_names") != len(rows) or old.get("total_core_major_rows") != core_major_rows
                or old.get("classification_counts") != dict(counts.most_common())):
            raise SystemExit("分类台账与当前证据不一致，请重新生成")
        print(f"分类台账校验通过：{len(rows)} 名 / {core_major_rows} 个 core_major 行 / {program_rows} 个招生单元")
        return 0

    payload = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": "只解释 2026 本科目录外的招生名称；不是权威专业目录",
        "authority": "证据来自审计台账、活动库层次/院校字段、官方本科目录专业类；模式判断明确标注为本地规则",
        "rule": "禁止据此新增/改写专业、招生计划或引擎字段；职教名称待教育部职教目录核验",
        "source_audit": "data/audit/major_catalog_2026_name_audit.json",
        "source_registry": "data/registry/non_catalog_major_registry.json",
        "source_catalog": "data/registry/major_catalog_2026.json",
        "source_vocational_catalog": "data/registry/major_catalog_vocational.json",
        "total_names": len(rows),
        "total_core_major_rows": core_major_rows,
        "total_program_rows": program_rows,
        "classification_counts": dict(counts.most_common()),
        "names": rows,
    }
    OUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with OUT_CSV.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["name", "classification", "core_major_rows", "program_rows", "levels", "schools", "evidence", "note"])
        for r in rows:
            w.writerow([r["name"], r["classification"], r["core_major_rows"], r["program_rows"],
                        "/".join(r["levels"]), r["schools"], json.dumps(r["evidence"], ensure_ascii=False), r["note"]])
    print(f"分类台账已写入: {OUT_JSON.relative_to(ROOT)}")
    print(f"共 {len(rows)} 名 / {core_major_rows} 个 core_major 行 / {program_rows} 个招生单元；分类: {dict(counts.most_common())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
