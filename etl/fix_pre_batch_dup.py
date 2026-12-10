"""G-06 前置修复：清理「平行批数据被重复插成提前批」的污染记录。

## 问题

`admit_detail.py` 的 PDF 通道依赖 `sources._section_of()` 逐行推进章节状态。
章节只在遇到含「录取情况」的页眉行时才切换，**页间会无脑继承**。平行投档
章节开头的若干页若页眉缺失或措辞变体未被识别，`section` 仍停留在上一章的
"提前"，于是这些**平行批**行被标成 `batch='提前批'`。

提前批在 `_disambiguate()` 里是「库里必无记录」的分支，`lib_row` 恒为 None，
走 `INSERT OR IGNORE`——于是每一条这样的行都在库里多出一条提前批记录，
与 xls 通道写入的一段记录并存。

## 判据

同一 `(year, program_id)` 同时存在一段与提前批记录，且
**`min_score` 与 `min_rank` 完全一致**。两个不同招生通道不可能最低分与位次
分毫不差；这只能是同一条数据的副本。

真实双通道会长这样（2023 浙师大 小学教育(师范)）：
    提前批 643/16867（定向培养）  一段 598/54449
分数差 45 分、位次差 3.7 万，不会被误删。

## 顺带修一个写库错误

原 `INSERT` 把 `plan_count` 也写成了 `r["admit"]`（录取人数），
导致提前批的「计划数」其实是录取数。书上提前批章节只有录取人数一列，
计划数本就未知，正确做法是留 NULL 而不是填一个假的。

幂等；默认 dry-run，加 `--apply` 才写库。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "gaokao.db"

# 只动 PDF 通道写入的提前批；军校/公安计划导入的行没有分数，不在判据内
DUP_SQL = """
SELECT a.record_id, a.year, p.school_id, p.enroll_name, a.min_score, a.min_rank
  FROM admit_record a
  JOIN admit_record b
    ON b.year = a.year AND b.program_id = a.program_id AND b.batch = '一段'
  JOIN core_program p ON p.program_id = a.program_id
 WHERE a.batch = '提前批'
   AND a.source = 'official_pdf'
   AND a.min_score IS NOT NULL
   AND a.min_score = b.min_score
   AND a.min_rank  IS NOT NULL
   AND a.min_rank  = b.min_rank
"""

# 提前批计划数被写成了录取数：book 上只有「录取人数」一列
FAKE_PLAN_SQL = """
SELECT COUNT(*) FROM admit_record
 WHERE batch = '提前批' AND source = 'official_pdf'
   AND plan_count IS NOT NULL
"""

# 提前批不是分段投档，segment 应为 NULL
FAKE_SEGMENT_SQL = """
SELECT COUNT(*) FROM admit_record
 WHERE batch = '提前批' AND source = 'official_pdf' AND segment IS NOT NULL
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只报告）")
    args = ap.parse_args()

    if not DB.exists():
        print(f"数据库不存在：{DB}")
        return 2
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    dups = con.execute(DUP_SQL).fetchall()
    fake_plan = con.execute(FAKE_PLAN_SQL).fetchone()[0]

    print(f"疑似重复（与同年同单元一段记录完全同分同位次）：{len(dups)} 条")
    by_school: dict[str, int] = {}
    for r in dups:
        by_school[r["school_id"]] = by_school.get(r["school_id"], 0) + 1
    for sid, n in sorted(by_school.items(), key=lambda x: -x[1]):
        nm = con.execute("SELECT name FROM core_school WHERE school_id=?",
                         (sid,)).fetchone()
        print(f"  {n:4d}  {nm[0] if nm else sid}")

    years: dict[int, int] = {}
    for r in dups:
        years[r["year"]] = years.get(r["year"], 0) + 1
    print("  按年份：", dict(sorted(years.items())))

    fake_segment = con.execute(FAKE_SEGMENT_SQL).fetchone()[0]
    print()
    print(f"提前批 plan_count 非空（应为 NULL，实为录取数）：{fake_plan} 条")
    print(f"提前批 segment 非空（提前批不是分段投档）      ：{fake_segment} 条")

    if not args.apply:
        print()
        print("dry-run，未写库。加 --apply 执行。")
        con.close()
        return 0

    ids = [r["record_id"] for r in dups]
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        ph = ",".join("?" * len(chunk))
        con.execute(f"DELETE FROM admit_record WHERE record_id IN ({ph})", chunk)
    con.execute("""UPDATE admit_record SET plan_count = NULL, segment = NULL
                    WHERE batch = '提前批' AND source = 'official_pdf'
                      AND (plan_count IS NOT NULL OR segment IS NOT NULL)""")
    con.commit()

    left = con.execute(DUP_SQL).fetchall()
    print()
    print(f"已删除 {len(ids)} 条重复；复查残留 {len(left)} 条")
    print(f"已把提前批 plan_count / segment 置空：{fake_plan} / {fake_segment} 条")
    con.close()
    return 0 if not left else 1


if __name__ == "__main__":
    sys.exit(main())
