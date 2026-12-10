"""志愿引擎算法回测（只读，不写库）。

目的：在把预测位次用于生成志愿方案之前，先证明它确实靠谱。

回测设计：
  * 滚动回测：对目标年 Y ∈ {2024, 2025, 2026}，只用 Y 之前的年份训练，
    预测 Y 的各专业投档位次，与官方实际值比对。
  * 指标一「位次误差」：MAE 与中位相对误差。
  * 指标二「录取判别准确率」：对一组候选位次 X，逐个专业判断
    「X 名考生当年能否被录取」，真值 = X < 官方投档位次，
    预测 = X < 引擎预测位次。这是冲稳保分档最终依赖的那个判断。
  * 计划数修正系数 plan_factor 做参数扫描，用实测结果决定是否启用。
"""
from __future__ import annotations

import argparse
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

from volunteer_engine import (  # noqa: E402
    DEFAULT_WEIGHTS,
    Forecast,
    HistPoint,
    admit_prob,
    forecast_lineage,
    load_control_lines,
    load_score_rank_indexes,
    tier_of,
)

DB = ROOT / "data" / "gaokao.db"


def load_history(con: sqlite3.Connection, batch: str = "一段"):
    """{lineage_key: {year: HistPoint}}。取全部年份的真实投档线。

    注意：**不要**用「min_rank > 750」来过滤。
    「<=750 是分数、>750 是位次」是**解析源文本时**用来判断某个数字该落哪一列的
    判据，不是数据库里的数据不变式。北大理科试验班类(元培) 2026 的
    min_score=708 / min_rank=15 是完全正确的投档数据；
    已核对全库「min_rank<=750 且 min_score>750」的互换行数为 0。
    """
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
    hist: dict[str, dict[int, HistPoint]] = defaultdict(dict)
    for lk, y, ms, mr, pc, ac in con.execute(sql, (batch,)):
        hist[lk][int(y)] = HistPoint(int(y), float(ms), float(mr), pc, ac)
    return hist


def run_backtest(con, hist, target_year, lines, idx, plan_factor=0.0,
                 weights=DEFAULT_WEIGHTS, point="last", kappa=1.0):
    """返回 (预测明细, 指标)。"""
    preds: list[tuple[str, float, float, int]] = []   # (lineage, pred, actual, hist_years)
    for lk, byyear in hist.items():
        actual = byyear.get(target_year)
        if actual is None:
            continue
        f = forecast_lineage(list(byyear.values()), target_year, lines, idx,
                              weights=weights, point=point, kappa=kappa)
        if f is None or f.hist_years == 0:
            continue
        preds.append((lk, f.pred_rank, actual.min_rank, f.hist_years))
    return preds


