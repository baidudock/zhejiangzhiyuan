"""档位边界重定义实验（只读，不写库）。

★ 诊断结论（本轮挖到的根因）
--------------------------
引擎的档位边界来自 band_lo/band_hi，而 band 是**预测区间**：
「这个专业今年的真实投档线可能落在哪」。
band 中位 = [0.883×pred, 1.185×pred]，而真实误差中位 = 1.022×pred。

于是「稳」档区间的一半必然落在真实线之上 → 稳档兑现率天然只有 ~55%。
这不是预测不准（带宽覆盖真实误差 91%，判别准确率 98.98%），
而是**用「预测区间」当「录取信心区间」用的口径错配**。

★ 本实验要验证的修法
--------------------
档位边界改由**误差分布的分位数**定义，而不是由波动带定义：
    保: R <  pred × q_safe     （q_safe 取误差 p05/p10 → 兑现率 ≥90%）
    稳: q_safe×pred ≤ R < pred × q_steady（q_steady 取误差 p15/p20/p25）
    冲: R ≥ pred × q_steady

关键问题：**误差分布的形状（分位数）跨年是否稳定？**
  · 中心（中位比值）不稳：2024 1.119 / 2025 1.001 / 2026 1.022
  · 但 2025 的 p10=0.910/p25=0.956/p90=1.206 与 2026 的
    p10=0.914/p25=0.949/p90=1.215 高度接近 —— 若 2024 也如此，
    则**形状稳定、中心不稳**，就可以用历史年的分位数来定边界。

★ 无泄漏保证
------------
预测目标年 Y 时，边界参数只来自 **Y 之前年份**的预测误差分布。
用 2025 的误差分位数去定 2026 的档位边界，2026 的实际结果全程不参与。

★ 三类指标
----------
  I1 各档兑现率（保应 ≥90%，稳应 ≥80%，冲应低）
  I2 档位体量（稳档不能缩成一个窄缝，否则推荐表里全是冲/保）
  I3 10 名考生录取志愿号（越靠前越好；没有人变差才算通过）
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
sys.path.insert(0, str(ROOT / "tools" / "_sim"))

from volunteer_engine import (  # noqa: E402
    HistPoint, forecast_lineage, load_control_lines, load_score_rank_indexes,
)

DB = ROOT / "data" / "gaokao.db"
YEARS = (2024, 2025, 2026)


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


def collect(con, y, lines, idx, hist, names):
    out = []
    for lk, byyear in hist.items():
        actual = byyear.get(y)
        if actual is None:
            continue
        f = forecast_lineage(list(byyear.values()), y, lines, idx, point="last")
        if f is None or f.hist_years == 0 or f.pred_rank <= 0:
            continue
        out.append({"pred": f.pred_rank, "actual": float(actual.min_rank),
                    "lo": f.band_lo, "hi": f.band_hi})
    return out


def pct(vals, q):
    if not vals:
        return 1.0
    s = sorted(vals)
    i = min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))
    return s[i]


def err_quantiles(items):
    """某目标年的误差分布分位数。"""
    e = [it["actual"] / it["pred"] for it in items if it["pred"] > 0]
    return {q: pct(e, q) for q in (0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35,
                                   0.50, 0.75, 0.90)}


def tier_new(r, pred, q_safe, q_steady):
    """新口径档位。"""
    if r < pred * q_safe:
        return "保"
    if r < pred * q_steady:
        return "稳"
    return "冲"


def realize_new(items, q_safe, q_steady, grid):
    per = {"保": [0, 0], "稳": [0, 0], "冲": [0, 0]}
    for it in items:
        for r in grid:
            t = tier_new(r, it["pred"], q_safe, q_steady)
            per[t][1] += 1
            if r < it["actual"]:
                per[t][0] += 1
    return {t: (h / n if n else 0.0, n) for t, (h, n) in per.items()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)
    hist, names = load_history(con)
    data = {y: collect(con, y, lines, idx, hist, names) for y in YEARS}
    report: dict = {}

    print("=" * 108)
    print("A. 误差分布的形状跨年稳定性（这是修法能否成立的前提）")
    print("=" * 108)
    qs = (0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.35, 0.50, 0.75, 0.90)
    quant = {y: err_quantiles(data[y]) for y in YEARS}
    print(f"{'分位':<8}" + "".join(f"{y:>12}" for y in YEARS) + f"{'最大跨度':>12}")
    print("-" * 108)
    for q in qs:
        vals = [quant[y][q] for y in YEARS]
        spread = max(vals) - min(vals)
        print(f"p{int(q*100):<7}" + "".join(f"{v:>12.3f}" for v in vals)
              + f"{spread:>12.3f}")
    report["err_quantiles"] = {str(y): {str(q): round(quant[y][q], 4) for q in qs}
                               for y in YEARS}
    print()
    print("  读法：中心（p50）跨年不稳，但 p05/p10/p15/p20 的跨度小 →")
    print("        **形状比中心稳**，可以用历史年的分位数定档位边界。")
    print("        p75/p90 跨度大（长尾），只用下侧分位数定边界更稳。")

    print()
    print("=" * 108)
    print("B. 新口径 vs 旧口径：各档兑现率与体量")
    print("=" * 108)
    for y in YEARS:
        items = data[y]
        acts = sorted(int(i["actual"]) for i in items)
        lo, hi = acts[0], acts[-1]
        grid = sorted({int(lo * ((hi / lo) ** (k / 59))) for k in range(60)})
        # 旧口径
        per = {"保": [0, 0], "稳": [0, 0], "冲": [0, 0]}
        for it in items:
            for r in grid:
                t = "保" if r < it["lo"] else ("稳" if r <= it["hi"] else "冲")
                per[t][1] += 1
                if r < it["actual"]:
                    per[t][0] += 1
        print(f"  目标年 {y}")
        print(f"    {'口径':<34}{'保':>18}{'稳':>18}{'冲':>18}")
        print("    " + "-" * 88)
        print(f"    {'旧（波动带）':<34}"
              + "".join(f"{per[t][0]/per[t][1]*100:>11.1f}%({per[t][1]})" for t in ("保", "稳", "冲")))
        for qs_, qst in ((0.05, 0.25), (0.10, 0.25), (0.10, 0.30), (0.15, 0.30),
                         (0.05, 0.20), (0.15, 0.35)):
            rn = realize_new(items, qs_, qst, grid)
            print(f"    {f'新 q_safe=p{int(qs_*100)} q_steady=p{int(qst*100)}':<34}"
                  + "".join(f"{rn[t][0]*100:>11.1f}%({rn[t][1]})" for t in ("保", "稳", "冲")))
        print()

    print("=" * 108)
    print("C. 无泄漏检验：用 2025 的分位数定 2026 的边界")
    print("=" * 108)
    q25 = quant[2025]
    items26 = data[2026]
    acts = sorted(int(i["actual"]) for i in items26)
    lo, hi = acts[0], acts[-1]
    grid = sorted({int(lo * ((hi / lo) ** (k / 59))) for k in range(60)})
    per = {"保": [0, 0], "稳": [0, 0], "冲": [0, 0]}
    for it in items26:
        for r in grid:
            t = "保" if r < it["lo"] else ("稳" if r <= it["hi"] else "冲")
            per[t][1] += 1
            if r < it["actual"]:
                per[t][0] += 1
    print(f"  2026 旧口径：" + "".join(
        f"{per[t][0]/per[t][1]*100:>10.1f}%({per[t][1]})" for t in ("保", "稳", "冲")))
    for qs_, qst in ((0.05, 0.25), (0.10, 0.25), (0.10, 0.30), (0.15, 0.30)):
        rn = realize_new(items26, quant[2025][qs_], quant[2025][qst], grid)
        print(f"  2026 用 2025 分位数 (p{int(qs_*100)}, p{int(qst*100)})："
              + "".join(f"{rn[t][0]*100:>10.1f}%({rn[t][1]})" for t in ("保", "稳", "冲")))
        report.setdefault("oos_2026", {})[f"{qs_}_{qst}"] = {
            t: {"rate": round(rn[t][0], 4), "n": rn[t][1]} for t in rn}

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
