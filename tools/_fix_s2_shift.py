"""修一段记录上被错位的 min_score_s2 / min_rank_s2。

背景：旧版 _parse_value_row 按「数了几个数」硬映射列，而《投档及专业录取情况》
对缺席的列只是不打印该格，数字个数不变但语义整体左移，导致三类错位：

  形态 A（4,018 条）min_score_s2 = s1_min（= 一段线占位），min_rank_s2 = s2_min
      例：一段 490/空，s2 存成 (490, 484) —— 484 是真二段分，189814 丢了
  形态 B（105 条）  min_score_s2 = min_rank，min_rank_s2 = NULL
      例：一段 707/24，s2 存成 (24, None) —— 24 是位次被当成分数
  形态 C（415 条）  正常，s2 是真实二段分位次对，不动

修法：A、B 两类都是「s2 里没有一个可信的位次」，而二段记录里通常有完整的
二段分/位次（来自官方二段投档线表）。以二段记录为准回填，取不到就置空，
不猜值。全程只动 batch='一段' 的行。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "data" / "gaokao.db"


def main(apply: bool) -> None:
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    bad = cur.execute("""
        SELECT record_id, year, program_id, min_score, min_rank, avg_score,
               min_score_s2, min_rank_s2, source
          FROM admit_record
         WHERE batch = '一段'
           AND min_score_s2 IS NOT NULL
           AND (min_rank_s2 IS NULL OR min_rank_s2 < 1000)
    """).fetchall()

    print(f"待修复（一段记录的 s2 明显错位）：{len(bad)} 条")
    by_form = {"A": 0, "B": 0}
    for r in bad:
        by_form["B" if r["min_rank_s2"] is None else "A"] += 1
    print(f"  形态 A（s2 分数位存的是二段分）：{by_form['A']}")
    print(f"  形态 B（s2 分数位存的是位次）  ：{by_form['B']}")

    fixed_pair = 0
    cleared = 0
    if apply:
        for r in bad:
            # 找同 program 同年的二段记录，取它的 (分, 位次)
            src = cur.execute("""
                SELECT min_score, min_rank FROM admit_record
                 WHERE year = ? AND program_id = ? AND batch = '二段'
                   AND min_rank IS NOT NULL
                 ORDER BY min_rank DESC LIMIT 1
            """, (r["year"], r["program_id"])).fetchone()
            if src:
                cur.execute(
                    "UPDATE admit_record SET min_score_s2 = ?, min_rank_s2 = ?"
                    " WHERE record_id = ?", (src["min_score"], src["min_rank"], r["record_id"]))
                fixed_pair += 1
            else:
                cur.execute(
                    "UPDATE admit_record SET min_score_s2 = NULL, min_rank_s2 = NULL"
                    " WHERE record_id = ?", (r["record_id"],))
                cleared += 1
        con.commit()
        print(f"\n已提交：按二段记录回填 {fixed_pair} 条，无二段可依而置空 {cleared} 条")

    left = cur.execute("""
        SELECT COUNT(*) FROM admit_record
         WHERE batch = '一段' AND min_score_s2 IS NOT NULL
           AND (min_rank_s2 IS NULL OR min_rank_s2 < 1000)
    """).fetchone()[0]
    print(f"复查 剩余错位：{left}")
    con.close()


if __name__ == "__main__":
    main("--apply" in sys.argv)
