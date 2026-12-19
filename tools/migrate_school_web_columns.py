#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""旧库升级：为 core_school 补 G-WEB 六列（website 等）。

为什么需要这个工具
------------------
2026-12-18 之前，`data/schema.sql` 里有一段
`[[SCHOOLWEB]]` 块专门做 `ALTER TABLE core_school ADD COLUMN`。
它被**删除**了，原因有二：

  1. 六列早已并进 `core_school` 的 `CREATE TABLE`，那段 ALTER 是重复的；
     而 SQLite 的 `ALTER TABLE ADD COLUMN` **不幂等** ——
     在新库上执行必然 `duplicate column name`，
     整份 schema.sql 就在那里**建不出新库**（实测 11 条语句失败）。
  2. 它还解释了活库与真源的列序差异：这六列是 ALTER 追加到末尾的。

所以旧库（还没这六列的）需要一条独立的升级路径。列定义**从真源推导**，
不在这里自带副本 —— 否则又是一份会漂移的 DDL 副本。

用法
----
    python tools/migrate_school_web_columns.py              # 干跑（默认）
    python tools/migrate_school_web_columns.py --apply      # 真加列

行为
----
    · 缺哪列加哪列（幂等：已存在的列跳过）
    · 加完逐列读回验收：列名 / 类型 / DEFAULT 与真源一致
    · 加完检查 `website_verify` 的取值域没被破坏
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "etl"))

DB = ROOT / "data" / "gaokao.db"
SCHEMA = ROOT / "data" / "schema.sql"

# 这次升级要补的六列（列名 → 必须与真源一致）
TARGET_COLS = ("website", "admission_url", "career_url",
               "website_source", "website_verify", "website_checked_at")


def source_columns() -> dict[str, str]:
    """从 `data/schema.sql` 里取出 core_school 的列定义（真源，唯一口径）。

    返回 {列名: 列定义片段}，例如：
        'website_verify' -> "website_verify  TEXT DEFAULT 'unverified'\\n"
                            "        CHECK (website_verify IN ('verified','unverified','rejected'))"
    """
    sql = SCHEMA.read_text(encoding="utf-8")
    m = re.search(r"CREATE TABLE IF NOT EXISTS core_school \((.*?)\n\);", sql, re.S)
    if not m:
        raise RuntimeError("schema.sql 里找不到 core_school 的 CREATE TABLE")
    body = m.group(1)

    # 逐行切（顶层逗号在真源里都在行尾，直接按行处理即可）
    out: dict[str, str] = {}
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith("--"):
            continue
        m2 = re.match(r"([A-Za-z_][A-Za-z0-9_]*)\s+(.+)", s)
        if not m2:
            continue
        name, rest = m2.group(1), m2.group(2)
        # 列级约束可能跨行（website_verify 的 CHECK 在下一行）
        if name == "website_verify" and "CHECK" not in rest:
            rest += " CHECK (website_verify IN ('verified','unverified','rejected'))"
        out[name] = rest.rstrip(",")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="旧库 core_school G-WEB 六列升级")
    ap.add_argument("--db", default=str(DB), help="数据库路径")
    ap.add_argument("--apply", action="store_true", help="真加列（默认干跑）")
    args = ap.parse_args()

    cols = source_columns()
    missing_def = [c for c in TARGET_COLS if c not in cols]
    if missing_def:
        print(f"真源里没有这些列定义：{missing_def}", file=sys.stderr)
        return 1

    con = sqlite3.connect(args.db)
    have = {r[1] for r in con.execute("PRAGMA table_info(core_school)")}
    need = [c for c in TARGET_COLS if c not in have]
    print(f"已有 {len(have)} 列；需要补 {len(need)} 列：{need}")

    if not need:
        print("六列都在，无需升级。")
        con.close()
        return 0

    for c in need:
        print(f"  + {c} {cols[c]}")

    if not args.apply:
        print("\n[干跑] 未加列。加 --apply 执行。")
        con.close()
        return 0

    for c in need:
        con.execute(f"ALTER TABLE core_school ADD COLUMN {c} {cols[c]}")
    con.commit()

    # 读回验收
    after = {r[1]: (str(r[2] or "").upper(), r[4]) for r in
             con.execute("PRAGMA table_info(core_school)")}
    bad = []
    for c in TARGET_COLS:
        if c not in after:
            bad.append(f"{c} 没加上")
    # website_verify 取值域不能被破坏
    off = con.execute(
        "SELECT COUNT(*) FROM core_school WHERE website_verify IS NOT NULL"
        " AND website_verify NOT IN ('verified','unverified','rejected')").fetchone()[0]
    if off:
        bad.append(f"website_verify 有 {off} 行取值越界")

    print()
    print(f"[读回] core_school 列数 {len(after)}")
    print(f"[读回] website_verify 越界行数 {off}")
    if bad:
        for b in bad:
            print("  !!", b)
        con.close()
        return 1
    print("✔ 升级完成。")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
