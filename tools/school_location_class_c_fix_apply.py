#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""`school_location` C 类待复核行 · 逐条核对后的定向补全（仅 17 行，不覆盖人工核定值）。

背景：A+B 两类 449 行落库后，`audit_school_location_fix_dryrun.build_plan()` 按写前口径
仍把 61 行列为 C 类待复核。逐条核对（真值 = `core_school.province_std` 短名）结论：

  · **44 行保留原值、不动**：原省份与真值一致，新抽取更差或为空（如 北京/北京、
    内蒙古/锡林浩特市，以及 SX 人工核定说明行）——原值就是对的。
  · **17 行可定向补全（本脚本）**：
      - 16 行原省份正确、`city` 为空，新抽取已得到可信 `city`
        （长春市、南京市、金华市、杭州市、福州市、郑州市、长沙市、南宁市、柳州市、
         昆明市、西安市、乌鲁木齐市、和田地区、阿克苏地区、喀什地区、上海）；
      - 1 行 `S4165014678` 原 `(None, '州阿图什市')` → `(新疆, 阿图什市)`：
        省按 `province_std` 补齐，`city` 去掉残留的自治州「州」字。
  · 城市合法性 `_valid_city()`：以「市」结尾，或直辖市 `city == province`，或真实地级
    「地区」白名单 `PREFECTURE_REGIONS`；「福州地区」（福州大学城地名，非行政区）被排除。

铁律
----
  · **只按主键 `(school_id, year)` 定向 UPDATE**，旧值做乐观并发条件（`IS ?` 兼容 NULL），
    任何一行 rowcount != 1 立即整体 ROLLBACK；不做全表 DELETE。
  · 单事务 `BEGIN IMMEDIATE`：更新 → 逐行读回 → 其余全部行（含 C 类保留行）指纹不变 →
    总行数不变 → 才 COMMIT；异常自动 ROLLBACK。
  · 默认干跑（只读连接 + 运行前后主库 SHA-256 不变断言）。
  · 写前先 `python tools/db_snapshot.py create <tag>` 建一致性快照；
    写后跑 `tools/healthcheck.py --strict` 与 `tools/data_authority_audit.py --strict`。

用法
----
    python tools/school_location_class_c_fix_apply.py            # 干跑（默认）
    python tools/school_location_class_c_fix_apply.py --apply    # 定向写入 17 行
    python tools/school_location_class_c_fix_apply.py --check    # 只读核验已落库且无待补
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

from audit_school_location_fix_dryrun import build_plan  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
EXPECT_C_FIX = 17  # 拍板口径：C 类逐条核对后可定向补全 17 行（其余 44 行保留原值）

# 真实地级「地区」行政区（新疆/西藏/黑龙江）；「福州地区」等大学城地名不在其列，不当作城市。
PREFECTURE_REGIONS = frozenset({
    "喀什地区", "和田地区", "阿克苏地区", "塔城地区", "阿勒泰地区", "阿里地区", "大兴安岭地区",
})


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _valid_city(city: str | None, prov_short: str | None) -> bool:
    """新抽取的 city 是否可作为城市值：市 / 直辖市 city==province / 真实地级地区白名单。"""
    if not city or len(city) > 8:
        return False
    if any(bad in city for bad in ("教育部", "已录", "校区", "学院", "大学", "自治区")):
        return False
    if prov_short and city == prov_short:
        return True  # 直辖市「市即省」，与既有口径（北京/北京、天津/天津）一致
    if city.endswith("市"):
        return True
    if city.endswith("地区"):
        return city in PREFECTURE_REGIONS
    return False


def select_c_fix(plan: dict) -> list[dict]:
    """从 C 类待复核行里挑出可定向补全的行（规则确定、可解释，不猜）。"""
    out: list[dict] = []
    for x in plan["cat_a_review"]:
        op, oc = x["old_province"], x["old_city"]
        np_, nc, truth = x["new_province"], x["new_city"], x["truth_short"]
        if not _valid_city(nc, truth):
            continue
        if op is None and np_ is None and truth:
            out.append({**x, "fix_kind": "province+city",
                        "fix_province": truth, "fix_city": nc,
                        "fix_reason": "原省为空且 city 残留前缀 → 按 province_std 补省并清洗 city"})
        elif op and truth and op == truth and not oc:
            out.append({**x, "fix_kind": "city",
                        "fix_province": op, "fix_city": nc,
                        "fix_reason": "原省正确、city 为空 → 补 city"})
    return out


