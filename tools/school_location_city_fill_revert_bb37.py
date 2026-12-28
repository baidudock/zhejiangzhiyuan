#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""回退 `S4165013094` 的 `city` 为 NULL（BB37 口径：地级自治州名不得写入 city）。

背景：C 类缺 city 补全首轮按 `core_school.city` 给 12 行补了 city，其中
`S4165013094`（巴音郭楞职业技术学院）写入「巴音郭楞蒙古自治州」后触发
`healthcheck --strict` **BB37**（`city` 不得含「自治/治区/省/示范/位于」且长度 ≤6）：
该值为 9 字且含「自治」。按 BB37「宁可留空也不写错」的口径，本行 `city` 回退为 NULL；
其余 11 行不受影响。

铁律
----
  · 只按主键 `(school_id, year)` 定向 UPDATE `city = NULL`，条件
    `province IS '新疆' AND city IS '巴音郭楞蒙古自治州'`；rowcount != 1 整体 ROLLBACK。
  · 单事务 `BEGIN IMMEDIATE`：更新 → 读回 NULL → 其余 2,727 行指纹不变 → 总行数 2,728 不变 → COMMIT。
  · 默认干跑（只读 + SHA-256 不变断言）；写前先 `db_snapshot.py create <tag>`。

用法
----
    python tools/school_location_city_fill_revert_bb37.py            # 干跑
    python tools/school_location_city_fill_revert_bb37.py --apply    # 回退 1 行
    python tools/school_location_city_fill_revert_bb37.py --check    # 只读核验已回退
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

TARGET = ("S4165013094", 2026)
PROVINCE = "新疆"
BAD_CITY = "巴音郭楞蒙古自治州"
TOTAL_ROWS = 2728


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def keep_fingerprint(con: sqlite3.Connection) -> str:
    h = hashlib.sha256()
    for row in con.execute(
            "SELECT school_id, year, province, city, campus_name, raw FROM school_location "
            "ORDER BY school_id, year"):
        if (row[0], row[1]) == TARGET:
            continue
        h.update(repr(tuple(row)).encode("utf-8"))
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description="回退 S4165013094 city 为 NULL（BB37 自治州名留空）")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    db_path = Path(args.db).resolve()

    if args.check:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            got = con.execute("SELECT province, city FROM school_location WHERE school_id=? AND year=?",
                              TARGET).fetchone()
        finally:
            con.close()
        if tuple(got or ()) != (PROVINCE, None):
            print(f"FAIL S4165013094 期望 (新疆, NULL)，实际 {got}")
            return 1
        print("PASS --check：S4165013094 city 已回退为 NULL（BB37 自治州名不写入 city）")
        return 0

    if args.apply:
        con = sqlite3.connect(str(db_path), timeout=60)
        con.execute("PRAGMA busy_timeout = 60000")
        try:
            con.execute("BEGIN IMMEDIATE")
            total_before = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
            fp_before = keep_fingerprint(con)
            cur = con.execute(
                "UPDATE school_location SET city=NULL "
                "WHERE school_id=? AND year=? AND province IS ? AND city IS ?",
                (TARGET[0], TARGET[1], PROVINCE, BAD_CITY),
            )
            bad: list[str] = []
            if cur.rowcount != 1:
                bad.append(f"回退命中 {cur.rowcount} 行（预期 1）")
            else:
                got = con.execute("SELECT province, city FROM school_location WHERE school_id=? AND year=?",
                                  TARGET).fetchone()
                if tuple(got or ()) != (PROVINCE, None):
                    bad.append(f"读回不一致：{got} != {(PROVINCE, None)}")
            total_after = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
            if total_after != total_before or total_after != TOTAL_ROWS:
                bad.append(f"总行数变化：{total_before} → {total_after}（应 {TOTAL_ROWS}）")
            if keep_fingerprint(con) != fp_before:
                bad.append("其余 2,727 行内容发生变化")
            if bad:
                con.rollback()
                for b in bad:
                    print(f"ROLLBACK 校验失败：{b}", file=sys.stderr)
                return 1
            con.commit()
            print("APPLY 成功：S4165013094 city 回退为 NULL；其余 2,727 行原样未动；总行数 2,728 不变")
        except Exception as exc:  # noqa: BLE001
            con.rollback()
            print(f"ROLLBACK 异常：{exc}", file=sys.stderr)
            return 1
        finally:
            con.close()
        return 0

    before = sha256(db_path)
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        got = con.execute("SELECT province, city FROM school_location WHERE school_id=? AND year=?",
                          TARGET).fetchone()
    finally:
        con.close()
    after = sha256(db_path)
    assert before == after, "干跑期间数据库文件发生变化！"
    print(f"[dry-run] S4165013094 当前 (province, city) = {got}；将回退 city → NULL（BB37 自治州名不写入 city）")
    print("\n[干跑] 未写库。确认快照已建后加 --apply 执行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
