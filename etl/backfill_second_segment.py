"""G-07：把 2021–2024 二段记录的来源标签改为考试院官方 xls（幂等）。

数值本身不改。`tools/diag/_probe_g07.py` 已逐条核对：
2021=4,289 / 2022=4,202 / 2023=5,061 / 2024=6,990 行，
分数与位次对官方 xls 100% 一致；原 legacy_db 只是来源标签不可回溯。

用法：
    python etl/backfill_second_segment.py
    python etl/backfill_second_segment.py --apply
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
YEARS = (2021, 2022, 2023, 2024)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    total = 0
    for y in YEARS:
        n = con.execute(
            "SELECT COUNT(*) FROM admit_record"
            " WHERE year=? AND batch='二段' AND source='legacy_db'", (y,)
        ).fetchone()[0]
        print(y, "待更新", n)
        if args.apply and n:
            con.execute(
                "UPDATE admit_record SET source=?, confidence=1.0, verified=1"
                " WHERE year=? AND batch='二段' AND source='legacy_db'",
                (f"official_xls_{y}", y))
        total += n
    if args.apply:
        con.commit()
        print("已提交，更新", total, "条")
    else:
        print("dry-run，合计", total, "条；加 --apply 才写库")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
