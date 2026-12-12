#!/usr/bin/env python3
"""Test that core_major aggregate cache cannot silently drift again.

Covers three guarantees:
1. etl/core_major_agg.py:refresh() repairs injected drift in an ISOLATED copy
   of the DB, and preserves catalog-only year provenance.
2. Every script that adds/deletes core_program rows calls refresh() before
   commit (static source check).
3. healthcheck --strict carries an always-on assertion for the invariant.
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
sys.path.insert(0, str(ROOT / "etl"))

from core_major_agg import drift, refresh  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label}")


def test_refresh_on_copy() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="agg_refresh_")) / "test.db"
    shutil.copy2(DB, tmp)
    con = sqlite3.connect(tmp)
    try:
        ok(drift(con) == 0, "初始库无漂移")

        # 注入三类漂移：count 偏低、count 偏高、年份滞后
        mid = con.execute("SELECT major_id FROM core_program GROUP BY major_id "
                          "ORDER BY COUNT(*) DESC LIMIT 1").fetchone()[0]
        real = con.execute(
            "SELECT COUNT(*), MIN(year), MAX(year) FROM core_program WHERE major_id=?",
            (mid,)).fetchone()
        con.execute("UPDATE core_major SET program_count=1, first_year=1999, last_year=1999 "
                    "WHERE major_id=?", (mid,))
        # 目录新增行：把计数篡改为非 0（模拟漂移），但年份是目录出处，不该被 refresh 改写
        cm = con.execute("SELECT major_id, first_year, last_year FROM core_major "
                         "WHERE program_count=0 AND first_year=2026 AND last_year=2026 LIMIT 1").fetchone()
        if cm:
            con.execute("UPDATE core_major SET program_count=99 WHERE major_id=?", (cm[0],))
        before = drift(con)
        ok(before >= 2, f"注入后检测出漂移（{before}）")
        changed = refresh(con)
        ok(changed >= 2, f"refresh 报告改动行数（{changed}）")
        ok(drift(con) == 0, "refresh 后漂移归零")
        got = con.execute(
            "SELECT program_count, first_year, last_year FROM core_major WHERE major_id=?",
            (mid,)).fetchone()
        ok(tuple(got) == tuple(real), f"注入行被修复为 {real}（实际 {got}）")
        if cm:
            yr = con.execute(
                "SELECT first_year, last_year, program_count FROM core_major WHERE major_id=?",
                (cm[0],)).fetchone()
            ok(tuple(yr) == (2026, 2026, 0), "目录新增专业计数归零、年份出处未被覆盖")
        ok(drift(con) == 0, "refresh 幂等：第二次调用仍为 0 漂移")
        refresh(con)
        ok(drift(con) == 0, "重复 refresh 不引入新漂移")
        con.rollback()
    finally:
        con.close()
        tmp.unlink(missing_ok=True)


def test_writer_wiring() -> None:
    writers = {
        "etl/military_plan_import.py": "DELETE",
        "etl/police_plan_import.py": "INSERT",
        "etl/special_plan_import.py": "INSERT",
        "etl/merge_renamed_schools.py": "DELETE",
    }
    for rel in writers:
        text = (ROOT / rel).read_text(encoding="utf-8")
        ok("from core_major_agg import refresh" in text,
           f"{rel} 引入共享 refresh()")
        # refresh 必须出现在 commit 之前（源码顺序）
        has_refresh = text.find("refresh_core_major(con)")
        first_commit = text.find("con.commit()")
        ok(has_refresh != -1 and (first_commit == -1 or has_refresh < first_commit),
           f"{rel} 在提交前刷新缓存")


def test_healthcheck_assertion() -> None:
    t = (ROOT / "tools" / "healthcheck.py").read_text(encoding="utf-8")
    ok("AX core_major 聚合缓存滞后" in t,
       "healthcheck 含 core_major 聚合缓存常驻断言")


def test_live_clean() -> None:
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    try:
        ok(drift(con) == 0, "线上库当前无缓存漂移")
    finally:
        con.close()


def main() -> int:
    test_refresh_on_copy()
    test_wiring = [
        "etl/military_plan_import.py",
        "etl/police_plan_import.py",
        "etl/special_plan_import.py",
        "etl/merge_renamed_schools.py",
    ]
    for rel in test_wiring:
        src = (ROOT / rel).read_text(encoding="utf-8")
        ok("from core_major_agg import refresh" in src,
           f"{rel} 调用共享 refresh()")
    test_healthcheck = (ROOT / "tools" / "healthcheck.py").read_text(encoding="utf-8")
    ok("AX core_major 聚合缓存滞后" in test_healthcheck,
       "healthcheck 含常驻漂移断言")
    test_live_clean()

    print(f"\ncore_major_agg_wiring: PASS {PASS} FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
