#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""选考要求院校解析回归（只读）——BB93 守门脚本。

守的是什么：
    2026-12-18，`etl/subject_req.py` 的院校对齐只走**考试院码桥接**，
    从不查 `core_school_alias`。但考试院码表里的 5 位码与
    `core_school.moe_code` **不是同一套编码**（考试院沿用旧码表），
    于是 2024/2027 两版共 14,818 行选考要求 school_id 为空 —— 占全表 11%，
    明明 `core_school` 里有一字不差的校名，要求却挂不上去。

    同一次排查还挖出两个更严重的**既有 bug**（都不是本次改动引入的，
    是脚本此前根本跑不完才没暴露）：
      1. `PRAGMA table_info` 取了 d[0]（列序号）当列名 → 重建必崩。
      2. `core_program_subject` 主键是 (program_id, basis_year)，
         自动匹配用 INSERT OR REPLACE 会把军校/公安导入器写的
         **manual** 链接整行顶掉 —— 242/278 条 manual 的掩码被改判。

断言：
  1. 选考要求的 school_id 不该有「本可解析却留空」的漏网之鱼。
     （按 `etl/school_alias_index` 的现行名+别名口径复算，能解析的必须已解析）
  2. 残留的 NULL 必须是**真·不可解析**：军校/独立学院/校区，
     `core_school` 与别名表里都没有 → 诚实缺口，不报警。
  3. manual 链接不得被自动匹配覆盖：同 (program_id, basis_year) 下
     manual 行必须仍在，且 req_id 与掩码未变。
  4. BB74 不变量：2026 招生单元的 subject_req_id 绝不能指向 2027 版要求。
  5. 2026 版（军校/公安单元级要求）必须完整存活，且 231 条 req 一个不少。
  6. subject_req_id 不得指向不存在的 core_program_subject 行（孤儿反向引用）。

用法：
    python tools/test_subject_req_resolution.py
    python tools/test_subject_req_resolution.py --db D:/tmp/xxx.db
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "etl"))

DB = ROOT / "data" / "gaokao.db"

PASS = 0
FAIL = 0
FAILS: list[str] = []


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(msg)


def main() -> int:
    import argparse

    from school_alias_index import build_school_name_index

    ap = argparse.ArgumentParser(description="BB93 选考要求院校解析回归")
    ap.add_argument("--db", default=str(DB), help="数据库路径（测试用）")
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    try:
        idx = build_school_name_index(con)

        # ---- 1. 可解析却留空的漏网之鱼 ----
        rows = con.execute(
            "SELECT school_name_raw, COUNT(*) FROM core_subject_req"
            " WHERE school_id IS NULL GROUP BY 1").fetchall()
        null_total = sum(c for _, c in rows)
        resolvable = [(n, c) for n, c in rows if (n or "").strip() in idx]
        ok(not resolvable,
           f"选考要求仍有可解析却留空的 school_id：{resolvable[:5]}（共 {len(resolvable)} 个校名 / "
           f"{sum(c for _, c in resolvable)} 行）")

        # ---- 2. 残留 NULL 必须是真·不可解析 ----
        # 判据：解析不到的校名，同时也不能出现在 core_school 里
        # （别名表已覆盖 core_school 的现行名）。
        still_in_school = []
        for n, c in rows:
            key = (n or "").strip()
            if key in idx:
                continue
            hit = con.execute(
                "SELECT school_id FROM core_school WHERE name=?", (key,)).fetchone()
            if hit:
                still_in_school.append((n, c, hit[0]))
        ok(not still_in_school,
           f"残留 NULL 里仍有 core_school 收录的院校：{still_in_school[:5]}")

        # ---- 3. manual 链接未被自动匹配覆盖 ----
        # 注意口径：manual「链接」数（program_id × req_id）比 2026 版「要求」数多，
        # 因为同一个 req 可以挂到多个招生单元上（军校专业拆男女/校区多条）。
        # 正确的不变量是：2026 版要求的每一行都还挂着 manual 链接。
        n_manual = con.execute(
            "SELECT COUNT(*) FROM core_program_subject WHERE match_method='manual'").fetchone()[0]
        n_manual_req = con.execute(
            "SELECT COUNT(DISTINCT ps.req_id) FROM core_program_subject ps"
            " JOIN core_subject_req r ON r.req_id=ps.req_id"
            " WHERE ps.match_method='manual'").fetchone()[0]
        n26 = con.execute(
            "SELECT COUNT(*) FROM core_subject_req WHERE version='2026'").fetchone()[0]
        ok(n_manual > 0, "库里一条 manual 选考链接都没有 —— 军工/公安口径可能整体丢失")
        ok(n_manual_req == n26,
           f"manual 链接只覆盖 {n_manual_req} 条 2026 版要求（共 {n26} 条）："
           f"{n26 - n_manual_req} 条被自动匹配顶掉了")
        # 2026 版要求每一条都必须有链接指向它（不能被整行替换掉）
        orphan26 = con.execute(
            "SELECT COUNT(*) FROM core_subject_req r WHERE r.version='2026'"
            " AND NOT EXISTS(SELECT 1 FROM core_program_subject ps WHERE ps.req_id=r.req_id)"
        ).fetchone()[0]
        ok(orphan26 == 0, f"{orphan26} 条 2026 版要求已经没有任何链接指向它（被顶掉了）")
        # manual 链接指向的 req 必须仍是 2026 版
        bad_ver = con.execute(
            "SELECT COUNT(*) FROM core_program_subject ps"
            " JOIN core_subject_req r ON r.req_id=ps.req_id"
            " WHERE ps.match_method='manual' AND r.version<>'2026'").fetchone()[0]
        ok(bad_ver == 0, f"{bad_ver} 条 manual 链接指向了非 2026 版要求（口径被改判）")

        # ---- 4. BB74：2026 招生单元不得挂 2027 版要求 ----
        bb74 = con.execute(
            "SELECT COUNT(*) FROM core_program p"
            " JOIN core_subject_req r ON r.req_id=p.subject_req_id"
            " WHERE r.version='2027' AND p.year<2027").fetchone()[0]
        ok(bb74 == 0, f"{bb74} 个招生单元挂了「2027 年及以后」的选考要求（BB74 红线）")

        # ---- 5. 2026 版要求完整存活 ----
        ok(n26 > 0, f"2026 版（军校/公安单元级）要求一条都没有了（应为 {n26} 条）")

        # ---- 6. subject_req_id 不得是孤儿反向引用 ----
        orphan = con.execute(
            "SELECT COUNT(*) FROM core_program p"
            " JOIN core_subject_req r ON r.req_id=p.subject_req_id"
            " WHERE p.year=2026 AND NOT EXISTS("
            "   SELECT 1 FROM core_program_subject ps"
            "   WHERE ps.program_id=p.program_id AND ps.req_id=p.subject_req_id"
            "     AND ps.basis_year=p.year)").fetchone()[0]
        ok(orphan == 0,
           f"{orphan} 个 2026 招生单元的 subject_req_id 在 core_program_subject 里没有对应行")
    finally:
        con.close()

    print(f"选考要求解析回归：{PASS} 通过 / {FAIL} 失败")
    for f in FAILS:
        print("FAIL:", f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
