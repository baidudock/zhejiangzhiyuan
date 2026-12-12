#!/usr/bin/env python3
"""Regression tests: core_major denormalized aggregates must match core_program.

``first_year`` / ``last_year`` / ``program_count`` are a cache written by
``etl/build.py:finalize()``. They silently rot whenever program rows change
outside a full rebuild, and a stale count reads as a real fact downstream.
This suite asserts the cache equals its definition, so any future drift fails
loudly instead of being discovered by a wrong number in the UI.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
ROLLBACK = ROOT / "data" / "registry" / "core_major_aggregate_refresh.json"

PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label}")


def main() -> int:
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    try:
        agg = {
            m: (c, fy, ly)
            for m, c, fy, ly in con.execute(
                "SELECT major_id, COUNT(*), MIN(year), MAX(year) "
                "FROM core_program GROUP BY major_id"
            )
        }
        rows = list(
            con.execute(
                "SELECT major_id, name, program_count, first_year, last_year "
                "FROM core_major"
            )
        )
        total_programs = con.execute("SELECT COUNT(*) FROM core_program").fetchone()[0]
    finally:
        con.close()

    stale = [
        (m, n, (pc, fy, ly), agg[m])
        for m, n, pc, fy, ly in rows
        if m in agg and (pc, fy, ly) != agg[m]
    ]
    ok(not stale, f"有招生单元的 major 三个聚合列均与 core_program 一致（不一致 {len(stale)}）")

    no_prog = [(m, n, pc) for m, n, pc, fy, ly in rows if m not in agg]
    ok(all(pc == 0 for _, _, pc in no_prog),
       f"无招生单元的 {len(no_prog)} 行 program_count 为 0")

    total_pc = sum(pc for _, _, pc, _, _ in rows)
    ok(total_pc == total_programs,
       f"program_count 合计等于 core_program 行数（{total_pc} vs {total_programs}）")

    catalog_only = [
        (m, n) for m, n, pc, fy, ly in rows
        if m not in agg and fy == 2026 and ly == 2026
    ]
    ok(len(catalog_only) == 224,
       f"224 个目录新增专业保留 first_year=last_year=2026 出处（实际 {len(catalog_only)}）")

    # 计数不得为负或空
    bad = [(m, n, pc) for m, n, pc, _, _ in rows if pc is None or pc < 0]
    ok(not bad, f"program_count 无 NULL/负值（异常 {len(bad)}）")

    ok(ROLLBACK.exists(), "回滚清单存在")
    if ROLLBACK.exists():
        payload = json.loads(ROLLBACK.read_text(encoding="utf-8"))
        ok(payload["snapshot_label"] == "pre_core_major_aggregate_refresh",
           "快照标签正确")
        ok(len(payload["rows"]) == 803, f"回滚清单记录 803 行（实际 {len(payload['rows'])}）")
        ok(all("old_program_count" in r for r in payload["rows"]),
           "每行都保留原 program_count 便于回滚")

    print(f"\ncore_major_aggregate: PASS {PASS} FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
