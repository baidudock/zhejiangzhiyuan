#!/usr/bin/env python3
"""100 画像 × 位次分层 × 多配额：80 志愿推荐模拟（只读，不写库）。

口径
----
* 考生 = 2026 届：预测以 2025 年为主、2024/2023 为辅（引擎 `YEAR=2026`、
  `PREV_YEARS=(2025, 2024, 2023)`，点估计取最近一年 2025 调整后位次，
  2024/2023 用于波动带；见 `etl/volunteer_engine.forecast_lineage`）。
* 答案 = 2026 年一段实际投档线（`admit_record` 2026 一段 min_rank，空值/占位不计）。
* 投档规则 = 浙江 1:1 平行志愿：按志愿顺序找第一条「实际投档位次 ≥ 考生位次」的志愿，
  即被该志愿录取；80 条都找不到即落榜。
* 画像：10 个位次段 × 每段 10 人 = 100 人。
    - 选考 4 种组合轮转（物化生 / 物化技 / 物化地 / 物技地），性别交替；
    - 兴趣 5 档轮转（all5 / tech4 / tech3 / cs_ai_med / cs_ai，每档都含计算机）；
    - 地域 3 档：每段 7 人不限、1 人近程（浙沪苏）、1 人沪宁杭、1 人省内或北上广深（按段奇偶交替）。

四个指标（按配额对比）
----------------------
  ① 前 16 / 32 / 48 条命中数（命中序号 ≤ N 的画像数）
  ② 命中位次与考生位次的差（浪费位次 = 命中志愿 2026 实际 min_rank − 考生位次）
  ③ 落榜率（80 条全未命中）
  ④ 保档兜底层级（命中落在保档时，是保内第几个；L1 1–10 / L2 11–25 / L3 26–末位含安全垫）

跑法
----
  python tools/_sim/profiles100.py                 # 全量 100 画像 × 6 配额
  python tools/_sim/profiles100.py --bands 1       # 只跑第 1 个位次段（10 人，冒烟）
  python tools/_sim/profiles100.py --out output/sim100_quota_sweep.json
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools"))
import volunteer_recommend as R  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
YEAR = 2026
BATCH = "一段"

BANDS: list[tuple[int, int, str]] = [
    (500, 2000, "500–2,000"),
    (2000, 5000, "2,000–5,000"),
    (5000, 10000, "5,000–10,000"),
    (10000, 20000, "10,000–20,000"),
    (20000, 35000, "20,000–35,000"),
    (35000, 55000, "35,000–55,000"),
    (55000, 80000, "55,000–80,000"),
    (80000, 110000, "80,000–110,000"),
    (110000, 145000, "110,000–145,000"),
    (145000, 184000, "145,000–184,000"),
]

SUBJECT_COMBOS = [
    ("物理", "化学", "生物"),
    ("物理", "化学", "技术"),
    ("物理", "化学", "地理"),
    ("物理", "技术", "地理"),
]
INTEREST_PATTERNS = [
    ("all5", ["计算机", "大数据", "人工智能", "互联网金融", "临床医学"]),
    ("tech4", ["计算机", "大数据", "人工智能", "互联网金融"]),
    ("tech3", ["计算机", "大数据", "人工智能"]),
    ("cs_ai_med", ["计算机", "人工智能", "临床医学"]),
    ("cs_ai", ["计算机", "人工智能"]),
]
# 每段 10 人的地域档：i<7 不限；7 近程；8 沪宁杭；9 省内（偶段）/ 北上广深（奇段）
REGION_PATTERNS = {
    7: ("近程", ("浙江", "上海", "江苏"), ()),
    8: ("沪宁杭", (), ("上海", "南京", "杭州")),
    9: ("省内", ("浙江",), ()),
    9.5: ("北上广深", (), ("北京", "广州", "深圳")),
}

# 配额对照：0/40/40 为「不冲」对照；8/34/38 为现行默认；16/32/32 为旧默认
QUOTAS: list[tuple[str, dict[str, int]]] = [
    ("0/40/40", {"冲": 0, "稳": 40, "保": 40}),
    ("4/36/40", {"冲": 4, "稳": 36, "保": 40}),
    ("8/34/38", {"冲": 8, "稳": 34, "保": 38}),
    ("12/32/36", {"冲": 12, "稳": 32, "保": 36}),
    ("16/32/32", {"冲": 16, "稳": 32, "保": 32}),
    ("20/28/32", {"冲": 20, "稳": 28, "保": 32}),
]

SAFE_L1 = 10      # 保内第 1–10 个 → L1
SAFE_L2 = 25      # 保内第 11–25 个 → L2；其余 → L3（含末尾安全垫）


def make_profiles(bands: int) -> list[dict]:
    out = []
    for b in range(bands):
        lo, hi, label = BANDS[b]
        for i in range(10):
            k = b * 10 + i
            rank = int(lo + (hi - lo) * (i + 0.5) / 10)
            if i == 9:
                region = REGION_PATTERNS[9.5] if b % 2 else REGION_PATTERNS[9]
            else:
                region = REGION_PATTERNS.get(i, ("不限", (), ()))
            iname, interests = INTEREST_PATTERNS[i % 5]
            out.append({
                "id": k + 1, "band": b + 1, "band_label": label, "idx": i,
                "rank": rank,
                "subjects": SUBJECT_COMBOS[k % 4],
                # 性别与选考组合解耦（不能再用 k%2：k%4 的奇偶与 k%2 相同，会把
                # 每种选考组合钉死成单一性别），按 k//4 + 段号交替，整体 50/50。
                "gender": "男" if ((k // 4) + b) % 2 == 0 else "女",
                "interest_pattern": iname, "interests": list(interests),
                "region_label": region[0], "provinces": region[1], "cities": region[2],
            })
    return out


def load_actual(con: sqlite3.Connection) -> dict[str, int]:
    rows = con.execute(
        """SELECT program_id, min_rank FROM admit_record
           WHERE year = ? AND batch = ? AND min_rank IS NOT NULL""", (YEAR, BATCH)).fetchall()
    return {r[0]: int(r[1]) for r in rows}


def evaluate(res: dict, actual: dict[str, int], rank: int, quota: dict[str, int]) -> dict:
    rows = res["rows"]
    hit = None
    tier_seen: dict[str, int] = {}
    hit_tier_idx = None
    for r in rows:
        tier_seen[r["tier"]] = tier_seen.get(r["tier"], 0) + 1
        mr = actual.get(r["program_id"])
        if mr is not None and mr >= rank:
            hit = r
            hit_tier_idx = tier_seen[r["tier"]]
            break
    tp = res["summary"]["shortfall"].get("tier_pool") or {}
    # 配额是否真正生效：80 条满额，且每个档位候选数 ≥ 该档配额
    binding = (res["total"] == 80
               and all(tp.get(t, 0) >= quota.get(t, 0) for t in ("冲", "稳", "保")))
    rec = {
        "total": res["total"],
        "shortfall": res["summary"]["shortfall"]["reasons"] if res["total"] < 80 else [],
        "tier_pool": {t: tp.get(t, 0) for t in ("冲", "稳", "保")},
        "by_tier": res["summary"]["by_tier"],
        "candidate_count": res["summary"]["candidate_count"],
        "binding": binding,
        "hit": hit is not None,
        "hit_no": None, "hit_tier": None, "hit_tier_idx": None,
        "hit_school": None, "hit_major": None,
        "hit_actual_rank": None, "waste": None, "hit_pred": None, "hit_prob_pct": None,
        "safe_idx": None, "safe_layer": None,
    }
    if hit is not None:
        ar = actual[hit["program_id"]]
        rec.update({
            "hit_no": hit["no"], "hit_tier": hit["tier"], "hit_tier_idx": hit_tier_idx,
            "hit_school": hit["school"], "hit_major": hit["major"],
            "hit_actual_rank": ar, "waste": ar - rank,
            "hit_pred": hit["pred"], "hit_prob_pct": hit["prob_pct"],
        })
        if hit["tier"] == "保":
            rec["safe_idx"] = hit_tier_idx
            rec["safe_layer"] = "L1" if hit_tier_idx <= SAFE_L1 else (
                "L2" if hit_tier_idx <= SAFE_L2 else "L3")
    return rec


def pct(a: int, b: int) -> float:
    return round(100.0 * a / b, 1) if b else 0.0


def median(xs: list[int]) -> int | None:
    return int(statistics.median(xs)) if xs else None


def p90(xs: list[int]) -> int | None:
    if not xs:
        return None
    s = sorted(xs)
    return s[min(len(s) - 1, int(round(0.9 * (len(s) - 1))))]


def summarize(records: list[dict]) -> dict:
    n = len(records)
    hits = [r for r in records if r["hit"]]
    wastes = [r["waste"] for r in hits if r["waste"] is not None]
    tiers = {t: sum(1 for r in hits if r["hit_tier"] == t) for t in ("冲", "稳", "保")}
    safe_hits = [r for r in hits if r["hit_tier"] == "保"]
    layers = {k: sum(1 for r in safe_hits if r["safe_layer"] == k) for k in ("L1", "L2", "L3")}
    probs = [r["hit_prob_pct"] for r in hits if r["hit_prob_pct"] is not None]
    return {
        "n": n,
        "n_full": sum(1 for r in records if r["total"] == 80),
        "n_binding": sum(1 for r in records if r["binding"]),
        "hit_any": len(hits),
        "miss": n - len(hits),
        "miss_rate_pct": pct(n - len(hits), n),
        "hit16": sum(1 for r in hits if r["hit_no"] <= 16),
        "hit32": sum(1 for r in hits if r["hit_no"] <= 32),
        "hit48": sum(1 for r in hits if r["hit_no"] <= 48),
        "hit16_pct": pct(sum(1 for r in hits if r["hit_no"] <= 16), n),
        "hit32_pct": pct(sum(1 for r in hits if r["hit_no"] <= 32), n),
        "hit48_pct": pct(sum(1 for r in hits if r["hit_no"] <= 48), n),
        "hit_no_median": median([r["hit_no"] for r in hits if r["hit_no"]]),
        "waste_median": median(wastes),
        "waste_mean": round(sum(wastes) / len(wastes), 1) if wastes else None,
        "waste_p90": p90(wastes),
        "hit_tiers": tiers,
        "safe_hits": len(safe_hits),
        "safe_layers": layers,
        "safe_idx_median": median([r["safe_idx"] for r in safe_hits if r["safe_idx"]]),
        "safe_idx_max": max([r["safe_idx"] for r in safe_hits if r["safe_idx"]], default=None),
        "hit_prob_median": median(probs),
    }


def row_line(name: str, s: dict) -> str:
    return " | ".join(str(x) for x in (
        name, s["miss"], s["hit16"], s["hit32"], s["hit48"],
        s["waste_median"], s["waste_mean"], s["waste_p90"],
        f"{s['hit_tiers']['冲']}/{s['hit_tiers']['稳']}/{s['hit_tiers']['保']}",
        f"{s['safe_layers']['L1']}/{s['safe_layers']['L2']}/{s['safe_layers']['L3']}",
        f"{s['safe_idx_median']}/{s['safe_idx_max']}",
        f"{s['n_full']}/{s['n_binding']}",
    ))


HEAD = ("配额", "落榜", "前16", "前32", "前48", "浪费中位", "浪费均值", "浪费P90",
        "命中冲/稳/保", "保兜底 L1/L2/L3", "保内序号中位/最大", "满80/配额生效")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bands", type=int, default=len(BANDS), help="跑前几个位次段（每段 10 人）")
    ap.add_argument("--out", default=str(ROOT / "output" / "sim100_quota_sweep.json"))
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    actual = load_actual(con)
    profiles = make_profiles(args.bands)
    print(f"profiles={len(profiles)} quotas={len(QUOTAS)} actual_2026={len(actual)}", flush=True)

    # 按（选考, 性别）分组跑：引擎候选池缓存上限 8，组内复用，避免反复重建（每次约 7–10s）
    groups: dict[tuple, list[dict]] = {}
    for p in profiles:
        groups.setdefault((tuple(p["subjects"]), p["gender"]), []).append(p)

    t0 = time.time()
    out = []
    for gi, (key, profs) in enumerate(groups.items(), 1):
        for p in profs:
            for qname, quota in QUOTAS:
                t1 = time.time()
                res = R.recommend(
                    con, rank=p["rank"], subjects=p["subjects"], gender=p["gender"],
                    interests=p["interests"], provinces=p["provinces"], cities=p["cities"],
                    quota=dict(quota))
                ev = evaluate(res, actual, p["rank"], quota)
                out.append({
                    "profile_id": p["id"], "band": p["band"], "band_label": p["band_label"],
                    "rank": p["rank"], "subjects": list(p["subjects"]), "gender": p["gender"],
                    "interest_pattern": p["interest_pattern"], "interests": p["interests"],
                    "region": p["region_label"],
                    "quota_name": qname, "quota": dict(quota), "elapsed": round(time.time() - t1, 2),
                    **ev,
                })
            print(f"[{gi}/{len(groups)}] p{p['id']:03d} rank={p['rank']} done "
                  f"({time.time() - t0:.0f}s)", flush=True)

    # 汇总
    by_quota = {}
    for qname, _ in QUOTAS:
        recs = [r for r in out if r["quota_name"] == qname]
        by_quota[qname] = {
            "overall": summarize(recs),
            "binding_only": summarize([r for r in recs if r["binding"]]),
            "by_band": {BANDS[b - 1][2]: summarize([r for r in recs if r["band"] == b])
                        for b in range(1, args.bands + 1)},
            "by_region": {rg: summarize([r for r in recs if r["region"] == rg])
                          for rg in ("不限", "近程", "沪宁杭", "省内", "北上广深")},
        }
    result = {
        "meta": {
            "year": YEAR, "batch": BATCH,
            "candidate_side": "2026 届考生：预测以 2025 为主、2024/2023 为辅（引擎 YEAR=2026）",
            "truth": "2026 年一段实际投档线（admit_record.min_rank，非空）",
            "profiles": len(profiles), "quotas": [q[0] for q in QUOTAS],
            "bands": [b[2] for b in BANDS[:args.bands]],
            "safe_layers": f"L1 保内 1–{SAFE_L1}；L2 {SAFE_L1 + 1}–{SAFE_L2}；L3 {SAFE_L2 + 1}–末位（含安全垫）",
            "binding_def": "80 条满额且 冲/稳/保 三档候选数均 ≥ 该档配额（配额真正起作用）",
            "elapsed_s": round(time.time() - t0, 1),
        },
        "summary": by_quota,
        "records": out,
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")

    print("\n== 总体（按配额） ==")
    print(" | ".join(HEAD))
    for qname, _ in QUOTAS:
        print(row_line(qname, by_quota[qname]["overall"]))

    print("\n== 仅配额生效画像（满 80 且三档候选足） ==")
    print(" | ".join(HEAD))
    for qname, _ in QUOTAS:
        print(row_line(qname, by_quota[qname]["binding_only"]))

    print("\n== 按位次段（每段 10 人） ==")
    for b in range(1, args.bands + 1):
        label = BANDS[b - 1][2]
        print(f"-- 段 {b}：{label}")
        for qname, _ in QUOTAS:
            print(row_line(qname, by_quota[qname]["by_band"][label]))

    print(f"\n输出：{args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
