"""冲稳保判定校准分析（只读，不写库）。

为什么不用 MAE 做主指标
----------------------
诊断（tools/forecast_bias_diag.py）显示：预测位次在「高分段（≤3000）」和
「临床医学」上有稳定的系统性偏差（real/pred 比值三年都在 1.13–1.58），
但这些样本只占 3.4%，MAE 几乎看不出差别（7432 → 7432）。

而产品的最终决策**不是**「位次误差小」，而是「**冲/稳/保三个标签给对了吗**」。
一个考生位次 5800，被告知某专业「稳」，结果没录上 —— 这是体感上的失败，
哪怕整体 MAE 很好。所以本工具直接测「档位标签 vs 真实录取」：

    对每个专业 + 每个候选位次 R：
        预测档位 = tier_of(R, forecast)     # 引擎按 band_lo/band_hi 分档
        真值     = R < actual_min_rank      # 实际能不能录

于是每个「预测档位」对应一个**实际录取率**：
    保档实际录取率应该接近 100%（保 = 安全，是底线承诺）
    稳档实际录取率应该明显高于 50%（稳 = 大概率能录）
    冲档实际录取率应该低（冲 = 够不着）
偏差校正的收益，就看它能不能把这三个数字推向合理。

同时输出「档位判别准确率」= 预测档位与真实档位（实际位次落在哪个带里）一致率。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

from volunteer_engine import (  # noqa: E402
    HistPoint, forecast_lineage, load_control_lines, load_score_rank_indexes,
)

DB = ROOT / "data" / "gaokao.db"

FAMILY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("临床医学", ("临床医学", "临床药学", "麻醉学", "影像学", "眼视光", "口腔医学")),
    ("计算机", ("计算机", "软件工程", "网络空间安全", "信息安全", "物联网工程", "人工智能",
                "数据科学", "大数据")),
)


def family_of(name: str) -> str:
    for label, kws in FAMILY_KEYWORDS:
        for kw in kws:
            if kw in name:
                return label
    return "其他"


def load_history(con: sqlite3.Connection, batch: str = "一段"):
    sql = """
    SELECT p.lineage_key, p.enroll_name, ar.year, ar.min_score, ar.min_rank
    FROM core_program p
    JOIN admit_record ar ON ar.program_id = p.program_id
    WHERE ar.batch = ? AND ar.min_rank IS NOT NULL AND ar.min_score IS NOT NULL
      AND ar.record_id NOT IN (SELECT record_id FROM v_admit_one_placeholder)
      AND ar.min_rank >= 1
    ORDER BY ar.year
    """
    hist: dict[str, dict[int, HistPoint]] = defaultdict(dict)
    names: dict[str, str] = {}
    for lk, nm, y, ms, mr in con.execute(sql, (batch,)):
        hist[lk][int(y)] = HistPoint(int(y), float(ms), float(mr))
        names.setdefault(lk, nm or "")
    return hist, names


def collect(con, target_year, lines, idx, hist, names):
    """跑 forecast_lineage，产出该目标年的 (pred, lo, hi, actual, family)。"""
    out = []
    for lk, byyear in hist.items():
        actual = byyear.get(target_year)
        if actual is None:
            continue
        f = forecast_lineage(list(byyear.values()), target_year, lines, idx,
                              point="last")
        if f is None or f.hist_years == 0:
            continue
        out.append({
            "pred": f.pred_rank, "lo": f.band_lo, "hi": f.band_hi,
            "actual": float(actual.min_rank),
            "family": family_of(names.get(lk, "")),
        })
    return out


def tier_of_rank(rank: float, lo: float, hi: float) -> str:
    """与 etl/volunteer_engine.tier_of 完全一致的口径。"""
    if rank < lo:
        return "保"
    if rank <= hi:
        return "稳"
    return "冲"


def truth_tier(actual: float, lo: float, hi: float) -> str:
    """真实档位：以**实际**位次落点判断这个专业当年属于哪个难度带。

    做法：把实际位次放到「若用引擎的带宽来分档」的同一把尺子上量。
    这里用引擎自己的 lo/hi（而不是重新推导），这样「预测档 vs 真实档」的
    差异只来自 pred 的偏移，不掺杂带宽定义的变化。
    """
    return _tier(actual, lo, hi)


def _tier(x: float, lo: float, hi: float) -> str:
    if x < lo:
        return "保"
    if x <= hi:
        return "稳"
    return "冲"


def evaluate(items, grid_ranks, label):
    """算档位判别准确率 + 每个预测档位的实际录取率。"""
    ok = tot = 0
    per_tier = {"保": [0, 0], "稳": [0, 0], "冲": [0, 0]}
    for it in items:
        for r in grid_ranks:
            pt = tier_of_rank(r, it["lo"], it["hi"])
            tt = _tier(it["actual"], it["lo"], it["hi"])
            ok += (pt == tt)
            tot += 1
            per_tier[pt][1] += 1
            if r < it["actual"]:
                per_tier[pt][0] += 1
    acc = ok / tot if tot else 0
    line = f"{label:<40}"
    for t in ("保", "稳", "冲"):
        h, n = per_tier[t]
        line += f"  {t}:{(h/n*100 if n else 0):>5.1f}%({n})"
    print(line)
    return {
        "tier_acc": round(acc, 4),
        "per_tier": {t: {"n": n, "hit_rate": round(h/n, 4) if n else 0}
                     for t, (h, n) in per_tier.items()},
    }


def make_grid(items, n=60):
    """候选位次网格：覆盖实际位次的对数分布，聚焦考生真正会关心的区段。"""
    acts = sorted(int(i["actual"]) for i in items)
    lo, hi = acts[0], acts[-1]
    import math
    out = []
    for k in range(n):
        t = k / (n - 1)
        out.append(int(lo * ((hi / lo) ** t)))
    return sorted(set(out))


def apply_corr(items, kind, k=1.0, b_lo=1.0, b_hi=1.0):
    """把校正施加到 items（返回新 list）。

    kind:
      none   不校正
      pred   pred × k（并按同一比例缩放 band，保持带宽相对宽度不变）
      band   只改 band：lo×b_lo / hi×b_hi，pred 不动
      combo  pred×k 且 band 同时缩放
    """
    out = []
    for it in items:
        p, lo, hi = it["pred"], it["lo"], it["hi"]
        if kind in ("pred", "combo"):
            lo, hi = lo * k, hi * k
            p = p * k
        if kind in ("band", "combo"):
            lo, hi = lo * b_lo, hi * b_hi
        out.append({**it, "pred": p, "lo": lo, "hi": hi})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch", default="一段")
    ap.add_argument("--years", default="2024,2025,2026")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)
    hist, names = load_history(con, args.batch)
    years = [int(y) for y in args.years.split(",")]

    report: dict = {"batch": args.batch}

    for y in years:
        items = collect(con, y, lines, idx, hist, names)
        grid = make_grid(items)
        print("=" * 100)
        print(f"目标年 {y}：{len(items)} 个专业，候选位次网格 {len(grid)} 个")
        print("=" * 100)
        print(f"{'方案':<40}  各档实际录取率（该档考生实际能录的比例）")
        print("-" * 100)
        res = {}
        res["base"] = evaluate(items, grid, "基线")
        for k in (1.05, 1.10, 1.15, 1.20, 1.25, 1.30):
            res[f"pred_x{k}"] = evaluate(
                apply_corr(items, "pred", k=k), grid, f"pred ×{k}")
        for bl, bh in ((0.9, 1.1), (0.85, 1.15), (0.8, 1.2), (0.7, 1.3)):
            res[f"band_{bl}_{bh}"] = evaluate(
                apply_corr(items, "band", b_lo=bl, b_hi=bh), grid,
                f"band lo×{bl} hi×{bh}")
        report[str(y)] = res
        print()

    # 三年汇总：看哪些方案在三个目标年都稳定有效
    print("=" * 100)
    print("三年汇总：档位判别准确率（越高越好）")
    print("=" * 100)
    tags = sorted({t for y in report if y != "batch"
                   for t in report[y]})
    print(f"{'方案':<26}" + "".join(f"{y:>12}" for y in years) + f"{'均值':>12}")
    print("-" * 100)
    summary = {}
    for t in tags:
        vals = [report[str(y)][t]["tier_acc"] for y in years if t in report[str(y)]]
        line = f"{t:<26}" + "".join(f"{v*100:>11.2f}%" for v in vals)
        line += f"{statistics.mean(vals)*100:>11.2f}%"
        print(line)
        summary[t] = {"by_year": {str(y): report[str(y)][t]["tier_acc"] for y in years
                                   if t in report[str(y)]},
                      "mean": round(statistics.mean(vals), 4)}
    report["summary"] = summary

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