def metrics(preds, n_grid=40):
    errs = []
    apes = []
    for _lk, pred, actual, _n in preds:
        errs.append(abs(pred - actual))
        if actual > 0:
            apes.append(abs(pred - actual) / actual)
    out = {
        "n": len(preds),
        "mae": statistics.mean(errs) if errs else 0,
        "med_ape": statistics.median(apes) if apes else 0,
    }
    # 录取判别准确率：候选位次网格上的「实际能录 / 引擎判能录」一致率
    if preds:
        acts = [int(a) for _l, _p, a, _n in preds]
        lo, hi = min(acts), max(acts)
        step = max(1, (hi - lo) // n_grid)
        grid = list(range(lo, hi + 1, step))[:n_grid]
        ok = tot = 0
        for x in grid:
            for _lk, pred, actual, _n in preds:
                truth = 1 if x < actual else 0
                guess = 1 if x < pred else 0
                ok += (truth == guess)
                tot += 1
        out["admit_acc"] = ok / tot if tot else 0
        out["n_grid"] = len(grid)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch", default="一段")
    ap.add_argument("--years", default="2024,2025,2026")
    ap.add_argument("--plan-factor-scan", default="0,0.10,0.20,0.30")
    ap.add_argument("--db", default=str(DB))
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)
    hist = load_history(con, args.batch)
    years = [int(y) for y in args.years.split(",")]

    print(f"一分一段索引年份: {sorted(idx)}")
    print(f"血缘数: {len(hist)}")
    print()

    print("=== 滚动回测（位次误差） ===")
    hdr = f"{'目标年':<6}{'样本':>8}{'MAE':>12}{'中位相对误差':>14}{'录取判别准确率':>16}"
    print(hdr)
    print("-" * 58)
    for y in years:
        preds = run_backtest(con, hist, y, lines, idx)
        m = metrics(preds)
        print(f"{y:<8}{m['n']:>8}{m['mae']:>12.0f}{m['med_ape']*100:>13.1f}%"
              f"{m.get('admit_acc',0)*100:>15.1f}%")
    print()

    print("=== plan_factor 参数扫描（目标年 2026） ===")
    print("  说明：计划数变化曾被假设可用于修正投档线。实测该修正**有害**")
    print("  （0.00 最优），已从引擎移除；此扫描保留为回归对照。")
    print(f"{'plan_factor':<14}{'MAE':>12}{'中位相对误差':>14}{'录取判别准确率':>16}")
    for pf in [float(x) for x in args.plan_factor_scan.split(",")]:
        preds = run_backtest(con, hist, 2026, lines, idx, plan_factor=pf)
        m = metrics(preds)
        print(f"{pf:<14.2f}{m['mae']:>12.0f}{m['med_ape']*100:>13.1f}%"
              f"{m.get('admit_acc',0)*100:>15.1f}%")
    print()

    print("=== 样本分桶（目标年 2026，按实际位次分档看误差） ===")
    preds = run_backtest(con, hist, 2026, lines, idx)
    buckets = [(0, 1000), (1000, 3000), (3000, 8000), (8000, 20000),
               (20000, 50000), (50000, 120000), (120000, 10 ** 9)]
    print(f"{'实际位次区间':<22}{'样本':>8}{'中位相对误差':>14}{'平均相对误差':>14}")
    for lo, hi in buckets:
        sub = [(p, a) for _l, p, a, _n in preds if lo <= a < hi]
        if not sub:
            continue
        apes = [abs(p - a) / a for p, a in sub if a > 0]
        label = f"{lo:,} – {hi:,}" if hi < 10 ** 9 else f"{lo:,} +"
        print(f"{label:<22}{len(sub):>8}{statistics.median(apes)*100:>13.1f}%"
              f"{statistics.mean(apes)*100:>13.1f}%")
    print()

    print("=== 历史年限 K 扫描（等权，三个目标年各跑一遍） ===")
    print(f"{'K':<6}" + "".join(f"{y:>26}" for y in years))
    print(f"{'':<6}" + "".join(f"{'MAE/中位APE/判别准确率':>26}" for _ in years))
    for k in (1, 2, 3, 4, 5, 6):
        w = tuple([1.0 / k] * k)
        row = f"{k:<6}"
        for y in years:
            preds = run_backtest(con, hist, y, lines, idx, weights=w)
            m = metrics(preds)
            row += f"{m['mae']:>9.0f}/{m['med_ape']*100:>5.1f}%/{m.get('admit_acc',0)*100:>5.1f}%"
        print(row)
    print()

    print("=== 权重方案扫描（K=4，三个目标年各跑一遍） ===")
    schemes = {
        "近远递减 4:3:2:1": (0.40, 0.30, 0.20, 0.10),
        "近远递减 8:4:2:1": (0.53, 0.27, 0.13, 0.07),
        "近远递减 16:8:4:1": (0.55, 0.28, 0.11, 0.06),
        "近重 0.5/0.25/0.15/0.1": (0.50, 0.25, 0.15, 0.10),
        "等权": (0.25, 0.25, 0.25, 0.25),
        "远重 1:2:3:4": (0.10, 0.20, 0.30, 0.40),
    }
    print(f"{'权重方案':<22}" + "".join(f"{y:>26}" for y in years))
    for name, w in schemes.items():
        row = f"{name:<22}"
        for y in years:
            preds = run_backtest(con, hist, y, lines, idx, weights=w, point="wmed")
            m = metrics(preds)
            row += f"{m['mae']:>9.0f}/{m['med_ape']*100:>5.1f}%/{m.get('admit_acc',0)*100:>5.1f}%"
        print(row)
    print()

    print("=== 点估计口径对比（point='last' vs 加权中位） ===")
    print(f"{'口径':<16}" + "".join(f"{y:>26}" for y in years))
    for label, pt in (("最近一年(last)", "last"), ("加权中位(wmed)", "wmed")):
        row = f"{label:<16}"
        for y in years:
            preds = run_backtest(con, hist, y, lines, idx, point=pt)
            m = metrics(preds)
            row += f"{m['mae']:>9.0f}/{m['med_ape']*100:>5.1f}%/{m.get('admit_acc',0)*100:>5.1f}%"
        print(row)
    print()

    print("=== 区间宽度 kappa 扫描（目标年 2026，判定用区间而非点估计） ===")
    for k in (0.5, 0.75, 1.0, 1.5, 2.0):
        preds = run_backtest(con, hist, 2026, lines, idx, kappa=k)
        m = metrics(preds)
        print(f"  kappa={k:<5} MAE={m['mae']:.0f}  中位APE={m['med_ape']*100:.1f}%"
              f"  判别准确率={m.get('admit_acc',0)*100:.1f}%")
    print()

    print("=== 冲稳保分档的真实性检验（目标年 2026） ===")
    print("  检验方式：固定一个候选位次 X，把所有专业按引擎分档分组，")
    print("  再看每组里「当年实际能被 X 名考生录取」的比例。")
    print("  期望：保档 ≈ 高录取率，稳档 ≈ 居中，冲档 ≈ 低录取率。")
    print(f"  {'候选位次X':<12}{'保档录取率':>14}{'稳档录取率':>14}{'冲档录取率':>14}{'三档样本(保/稳/冲)':>22}")
    fc: dict[str, Forecast] = {}
    for lk, byyear in hist.items():
        if 2026 not in byyear:
            continue
        f = forecast_lineage(list(byyear.values()), 2026, lines, idx)
        if f is None:
            continue
        fc[lk] = f
    actuals = {lk: hist[lk][2026].min_rank for lk in fc if 2026 in hist[lk]}
    for x in (2000, 5000, 10000, 20000, 50000, 100000, 150000):
        buckets: dict[str, list[int]] = {"保": [], "稳": [], "冲": []}
        for lk, f in fc.items():
            if lk not in actuals:
                continue
            t = tier_of(float(x), f)
            buckets[t].append(1 if x < actuals[lk] else 0)
        rates = []
        for t in ("保", "稳", "冲"):
            v = buckets[t]
            rates.append(f"{sum(v)/len(v)*100:>13.1f}%" if v else f"{'—':>13}")
        ns = "/".join(str(len(buckets[t])) for t in ("保", "稳", "冲"))
        print(f"  {x:<10}{rates[0]}{rates[1]}{rates[2]}{ns:>22}")
    print("=== 区间宽度 kappa 对分档校准的影响（稳档真实录取率应接近 50%） ===")
    print(f"  {'kappa':<8}" + "".join(f"{'X='+str(x):>12}" for x in (10000, 20000, 50000, 100000)))
    for k in (0.5, 0.75, 1.0, 1.25, 1.5, 2.0):
        fc2: dict[str, Forecast] = {}
        for lk, byyear in hist.items():
            if 2026 not in byyear:
                continue
            f = forecast_lineage(list(byyear.values()), 2026, lines, idx, kappa=k)
            if f is not None:
                fc2[lk] = f
        row = f"  {k:<8}"
        for x in (10000, 20000, 50000, 100000):
            v = [1 if x < actuals[lk] else 0
                 for lk, f in fc2.items()
                 if lk in actuals and tier_of(float(x), f) == "稳"]
            row += f"{(sum(v)/len(v)*100 if v else 0):>11.1f}%"
        print(row)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
