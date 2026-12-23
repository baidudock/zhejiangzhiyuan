"""「稳档兑现率只有 51.4%」的成因定位（只读，不写库）。

现象
----
10 名模拟考生合计：冲档 3.5%（85 条）、稳档 51.4%（179 条）、保档 98.9%（183 条）。
用户体感最强的是稳档 —— 说「稳」却只有一半录得上。

★ 先排除一个常见误解
----------------------
「稳档」的定义是：考生位次 R 落在 [band_lo, band_hi] 区间内。这个区间是
**围绕预测位次 pred 的带宽**，不是围绕真实录取线的带宽。带宽来自该专业
**自身实测的年际波动**，所以它天然覆盖不了「预测本身偏了」的那部分误差。

于是问题可以拆成两个独立的因子：
    兑现率 = P(真实线落在带内 | R 在带内) × P(考生够得着真实线 | …)
若预测有系统性偏移（real/pred > 1），则带整体偏乐观，兑现率必然 <100%。

本工具要拆清楚：
    1. 兑现率低，主要是「带宽太窄」还是「预测偏移」造成的？
       → 用**同一批专业**做反事实对照：把 pred 换成真实线（oracle），
         带宽保持不变，看兑现率变成多少。
    2. 带宽够宽的话，兑现率能到多少？（用真实线反推带宽）
    3. 结论落到产品动作上。

★ 反事实（oracle）只用于诊断，绝不进生产
    真实录取线是考生填完志愿才知道的东西。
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
SEG_EDGES = (0, 1000, 3000, 8000, 20000, 50000, 10 ** 9)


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
            "pred": f.pred_rank, "lo": f.band_lo, "hi": f.band_hi,
            "actual": float(actual.min_rank),
            "seg": seg_index(f.pred_rank),
            "vol": f.volatility,
        })
    return out


def tier(r: float, lo: float, hi: float) -> str:
    if r < lo:
        return "保"
    if r <= hi:
        return "稳"
    return "冲"


def realize(items, key_lo="lo", key_hi="hi", key_act="actual", grid=None):
    """各档的实际兑现率。"""
    if grid is None:
        acts = sorted(int(i["actual"]) for i in items)
        lo, hi = acts[0], acts[-1]
        grid = sorted({int(lo * ((hi / lo) ** (k / 59))) for k in range(60)})
    per = {"保": [0, 0], "稳": [0, 0], "冲": [0, 0]}
    for it in items:
        for r in grid:
            t = tier(r, it[key_lo], it[key_hi])
            per[t][1] += 1
            if r < it[key_act]:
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
    report: dict = {}

    for y in (2025, 2026):
        items = collect(con, y, lines, idx, hist, names)
        print("=" * 104)
        print(f"目标年 {y}：{len(items)} 个专业")
        print("=" * 104)
        print(f"{'情形':<46}{'保':>16}{'稳':>16}{'冲':>16}")
        print("-" * 104)

        base = realize(items)
        print(f"{'① 现状（pred + 自身波动带）':<46}"
              + "".join(f"{base[t][0]*100:>10.1f}%({base[t][1]})" for t in ("保", "稳", "冲")))

        # ② oracle：pred 换成真实线，带宽保持不变
        #    → 隔离出「预测偏移」这一项的贡献
        o2 = []
        for it in items:
            rel = it["lo"] / it["pred"] if it["pred"] > 0 else 1.0
            reh = it["hi"] / it["pred"] if it["pred"] > 0 else 1.0
            o2.append({**it, "lo": it["actual"] * rel, "hi": it["actual"] * reh})
        r2 = realize(o2)
        print(f"{'② oracle：中心换成真实线，带宽不变':<46}"
              + "".join(f"{r2[t][0]*100:>10.1f}%({r2[t][1]})" for t in ("保", "稳", "冲")))

        # ③ oracle + 带宽加倍
        o3 = []
        for it in items:
            rel = it["lo"] / it["pred"] if it["pred"] > 0 else 1.0
            reh = it["hi"] / it["pred"] if it["pred"] > 0 else 1.0
            mid = (rel + reh) / 2
            half = (reh - rel) / 2
            o3.append({**it, "lo": it["actual"] * (mid - half * 2),
                       "hi": it["actual"] * (mid + half * 2)})
        r3 = realize(o3)
        print(f"{'③ oracle + 带宽 ×2':<46}"
              + "".join(f"{r3[t][0]*100:>10.1f}%({r3[t][1]})" for t in ("保", "稳", "冲")))

        # ④ 现状 + 带宽 ×1.5（中心仍是 pred）
        o4 = []
        for it in items:
            rel = it["lo"] / it["pred"] if it["pred"] > 0 else 1.0
            reh = it["hi"] / it["pred"] if it["pred"] > 0 else 1.0
            mid = (rel + reh) / 2
            half = (reh - rel) / 2
            o4.append({**it, "lo": it["pred"] * (mid - half * 1.5),
                       "hi": it["pred"] * (mid + half * 1.5)})
        r4 = realize(o4)
        print(f"{'④ 现状 + 带宽 ×1.5（中心仍 pred）':<46}"
              + "".join(f"{r4[t][0]*100:>10.1f}%({r4[t][1]})" for t in ("保", "稳", "冲")))

        # ⑤ 现状 + 带宽 ×2
        o5 = []
        for it in items:
            rel = it["lo"] / it["pred"] if it["pred"] > 0 else 1.0
            reh = it["hi"] / it["pred"] if it["pred"] > 0 else 1.0
            mid = (rel + reh) / 2
            half = (reh - rel) / 2
            o5.append({**it, "lo": it["pred"] * (mid - half * 2),
                       "hi": it["pred"] * (mid + half * 2)})
        r5 = realize(o5)
        print(f"{'⑤ 现状 + 带宽 ×2（中心仍 pred）':<46}"
              + "".join(f"{r5[t][0]*100:>10.1f}%({r5[t][1]})" for t in ("保", "稳", "冲")))

        report[str(y)] = {
            "baseline": {t: {"rate": round(base[t][0], 4), "n": base[t][1]} for t in base},
            "oracle_center": {t: {"rate": round(r2[t][0], 4), "n": r2[t][1]} for t in r2},
            "oracle_x2": {t: {"rate": round(r3[t][0], 4), "n": r3[t][1]} for t in r3},
            "pred_x1_5": {t: {"rate": round(r4[t][0], 4), "n": r4[t][1]} for t in r4},
            "pred_x2": {t: {"rate": round(r5[t][0], 4), "n": r5[t][1]} for t in r5},
        }
        print()

    print("=" * 104)
    print("解读")
    print("=" * 104)
    print("  ①→②  稳档兑现率的提升 = 「预测偏移」这一项的贡献")
    print("  ②→③  剩下的缺口 = 「带宽」这一项的贡献")
    print("  ①→⑤  直接放宽带宽能拿到多少（不改预测）")
    print()
    for y in ("2025", "2026"):
        r = report[y]
        print(f"  {y}：稳档 现状 {r['baseline']['稳']['rate']*100:.1f}% → "
              f"oracle中心 {r['oracle_center']['稳']['rate']*100:.1f}% → "
              f"oracle+带宽×2 {r['oracle_x2']['稳']['rate']*100:.1f}% | "
              f"现状+带宽×1.5 {r['pred_x1_5']['稳']['rate']*100:.1f}% / "
              f"×2 {r['pred_x2']['稳']['rate']*100:.1f}%")

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
