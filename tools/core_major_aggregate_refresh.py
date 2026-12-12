#!/usr/bin/env python3
"""Recompute the denormalized core_major aggregates from core_program.

Background
----------
``etl/build.py: finalize()`` writes ``first_year`` / ``last_year`` /
``program_count`` on ``core_major`` by aggregating ``core_program``. Those
columns go stale as soon as program rows are added or removed outside a full
rebuild (G-06 plan imports, manual corrections, dedup). Measured on
2026-12-12: 803 of 1,557 major_ids disagreed, always in the direction
``stale < real`` — the column is a lagging cache, never an independent fact.

This tool re-derives the three columns with exactly the same aggregate that
``build.finalize()`` uses, so the two can never diverge in definition:

    SELECT major_id, COUNT(*), MIN(year), MAX(year)
      FROM core_program GROUP BY major_id

Rows with no programs keep ``program_count = 0`` and their existing year
values are left untouched (the 224 catalog-only majors legitimately carry
``first_year = last_year = 2026``, which means "catalog year", not "admitted
in 2026"). Overwriting that would destroy provenance.

Default mode is dry-run. ``--apply`` snapshots first and records a rollback
ledger.

Usage:
    python tools/core_major_aggregate_refresh.py
    python tools/core_major_aggregate_refresh.py --apply
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "etl"))

from db_snapshot import create as create_snapshot  # noqa: E402
# 唯一口径：与 build.finalize() 和四个写入脚本共用同一个 refresh 实现，
# 避免本工具与在线写入各自维护一份 SQL 而再次分叉。
from core_major_agg import AGG_DEF_SQL as AGG_SQL, refresh as refresh_agg  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
ROLLBACK = ROOT / "data" / "registry" / "core_major_aggregate_refresh.json"
SNAPSHOT_LABEL = "pre_core_major_aggregate_refresh"


def plan(con: sqlite3.Connection) -> dict[str, Any]:
    agg = {m: (c, fy, ly) for m, c, fy, ly in con.execute(AGG_SQL)}
    rows = list(
        con.execute(
            "SELECT major_id, name, program_count, first_year, last_year "
            "FROM core_major"
        )
    )
    todo: list[dict[str, Any]] = []
    zero_fix: list[dict[str, Any]] = []
    for major_id, name, pc, fy, ly in rows:
        if major_id not in agg:
            # 无招生单元：只保证 program_count=0，不动年份（目录年份是出处，不是招生年份）
            if pc != 0:
                zero_fix.append(
                    {"major_id": major_id, "name": name, "old_program_count": pc}
                )
            continue
        c, afy, aly = agg[major_id]
        if (pc, fy, ly) == (c, afy, aly):
            continue
        todo.append(
            {
                "major_id": major_id,
                "name": name,
                "old_program_count": pc,
                "old_first_year": fy,
                "old_last_year": ly,
                "program_count": c,
                "first_year": afy,
                "last_year": aly,
            }
        )
    regressions = [
        t for t in todo
        if (t["old_program_count"] or 0) > t["program_count"]
    ]
    return {
        "rows_total": len(rows),
        "with_programs": len(agg),
        "todo": todo,
        "zero_fix": zero_fix,
        "regressions": regressions,
        "count_only": sum(1 for t in todo if t["old_first_year"] == t["first_year"]
                          and t["old_last_year"] == t["last_year"]),
        "year_changes": sum(1 for t in todo if t["old_first_year"] != t["first_year"]
                            or t["old_last_year"] != t["last_year"]),
    }


def summarise(p: dict[str, Any]) -> str:
    lines = [
        f"core_major 行数：{p['rows_total']}，其中有招生单元：{p['with_programs']}",
        f"待刷新行：{len(p['todo'])}（仅计数变化 {p['count_only']}，年份也变 {p['year_changes']}）",
        f"计数需归零（无招生单元却非 0）：{len(p['zero_fix'])}",
        f"计数会变小的行：{len(p['regressions'])}",
    ]
    if p["regressions"]:
        for r in p["regressions"][:10]:
            lines.append(
                f"  ! {r['major_id']} {r['name']}: {r['old_program_count']} -> {r['program_count']}"
            )
    return "\n".join(lines)


def apply(p: dict[str, Any]) -> dict[str, Any]:
    create_snapshot(SNAPSHOT_LABEL)
    con = sqlite3.connect(DB)
    try:
        con.execute("BEGIN IMMEDIATE")
        # 与在线写入脚本共用 refresh()：p['todo'] 仅作预演/回滚清单，真正写入
        # 交给唯一实现，避免工具栏与脚本两条 SQL 再次分叉。
        updated = refresh_agg(con)
        zeroed = len(p["zero_fix"])
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    payload = {
        "applied_at": datetime.now().isoformat(timespec="seconds"),
        "snapshot_label": SNAPSHOT_LABEL,
        "definition": (
            "与 etl/build.py:finalize() 同口径："
            "COUNT(*)/MIN(year)/MAX(year) FROM core_program GROUP BY major_id"
        ),
        "updated_rows": updated,
        "zeroed_rows": zeroed,
        "note": "无招生单元的 224 行保留 first_year=last_year=2026（目录年份），只保证计数为 0。",
        "rollback": (
            "回滚：按本文件 rows[].old_* 写回 program_count/first_year/last_year，"
            "或恢复 snapshot_label 指向的快照。"
        ),
        "rows": p["todo"] + p["zero_fix"],
    }
    ROLLBACK.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return payload


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写库（默认只预演）")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        p = plan(con)
    finally:
        con.close()

    print(summarise(p))
    if not args.apply:
        print("\n[dry-run] 未写库。确认无误后加 --apply。")
        return 0
    if not p["todo"] and not p["zero_fix"]:
        print("\n无需刷新，幂等退出。")
        return 0

    payload = apply(p)
    print(
        f"\n已刷新 {payload['updated_rows']} 行，归零 {payload['zeroed_rows']} 行。"
        f"\n回滚清单：{ROLLBACK.relative_to(ROOT)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
