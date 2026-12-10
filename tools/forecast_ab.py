"""位次预测「难度漂移修正」口径 A/B 对照（只读，不写库）。

背景
----
`adjust_rank_to_target` 的现行口径是：

    adj_score = hist.min_score + (目标年一段线 - 历史年一段线)
    pred_rank = rank_of_score(adj_score)

问题在于**它把 min_rank 扔掉了**。min_rank 是「末位录取生的精确位次」
（已核对：101 个分数档的末位录取生位次 100% 落在官方区间
[cum(S+1)+1, cum(S)] 内），信息量远高于 min_score —— 一分一段表
每分对应 800~900 人，min_score 只能把位次定位到「这一档」，
而 min_rank 能定位到「这一档里的具体某个人」。

现行口径等于：先丢掉精确位次，退化成分数档，再按分数档查表还原位次。
查表结果是 cum(S)，而 cum(S) 与专业本身无关 —— 于是**同分的专业全部塌缩成
同一个位次**。

实测：2026 一段 18,813 个 lineage，99.4% 落在塌缩组内，
最大一组 139 个 lineage 共用 pred_rank=89657。

修正口径（本脚本验证的 v2）
--------------------------
    base_score = score_of_rank(hist.min_rank)   # 历史年：精确位次 → 小数分数
    adj_score = base_score + (目标年线 - 历史年线)
    pred_rank = rank_of_score(adj_score)        # 目标年：小数分数 → 插值位次

关键在于 base_score 是**小数**：它保留了「该专业末位录取生在本分数档里的
相对位置」，这个位置信息跨年漂移，比分数档本身稳定得多。

用法：
    python tools/forecast_ab.py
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
    HistPoint,
    ScoreRankIndex,
    _max_rank_of_year,
    load_control_lines,
    load_score_rank_indexes,
    volatility_of,
)

DB = ROOT / "data" / "gaokao.db"


# --------------------------------------------------------------------------
# v1：旧口径（分数档）—— 保留作为回归对照
# --------------------------------------------------------------------------
def adjust_rank_to_target_v1(
    hist: HistPoint,
    target_year: int,
    lines: dict[int, dict[str, int]],
    idx: dict[int, ScoreRankIndex],
    line_name: str = "一段线",
) -> float:
    """旧口径：投档分数 + 段线漂移 → 查表。

    保留在工具里是为了让 A/B 永远可复现 —— 引擎改了以后，
    这个函数仍是「修复前」的行为基线。
    """
    li = idx.get(target_year)
    if li is None:
        return hist.min_rank
    lh = lines.get(hist.year, {}).get(line_name)
    lt = lines.get(target_year, {}).get(line_name)
    if lh is None or lt is None:
        return hist.min_rank
    adj_score = hist.min_score + (lt - lh)
    hi = li._scores[-1]
    if adj_score > hi:
        return float(hist.min_rank)
    return li.rank_of_score(adj_score)


# --------------------------------------------------------------------------
# v2：保留位次区分度的难度漂移修正
# --------------------------------------------------------------------------
def adjust_rank_to_target_v2(
    hist: HistPoint,
    target_year: int,
    lines: dict[int, dict[str, int]],
    idx: dict[int, ScoreRankIndex],
    line_name: str = "一段线",
) -> float:
    """把某年投档线换算成目标年口径的位次（v2：位次保留法）。

    与 v1（旧口径）的差别只有一处，但后果很大：
    v1 用 `hist.min_score` 作为换算起点，v2 用
    `score_of_rank(hist.min_rank)` —— 即**先把这个专业末位录取生的精确位次
    还原成它所在分数档内的小数分数**。

    这样做的原因：min_rank 是末位录取生的精确位次，比 min_score 信息量大
    （一分一段表每分 800~900 人，min_score 只能定位到分数档）；
    而 v1 直接用 min_score 换算，等于把 139 个同分专业全映射到同一个
    cum(S)，区分度彻底丢失。
    """
    li = idx.get(target_year)
    if li is None:
        return hist.min_rank
    lh = lines.get(hist.year, {}).get(line_name)
    lt = lines.get(target_year, {}).get(line_name)
    if lh is None or lt is None:
        return hist.min_rank

    # 历史年：精确位次 → 小数分数（保留分数档内的相对位置）
    hi_idx = idx.get(hist.year)
    if hi_idx is not None:
        base_score = hi_idx.score_of_rank(hist.min_rank)
    else:
        base_score = hist.min_score

    adj_score = base_score + (lt - lh)

    # 顶端溢出保护：换算分数超过目标年一分一段表顶部时不做换算。
    # 能溢出的都是全省前几百名的专业，位次年际变化本身很小
    # （实测北大元培 3→5→15），任何按分数外推的做法都会把区分度抹平。
    hi = li._scores[-1]
    if adj_score > hi:
        return float(hist.min_rank)
    return li.rank_of_score(adj_score)


# --------------------------------------------------------------------------
# 与引擎同构的预测（参数化 adjuster，便于 A/B）
# --------------------------------------------------------------------------
def forecast_lineage_with(
    points, target_year, lines, idx, adjust_fn,
    weights=DEFAULT_WEIGHTS, point="last", kappa=1.0,
    delta_floor=0.060, delta_cap=0.300, global_delta=0.0431,
    down_ratio=1.95, up_ratio=3.09,
):
    """复制 volunteer_engine.forecast_lineage，唯一区别是 adjust_fn 可注入。

    刻意**不复用**引擎实现：一旦引擎改了，这里跟着改，A/B 就失去意义了。
    """
    pts = sorted(points, key=lambda p: p.year, reverse=True)
    usable = [p for p in pts if p.year < target_year]
    if not usable:
        return None

    adj = [(p.year, adjust_fn(p, target_year, lines, idx)) for p in usable]
    vals = [r for _y, r in adj]
    pred = vals[0] if point == "last" else vals[0]

    vol = volatility_of(vals)
    if vol is None:
        vol, vsrc = global_delta, "global"
    else:
        vol, vsrc = vol, "self"
    vol = min(max(vol, delta_floor), delta_cap)

    band_lo = pred * (1.0 - down_ratio * vol * kappa)
    band_hi = pred * (1.0 + up_ratio * vol * kappa)
    max_rank = _max_rank_of_year(lines, idx, target_year)
    if max_rank:
        band_hi = min(band_hi, float(max_rank))
        band_lo = min(band_lo, float(max_rank))
    return {
        "pred_rank": pred, "band_lo": band_lo, "band_hi": band_hi,
        "adj_ranks": adj, "hist_years": len(adj),
        "volatility": vol, "volatility_source": vsrc,
    }


# --------------------------------------------------------------------------
# 数据装载（与 tools/volunteer_backtest.py 同口径）
# --------------------------------------------------------------------------
def load_history(con, batch="一段"):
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


def metrics(preds, n_grid=40):
    errs, apes = [], []
    for _lk, pred, actual, _n in preds:
        errs.append(abs(pred - actual))
        if actual > 0:
            apes.append(abs(pred - actual) / actual)
    out = {"n": len(preds),
           "mae": statistics.mean(errs) if errs else 0,
           "med_ape": statistics.median(apes) if apes else 0}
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
    return out


def collapse_stats(preds):
    """塌缩度：有多少 lineage 共用同一个预测位次。

    这是本次修复的核心指标 —— 位次预测失去区分度，
    冲稳保三档就退化成「按分数档分层」，同档内全是并列。
    """
    groups = defaultdict(int)
    for _lk, pred, _a, _n in preds:
        groups[round(pred, 6)] += 1
    n = len(preds)
    in_groups = sum(c for c in groups.values() if c > 1)
    biggest = max(groups.values()) if groups else 0
    return {
        "distinct": len(groups),
        "in_collapsed": in_groups,
        "pct_collapsed": in_groups / n * 100 if n else 0,
        "biggest_group": biggest,
    }


def run(con, hist, target_year, lines, idx, adjust_fn):
    preds = []
    for lk, byyear in hist.items():
        actual = byyear.get(target_year)
        if actual is None:
            continue
        f = forecast_lineage_with(list(byyear.values()), target_year, lines, idx,
                                  adjust_fn=adjust_fn)
        if f is None or f["hist_years"] == 0:
            continue
        preds.append((lk, f["pred_rank"], actual.min_rank, f["hist_years"]))
    return preds


def main() -> int:
    ap = argparse.ArgumentParser(description="难度漂移修正口径 A/B 对照")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--batch", default="一段")
    ap.add_argument("--years", default="2024,2025,2026")
    a = ap.parse_args()

    con = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)
    hist = load_history(con, a.batch)
    years = [int(y) for y in a.years.split(",")]

    variants = [("v1 旧口径（分数档）", adjust_rank_to_target_v1),
                ("v2 位次保留（现行）", adjust_rank_to_target_v2)]

    for name, fn in variants:
        print(f"=== {name} ===")
        print(f"  {'目标年':<8}{'样本':>8}{'MAE':>10}{'中位APE':>11}"
              f"{'判别准确率':>12}{'取值数':>9}{'塌缩占比':>10}{'最大组':>8}")
        for y in years:
            preds = run(con, hist, y, lines, idx, fn)
            m = metrics(preds)
            cs = collapse_stats(preds)
            print(f"  {y:<10}{m['n']:>8}{m['mae']:>10.0f}{m['med_ape']*100:>10.1f}%"
                  f"{m.get('admit_acc',0)*100:>11.1f}%{cs['distinct']:>9}"
                  f"{cs['pct_collapsed']:>9.1f}%{cs['biggest_group']:>8}")
        print()

    # 样本分桶对比（看误差是否在某些位次段变差）
    print("=== 分桶对比（目标年 2026，中位相对误差）===")
    buckets = [(0, 1000), (1000, 3000), (3000, 8000), (8000, 20000),
               (20000, 50000), (50000, 120000), (120000, 10 ** 9)]
    res = {name: run(con, hist, 2026, lines, idx, fn) for name, fn in variants}
    print(f"  {'实际位次区间':<22}" + "".join(f"{n:>26}" for n, _ in variants))
    for lo, hi in buckets:
        row = f"  {(f'{lo:,} – {hi:,}' if hi < 10**9 else f'{lo:,} +'):<22}"
        for name, _fn in variants:
            sub = [(p, act) for _l, p, act, _n in res[name] if lo <= act < hi]
            if not sub:
                row += f"{'—':>26}"
                continue
            apes = [abs(p - act) / act for p, act in sub if act > 0]
            row += f"{len(sub):>9}{statistics.median(apes)*100:>10.1f}%{'':>7}"
        print(row)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
