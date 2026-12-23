"""新口径下各档的**候选池体量**核查（只读，不写库）。

★ 为什么必须先查这个
--------------------
新口径把稳档边界收窄后，稳档的**候选池**也变小了。推荐引擎按配额
（冲 8 / 稳 25 / 保 47）从各档池里挑，池不够就填不满 → 表格里
「稳」那一段的条数会远少于配额。

这有两个后果，都要先量化：
  1. 用户看到的表格结构变了（稳档条数变少、保档变多）—— 是好事还是坏事？
  2. 配额还要不要按 8/25/47 配？还是应该按新口径重新配？

本工具输出：每个档位在**候选池层面**（进配额分配之前）的单元数，
以及 10 名考生实际拿到的各档条数。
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

    # 无泄漏：2026 用 2024+2025
    ep = []
    for py in (2024, 2025):
        ep += [it["actual"] / it["pred"] for it in data[py] if it["pred"] > 0]
    QS, QST = pct(ep, 0.05), pct(ep, 0.25)
    print(f"2026 档位边界（来自 2024+2025）：q_safe={QS:.4f}  q_steady={QST:.4f}")

    import volunteer_recommend as VR
    from volunteer_plan import Forecast
    import profiles10 as P

    orig = VR._to_forecast

    def make_patch(qs, qst):
        def patched(c):
            f = orig(c)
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
        VR._to_forecast = orig if qs is None else make_patch(qs, qst)
        try:
            out = []
            for p in P.PROFILES:
                kw = {"quota": quota} if quota else {}
                res = P.run(p, **kw)
                rows = res["rows"]
                per = defaultdict(lambda: [0, 0])
                for r in rows:
                    a = per[r["tier"]]
                    a[0] += 1
                    ar = con.execute(
                        "select min_rank from admit_record where program_id=? "
                        "and year=2026 and batch='一段'", (r["program_id"],)).fetchone()
                    if ar and ar["min_rank"] is not None and ar["min_rank"] >= p["rank"]:
                        a[1] += 1
                out.append({"id": p["id"], "rank": p["rank"], "total": res["total"],
                            "tiers": res["summary"]["by_tier"],
                            "per_tier": {t: {"n": v[0], "ok": v[1]} for t, v in per.items()}})
            return out
        finally:
            VR._to_forecast = orig

    print()
    print("=" * 108)
    print("A. 10 名考生在各口径下实际拿到的档位条数")
    print("=" * 108)
    for tag, qs, qst, quota in (
            ("旧口径 8/34/38", None, None, None),
            ("新口径 8/34/38", QS, QST, None),
            ("新口径 8/25/47", QS, QST, {"冲": 8, "稳": 25, "保": 47}),
            ("新口径 10/25/45", QS, QST, {"冲": 10, "稳": 25, "保": 45}),
            ("新口径 12/25/43", QS, QST, {"冲": 12, "稳": 25, "保": 43}),
    ):
        rows = run_all(qs, qst, quota)
        print(f"  {tag}")
        for r in rows:
            t = r["tiers"]
            print(f"    P{r['id']:>2}（位次 {r['rank']:>6}）总 {r['total']:>3} 条  "
                  f"冲 {t.get('冲',0):>2}  稳 {t.get('稳',0):>2}  保 {t.get('保',0):>2}")
        agg = defaultdict(lambda: [0, 0])
        for r in rows:
            for t, v in r["per_tier"].items():
                agg[t][0] += v["n"]
                agg[t][1] += v["ok"]
        line = "    合计兑现率："
        for t in ("冲", "稳", "保"):
            n, ok = agg[t]
            line += f"  {t}:{(ok/n*100 if n else 0):>5.1f}%({n})"
        print(line)
        print()

    print("=" * 108)
    print("B. 候选池层面：新口径下各档有多少单元可供挑选")
    print("=" * 108)
    print("  （对每个考生位次，统计落到各档的候选单元数）")
    print()
    items26 = data[2026]
    ranks = [p["rank"] for p in P.PROFILES]
    print(f"  {'考生位次':<12}{'旧:冲':>10}{'旧:稳':>10}{'旧:保':>10}"
          f"{'新:冲':>10}{'新:稳':>10}{'新:保':>10}")
    print("  " + "-" * 72)
    for rk in ranks:
        old = defaultdict(int)
        new = defaultdict(int)
        for it in items26:
            p = it["pred"]
            old["保" if rk < p * 0.883 else ("稳" if rk <= p * 1.185 else "冲")] += 1
            new["保" if rk < p * QS else ("稳" if rk < p * QST else "冲")] += 1
        print(f"  {rk:<12}{old['冲']:>10}{old['稳']:>10}{old['保']:>10}"
              f"{new['冲']:>10}{new['稳']:>10}{new['保']:>10}")
    print()
    print("  读法：新口径把大量单元从「稳」重新归类（部分进保、部分进冲），")
    print("        稳档池缩小 → 稳档配额要相应下调，否则填不满。")

    if args.out:
        Path(args.out).write_text(
            json.dumps({"q_safe": QS, "q_steady": QST}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        print(f"\n参数已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
