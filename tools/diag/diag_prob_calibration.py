#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""诊断：admit_prob 到底是不是「录取概率」。

背景
----
导出表和页面上一直把这个数印成「录取概率」。但它是
`volunteer_engine.admit_prob()` 的 sigmoid 加权平均：

    p = Σ w_i · sigmoid((r_i - rank_c) / (0.08 · r_i)) / Σ w_i

r_i 是历史各年的投档位次。这玩意儿是「考生位次相对历年投档线的
平滑位置」，**不是**频率意义上的概率：录取是阈值判定，不是随机抽签。
sigmoid 的展宽纯粹是模型噪声。

实测症状：保档显示 84%，实际录取率 97–100%；冲档显示 25%，实际 1%。

本脚本干什么
------------
用滚动回测的样本把「引擎给的 p」和「真实录取结果」对上，看两者差多远、
形状是否单调。做法：

  1. 对目标年 Y，只用 Y 之前的年份训练，得到每个血缘的 Forecast f；
  2. 对每个血缘，在真实投档位次 actual 附近的**对数网格**上取一批
     假想考生位次 rank_c（0.3×actual ～ 3.0×actual）；
  3. 算 p = admit_prob(rank_c, f)；
  4. 真值 = (rank_c < actual)，即考生位次比实际投档线靠前 → 被录取；
  5. 按 p 分桶，统计每桶的真实录取率。

如果 p 是校准的，每桶的真实录取率应该 ≈ 桶中心。
如果不是，就得到一张「p → 真实录取率」的单调映射表，
可以直接拿来做显示层校准。

用法：
    python tools/diag/diag_prob_calibration.py
    python tools/diag/diag_prob_calibration.py --years 2024,2025,2026
"""
from __future__ import annotations

import argparse
import math
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "etl"))

from volunteer_engine import (  # noqa: E402
    admit_prob,
    forecast_lineage,
    load_control_lines,
    load_score_rank_indexes,
    tier_of,
)

DB = ROOT / "data" / "gaokao.db"

# 假想考生位次相对真实投档线的倍数网格（对数均匀）
RATIOS = [0.30, 0.35, 0.40, 0.45, 0.50, 0.55, 0.60, 0.65, 0.70, 0.75,
          0.80, 0.85, 0.90, 0.95, 1.00, 1.05, 1.10, 1.20, 1.30, 1.50,
          1.70, 2.00, 2.50, 3.00]

BUCKETS = [(0.00, 0.05), (0.05, 0.15), (0.15, 0.30), (0.30, 0.45),
           (0.45, 0.60), (0.60, 0.70), (0.70, 0.80), (0.80, 0.90),
           (0.90, 0.95), (0.95, 1.0001)]


def load_history(con: sqlite3.Connection, batch: str = "一段"):
    sql = """
    SELECT p.lineage_key, ar.year, ar.min_score, ar.min_rank,
           ar.plan_count, ar.admit_count
    FROM core_program p
    JOIN admit_record ar ON ar.program_id = p.program_id
    WHERE ar.batch = ? AND ar.min_rank IS NOT NULL AND ar.min_score IS NOT NULL
      AND ar.record_id NOT IN (SELECT record_id FROM v_admit_one_placeholder)
      AND ar.min_rank >= 1
    ORDER BY ar.year
    """
    from volunteer_engine import HistPoint
    hist: dict[str, dict[int, HistPoint]] = defaultdict(dict)
    for lk, y, ms, mr, pc, ac in con.execute(sql, (batch,)):
        hist[lk][int(y)] = HistPoint(int(y), float(ms), float(mr), pc, ac)
    return hist


def collect(con, hist, target_year, lines, idx):
    """[(p, truth, tier)]"""
    out = []
    skipped = 0
    for lk, byyear in hist.items():
        actual = byyear.get(target_year)
        if actual is None:
            continue
        f = forecast_lineage(list(byyear.values()), target_year, lines, idx)
        if f is None or f.hist_years == 0:
            skipped += 1
            continue
        for ratio in RATIOS:
            rank_c = actual.min_rank * ratio
            p = admit_prob(rank_c, f)
            truth = 1 if rank_c < actual.min_rank else 0
            out.append((p, truth, tier_of(rank_c, f)))
    return out, skipped


def report(pairs, label):
    print(f"--- {label}：n={len(pairs):,}  总体真实录取率 "
          f"{statistics.mean(t for _p, t, _k in pairs) * 100:.1f}%")
    print(f"{'引擎 p 区间':<16}{'样本':>10}{'引擎均值':>10}{'真实录取率':>12}{'偏差':>10}")
    print("-" * 60)
    for lo, hi in BUCKETS:
        sub = [p for p, _t, _k in pairs if lo <= p < hi]
        if not sub:
            continue
        truth = [t for p, t, _k in pairs if lo <= p < hi]
        pm = statistics.mean(sub)
        tr = statistics.mean(truth)
        print(f"{lo:.2f} – {min(hi, 1.0):.2f}      {len(sub):>8,}"
              f"{pm * 100:>9.1f}%{tr * 100:>11.1f}%{(tr - pm) * 100:>+9.1f}pp")
    print()

    print("  分档看（档位是家长真正读的那个维度）：")
    print(f"  {'档位':<6}{'样本':>10}{'引擎 p 均值':>14}{'真实录取率':>12}")
    for tier in ("冲", "稳", "保"):
        sub = [(p, t) for p, t, k in pairs if k == tier]
        if not sub:
            continue
        print(f"  {tier:<6}{len(sub):>10,}"
              f"{statistics.mean(p for p, _ in sub) * 100:>13.1f}%"
              f"{statistics.mean(t for _p, t in sub) * 100:>11.1f}%")
    print()


def monotone(pairs):
    """检查 p 与真实录取率是否单调 —— 校准的前提。"""
    rows = []
    for lo, hi in BUCKETS:
        sub = [(p, t) for p, t, _k in pairs if lo <= p < hi]
        if len(sub) < 200:
            continue
        rows.append(((lo + min(hi, 1.0)) / 2, statistics.mean(t for _p, t in sub)))
    bad = [(rows[i], rows[i + 1]) for i in range(len(rows) - 1)
           if rows[i + 1][1] < rows[i][1] - 1e-9]
    print(f"单调性检查：{len(rows)} 个有效桶，逆序 {len(bad)} 处")
    for a, b in bad:
        print(f"  ⚠ p≈{a[0]:.2f} 真实 {a[1]*100:.1f}%  "
              f"> p≈{b[0]:.2f} 真实 {b[1]*100:.1f}%")
    print()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch", default="一段")
    ap.add_argument("--years", default="2024,2025,2026")
    ap.add_argument("--db", default=str(DB))
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)
    hist = load_history(con, args.batch)
    print(f"血缘数 {len(hist):,}\n")

    all_pairs = []
    for y in [int(x) for x in args.years.split(",")]:
        pairs, skipped = collect(con, hist, y, lines, idx)
        report(pairs, f"目标年 {y}（无历史跳过 {skipped:,}）")
        all_pairs.extend(pairs)

    report(all_pairs, "三年合计")
    monotone(all_pairs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
