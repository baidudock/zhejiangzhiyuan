#!/usr/bin/env python3
"""100 画像：冲稳保比例（含 3:5:2）与「超约束稳保补充包（由考生选择采纳）」模拟。

只读模拟，不写库。多进程按 (选考, 性别) 分组，避免重复建池。
答案口径：2026 一段 admit_record.min_rank（非空）+ min_rank 为空且 min_score=494 的
一段未投满行（按一段线累计位次 184,816 可录计，已验证与纯非空口径落榜名单一致）。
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
from volunteer_plan import HARD_RISK  # noqa: E402

CONFIGS = [
    ("8/34/38·现行", {"冲": 8, "稳": 34, "保": 38}, 3.5),
    ("24/40/16·3:5:2", {"冲": 24, "稳": 40, "保": 16}, 3.5),
    ("20/40/20", {"冲": 20, "稳": 40, "保": 20}, 3.5),
    ("16/44/20", {"冲": 16, "稳": 44, "保": 20}, 3.5),
    ("24/40/16·放宽保宽20", {"冲": 24, "稳": 40, "保": 16}, 20.0),
    ("8/34/38·放宽保宽20", {"冲": 8, "稳": 34, "保": 38}, 20.0),
]

RELATED_KEYWORDS = (
    "电子信息", "通信工程", "自动化", "软件工程", "网络工程", "信息安全",
    "数字媒体", "智能科学", "数据科学", "统计学", "数学与应用数学", "信息与计算科学",
    "物联网", "微电子", "集成电路", "光电信息",
)


def line_rank_2026(con: sqlite3.Connection) -> int:
    return int(con.execute(
        "SELECT cumulative FROM admit_score_rank WHERE year=2026 AND category='普通类' AND score=494"
    ).fetchone()[0])


def load_actual_eff(con: sqlite3.Connection, line_rank: int) -> dict[str, int]:
    out = {}
    for pid, mr, ms in con.execute(
            "SELECT program_id, min_rank, min_score FROM admit_record WHERE year=2026 AND batch='一段'"):
        if mr is not None:
            out[pid] = int(mr)
        elif ms == 494:
            out[pid] = line_rank
    return out


def base_filter(con, c, f, schools, provs, cts, narrow, allow_private=False):
    cs = schools.get(c.school_id) or {
        "name": c.school_name, "province": "", "city": "", "is_985": 0,
        "is_211": 0, "is_dfc": 0, "ownership": "公办"}
    if not allow_private and cs["ownership"] != "公办":
        return None
    if "中外合作" in (c.enroll_name or "") or "合作办学" in (c.enroll_name or ""):
        return None
    if not R._in_region(cs, provs, cts, narrow):
        return None
    flags = c.risk_flags or ()
    if any(x.split(":")[0] in HARD_RISK or x.startswith("GENDER_MISS") for x in flags):
        return None
    return cs


def build_supplement(con, p, schools, cal, actual_eff):
    """分级生成超约束稳/保补充候选（全部为非代理、非硬风险、稳或保档）。"""
    rank = p["rank"]
    profile = R.Profile(year=2026, segment="一段", rank_c=rank,
                        subjects=tuple(p["subjects"]), gender=p["gender"], physical={})
    pool = R._get_pool(con, profile, 2026, "一段")
    orig_provs = {R._norm_province(x) for x in p["provinces"]}
    orig_cts = {R._norm_city(x) for x in p["cities"]}
    orig_narrow = R._narrow_map(con, orig_provs, orig_cts)
    orig_fams = {R.FAMILY_BY_LABEL.get(n).key for n in p["interests"] if R.FAMILY_BY_LABEL.get(n)}
    all_fams = set(R.FAMILY_BY_KEY.keys())

    seen = set()
    buckets = {"S0原约束稳保(放宽3.5上限)": [], "S1放宽地域到全国": [],
               "S2放宽到相近工科专业": [], "S3放宽到民办本科": []}

    for c in pool.candidates:
        pid = c.program_id
        if pid in seen:
            continue
        f = R._to_forecast(c)
        if f is None or "PROXY_FORECAST" in (c.risk_flags or ()):
            continue  # 保底补充只收自身历史预测（非代理）行
        tier = R.tier_of(rank, f)
        if tier not in ("稳", "保"):
            continue
        if f.pred_rank < rank / 12.0:
            continue
        fam = R.classify_major(c.enroll_name)
        fkey = fam.key if fam else None
        is_orig_fam = fkey in orig_fams
        is_related = (fkey in all_fams) or any(k in (c.enroll_name or "") for k in RELATED_KEYWORDS)
        if not is_related:
            continue

        for bname, provs, cts, fam_ok, allow_priv in (
            ("S0原约束稳保(放宽3.5上限)", orig_provs, orig_cts, is_orig_fam, False),
            ("S1放宽地域到全国", set(), set(), is_orig_fam, False),
            ("S2放宽到相近工科专业", set(), set(), True, False),
            ("S3放宽到民办本科", set(), set(), is_orig_fam, True),
        ):
            if not fam_ok:
                continue
            narrow = orig_narrow if bname.startswith("S0") else {}
            cs = base_filter(con, c, f, schools, provs, cts, narrow, allow_private=allow_priv)
            if cs is None:
                continue
            seen.add(pid)
            # 排序偏好：综合分（学校档次/学科）粗算用于同级内偏好；真正列表顺序按 pred 升序（平行志愿最优）
            st = R._school_tier(cs["is_985"], cs["is_211"], cs["is_dfc"])
            buckets[bname].append({
                "program_id": pid, "school": c.school_name, "major": c.enroll_name,
                "tier": tier, "pred": float(f.pred_rank), "actual": actual_eff.get(pid),
                "prob": round(R._prob_of(rank, f, cal) * 100) if cal is not None else None,
                "city": cs["city"] or "", "tier_src": bname,
            })
            break

    out = []
    for bname in ("S0原约束稳保(放宽3.5上限)", "S1放宽地域到全国", "S2放宽到相近工科专业", "S3放宽到民办本科"):
        arr = buckets[bname]
        # 平行志愿下：越相对好（预测门槛高=pred 小）的越放前面；同 pred 保/稳里稳在前
        arr.sort(key=lambda r: (r["pred"], 0 if r["tier"] == "稳" else 1))
        out.extend(arr)
    # 去重保序
    uniq = []
    uids = set()
    for r in out:
        if r["program_id"] not in uids:
            uids.add(r["program_id"])
            uniq.append(r)
    counts = {}
    for b in ("S0原约束稳保(放宽3.5上限)", "S1放宽地域到全国", "S2放宽到相近工科专业", "S3放宽到民办本科"):
        counts[b] = sum(1 for r in buckets[b])
    return uniq, counts


def eval_rows(rows, rank, stress_s=1.0):
    for i, r in enumerate(rows, 1):
        a = r.get("actual")
        if a is None:
            continue
        if a * stress_s >= rank:
            si = None
            sl = None
            if r["tier"] == "保":
                # 需要保内序号：外面传 tier_idx 或这里不算
                pass
            return (1, i, r["tier"], int(round(a * stress_s)) - rank, r.get("tier_idx"))
    return (0, None, None, None, None)


def run_group(task):
    key, profiles = task
    t0 = time.time()
    con = sqlite3.connect(f"file:{P.DB.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    lr = line_rank_2026(con)
    actual_eff = load_actual_eff(con, lr)
    schools = R._load_schools(con)
    # 预热池与校准
    R.recommend(con, rank=profiles[0]["rank"], subjects=profiles[0]["subjects"],
                gender=profiles[0]["gender"], interests=profiles[0]["interests"],
                provinces=profiles[0]["provinces"], cities=profiles[0]["cities"],
                quota={"冲": 8, "稳": 34, "保": 38})
    cal = getattr(R._get_pool(con, R.Profile(year=2026, segment="一段", rank_c=profiles[0]["rank"],
                                             subjects=tuple(profiles[0]["subjects"]),
                                             gender=profiles[0]["gender"], physical={}), 2026, "一段"), "calibration", None)

    results = []
    for p in profiles:
        main_res = {}
        supp, supp_counts = build_supplement(con, p, schools, cal, actual_eff)
        for cname, quota, msr in CONFIGS:
            res = R.recommend(con, rank=p["rank"], subjects=p["subjects"], gender=p["gender"],
                              interests=p["interests"], provinces=p["provinces"], cities=p["cities"],
                              quota=dict(quota), max_safe_ratio=msr)
            tseen = {}
            mrows = []
            for r in res["rows"]:
                tseen[r["tier"]] = tseen.get(r["tier"], 0) + 1
                mrows.append({
                    "no": len(mrows) + 1, "tier": r["tier"], "tier_idx": tseen[r["tier"]],
                    "pred": float(r["pred"]), "actual": actual_eff.get(r["program_id"]),
                    "prob": r["prob_pct"], "proxy": bool(r["proxy"]),
                    "school": r["school"], "major": r["major"],
                    "program_id": r["program_id"],
                })
            nonchong = sum(1 for r in mrows if r["tier"] != "冲")
            nonproxy_bao = sum(1 for r in mrows if r["tier"] == "保" and not r["proxy"])
            supp_used = 0
            # 情景 A：主表不动，补充包只填不足 80 的空位
            rows_a = list(mrows) + [dict(r, no=len(mrows) + i + 1) for i, r in enumerate(
                [s for s in supp if s["program_id"] not in {x["program_id"] for x in mrows}][:max(0, 80 - len(mrows))])]
            # 重算情景 A 序号（rows_a 的 no 已按顺序赋好）

            # 情景 B（考生选择「补齐非冲到 40 条」采纳方案）：
            # 主表非冲不足 40 时，用补充包补足到非冲 40 条，腾出的槽位从主表末尾的冲行中移除；
            # 最终顺序 = 保留的主表原顺序（冲仍在前面块）+ 补充包接在主表之后。
            # 注意：若主表本身有非冲行，它们仍在主表内原位置（在末尾冲块之后），补充包接在最后，
            # 因此所有补充稳保都在主表稳保之后触发，绝不抢在主表稳保前。
            main_nc_ids = {r["program_id"] for r in mrows if r["tier"] != "冲"}
            extra_pool = [s for s in supp if s["program_id"] not in main_nc_ids]
            rows_b = list(mrows)
            if nonchong < 40 and extra_pool:
                need = min(40 - nonchong, 80 - nonchong)
                add = extra_pool[:need]
                # 需要腾出的总位置：使 len(rows_b_after_trim) + len(add) <= 80
                excess = len(rows_b) + len(add) - 80
                if excess > 0:
                    # 从尾部优先移除「冲」行（保护主表非冲行不动）
                    new_main = []
                    removed = 0
                    # 先移除尾部冲，再移除头部以外冲？从末尾索引往前移除 excess 个冲
                    remove_indices = set()
                    for idx in range(len(rows_b) - 1, -1, -1):
                        if removed >= excess:
                            break
                        if rows_b[idx]["tier"] == "冲":
                            remove_indices.add(idx)
                            removed += 1
                    rows_b = [r for i, r in enumerate(rows_b) if i not in remove_indices]
                for r in add[:max(0, 80 - len(rows_b))]:
                    rows_b.append(dict(r))
            rows_b = [dict(r, no=i + 1) for i, r in enumerate(rows_b)]
            # 重新标 tier_idx（供 L1/L2/L3 统计）
            for tag, rw in (("main", mrows), ("A_fill", rows_a), ("B_adopt", rows_b)):
                ts = {}
                for r in rw:
                    ts[r["tier"]] = ts.get(r["tier"], 0) + 1
                    r["tier_idx"] = ts[r["tier"]]

            row_out = {
                "profile_id": p["id"], "band": p["band"], "rank": p["rank"],
                "config": cname, "region_label": p["region_label"],
                "main_total": len(mrows), "main_nonchong": nonchong,
                "main_nonproxy_bao": nonproxy_bao,
                "supp_avail": len(supp), "supp_counts": supp_counts,
            }
            for tag, rw in (("main", mrows), ("A", rows_a), ("B", rows_b)):
                for s, sname in ((1.0, ""), (0.95, "_s95"), (0.90, "_s90")):
                    h = eval_rows(rw, p["rank"], s)
                    key_p = f"{tag}{sname}"
                    row_out[key_p] = {"hit": h[0], "no": h[1], "tier": h[2], "waste": h[3],
                                      "tier_idx": h[4], "n": len(rw)}
            results.append(row_out)
        # 给落榜诊断用的补充包来源示例（仅对基准组且主方案落榜者存）
    print(f"group {key} {len(profiles)} profiles done in {time.time()-t0:.0f}s", flush=True)
    con.close()
    return results


def summarize(recs, prefix="main"):
    n = len(recs)
    hs = [r[prefix] for r in recs]
    hits = [h for h in hs if h["hit"]]
    w = sorted(h["waste"] for h in hits)
    miss95 = sum(1 for r in recs if not r.get(prefix + "_s95", {"hit": 1})["hit"]) if prefix + "_s95" in recs[0] else 0
    miss90 = sum(1 for r in recs if not r.get(prefix + "_s90", {"hit": 1})["hit"]) if prefix + "_s90" in recs[0] else 0
    sl = {"L1": 0, "L2": 0, "L3": 0}
    for h in hits:
        if h["tier"] == "保" and h["tier_idx"]:
            if h["tier_idx"] <= 10:
                sl["L1"] += 1
            elif h["tier_idx"] <= 25:
                sl["L2"] += 1
            else:
                sl["L3"] += 1
    p90 = w[int(round(0.9 * (len(w) - 1)))] if w else None
    return {
        "n": n, "miss": n - len(hits), "miss_s95": miss95, "miss_s90": miss90,
        "hit16": sum(1 for h in hits if h["no"] <= 16),
        "hit32": sum(1 for h in hits if h["no"] <= 32),
        "hit48": sum(1 for h in hits if h["no"] <= 48),
        "w_med": int(__import__("statistics").median(w)) if w else None,
        "w_p90": p90,
        "tiers": {t: sum(1 for h in hits if h["tier"] == t) for t in ("冲", "稳", "保")},
        "L": sl,
    }


def main():
    t0 = time.time()
    profs = P.make_profiles(len(P.BANDS))
    groups = defaultdict(list)
    for p in profs:
        groups[(tuple(p["subjects"]), p["gender"])].append(p)
    tasks = [(k, v) for k, v in groups.items()]
    # 8 个自然 (选考,性别) 组提交给 4 个 worker：每组内选考与性别固定，池缓存命中率 100%
    all_out = []
    with ProcessPoolExecutor(max_workers=4) as ex:
        for chunk in ex.map(run_group, tasks):
            all_out.extend(chunk)
            print(f"chunk collected, total rows={len(all_out)} elapsed={time.time()-t0:.0f}s", flush=True)
    out_path = ROOT / "output" / "ratio_and_fallback_sim.json"
    out_path.write_text(json.dumps({"records": all_out}, ensure_ascii=False), encoding="utf-8")

    cnames = [c[0] for c in CONFIGS]
    print(f"\n=== 总体四项指标（100 人；答案含 494 未投满按可录口径） 耗时 {time.time()-t0:.0f}s ===")
    print("配置 | 主表: 落榜(s1/s95/s90) 前16 前32 前48 浪费中位/P90 命中冲稳保 L1/L2/L3 非冲<40人数 | 采纳A(填空位)落榜 | 采纳B(补非冲到40)落榜(s95/s90) 前16/32/48 浪费中位")
    for cn in cnames:
        sub = [r for r in all_out if r["config"] == cn]
        m = summarize(sub, "main")
        sa = summarize(sub, "A")
        sb = summarize(sub, "B")
        nc_low = sum(1 for r in sub if r["main_nonchong"] < 40)
        print(f"{cn:22s} | {m['miss']}({m['miss_s95']}/{m['miss_s90']}) h16={m['hit16']} h32={m['hit32']} h48={m['hit48']} "
              f"w={m['w_med']}/{m['w_p90']} T={m['tiers']['冲']}/{m['tiers']['稳']}/{m['tiers']['保']} "
              f"L={m['L']['L1']}/{m['L']['L2']}/{m['L']['L3']} 非冲<40={nc_low} | A_miss={sa['miss']}({sa['miss_s95']}) | "
              f"B_miss={sb['miss']}({sb['miss_s95']}/{sb['miss_s90']}) h={sb['hit16']}/{sb['hit32']}/{sb['hit48']} w={sb['w_med']}")

    # 9 个落榜人专项：在 A、B 下各自第几条命中、命中学校来源级别
    print("\n=== 原 9 个落榜人在 8/34/38·现行 下，采纳补充包后的表现 ===")
    sub = [r for r in all_out if r["config"] == "8/34/38·现行" and not r["main"][ "hit"]]
    for r in sorted(sub, key=lambda x: x["profile_id"]):
        print(f"P{r['profile_id']:03d} rank={r['rank']} main_tot={r['main_total']} supp_avail={r['supp_avail']} "
              f"S0原约束补充={r['supp_counts']['S0原约束稳保(放宽3.5上限)']} | "
              f"A填空位: hit={r['A']['hit']} no={r['A']['no']} waste={r['A']['waste']} | "
              f"B补非冲到40: hit={r['B']['hit']} no={r['B']['no']} waste={r['B']['waste']}")


if __name__ == "__main__":
    main()
