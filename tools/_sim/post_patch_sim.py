#!/usr/bin/env python3
"""落地后 100 画像对照模拟（只读，不写库）。

测试对象是**生产推荐引擎自身**的输出口径（含顶段防断层、底部防伪保、内置 S0–S3
补充包、apply_supplement A/B 两档采纳），不再用脚本内临时复制版补充逻辑。

答案口径：2026 一段 admit_record.min_rank 非空原值；min_rank 为空且 min_score=494
的一段未投满行按一段线累计位次（184,816）可录计（与文档 58/59 口径一致，另单列纯非空口径）。
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools" / "_sim"))

import volunteer_recommend as R  # noqa: E402
import profiles100 as P  # noqa: E402

CONFIGS = [
    ("8/34/38 稳为主", {"冲": 8, "稳": 34, "保": 38}),
    ("16/40/24 (2:5:3)", {"冲": 16, "稳": 40, "保": 24}),
    ("24/40/16 (3:5:2)", {"冲": 24, "稳": 40, "保": 16}),
]
ORIG_MISS_IDS = {8, 10, 80, 88, 89, 90, 98, 99, 100}


def line_info(con: sqlite3.Connection) -> tuple[int, int]:
    r = con.execute(
        "SELECT score, rank_at FROM admit_control_line WHERE year=2026 AND line_name='一段线'"
    ).fetchone()
    return int(r[0]), int(r[1])


def load_actual_eff(con: sqlite3.Connection, line_rank: int) -> tuple[dict[str, int], dict[str, int]]:
    eff, pure = {}, {}
    for pid, mr, ms in con.execute(
            "SELECT program_id, min_rank, min_score FROM admit_record WHERE year=2026 AND batch='一段'"):
        if mr is not None:
            eff[pid] = int(mr)
            pure[pid] = int(mr)
        elif ms == 494:
            eff[pid] = line_rank
    return eff, pure


def hit_eval(rows, rank: int, actual: dict[str, int], s: float = 1.0) -> dict:
    for i, r in enumerate(rows, 1):
        a = actual.get(r["program_id"])
        if a is not None and a * s >= rank:
            return {"hit": 1, "no": i, "tier": r["tier"],
                    "waste": int(round(a * s)) - rank, "school": r["school"],
                    "major": r["major"], "supp_level": r.get("supp_level"),
                    "adopted": bool(r.get("adopted"))}
    return {"hit": 0, "no": None, "tier": None, "waste": None,
            "school": None, "major": None, "supp_level": None, "adopted": False}


def summarize(recs: list[dict], tag: str) -> dict:
    import statistics
    n = len(recs)
    out = {}
    for sname in ("s1", "s95", "s90"):
        out[f"miss_{sname}"] = sum(1 for r in recs if not r[f"{tag}_{sname}"]["hit"])
    hits = [r[f"{tag}_s1"] for r in recs if r[f"{tag}_s1"]["hit"]]
    w = sorted(h["waste"] for h in hits)
    out.update({
        "hit16": sum(1 for h in hits if h["no"] <= 16),
        "hit32": sum(1 for h in hits if h["no"] <= 32),
        "hit48": sum(1 for h in hits if h["no"] <= 48),
        "w_med": int(statistics.median(w)) if w else None,
        "w_p90": w[int(round(0.9 * (len(w) - 1)))] if w else None,
        "hit_tiers": {t: sum(1 for h in hits if h["tier"] == t) for t in ("冲", "稳", "保")},
        "n_mean": round(sum(r[f"{tag}_n"] for r in recs) / n, 1),
    })
    return out


def run_group(task):
    _, profiles = task
    t0 = time.time()
    con = sqlite3.connect(f"file:{P.DB.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    _, lr = line_info(con)
    eff, pure = load_actual_eff(con, lr)
    results = []
    for p in profiles:
        for cname, q in CONFIGS:
            res = R.recommend(con, rank=p["rank"], subjects=p["subjects"], gender=p["gender"],
                              interests=p["interests"], provinces=p["provinces"],
                              cities=p["cities"], quota=dict(q))
            mrows = res["rows"]
            supp = res["supplement"]
            ad = res["admission"]
            # 红线自检：主表/补充包性别违规、伪保必须为 0
            g_bad = sum(1 for r in mrows + supp
                        if p["gender"] == "男" and "(限女)" in (r["major"] or ""))
            pseudo_bao = sum(1 for r in mrows if r["tier"] == "保"
                             and r["pred_score"] < res["tier_patch"]["line_score"])
            rows_a = R.apply_supplement(mrows, supp, "A")
            rows_b = R.apply_supplement(mrows, supp, "B", non_chong_target=40)
            row = {
                "id": p["id"], "band": p["band"], "rank": p["rank"], "config": cname,
                "main_total": res["total"], "main_nonchong": ad["non_chong"],
                "main_nonproxy_bao": ad["nonproxy_bao"], "ad_level": ad["level"],
                "pseudo_safe_removed": res["tier_patch"]["pseudo_safe_removed"],
                "steady_expand": res["tier_patch"]["steady_expand"],
                "g_bad": g_bad, "pseudo_bao": pseudo_bao,
            }
            for tag, rw in (("main", mrows), ("A", rows_a), ("B", rows_b)):
                row[f"{tag}_n"] = len(rw)
                row[f"{tag}_nonchong"] = sum(1 for r in rw if r["tier"] != "冲")
                for s, sn in ((1.0, "s1"), (0.95, "s95"), (0.90, "s90")):
                    row[f"{tag}_{sn}"] = hit_eval(rw, p["rank"], eff, s)
            results.append(row)
    print(f"group done ({len(profiles)} profiles) in {time.time()-t0:.0f}s", flush=True)
    con.close()
    return results


def main():
    t0 = time.time()
    profs = P.make_profiles(len(P.BANDS))
    groups = defaultdict(list)
    for p in profs:
        groups[(tuple(p["subjects"]), p["gender"])].append(p)
    all_rows = []
    with ProcessPoolExecutor(max_workers=4) as ex:
        for chunk in ex.map(run_group, [(k, v) for k, v in groups.items()]):
            all_rows.extend(chunk)
    out_path = ROOT / "output" / "post_patch_sim.json"
    out_path.write_text(json.dumps({"records": all_rows}, ensure_ascii=False), encoding="utf-8")
    print(f"\n=== 落地后 100 画像对照（{time.time()-t0:.0f}s）===")
    for cn, _ in CONFIGS:
        sub = [r for r in all_rows if r["config"] == cn]
        print(f"\n配置 {cn}: 红灯人数 {sum(1 for r in sub if r['ad_level']=='red')} / 黄灯 {sum(1 for r in sub if r['ad_level']=='yellow')} / 非冲均值 {sum(r['main_nonchong'] for r in sub)/100:.1f} / 性别违规 {sum(r['g_bad'] for r in sub)} / 伪保 {sum(r['pseudo_bao'] for r in sub)}")
        for tag, label in (("main", "主表原样"), ("A", "采纳A只填空位"), ("B", "采纳B非冲补40")):
            s = summarize(sub, tag)
            print(f"  {label:12s}: 落榜(s1/s95/s90)={s['miss_s1']}/{s['miss_s95']}/{s['miss_s90']}  前16/32/48={s['hit16']}/{s['hit32']}/{s['hit48']}  浪费中位/P90={s['w_med']}/{s['w_p90']}  落点冲稳保={s['hit_tiers']}")
    base = [r for r in all_rows if r["config"] == CONFIGS[0][0]]
    print("\n原 9 名落榜生在默认 8/34/38 下的去向：")
    for r in sorted([x for x in base if x["id"] in ORIG_MISS_IDS], key=lambda x: x["id"]):
        print(f"  P{r['id']:03d} 主表落榜={not r['main_s1']['hit']} 非冲={r['main_nonchong']} | 采纳A: hit={r['A_s1']['hit']} {r['A_s1']['school']} {r['A_s1']['major']} no={r['A_s1']['no']} | 采纳B: hit={r['B_s1']['hit']} {r['B_s1']['school']} {r['B_s1']['major']} no={r['B_s1']['no']} 档={r['B_s1']['tier']} 来源={r['B_s1']['supp_level']} s95落榜={not r['B_s95']['hit']}")


if __name__ == "__main__":
    main()
