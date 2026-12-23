"""诊断 2023 年预测误差异常偏低的原因（只读，不写库）。

现象：各历史年的预测误差（real/pred）下侧分位数：
    2022: p05=0.869  p25=0.936
    2023: p05=0.485  p25=0.744   ← 异常
    2024: p05=0.830  p25=0.916
    2025: p05=0.868  p25=0.956

2023 的 p05 只有 0.485 —— 一半以上的专业「实际位次远小于预测位次」，
即预测比实际**乐观得多**。这会把校准分位数整体拉低。

本工具查：
  1. 2023 的误差是否集中在少数样本（长尾）还是普遍偏移
  2. 是否与 hist_years（历史年份数）相关 —— 2023 的可用历史是 2021/2022
  3. 是否有结构性原因（例如 2023 一段线 488 vs 2022 一段线 497 的漂移方向）
"""
from __future__ import annotations

import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

from volunteer_engine import (  # noqa: E402
    HistPoint, forecast_lineage, load_control_lines, load_score_rank_indexes,
)

DB = ROOT / "data" / "gaokao.db"


def main() -> int:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)

    sql = """
        SELECT p.lineage_key, p.enroll_name, ar.year, ar.min_score, ar.min_rank
          FROM core_program p
          JOIN admit_record ar ON ar.program_id = p.program_id
         WHERE ar.batch = ? AND ar.min_rank IS NOT NULL AND ar.min_score IS NOT NULL
           AND ar.record_id NOT IN (SELECT record_id FROM v_admit_one_placeholder)
           AND ar.min_rank >= 1
         ORDER BY ar.year
    """
    hist: dict[str, dict[int, HistPoint]] = {}
    names: dict[str, str] = {}
    for r in con.execute(sql, ("一段",)):
        hist.setdefault(r["lineage_key"], {})[int(r["year"])] = HistPoint(
            int(r["year"]), float(r["min_score"]), float(r["min_rank"]))
        names.setdefault(r["lineage_key"], r["enroll_name"] or "")

    print("=" * 100)
    print("A. 各历史年的误差分布与 hist_years 交叉")
    print("=" * 100)
    print(f"{'年份':<8}{'样本':>8}{'p05':>9}{'p25':>9}{'p50':>9}{'p95':>9}"
          f"{'err<0.7占比':>13}")
    print("-" * 100)
    all_rows: dict[int, list] = {}
    for y in (2022, 2023, 2024, 2025):
        rows = []
        for lk, by in hist.items():
            act = by.get(y)
            if not act:
                continue
            pts = [p for y2, p in by.items() if y2 <= y]
            f = forecast_lineage(pts, y, lines, idx, point="last")
            if not f or f.hist_years == 0 or f.pred_rank <= 0:
                continue
            rows.append((act.min_rank / f.pred_rank, f.hist_years,
                         f.pred_rank, act.min_rank, lk))
        all_rows[y] = rows
        es = sorted(r[0] for r in rows)

        def q(v, p):
            if not v:
                return 0.0
            i = min(len(v) - 1, max(0, int(round(p * (len(v) - 1)))))
            return v[i]
        low = sum(1 for e in es if e < 0.7) / len(es) * 100
        print(f"{y:<10}{len(rows):>8}{q(es,.05):>9.3f}{q(es,.25):>9.3f}"
              f"{q(es,.5):>9.3f}{q(es,.95):>9.3f}{low:>12.1f}%")

    print()
    print("=" * 100)
    print("B. 2023：按 hist_years 分组看误差")
    print("=" * 100)
    for hy in sorted({r[1] for r in all_rows[2023]}):
        sub = sorted(r[0] for r in all_rows[2023] if r[1] == hy)
        if not sub:
            continue
        print(f"  hist_years={hy}: n={len(sub):>6}  p05={sub[max(0,int(.05*(len(sub)-1)))]:.3f}"
              f"  p25={sub[max(0,int(.25*(len(sub)-1)))]:.3f}"
              f"  p50={sub[len(sub)//2]:.3f}")
    print()
    print("  对照 2024：")
    for hy in sorted({r[1] for r in all_rows[2024]}):
        sub = sorted(r[0] for r in all_rows[2024] if r[1] == hy)
        if not sub:
            continue
        print(f"  hist_years={hy}: n={len(sub):>6}  p05={sub[max(0,int(.05*(len(sub)-1)))]:.3f}"
              f"  p25={sub[max(0,int(.25*(len(sub)-1)))]:.3f}"
              f"  p50={sub[len(sub)//2]:.3f}")

    print()
    print("=" * 100)
    print("C. 2023 误差最小的 10 例（看是不是少数异常拉低分位数）")
    print("=" * 100)
    rows = sorted(all_rows[2023])
    for e, hy, pr, ac, lk in rows[:10]:
        print(f"  err={e:.4f}  hist_years={hy}  pred={pr:.0f}  actual={ac}"
              f"  {names.get(lk, '')[:36]}")
    print()
    n10 = len([r for r in rows if r[0] < 0.7])
    print(f"  误差 <0.7 的样本：{n10} 个（占 {n10/len(rows)*100:.1f}%）")
    print(f"  若剔除这一小撮，2023 的 p05 会回到多少：")
    keep = sorted(r[0] for r in rows if r[0] >= 0.7)
    if keep:
        print(f"    剩余 n={len(keep)}  p05={keep[max(0,int(.05*(len(keep)-1)))]:.3f}"
              f"  p25={keep[max(0,int(.25*(len(keep)-1)))]:.3f}")

    print()
    print("=" * 100)
    print("D. 段线漂移方向检查")
    print("=" * 100)
    for y in (2021, 2022, 2023, 2024, 2025, 2026):
        print(f"  {y} 一段线 {lines[y].get('一段线')}")
    print("  一段线 2022→2023：497 → 488（-9 分，难度下降 → 同一分数位次变靠后 →")
    print("  预测位次会偏小，即 real/pred 偏大）。但 2023 实测是 real/pred 偏小，")
    print("  方向相反 —— 说明 2023 的偏差不是段线漂移能解释的。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
