#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`school_location` C 类缺 `city` 11 行 · 受保护定向补全（只 UPDATE `city`，不覆盖人工值）。

拍板口径（2026-12-28 用户选 1，只读清单 `school_location_C类缺city_只读清单_2026-12-28`）：
C 类待复核行中 `city` 为空的 16 行里，11 行 `province` 已与 `core_school.province_std` 短名一致、
`core_school.city`（教育部名单校级城市）与 raw 地址区县归属互证且满足 BB37（≤6 字、不含
省/治区/自治/示范/位于）→ 补 `city = core_school.city`。
保留 NULL 5 行：
  · `SX00118/00119/00121/00124` 人工说明「城市未确证，留空」；
  · `S4165013094` 巴音郭楞职业技术学院：唯一可用值「巴音郭楞蒙古自治州」9 字含「自治」，
    触发 BB37（`healthcheck --strict`），按「宁可留空也不写错」保留 NULL
    （首轮曾误写入，已由 `school_location_city_fill_revert_bb37.py` 受保护回退）。

铁律
----
  · **只按主键 `(school_id, year)` 定向 UPDATE `city`**，条件 `province IS ? AND city IS NULL`；
    任何一行 rowcount != 1 立即整体 ROLLBACK；不碰 `province` / `campus_name` / `raw`，不做全表 DELETE。
  · 单事务 `BEGIN IMMEDIATE`：更新 → 逐行读回 → 其余 2,717 行指纹不变 → 总行数 2,728 不变 → 才 COMMIT。
  · 待补行集合必须与拍板清单 `EXPECTED_FIX`（11 行）**逐元组相等**，否则拒绝写入。
  · 默认干跑（只读连接 + 运行前后主库 SHA-256 不变断言）。
  · 写前先 `python tools/db_snapshot.py create <tag>` 建一致性快照；
    写后跑 `tools/healthcheck.py --strict` 与 `tools/data_authority_audit.py --strict`。

用法
----
    python tools/school_location_city_fill_apply.py            # 干跑（默认）
    python tools/school_location_city_fill_apply.py --apply    # 定向写入 11 行 city
    python tools/school_location_city_fill_apply.py --check    # 只读核验已落库且无待补行
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools"))

from audit_school_location_city_gap import build_report  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
TOTAL_ROWS = 2728
KEEP_EMPTY = 5  # 4 行 SX 人工留空 + S4165013094 地级自治州名触发 BB37 留空

# 拍板清单（11 行）：(school_id, year, province, city)
# 注：S4165013094 巴音郭楞职业技术学院不在其列 —— core_school.city「巴音郭楞蒙古自治州」
#     9 字含「自治」，触发 BB37，按「宁可留空也不写错」保留 NULL。
EXPECTED_FIX: tuple[tuple[str, int, str, str], ...] = (
    ("S4113013895", 2026, "河北", "廊坊市"),
    ("S4123010228", 2026, "黑龙江", "哈尔滨市"),
    ("S4133014703", 2026, "浙江", "湖州市"),
    ("S4135013763", 2026, "福建", "福州市"),
    ("S4137010868", 2026, "山东", "青岛市"),
    ("S4137012844", 2026, "山东", "泰安市"),
    ("S4141013565", 2026, "河南", "郑州市"),
    ("S4141013788", 2026, "河南", "郑州市"),
    ("S4143013032", 2026, "湖南", "长沙市"),
    ("S4143013036", 2026, "湖南", "长沙市"),
    ("S4152014577", 2026, "贵州", "贵阳市"),
)
EXPECT_FIX = len(EXPECTED_FIX)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def select_fixes(con: sqlite3.Connection) -> list[dict]:
    """从只读审计口径挑出仍可补 city 的行（与拍板清单比对在调用方/apply 内做）。"""
    rep = build_report(con)
    return [
        {"school_id": x["school_id"], "year": x["year"], "province": x["province"],
         "city": x["proposed_city"], "name": x["name"], "reason": x["reason"]}
        for x in rep["fillable"]
    ]


def keep_fingerprint(con: sqlite3.Connection, fix_keys: set[tuple[str, int]]) -> str:
    """除待修复行外的全部行内容指纹（写前写后必须一致）。"""
    h = hashlib.sha256()
    for row in con.execute(
            "SELECT school_id, year, province, city, campus_name, raw FROM school_location "
            "ORDER BY school_id, year"):
        if (row[0], row[1]) in fix_keys:
            continue
        h.update(repr(tuple(row)).encode("utf-8"))
    return h.hexdigest()


def apply(con: sqlite3.Connection, fixes: list[dict]) -> list[str]:
    """在已开启的事务内执行定向更新，返回校验问题列表（空=通过）。"""
    bad: list[str] = []
    for x in fixes:
        cur = con.execute(
            "UPDATE school_location SET city=? "
            "WHERE school_id=? AND year=? AND province IS ? AND city IS NULL",
            (x["city"], x["school_id"], x["year"], x["province"]),
        )
        if cur.rowcount != 1:
            bad.append(f"city 补全命中 {cur.rowcount} 行（预期 1）：{x['school_id']}/{x['year']}")
    if bad:
        return bad
    for x in fixes:
        got = con.execute(
            "SELECT province, city FROM school_location WHERE school_id=? AND year=?",
            (x["school_id"], x["year"]),
        ).fetchone()
        if tuple(got or ()) != (x["province"], x["city"]):
            bad.append(f"读回不一致 {x['school_id']}/{x['year']}: {got} != {(x['province'], x['city'])}")
    return bad


