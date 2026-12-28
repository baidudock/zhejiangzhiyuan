"""更新追踪 · 只读数据层（方案 A：发现→入队→过闸→干跑→待拍板清单）。

只读三个已落盘台账，不联网、不写业务库：
  - data/research/update_monitor_runs.json（巡检运行台账，append-only）
  - data/research/update_monitor_pending.json（待人工拍板清单）
  - data/research/official_notice_ledger.json（年度公告/问答台账）

界面里的人工筛选与「AI 辅助查询」并列：后者是确定性检索 + 解释，
明确能力边界，不替代按条件查真实数据，也不联网抓站或自动写库。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RESEARCH = ROOT / "data" / "research"
RUNS = RESEARCH / "update_monitor_runs.json"
PENDING = RESEARCH / "update_monitor_pending.json"
NOTICES = RESEARCH / "official_notice_ledger.json"

AI_BOUNDARY = (
    "AI 辅助查询只按已落盘的巡检台账、待拍板清单与公告台账做检索和解释；"
    "不联网抓站、不自动写库、不替代按条件查真实数据，也不推断未核验的数值。"
)


def _load(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def _sig(path: Path) -> tuple[int, int]:
    if not path.exists():
        return (0, 0)
    st = path.stat()
    return (st.st_mtime_ns, st.st_size)


def _cache_key() -> tuple[Any, ...]:
    return tuple(_sig(p) for p in (RUNS, PENDING, NOTICES))


_CACHE_KEY: tuple[Any, ...] | None = None
_CACHE_ROWS: list[dict[str, Any]] = []


def _state_of_pending(r: dict[str, Any]) -> str:
    st = r.get("state") or ""
    return {
        "dryrun_to_insert": "待拍板·可新增",
        "gate_rejected": "待拍板·闸门拒收",
        "conflict": "待拍板·值冲突",
    }.get(st, "待拍板")


def _build_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    pending = _load(PENDING, {}) or {}
    for r in pending.get("rows", []):
        rows.append({
            "line": r.get("line") or "report",
            "kind": "待拍板",
            "state": _state_of_pending(r),
            "checked_at": pending.get("generated_at"),
            "school": r.get("school"),
            "grad_year": r.get("grad_year"),
            "applicable_year": r.get("grad_year"),
            "title": r.get("source_title") or r.get("title") or "",
            "metric": (str(r.get("metric_code") or "") +
                       (f" = {r.get('value')}{r.get('unit') or ''}"
                        if r.get("value") is not None else "")),
            "reason": "；".join(x for x in (
                r.get("reason") or r.get("action") or "",
                ("原文证据：" + r["evidence"]) if r.get("evidence") else "",
            ) if x),
            "source_id": "",
            "source_url": r.get("source_url") or r.get("url") or "",
            "evidence": r.get("body_sha256") or "",
            "db_row": "未入库（需人工拍板）",
        })
    notices = _load(NOTICES, {}) or {}
    for r in notices.get("rows", []):
        rows.append({
            "line": "notice",
            "kind": r.get("entry_kind") or "年度公告",
            "state": {"new": "新公告", "changed": "内容变更",
                      "fetch_error": "抓取失败"}.get(r.get("status"), "已记录"),
            "checked_at": r.get("last_seen_at") or r.get("first_seen_at"),
            "school": "",
            "grad_year": None,
            "applicable_year": r.get("applicable_year"),
            "title": r.get("title") or "",
            "metric": f"{r.get('category') or ''}｜{r.get('year_basis') or ''}",
            "reason": r.get("mapping_hint") or "",
            "source_id": r.get("source_id") or "",
            "source_url": r.get("url") or "",
            "evidence": r.get("body_sha256") or "",
            "db_row": "仅公告台账（未改既有规则）",
        })
    runs = _load(RUNS, []) or []
    for r in runs:
        rep = r.get("report") or {}
        notc = r.get("notice") or {}
        segs = []
        if rep:
            segs.append(f"报告：发现 {rep.get('discovered_targets', 0)} / 入队 "
                        f"{rep.get('enqueued', 0)} / 过闸 {rep.get('extracted_kept', 0)} "
                        f"/ 干跑可增 {rep.get('dryrun_to_insert', 0)}")
        if notc:
            segs.append(f"公告：入口 {notc.get('seeds_checked', 0)} / 文章 "
                        f"{notc.get('article_urls_seen', 0)} / 新增或变更 "
                        f"{notc.get('new_or_changed', 0)}")
        rows.append({
            "line": "run",
            "kind": "巡检记录",
            "state": "巡检记录" if r.get("db_unchanged") else "巡检异常",
            "checked_at": r.get("generated_at"),
            "school": "",
            "grad_year": None,
            "applicable_year": r.get("min_year"),
            "title": f"{r.get('mode', '')} 运行｜业务库未改动={r.get('db_unchanged')}",
            "metric": "；".join(segs),
            "reason": "；".join((rep.get("errors") or []) + (notc.get("errors") or [])),
            "source_id": "方案 A",
            "source_url": "",
            "evidence": r.get("db_sha256_after") or "",
            "db_row": "db_writes=0",
        })
    return rows


def rows() -> list[dict[str, Any]]:
    global _CACHE_KEY, _CACHE_ROWS
    key = _cache_key()
    if key != _CACHE_KEY:
        _CACHE_ROWS = _build_rows()
        _CACHE_KEY = key
    return _CACHE_ROWS


def summary() -> dict[str, Any]:
    runs = _load(RUNS, []) or []
    pending = (_load(PENDING, {}) or {}).get("rows", [])
    notices = (_load(NOTICES, {}) or {}).get("rows", [])
    st = [r for r in runs if r.get("line") == "run" or "report" in r or "notice" in r]
    all_db_unchanged = all(bool(r.get("db_unchanged")) for r in st)
    return {
        "policy": "方案 A：定时只做发现→入队→过闸→干跑→待拍板清单，绝不自动写业务库",
        "ai_boundary": AI_BOUNDARY,
        "runs": len(st),
        "last_checked_at": st[-1].get("generated_at") if st else None,
        "pending": len(pending),
        "pending_insert": sum(1 for r in pending if r.get("state") == "dryrun_to_insert"),
        "pending_rejected": sum(1 for r in pending if r.get("state") == "gate_rejected"),
        "notice_total": len(notices),
        "notice_announcements": sum(1 for r in notices if r.get("entry_kind") == "年度公告"),
        "notice_qa": sum(1 for r in notices if r.get("entry_kind") == "问答分节"),
        "db_unchanged_all_runs": all_db_unchanged,
        "years": sorted({r["applicable_year"] for r in rows()
                         if isinstance(r.get("applicable_year"), int)}, reverse=True),
        "sources": {
            "runs": "data/research/update_monitor_runs.json",
            "pending": "data/research/update_monitor_pending.json",
            "notices": "data/research/official_notice_ledger.json",
        },
    }


def entries(line: str = "all", state: str = "all", year: int | None = None,
            q: str | None = None, limit: int = 20, offset: int = 0) -> dict[str, Any]:
    out = rows()
    if line != "all":
        out = [r for r in out if r["line"] == line]
    if state != "all":
        out = [r for r in out if r["state"] == state]
    if year is not None:
        out = [r for r in out if r["applicable_year"] == year or r["grad_year"] == year]
    if q:
        kw = q.strip().lower()
        if kw:
            out = [r for r in out if kw in " ".join(
                str(r.get(k) or "") for k in ("title", "school", "reason", "metric",
                                              "source_id", "source_url")).lower()]
    out.sort(key=lambda r: (r.get("checked_at") or ""), reverse=True)
    total = len(out)
    return {"total": total, "offset": offset, "limit": limit,
            "rows": out[offset:offset + limit]}


def ask(question: str, limit: int = 8) -> dict[str, Any]:
    """确定性检索 + 解释；不调外部模型，不替代按条件查真实数据。"""
    import re
    q = (question or "").strip()
    if not q:
        return {"answer": "请输入要查询的内容。", "ai_boundary": AI_BOUNDARY,
                "rows": [], "count": 0}
    yrs = [int(y) for y in re.findall(r"20\d{2}", q)]
    toks = [t for t in re.split(r"[\s,，。？?、/]+", q)
            if len(t) >= 2 and t not in ("的", "哪些", "什么", "有", "多少", "最近", "更新")]
    all_rows = rows()
    scored: list[tuple[int, dict[str, Any]]] = []
    for r in all_rows:
        blob = " ".join(str(r.get(k) or "") for k in
                        ("title", "school", "reason", "metric", "source_id", "state", "kind"))
        s = sum(1 for t in toks if t.lower() in blob.lower())
        if yrs and any(int(y) == r.get("applicable_year") or int(y) == r.get("grad_year")
                       for y in yrs):
            s += 2
        if s:
            scored.append((s, r))
    scored.sort(key=lambda x: x[1].get("checked_at") or "", reverse=True)
    scored.sort(key=lambda x: x[0], reverse=True)
    picked = [r for _, r in scored[:max(1, min(limit, 20))]]
    s = summary()
    head = (f"按已落盘台账检索到 {len(scored)} 条相关内容，展示前 {len(picked)} 条；"
            f"当前待拍板 {s['pending']} 条（可新增 {s['pending_insert']}），"
            f"公告台账 {s['notice_total']} 条（年度公告 {s['notice_announcements']}）。")
    return {"answer": head, "ai_boundary": AI_BOUNDARY,
            "rows": picked, "count": len(scored)}
