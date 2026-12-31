"""家长问答「未收录问题」频次埋点（只记录真实问句，不动活库）。

对应 `docs/架构设计/36-家长学生需求与技能框架.md` P3-8：
「持续记录真实用户问题，按『问题 → 数据字段 → 来源 → 回答模板』沉淀。」

口径
----
1. 只记录 `source_kind ∈ {none, general}` 或 `matched=False` 的真实提问；
   已收录问题不重复计数，避免把高频标准题误当成待补题库。
2. 追加式 JSONL 落在 `data/audit/parent_qa_unmatched.jsonl`（data/ 是唯一业务
   数据根目录；不新增数据库表、不导出完整库、不写个人隐私/IP/session）。
3. 每条只含：时间、ISO 周、清洗后的问句、归一化问句键、命中与出处分类、
   相近建议题号、出处条数。按归一化键聚合出每周高频待补问题。
4. 沉淀台账只给「问题 / 出现次数 / 关联建议」，数据字段、来源、回答模板
   留空供人工核定——不自动推测字段、不编造来源或答案。

写盘失败绝不影响问答主链路（fail-safe）。
"""
from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LOG_PATH = ROOT / "data" / "audit" / "parent_qa_unmatched.jsonl"
AUDIT_DIR = LOG_PATH.parent
REVIEW_PATH = ROOT / "data" / "registry" / "parent_qa_review.json"
MAX_QUESTION = 200
_TRACK_KINDS = frozenset({"none", "general"})
_PREFIXES = ("请问一下", "请问", "老师好", "老师", "您好", "想问一下", "想问下",
             "问一下", "我家孩子", "孩子")
_CLEAN_RE = re.compile(r"[\x00-\x1f\x7f\u200b-\u200f\ufeff]")
_KEY_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")


def _local_now(ts: datetime | None = None) -> datetime:
    if ts is None:
        return datetime.now(timezone(timedelta(hours=8)))
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone(timedelta(hours=8)))
    return ts.astimezone(timezone(timedelta(hours=8)))


def clean_question(text: Any) -> str:
    """清洗问句：全角归一、去控制符/换行、压缩空白、限长。"""
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = _CLEAN_RE.sub("", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:MAX_QUESTION]


def norm_key(text: Any) -> str:
    """归一化问句键：去礼貌前缀 + 去标点空白，便于同义问法聚簇。"""
    s = unicodedata.normalize("NFKC", clean_question(text))
    for p in _PREFIXES:
        if s.startswith(p):
            s = s[len(p):]
            break
    return _KEY_RE.sub("", s).lower()[:MAX_QUESTION]


def should_track(result: dict[str, Any]) -> bool:
    """只埋「未收录 / 通用参考」，不埋已收录题。"""
    if not isinstance(result, dict):
        return False
    if not clean_question(result.get("question")):
        return False
    return (result.get("source_kind") in _TRACK_KINDS
            or result.get("matched") is False)


def build_event(result: dict[str, Any], *, ts: datetime | None = None) -> dict[str, Any]:
    now = _local_now(ts)
    q = clean_question(result.get("question"))
    sugs = result.get("suggestions") or []
    sug_ids = [str(s.get("id")) for s in sugs if isinstance(s, dict) and s.get("id")]
    cites = result.get("citations") or []
    return {
        "ts": now.isoformat(timespec="seconds"),
        "date": now.date().isoformat(),
        "week": _iso_week(now.date()),
        "week_start": _week_start(now.date()).isoformat(),
        "question": q,
        "qkey": norm_key(q),
        "source_kind": str(result.get("source_kind") or ""),
        "matched": bool(result.get("matched")),
        "matched_by": str(result.get("matched_by") or ""),
        "matched_id": str(result.get("matched_id") or ""),
        "matched_question": clean_question(result.get("matched_question")),
        "category": str(result.get("category") or ""),
        "suggestions": sug_ids[:8],
        "n_citations": len(cites) if isinstance(cites, list) else 0,
        "model_note": clean_question(result.get("model_note"))[:120],
    }


def _iso_week(d: date) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


def _week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def record(result: dict[str, Any], *, path: Path | None = None,
           ts: datetime | None = None, strict: bool = False) -> dict[str, Any] | None:
    """把一条未收录问答追加进 JSONL；返回埋点事件，不该埋则返回 None。"""
    if not should_track(result):
        return None
    ev = build_event(result, ts=ts)
    target = Path(path) if path is not None else LOG_PATH
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        return ev
    except Exception:  # noqa: BLE001 —— 埋点失败绝不影响问答主链路
        if strict:
            raise
        return None


def load(path: Path | None = None, *, days: int | None = None,
         week: str | None = None, since: str | None = None) -> list[dict[str, Any]]:
    """读取 JSONL（跳过损坏行），可按天数或 ISO 周过滤。"""
    target = Path(path) if path is not None else LOG_PATH
    if not target.exists():
        return []
    cutoff = None
    if days is not None and days > 0:
        cutoff = _local_now() - timedelta(days=days)
    out: list[dict[str, Any]] = []
    with target.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(ev, dict):
                continue
            if cutoff is not None:
                try:
                    if _local_now(datetime.fromisoformat(ev["ts"])) < cutoff:
                        continue
                except (KeyError, ValueError, TypeError):
                    continue
            if week and str(ev.get("week") or "") != week:
                continue
            if since and str(ev.get("date") or "") < since:
                continue
            out.append(ev)
    return out


