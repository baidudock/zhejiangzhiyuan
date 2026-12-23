"""新档位口径的**最终验证**：接进推荐流程，跑 10 名考生（只读，不写库）。

★ 候选修法（基于诊断结论）
--------------------------
根因：引擎把「预测区间（真实线可能落在哪）」当成了「录取信心区间（我能不能录）」。
    band 中位 = [0.883×pred, 1.185×pred] 对称包住 pred，而真实误差中位 1.022×pred
    → 「稳」档区间的一半必然落在真实线之上 → 兑现率天然只有 ~55%。

修法：档位边界改由**误差分布的下侧分位数**定义（诊断证明下侧分位数跨年极稳，
      p05–p25 跨度仅 0.04–0.057；而中心 p50 跨度 0.118、上侧 p90 跨度 0.261 都不稳）：
      保: R <  pred × q_safe      （q_safe  取 p05/p10/p15）
      稳: q_safe×pred ≤ R < pred × q_steady（q_steady 取 p25/p30/p35）
      冲: R ≥ pred × q_steady

      q_safe / q_steady 用**目标年之前年份**的误差分位数（无泄漏）。

★ 本脚本要回答三件事
--------------------
1. 新口径下，各档兑现率与体量（对照旧口径）
2. 10 名考生的录取志愿号：有没有人前移？有没有人变差？
3. 推荐引擎的**档位配额**（冲 8 / 稳 34 / 保 38）在新口径下还能填满吗？
   （档位边界变了 → 各档的候选池大小变了 → 配额可能填不满）

用法：python tools/forecast_tier_new_verify.py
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


def err_quantiles(items, qs=(0.05, 0.10, 0.15, 0.25, 0.30, 0.35)):
    e = [it["actual"] / it["pred"] for it in items if it["pred"] > 0]
    return {q: pct(e, q) for q in qs}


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
    quant = {y: err_quantiles(data[y]) for y in YEARS}
    report: dict = {"quant": {str(y): {str(k): round(v, 4) for k, v in quant[y].items()}
                              for y in YEARS}}

    print("=" * 106)
    print("A. 用 2025 的分位数定 2026 边界（无泄漏）：各档兑现率与体量")
    print("=" * 106)
    items26 = data[2026]
    acts = sorted(int(i["actual"]) for i in items26)
    lo, hi = acts[0], acts[-1]
    grid = sorted({int(lo * ((hi / lo) ** (k / 59))) for k in range(60)})

    def realize_new(items, q_safe, q_steady):
        per = {"保": [0, 0], "稳": [0, 0], "冲": [0, 0]}
        for it in items:
            for r in grid:
                if r < it["pred"] * q_safe:
                    t = "保"
                elif r < it["pred"] * q_steady:
                    t = "稳"
                else:
                    t = "冲"
                per[t][1] += 1
                if r < it["actual"]:
                    per[t][0] += 1
        return {t: (h / n if n else 0.0, n) for t, (h, n) in per.items()}

    per_old = {"保": [0, 0], "稳": [0, 0], "冲": [0, 0]}
    for it in items26:
        for r in grid:
            t = "保" if r < it["lo"] else ("稳" if r <= it["hi"] else "冲")
            per_old[t][1] += 1
            if r < it["actual"]:
                per_old[t][0] += 1
    print(f"{'口径':<34}{'保':>18}{'稳':>18}{'冲':>18}")
    print("-" * 106)
    print(f"{'旧（波动带）':<34}"
          + "".join(f"{per_old[t][0]/per_old[t][1]*100:>11.1f}%({per_old[t][1]})"
                    for t in ("保", "稳", "冲")))
    for qs_, qst in ((0.05, 0.25), (0.10, 0.25), (0.10, 0.30), (0.15, 0.30),
                     (0.05, 0.30), (0.15, 0.35), (0.10, 0.35)):
        rn = realize_new(items26, quant[2025][qs_], quant[2025][qst])
        print(f"{f'新 q_safe=p{int(qs_*100)} q_steady=p{int(qst*100)}':<34}"
              + "".join(f"{rn[t][0]*100:>11.1f}%({rn[t][1]})" for t in ("保", "稳", "冲")))
        report.setdefault("oos_2026", {})[f"{qs_}_{qst}"] = {
            t: {"rate": round(rn[t][0], 4), "n": rn[t][1]} for t in rn}

    print()
    print("=" * 106)
    print("B. 接进推荐流程：10 名考生对照")
    print("=" * 106)

    import volunteer_recommend as VR
    from volunteer_plan import Forecast
    import profiles10 as P

    orig_to_forecast = VR._to_forecast

    def make_patch(q_safe, q_steady):
        def patched(c):
            f = orig_to_forecast(c)
            if f is None:
                return None
            lo = f.pred_rank * q_safe
            hi = f.pred_rank * q_steady
            return Forecast(
                lineage_key=f.lineage_key, target_year=f.target_year,
                pred_rank=f.pred_rank, band_lo=lo, band_hi=hi,
                adj_ranks=f.adj_ranks, hist_years=f.hist_years,
                volatility=f.volatility, volatility_source=f.volatility_source,
                method=f.method + "+tiernew")
        return patched

    def run_all(q_safe, q_steady):
        if q_safe is None:
            VR._to_forecast = orig_to_forecast
        else:
            VR._to_forecast = make_patch(q_safe, q_steady)
        try:
            out = []
            for p in P.PROFILES:
                res = P.run(p)
                rows = res["rows"]
                real = {}
                for r in rows:
                    a = con.execute(
                        "select min_rank from admit_record where program_id=? "
                        "and year=2026 and batch='一段'", (r["program_id"],)).fetchone()
                    real[r["program_id"]] = a["min_rank"] if a else None
                hit = None
                for r in rows:
                    mr = real[r["program_id"]]
                    if mr is not None and mr >= p["rank"]:
                        hit = r
                        break
                per = defaultdict(lambda: [0, 0])
                for r in rows:
                    a = per[r["tier"]]
                    a[0] += 1
                    mr = real[r["program_id"]]
                    if mr is not None and mr >= p["rank"]:
                        a[1] += 1
                out.append({
                    "id": p["id"], "rank": p["rank"], "total": res["total"],
                    "hit_no": hit["no"] if hit else None,
                    "hit_tier": hit["tier"] if hit else None,
                    "hit_school": hit["school"] if hit else None,
                    "hit_major": hit["major"] if hit else None,
                    "tiers": res["summary"]["by_tier"],
                    "per_tier": {t: {"n": v[0], "ok": v[1]} for t, v in per.items()},
                    "shortfall": res["summary"].get("shortfall", {}),
                })
            return out
        finally:
            VR._to_forecast = orig_to_forecast

    variants = {
        "旧口径（基线）": (None, None),
        "新 p5/p25": (quant[2025][0.05], quant[2025][0.25]),
        "新 p10/p25": (quant[2025][0.10], quant[2025][0.25]),
        "新 p10/p30": (quant[2025][0.10], quant[2025][0.30]),
        "新 p5/p30": (quant[2025][0.05], quant[2025][0.30]),
    }
    results = {tag: run_all(a, b) for tag, (a, b) in variants.items()}

    base = {r["id"]: r for r in results["旧口径（基线）"]}
    print(f"{'口径':<20}" + "".join(f"{'P' + str(p['id']):>8}" for p in P.PROFILES)
          + f"{'条数':>26}{'改善/变差':>10}")
    print("-" * 106)
    for tag, rows in results.items():
        line = f"{tag:<20}" + "".join(f"{str(r['hit_no']):>8}" for r in rows)
        tots = "/".join(str(r["total"]) for r in rows[:3])
        better = sum(1 for r in rows
                     if r["hit_no"] is not None and base[r["id"]]["hit_no"] is not None
                     and r["hit_no"] < base[r["id"]]["hit_no"])
        worse = sum(1 for r in rows
                    if r["hit_no"] is not None and base[r["id"]]["hit_no"] is not None
                    and r["hit_no"] > base[r["id"]]["hit_no"])
        line += f"{tots+'…':>26}{f'{better}/{worse}':>10}"
        print(line)

    print()
    print("  各档兑现率（10 人合计）：")
    for tag, rows in results.items():
        agg = defaultdict(lambda: [0, 0])
        for r in rows:
            for t, v in r["per_tier"].items():
                agg[t][0] += v["n"]
                agg[t][1] += v["ok"]
        line = f"    {tag:<22}"
        for t in ("冲", "稳", "保"):
            n, ok = agg[t]
            line += f"  {t}:{(ok/n*100 if n else 0):>5.1f}%({n})"
        print(line)

    print()
    print("  档位配额能否填满（新口径下各档候选池变了）：")
    for tag, rows in results.items():
        full = sum(1 for r in rows if r["total"] >= 80)
        shorts = [f"P{r['id']}:{r['total']}" for r in rows if r["total"] < 80]
        print(f"    {tag:<22} 满 80 条的 {full}/10 人"
              + (f"  不足: {', '.join(shorts)}" if shorts else ""))

    print()
    print("  逐人明细：")
    for i, b in enumerate(base.values()):
        print(f"    P{b['id']}（位次 {b['rank']}）基线 #{b['hit_no']} {b['hit_tier']} "
              f"{b['hit_school']} {b['hit_major']}  [条数 {b['total']}]")
        for tag, rows in results.items():
            if tag == "旧口径（基线）":
                continue
            r = rows[i]
            mark = ""
            if r["hit_no"] is not None and b["hit_no"] is not None:
                if r["hit_no"] < b["hit_no"]:
                    mark = "  ← 前移"
                elif r["hit_no"] > b["hit_no"]:
                    mark = "  ← 后退"
            print(f"        {tag:<20} #{r['hit_no']} {r['hit_tier']} "
                  f"{r['hit_school']} {r['hit_major']} [条数 {r['total']}]{mark}")

    report["part_b"] = {tag: rows for tag, rows in results.items()}

    print()
    print("=" * 106)
    print("C. 结论")
    print("=" * 106)
    for tag, rows in results.items():
        if tag == "旧口径（基线）":
            continue
        better = sum(1 for r in rows
                     if r["hit_no"] is not None and base[r["id"]]["hit_no"] is not None
                     and r["hit_no"] < base[r["id"]]["hit_no"])
        worse = sum(1 for r in rows
                    if r["hit_no"] is not None and base[r["id"]]["hit_no"] is not None
                    and r["hit_no"] > base[r["id"]]["hit_no"])
        full = sum(1 for r in rows if r["total"] >= 80)
        agg = defaultdict(lambda: [0, 0])
        for r in rows:
            for t, v in r["per_tier"].items():
                agg[t][0] += v["n"]
                agg[t][1] += v["ok"]
        sr = agg["稳"][1] / agg["稳"][0] * 100 if agg["稳"][0] else 0
        print(f"  {tag:<20} 稳档兑现率 {sr:.1f}%  考生 {better}↑/{worse}↓  "
              f"满80条 {full}/10 人")

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
