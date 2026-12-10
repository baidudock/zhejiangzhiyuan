"""G-05 学费/学制回填：把 school_plan_item 的学费与学制写进 core_program。

匹配口径：
  school_id + year + 规范化专业名（enroll_name 与 plan_item.major_name 严格相等）。
  招生网表格的专业名与投档表 enroll_name 通常完全一致，不做模糊匹配，
  避免「计算机类」错挂到「计算机科学与技术」。

用法：
    python etl/backfill_program_fields.py            # 干跑
    python etl/backfill_program_fields.py --apply    # 写入
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
sys.path.insert(0, str(ROOT / "etl"))


def norm(name: str) -> str:
    """统一括号与空白，全角转半角括号。"""
    s = (name or "").strip()
    s = s.replace("（", "(").replace("）", ")")
    s = re.sub(r"\s+", "", s)
    return s


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    items = con.execute("""
        SELECT school_id, year, major_name, plan_count, tuition, duration
        FROM school_plan_item WHERE tuition IS NOT NULL
    """).fetchall()
    print(f"计划明细 {len(items)} 条")

    # 建立 (school_id, year, norm_name) -> item
    index: dict[tuple[str, int, str], list[sqlite3.Row]] = {}
    for it in items:
        key = (it["school_id"], it["year"], norm(it["major_name"]))
        index.setdefault(key, []).append(it)

    programs = con.execute("""
        SELECT program_id, school_id, year, enroll_name, tuition, duration
        FROM core_program WHERE year >= 2026
    """).fetchall()

    updates = []
    ambiguous = 0
    for p in programs:
        key = (p["school_id"], p["year"], norm(p["enroll_name"]))
        cand = index.get(key)
        if not cand:
            continue
        if len(cand) > 1:
            # 同名多条若学费/学制一致（常见于同一专业的分方向重复行），取第一条即可
            vals = {(c["tuition"], c["duration"]) for c in cand}
            if len(vals) > 1:
                ambiguous += 1
                continue
        it = cand[0]
        # 学费合法性：真实学费不会低于 1000；低于此值多半是计划数/学制被误当学费
        item_tuition = it["tuition"] if (it["tuition"] or 0) >= 1000 else None
        item_duration = it["duration"]
        new_tuition = item_tuition if p["tuition"] is None else p["tuition"]
        new_duration = item_duration if p["duration"] is None else p["duration"]
        if new_tuition != p["tuition"] or new_duration != p["duration"]:
            updates.append((new_tuition, new_duration, p["program_id"]))

    print(f"可回填 {len(updates)} 个招生单元（同名多条跳过 {ambiguous}）")
    for t, d, pid in updates[:8]:
        row = con.execute("SELECT enroll_name FROM core_program WHERE program_id=?", (pid,)).fetchone()
        print(f"  {row[0][:30]:32} 学费={t} 学制={d}")

    if args.apply and updates:
        con.executemany("UPDATE core_program SET tuition=?, duration=? WHERE program_id=?", updates)
        con.commit()
        print(f"已写入 {len(updates)} 条")
    elif not args.apply:
        print("DRY-RUN（加 --apply 写入）")
    con.close()


if __name__ == "__main__":
    main()
