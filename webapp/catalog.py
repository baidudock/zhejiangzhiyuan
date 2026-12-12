"""Read-only search over the official 2026 undergraduate major catalog."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SIDECAR = ROOT / "data" / "registry" / "major_catalog_2026_import.json"
DB = ROOT / "data" / "gaokao.db"
SOURCE_PAGE = "https://xz.chsi.com.cn/xz/zyts/202605/20260520/2293482324.html"

_ROWS: list[dict[str, Any]] | None = None


def rows() -> list[dict[str, Any]]:
    global _ROWS
    if _ROWS is None:
        _ROWS = json.loads(SIDECAR.read_text(encoding="utf-8"))["rows"]
    return _ROWS


def _ro() -> sqlite3.Connection:
    return sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)


def program_counts() -> dict[str, int]:
    """规范名 -> 招生单元数。

    core_major 里同名多行来自两套 major_id 口径，招生单元只挂在其中一行上，
    所以按名称求和，不能只看单行。
    ``core_major.program_count`` 由 ``tools/core_major_aggregate_refresh.py``
    与 build.finalize() 同口径刷新，合计等于 core_program 行数，可直接读。
    """
    con = _ro()
    try:
        return {
            r[0]: r[1]
            for r in con.execute(
                "SELECT name, SUM(program_count) FROM core_major GROUP BY name"
            )
        }
    finally:
        con.close()


def major_ids() -> dict[str, str]:
    """规范名 -> core_major.major_id（同名多行时取第一条，与 2026 导入侧车一致）。"""
    con = _ro()
    try:
        out: dict[str, str] = {}
        for name, mid in con.execute(
            "SELECT name, major_id FROM core_major ORDER BY major_id"
        ):
            out.setdefault(name, mid)
        return out
    finally:
        con.close()


def search(keyword: str, limit: int = 20) -> dict[str, Any]:
    kw = (keyword or "").strip()
    catalog = rows()
    if not kw:
        return {
            "keyword": "",
            "total": 0,
            "returned": 0,
            "catalog_total": len(catalog),
            "source": SOURCE_PAGE,
            "results": [],
            "hint": "请输入专业名、专业代码、门类或专业类关键词。",
        }

    needle = kw.lower()
    hits = [
        r for r in catalog
        if needle in r["name"].lower()
        or needle in r["code"].lower()
        or needle in (r.get("category") or "").lower()
        or needle in (r.get("major_class") or "").lower()
    ]
    hits.sort(key=lambda r: (
        0 if r["name"].lower().startswith(needle) or r["code"].lower().startswith(needle) else 1,
        len(r["name"]),
        r["code"],
    ))
    counts = program_counts()
    ids = major_ids()
    shown = hits[:limit]
    results = []
    for r in shown:
        # 目录新增专业由 2026 导入脚本写入并自带 major_id；既有专业走名称回查，
        # 避免侧车里残留的 major_id 与实际库不一致。
        mid = ids.get(r["name"]) or r.get("major_id")
        results.append(
            {
                "code": r["code"],
                "name": r["name"],
                "name_raw": r["name_raw"],
                "category": r.get("category"),
                "major_class": r.get("major_class"),
                "degree": r.get("degree"),
                "major_id": mid,
                "status": r.get("status"),
                "program_count": counts.get(r["name"], 0),
                "page": r.get("page"),
            }
        )
    return {
        "keyword": kw,
        "total": len(hits),
        "returned": len(results),
        "catalog_total": len(catalog),
        "source": SOURCE_PAGE,
        "results": results,
    }
