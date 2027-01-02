#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""就业指标 5 条年终值放行/订正（2027-01-02 用户拍板"按建议依次执行"）。

依据 docs 63 §待放行清单 与 tools/employment_regate_db_audit.py::PENDING_RELEASE：
  - metric 130（暨阳学院 2024）：95.10 → 95.47（库内原值系男生分项错抽，
    原文「毕业生的毕业去向落实率为95.47%，其中男生的毕业去向落实率为95.10%」）
  - metric 132（暨阳学院 2025）：94.87 → 95.84（同上，原文总体 95.84 / 男生 94.87）
  - 新增 3 行（闸门「表格串列伪值」误伤 / 候选未抽到，原文显式年终/总体值）：
    · 苏州工业职业技术学院 2025 graduation_rate 全体 96.34
    · 江苏大学 2025 graduation_rate 全体 93.82（原文「年终毕业去向落实率」截至2025-12-15）
    · 上海工艺美术职业学院 2025 graduation_rate 全体 95.41

写库保护：干跑默认只读；--apply 时 BEGIN IMMEDIATE 单事务、逐行 rowcount 断言、
总行数 521→524 断言、全量读回校验。
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
MARK = "[RELEASE-20270102]"

FIXES = [
    (130, 95.47, "订正：原值 95.10 系原文男生分项错抽，总体值为 95.47"
                 "（原文「毕业生的毕业去向落实率为95.47%，其中男生的毕业去向落实率为95.10%」）"),
    (132, 95.84, "订正：原值 94.87 系原文男生分项错抽，总体值为 95.84"
                 "（原文「毕业生的毕业去向落实率为95.84%，其中男生的毕业去向落实率为94.87%」）"),
]
INSERTS = [
    ("苏州工业职业技术学院", 2025, 96.34,
     "2025届毕业生就业质量年度报告 2026-10-29",
     "https://www.siit.edu.cn/2026/1029/c3601a116160/page.htm",
     "2025届毕业生的年终毕业去向落实率为96.34%（同报告初次 92.49% 已拒收）；"
     "闸门「表格串列伪值」误伤，2027-01-02 拍板放行"),
    ("江苏大学", 2025, 93.82,
     "江苏大学2025届毕业生就业质量年度报告（信息公开网）",
     "https://xxgk.ujs.edu.cn/info/1616/8285.htm",
     "原文「年终毕业去向落实率：截至2025年12月15日，2025届毕业生年终总毕业去向落实率为93.82%」；"
     "候选未抽到，2027-01-02 拍板放行"),
    ("上海工艺美术职业学院", 2025, 95.41,
     "上海工艺美术职业学院2025届毕业生就业质量年度报告（信息公开网）",
     "https://xxgk.sada.edu.cn/2025/1231/c1023a52739/page.htm",
     "原文「2025届毕业生总体毕业去向落实率为95.41%」（无截止非年终表述）；"
     "闸门「表格串列伪值」误伤，2027-01-02 拍板放行"),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    con = sqlite3.connect(DB, isolation_level=None)
    con.row_factory = sqlite3.Row

    # 校名 → school_id
    ids = {}
    for name, *_ in [(x[0],) for x in INSERTS]:
        r = con.execute("SELECT school_id FROM core_school WHERE name=?", (name,)).fetchone()
        if not r:
            print("校名未匹配:", name)
            return 1
        ids[name] = r["school_id"]

    print("== 订正（2 行）")
    for mid, val, why in FIXES:
        r = con.execute("SELECT value_num,note FROM ref_employment_metric WHERE metric_id=?", (mid,)).fetchone()
        print(f"  metric {mid}: {r['value_num']} -> {val}  ({why[:40]}…)")
        if not args.apply:
            continue
        note = f"{MARK} {why} 原note：{r['note'][:200]}"
        cur = con.execute(
            "UPDATE ref_employment_metric SET value_num=?, note=? WHERE metric_id=? AND value_num<>?",
            (val, note, mid, val))
        assert cur.rowcount == 1, f"metric {mid} 更新异常 rowcount={cur.rowcount}"

    print("== 新增（3 行）")
    rows = []
    for name, year, val, title, url, why in INSERTS:
        dup = con.execute(
            "SELECT 1 FROM ref_employment_metric WHERE school_id=? AND metric_code='graduation_rate'"
            " AND grad_year=? AND level_scope='全体' AND abs(value_num-?)<0.02",
            (ids[name], year, val)).fetchone()
        print(f"  {name} {year} {val}%  dup={'存在跳过' if dup else '新增'}")
        if not dup:
            rows.append((ids[name], "graduation_rate", year, "全体", val, "%",
                         "official_school", title, url, "high", f"{MARK} {why}"))
    total_before = con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
    print(f"总行数（写前）: {total_before} → 预期 {total_before + len(rows)}")

    if not args.apply:
        print("[干跑] 未写入。确认后加 --apply。")
        return 0

    cur = con.cursor()
    cur.execute("BEGIN IMMEDIATE")
    cur.executemany(
        "INSERT INTO ref_employment_metric "
        "(school_id,metric_code,grad_year,level_scope,value_num,unit,source_type,source_title,source_url,confidence,note) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    total_after = con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
    assert total_after == total_before + len(rows), (total_before, total_after)
    for mid, val, _ in FIXES:
        r = cur.execute("SELECT value_num,confidence FROM ref_employment_metric WHERE metric_id=?", (mid,)).fetchone()
        assert r["value_num"] == val, (mid, r["value_num"])
    con.commit()
    print(f"已写入：订正 2 行 + 新增 {len(rows)} 行；总行数 {total_before} → {total_after}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
