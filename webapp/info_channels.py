"""信息聚类 · 分渠道只读数据层。

把 P1 权威/未知索引与 P2 独立参考层索引重新按「渠道」组织：
  - 官方渠道：主管机构/考试院、院校专业基础库、招生章程、校方就业报告；
  - 其他渠道：第三方调研薪酬、社会评价榜单、定性整理与问卷；
  - 未知缺口：未采集/未核验/待核实，明写「我们不知道」。

铁律：
  - 只读取 JSON 索引，不连业务库、不写任何文件；
  - P1 的 B 层不再展示（与 P2 重复），B 层一律取 P2 独立参考索引；
  - B 层 engine_eligible=false 且不与 A 层比较；C 层不输出数值；
  - 索引或摘要文件 mtime/size 变化时自动失效缓存，避免跨快照陈旧。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import info_center

ROOT = Path(__file__).resolve().parents[1]
DIGEST = ROOT / "data" / "research" / "info_cluster_digest_latest.json"

CHANNELS: list[dict[str, str]] = [
    {"code": "authority", "label": "主管机构 / 考试院", "short": "考试院",
     "desc": "教育部院校名单、浙江考试院投档线与批次规则、学科评估等主管机构公开数据。",
     "policy": "官方原件口径；字段缺失按「不足」显示，不用其它来源补齐。"},
    {"code": "school_base", "label": "院校与专业基础库", "short": "基础库",
     "desc": "院校身份、专业目录、计划、选考要求、学费与办学地点等已入库基础字段。",
     "policy": "只展示来源与覆盖；聚合索引没有回查的数值不在此页出现。"},
    {"code": "charter", "label": "招生章程与硬约束", "short": "章程",
     "desc": "招生章程原文、单科/性别/语种/体检等校级与专业级条款。",
     "policy": "条款按作用域展示；判不出作用域的不落成硬约束。"},
    {"code": "school_report", "label": "校方就业质量报告", "short": "就业报告",
     "desc": "校方就业质量报告原件、已过闸指标，以及官方原件中未过口径闸门的候选。",
     "policy": "A 层为已过闸指标；B 层为官方原件但未过闸，保留拒收原因，不与 A 层比较。"},
    {"code": "third_party", "label": "第三方调研与薪酬", "short": "第三方",
     "desc": "第三方薪酬调研、问卷与转载整理；仅作背景参考。",
     "policy": "非官方调研，不进方案引擎，不与权威值比较。"},
    {"code": "reputation", "label": "社会评价与榜单", "short": "社会评价",
     "desc": "D 级社会评价等榜单类信息，只做同校年度趋势观察。",
     "policy": "不暴露绝对分数、不跨校排序、不冒充官方就业指标。"},
    {"code": "other_ref", "label": "定性整理与问卷", "short": "整理/问卷",
     "desc": "专业→职业定性整理；问卷渠道当前未开展，条目数为 0。",
     "policy": "定性信息不是就业率；未开展就不编造样本。"},
    {"code": "gap", "label": "未知与待核实", "short": "未知缺口",
     "desc": "未采集、未核验、库内值与候选冲突等待核实信息。",
     "policy": "明确写「我们不知道」；不用同校、同类校或第三方值顶替。"},
]
CHANNEL_CODES = {c["code"] for c in CHANNELS}
CHANNEL_BY_CODE = {c["code"]: c for c in CHANNELS}
TOPIC_CODES = {t["code"] for t in info_center.TOPICS}

# 官方主管机构/考试院来源表。
AUTHORITY_TABLES = {
    "ref_moe_school_list", "ref_discipline_eval", "admit_control_line",
    "admit_score_rank", "admit_record", "ref_admission_mode", "ref_special_rule",
}
# 招生章程与作用域条款。
CHARTER_TABLES = {
    "school_charter", "charter_clause", "charter_scoped_clause", "school_physical_rule",
}
# 校方就业报告指标与专业就业映射。
REPORT_TABLES = {
    "ref_employment_metric", "ref_major_employment", "ref_major_target",
    "ref_employment_indicator",
}
# 其余官方基础库表归院校与专业基础库；未列出的表也按基础库处理。

TABLE_LABEL = {
    "ref_moe_school_list": "教育部院校名单",
    "ref_discipline_eval": "学科评估",
    "admit_control_line": "批次控制线",
    "admit_score_rank": "投档分与位次",
    "admit_record": "录取记录",
    "ref_admission_mode": "招生方式",
    "ref_special_rule": "特殊规则",
    "school_charter": "招生章程",
    "charter_clause": "全校级条款",
    "charter_scoped_clause": "专业级条款",
    "school_physical_rule": "体检规则",
    "ref_employment_metric": "校级就业指标",
    "ref_major_employment": "专业就业映射",
    "ref_major_target": "专业去向",
    "ref_employment_indicator": "指标字典",
    "core_school": "院校主数据",
    "core_program": "在招专业",
    "core_subject_req": "专业选考要求",
    "core_program_subject": "专业选考明细",
    "core_major": "本科专业目录",
    "ref_major_catalog_vocational": "职教专业目录",
    "school_location": "办学地点",
    "school_fee_range": "学费区间",
    "ref_school_website_decision": "官网决策",
    "ref_dual_high_plan": "双高计划",
    "ref_school_reputation": "社会评价榜单（校级）",
    "ref_discipline_reputation": "社会评价榜单（学科级）",
    "cached_physical_gate": "体检判定缓存",
    "ref_civil_servant_rule": "考公规则",
    "ref_physical_rule": "体检规则字典",
}
SOURCE_LABEL = {
    "official_gate_reject": "官方原件未过闸",
    "school_reputation": "社会评价榜单",
    "major_outlook": "专业职业定性整理",
    "occupation_salary": "第三方薪酬",
    "survey": "自有问卷",
}
STATE_LABEL = {
    "authoritative": "已过闸",
    "reference": "参考",
    "insufficient": "字段不足",
    "pending_verification": "待核实",
    "unknown": "未知",
}
# 权威源铁律：第三方转载不得顶替官方原件。索引里若把转载标成 A，
# 只在本页展示层降为 B，并在卡片上写明原因；不改底层索引或业务库。
THIRD_PARTY_HOSTS = (
    "huaue.com", "eol.cn", "wenku.baidu.com", "baijiahao", "mp.weixin.qq.com",
)

TIER_LABEL = {"A": "权威层", "B": "参考层", "C": "未知层"}
TIER_ORDER = {"A": 0, "B": 1, "C": 2}
STATE_ORDER = {
    "authoritative": 0, "reference": 1, "insufficient": 2,
    "pending_verification": 3, "unknown": 4,
}

CACHE: dict[str, Any] = {"sig": None, "rows": None, "summary": None, "digest": None}


def _sig() -> tuple[Any, ...]:
    out: list[Any] = []
    for p in (info_center.P1_INDEX, info_center.P2_INDEX, DIGEST):
        if p.exists():
            st = p.stat()
            out.append((st.st_mtime_ns, st.st_size))
        else:
            out.append(None)
    return tuple(out)


def digest() -> dict[str, Any]:
    """周期摘要：只读 JSON，不运行发现、不抓站。"""
    sig = _sig()
    if CACHE["sig"] == sig and CACHE["digest"] is not None:
        return CACHE["digest"]  # type: ignore[return-value]
    doc: dict[str, Any] = {}
    if DIGEST.exists():
        try:
            doc = json.loads(DIGEST.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            doc = {}
    snap = doc.get("snapshot") or {}
    disc = doc.get("discovery") or {}
    out = {
        "generated_at": doc.get("generated_at"),
        "changes": doc.get("changes") or [],
        "metric_rows": snap.get("ref_employment_metric"),
        "gate_rows": snap.get("gate_rows"),
        "candidate_rows": snap.get("candidate_rows"),
        "new_candidates": disc.get("new_candidates", snap.get("new_candidates", 0)),
        "candidate_schools": disc.get("candidate_schools", snap.get("candidate_schools", 0)),
        "blocked_by_category": snap.get("blocked_by_category") or {},
        "policy": doc.get("policy") or "",
    }
    CACHE["digest"] = out
    return out


def _table_of(entry: dict[str, Any]) -> str:
    key = str(entry.get("cluster_key") or "")
    parts = key.split(":")
    return parts[1] if len(parts) > 1 else ""


def classify(entry: dict[str, Any], from_p2: bool = False) -> tuple[str, str, str]:
    """返回 (channel_code, source_group, source_kind)。"""
    table = _table_of(entry)
    if from_p2:
        sid = str(entry.get("source_id") or "")
        if sid == "official_gate_reject":
            return "school_report", SOURCE_LABEL[sid], "official_school"
        if sid == "school_reputation":
            return "reputation", SOURCE_LABEL[sid], "third_party"
        if sid == "occupation_salary":
            return "third_party", SOURCE_LABEL[sid], "third_party"
        if sid == "major_outlook":
            return "other_ref", SOURCE_LABEL[sid], "derived"
        if sid == "survey":
            return "other_ref", SOURCE_LABEL.get(sid, sid), "survey"
        return "other_ref", sid or "其它参考", str(entry.get("source_type") or "")
    tier = str(entry.get("source_tier") or "A")
    if tier == "C":
        return "gap", TABLE_LABEL.get(table, table or "未知来源"), "unknown"
    if table in REPORT_TABLES:
        return "school_report", TABLE_LABEL[table], "official_school"
    if table in AUTHORITY_TABLES:
        return "authority", TABLE_LABEL[table], "official_edu"
    if table in CHARTER_TABLES:
        return "charter", TABLE_LABEL[table], "official_edu"
    return "school_base", TABLE_LABEL.get(table, table or "基础数据"), "official_edu"


def load_rows() -> list[dict[str, Any]]:
    sig = _sig()
    if CACHE["sig"] == sig and CACHE["rows"] is not None:
        return CACHE["rows"]  # type: ignore[return-value]
    p1, p2 = info_center.load_indexes()
    rows: list[dict[str, Any]] = []
    for entry in p1.get("entries", []):
        # P1 的 B 层与 P2 独立参考层重复；统一由 P2 提供 B 层。
        if entry.get("source_tier") == "B":
            continue
        tier = str(entry.get("source_tier") or "A")
        ch, group, kind = classify(entry)
        host = urlparse(str(entry.get("source_url") or "")).netloc.lower()
        demoted = False
        if tier == "A" and any(host == h or host.endswith("." + h) for h in THIRD_PARTY_HOSTS):
            tier = "B"
            ch, group, kind = "third_party", "第三方转载（已降层）", "third_party"
            demoted = True
        rows.append({"entry": entry, "tier": tier, "channel": ch,
                     "source_group": group, "source_kind": kind,
                     "from_p2": False, "demoted": demoted})
    for entry in p2.get("entries", []):
        ch, group, kind = classify(entry, from_p2=True)
        rows.append({"entry": entry, "tier": "B", "channel": ch,
                     "source_group": group, "source_kind": kind,
                     "from_p2": True, "demoted": False})
    CACHE.update(sig=sig, rows=rows, summary=None, digest=None)
    return rows


def summary() -> dict[str, Any]:
    if CACHE["sig"] == _sig() and CACHE["summary"] is not None:
        return CACHE["summary"]  # type: ignore[return-value]
    rows = load_rows()
    counts: dict[str, dict[str, Any]] = {
        c["code"]: {"A": 0, "B": 0, "C": 0, "total": 0, "topics": {}}
        for c in CHANNELS
    }
    for r in rows:
        ch = counts[r["channel"]]
        ch[r["tier"]] = ch.get(r["tier"], 0) + 1
        ch["total"] += 1
        topic = str(r["entry"].get("topic") or "")
        if topic:
            ch["topics"][topic] = ch["topics"].get(topic, 0) + 1
    channels = []
    for c in CHANNELS:
        channels.append({**c, **counts[c["code"]]})
    total = {t: sum(x[t] for x in channels) for t in ("A", "B", "C")}
    p1, p2 = info_center.load_indexes()
    out = {
        "generated_at": max(str(p2.get("generated_at") or ""), str(p1.get("generated_at") or "")),
        "policy": ("A=官方原件/官方库；B=独立参考层，非权威且不与 A 层比较；"
                   "C=未知，明确写「我们不知道」。P1 的 B 层不重复展示。"),
        "channels": channels,
        "total": {**total, "all": sum(total.values())},
        "digest": digest(),
    }
    CACHE["summary"] = out
    return out


def _haystack(row: dict[str, Any]) -> str:
    e = row["entry"]
    parts = [e.get("source_title"), e.get("cluster_key"), e.get("metric_code"),
             e.get("note"), e.get("source_url"), row.get("source_group"),
             row.get("source_kind"), e.get("level_scope")]
    return " ".join(str(p) for p in parts if p).lower()


def _sort_key(r: dict[str, Any]) -> tuple[Any, ...]:
    e = r["entry"]
    return (TIER_ORDER.get(r["tier"], 9),
            STATE_ORDER.get(str(e.get("display_state") or ""), 8),
            r["source_group"],
            str(e.get("cluster_key") or ""))


def sanitize(row: dict[str, Any]) -> dict[str, Any]:
    e = row["entry"]
    item = info_center.sanitize(e, row["tier"])
    item.update({
        "topic": e.get("topic"),
        "channel": row["channel"],
        "channel_label": CHANNEL_BY_CODE[row["channel"]]["label"],
        "source_group": row["source_group"],
        "source_kind": row["source_kind"],
        "tier": row["tier"],
        "tier_label": TIER_LABEL[row["tier"]],
        "state": e.get("display_state"),
        "state_label": STATE_LABEL.get(str(e.get("display_state") or ""), "未标注"),
        "metric_code": e.get("metric_code"),
        "demoted": bool(row.get("demoted")),
    })
    if row["tier"] == "B":
        # B 层统一按参考层处理：不可进引擎、不可与权威值比较、非权威。
        item["engine_eligible"] = False
        item["reference_only"] = True
        item["non_authoritative"] = True
        item["comparable_to_authoritative"] = False
    if row.get("demoted"):
        item["note"] = ("索引中标为权威，但来源是第三方转载（huaue 等），"
                        "已在本页降为参考层：转载不得顶替官方原件。"
                        + (f" 原始说明：{item['note']}" if item.get("note") else ""))
    return item


def entries(channel: str = "all", topic: str = "all", tier: str | None = None,
            limit: int = 12, offset: int = 0, kw: str | None = None,
            channels: str | None = None) -> dict[str, Any]:
    if channel != "all" and channel not in CHANNEL_CODES:
        raise ValueError(f"未知渠道: {channel}")
    if topic != "all" and topic not in TOPIC_CODES:
        raise ValueError(f"未知主题: {topic}")
    if tier is not None and tier not in TIER_LABEL:
        raise ValueError(f"未知层次: {tier}")
    wanted: set[str] | None = None
    if channels:
        wanted = {c.strip() for c in channels.split(",") if c.strip()}
        bad = wanted - CHANNEL_CODES
        if bad:
            raise ValueError(f"未知渠道: {sorted(bad)}")
    rows = load_rows()
    rows = [r for r in rows
            if (channel == "all" or r["channel"] == channel)
            and (wanted is None or r["channel"] in wanted)
            and (topic == "all" or r["entry"].get("topic") == topic)
            and (tier is None or r["tier"] == tier)]
    if kw:
        needle = kw.strip().lower()
        rows = [r for r in rows if _haystack(r).find(needle) >= 0]
    rows.sort(key=_sort_key)
    return {
        "channel": channel,
        "channels": sorted(wanted) if wanted else None,
        "topic": topic,
        "tier": tier,
        "kw": kw or "",
        "total": len(rows),
        "offset": offset,
        "limit": limit,
        "items": [sanitize(r) for r in rows[offset:offset + limit]],
    }


def _representative(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """按主题 × 层次 × 来源分组取样，避免 9 万条计划记录淹没其它渠道。"""
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for r in rows:
        e = r["entry"]
        key = (str(e.get("topic") or ""), r["tier"], r["source_group"])
        groups.setdefault(key, []).append(r)
    picked: list[dict[str, Any]] = []
    seen: set[str] = set()
    for key in sorted(groups):
        for r in groups[key][:2]:
            k = str(r["entry"].get("cluster_key") or id(r))
            if k not in seen:
                picked.append(r)
                seen.add(k)
            if len(picked) >= limit:
                return picked[:limit]
    for r in rows:
        k = str(r["entry"].get("cluster_key") or id(r))
        if k not in seen:
            picked.append(r)
            seen.add(k)
        if len(picked) >= limit:
            break
    return picked[:limit]


def snapshot(limit: int = 10) -> dict[str, Any]:
    """给自包含 HTML 用的分渠道快照；每个渠道取代表性条目。"""
    s = summary()
    rows = load_rows()
    out: dict[str, Any] = {
        "generated_at": s["generated_at"],
        "policy": s["policy"],
        "channels": s["channels"],
        "total": s["total"],
        "digest": s["digest"],
        "blocks": {},
    }
    for code in ["all"] + [c["code"] for c in CHANNELS]:
        selected = rows if code == "all" else [r for r in rows if r["channel"] == code]
        selected = sorted(selected, key=_sort_key)
        out["blocks"][code] = {
            "total": len(selected),
            "items": [sanitize(r) for r in _representative(selected, limit)],
        }
    return out
