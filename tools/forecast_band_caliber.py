"""带宽口径诊断：为什么「稳」只有 55% 兑现率（只读，不写库）。

★ 核心怀疑
----------
引擎的带宽来自 `volatility_of(adj_ranks)` —— 那是**该专业投档线自身的年际抖动**
（今年比去年难了多少）。但考生面对的不确定度是**预测误差**：

    「我以为这个专业今年在 X 位次录，实际在 Y 位次录」

两者不是一回事：
  * 专业线稳定（vol 小）→ 带宽窄 → 但**预测本身可能整体偏 1.5 倍**（偏差）
  * 专业线抖动大（vol 大）→ 带宽宽 → 但预测中心是对的

所以「带宽盖不住预测误差」是可能的。本工具量化对比：
    每个单元的 band_lo/pred、band_hi/pred  vs  真实误差 real/pred 的分布
以及反过来：按预测误差分位分组，看带宽能不能盖住。

★ 若结论成立，正确的修法不是「预测乘系数」，而是：
    带宽应该按**预测误差的分布**来定，而不是按**专业线抖动**来定。
    而且偏移要按**该单元自己的历史误差**走（per-unit），而不是全局分段。

★ 分组方式
    用每个单元「该 lineage 在更早年份的预测误差」来定它的偏移量，
    这样预测 2026 时只用到 2026 之前的数据 —— 无泄漏。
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
CLINICAL_KEYS = ("临床医学", "临床药学", "麻醉学", "影像学", "眼视光", "口腔医学")


def load_history(con, batch="一段"):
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


def pct(vals, q):
    if not vals:
        return 0.0
    s = sorted(vals)
    i = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return s[i]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)
    hist, names = load_history(con)
    report: dict = {}

    print("=" * 108)
    print("A. 带宽 vs 预测误差：两者是不是一回事？")
    print("=" * 108)

    for y in (2025, 2026):
        rows = []
        for lk, byyear in hist.items():
            actual = byyear.get(y)
            if actual is None:
                continue
            f = forecast_lineage(list(byyear.values()), y, lines, idx, point="last")
            if f is None or f.hist_years == 0 or f.pred_rank <= 0:
                continue
            err = actual.min_rank / f.pred_rank
            rows.append({
                "err": err, "vol": f.volatility,
                "lo_rel": f.band_lo / f.pred_rank, "hi_rel": f.band_hi / f.pred_rank,
                "clinical": any(k in names.get(lk, "") for k in CLINICAL_KEYS),
                "pred": f.pred_rank,
            })
        errs = [r["err"] for r in rows]
        los = [r["lo_rel"] for r in rows]
        his = [r["hi_rel"] for r in rows]
        print(f"  目标年 {y}（{len(rows)} 个单元）")
        print(f"    预测误差 real/pred   : p10={pct(errs,.1):.3f}  p25={pct(errs,.25):.3f}"
              f"  中位={statistics.median(errs):.3f}  p75={pct(errs,.75):.3f}"
              f"  p90={pct(errs,.9):.3f}")
        print(f"    带宽下沿 band_lo/pred : p10={pct(los,.1):.3f}  中位={statistics.median(los):.3f}"
              f"  p90={pct(los,.9):.3f}")
        print(f"    带宽上沿 band_hi/pred : p10={pct(his,.1):.3f}  中位={statistics.median(his):.3f}"
              f"  p90={pct(his,.9):.3f}")
        cov = sum(1 for r in rows if r["lo_rel"] <= r["err"] <= r["hi_rel"])
        print(f"    ★ 真实误差落在带宽内的比例：{cov/len(rows)*100:.1f}%")
        cov80 = sum(1 for r in rows
                    if r["lo_rel"] <= r["err"] <= r["hi_rel"] or
                    (r["err"] > r["hi_rel"] and r["err"] <= r["hi_rel"] * 1.5))
        print(f"    （放宽到 hi×1.5 后：{cov80/len(rows)*100:.1f}%）")
        print()
        report[str(y)] = {
            "n": len(rows),
            "err_p10": round(pct(errs, .1), 4), "err_p25": round(pct(errs, .25), 4),
            "err_median": round(statistics.median(errs), 4),
            "err_p75": round(pct(errs, .75), 4), "err_p90": round(pct(errs, .9), 4),
            "lo_p10": round(pct(los, .1), 4), "lo_median": round(statistics.median(los), 4),
            "hi_p10": round(pct(his, .1), 4), "hi_median": round(pct(his, .5), 4),
            "coverage": round(cov / len(rows), 4),
        }

    print("=" * 108)
    print("B. 按「该单元自己的历史预测误差」分组，看带宽够不够")
    print("=" * 108)
    print("  做法：对每个 lineage，用它在 **2023/2024 年的预测误差**（只用更早年份算，")
    print("        对预测 2026 无泄漏）分组，看 2026 的误差落在哪。")
    print()

    for target in (2026,):
        # 用更早年份（< target）算每个 lineage 的历史误差
        hist_err: dict[str, list[float]] = defaultdict(list)
        for lk, byyear in hist.items():
            for hy in sorted(byyear):
                if hy >= target:
                    continue
                f = forecast_lineage(list(byyear.values()), hy, lines, idx, point="last")
                if f is None or f.pred_rank <= 0:
                    continue
                act = byyear.get(hy)
                if act is None or not act.min_rank:
                    continue
                hist_err[lk].append(act.min_rank / f.pred_rank)

        rows = []
        for lk, byyear in hist.items():
            actual = byyear.get(target)
            if actual is None:
                continue
            f = forecast_lineage(list(byyear.values()), target, lines, idx, point="last")
            if f is None or f.hist_years == 0 or f.pred_rank <= 0:
                continue
            he = hist_err.get(lk) or []
            rows.append({
                "err": actual.min_rank / f.pred_rank,
                "hist_err": statistics.median(he) if he else None,
                "lo_rel": f.band_lo / f.pred_rank, "hi_rel": f.band_hi / f.pred_rank,
                "n_hist_err": len(he),
            })

        buckets = [
            ("无历史误差", lambda r: r["hist_err"] is None),
            ("历史误差 <1.0（历史比现在乐观）", lambda r: r["hist_err"] is not None and r["hist_err"] < 1.0),
            ("历史误差 1.0–1.15", lambda r: r["hist_err"] is not None and 1.0 <= r["hist_err"] < 1.15),
            ("历史误差 1.15–1.4", lambda r: r["hist_err"] is not None and 1.15 <= r["hist_err"] < 1.4),
            ("历史误差 ≥1.4", lambda r: r["hist_err"] is not None and r["hist_err"] >= 1.4),
        ]
        print(f"  目标年 {target}")
        print(f"  {'分组':<32}{'单元数':>9}{'本年误差中位':>14}{'误差p90':>10}"
              f"{'带内覆盖':>10}{'带中位宽':>10}")
        print("  " + "-" * 84)
        for name, fn in buckets:
            sub = [r for r in rows if fn(r)]
            if not sub:
                continue
            es = [r["err"] for r in sub]
            cov = sum(1 for r in sub if r["lo_rel"] <= r["err"] <= r["hi_rel"]) / len(sub)
            width = statistics.median([r["hi_rel"] - r["lo_rel"] for r in sub])
            print(f"  {name:<32}{len(sub):>9}{statistics.median(es):>14.3f}"
                  f"{pct(es,.9):>10.3f}{cov*100:>9.1f}%{width:>10.3f}")
        report[f"hist_err_buckets_{target}"] = {
            name: {
                "n": len([r for r in rows if fn(r)]),
                "err_median": round(statistics.median(
                    [r["err"] for r in rows if fn(r)]), 4) if any(fn(r) for r in rows) else 0,
                "coverage": round(
                    sum(1 for r in rows if fn(r) and r["lo_rel"] <= r["err"] <= r["hi_rel"])
                    / max(1, len([r for r in rows if fn(r)])), 4),
            }
            for name, fn in buckets
        }
        print()
        print("  读法：若「历史误差≥1.4」那组的本年误差中位仍远高于 1.0，")
        print("        且带内覆盖低，说明**该单元自己的历史误差是有效的预警信号** ——")
        print("        按它做 per-unit 偏移是可行的（且只用更早年份，无泄漏）。")
        print("        若各组都差不多，说明历史误差不可用。")

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
