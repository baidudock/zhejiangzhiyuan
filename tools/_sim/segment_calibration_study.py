#!/usr/bin/env python3
"""检验冲稳保系数是否考虑同分段密度（位次密度/分数宽度/计划数）：无泄漏滚动回测。

* 训练误差：只用 ≤hy 的年份预测 hy（hy=2024, 2025），分全局与分 pred_rank 段统计
  位次比误差 actual/pred 与等效分差误差 actual_score - pred_score 的分位数。
* 样本外评估：用同样规则得到 2026 预测 pred_rank（只用 ≤2025 数据），对照 2026 实际
  min_rank，在考生位次网格 R 上分别按 4 种口径划冲/稳/保，看各段位次段的真实兑现率。
"""
from __future__ import annotations

import bisect
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "etl"))
from volunteer_engine import (  # noqa: E402
    HistPoint, forecast_lineage, load_control_lines, load_score_rank_indexes)

DB = ROOT / "data" / "gaokao.db"
BINS = [(0, 2000, "<2千"), (2000, 5000, "2千–5千"), (5000, 10000, "5千–1万"),
        (10000, 20000, "1万–2万"), (20000, 35000, "2万–3.5万"), (35000, 55000, "3.5万–5.5万"),
        (55000, 80000, "5.5万–8万"), (80000, 110000, "8万–11万"), (110000, 145000, "11万–14.5万"),
        (145000, 10**9, "14.5万+")]


def pct(vals: list[float], q: float) -> float:
    s = sorted(vals)
    if not s:
        return 1.0
    pos = q * (len(s) - 1)
    lo, hi = int(pos), min(len(s) - 1, int(pos) + 1)
    return s[lo] * (1 - (pos - lo)) + s[hi] * (pos - lo)


def bin_idx(p: float) -> int:
    for i, (lo, hi, _) in enumerate(BINS):
        if lo <= p < hi:
            return i
    return len(BINS) - 1


