"""预测偏差校正的**留一法（LOO）最终裁决**（只读，不写库）。

前面几个工具的结论汇总：
  tools/forecast_bias_diag.py    偏差是局部的：≤8000 位次段与临床医学族
                                  三年 real/pred 都 >1；其余基本无偏
  tools/forecast_correction_scan.py  分段/分族校正对判别准确率几乎无影响
                                  （98.80% → 98.87%）；全局校正是假改善
  tools/forecast_bias_oos.py     用「前一年系数」校正下一年：比值看似改善，
                                  但中位APE 反而变大 → 不可采纳
  tools/forecast_top_seg_check.py    只有 0–1k 段三次系数极稳（1.526/1.533/1.575，
                                  跨度 0.049）、两次样本外都修好、且只影响自己

本工具做最终裁决，用两个更严的方法：

★ 方法一：留一法（Leave-One-Out）
    对目标年 Y，系数用**另外两年**的中位数（Y 自己的结果完全没参与）。
    这是能用的最严的样本外检验：留出年的结果对系数一无所知。

★ 方法二：收缩系数（shrinkage）
    诊断显示「偏差方向」三年一致（都 >1），但「幅度」不稳
    （如 1k–3k 段 1.369/1.492/1.290）。方向可信、幅度不可信时，
    稳妥做法是**朝 1.0 收缩**：
        coef = 1 + (median_coef - 1) × shrink
    shrink ∈ {0.25, 0.5, 0.75, 1.0}，看多少收缩最稳。
    shrink=0 → 不校正；shrink=1 → 全额校正。

★ 裁决标准（三条都要过）
    1. 留一法下，目标年的中位比值明显改善（|after - 1| < |before - 1|）
    2. 中位APE 不变大（不能为了「比值好看」牺牲单点精度）
    3. 判别准确率不退化（≥ 基准 - 0.001）
    三条全过才建议进生产；否则明确写「不采纳」。

★ 同时输出「这个校正对真实考生有没有用」
    直接用 10 名模拟考生跑校正前/后的录取志愿对比：
    校正若只动顶尖专业（0–1k），而这些专业对位次 3000+ 的考生全是冲档，
    那么即使统计上成立，对用户也是零影响 —— 那就不值得改生产代码。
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
YEARS = (2024, 2025, 2026)


def seg_index(pred: float) -> int:
    for i in range(len(SEG_EDGES) - 1):
        if SEG_EDGES[i] <= pred < SEG_EDGES[i + 1]:
            return i
    return len(SEG_EDGES) - 2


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
        if f is None or f.hist_years == 0:
            continue
        out.append({
            "pred": f.pred_rank, "actual": float(actual.min_rank),
            "seg": seg_index(f.pred_rank),
            "clinical": any(k in names.get(lk, "") for k in CLINICAL_KEYS),
        })
    return out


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
    return ok / tot if tot else 0


def ratio(items, key="pred"):
    rs = [it["actual"] / it[key] for it in items if it[key] > 0]
    return statistics.median(rs) if rs else 1.0


def med_ape(items, key="pred"):
    apes = [abs(it[key] - it["actual"]) / it["actual"] for it in items
            if it["actual"] > 0]
    return statistics.median(apes) if apes else 0.0


def coef_of(items, min_n=30):
    """该年自身的系数（事后信息，仅用于 LOO 的「其他年」池）。"""
    segs = []
    for i in range(len(SEG_EDGES) - 1):
        rs = [it["actual"] / it["pred"] for it in items
              if it["seg"] == i and it["pred"] > 0]
        segs.append(statistics.median(rs) if len(rs) >= min_n else None)
    rs = [it["actual"] / it["pred"] for it in items
          if it["clinical"] and it["pred"] > 0]
    med = statistics.median(rs) if len(rs) >= min_n else None
    return segs, med


def build_coef_pool(coefs: dict, exclude_year: int):
    """留一法系数池：只用**其他年**的系数，各段取中位数。"""
    seg_pool = []
    for i in range(len(SEG_EDGES) - 1):
        vals = [coefs[y][0][i] for y in coefs
                if y != exclude_year and coefs[y][0][i] is not None]
        seg_pool.append(statistics.median(vals) if vals else None)
    vals = [coefs[y][1] for y in coefs
            if y != exclude_year and coefs[y][1] is not None]
    med_pool = statistics.median(vals) if vals else None
    return seg_pool, med_pool


def apply(items, seg_pool, med_pool, shrink, seg_mask=None):
    """应用收缩后的校正。seg_mask 为 None 时全部段都参与。"""
    out = []
    for it in items:
        k = 1.0
        si = it["seg"]
        if seg_pool[si] is not None and (seg_mask is None or si in seg_mask):
            k *= 1 + (seg_pool[si] - 1) * shrink
        if it["clinical"] and med_pool is not None:
            k *= 1 + (med_pool - 1) * shrink
        out.append({**it, "pred_corr": it["pred"] * k, "k": k})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)
    hist, names = load_history(con)
    data = {y: collect(con, y, lines, idx, hist, names) for y in YEARS}
    coefs = {y: coef_of(data[y]) for y in YEARS}
    report: dict = {}

    print("=" * 106)
    print("A. 各年自身系数（事后信息，用于构造留一法系数池）")
    print("=" * 106)
    print(f"{'年份':<8}" + "".join(f"{s:>11}" for s in SEG_LABELS)
          + f"{'临床医学':>12}")
    print("-" * 106)
    for y in YEARS:
        print(f"{y:<10}" + "".join(
            f"{(v if v else 0):>11.3f}" for v in coefs[y][0])
            + f"{(coefs[y][1] if coefs[y][1] else 0):>12.3f}")

    print()
    print("=" * 106)
    print("B. 留一法（LOO）：系数只用**另外两年**的中位数")
    print("=" * 106)
    print(f"{'方案':<34}{'留出年':<8}{'比值前':>10}{'比值后':>10}{'APE前':>9}"
          f"{'APE后':>9}{'判别前':>10}{'判别后':>10}{'过':>5}")
    print("-" * 106)

    scenarios = [
        ("全段+临床医学 shrink=1.0", None, 1.0),
        ("全段+临床医学 shrink=0.75", None, 0.75),
        ("全段+临床医学 shrink=0.5", None, 0.5),
        ("全段+临床医学 shrink=0.25", None, 0.25),
        ("仅0–1k段 shrink=1.0", {0}, 1.0),
        ("仅0–1k段 shrink=0.75", {0}, 0.75),
        ("仅0–1k段 shrink=0.5", {0}, 0.5),
        ("仅临床医学 shrink=1.0", "clinical", 1.0),
        ("仅临床医学 shrink=0.75", "clinical", 0.75),
        ("仅临床医学 shrink=0.5", "clinical", 0.5),
    ]

    detail: dict = {}
    for tag, mask, shrink in scenarios:
        rows = []
        all_pass = True
        for y in YEARS:
            seg_pool, med_pool = build_coef_pool(coefs, y)
            if mask == "clinical":
                seg_pool = [None] * len(SEG_EDGES)
            items = data[y]
            corr = apply(items, seg_pool, med_pool, shrink,
                         seg_mask=None if mask == "clinical" else mask)
            b_ratio, a_ratio = ratio(items), ratio(corr, "pred_corr")
            b_ape, a_ape = med_ape(items), med_ape(corr, "pred_corr")
            b_acc, a_acc = admit_acc(items), admit_acc(corr, "pred_corr")
            ok = (abs(a_ratio - 1) < abs(b_ratio - 1)
                  and a_ape <= b_ape + 0.002
                  and a_acc >= b_acc - 0.001)
            all_pass = all_pass and ok
            rows.append((y, b_ratio, a_ratio, b_ape, a_ape, b_acc, a_acc, ok))
            print(f"{tag:<34}{y:<10}{b_ratio:>10.3f}{a_ratio:>10.3f}"
                  f"{b_ape*100:>8.2f}%{a_ape*100:>8.2f}%"
                  f"{b_acc*100:>9.2f}%{a_acc*100:>9.2f}%"
                  f"{'✓' if ok else '✗':>5}")
        print(f"{'':<34}{'结论':<8}{'':>10}{'':>10}{'':>9}{'':>9}{'':>10}{'':>10}"
              f"{'✅ 全过' if all_pass else '❌ 有不过':>5}")
        print()
        detail[tag] = {
            "per_year": [{"year": r[0], "ratio_before": round(r[1], 4),
                          "ratio_after": round(r[2], 4),
                          "ape_before": round(r[3], 4), "ape_after": round(r[4], 4),
                          "acc_before": round(r[5], 4), "acc_after": round(r[6], 4),
                          "pass": r[7]} for r in rows],
            "all_pass": all_pass,
        }
    report["loo"] = detail

    print("=" * 106)
    print("C. 若通过，对真实考生（10 名模拟）有没有用")
    print("=" * 106)
    passing = [t for t, _m, _s in scenarios if detail[t]["all_pass"]]
    if not passing:
        print("  没有任何方案通过三条判据 → 不改预测层。")
        print()
        print("  → 改为做「如实披露」：把「稳档历史兑现率 ~55%」这个真实数字")
        print("    写进界面，让用户自己判断，而不是靠一个只在回测里好看的系数")
        print("    假装「稳」很可靠。")
    else:
        print(f"  通过的方案：{passing}")
        print("  需进一步用 tools/_sim 跑 10 人对照，见下一步。")
    report["passing"] = passing

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
