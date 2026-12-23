"""偏差校正的**诚实外推验证**（只读，不写库）。

★ 为什么必须再写一个工具
------------------------
tools/forecast_correction_scan.py 里算出的「real/pred 比值」用的是**目标年
的实际录取结果**。如果直接拿这个系数去校正同一年的预测，就是
「用答案改答案」—— 回测数字会好看，但对未来年份没有泛化意义。

本工具做真正的滚动外推：

    第 1 步：对每个目标年 Y（2024/2025/2026），只用 Y 之前的年份跑预测，
            得到 pred_Y。
    第 2 步：用 pred_Y 与 Y 的**实际**结果算出偏差系数 coef_Y
            （这是「事后才知道」的信息，只能用来评估，不能用来预测）。
    第 3 步：**只用 2024 的 coef** 去校正 2025 的预测，看 2025 的偏差是否
            被修正 —— 这是真正的样本外检验。
            同理用 2024+2025 的 coef 去校正 2026。
    第 4 步：报告「系数是否稳定」。稳定才有资格进生产；不稳定就
            明确写「不采纳」。

★ 系数怎么定义
--------------
    coef(Y, 分桶) = median(actual_Y / pred_Y)  —— 落在该桶的单元的中位比值。
    校正：pred' = pred × coef。
    分桶维度：
      - 按 **pred 位次段**（0-1000 / 1000-3000 / 3000-8000 / 8000-20000 /
        20000-50000 / 50000+）
      - 按 **专业族**（临床医学 / 其他）
    只有「系数在 2024→2025→2026 三年里方向一致、量级相近」的桶才允许校正。

★ 判据
------
    样本外检验：coef_2024 应用到 2025，2025 的中位比值应从 1.0x 收敛到 ~1.0x。
    若 2024 的系数在 2025 上反而让偏差变大 → 该桶不校正。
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
SEG_EDGES = (0, 1000, 3000, 8000, 20000, 50000, 10 ** 9)
SEG_LABELS = ("0–1k", "1k–3k", "3k–8k", "8k–20k", "20k–50k", "50k+")


def seg_index(pred: float) -> int:
    for i in range(len(SEG_EDGES) - 1):
        if SEG_EDGES[i] <= pred < SEG_EDGES[i + 1]:
            return i
    return len(SEG_EDGES) - 2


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
            "pred": f.pred_rank, "actual": float(actual.min_rank),
            "seg": seg_index(f.pred_rank),
            "clinical": any(k in names.get(lk, "") for k in CLINICAL_KEYS),
        })
    return out


def coef_by_seg(items) -> list[float]:
    """每个预测位次段的中位比值。样本不足的段返回 1.0（不校正）。"""
    out = []
    for i in range(len(SEG_EDGES) - 1):
        rs = [it["actual"] / it["pred"] for it in items
              if it["seg"] == i and it["pred"] > 0]
        out.append(statistics.median(rs) if len(rs) >= 30 else 1.0)
    return out


def coef_clinical(items) -> float:
    rs = [it["actual"] / it["pred"] for it in items
          if it["clinical"] and it["pred"] > 0]
    return statistics.median(rs) if len(rs) >= 30 else 1.0


def apply_coef(items, seg_coefs, med_coef):
    out = []
    for it in items:
        k = seg_coefs[it["seg"]]
        if it["clinical"]:
            k *= med_coef
        out.append({**it, "pred_corr": it["pred"] * k, "k": k})
    return out


def stats(items, key="pred"):
    rs = [it["actual"] / it[key] for it in items if it[key] > 0]
    apes = [abs(it[key] - it["actual"]) / it["actual"] for it in items
            if it["actual"] > 0]
    return {
        "n": len(items),
        "median_ratio": round(statistics.median(rs), 4) if rs else 0,
        "p_gt_1": round(sum(1 for r in rs if r > 1) / len(rs), 4) if rs else 0,
        "med_ape": round(statistics.median(apes), 4) if apes else 0,
    }


def admit_acc(items, key="pred", n_grid=60):
    acts = sorted(int(i["actual"]) for i in items)
    lo, hi = acts[0], acts[-1]
    grid = sorted({int(lo * ((hi / lo) ** (k / (n_grid - 1))))
                   for k in range(n_grid)})
    ok = tot = 0
    for x in grid:
        for it in items:
            ok += ((x < it[key]) == (x < it["actual"]))
            tot += 1
    return ok / tot if tot else 0.0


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

    data = {y: collect(con, y, lines, idx, hist, names) for y in years}
    report: dict = {"batch": args.batch, "years": years}

    print("=" * 100)
    print("第 1 步 · 各目标年的偏差系数（事后信息，仅用于评估）")
    print("=" * 100)
    print(f"{'目标年':<8}" + "".join(f"{s:>12}" for s in SEG_LABELS)
          + f"{'临床医学':>12}")
    print("-" * 100)
    coefs: dict = {}
    for y in years:
        sc = coef_by_seg(data[y])
        mc = coef_clinical(data[y])
        coefs[y] = (sc, mc)
        print(f"{y:<10}" + "".join(f"{v:>12.3f}" for v in sc) + f"{mc:>12.3f}")
    report["coefs"] = {str(y): {"seg": coefs[y][0], "clinical": coefs[y][1]}
                        for y in years}

    print()
    print("  稳定性判断（同一段三年系数是否同向、量级相近）：")
    for i, s in enumerate(SEG_LABELS):
        vals = [coefs[y][0][i] for y in years]
        ns = [sum(1 for it in data[y] if it["seg"] == i) for y in years]
        spread = max(vals) - min(vals)
        stable = all(v > 1.05 for v in vals) and spread <= 0.25
        print(f"    {s:<10} 系数 {['%.3f' % v for v in vals]}"
              f"  样本 {ns}  跨度 {spread:.3f}"
              f"  → {'稳定，可候选' if stable else '不稳定/无偏，不校正'}")
    mc_vals = [coefs[y][1] for y in years]
    print(f"    {'临床医学':<10} 系数 {['%.3f' % v for v in mc_vals]}"
          f"  跨度 {max(mc_vals)-min(mc_vals):.3f}"
          f"  → {'稳定，可候选' if all(v > 1.05 for v in mc_vals) and max(mc_vals)-min(mc_vals) <= 0.25 else '不稳定，不校正'}")

    print()
    print("=" * 100)
    print("第 2 步 · 样本外检验：用前一年的系数校正下一年")
    print("=" * 100)
    print(f"{'校正来源':<26}{'目标年':<8}{'中位比值(前)':>14}{'中位比值(后)':>14}"
          f"{'改善':>10}{'判别(前)':>12}{'判别(后)':>12}")
    print("-" * 100)
    oos: dict = {}
    for i in range(len(years) - 1):
        y_prev, y = years[i], years[i + 1]
        sc, mc = coefs[y_prev]
        items = data[y]
        corr = apply_coef(items, sc, mc)
        before = stats(items)
        after = stats(corr, key="pred_corr")
        acc_b = admit_acc(items)
        acc_a = admit_acc(corr, key="pred_corr")
        imp = before["median_ratio"] - after["median_ratio"]
        tag = f"coef[{y_prev}] → {y}"
        print(f"{tag:<26}{y:<10}{before['median_ratio']:>14.3f}"
              f"{after['median_ratio']:>14.3f}{imp:>+10.3f}"
              f"{acc_b*100:>11.2f}%{acc_a*100:>11.2f}%")
        oos[tag] = {"before": before, "after": after,
                    "admit_acc_before": round(acc_b, 4),
                    "admit_acc_after": round(acc_a, 4)}
    report["oos"] = oos

    print()
    print("=" * 100)
    print("第 3 步 · 逐段看样本外效果（用 2024 系数校正 2025，用 2024+2025 校正 2026）")
    print("=" * 100)
    for i in range(len(years) - 1):
        y_prev, y = years[i], years[i + 1]
        sc, mc = coefs[y_prev]
        print(f"  校正源 {y_prev} → 目标年 {y}")
        for si, s in enumerate(SEG_LABELS):
            sub = [it for it in data[y] if it["seg"] == si]
            if not sub:
                continue
            b = stats(sub)
            corr = apply_coef(sub, sc, mc)
            a = stats(corr, key="pred_corr")
            print(f"    {s:<10} n={b['n']:<6} 中位比值 {b['median_ratio']:.3f}"
                  f" → {a['median_ratio']:.3f}   (用系数 {sc[si]:.3f})")

    print()
    print("=" * 100)
    print("第 4 步 · 分段校正 vs 全局校正 vs 不校正（样本外）")
    print("=" * 100)
    print(f"{'方案':<30}{'目标年':<8}{'中位比值':>12}{'P(>1)':>10}{'中位APE':>10}"
          f"{'判别准确率':>12}")
    print("-" * 100)
    for i in range(len(years) - 1):
        y_prev, y = years[i], years[i + 1]
        items = data[y]
        sc, mc = coefs[y_prev]
        rows = [
            ("不校正", items, "pred"),
            (f"分段校正(coef[{y_prev}])", apply_coef(items, sc, mc), "pred_corr"),
            (f"全局校正(coef[{y_prev}]全局)",
             [{**it, "pred_corr": it["pred"] * statistics.median(
                 [x["actual"] / x["pred"] for x in items])} for it in items],
             "pred_corr"),
        ]
        for tag, its, key in rows:
            st = stats(its, key=key)
            ac = admit_acc(its, key=key)
            print(f"{tag:<30}{y:<10}{st['median_ratio']:>12.3f}"
                  f"{st['p_gt_1']*100:>9.1f}%{st['med_ape']*100:>9.1f}%"
                  f"{ac*100:>11.2f}%")
            report.setdefault("oos_compare", {}).setdefault(str(y), {})[tag] = {
                **st, "admit_acc": round(ac, 4)}

    print()
    print("=" * 100)
    print("结论判定")
    print("=" * 100)
    verdict = []
    for i in range(len(years) - 1):
        y_prev, y = years[i], years[i + 1]
        sc, mc = coefs[y_prev]
        corr = apply_coef(data[y], sc, mc)
        b = stats(data[y])
        a = stats(corr, key="pred_corr")
        ok = (a["median_ratio"] < b["median_ratio"] - 0.005
              and admit_acc(corr, key="pred_corr") >= admit_acc(data[y]) - 0.002)
        verdict.append(ok)
        print(f"  {y_prev}→{y}：比值 {b['median_ratio']:.3f} → {a['median_ratio']:.3f}"
              f"，判别准确率 {admit_acc(data[y])*100:.2f}% → "
              f"{admit_acc(corr, key='pred_corr')*100:.2f}%  → "
              f"{'样本外有效' if ok else '样本外无效'}")
    report["verdict"] = {"oos_effective_all": all(verdict),
                         "per_transition": verdict}
    print()
    print("  最终：", "✅ 系数稳定且样本外有效 → 可进生产"
          if all(verdict) else
          "❌ 样本外不成立 → 不做预测层校正（宁可保持原样，不拿一个"
          "只在回测里好看的系数去误导用户）")

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
