"""把被上一轮污染的 95 条 admit_record 回滚为书上「平行」章的原值。

污染机制：旧 _disambiguate 只查 batch='一段'，导致
  ① 提前批行覆盖平行批记录（3 条）
  ② 本科/专科同名多单元时，第二行覆盖第一行（92 条）
两者都表现为「库值比书值高」。回滚直接把 (min_score, min_rank) 写回书值。

用法：python tools/_rollback_scores.py        # 预演
      python tools/_rollback_scores.py --apply
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

con = sqlite3.connect(ROOT / "data" / "gaokao.db")
plan = json.load(open(ROOT / "data" / "_rollback_plan.json"))
apply_ = "--apply" in sys.argv

n = 0
for year, items in plan.items():
    for it in items:
        pid, y = it["program_id"], int(year)
        cur = con.execute(
            "SELECT record_id, min_score, min_rank, batch FROM admit_record"
            " WHERE year=? AND program_id=? AND batch='一段'", (y, pid)).fetchone()
        if not cur:
            print("  跳过(无一段记录)", pid)
            continue
        rid, cs, cr, cb = cur
        # 只回滚「当前值确实是被污染的那个值」的，避免误伤已修正的
        if cs != it["db_score"]:
            print(f"  跳过(值已变) {pid} 现={cs} 计划={it['db_score']}")
            continue
        n += 1
        if n <= 5:
            print(f"  {pid}  {cs}/{cr} -> {it['book_score']}/{it['book_rank']}")
        if apply_:
            con.execute("UPDATE admit_record SET min_score=?, min_rank=?, is_full=?"
                        " WHERE record_id=?",
                        (it["book_score"], it["book_rank"],
                         1 if it["book_rank"] else 0, rid))

print(f"\n{'已回滚' if apply_ else '待回滚'} {n} 条")
if apply_:
    con.commit()
    print("已提交")
