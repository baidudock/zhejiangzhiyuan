"""预测层偏差校正的**决定性实验**（只读，不写库）。

★ 这一步要同时堵上两个漏洞
--------------------------
漏洞一（数据泄漏）：
    tools/forecast_bias_loo.py 的留一法，系数池用的是「另外两年」的中位数。
    对目标年 2025 来说，池子里含 2026 —— 用**未来**年的实际录取线去预测
    2025，这是泄漏。真实考生填志愿时，手上只有**往年**数据。
    所以生产可用的系数必须只用 {目标年之前的年份}。

漏洞二（对用户有没有用）：
    统计上"修好了"不等于用户受益。顶尖专业（0–1k 段）在 10 名考生的
    推荐表里全是"冲档"单元，实际一个都录不上 —— 校正它们对录取结果零影响。

★ 本实验的三个环节
------------------
环节 1（无泄漏系数）：
    对目标年 2026，系数只用 2024 + 2025 的实际偏差算出来（2026 自己
    完全不参与）。看它能否改善 2026 的表现。

环节 2（10 名考生对照）：
    把校正接进推荐流程，跑 10 名模拟考生，比较校正前/后的：
      录取志愿号（越靠前越好）、命中档位、每档实际录取率、候选条数。

环节 3（决策）：
    三条判据全过才建议进生产：
      A. 无泄漏系数在 2026 上把中位比值明显推向 1.0
      B. 中位APE 不变大
      C. 10 名考生里至少有一人的录取志愿号前移，且没有人变差
    否则明确写「不改预测层」。

用法：
    python tools/forecast_bias_final.py            # 只做环节 1
    python tools/forecast_bias_final.py --sim      # 环节 1 + 环节 2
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


def seg_coefs(items, min_n=30):
    out = []
    for i in range(len(SEG_EDGES) - 1):
        rs = [it["actual"] / it["pred"] for it in items
              if it["seg"] == i and it["pred"] > 0]
        out.append(statistics.median(rs) if len(rs) >= min_n else None)
    return out


def clinical_coef(items, min_n=30):
    rs = [it["actual"] / it["pred"] for it in items
          if it["clinical"] and it["pred"] > 0]
    return statistics.median(rs) if len(rs) >= min_n else None


def apply_corr(items, seg_pool, med_pool, shrink, seg_mask=None):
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


def part1(con, report):
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)
    hist, names = load_history(con)
    data = {y: collect(con, y, lines, idx, hist, names) for y in YEARS}
    sc = {y: seg_coefs(data[y]) for y in YEARS}
    mc = {y: clinical_coef(data[y]) for y in YEARS}

    print("=" * 108)
    print("环节 1 · 无泄漏系数（只用目标年之前的年份）")
    print("=" * 108)
    print(f"{'年份':<8}" + "".join(f"{s:>11}" for s in SEG_LABELS)
          + f"{'临床医学':>12}")
    print("-" * 108)
    for y in YEARS:
        print(f"{y:<10}" + "".join(f"{(v or 0):>11.3f}" for v in sc[y])
              + f"{(mc[y] or 0):>12.3f}")

    # 目标年 2026 的系数只用 2024 + 2025
    seg_pool = [statistics.median([sc[y][i] for y in (2024, 2025)
                                   if sc[y][i] is not None])
                if any(sc[y][i] is not None for y in (2024, 2025)) else None
                for i in range(len(SEG_EDGES) - 1)]
    med_pool = (statistics.median([mc[y] for y in (2024, 2025) if mc[y] is not None])
                if any(mc[y] is not None for y in (2024, 2025)) else None)
    print()
    print(f"  → 2026 可用系数（2024+2025 中位数，无泄漏）：")
    print("    分段 " + "  ".join(
        f"{SEG_LABELS[i]}={seg_pool[i]:.3f}" if seg_pool[i] else f"{SEG_LABELS[i]}=—"
        for i in range(len(SEG_LABELS))))
    print(f"    临床医学 {med_pool:.3f}" if med_pool else "    临床医学 —")

    print()
    print(f"{'方案':<30}{'比值前':>10}{'比值后':>10}{'APE前':>10}{'APE后':>10}"
          f"{'判别前':>10}{'判别后':>10}")
    print("-" * 108)
    items = data[2026]
    res = {}
    scen = [
        ("全段+临床 shrink=1.0", None, 1.0),
        ("全段+临床 shrink=0.75", None, 0.75),
        ("全段+临床 shrink=0.5", None, 0.5),
        ("全段+临床 shrink=0.25", None, 0.25),
        ("仅0–1k段 shrink=1.0", {0}, 1.0),
        ("仅0–1k段 shrink=0.75", {0}, 0.75),
        ("仅0–1k段 shrink=0.5", {0}, 0.5),
        ("仅临床医学 shrink=1.0", "clinical", 1.0),
        ("仅临床医学 shrink=0.75", "clinical", 0.75),
        ("仅临床医学 shrink=0.5", "clinical", 0.5),
    ]
    for tag, mask, shrink in scen:
        pool_seg = [None] * len(SEG_EDGES) if mask == "clinical" else seg_pool
        pool_med = None if mask == "clinical" else med_pool
        if mask == "clinical":
            # 只做临床：分段池全 None，临床池非 None
            pool_med = med_pool
        elif mask is not None:
            pool_med = None
        corr = apply_corr(items, pool_seg, pool_med, shrink,
                           seg_mask=None if mask == "clinical" else mask)
        b_r, a_r = ratio(items), ratio(corr, "pred_corr")
        b_a, a_a = med_ape(items), med_ape(corr, "pred_corr")
        b_ac, a_ac = admit_acc(items), admit_acc(corr, "pred_corr")
        print(f"{tag:<30}{b_r:>10.3f}{a_r:>10.3f}{b_a*100:>9.2f}%{a_a*100:>9.2f}%"
              f"{b_ac*100:>9.2f}%{a_ac*100:>9.2f}%")
        res[tag] = {"ratio_before": round(b_r, 4), "ratio_after": round(a_r, 4),
                    "ape_before": round(b_a, 4), "ape_after": round(a_a, 4),
                    "acc_before": round(b_ac, 4), "acc_after": round(a_ac, 4),
                    "seg_mask": list(mask) if isinstance(mask, set) else mask,
                    "shrink": shrink}
    report["part1"] = res
    report["coef_2026_usable"] = {
        "seg": [round(v, 4) if v else None for v in seg_pool],
        "clinical": round(med_pool, 4) if med_pool else None,
        "source_years": [2024, 2025],
    }
    return seg_pool, med_pool


def part2(con, seg_pool, med_pool, report):
    """环节 2：10 名考生对照（把校正接进推荐流程）。"""
    import volunteer_recommend as VR
    from volunteer_pool import Candidate

    print()
    print("=" * 108)
    print("环节 2 · 10 名考生对照（校正接进推荐流程）")
    print("=" * 108)

    # 校正只作用于推荐流程里的预测三元组。
    # 做法：在推荐模块拿到 Forecast 之后，按「预测位次段 + 临床医学」缩放
    # pred 与 band（band 同比例缩放，保持带宽相对宽度不变）。
    orig_to_forecast = VR._to_forecast

    def make_patch(mode, shrink):
        seg_pool_l = seg_pool
        med_pool_l = med_pool

        def patched(c):
            f = orig_to_forecast(c)
            if f is None:
                return None
            k = 1.0
            si = seg_index(f.pred_rank)
            if mode in ("seg", "both") and seg_pool_l[si] is not None:
                k *= 1 + (seg_pool_l[si] - 1) * shrink
            if mode in ("clinical", "both") and med_pool_l is not None:
                nm = getattr(c, "enroll_name", "") or ""
                if any(x in nm for x in CLINICAL_KEYS):
                    k *= 1 + (med_pool_l - 1) * shrink
            if abs(k - 1) < 1e-12:
                return f
            from volunteer_plan import Forecast
            return Forecast(
                lineage_key=f.lineage_key, target_year=f.target_year,
                pred_rank=f.pred_rank * k, band_lo=f.band_lo * k,
                band_hi=f.band_hi * k, adj_ranks=f.adj_ranks,
                hist_years=f.hist_years, volatility=f.volatility,
                volatility_source=f.volatility_source, method=f.method + "+bias")
        return patched

    import profiles10 as P

    def run_all(mode, shrink):
        VR._to_forecast = make_patch(mode, shrink)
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
                per_tier = {}
                for r in rows:
                    t = r["tier"]
                    a = per_tier.setdefault(t, [0, 0])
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
                    "hit_real": real[hit["program_id"]] if hit else None,
                    "tiers": res["summary"]["by_tier"],
                    "per_tier_ok": {t: {"n": v[0], "ok": v[1]} for t, v in per_tier.items()},
                })
            return out
        finally:
            VR._to_forecast = orig_to_forecast

    base = run_all("none", 0.0)
    variants = {
        "仅0–1k段 shrink=0.5": ("seg", 0.5),
        "仅临床医学 shrink=0.75": ("clinical", 0.75),
        "仅临床医学 shrink=0.5": ("clinical", 0.5),
    }
    results = {"基线（不校正）": base}
    for tag, (mode, shrink) in variants.items():
        results[tag] = run_all(mode, shrink)

    print(f"{'方案':<26}" + "".join(f"{'P' + str(p['id']):>9}" for p in P.PROFILES)
          + f"{'改善人数':>10}")
    print("-" * 108)
    for tag, rows in results.items():
        line = f"{tag:<26}"
        for r in rows:
            line += f"{str(r['hit_no']):>9}"
        base_map = {r["id"]: r for r in base}
        better = sum(1 for r in rows
                     if r["hit_no"] is not None and base_map[r["id"]]["hit_no"] is not None
                     and r["hit_no"] < base_map[r["id"]]["hit_no"])
        worse = sum(1 for r in rows
                    if r["hit_no"] is not None and base_map[r["id"]]["hit_no"] is not None
                    and r["hit_no"] > base_map[r["id"]]["hit_no"])
        line += f"{better}↑/{worse}↓{'':>4}"
        print(line)

    print()
    print("  逐人明细（基线 vs 各方案）：")
    for i, b in enumerate(base):
        print(f"    P{b['id']}（位次 {b['rank']}）基线 #{b['hit_no']} {b['hit_tier']} "
              f"{b['hit_school']} {b['hit_major']}")
        for tag, rows in results.items():
            if tag == "基线（不校正）":
                continue
            r = rows[i]
            mark = ""
            if r["hit_no"] is not None and b["hit_no"] is not None:
                if r["hit_no"] < b["hit_no"]:
                    mark = "  ← 前移"
                elif r["hit_no"] > b["hit_no"]:
                    mark = "  ← 后退"
            print(f"        {tag:<26} #{r['hit_no']} {r['hit_tier']} "
                  f"{r['hit_school']} {r['hit_major']}{mark}")

    # 全局各档兑现率
    print()
    print("  各档实际录取率（10 人合计）：")
    for tag, rows in results.items():
        agg = defaultdict(lambda: [0, 0])
        for r in rows:
            for t, v in r["per_tier_ok"].items():
                agg[t][0] += v["n"]
                agg[t][1] += v["ok"]
        line = f"    {tag:<26}"
        for t in ("冲", "稳", "保"):
            n, ok = agg[t]
            line += f"  {t}:{(ok/n*100 if n else 0):>5.1f}%({n})"
        print(line)
    report["part2"] = {tag: [{k: v for k, v in r.items()} for r in rows]
                        for tag, rows in results.items()}
    return results


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sim", action="store_true", help="同时跑 10 名考生对照")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    report: dict = {}
    seg_pool, med_pool = part1(con, report)
    if args.sim:
        part2(con, seg_pool, med_pool, report)

    print()
    print("=" * 108)
    print("环节 3 · 决策")
    print("=" * 108)
    best = None
    for tag, r in report["part1"].items():
        ratio_ok = abs(r["ratio_after"] - 1) < abs(r["ratio_before"] - 1) - 0.002
        ape_ok = r["ape_after"] <= r["ape_before"] + 0.002
        acc_ok = r["acc_after"] >= r["acc_before"] - 0.001
        all_ok = ratio_ok and ape_ok and acc_ok
        print(f"  {tag:<30} 比值{'✓' if ratio_ok else '✗'} "
              f"APE{'✓' if ape_ok else '✗'} 判别{'✓' if acc_ok else '✗'}"
              f"  → {'通过' if all_ok else '不通过'}")
        if all_ok and best is None:
            best = tag
    if args.sim and "part2" in report:
        print()
        base = {r["id"]: r for r in report["part2"]["基线（不校正）"]}
        for tag, rows in report["part2"].items():
            if tag == "基线（不校正）":
                continue
            better = sum(1 for r in rows
                         if r["hit_no"] is not None and base[r["id"]]["hit_no"] is not None
                         and r["hit_no"] < base[r["id"]]["hit_no"])
            worse = sum(1 for r in rows
                        if r["hit_no"] is not None and base[r["id"]]["hit_no"] is not None
                        and r["hit_no"] > base[r["id"]]["hit_no"])
            print(f"  {tag:<30} 考生改善 {better} 人 / 变差 {worse} 人")
    print()
    if best:
        print(f"  统计上通过的方案：{best}")
        print("  → 仍需看环节 2 的考生对照结果再决定是否进生产。")
    else:
        print("  ❌ 没有方案在「无泄漏系数 + 三条判据」下通过")
        print("  → 不改预测层数值。改为把「稳档历史兑现率约 55%」如实写进界面，")
        print("    让用户看到真实兑现率，而不是靠一个只在回测里好看的系数")
        print("    假装「稳」很可靠。")

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
