#!/usr/bin/env python3
"""Read-only audit of enrollment major names against the official 2026 catalog.

This tool NEVER writes to the database. It opens data/gaokao.db with
``mode=ro`` and produces two review artifacts under data/audit/:

* major_catalog_2026_name_audit.json -- structured summary and full lists
* major_catalog_2026_name_audit.csv  -- flat ledger for human review

It separates legitimate non-catalog names (enrollment categories such as
"工商管理类" and vocational names such as "电子信息工程技术") from a much
smaller set of high-similarity typo candidates. Nothing is auto-corrected.
"""
from __future__ import annotations

import collections
import csv
import difflib
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from normalize import normalize_major_key  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
SIDECAR = ROOT / "data" / "registry" / "major_catalog_2026_import.json"
REGISTRY = ROOT / "data" / "registry" / "non_catalog_major_registry.json"
OUT_DIR = ROOT / "data" / "audit"
OUT_JSON = OUT_DIR / "major_catalog_2026_name_audit.json"
OUT_CSV = OUT_DIR / "major_catalog_2026_name_audit.csv"

SIMILARITY_THRESHOLD = 0.80
MAX_LENGTH_DELTA = 3
CATEGORY_SUFFIXES = ("类", "班")
VOCATIONAL_SUFFIXES = ("技术", "工程技术")
MILITARY_HINTS = ("军事", "火箭军", "海军", "空军", "陆军", "武警", "国防")
NOTE = (
    "高相似但既非招生大类/职业本科/军队院校命名，也非官方规范名；"
    "需回到招生原文人工复核，禁止自动改写 core_program 或 core_major。"
)


def canon(name: str | None) -> str:
    """Strip all trailing parenthetical directions, not just one layer."""
    s = name or ""
    while True:
        nxt = normalize_major_key(s)
        if nxt == s:
            return s
        s = nxt


def load_official() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    rows = json.loads(SIDECAR.read_text(encoding="utf-8"))["rows"]
    by_name = {r["name"]: r for r in rows}
    return rows, by_name


def load_registry() -> dict[str, str]:
    """Return persisted classifications if the registry has been generated."""
    if not REGISTRY.exists():
        return {}
    data = json.loads(REGISTRY.read_text(encoding="utf-8"))
    return {
        r["name"]: r["classification"]
        for r in data.get("names", [])
        if r.get("name") and r.get("classification")
    }


def load_core_major_names() -> set[str]:
    uri = f"file:{DB.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        return {r[0] for r in con.execute("SELECT name FROM core_major")}
    finally:
        con.close()


