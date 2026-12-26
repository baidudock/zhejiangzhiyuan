#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""`school_location` 省份污染修复 · 定向 UPDATE 受保护写库（仅 A+B 两类，绝不碰 C 类）。

口径来源：`tools/audit_school_location_fix_dryrun.py::build_plan()`（同一份计划，单一真源）
  · A 类：章程抽取行高置信省份修复（本次 26 行；含按城市反查 / 院校归属省 province_std 兜底补全）
  · B 类：backfill 校级校址行 `province` 城市全称 → 省份短名（本次 423 行）
  · C 类：人工核定说明行 / 待人工复核行（本次 61 行）——**只记录指纹，写后逐行校验原样未动**

铁律
----
  · **不做全表 DELETE 重建**（`etl/school_fee_range.py --apply` 会抹掉人工核定行与 backfill 行）；
    只按主键 `(school_id, year)` 逐行定向 `UPDATE`，并用旧值做乐观并发条件（`IS ?` 兼容 NULL），
    任何一行 rowcount != 1 立即整体 ROLLBACK。
  · 单事务 `BEGIN IMMEDIATE`：更新 → 全量读回校验 A/B 新值 → 校验 C 类指纹不变 / 总行数不变 /
    省份全部为短名 → 才 COMMIT；异常自动 ROLLBACK。
  · 默认干跑（只读连接 + 运行前后主库 SHA-256 不变断言）。
  · 写前先 `python tools/db_snapshot.py create <tag>` 建一致性快照；
    写后跑 `tools/healthcheck.py --strict` 与 `tools/data_authority_audit.py --strict`。

用法
----
    python tools/school_location_province_fix_apply.py            # 干跑（默认）
    python tools/school_location_province_fix_apply.py --apply    # 定向写入 A+B 两类
    python tools/school_location_province_fix_apply.py --check    # 只读核验修复已落库且无残留
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools"))

from audit_school_location_fix_dryrun import build_plan  # noqa: E402
from school_location_backfill import MARK  # noqa: E402
from school_fee_range import PROVINCES  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
EXPECT_A = 26   # 拍板口径：A 类高置信修复 26 行
EXPECT_B = 423  # 拍板口径：B 类 backfill 省份短名化 423 行


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def c_fingerprint(con: sqlite3.Connection, plan: dict) -> dict[tuple[str, int], tuple]:
    """C 类（人工核定/待复核）行指纹：写前记录、写后逐行比对必须完全一致。"""
    keys = [(x["school_id"], x["year"]) for x in plan["cat_a_review"]]
    out: dict[tuple[str, int], tuple] = {}
    for sid, year in keys:
        r = con.execute(
            "SELECT province, city, campus_name, raw FROM school_location WHERE school_id=? AND year=?",
            (sid, year),
        ).fetchone()
        out[(sid, year)] = tuple(r) if r else None
    return out


def non_short_province_rows(con: sqlite3.Connection) -> list[tuple]:
    return [
        (sid, year, p)
        for sid, year, p in con.execute("SELECT school_id, year, province FROM school_location")
        if p is not None and p not in PROVINCES
    ]