def summarize(events: list[dict[str, Any]] | None = None, *, path: Path | None = None,
              days: int | None = None, week: str | None = None,
              limit: int = 20) -> dict[str, Any]:
    """按归一化问句聚合高频待补问题；只统计，不推测字段或答案。"""
    if events is None:
        events = load(path, days=days, week=week)
    groups: dict[str, dict[str, Any]] = {}
    kinds: Counter[str] = Counter()
    weeks: Counter[str] = Counter()
    recent = events[-15:][::-1]
    for ev in events:
        k = str(ev.get("qkey") or norm_key(ev.get("question")))
        if not k:
            continue
        kinds[str(ev.get("source_kind") or "unknown")] += 1
        weeks[str(ev.get("week") or "unknown")] += 1
        g = groups.get(k)
        if g is None:
            groups[k] = {
                "qkey": k, "sample_question": ev.get("question") or "",
                "count": 1, "first_seen": ev.get("ts"), "last_seen": ev.get("ts"),
                "source_kinds": [ev.get("source_kind")], "suggestions": list(ev.get("suggestions") or []),
            }
        else:
            g["count"] += 1
            if (ev.get("ts") or "") > (g["last_seen"] or ""):
                g["last_seen"] = ev.get("ts")
                g["sample_question"] = ev.get("question") or g["sample_question"]
            if (ev.get("ts") or "") < (g["first_seen"] or ""):
                g["first_seen"] = ev.get("ts")
            sk = ev.get("source_kind")
            if sk and sk not in g["source_kinds"]:
                g["source_kinds"].append(sk)
            for sid in ev.get("suggestions") or []:
                if sid not in g["suggestions"]:
                    g["suggestions"].append(sid)
    top = sorted(groups.values(), key=lambda x: (-x["count"], x["last_seen"] or ""))[:max(1, limit)]
    return {
        "total_events": len(events),
        "unique_questions": len(groups),
        "by_kind": dict(kinds),
        "by_week": dict(sorted(weeks.items())),
        "top": top,
        "recent": [{"ts": e.get("ts"), "question": e.get("question"),
                    "source_kind": e.get("source_kind")} for e in recent],
        "window": {"days": days, "week": week, "limit": limit},
        "note": "只记录未收录/通用参考的真实问句，不含已收录标准题、个人隐私或完整数据库；按归一化问句聚簇。",
    }


def load_reviews(path: Path | None = None) -> dict[str, dict[str, Any]]:
    """读取人工核定映射（按归一化问句键）；文件不存在或损坏返回空字典。"""
    target = Path(path) if path is not None else REVIEW_PATH
    try:
        doc = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return {}
    rv = doc.get("reviews") if isinstance(doc, dict) else None
    return rv if isinstance(rv, dict) else {}


def template_candidates(summary: dict[str, Any], *, week: str | None = None,
                        reviews: dict[str, Any] | None = None) -> dict[str, Any]:
    """生成 P3-8「问题 → 数据字段 → 来源 → 回答模板」候选台账。

    未核定条目后三列留空；传入 `reviews`（来自 data/registry/parent_qa_review.json）
    时，已人工核定的条目回填数据字段、来源、回答模板与对应题号，不从问句自动推测。
    """
    rows = []
    for t in summary.get("top", []):
        key = t.get("qkey") or norm_key(t.get("sample_question"))
        row = {
            "问题": t.get("sample_question") or "",
            "归一化问句": key,
            "出现次数": t.get("count") or 0,
            "命中类型": "/".join(t.get("source_kinds") or []),
            "相近已收录题号": ",".join(t.get("suggestions") or []),
            "数据字段": "",
            "来源": "",
            "回答模板": "",
            "状态": "待人工核定",
        }
        r = (reviews or {}).get(key) if isinstance(reviews, dict) else None
        if isinstance(r, dict):
            src = r.get("sources") or []
            row.update({
                "数据字段": str(r.get("data_fields") or ""),
                "来源": " / ".join(str(x) for x in src) if isinstance(src, list) else str(src),
                "回答模板": str(r.get("answer_template") or ""),
                "核定题号": str(r.get("qid") or ""),
                "核定结论": str(r.get("decision") or ""),
                "状态": str(r.get("status") or "已核定"),
                "核定时间": str(r.get("reviewed_at") or ""),
            })
        rows.append(row)
    return {
        "week": week or _iso_week(_local_now().date()),
        "generated_at": _local_now().isoformat(timespec="seconds"),
        "total_events": summary.get("total_events", 0),
        "rows": rows,
        "note": "已核定条目回填数据字段/来源/回答模板；未核定条目留空待人工核定，不从问句推测字段，不编造来源或答案。",
    }


def write_weekly_report(*, week: str | None = None, path: Path | None = None,
                        out_path: Path | None = None,
                        reviews: dict[str, Any] | None = None) -> dict[str, Any]:
    """按周落一份汇总审计报告（仅统计与候选台账，绝不导出完整库）。"""
    wk = week or _iso_week(_local_now().date())
    summary = summarize(path=path, week=wk)
    ledger = template_candidates(summary, week=wk, reviews=reviews)
    report = {"week": wk, "summary": summary, "candidate_ledger": ledger}
    target = Path(out_path) if out_path is not None else AUDIT_DIR / f"parent_qa_weekly_{wk}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report