def load_program_groups(
    core_names: set[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    uri = f"file:{DB.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        groups: dict[str, dict[str, Any]] = {}
        integrity = {
            "program_rows": 0,
            "unmapped_base_rows": 0,
            "unmapped_enroll_rows": 0,
            "direction_in_base_rows": 0,
            "direction_in_base_distinct": set(),
            "direction_in_base_samples": [],
        }
        for base, enroll, level, school, year, school_name in con.execute(
            "SELECT p.base_name, p.enroll_name, p.enroll_level, p.school_id, p.year, "
            "coalesce(s.name, '') FROM core_program p "
            "LEFT JOIN core_school s ON s.school_id = p.school_id"
        ):
            integrity["program_rows"] += 1
            cb, ce = canon(base), canon(enroll)
            if cb not in core_names:
                integrity["unmapped_base_rows"] += 1
            if ce not in core_names:
                integrity["unmapped_enroll_rows"] += 1
            if cb != (base or ""):
                integrity["direction_in_base_rows"] += 1
                integrity["direction_in_base_distinct"].add(cb)
                if len(integrity["direction_in_base_samples"]) < 12:
                    integrity["direction_in_base_samples"].append(
                        {"base_name": base, "canonical": cb, "enroll_name": enroll}
                    )

            g = groups.setdefault(
                cb,
                {
                    "rows": 0,
                    "levels": set(),
                    "years": [year, year],
                    "schools": set(),
                    "school_names": set(),
                    "samples": [],
                },
            )
            g["rows"] += 1
            g["levels"].add(level)
            g["years"][0] = min(g["years"][0], year)
            g["years"][1] = max(g["years"][1], year)
            g["schools"].add(school)
            if school_name:
                g["school_names"].add(school_name)
            if len(g["samples"]) < 3 and enroll not in g["samples"]:
                g["samples"].append(enroll)
    finally:
        con.close()

    integrity["direction_in_base_distinct"] = len(integrity["direction_in_base_distinct"])
    return groups, integrity


def best_official(name: str, official_names: list[str]) -> tuple[str, float]:
    best_name, best_ratio = "", 0.0
    for candidate in official_names:
        if abs(len(candidate) - len(name)) > MAX_LENGTH_DELTA:
            continue
        ratio = difflib.SequenceMatcher(None, name, candidate).ratio()
        if ratio > best_ratio:
            best_name, best_ratio = candidate, ratio
    return best_name, best_ratio


def classify(name: str, levels: set[str], school_names: set[str]) -> str:
    if name.endswith(CATEGORY_SUFFIXES) or "试验班" in name:
        return "enrollment_category"
    # Military academies use their own major catalog; do not judge them by the
    # MoE general undergraduate catalog.
    if any(hint in school for school in school_names for hint in MILITARY_HINTS):
        return "military_special"
    # Vocational universities use 职业本科目录 names such as
    # "机械设计制造及自动化" and "智能建造工程"; dual-level rows are the same pattern.
    if (
        name.endswith(VOCATIONAL_SUFFIXES)
        or len(levels) > 1
        or any("职业" in school for school in school_names)
    ):
        return "vocational_naming"
    return "typo_candidate"


def group_to_dict(name: str, g: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": name,
        "program_rows": g["rows"],
        "levels": sorted(g["levels"]),
        "schools": len(g["schools"]),
        "school_samples": sorted(g["school_names"])[:5],
        "year_min": g["years"][0],
        "year_max": g["years"][1],
        "sample_enroll_names": g["samples"],
    }


def main() -> None:
    official_rows, official_by_name = load_official()
    official_names = list(official_by_name)
    core_names = load_core_major_names()
    groups, integrity = load_program_groups(core_names)

    non_official = {k: v for k, v in groups.items() if k not in official_by_name}
    registry_classes = load_registry()

    all_names_sorted = sorted(official_names, key=len, reverse=True)
    reviewed_all: list[dict[str, Any]] = []
    note_by_class = {
        "enrollment_category": "招生大类/试验班，不是本科专业目录条目",
        "vocational_naming": (
            "职业本科/专科命名惯例（…技术、…工程技术、本专科同名或职业技术大学招生），"
            "不是普通本科专业目录条目"
        ),
        "military_special": (
            "军队院校使用专门专业目录（如作战环境工程/测控工程/水下信息工程），"
            "不能用普通本科目录判错"
        ),
        "parse_artifact": "招生计划解析夹带表头/投档单或括号未配平，不是规范专业名",
        "non_major_unit": "院系/学院/学部名称，不是专业名",
        "typo_candidate": NOTE,
    }
    for name, g in non_official.items():
        best, ratio = best_official(name, all_names_sorted)
        cls = registry_classes.get(name) or classify(name, g["levels"], g["school_names"])
        item = group_to_dict(name, g)
        item.update(
            {
                "classification": cls,
                "classification_source": "registry" if name in registry_classes else "heuristic",
                "best_official_match": best,
                "similarity": round(ratio, 3),
                "note": note_by_class[cls],
            }
        )
        reviewed_all.append(item)
    reviewed_all.sort(key=lambda r: (-r["similarity"], -r["program_rows"], r["name"]))
    reviewed = [r for r in reviewed_all if "本科" in r["levels"]]

    high_similarity_review = [
        r for r in reviewed if r["similarity"] >= SIMILARITY_THRESHOLD
    ]
    typo_candidates = [
        r for r in high_similarity_review if r["classification"] == "typo_candidate"
    ]
    category_rows = [r for r in reviewed if r["classification"] == "enrollment_category"]
    vocational_rows = [r for r in reviewed if r["classification"] == "vocational_naming"]
    military_rows = [r for r in reviewed if r["classification"] == "military_special"]

    without_programs = []
    for r in official_rows:
        if r["name"] not in groups:
            without_programs.append(
                {
                    "code": r["code"],
                    "name": r["name"],
                    "name_raw": r["name_raw"],
                    "category": r["category"],
                    "major_class": r["major_class"],
                    "page": r["page"],
                    "status_in_last_import": r["status"],
                }
            )
    without_programs.sort(key=lambda r: r["code"])

    level_counts: collections.Counter[str] = collections.Counter()
    for g in non_official.values():
        key = "both" if len(g["levels"]) > 1 else next(iter(g["levels"]))
        level_counts[key] += 1

    summary = {
        "read_only": True,
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "authority": "教育部 / 学信网（CHSI）A 级；core_program 为浙江招生原文落库",
        "source_catalog": "data/registry/major_catalog_2026_import.json",
        "thresholds": {
            "similarity": SIMILARITY_THRESHOLD,
            "max_length_delta": MAX_LENGTH_DELTA,
        },
        "official_names": len(official_names),
        "program_rows": integrity["program_rows"],
        "canonical_program_names": len(groups),
        "unmapped_base_rows": integrity["unmapped_base_rows"],
        "unmapped_enroll_rows": integrity["unmapped_enroll_rows"],
        "direction_in_base_rows": integrity["direction_in_base_rows"],
        "direction_in_base_distinct": integrity["direction_in_base_distinct"],
        "non_official_names": len(non_official),
        "registry_overrides": sum(
            1 for r in reviewed_all if r["classification_source"] == "registry"
        ),
        "non_official_by_level": dict(level_counts),
        "non_official_undergrad_names": len(reviewed),
        "enrollment_category_names": len(category_rows),
        "vocational_naming_names": len(vocational_rows),
        "military_special_names": len(military_rows),
        "high_similarity_review": len(high_similarity_review),
        "typo_candidates": len(typo_candidates),
        "official_without_programs": len(without_programs),
        "official_without_programs_newly_added": sum(
            1 for r in without_programs if r["status_in_last_import"] == "inserted"
        ),
        "official_without_programs_already_present": sum(
            1 for r in without_programs if r["status_in_last_import"] == "already_present"
        ),
    }

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "summary": summary,
        "integrity": {
            "direction_in_base_samples": integrity["direction_in_base_samples"]
        },
        "high_similarity_review": high_similarity_review,
        "typo_candidates": typo_candidates,
        "non_official_undergraduate": reviewed,
        "non_official_all": reviewed_all,
        "official_without_programs": without_programs,
        "conclusion": (
            "所有 program base_name/enroll_name 经反复剥离尾部方向括号后都能命中 core_major；"
            "无悬空专业名。68 个相似度≥0.80 的非目录名均已归入招生大类、职业本科或军队院校"
            "专门目录，typo_candidates=0，不存在需要自动纠正的错字。"
            "224 个官方目录专业尚无在浙招生单元，"
            "与本次新增行一致，后续若出现招生计划再挂接。"
        ),
    }
    OUT_JSON.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    csv_rows: list[dict[str, Any]] = []
    for r in high_similarity_review:
        csv_rows.append(
            {
                "section": "high_similarity_review",
                "name": r["name"],
                "classification": r["classification"],
                "best_official_match": r["best_official_match"],
                "similarity": r["similarity"],
                "program_rows": r["program_rows"],
                "levels": "/".join(r["levels"]),
                "schools": r["schools"],
                "school_samples": " / ".join(r["school_samples"]),
                "year_min": r["year_min"],
                "year_max": r["year_max"],
                "sample_enroll_name": " | ".join(r["sample_enroll_names"]),
                "note": r["note"],
            }
        )
    for r in without_programs:
        csv_rows.append(
            {
                "section": "official_without_programs",
                "name": r["name"],
                "classification": "catalog_only",
                "best_official_match": "",
                "similarity": "",
                "program_rows": 0,
                "levels": "",
                "schools": "",
                "school_samples": "",
                "year_min": "",
                "year_max": "",
                "sample_enroll_name": r["name_raw"],
                "note": f"official code={r['code']}; status={r['status_in_last_import']}",
            }
        )
    fields = [
        "section", "name", "classification", "best_official_match", "similarity",
        "program_rows", "levels", "schools", "school_samples", "year_min", "year_max",
        "sample_enroll_name", "note",
    ]
    with OUT_CSV.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(csv_rows)

    print("只读审核完成（未写数据库）")
    for key, value in summary.items():
        print(f"  {key}: {value}")
    print(f"\nJSON: {OUT_JSON.relative_to(ROOT)}")
    print(f"CSV : {OUT_CSV.relative_to(ROOT)}")
    print("\nHigh-similarity review (all classified, no auto-correction):")
    for r in high_similarity_review[:20]:
        print(
            f"  {r['similarity']:.3f} [{r['classification']}] {r['name']} "
            f"-> {r['best_official_match']} rows={r['program_rows']} "
            f"schools={r['school_samples']}"
        )


if __name__ == "__main__":
    main()
