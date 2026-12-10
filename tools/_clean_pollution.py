"""清理两类历史污染（本会话早期未加守卫时产生的）。

污染 1：提前批行的 avg_score 被 UPDATE 到同 program 的一段记录上。
  判据：同 program 同时有 一段 与 提前批 两条记录，且 avg_score 相同。
  为什么可以断定是污染——2023 册浙大在「平行」章一行都没有（20 行全在
  「提前」章），却有一段记录带着平均分，唯一来源就是提前批那行。
  处理：把一段记录的 avg_score 置 NULL（xls 本就不含平均分）。

污染 2：min_score_s2/min_rank_s2 被写进非二段记录。
  判据：batch != '二段' 但 min_score_s2 非空。
  处理：置 NULL。

用法：python tools/_clean_pollution.py [--apply]
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
con = sqlite3.connect(ROOT / "data" / "gaokao.db")
apply_ = "--apply" in sys.argv

# --- 污染 1 ---
q1 = """
SELECT a1.record_id, a1.program_id, a1.avg_score
FROM admit_record a1
JOIN admit_record a2 ON a2.program_id = a1.program_id AND a2.batch = '提前批'
WHERE a1.batch = '一段'
  AND a1.source LIKE 'official_xls%'
  AND a1.avg_score IS NOT NULL
  AND a1.avg_score = a2.avg_score
"""
rows1 = con.execute(q1).fetchall()
print(f"污染 1（一段记录带了提前批的平均分）：{len(rows1)} 条")
for r in rows1[:5]:
    print("   ", r)

if apply_:
    con.executemany("UPDATE admit_record SET avg_score = NULL WHERE record_id = ?",
                    [(r[0],) for r in rows1])

# --- 污染 2：不存在 ---
#
# 曾怀疑「非二段记录带 min_score_s2」是污染，实测 4,432 条，实为设计使然：
# 一段未投满、剩余计划转二段续投的专业，书上一行同时给出一段分（596/55972）
# 与二段分（580/75732），而 xls 只有一段那条记录。把二段分挂在一段记录的
# min_score_s2 上，正是保留这份信息的唯一方式，不能清。
#
# 真正该清的是「二段记录又带了 min_score_s2」这种自指，实测 0 条。
n2 = con.execute("SELECT COUNT(*) FROM admit_record WHERE batch = '二段'"
                 " AND min_score_s2 IS NOT NULL").fetchone()[0]
print(f"\n自指异常（二段记录带 min_score_s2）：{n2} 条")
if apply_ and n2:
    con.execute("UPDATE admit_record SET min_score_s2 = NULL, min_rank_s2 = NULL"
                " WHERE batch = '二段'")

if apply_:
    con.commit()
    print("\n已提交")
    print("复查 污染 1 剩余:", len(con.execute(q1).fetchall()))
    print("复查 自指异常剩余:", con.execute(
        "SELECT COUNT(*) FROM admit_record WHERE batch='二段' AND min_score_s2 IS NOT NULL"
    ).fetchone()[0])
else:
    print("\n预演模式，加 --apply 执行")