def main() -> None:
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)

    # 一分一段：rank -> score 精确表（普通类）
    sr: dict[int, list[tuple[int, int]]] = {}
    for y in (2023, 2024, 2025, 2026):
        sr[y] = con.execute(
            "SELECT score, cumulative FROM admit_score_rank WHERE year=? AND category='普通类' "
            "ORDER BY cumulative ASC", (y,)).fetchall()
    def score_at(y: int, rank: float) -> int:
        rows = sr[y]
        i = bisect.bisect_left([c for _, c in rows], rank)
        if i >= len(rows):
            return rows[-1][0]
        return rows[i][0]

    sql = """
        SELECT p.lineage_key, ar.year, ar.min_score, ar.min_rank
          FROM core_program p
          JOIN admit_record ar ON ar.program_id = p.program_id
         WHERE ar.batch = '一段' AND ar.min_rank IS NOT NULL AND ar.min_score IS NOT NULL
           AND ar.record_id NOT IN (SELECT record_id FROM v_admit_one_placeholder)
           AND ar.min_rank >= 1
         ORDER BY ar.year
    """
    hist: dict[str, dict[int, HistPoint]] = {}
    for lk, y, ms, mr in con.execute(sql):
        hist.setdefault(lk, {})[int(y)] = HistPoint(int(y), float(ms), float(mr))

    # hy -> list of dict(pred, actual, ratio, ps2026_equiv_or_hy_score, ds)
    recs: dict[int, list[dict]] = {}
    for hy in (2024, 2025, 2026):
        out = []
        for lk, byyear in hist.items():
            actual = byyear.get(hy)
            if actual is None or not actual.min_rank:
                continue
            pts = [p for y2, p in sorted(byyear.items()) if y2 <= hy]
            f = forecast_lineage(pts, hy, lines, idx, point="last")
            if f is None or f.hist_years == 0 or f.pred_rank <= 0:
                continue
            ps_hy = score_at(hy, f.pred_rank)
            out.append({"pred": f.pred_rank, "actual": float(actual.min_rank),
                        "ratio": actual.min_rank / f.pred_rank,
                        "pred_s": float(ps_hy), "act_s": float(actual.min_score),
                        "ds": float(actual.min_score) - float(ps_hy)})
        recs[hy] = out
        print(f"hy={hy} non-proxy samples={len(out)} global ratio p05/p25 = "
              f"{pct([r['ratio'] for r in out],0.05):.4f}/{pct([r['ratio'] for r in out],0.25):.4f}", flush=True)

    # 训练（2024+2025）全局 & 分段系数
    train = recs[2024] + recs[2025]
    qs_g = pct([r["ratio"] for r in train], 0.05)
    qst_g = pct([r["ratio"] for r in train], 0.25)
    ds75_g = pct([r["ds"] for r in train], 0.75)   # 稳/冲分界（dscore 越大越难）
    ds95_g = pct([r["ds"] for r in train], 0.95)   # 保/稳分界

    seg_ratio_q: dict[str, list[float]] = {}
    seg_ds_q: dict[str, list[float]] = {}
    for i, (_, _, lab) in enumerate(BINS):
        sub = [r for r in train if bin_idx(r["pred"]) == i]
        seg_ratio_q[lab] = [pct([r["ratio"] for r in sub], 0.05), pct([r["ratio"] for r in sub], 0.25), len(sub)]
        seg_ds_q[lab] = [pct([r["ds"] for r in sub], 0.75), pct([r["ds"] for r in sub], 0.95), len(sub)]
        print(f"训练段 {lab:10s} n={len(sub):5d} 位次比p05/p25={seg_ratio_q[lab][0]:.3f}/{seg_ratio_q[lab][1]:.3f} "
              f"分差p75/p95={seg_ds_q[lab][0]:+.1f}/{seg_ds_q[lab][1]:+.1f}分", flush=True)

    # 2026 评估集：pred_s 用 2026 一分一段换算等效分（保证与考生分同尺度）
    ev = []
    for r in recs[2026]:
        ps26 = float(score_at(2026, r["pred"]))
        ev.append({"pred": r["pred"], "actual": r["actual"], "pred_s": ps26})

    # 4 种口径（给定 R 都能化成 pred 或 pred_s 的区间）
    # 返回 (稳 pred 下界, 稳 pred 上界, 保 pred 下界) —— 即 pred >= 保下界 为保，稳下界 < pred <= 保下界 为稳
    def bands_for(R: float, scheme: str):
        s_c = score_at(2026, R)
        if scheme == "global_ratio":
            return (R / qst_g, R / qs_g, R / qs_g)
        if scheme == "seg_ratio":
            i = bin_idx(R)
            qs, qst, _ = seg_ratio_q[BINS[i][2]]
            return (R / qst, R / qs, R / qs)
        if scheme == "global_ds":
            # s_c - s_pred >= ds95 → s_pred <= s_c - ds95 为保；ds75 <= s_c - s_pred < ds95 为稳
            bao_p = s_c - ds95_g
            wen_hi = s_c - ds75_g  # s_pred 大于此值则进冲（分数差不足）
            return (wen_hi, bao_p, bao_p)  # 用 pred_s 比较时调用方走 s_pred
        raise ValueError(scheme)

    # 用前缀和干净实现所有口径
    def eval_scheme(scheme: str):
        use_score = (scheme == "global_ds")
        arr = sorted(ev, key=lambda r: r["pred_s"] if use_score else r["pred"])
        keys = [r["pred_s"] if use_score else r["pred"] for r in arr]
        acts = [r["actual"] for r in arr]
        Rs = [r for r in range(500, 10001, 250)] + [r for r in range(10500, 181001, 2500)]
        agg = {i: {"冲n": 0, "冲ok": 0, "稳n": 0, "稳ok": 0, "保n": 0, "保ok": 0,
                   "稳池<20的R数": 0, "保池<10的R数": 0, "nR": 0} for i in range(len(BINS))}
        for R in Rs:
            bi = bin_idx(R)
            a = agg[bi]
            a["nR"] += 1
            pref = [0] * (len(acts) + 1)
            s = 0
            for j, av in enumerate(acts):
                if av >= R:
                    s += 1
                pref[j + 1] = s
            if not use_score:
                qs, qst = (qs_g, qst_g) if scheme == "global_ratio" else seg_ratio_q[BINS[bi][2]][:2]
                # 位次轴（pred 越小越难）：冲 [0, c_end)，稳 [c_end, w_end)，保 [w_end, n)
                c_end = bisect.bisect_right(keys, R / qst)
                w_end = bisect.bisect_right(keys, R / qs)
                c_s, c_e = 0, c_end
                w_s, w_e = c_end, w_end
                b_s, b_e = w_end, len(keys)
            else:
                s_c = score_at(2026, R)
                # 分数轴（s_pred 越小越易）：保 [0, b_e)，稳 [b_e, w_e)，冲 [w_e, n)
                b_e = bisect.bisect_right(keys, s_c - ds95_g)
                w_e = bisect.bisect_right(keys, s_c - ds75_g)
                b_s = 0
                w_s = b_e
                c_s, c_e = w_e, len(keys)
            a["冲n"] += c_e - c_s
            a["冲ok"] += pref[c_e] - pref[c_s]
            a["稳n"] += w_e - w_s
            a["稳ok"] += pref[w_e] - pref[w_s]
            a["保n"] += b_e - b_s
            a["保ok"] += pref[b_e] - pref[b_s]
            w_cnt = w_e - w_s
            b_cnt = b_e - b_s
            if w_cnt < 20:
                a["稳池<20的R数"] += 1
            if b_cnt < 10:
                a["保池<10的R数"] += 1
        return {BINS[i][2]: v for i, v in agg.items()}

    out = {"global_train_qs": qs_g, "global_train_qst": qst_g,
           "ds75_g": ds75_g, "ds95_g": ds95_g,
           "seg_ratio_train": seg_ratio_q, "seg_ds_train": seg_ds_q, "eval_2026": {}}
    for sc in ("global_ratio", "seg_ratio", "global_ds"):
        out["eval_2026"][sc] = eval_scheme(sc)
        print(f"\n=== 2026 样本外：{sc} ===", flush=True)
        print("考生位次段 | 冲兑现率 | 稳兑现率(目标75-95%) | 保兑现率(目标≥95%) | 稳池<20占比 | 保池<10占比")
        for _, _, lab in BINS:
            v = out["eval_2026"][sc][lab]
            cr = 100 * v["冲ok"] / v["冲n"] if v["冲n"] else 0
            wr = 100 * v["稳ok"] / v["稳n"] if v["稳n"] else 0
            br = 100 * v["保ok"] / v["保n"] if v["保n"] else 0
            print(f"{lab:10s} | {cr:6.1f}% | {wr:6.1f}% (n={v['稳n']:7d}) | {br:6.1f}% (n={v['保n']:7d}) | "
                  f"{100*v['稳池<20的R数']/v['nR']:5.0f}% | {100*v['保池<10的R数']/v['nR']:5.0f}%")

    (ROOT / "output" / "segment_calibration_study.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