def verify_landed(con: sqlite3.Connection) -> list[str]:
    """只读核验：11 行期望值已落库、待补行 0、保留留空 5 行仍 NULL、总行数不变。"""
    bad: list[str] = []
    for sid, year, prov, city in EXPECTED_FIX:
        got = con.execute(
            "SELECT province, city FROM school_location WHERE school_id=? AND year=?", (sid, year)
        ).fetchone()
        if tuple(got or ()) != (prov, city):
            bad.append(f"期望未落库 {sid}/{year}: {got} != {(prov, city)}")
    rep = build_report(con)
    if rep["fillable"]:
        bad.append(f"仍有可补 city 行 {len(rep['fillable'])} 行未落库")
    if len(rep["keep_empty"]) != KEEP_EMPTY:
        bad.append(f"人工留空行数 {len(rep['keep_empty'])} != {KEEP_EMPTY}")
    for x in rep["keep_empty"]:
        got = con.execute(
            "SELECT city FROM school_location WHERE school_id=? AND year=?", (x["school_id"], x["year"])
        ).fetchone()
        if got and got[0] is not None:
            bad.append(f"人工留空行被写入 city：{x['school_id']} → {got[0]!r}")
    total = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
    if total != TOTAL_ROWS:
        bad.append(f"总行数 {total} != {TOTAL_ROWS}")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description="school_location C 类缺 city 11 行受保护定向补全")
    ap.add_argument("--db", default=str(DB), help="数据库路径")
    ap.add_argument("--apply", action="store_true", help="真执行定向 UPDATE（默认干跑）")
    ap.add_argument("--check", action="store_true", help="只读核验已落库且无待补行")
    args = ap.parse_args()

    db_path = Path(args.db).resolve()

    if args.check:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            bad = verify_landed(con)
        finally:
            con.close()
        if bad:
            for b in bad:
                print(f"FAIL {b}")
            return 1
        print(f"PASS --check：11 行 city 已按拍板清单落库；可补 0 行；保留留空 {KEEP_EMPTY} 行仍 NULL；"
              f"总行数 {TOTAL_ROWS} 不变")
        return 0

    if args.apply:
        con = sqlite3.connect(str(db_path), timeout=60)
        con.execute("PRAGMA busy_timeout = 60000")
        try:
            con.execute("BEGIN IMMEDIATE")
            fixes = select_fixes(con)
            got_set = {(x["school_id"], x["year"], x["province"], x["city"]) for x in fixes}
            if not fixes:
                con.rollback()
                print("无待补全行（已应用过或数据已一致），未做任何修改")
                return 0
            if len(fixes) != EXPECT_FIX or got_set != set(EXPECTED_FIX):
                con.rollback()
                print(f"ROLLBACK 待补行与拍板清单不一致：{len(fixes)} 行，预期 {EXPECT_FIX} 行；拒绝写入",
                      file=sys.stderr)
                for r in sorted(got_set - set(EXPECTED_FIX)):
                    print(f"  多出：{r}", file=sys.stderr)
                for r in sorted(set(EXPECTED_FIX) - got_set):
                    print(f"  缺少：{r}", file=sys.stderr)
                return 1
            fix_keys = {(x["school_id"], x["year"]) for x in fixes}
            total_before = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
            keep_before = keep_fingerprint(con, fix_keys)
            bad = apply(con, fixes)
            if not bad:
                total_after = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
                if total_after != total_before or total_after != TOTAL_ROWS:
                    bad.append(f"总行数变化：{total_before} → {total_after}（应 {TOTAL_ROWS}）")
                if keep_fingerprint(con, fix_keys) != keep_before:
                    bad.append("非目标行内容发生变化（其余 2,716 行被波及）")
            if bad:
                con.rollback()
                for b in bad:
                    print(f"ROLLBACK 校验失败：{b}", file=sys.stderr)
                return 1
            con.commit()
            print(f"APPLY 成功：C 类缺 city 定向补全 {len(fixes)} 行；"
                  f"其余 {total_before - len(fixes)} 行原样未动；总行数 {total_before} 不变")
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
        fixes = select_fixes(con)
        total = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
    finally:
        con.close()
    after = sha256(db_path)
    assert before == after, "干跑期间数据库文件发生变化！"

    got_set = {(x["school_id"], x["year"], x["province"], x["city"]) for x in fixes}
    print(f"[dry-run] school_location 共 {total} 行（db sha256={before[:16]}… 未变）")
    print(f"[dry-run] C 类仍缺 city 可补 {len(fixes)} 行（拍板口径 {EXPECT_FIX} 行）")
    for x in fixes:
        print(f"    {x['school_id']} {x['year']}: ({x['province']}, NULL) → "
              f"({x['province']}, {x['city']})  [{x['reason']}]")
    if len(fixes) != EXPECT_FIX or got_set != set(EXPECTED_FIX):
        print("[dry-run] 注意：待补行与拍板清单 EXPECTED_FIX 不一致，--apply 将拒绝写入")
    print("\n[干跑] 未写库。确认快照已建（tools/db_snapshot.py create <tag>）后加 --apply 执行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
