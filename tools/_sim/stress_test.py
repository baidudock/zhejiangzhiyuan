#!/usr/bin/env python3
"""基于落盘推荐行的压力测试（不重跑引擎）：

1) 平行志愿数学性质说明：1:1 平行投档下，「录不录得上」只取决于所选 80 行里有没有
   「实际投档位次 ≥ 考生位次」的行（**与顺序无关**）；顺序只决定「被哪一条录取」。
   因此配额对落榜率的影响 = 对「集合冗余度」的影响，对前 N 命中/浪费的影响 = 顺序效应。
2) 系统性偏乐观情景：假设 2026 实际投档位次整体乘以 s（s<1 位次数字变小 = 线更紧），
   对 s ∈ {1.00, 0.97, 0.95, 0.92, 0.90} 重算四项指标（6 配额对比）。
3) 代理预测行拆解兑现率（fixed=已用往年位次校正的代理 vs peer=纯 peer 代理 vs 非代理）。

只读 output/sim100_all_rows.json，输出 output/sim100_stress.json。
"""
from __future__ import annotations

import json
import statistics
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "output"

SAFE_L1, SAFE_L2 = 10, 25


def median(xs):
    return int(statistics.median(xs)) if xs else None


def p90(xs):
    if not xs:
        return None
    s = sorted(xs)
    return s[min(len(s) - 1, int(round(0.9 * (len(s) - 1))))]


def simulate(rec: dict, s: float) -> dict:
    rank = rec["rank"]
    hit = None
    hit_tier_idx = 0
    tcount = 0
    safe_idx = 0
    n_ok_total = 0
    for r in rec["rows"]:
        if r["tier"] == "保":
            safe_idx += 1
        act = r["actual"]
        if act is None:
            continue
        if act * s >= rank:
            n_ok_total += 1
            if hit is None:
                hit = r
                hit_tier_idx = r["tier_idx"]
    waste = (int(round((hit["actual"] or 0) * s)) - rank) if hit is not None else None
    sl = None
    if hit is not None and hit["tier"] == "保":
        sl = "L1" if hit_tier_idx <= SAFE_L1 else ("L2" if hit_tier_idx <= SAFE_L2 else "L3")
    return {"hit": hit is not None, "hit_no": hit["no"] if hit else None,
            "hit_tier": hit["tier"] if hit else None, "waste": waste,
            "safe_layer": sl, "safe_idx": hit_tier_idx if (hit and hit["tier"] == "保") else None,
            "n_ok_rows": n_ok_total}


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    hits = [r for r in rows if r["hit"]]
    w = [r["waste"] for r in hits]
    sl = {k: sum(1 for r in hits if r["safe_layer"] == k) for k in ("L1", "L2", "L3")}
    return {
        "n": n, "miss": n - len(hits), "miss_pct": round(100 * (n - len(hits)) / n, 1) if n else 0,
        "h16": sum(1 for r in hits if r["hit_no"] <= 16),
        "h32": sum(1 for r in hits if r["hit_no"] <= 32),
        "h48": sum(1 for r in hits if r["hit_no"] <= 48),
        "w_med": median(w), "w_mean": round(sum(w) / len(w)) if w else None, "w_p90": p90(w),
        "tiers": {t: sum(1 for r in hits if r["hit_tier"] == t) for t in ("冲", "稳", "保")},
        "safe_layers": sl, "safe_max": max([r["safe_idx"] for r in hits if r["safe_idx"]], default=None),
        "ok_rows_median": median([r["n_ok_rows"] for r in rows]),
    }


def line(name: str, s: dict) -> str:
    return " | ".join(str(x) for x in (
        name, s["miss"], s["h16"], s["h32"], s["h48"], s["w_med"], s["w_mean"], s["w_p90"],
        f"{s['tiers']['冲']}/{s['tiers']['稳']}/{s['tiers']['保']}",
        f"{s['safe_layers']['L1']}/{s['safe_layers']['L2']}/{s['safe_layers']['L3']}",
        s["ok_rows_median"]))


HEAD = ("配额", "落榜", "前16", "前32", "前48", "浪费中位", "浪费均值", "浪费P90",
        "命中冲/稳/保", "保L1/L2/L3", "可录行中位数")


def main() -> int:
    data = json.loads((OUT / "sim100_all_rows.json").read_text(encoding="utf-8"))["records"]
    qnames = ["0/40/40", "4/36/40", "8/34/38", "12/32/36", "16/32/32", "20/28/32"]
    byq = {q: [r for r in data if r["quota_name"] == q] for q in qnames}

    # 固定「稳池>0 且 保池>0」的 77 人也看一遍（排除池枯竭干扰）
    safe77 = {r["profile_id"] for r in byq[qnames[0]] if r["tier_pool"]["稳"] > 0 and r["tier_pool"]["保"] > 0}

    result = {"scenarios": {}, "proxy": {}}
    for s in (1.0, 0.97, 0.95, 0.92, 0.90):
        print(f"\n== 情景：2026 实际位次 × {s}（s<1 线更紧）· 全部 100 人 ==")
        print(" | ".join(HEAD))
        sc = {}
        for q in qnames:
            sub = [simulate(r, s) for r in byq[q]]
            sc[q] = {"all": summarize(sub), "safe77": summarize([r for r, src in zip(sub, byq[q]) if src["profile_id"] in safe77])}
            print(line(q, sc[q]["all"]))
        result["scenarios"][str(s)] = sc

    print("\n== 情景 0.95 收紧 · 仅「稳池>0 且 保池>0」的 77 人 ==")
    print(" | ".join(HEAD))
    for q in qnames:
        sub = [simulate(r, 0.95) for r in byq[q] if r["profile_id"] in safe77]
        result["scenarios"]["0.95"][q]["safe77_only"] = summarize(sub)
        print(line(q, result["scenarios"]["0.95"][q]["safe77_only"]))

    # 代理拆解（用基准 8/34/38 的行集合）
    agg: dict[tuple, list[int]] = defaultdict(lambda: [0, 0])
    for rec in byq["8/34/38"]:
        rk = rec["rank"]
        for r in rec["rows"]:
            k = (r["tier"], r["pk"])
            agg[k][0] += 1
            if r["actual"] is not None and r["actual"] >= rk:
                agg[k][1] += 1
    print("\n== 代理预测行兑现率（8/34/38 行集合，按 2026 实际） ==")
    for (tier, pk), (n, ok) in sorted(agg.items()):
        print(f"  {tier} {pk:5s} n={n:5d} 兑现率={100*ok/n:.1f}%")
        result["proxy"][f"{tier}_{pk}"] = {"n": n, "rate_pct": round(100 * ok / n, 1)}

    (OUT / "sim100_stress.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n输出：{OUT / 'sim100_stress.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
