#!/usr/bin/env python3
"""Backfill school-level 办学地点 for schools whose charter yielded no campus clause.

## 这个脚本解决什么

`school_location` 由 `etl/school_fee_range.py` 从章程的 campus 条款抽出来。
但章程里那 3,180 条「campus」条款**全是通讯地址**，很多学校（尤其北京、上海
的部属院校）章程正文只写「我校地址：北京市海淀区…」而不写校区分配，
抽取器提不出「市」就留空 —— 于是 2026 年有 431 所学校一条地点都没有。

这 431 校的城市其实**早就确定**：`core_school.province/city` 来自教育部
学校标识码名录（学校注册地），是校级口径的权威值，不是猜的。

## 口径必须写清楚

这是**校级校址**，不是**校区级**。因此：

* `campus_name` 一律留 NULL —— 校区未知就说未知，不拿「校本部」顶替。
* `raw` 写入来源标记，导出侧/审计侧据此区分「校区级」与「校级」。
* 只给**该年份一条都没有**的学校补，绝不在已有校区级数据的学校上再加一行 ——
  那会让 `plan_export` 的 `LEFT JOIN school_location` 把槽位行数翻倍。

## 幂等

`(school_id, year)` 已有任意一行就跳过。重跑安全。

Usage:
    python tools/school_location_backfill.py
    python tools/school_location_backfill.py --apply
    python tools/school_location_backfill.py --year 2026 --apply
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
sys.path.insert(0, str(ROOT))

from db_snapshot import create as create_snapshot  # noqa: E402
from etl import city_province  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
ROLLBACK = ROOT / "data" / "registry" / "school_location_backfill.json"
SNAPSHOT_LABEL = "pre_school_location_backfill"

MARK = "校级校址（教育部学校标识码名录，未区分校区）"

# 与 BB37 同一套城市合法性判据：宁可留空也不写错
BAD_CITY_PARTS = ("省", "治区", "自治", "示范", "位于")


def city_ok(city: str | None) -> bool:
    if not city:
        return False
    c = city.strip()
    if not c or len(c) > 6:
        return False
    return not any(k in c for k in BAD_CITY_PARTS)


def plan(con: sqlite3.Connection, year: int) -> dict[str, Any]:
    has_std = "province_std" in {r[1] for r in con.execute("PRAGMA table_info(core_school)")}
    std_col = "s.province_std" if has_std else "NULL"
    rows = list(con.execute(
        f"""SELECT s.school_id, s.name, s.province, s.city, {std_col} AS prov_std
             FROM core_school s
            WHERE EXISTS (SELECT 1 FROM core_program p
                           WHERE p.school_id = s.school_id AND p.year = ?)
              AND NOT EXISTS (SELECT 1 FROM school_location l
                               WHERE l.school_id = s.school_id AND l.year = ?)
            ORDER BY s.school_id""",
        (year, year),
    ))
    todo: list[dict[str, Any]] = []
    no_city: list[dict[str, Any]] = []
    bad_city: list[dict[str, Any]] = []
    for sid, name, prov, city, prov_std in rows:
        if not city_ok(city):
            (bad_city if city else no_city).append(
                {"school_id": sid, "name": name, "city": city})
            continue
        # school_location.province 口径是省份短名（如「北京」「浙江」），不能直接抄
        # core_school.province（后者多数存城市全称「北京市」「杭州市」，曾污染 423 行）。
        # 优先对齐 province_std（办学省，如哈工大威海→山东），再按 city 反查兜底。
        prov_short = (city_province.to_province(prov_std)
                      or city_province.to_province(city)
                      or city_province.to_province(prov))
        todo.append({"school_id": sid, "name": name,
                     "province": prov_short, "city": city.strip()})

    marks = ",".join("?" * len(todo)) if todo else None
    impact = 0
    if marks:
        impact = con.execute(
            f"""SELECT COUNT(*) FROM core_program
                 WHERE year = ? AND school_id IN ({marks})""",
            [year] + [t["school_id"] for t in todo],
        ).fetchone()[0]
    return {"year": year, "candidates": len(rows), "todo": todo,
            "no_city": no_city, "bad_city": bad_city, "program_rows": impact}


def summarise(p: dict[str, Any]) -> str:
    lines = [
        f"{p['year']} 年有招生单元但无任何办学地点的学校：{p['candidates']}",
        f"可补（校级校址）：{len(p['todo'])} 校 / 覆盖 {p['program_rows']} 个招生单元",
        f"无 city 字段（保持空缺）：{len(p['no_city'])}",
        f"city 不合格（保持空缺）：{len(p['bad_city'])}",
    ]
    for r in (p["bad_city"] + p["no_city"])[:10]:
        lines.append(f"  ! {r['school_id']} {r['name']} city={r['city']!r}")
    return "\n".join(lines)


def apply(p: dict[str, Any]) -> dict[str, Any]:
    create_snapshot(SNAPSHOT_LABEL)
    con = sqlite3.connect(DB)
    inserted = 0
    try:
        con.execute("BEGIN IMMEDIATE")
        for t in p["todo"]:
            cur = con.execute(
                """INSERT INTO school_location
                     (school_id, year, province, city, campus_name, raw)
                   SELECT ?, ?, ?, ?, NULL, ?
                    WHERE NOT EXISTS (SELECT 1 FROM school_location
                                       WHERE school_id = ? AND year = ?)""",
                (t["school_id"], p["year"], t["province"], t["city"], MARK,
                 t["school_id"], p["year"]),
            )
            inserted += cur.rowcount
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    payload = {
        "applied_at": datetime.now().isoformat(timespec="seconds"),
        "snapshot_label": SNAPSHOT_LABEL,
        "year": p["year"],
        "granularity": "校级校址（未区分校区）",
        "mark": MARK,
        "inserted_rows": inserted,
        "program_rows_covered": p["program_rows"],
        "left_empty_no_city": p["no_city"],
        "left_empty_bad_city": p["bad_city"],
        "rollback": (
            "回滚：DELETE FROM school_location WHERE year=:year AND raw=:mark；"
            "或直接恢复 snapshot_label 指向的快照。"
        ),
        "rows": p["todo"],
    }
    ROLLBACK.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--year", type=int, default=2026)
    ap.add_argument("--apply", action="store_true", help="写库（默认只预演）")
    ap.add_argument("--db", default=str(DB), help="只给负向测试用")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{Path(args.db).resolve()}?mode=ro", uri=True)
    try:
        p = plan(con, args.year)
    finally:
        con.close()
    print(summarise(p))
    if not args.apply:
        print("\n预演结束。加 --apply 写库。")
        return 0
    payload = apply(p)
    print(f"\n已插入 {payload['inserted_rows']} 行（{payload['granularity']}）")
    print(f"回滚侧车：{ROLLBACK.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
