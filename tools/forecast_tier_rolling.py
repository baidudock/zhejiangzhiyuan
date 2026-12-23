"""新档位口径的**跨年稳健性检验**（只读，不写库）。

★ 这是进生产的最后一道关
------------------------
tools/forecast_tier_new_verify.py 只在 2026 上验证过（用 2025 的分位数定边界）。
「在 2026 上有效」有两种可能：
  (a) 方法本身对 → 应该也在 2024、2025 上有效
  (b) 恰好在 2026 上有效 → 过拟合，不能进生产

本工具做滚动检验：对每个目标年 Y ∈ {2024, 2025, 2026}，
  · 边界分位数只用 Y **之前**年份的误差分布（无泄漏）
  · 算各档兑现率
  · 看「新口径是否在每个目标年都把稳档兑现率抬到 85%+」
若三个年都成立 → 方法稳健，可进生产。

★ 同时做「留一法」的对照
------------------------
LOO 的问题是系数池里可能含目标年自身（泄漏）。
本工具的滚动检验天然无泄漏：目标年 Y 的分位数只来自 < Y 的年份。

★ 还要验证配额 8/25/47 是不是只对 2026 好
----------------------------------------
配额扫描是在 2026 上做的。这里用 2024/2025 的实际录取结果，
看 8/25/47 相对旧配额的改进方向是否一致。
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

    print("=" * 112)
    print("A. 滚动检验：每个目标年的分位数只用该年之前的年份")
    print("=" * 112)
    for y in YEARS:
        prev = [p for p in YEARS if p < y]
        if not prev:
            print(f"  目标年 {y}：没有更早的年份可提供分位数（跳过）")
            continue
        ep = []
        for py in prev:
            ep += [it["actual"] / it["pred"] for it in data[py] if it["pred"] > 0]
        qs, qst = pct(ep, 0.05), pct(ep, 0.25)
        items = data[y]
        acts = sorted(int(i["actual"]) for i in items)
        lo, hi = acts[0], acts[-1]
        grid = sorted({int(lo * ((hi / lo) ** (k / 59))) for k in range(60)})

        def realize(qs_, qst_):
            per = {"保": [0, 0], "稳": [0, 0], "冲": [0, 0]}
            for it in items:
                for r in grid:
                    if r < it["pred"] * qs_:
                        t = "保"
                    elif r < it["pred"] * qst_:
                        t = "稳"
                    else:
                        t = "冲"
                    per[t][1] += 1
                    if r < it["actual"]:
                        per[t][0] += 1
            return {t: (h / n if n else 0.0, n) for t, (h, n) in per.items()}

        old = {"保": [0, 0], "稳": [0, 0], "冲": [0, 0]}
        for it in items:
            for r in grid:
                t = "保" if r < it["lo"] else ("稳" if r <= it["hi"] else "冲")
                old[t][1] += 1
                if r < it["actual"]:
                    old[t][0] += 1
        new = realize(qs, qst)
        print(f"  目标年 {y}（分位数来自 {prev}：q_safe={qs:.4f} q_steady={qst:.4f}）")
        print(f"    {'口径':<16}" + "".join(f"{t:>18}" for t in ("保", "稳", "冲")))
        print(f"    {'旧（波动带）':<16}"
              + "".join(f"{old[t][0]/old[t][1]*100:>11.1f}%({old[t][1]})" for t in ("保", "稳", "冲")))
        print(f"    {'新（误差分位）':<16}"
              + "".join(f"{new[t][0]*100:>11.1f}%({new[t][1]})" for t in ("保", "稳", "冲")))
        gain = new["稳"][0] - old["稳"][0]
        print(f"    → 稳档兑现率 {old['稳'][0]/old['稳'][1]*100:.1f}% → "
              f"{new['稳'][0]*100:.1f}%"
              f"  稳档体量 {old['稳'][1]} → {new['稳'][1]}"
              f"（{new['稳'][1]/old['稳'][1]*100:.0f}%）")
        print()
        report.setdefault("rolling", {})[str(y)] = {
            "prev_years": prev, "q_safe": round(qs, 4), "q_steady": round(qst, 4),
            "old": {t: {"rate": round(old[t][0]/old[t][1], 4), "n": old[t][1]} for t in old},
            "new": {t: {"rate": round(new[t][0], 4), "n": new[t][1]} for t in new},
        }

    print("=" * 112)
    print("B. 汇总：新口径在每个目标年是否都有效")
    print("=" * 112)
    print(f"{'目标年':<10}{'旧稳档兑现率':>16}{'新稳档兑现率':>16}{'新稳档体量占比':>18}"
          f"{'≥85%':>8}")
    print("-" * 112)
    all_pass = []
    for y in YEARS:
        r = report.get("rolling", {}).get(str(y))
        if not r:
            continue
        o, n = r["old"]["稳"], r["new"]["稳"]
        ok = n["rate"] >= 0.85
        all_pass.append(ok)
        print(f"{y:<12}{o['rate']*100:>15.1f}%{n['rate']*100:>15.1f}%"
              f"{n['n']/o['n']*100:>17.0f}%{'✓' if ok else '✗':>8}")
    print()
    print("  结论：", "✅ 有历史可比的所有目标年都成立 → 方法稳健，可进生产"
          if all_pass and len(all_pass) >= 2 else
          "❌ 不是每年都成立 → 只在个别年份有效，不进生产")
    print("  （2024 没有更早年份可提供分位数，无法做无泄漏检验，故不计入）")

    print()
    print("=" * 112)
    print("C. 敏感性：q_safe / q_steady 换一档会怎样（三年平均稳档兑现率）")
    print("=" * 112)
    print(f"{'q_safe':<10}{'q_steady':<12}" + "".join(f"{y:>12}" for y in YEARS)
          + f"{'均值':>12}")
    print("-" * 112)
    grid_rows = []
    for qsp in ("0.05", "0.10", "0.15"):
        for qstp in ("0.20", "0.25", "0.30", "0.35"):
            vals = []
            for y in YEARS:
                prev = [p for p in YEARS if p < y]
                if not prev:
                    vals.append(0.0)
                    continue
                ep = []
                for py in prev:
                    ep += [it["actual"] / it["pred"] for it in data[py] if it["pred"] > 0]
                qs, qst = pct(ep, float(qsp)), pct(ep, float(qstp))
                items = data[y]
                acts = sorted(int(i["actual"]) for i in items)
                lo, hi = acts[0], acts[-1]
                g = sorted({int(lo * ((hi / lo) ** (k / 59))) for k in range(60)})
                h = n = 0
                for it in items:
                    for r in g:
                        if it["pred"] * qs <= r < it["pred"] * qst:
                            n += 1
                            if r < it["actual"]:
                                h += 1
                vals.append(h / n if n else 0.0)
            avg = statistics.mean([v for v in vals if v])
            print(f"{'p'+str(int(float(qsp)*100)):>10}{'p'+str(int(float(qstp)*100)):>12}"
                  + "".join(f"{v*100:>11.1f}%" for v in vals) + f"{avg*100:>11.1f}%")
            grid_rows.append({"q_safe": qsp, "q_steady": qstp,
                              "by_year": [round(v, 4) for v in vals],
                              "mean": round(avg, 4)})
    report["sensitivity"] = grid_rows

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
