"""P3：信息中心页只读数据层。

A/C 取自 P1 契约索引，B 取自 P2 独立参考层索引；B 不与 P1 的库内 B 重复展示。
只读 JSON 文件，不连业务库、不写任何文件。索引文件 mtime 变化时自动重载，
避免跨快照缓存旧结果。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
P1_INDEX = ROOT / "data" / "registry" / "info_cluster_index.json"
P2_INDEX = ROOT / "data" / "research" / "b_layer_index.json"

TOPICS: list[dict[str, str]] = [
    {"code": "school", "label": "院校认知", "desc": "办学身份、官网、学科评估、双高身份、社会评价趋势"},
    {"code": "major_heat", "label": "专业热度", "desc": "计划数、目录变化、选科要求变化等代理指标，不是就业率"},
    {"code": "employment_salary", "label": "就业与薪资", "desc": "落实率/升学率、毕业去向、薪资与第三方调研"},
    {"code": "fit_gate", "label": "适配与门槛", "desc": "当届选考、体检、单科/语种/口试与适合人群推导"},
    {"code": "other", "label": "其它高考信息", "desc": "投档线/位次、批次规则、一分一段、政策原文"},
]
TIERS = {"A": "权威", "B": "参考", "C": "未知"}
CACHE: dict[str, Any] = {"sig": None, "p1": None, "p2": None}


def _signature() -> tuple[Any, ...]:
    out: list[Any] = []
    for p in (P1_INDEX, P2_INDEX):
        if p.exists():
            st = p.stat()
            out.append((st.st_mtime_ns, st.st_size))
        else:
            out.append(None)
    return tuple(out)


def load_indexes() -> tuple[dict[str, Any], dict[str, Any]]:
    sig = _signature()
    if CACHE["sig"] == sig and CACHE["p1"] is not None and CACHE["p2"] is not None:
        return CACHE["p1"], CACHE["p2"]
    p1 = json.loads(P1_INDEX.read_text(encoding="utf-8")) if P1_INDEX.exists() else {"entries": []}
    p2 = json.loads(P2_INDEX.read_text(encoding="utf-8")) if P2_INDEX.exists() else {"entries": []}
    CACHE.update(sig=sig, p1=p1, p2=p2)
    return p1, p2


def topics_summary() -> dict[str, Any]:
    p1, p2 = load_indexes()
    a_counts: dict[str, int] = {}
    c_counts: dict[str, int] = {}
    for e in p1.get("entries", []):
        topic = e.get("topic")
        tier = e.get("source_tier")
        if tier == "A":
            a_counts[topic] = a_counts.get(topic, 0) + 1
        elif tier == "C":
            c_counts[topic] = c_counts.get(topic, 0) + 1
    b_counter: dict[str, int] = {}
    for e in p2.get("entries", []):
        topic = e.get("topic")
        if topic:
            b_counter[topic] = b_counter.get(topic, 0) + 1
    rows = []
    for t in TOPICS:
        rows.append({
            **t,
            "counts": {
                "A": a_counts.get(t["code"], 0),
                "B": b_counter.get(t["code"], 0),
                "C": c_counts.get(t["code"], 0),
            },
        })
    return {
        "generated_at": max(
            str(p1.get("generated_at") or ""),
            str(p2.get("generated_at") or ""),
        ),
        "topics": rows,
        "policy": ("A=官方原件过闸；B=独立参考层，非权威且不与 A 层比较；"
                   "C=未知，明确写「我们不知道」。B 层取自独立参考索引，不重复展示库内 B。"),
    }


def _verified(entry: dict[str, Any], tier: str) -> str | None:
    if tier == "B":
        return entry.get("collected_at")
    return entry.get("verified_at") or entry.get("collected_at")


def sanitize(entry: dict[str, Any], tier: str) -> dict[str, Any]:
    """把索引条目压成前端可展示字段，不输出原始大段 snippet。"""
    item: dict[str, Any] = {
        "cluster_key": entry.get("cluster_key"),
        "title": entry.get("source_title") or entry.get("cluster_key") or "未命名记录",
        "source_title": entry.get("source_title"),
        "source_url": entry.get("source_url"),
        "source_type": entry.get("source_type"),
        "source_id": entry.get("source_id"),
        "grad_year": entry.get("grad_year"),
        "level_scope": entry.get("level_scope"),
        "sample_n": entry.get("sample_n") or entry.get("row_count"),
        "sample_note": entry.get("sample_note") or (
            f"聚合 {entry['row_count']} 行" if entry.get("row_count") else "未披露"),
        "confidence": entry.get("confidence"),
        "verified_at": entry.get("verified_at") or (entry.get("collected_at") if tier == "B" else None),
        "collected_at": entry.get("collected_at"),
        "note": entry.get("note") or "",
        "display_state": entry.get("display_state"),
        "display_policy": entry.get("display_policy"),
        "reference_only": entry.get("reference_only"),
        "non_authoritative": entry.get("non_authoritative"),
        "comparable_to_authoritative": entry.get("comparable_to_authoritative"),
        "engine_eligible": entry.get("engine_eligible"),
        "row_count": entry.get("row_count"),
    }
    policy = entry.get("display_policy") or ""
    if tier == "B":
        if policy == "trend_only_no_cross_school":
            item["value"] = None
            item["unit"] = None
            item["value_note"] = "仅同校趋势，不展示绝对值；不可与权威值比较"
        elif "reference_value" in entry:
            item["value"] = entry.get("reference_value")
            item["unit"] = entry.get("unit")
            item["value_note"] = "参考值（非权威，不可与权威值比较）"
        else:
            item["value"] = None
            item["unit"] = None
            item["value_note"] = "定性参考，无数值"
    elif tier == "C":
        item["value"] = None
        item["unit"] = None
        item["unknown_reason"] = entry.get("note") or "库内没有可核验的公开数据"
    else:
        item["value"] = None
        item["unit"] = None
        item["value_note"] = "聚合索引只展示来源与覆盖，不展示未回查的数值"
    return item


def entries(topic: str, tier: str, limit: int = 12, offset: int = 0) -> dict[str, Any]:
    if topic not in {t["code"] for t in TOPICS}:
        raise ValueError(f"未知主题: {topic}")
    if tier not in TIERS:
        raise ValueError(f"未知层次: {tier}")
    p1, p2 = load_indexes()
    source = p2 if tier == "B" else p1
    rows = [e for e in source.get("entries", [])
            if e.get("topic") == topic and e.get("source_tier") == tier]
    # A 层优先展示权威态；C 层优先展示待核实/未知；B 层保持来源顺序。
    if tier == "A":
        rows.sort(key=lambda e: (e.get("display_state") != "authoritative",
                                 str(e.get("cluster_key") or "")))
    elif tier == "C":
        rows.sort(key=lambda e: (e.get("display_state") != "pending_verification",
                                 str(e.get("cluster_key") or "")))
    page = rows[offset:offset + limit]
    return {
        "topic": topic,
        "tier": tier,
        "total": len(rows),
        "offset": offset,
        "limit": limit,
        "items": [sanitize(e, tier) for e in page],
    }


def snapshot(limit: int = 8) -> dict[str, Any]:
    """给自包含 HTML 原型用的精简快照：五主题 × 三层各取前 N 条。"""
    p1, p2 = load_indexes()
    out: dict[str, Any] = {
        "generated_at": p2.get("generated_at") or p1.get("generated_at"),
        "policy": ("A 权威 / B 参考 / C 未知三层不混算；B 层非权威且与 A 层不可比较；"
                   "C 层明写「我们不知道」。"),
        "topics": [],
    }
    for t in TOPICS:
        block: dict[str, Any] = {**t, "tiers": {}}
        for tier in ("A", "B", "C"):
            block["tiers"][tier] = entries(t["code"], tier, limit=limit)
        out["topics"].append(block)
    return out