def apply(con: sqlite3.Connection, plan: dict) -> list[str]:
    """在已开启的事务内执行 A+B 定向更新，返回读回校验问题列表（空=通过）。"""
    a_rows = plan["cat_a_high"]
    b_rows = plan["cat_b"]
    bad: list[str] = []

    # 1) 逐行定向 UPDATE：A 类改 (province, city)
    for x in a_rows:
        cur = con.execute(
            "UPDATE school_location SET province=?, city=? "
            "WHERE school_id=? AND year=? AND province IS ? AND city IS ?",
            (x["new_province"], x["new_city"], x["school_id"], x["year"],
             x["old_province"], x["old_city"]),
        )
        if cur.rowcount != 1:
            bad.append(f"A 更新命中 {cur.rowcount} 行（预期 1）：{x['school_id']}/{x['year']}")
    # 2) B 类只改 province，且限定 raw=MARK（仅 backfill 校级校址行）
    for x in b_rows:
        cur = con.execute(
            "UPDATE school_location SET province=? "
            "WHERE school_id=? AND year=? AND province IS ? AND city IS ? AND raw=?",
            (x["new_province"], x["school_id"], x["year"],
             x["old_province"], x["city"], MARK),
        )
        if cur.rowcount != 1:
            bad.append(f"B 更新命中 {cur.rowcount} 行（预期 1）：{x['school_id']}/{x['year']}")
    if bad:
        return bad

    # 3) 全量读回：A 类 (province, city) 必须等于新值
    for x in a_rows:
        got = con.execute(
            "SELECT province, city FROM school_location WHERE school_id=? AND year=?",
            (x["school_id"], x["year"]),
        ).fetchone()
        if tuple(got or ()) != (x["new_province"], x["new_city"]):
            bad.append(f"A 读回不一致 {x['school_id']}/{x['year']}: {got} != {(x['new_province'], x['new_city'])}")
    # 4) 全量读回：B 类 province 必须等于短名，city 原样
    for x in b_rows:
        got = con.execute(
            "SELECT province, city FROM school_location WHERE school_id=? AND year=?",
            (x["school_id"], x["year"]),
        ).fetchone()
        if tuple(got or ()) != (x["new_province"], x["city"]):
            bad.append(f"B 读回不一致 {x['school_id']}/{x['year']}: {got} != {(x['new_province'], x['city'])}")
    # 5) 省份取值全部为短名（不再有城市全称/「中国香港」等）
    dirty = non_short_province_rows(con)
    if dirty:
        bad.append(f"仍存在非短名省份 {len(dirty)} 行，示例：{dirty[:3]}")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description="school_location 省份修复定向写入（仅 A+B 两类）")
    ap.add_argument("--db", default=str(DB), help="数据库路径")
    ap.add_argument("--apply", action="store_true", help="真执行定向 UPDATE（默认干跑）")
    ap.add_argument("--check", action="store_true", help="只读核验修复已落库且无残留")
    args = ap.parse_args()

    db_path = Path(args.db).resolve()

    if args.check:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            plan = build_plan(con)
            total = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
            dirty = non_short_province_rows(con)
        finally:
            con.close()
        problems = []
        if plan["cat_a_high"]:
            problems.append(f"A 类仍有待修复 {len(plan['cat_a_high'])} 行")
        if plan["cat_b"]:
            problems.append(f"B 类仍有待修复 {len(plan['cat_b'])} 行")
        if dirty:
            problems.append(f"仍有非短名省份 {len(dirty)} 行")
        if problems:
            for p in problems:
                print(f"FAIL {p}")
            return 1
        print(f"PASS --check：school_location 共 {total} 行；A/B 待修复 0 行、省份全部为短名；"
              f"重算待复核 C 类 {len(plan['cat_a_review'])} 行（含已修复但原文缺省的 A 类行，均未再改动）")
        return 0

    if args.apply:
        con = sqlite3.connect(str(db_path), timeout=60)
        con.execute("PRAGMA busy_timeout = 60000")
        try:
            con.execute("BEGIN IMMEDIATE")
            plan = build_plan(con)
            n_a, n_b = len(plan["cat_a_high"]), len(plan["cat_b"])
            if n_a == 0 and n_b == 0:
                con.rollback()
                print("无待修复行（已应用过或数据已一致），未做任何修改")
                return 0
            if (n_a, n_b) != (EXPECT_A, EXPECT_B):
                con.rollback()
                print(f"ROLLBACK 计划行数与拍板口径不符：A={n_a} B={n_b}，预期 A={EXPECT_A} B={EXPECT_B}；拒绝写入",
                      file=sys.stderr)
                return 1

            total_before = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
            c_before = c_fingerprint(con, plan)
            bad = apply(con, plan)
            if not bad:
                total_after = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
                if total_after != total_before:
                    bad.append(f"总行数变化：{total_before} → {total_after}")
                c_after = c_fingerprint(con, plan)
                changed_c = [k for k in c_before if c_before[k] != c_after.get(k)]
                if changed_c:
                    bad.append(f"C 类人工/待复核行被改动 {len(changed_c)} 行：{changed_c[:3]}")
            if bad:
                con.rollback()
                for b in bad:
                    print(f"ROLLBACK 校验失败：{b}", file=sys.stderr)
                return 1
            con.commit()
            print(f"APPLY 成功：A 类定向修复 {n_a} 行，B 类省份短名化 {n_b} 行，合计 {n_a + n_b} 行；"
                  f"C 类 {len(c_before)} 行原样未动；总行数 {total_before} 不变")
        except Exception as exc:  # noqa: BLE001
            con.rollback()
            print(f"ROLLBACK 异常：{exc}", file=sys.stderr)
            return 1
        finally:
            con.close()
        return 0

    # 默认干跑：只读 + SHA-256 不变断言
    before = sha256(db_path)
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        plan = build_plan(con)
        total = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
        dirty = non_short_province_rows(con)
    finally:
        con.close()
    after = sha256(db_path)
    assert before == after, "干跑期间数据库文件发生变化！"

    a_rows, b_rows = plan["cat_a_high"], plan["cat_b"]
    print(f"[dry-run] school_location 共 {total} 行（db sha256={before[:16]}… 未变）")
    print(f"[dry-run] 计划：A 类高置信修复 {len(a_rows)} 行 + B 类 backfill 省份短名化 {len(b_rows)} 行 "
          f"= {len(a_rows) + len(b_rows)} 行；C 类 {len(plan['cat_a_review'])} 行不触碰")
    print("[dry-run] A 类理由分布：" + "，".join(f"{k}={v}" for k, v in Counter(x["reason"] for x in a_rows).most_common()))
    print("[dry-run] A 类明细：")
    for x in a_rows:
        print(f"    {x['school_id']} {x['year']}: ({x['old_province']}, {x['old_city']}) → "
              f"({x['new_province']}, {x['new_city']})  [{x['reason']}]")
    print("[dry-run] B 类省份映射 Top10：" + "，".join(
        f"{k}={v}" for k, v in Counter((x['old_province'], x['new_province']) for x in b_rows).most_common(10)))
    print(f"[dry-run] 当前非短名省份残留 {len(dirty)} 行（A+B 应用后应为 0）")
    if (len(a_rows), len(b_rows)) != (EXPECT_A, EXPECT_B):
        print(f"[dry-run] 注意：计划行数 ({len(a_rows)}, {len(b_rows)}) 与拍板口径 ({EXPECT_A}, {EXPECT_B}) 不一致")
    print("\n[干跑] 未写库。确认快照已建（tools/db_snapshot.py create <tag>）后加 --apply 执行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
