#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""诊断：方案里「录取概率」这一列，和当年的真实录取结果差多少。

与 diag_prob_calibration.py 的分工：
  * 那个脚本量的是**总体**校准（假想考生位次网格）；
  * 这个脚本量的是**方案级**校准 —— 家长屏幕上真正看到的 80 行。

做法：方案的目标年已经有官方投档线（2026 的线已经在库里），
所以可以直接把每个槽位和真实投档线对上：
    真实录取 = 考生位次 < 该专业当年实际投档位次
（1:1 投档，位次更靠前即录取；退档另论，不在本诊断范围）

然后按档位汇总：引擎给的 admit_prob 均值 vs 真实录取率。

用法：
    python tools/diag/diag_plan_prob_truth.py
    python tools/diag/diag_plan_prob_truth.py --year 2025
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DB = ROOT / "data" / "gaokao.db"

# profile_id 形如 web-2026-一段-20000-物理化学生物
PROFILE_RE = re.compile(r"^(?:web|demo)-(\d{4})-(一段|二段)-(\d+)-")


def rank_of(profile_id: str) -> tuple[int, str] | None:
    m = PROFILE_RE.match(profile_id or "")
    if not m:
        return None
    return int(m.group(3)), m.group(2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--year", type=int, default=2026)
    ap.add_argument("--db", default=str(DB))
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row

    # 当年官方投档线（只取真实记录，排除占位行）
    actual = {}
    for r in con.execute(
        """SELECT program_id, min_rank FROM admit_record
           WHERE year = ? AND batch IN ('一段','二段') AND min_rank IS NOT NULL
             AND record_id NOT IN (SELECT record_id FROM v_admit_one_placeholder)""",
        (args.year,),
    ):
        actual.setdefault(r["program_id"], []).append(float(r["min_rank"]))

    plans = list(con.execute(
        "SELECT plan_id, profile_id, segment FROM vol_plan WHERE target_year = ?",
        (args.year,)))
    print(f"目标年 {args.year}：{len(plans)} 个方案，"
          f"{len(actual):,} 个招生单元有当年投档线\n")
    if not plans:
        return 0

    by_tier: dict[str, list[tuple[float, int]]] = {}
    per_plan = []
    for p in plans:
        got = rank_of(p["profile_id"])
        if got is None:
            continue
        rank_c, seg = got
        rows = list(con.execute(
            """SELECT slot_no, tier, program_id, admit_prob
               FROM vol_plan_slot WHERE plan_id = ? ORDER BY slot_no""",
            (p["plan_id"],)))
        hit = []
        for s in rows:
            lines = actual.get(s["program_id"])
            if not lines:
                continue
            # 同专业多条记录（不同批次）时取最宽松口径无意义，
            # 直接要求唯一；不唯一就跳过，不猜。
            if len(lines) > 1:
                continue
            truth = 1 if rank_c < lines[0] else 0
            by_tier.setdefault(s["tier"], []).append(
                (float(s["admit_prob"] or 0), truth))
            hit.append((float(s["admit_prob"] or 0), truth))
        if hit:
            per_plan.append((p["plan_id"], rank_c, hit))

    print(f"{'档位':<6}{'样本':>8}{'引擎 admit_prob 均值':>22}{'真实录取率':>12}{'偏差':>10}")
    print("-" * 60)
    for tier in ("冲", "稳", "保"):
        sub = by_tier.get(tier, [])
        if not sub:
            continue
        pm = statistics.mean(p for p, _t in sub)
        tr = statistics.mean(t for _p, t in sub)
        print(f"{tier:<6}{len(sub):>8,}{pm * 100:>20.1f}%{tr * 100:>11.1f}%"
              f"{(tr - pm) * 100:>+9.1f}pp")
    print()

    print("逐方案（只列有当年投档线可比对的槽位）：")
    print(f"{'方案':<44}{'考生位次':>10}{'可比槽':>8}{'整体真实录取率':>16}")
    for pid, rank_c, hit in sorted(per_plan, key=lambda x: x[1]):
        tr = statistics.mean(t for _p, t in hit)
        print(f"{pid:<44}{rank_c:>10,}{len(hit):>8}{tr * 100:>15.1f}%")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
