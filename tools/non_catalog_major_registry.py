#!/usr/bin/env python3
"""Generate the governed registry of names outside the MoE 2026 catalog.

The registry is explanatory only: it stops the name audit from misclassifying
vocational, military, enrollment-category, or parse-artifact names as typos.
It never authorizes data creation and never writes to the database.
"""
from __future__ import annotations

import collections
import json
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
AUDIT = ROOT / "data" / "audit" / "major_catalog_2026_name_audit.json"
OUT = ROOT / "data" / "registry" / "non_catalog_major_registry.json"

# Explicit human-reviewed overrides for names the heuristic pass could not
# classify. Keys are canonical names from the audit ledger.
OVERRIDES: dict[str, str] = {
    # 招生计划 OCR/正文解析夹带了「投档单」或括号未配平，不是规范专业名。
    "自动化(机器人方向))": "parse_artifact",
    "数学与应用数学(中外合作办学)(中美合作,精算科学与风险管理)投档单": "parse_artifact",
    "机械设计制造及其自动化(中外合作办学)(中美双学位、机器人方向)投档": "parse_artifact",
    "会计学(会计学、会计学(注册会计师)、财管)": "parse_artifact",
    "光电信息科学与工程(含光电芯片、先进光学设计与智能制造方向)投档单": "parse_artifact",
    "农学(含农学、农学(功能农业方向))": "parse_artifact",
    "数据科学与大数据技术(中软国际华为云学院大数据分析应用特色班)投档": "parse_artifact",
    "新闻传播学类(含融合新闻、策略传播、大数据与智能媒体特色方向)投档": "parse_artifact",
    "机械设计制造及其自动化(中外合作办学)(与德国汉堡应用技术大学合作": "parse_artifact",
    "机械设计制造及其自动化(中外合作办学)(中南大学邓迪国际学院)投档单": "parse_artifact",
    "电气工程及其自动化(新能源电力方向))": "parse_artifact",
    "计算机科学与技术(中软国际华为云学院大数据技术与应用特色班)投档单": "parse_artifact",
    "软件工程(智能软件开发、智能设备开发、自动化测试开发、移动互联网": "parse_artifact",
    # 院系/学院名被当成专业名。
    "理工学院": "non_major_unit",
    "商学院": "non_major_unit",
    "文学与社会科学院": "non_major_unit",
    # 网络空间部队信息工程大学使用军队院校专门目录。
    "密码工程": "military_special",
    "反无人技术与指挥": "military_special",
    "密码学": "military_special",
    # 专科/职业本科命名，不属于普通本科专业目录。
    "中医骨伤": "vocational_naming",
    "治安管理": "vocational_naming",
    "出版商务": "vocational_naming",
    "心理健康教育": "vocational_naming",
    "小学道德与法治教育": "vocational_naming",
    "宠物医疗": "vocational_naming",
}

CLASS_NOTES = {
    "enrollment_category": "招生大类/试验班，不是本科专业目录条目",
    "vocational_naming": "职业本科/专科命名，不属于普通本科专业目录",
    "military_special": "军队院校专门目录，不能用普通本科目录判错",
    "parse_artifact": "招生计划解析夹带表头/投档单或括号未配平，不是规范专业名",
    "non_major_unit": "院系/学院/学部名称，不是专业名",
    "typo_candidate": "需人工核对的疑似错字（本注册表应为 0）",
}


def main() -> None:
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    source_rows: list[dict[str, Any]] = audit["non_official_all"]
    known = {r["name"] for r in source_rows}

    missing = sorted(set(OVERRIDES) - known)
    if missing:
        raise SystemExit(f"人工覆写项不在审计台账中，拒绝生成: {missing}")

    names: list[dict[str, Any]] = []
    for r in source_rows:
        name = r["name"]
        cls = OVERRIDES.get(name, r["classification"])
        names.append(
            {
                "name": name,
                "classification": cls,
                "classification_source": "manual_override" if name in OVERRIDES else "audit",
                "program_rows": r.get("program_rows"),
                "levels": r.get("levels", []),
                "schools": r.get("schools"),
                "school_samples": r.get("school_samples", []),
                "year_min": r.get("year_min"),
                "year_max": r.get("year_max"),
                "best_official_match": r.get("best_official_match"),
                "similarity": r.get("similarity"),
                "note": CLASS_NOTES[cls],
            }
        )
    names.sort(key=lambda r: (-r["similarity"], r["name"]))

    counts = collections.Counter(r["classification"] for r in names)
    if counts.get("typo_candidate", 0):
        leftovers = [r["name"] for r in names if r["classification"] == "typo_candidate"]
        raise SystemExit(f"仍有未归类疑似错字，拒绝生成: {leftovers[:20]}")

    payload = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_audit": str(AUDIT.relative_to(ROOT)).replace("\\", "/"),
        "authority": "分类依据为校方招生原文与院校类型；本表不是权威专业目录",
        "purpose": "防止把招生大类、职业本科、军队院校专业和解析噪声误判成错字",
        "rule": "只用于解释与风控；禁止据此新增/改写任何专业或招生数据",
        "total": len(names),
        "classification_counts": dict(counts.most_common()),
        "names": names,
    }
    OUT.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"注册表已写入: {OUT.relative_to(ROOT)}")
    print(f"共 {len(names)} 个目录外规范名；分类: {dict(counts.most_common())}")


if __name__ == "__main__":
    main()