def keep_fingerprint(con: sqlite3.Connection, fix_keys: set[tuple[str, int]]) -> str:
    """除待修复行外的全部行内容指纹（写前写后必须一致，守住 C 类保留行与其它行不被波及）。"""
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
            "UPDATE school_location SET province=?, city=? "
            "WHERE school_id=? AND year=? AND province IS ? AND city IS ?",
            (x["fix_province"], x["fix_city"], x["school_id"], x["year"],
             x["old_province"], x["old_city"]),
        )
        if cur.rowcount != 1:
            bad.append(f"C 补全命中 {cur.rowcount} 行（预期 1）：{x['school_id']}/{x['year']}")
    if bad:
        return bad
    for x in fixes:
        got = con.execute(
            "SELECT province, city FROM school_location WHERE school_id=? AND year=?",
            (x["school_id"], x["year"]),
        ).fetchone()
        if tuple(got or ()) != (x["fix_province"], x["fix_city"]):
            bad.append(f"C 读回不一致 {x['school_id']}/{x['year']}: {got} != "
                       f"{(x['fix_province'], x['fix_city'])}")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description="school_location C 类待复核行定向补全（17 行）")
    ap.add_argument("--db", default=str(DB), help="数据库路径")
    ap.add_argument("--apply", action="store_true", help="真执行定向 UPDATE（默认干跑）")
    ap.add_argument("--check", action="store_true", help="只读核验已落库且无待补行")
    args = ap.parse_args()

    db_path = Path(args.db).resolve()

    if args.check:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            plan = build_plan(con)
            fixes = select_c_fix(plan)
            total = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
        finally:
            con.close()
        if fixes:
            for x in fixes:
                print(f"FAIL 仍有待补全：{x['school_id']}/{x['year']} "
                      f"({x['old_province']}, {x['old_city']}) → ({x['fix_province']}, {x['fix_city']})")
            return 1
        print(f"PASS --check：school_location 共 {total} 行；C 类待补全 0 行；"
              f"重算待复核 {len(plan['cat_a_review'])} 行（均为原值正确但章程原文未写省名/"
              f"抽取无法复现的行，未再改动）")
        return 0

    if args.apply:
        con = sqlite3.connect(str(db_path), timeout=60)
        con.execute("PRAGMA busy_timeout = 60000")
        try:
            con.execute("BEGIN IMMEDIATE")
            plan = build_plan(con)
            fixes = select_c_fix(plan)
            if not fixes:
                con.rollback()
                print("无待补全行（已应用过或数据已一致），未做任何修改")
                return 0
            if len(fixes) != EXPECT_C_FIX:
                con.rollback()
                print(f"ROLLBACK 待补全行数与拍板口径不符：{len(fixes)}，预期 {EXPECT_C_FIX}；拒绝写入",
                      file=sys.stderr)
                return 1
            fix_keys = {(x["school_id"], x["year"]) for x in fixes}
            total_before = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
            keep_before = keep_fingerprint(con, fix_keys)
            bad = apply(con, fixes)
            if not bad:
                total_after = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
                if total_after != total_before:
                    bad.append(f"总行数变化：{total_before} → {total_after}")
                if keep_fingerprint(con, fix_keys) != keep_before:
                    bad.append("非目标行内容发生变化（C 类保留行/其它行被波及）")
            if bad:
                con.rollback()
                for b in bad:
                    print(f"ROLLBACK 校验失败：{b}", file=sys.stderr)
                return 1
            con.commit()
            n_city = sum(1 for x in fixes if x["fix_kind"] == "city")
            n_pc = len(fixes) - n_city
            print(f"APPLY 成功：C 类定向补全 {len(fixes)} 行（补 city {n_city} 行 + 修 province/city {n_pc} 行）；"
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
        plan = build_plan(con)
        fixes = select_c_fix(plan)
        total = con.execute("SELECT COUNT(*) FROM school_location").fetchone()[0]
    finally:
        con.close()
    after = sha256(db_path)
    assert before == after, "干跑期间数据库文件发生变化！"

    print(f"[dry-run] school_location 共 {total} 行（db sha256={before[:16]}… 未变）")
    print(f"[dry-run] C 类待复核 {len(plan['cat_a_review'])} 行：可定向补全 {len(fixes)} 行，"
          f"保留原值 {len(plan['cat_a_review']) - len(fixes)} 行（含人工核定行）")
    for x in fixes:
        print(f"    {x['school_id']} {x['year']}: ({x['old_province']}, {x['old_city']}) → "
              f"({x['fix_province']}, {x['fix_city']})  [{x['fix_reason']}]")
    if len(fixes) != EXPECT_C_FIX:
        print(f"[dry-run] 注意：待补全 {len(fixes)} 行与拍板口径 {EXPECT_C_FIX} 行不一致")
    print("\n[干跑] 未写库。确认快照已建（tools/db_snapshot.py create <tag>）后加 --apply 执行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
