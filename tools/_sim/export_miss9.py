#!/usr/bin/env python3
"""导出 100 画像模拟中落榜 9 人的高考数据与完整志愿表（只读，不写库）。

输出生成在 output/ 下：
  - 落榜9人_高考数据与志愿表_8-34-38.xlsx
  - 落榜9人_高考数据与志愿表_8-34-38.html
  - miss9_detail.json
"""
from __future__ import annotations

import html
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "tools" / "_sim"))

import volunteer_recommend as R  # noqa: E402
import profiles100 as P  # noqa: E402

OUT_DIR = ROOT / "output"
QUOTA_MAIN = {"冲": 8, "稳": 34, "保": 38}


def rank_to_score(con: sqlite3.Connection, year: int, rank: int) -> int | None:
    row = con.execute(
        "SELECT score FROM admit_score_rank WHERE year=? AND category='普通类' "
        "AND cumulative>=? ORDER BY cumulative ASC LIMIT 1", (year, rank)).fetchone()
    return int(row[0]) if row else None


def main() -> None:
    con = sqlite3.connect(f"file:{P.DB.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    actual = P.load_actual(con)
    # 2026 录取分数 & 2025 最低分 & 选科要求
    rec26 = {r["program_id"]: dict(r) for r in con.execute(
        "SELECT program_id, min_score, min_rank, plan_count FROM admit_record "
        "WHERE year=2026 AND batch='一段' AND min_rank IS NOT NULL")}
    score25_pairs: dict[str, list[tuple[int, int]]] = {}
    for r in con.execute(
            "SELECT l.lineage_key, a.min_rank, a.min_score FROM admit_record a "
            "JOIN core_program l ON l.program_id=a.program_id "
            "WHERE a.year=2025 AND a.batch='一段' AND a.min_rank IS NOT NULL"):
        score25_pairs.setdefault(r["lineage_key"], []).append((r["min_rank"], r["min_score"]))

    def score25_of(lk: str | None, r25: int | None) -> int | None:
        pairs = score25_pairs.get(lk or "")
        if not pairs:
            return None
        if r25 is None:
            return pairs[0][1]
        return min(pairs, key=lambda p: abs(p[0] - r25))[1]
    pid_meta = {r["program_id"]: dict(r) for r in con.execute(
        "SELECT program_id, lineage_key FROM core_program WHERE year=2026")}
    req_map = {}
    for r in con.execute("SELECT program_id, subjects FROM v_program_subject WHERE year=2026"):
        req_map[r["program_id"]] = r["subjects"] or ""

    profs = {p["id"]: p for p in P.make_profiles(len(P.BANDS))}
    # 先用 8/34/38 确认落榜名单，同时记录各配额方案条数
    quotas_totals: dict[int, dict[str, int]] = {}
    main_res: dict[int, dict] = {}
    for pid, p in sorted(profs.items()):
        totals = {}
        for qname, q in P.QUOTAS:
            res = R.recommend(con, rank=p["rank"], subjects=p["subjects"], gender=p["gender"],
                              interests=p["interests"], provinces=p["provinces"],
                              cities=p["cities"], quota=dict(q))
            totals[qname] = res["total"]
            if qname == "8/34/38":
                main_res[pid] = res
        quotas_totals[pid] = totals
    miss_ids = sorted(
        pid for pid in profs
        if not any(mr is not None and mr >= profs[pid]["rank"]
                   for mr in (actual.get(r["program_id"]) for r in main_res[pid]["rows"])))
    assert len(miss_ids) == 9, f"预期 9 人落榜，实际 {miss_ids}"

    out_profiles = []
    for pid in miss_ids:
        p = profs[pid]
        res = main_res[pid]
        rank = p["rank"]
        score26 = rank_to_score(con, 2026, rank)
        score25_eq = rank_to_score(con, 2025, rank)
        rows_out = []
        tier_cnt = {"冲": 0, "稳": 0, "保": 0}
        non_chong = 0
        proxy_cnt = 0
        best_row = None  # 2026 实际位次最大（最好考）的行
        for r in res["rows"]:
            t = r["tier"]
            tier_cnt[t] += 1
            if t != "冲":
                non_chong += 1
            if r["proxy"]:
                proxy_cnt += 1
            ar = rec26.get(r["program_id"])
            a_rank = ar["min_rank"] if ar else None
            a_score = ar["min_score"] if ar else None
            lk = pid_meta.get(r["program_id"], {}).get("lineage_key")
            s25 = score25_of(lk, r["rank25"])
            diff = (a_rank - rank) if a_rank is not None else None
            if a_rank is not None and (best_row is None or a_rank > best_row["actual_rank"]):
                best_row = {"school": r["school"], "major": r["major"], "actual_rank": a_rank,
                            "actual_score": a_score, "no": r["no"], "tier": t, "diff": diff}
            rows_out.append({
                "no": r["no"], "tier": t, "tier_idx": tier_cnt[t],
                "school": r["school"], "major": r["major"], "city": r["city"],
                "province": r["province"], "school_tier": r["school_tier"],
                "req": req_map.get(r["program_id"], ""),
                "plan": r["plan"],
                "rank23": r["rank23"], "rank24": r["rank24"], "rank25": r["rank25"],
                "score25": s25, "pred": round(r["pred"]) if r["pred"] is not None else None,
                "pred_ratio": round(r["pred"] / rank, 3) if r["pred"] else None,
                "prob_pct": r["prob_pct"], "proxy": bool(r["proxy"]),
                "band_lo": round(r["band_lo"]) if r["band_lo"] else None,
                "band_hi": round(r["band_hi"]) if r["band_hi"] else None,
                "score_total": r["score_total"],
                "actual_score": a_score, "actual_rank": a_rank,
                "diff_rank": diff,
            })
        tp = res["summary"]["shortfall"]["tier_pool"]
        # 无每校名额上限的全候选池复核（区分「被引擎过滤掉」还是「约束本身无解」）
        provs = {R._norm_province(x) for x in p["provinces"]}
        cts = {R._norm_city(x) for x in p["cities"]}
        narrow = R._narrow_map(con, provs, cts)
        fam_keys = {R.FAMILY_BY_LABEL.get(n).key for n in p["interests"] if R.FAMILY_BY_LABEL.get(n)}
        schools_cache = getattr(main, "_schools_cache", None)
        if schools_cache is None:
            schools_cache = R._load_schools(con)
            main._schools_cache = schools_cache
        profile = R.Profile(year=2026, segment="一段", rank_c=rank,
                            subjects=tuple(p["subjects"]), gender=p["gender"], physical={})
        pool = R._get_pool(con, profile, 2026, "一段")
        uncapped_pool = 0
        feasible_list = []  # 满足兴趣+地域+公办+非合作+CHASE_FLOOR 且 2026 实际能录取的候选
        best_any = None     # 该全候选池中 2026 实际最好考（最低位次最大）的一个
        for c in pool.candidates:
            f = R._to_forecast(c)
            if f is None:
                continue
            fam = R.classify_major(c.enroll_name)
            if fam is None or fam.key not in fam_keys:
                continue
            cs = schools_cache.get(c.school_id) or {
                "name": c.school_name, "province": "", "city": "", "is_985": 0,
                "is_211": 0, "is_dfc": 0, "ownership": "公办"}
            if cs["ownership"] != "公办":
                continue
            if "中外合作" in (c.enroll_name or "") or "合作办学" in (c.enroll_name or ""):
                continue
            if not R._in_region(cs, provs, cts, narrow):
                continue
            if f.pred_rank < rank / 12.0:  # CHASE_FLOOR
                continue
            uncapped_pool += 1
            mr = actual.get(c.program_id)
            if mr is not None:
                rec = {"school": c.school_name, "major": c.enroll_name,
                       "pred": round(f.pred_rank), "actual_rank": mr,
                       "diff": mr - rank, "is_bao": f.pred_rank > rank * 3.5}
                if best_any is None or mr > best_any["actual_rank"]:
                    best_any = rec
                if mr >= rank:
                    feasible_list.append(rec)
        # 按预测位次升序：排最前的是「最接近考生自身水平、最不浪费分」的可录学校
        feasible_list.sort(key=lambda x: x["pred"])
        killed_by_safe_ratio = uncapped_pool - res["summary"]["candidate_count"]
        if feasible_list:
            f0 = feasible_list[0]
            diag = (f"池内本有 {len(feasible_list)} 个 2026 实际能录取的候选，但方案只剩 {res['total']} 条纯冲："
                    f"{killed_by_safe_ratio} 个较易候选被『保档预测位次 > 考生位次×3.5 即剔除（MAX_SAFE_RATIO 防浪费分）』"
                    f"规则全部删光。最接近考生水平而被误删的例子：{f0['school']}·{f0['major']}"
                    f"（预测位次 {f0['pred']:,}，为考生位次的 {f0['pred']/rank:.2f} 倍；2026 实际位次 {f0['actual_rank']:,}，本可录取）")
        else:
            diag = (f"方案 {res['total']} 条全为冲档（0 稳 0 保）；且即使不设每校名额上限，满足兴趣+地域+公办+非合作"
                    f"的全部 {uncapped_pool} 个候选中，2026 实际能录取的也是 0 个——最好考的 {best_any['school']}·"
                    f"{best_any['major']} 实际位次 {best_any['actual_rank']:,}，仍比考生位次难 {-best_any['diff']:,} 名")
        out_profiles.append({
            "profile_id": pid, "band": p["band"], "band_label": p["band_label"],
            "rank": rank, "score26": score26, "score25_equiv": score25_eq,
            "subjects": list(p["subjects"]), "gender": p["gender"],
            "interest_pattern": p["interest_pattern"], "interests": p["interests"],
            "region_label": p["region_label"], "provinces": list(p["provinces"]),
            "cities": list(p["cities"]),
            "candidate_count": res["summary"]["candidate_count"],
            "tier_pool": tp, "total": res["total"], "tier_cnt": tier_cnt,
            "non_chong": non_chong, "proxy_cnt": proxy_cnt,
            "quotas_totals": quotas_totals[pid],
            "best_row": best_row, "diag": diag, "rows": rows_out,
            "uncapped_pool": uncapped_pool, "feasible_in_pool": len(feasible_list),
            "killed_by_safe_ratio": killed_by_safe_ratio,
            "best_any": best_any, "feasible_top": feasible_list[:30],
        })
        print(f"p{pid:03d} rank={rank} score={score26} {''.join(p['subjects'])} {p['gender']} "
              f"reg={p['region_label']} tot={res['total']} t={tier_cnt} best={best_row}", flush=True)

    (OUT_DIR / "miss9_detail.json").write_text(
        json.dumps({"profiles": out_profiles}, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------------- Excel ----------------
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "9人高考数据与诊断"
    head1 = ["画像编号", "位次段", "2026考生位次", "对应2026高考分", "折合2025等效分",
             "选考科目", "性别", "兴趣偏好族", "地域限制", "过滤后候选数(有每校上限的统计基数)",
             "无上限候选池数(仅受兴趣地域公办选科CHASE_FLOOR限)", "其中被×3.5保档上限删掉的候选数",
             "全候选池中2026实际可录志愿数", "候选池冲/稳/保", "推荐志愿总数", "方案冲/稳/保",
             "代理预测条数", "六配额方案条数", "诊断（为什么落榜）"]
    ws.append(head1)
    for d in out_profiles:
        ws.append([
            f"P{d['profile_id']:03d}", d["band_label"], d["rank"], d["score26"], d["score25_equiv"],
            "+".join(d["subjects"]), d["gender"], "、".join(d["interests"]),
            d["region_label"], d["candidate_count"],
            d["uncapped_pool"], d["killed_by_safe_ratio"], d["feasible_in_pool"],
            f"{d['tier_pool']['冲']}/{d['tier_pool']['稳']}/{d['tier_pool']['保']}",
            d["total"], f"{d['tier_cnt']['冲']}/{d['tier_cnt']['稳']}/{d['tier_cnt']['保']}",
            d["proxy_cnt"],
            "；".join(f"{k}={v}" for k, v in d["quotas_totals"].items()),
            d["diag"],
        ])
    style_sheet(ws, freeze="A2")

    ws_f = wb.create_sheet("本可录取却被过滤的保底")
    ws_f.append(["画像编号", "考生位次", "院校", "专业", "预测位次(升序,越靠前越不浪费分)", "2026实际最低位次",
                 "考生可录余量(实际位次−考生位次)", "是否触发×3.5保档剔除"])
    for d in out_profiles:
        for r in d["feasible_top"]:
            ws_f.append([f"P{d['profile_id']:03d}", d["rank"], r["school"], r["major"],
                         r["pred"], r["actual_rank"], r["diff"], "是" if r["is_bao"] else "否"])
    style_sheet(ws_f, freeze="A2")

    rhead = ["志愿序号", "档位", "档内序号", "院校", "专业", "城市", "选科要求", "计划数",
             "2023最低位次", "2024最低位次", "2025最低位次", "2025最低分", "预测位次",
             "预测/考生位次比", "把握度%", "是否代理预测", "波动带下沿", "波动带上沿",
             "2026实际最低分", "2026实际最低位次", "实际位次−考生位次", "是否录取(1是0否)"]

    def fill_rows_sheet(ws2, prof):
        ws2.append([f"P{prof['profile_id']:03d}　考生位次 {prof['rank']:,}（2026 高考分约 {prof['score26']}）　"
                    f"选考 {'+'.join(prof['subjects'])}　{prof['gender']}　"
                    f"兴趣：{'、'.join(prof['interests'])}　地域：{prof['region_label']}　→ 落榜"])
        ws2.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(rhead))
        ws2.cell(1, 1).font = Font(bold=True, size=12, color="9C0006")
        ws2.cell(1, 1).fill = PatternFill("solid", fgColor="FFC7CE")
        ws2.append(rhead)
        for r in prof["rows"]:
            ok = 1 if (r["actual_rank"] is not None and r["actual_rank"] >= prof["rank"]) else 0
            ws2.append([
                r["no"], r["tier"], r["tier_idx"], r["school"], r["major"], r["city"], r["req"],
                r["plan"], r["rank23"], r["rank24"], r["rank25"], r["score25"], r["pred"],
                r["pred_ratio"], r["prob_pct"], "代理" if r["proxy"] else "自身",
                r["band_lo"], r["band_hi"], r["actual_score"], r["actual_rank"],
                r["diff_rank"], ok,
            ])
        style_sheet(ws2, freeze="A3", header_row=2)
        # 标红冲档、标蓝保档
        fill_c = {"冲": PatternFill("solid", fgColor="FCE4D6"),
                  "稳": PatternFill("solid", fgColor="FFF2CC"),
                  "保": PatternFill("solid", fgColor="E2EFDA")}
        for row_idx in range(3, ws2.max_row + 1):
            t = ws2.cell(row_idx, 2).value
            if t in fill_c:
                ws2.cell(row_idx, 2).fill = fill_c[t]

    ws_all = wb.create_sheet("志愿表汇总(可筛选)")
    ws_all.append(["画像编号", "考生位次", "地域限制"] + rhead)
    for prof in out_profiles:
        for r in prof["rows"]:
            ok = 1 if (r["actual_rank"] is not None and r["actual_rank"] >= prof["rank"]) else 0
            ws_all.append([
                f"P{prof['profile_id']:03d}", prof["rank"], prof["region_label"],
                r["no"], r["tier"], r["tier_idx"], r["school"], r["major"], r["city"], r["req"],
                r["plan"], r["rank23"], r["rank24"], r["rank25"], r["score25"], r["pred"],
                r["pred_ratio"], r["prob_pct"], "代理" if r["proxy"] else "自身",
                r["band_lo"], r["band_hi"], r["actual_score"], r["actual_rank"],
                r["diff_rank"], ok,
            ])
    style_sheet(ws_all, freeze="A2")

    for prof in out_profiles:
        wsp = wb.create_sheet(f"P{prof['profile_id']:03d}_位次{prof['rank']}")
        fill_rows_sheet(wsp, prof)

    xlsx_path = OUT_DIR / "落榜9人_高考数据与志愿表_8-34-38.xlsx"
    wb.save(xlsx_path)

    # ---------------- HTML ----------------
    cards = []
    for prof in out_profiles:
        body_rows = []
        for r in prof["rows"]:
            cls = {"冲": "t-c", "稳": "t-w", "保": "t-b"}[r["tier"]]
            body_rows.append(
                f"<tr class='{cls}'><td>{r['no']}</td><td>{r['tier']}</td><td>{html.escape(r['school'])}"
                f"<span class='muted'>（{html.escape(r['city'] or '')}）</span></td>"
                f"<td>{html.escape(r['major'])}</td><td>{html.escape(r['req'] or '')}</td><td>{r['plan'] or '—'}</td>"
                f"<td>{fmt(r['rank25'])}</td><td><b>{fmt(r['pred'])}</b></td><td>{r['pred_ratio']}</td>"
                f"<td>{r['prob_pct']}%{(' <span class=proxy>代理</span>' if r['proxy'] else '')}</td>"
                f"<td>{fmt(r['actual_score'])}</td><td><b>{fmt(r['actual_rank'])}</b></td>"
                f"<td class='neg'>{('+' if (r['diff_rank'] or 0) >= 0 else '')}{fmt(r['diff_rank'])}</td></tr>")
        cards.append(f"""
<section class="card">
  <h2>P{prof['profile_id']:03d} · 位次 {prof['rank']:,}（约 {prof['score26']} 分）· 落榜</h2>
  <div class="meta">
    <div><b>选考科目</b>：{' + '.join(prof['subjects'])}　　<b>性别</b>：{prof['gender']}　　<b>位次段</b>：{prof['band_label']}</div>
    <div><b>兴趣族</b>：{'、'.join(prof['interests'])}（{prof['interest_pattern']}）　　<b>地域限制</b>：{prof['region_label']}
      {('（省份：' + '、'.join(prof['provinces']) + '）') if prof['provinces'] else ''}
      {('（城市：' + '、'.join(prof['cities']) + '）') if prof['cities'] else ''}</div>
    <div><b>候选池</b>：过滤后候选 {prof['candidate_count']:,} 个（分档池 冲 {prof['tier_pool']['冲']} / 稳 {prof['tier_pool']['稳']} / 保 {prof['tier_pool']['保']}）；
      不设每校上限且仅按兴趣+地域+公办+非合作+CHASE_FLOOR 时为 {prof['uncapped_pool']} 个（其中被 ×3.5 保档上限删掉 {prof['killed_by_safe_ratio']} 个），
      <b>其中 2026 实际可录志愿数 = {prof['feasible_in_pool']} 个</b></div>
    <div><b>方案构成</b>：共 {prof['total']} 条（冲 {prof['tier_cnt']['冲']} / 稳 {prof['tier_cnt']['稳']} / 保 {prof['tier_cnt']['保']}），
      其中代理预测 {prof['proxy_cnt']} 条。6 组配额条数：{'；'.join(f'{k}={v}' for k, v in prof['quotas_totals'].items())}</div>
    <div class="diag"><b>落榜原因</b>：{html.escape(prof['diag'])}</div>
  </div>
  <div class="wrap"><table>
    <thead><tr><th>序号</th><th>档</th><th>院校（城市）</th><th>专业</th><th>选科要求</th><th>计划</th>
      <th>2025位次</th><th>预测位次</th><th>预测/考生</th><th>把握度</th><th>2026实分</th><th>2026实位次</th><th>实位次−考位次</th></tr></thead>
    <tbody>{''.join(body_rows)}</tbody>
  </table></div>
</section>""")

    html_doc = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>落榜 9 人高考数据与志愿表（8/34/38 配额）</title>
<style>
body{{font-family:-apple-system,"Microsoft YaHei",sans-serif;margin:24px;color:#222;background:#f7f8fa}}
h1{{font-size:22px}} .note{{background:#fff8e6;border-left:4px solid #f0ad4e;padding:10px 14px;margin:12px 0;line-height:1.6}}
table{{border-collapse:collapse;width:100%;background:#fff;font-size:12.5px}}
th,td{{border:1px solid #e3e6eb;padding:5px 7px;text-align:center}}
th{{background:#f0f3f7;position:sticky;top:0}} td.left{{text-align:left}}
.card{{background:#fff;border-radius:8px;padding:16px;margin:22px 0;box-shadow:0 1px 4px rgba(0,0,0,.06)}}
.card h2{{margin:0 0 10px;font-size:17px;color:#b42318}}
.meta{{font-size:13px;line-height:1.8;margin-bottom:10px}}
.diag{{background:#fff1f0;color:#a8071a;padding:6px 10px;border-radius:4px;display:inline-block}}
.wrap{{max-height:560px;overflow:auto;border:1px solid #e3e6eb}}
.muted{{color:#888;font-size:11px}} .proxy{{background:#e6f4ff;color:#0958d9;padding:0 4px;border-radius:3px;font-size:11px}}
.t-c td:nth-child(2){{background:#fce4d6;font-weight:bold}} .t-w td:nth-child(2){{background:#fff2cc;font-weight:bold}}
.t-b td:nth-child(2){{background:#e2efda;font-weight:bold}} .neg{{color:#a8071a}}
</style></head><body>
<h1>落榜 9 人：高考数据与完整志愿表</h1>
<div class="note">
口径：模拟 2026 届考生，推荐引擎以 2025 年位次漂移为主（2024/2023 进波动带）、现行配额 <b>8/34/38</b>；
「是否录取」按浙江 1:1 平行志愿规则核对 2026 年一段真实投档最低位次（考生位次 ≥ 志愿最低位次区间方可投档，即志愿最低位次 ≥ 考生位次为录取）。
<b>这 9 人在全部 6 组配额（0/40/40 到 20/28/32）下全部落榜，落榜名单完全一致。</b><br>
「实位次−考位次」为负值（红色），表示该志愿 2026 实际投档最低位次比考生位次更靠前（更难考），考生分数不够。
</div>
<section class="card"><h2>9 人总览</h2>
<div class="wrap" style="max-height:none"><table>
<thead><tr><th>编号</th><th>2026位次</th><th>高考分</th><th>选考</th><th>性别</th><th>兴趣</th><th>地域限制</th>
<th>无上限候选数</th><th>池内2026实际可录数</th><th>方案志愿数</th><th>诊断</th></tr></thead>
<tbody>{''.join(f'<tr><td><a href="#p{d["profile_id"]}">P{d["profile_id"]:03d}</a></td><td>{d["rank"]:,}</td><td>{d["score26"]}</td><td>{" + ".join(d["subjects"])}</td><td>{d["gender"]}</td><td>{html.escape("、".join(d["interests"]))}</td><td>{d["region_label"]}</td><td>{d["uncapped_pool"]}</td><td><b>{d["feasible_in_pool"]}</b></td><td>{d["total"]}（冲{d["tier_cnt"]["冲"]}/稳{d["tier_cnt"]["稳"]}/保{d["tier_cnt"]["保"]}）</td><td class="left">{html.escape(d["diag"])}</td></tr>' for d in out_profiles)}</tbody>
</table></div></section>
{''.join(f'<div id="p{prof["profile_id"]}"></div>' + c for prof, c in zip(out_profiles, cards))}
</body></html>"""
    html_path = OUT_DIR / "落榜9人_高考数据与志愿表_8-34-38.html"
    html_path.write_text(html_doc, encoding="utf-8")
    print("saved:", xlsx_path)
    print("saved:", html_path)


def fmt(v):
    return f"{v:,}" if isinstance(v, int) else (str(v) if v is not None else "—")


def style_sheet(ws, freeze="A2", header_row=1):
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    ws.freeze_panes = freeze
    ws.auto_filter.ref = f"A{header_row}:{get_column_letter(ws.max_column)}{ws.max_row}"
    for c in ws[header_row]:
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="D9E1F2")
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for col in range(1, ws.max_column + 1):
        vals = [str(ws.cell(r, col).value or "") for r in range(1, min(ws.max_row, 40) + 1)]
        w = max((len(v.encode('gbk', 'ignore')) for v in vals), default=8)
        ws.column_dimensions[get_column_letter(col)].width = min(max(w + 2, 8), 60)


if __name__ == "__main__":
    main()
