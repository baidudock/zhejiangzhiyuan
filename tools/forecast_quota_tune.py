"""新档位口径 + 配额的联合调优（只读，不写库）。

★ 背景
------
诊断结论（tools/forecast_steady_realization.py / forecast_tier_new_verify.py）：
  · 旧口径把「预测区间」当「录取信心区间」，稳档兑现率只有 51.4%
  · 新口径（边界取误差分布下侧分位数）稳档兑现率 91–92%，10 名考生 6↑/0↓

★ 但新口径带来一个必须处理的副作用
--------------------------------
稳档区间变窄 → 稳档候选池变小 → **稳档配额（34）填不满**。
实测 10 人里稳档条数从 179 掉到 38（10 人合计），保档涨到 275。

这不是 bug，是口径变化的必然结果：旧口径下被标成「稳」的一大批单元，
在新口径下正确地变成了「保」（因为它们确实稳）或者「冲」。
所以**配额必须跟着新口径重新配**，否则会出现：
    稳档配额 34 填不满 → 缺口被保档/冲档补位 → 名额结构失衡。

★ 本脚本做联合扫描
------------------
在新口径下扫描 (冲, 稳, 保) 配额组合，看：
  1. 每档实际兑现率（这是用户体感的核心）
  2. 录取志愿号（10 人，越靠前越好）
  3. 每人能出多少条（是否填满 80）
目标是找到「兑现率高 + 志愿靠前 + 能填满」三者兼顾的配额。

★ 无泄漏
--------
分位数只来自 2025（预测 2026 时），2026 实际结果不参与任何参数选择。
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
        out.append({"pred": f.pred_rank, "actual": float(actual.min_rank)})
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

    # 无泄漏：2026 的分位数只来自 2025
    e25 = [it["actual"] / it["pred"] for it in data[2025] if it["pred"] > 0]
    QS, QST = pct(e25, 0.05), pct(e25, 0.25)
    print(f"无泄漏分位数（来自 2025）：q_safe=p5={QS:.4f}  q_steady=p25={QST:.4f}")
    report: dict = {"q_safe": round(QS, 4), "q_steady": round(QST, 4)}

    import volunteer_recommend as VR
    from volunteer_plan import Forecast
    import profiles10 as P

    orig_to_forecast = VR._to_forecast

    def make_patch(qs, qst):
        def patched(c):
            f = orig_to_forecast(c)
            if f is None:
                return None
            return Forecast(
                lineage_key=f.lineage_key, target_year=f.target_year,
                pred_rank=f.pred_rank, band_lo=f.pred_rank * qs,
                band_hi=f.pred_rank * qst, adj_ranks=f.adj_ranks,
                hist_years=f.hist_years, volatility=f.volatility,
                volatility_source=f.volatility_source, method=f.method + "+tiernew")
        return patched

    def run_all(qs, qst, quota=None):
        VR._to_forecast = orig_to_forecast if qs is None else make_patch(qs, qst)
        try:
            out = []
            for p in P.PROFILES:
                kw = {"quota": quota} if quota else {}
                res = P.run(p, **kw)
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
                })
            return out
        finally:
            VR._to_forecast = orig_to_forecast

    def summarize(tag, rows, base=None):
        agg = defaultdict(lambda: [0, 0])
        for r in rows:
            for t, v in r["per_tier"].items():
                agg[t][0] += v["n"]
                agg[t][1] += v["ok"]
        full = sum(1 for r in rows if r["total"] >= 80)
        hits = [r["hit_no"] for r in rows if r["hit_no"]]
        avg = statistics.mean(hits) if hits else 0
        if base:
            bm = {r["id"]: r for r in base}
            better = sum(1 for r in rows
                         if r["hit_no"] is not None and bm[r["id"]]["hit_no"] is not None
                         and r["hit_no"] < bm[r["id"]]["hit_no"])
            worse = sum(1 for r in rows
                        if r["hit_no"] is not None and bm[r["id"]]["hit_no"] is not None
                        and r["hit_no"] > bm[r["id"]]["hit_no"])
            delta = f"{better}↑/{worse}↓"
        else:
            delta = "—"
        line = (f"    {tag:<30} 冲:{agg['冲'][1]/agg['冲'][0]*100 if agg['冲'][0] else 0:>5.1f}%"
                f"({agg['冲'][0]:>3}) 稳:{agg['稳'][1]/agg['稳'][0]*100 if agg['稳'][0] else 0:>5.1f}%"
                f"({agg['稳'][0]:>3}) 保:{agg['保'][1]/agg['保'][0]*100 if agg['保'][0] else 0:>5.1f}%"
                f"({agg['保'][0]:>3}) 命中号均值 {avg:>5.1f} 满80 {full}/10  {delta}")
        print(line)
        return {"agg": {t: {"rate": round(agg[t][1]/agg[t][0], 4) if agg[t][0] else 0,
                            "n": agg[t][0]} for t in agg},
                "avg_hit": round(avg, 2), "full80": full}

    print()
    print("=" * 112)
    print("A. 基线（旧口径 + 现配额 8/34/38）")
    print("=" * 112)
    base = run_all(None, None)
    report["base"] = summarize("旧口径 8/34/38", base)

    print()
    print("=" * 112)
    print("B. 新口径 + 配额扫描")
    print("=" * 112)
    quotas = [
        {"冲": 8, "稳": 34, "保": 38},
        {"冲": 10, "稳": 30, "保": 40},
        {"冲": 12, "稳": 28, "保": 40},
        {"冲": 15, "稳": 25, "保": 40},
        {"冲": 12, "稳": 25, "保": 43},
        {"冲": 15, "稳": 20, "保": 45},
        {"冲": 20, "稳": 20, "保": 40},
        {"冲": 15, "稳": 15, "保": 50},
        {"冲": 10, "稳": 20, "保": 50},
        {"冲": 8, "稳": 25, "保": 47},
    ]
    results = {}
    for q in quotas:
        tag = f"新口径 {q['冲']}/{q['稳']}/{q['保']}"
        rows = run_all(QS, QST, q)
        results[tag] = rows
        report.setdefault("quotas", {})[tag] = summarize(tag, rows, base)

    print()
    print("=" * 112)
    print("C. 逐人对照（只列前 4 个有差异的方案）")
    print("=" * 112)
    bm = {r["id"]: r for r in base}
    for tag, rows in results.items():
        diff = [(r, bm[r["id"]]) for r in rows
                if r["hit_no"] != bm[r["id"]]["hit_no"]]
        if not diff:
            continue
        print(f"  {tag}")
        for r, b in diff:
            mark = "前移" if (r["hit_no"] or 999) < (b["hit_no"] or 999) else "后退"
            print(f"    P{r['id']}（位次 {r['rank']}） #{b['hit_no']} {b['hit_tier']} "
                  f"{b['hit_school']} {b['hit_major']}")
            print(f"        → #{r['hit_no']} {r['hit_tier']} {r['hit_school']} {r['hit_major']}"
                  f"  [{mark}]  条数 {b['total']}→{r['total']}")

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
