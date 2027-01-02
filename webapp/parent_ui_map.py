"""家长问答 ↔ 界面功能对账台账：把 101 条标准问题映射到真实可操作的界面功能。

设计原则：
  - 只登记**界面上确实存在**的操作路径，不写「计划中」的功能；缺口单独放 suggested_feature。
  - 与 `parent_qa.QUESTION_BANK` 同源对齐：题库新增/删改时，对账台账必须同步，否则自检报错。
  - 所有功能 URL 必须是本项目已注册的路由/视图锚点。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MAP_PATH = ROOT / "data" / "registry" / "parent_qa_ui_map.json"
COVERAGES = ("direct", "partial", "qa_only", "gap")
COVERAGE_LABELS = {
    "direct": "界面直接可答",
    "partial": "界面给数据/口径 + 问答补全",
    "qa_only": "仅规则问答 + 官方原文",
    "gap": "库内无记录（如实答不知道）",
}

_DOC: dict[str, Any] | None = None


def _load() -> dict[str, Any]:
    global _DOC
    if _DOC is None:
        _DOC = json.loads(MAP_PATH.read_text(encoding="utf-8"))
    return _DOC


def catalog() -> list[dict[str, Any]]:
    return list(_load()["meta"]["function_catalog"])


def _bank_items() -> dict[str, dict[str, Any]]:
    import parent_qa
    return {it["id"]: it for it in parent_qa.QUESTION_BANK}


def consistency_errors() -> list[str]:
    """自检：题号集合、覆盖度枚举、功能编号与路由合法性。"""
    doc = _load()
    bank = _bank_items()
    errs: list[str] = []
    items = doc["items"]
    ids = [it["id"] for it in items]
    if len(ids) != len(set(ids)):
        errs.append("对账台账存在重复题号")
    if set(ids) != set(bank):
        errs.append(f"题号与题库不一致：缺 {sorted(set(bank) - set(ids))}，多 {sorted(set(ids) - set(bank))}")
    funcs = {f["id"]: f for f in catalog()}
    for it in items:
        if it["coverage"] not in COVERAGES:
            errs.append(f"{it['id']} 覆盖度非法：{it['coverage']}")
        if not it.get("functions"):
            errs.append(f"{it['id']} 未登记任何界面功能")
        for fid in it.get("functions", []):
            if fid not in funcs:
                errs.append(f"{it['id']} 引用不存在的功能编号：{fid}")
    declared = doc["meta"].get("summary", {})
    actual = summary()["by_coverage"]
    for k, v in actual.items():
        if declared.get(k) != v:
            errs.append(f"summary.{k} 与实际不符：声明 {declared.get(k)}，实际 {v}")
    if declared.get("total") != len(items):
        errs.append("summary.total 与实际条数不符")
    return errs


def summary() -> dict[str, Any]:
    doc = _load()
    counts = {k: 0 for k in COVERAGES}
    by_cat: dict[str, dict[str, Any]] = {}
    bank = _bank_items()
    for it in doc["items"]:
        counts[it["coverage"]] += 1
        cat = bank.get(it["id"], {}).get("category", "未分类")
        c = by_cat.setdefault(cat, {"total": 0, **{k: 0 for k in COVERAGES}})
        c["total"] += 1
        c[it["coverage"]] += 1
    total = len(doc["items"])
    return {
        "total": total,
        "by_coverage": counts,
        "by_coverage_label": {k: COVERAGE_LABELS[k] for k in COVERAGES},
        "ui_operable": counts["direct"] + counts["partial"],
        "ui_operable_ratio": round((counts["direct"] + counts["partial"]) / total, 4) if total else 0,
        "by_category": by_cat,
        "function_count": len(catalog()),
        "definitions": doc["meta"]["coverage_definitions"],
    }


def rows(category: str = "", coverage: str = "", q: str = "") -> list[dict[str, Any]]:
    """返回 joins 题库后的逐题映射行，供界面筛选与导出审计视图。"""
    doc = _load()
    bank = _bank_items()
    funcs = {f["id"]: f for f in catalog()}
    q = (q or "").strip()
    out: list[dict[str, Any]] = []
    for it in doc["items"]:
        b = bank.get(it["id"], {})
        if category and b.get("category") != category:
            continue
        if coverage and it["coverage"] != coverage:
            continue
        if q:
            blob = " ".join([
                it["id"], b.get("question", ""), b.get("category", ""),
                it.get("ui_operation", ""), it.get("basis", ""), it.get("suggested_feature", ""),
                " ".join(b.get("aliases") or []),
                " ".join(funcs[fid]["label"] for fid in it.get("functions", []) if fid in funcs),
            ])
            if q not in blob:
                continue
        out.append({
            "id": it["id"],
            "question": b.get("question", ""),
            "category": b.get("category", ""),
            "answer_type": b.get("answer_type", ""),
            "alias_count": len(b.get("aliases") or []),
            "coverage": it["coverage"],
            "coverage_label": COVERAGE_LABELS.get(it["coverage"], ""),
            "functions": [funcs[fid] for fid in it.get("functions", []) if fid in funcs],
            "ui_operation": it.get("ui_operation", ""),
            "basis": it.get("basis", ""),
            "suggested_feature": it.get("suggested_feature", ""),
        })
    return out


def coverage_report(category: str = "", coverage: str = "", q: str = "",
                    include_catalog: bool = False) -> dict[str, Any]:
    matched = rows(category=category, coverage=coverage, q=q)
    out: dict[str, Any] = {
        "summary": summary(),
        "total_matched": len(matched),
        "rows": matched,
        "consistency_errors": consistency_errors(),
    }
    if include_catalog:
        out["function_catalog"] = catalog()
    return out
