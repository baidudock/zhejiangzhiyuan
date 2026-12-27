#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""数据缺口公开页回归（只读）。

守的是**诚实性**，不是数据正确性：
  1. 计数自洽：隔离行数必须等于按原因聚合之和，且 `未存活 = 隔离 + 历史覆盖`。
  2. 不估算：接口里不得出现任何「估算值 / 反推值 / 均值填充」字段。
  3. 可回溯：每条缺口必须带 school_id、原因码、可替代路径。
  4. 原因归因：库内 `[QUARANTINED]` 行的 note 必须能命中原因字典，
     不允许出现「其他」兜底（那说明字典漏词，家长看到的就是「不知道为啥」）。
  5. 只读：跑完 DB 指纹不变。

用法：
    python tools/test_data_gaps.py
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "webapp"))
sys.path.insert(0, str(ROOT))

import gaps  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
PASS = 0
FAIL = 0
FAILS: list[str] = []


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(msg)
        print(f"  FAIL  {msg}")


def _fp() -> tuple[int, int, int]:
    st = DB.stat()
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        n1 = con.execute("SELECT COUNT(*) FROM ref_major_employment").fetchone()[0]
        n2 = con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
        n3 = con.execute("SELECT COUNT(*) FROM ref_school_reputation").fetchone()[0]
    finally:
        con.close()
    return (st.st_mtime_ns, st.st_size, n1 + n2 + n3)


def check_summary() -> dict:
    print("=== 1. 总览计数自洽 ===")
    s = gaps.summary()
    e = s["employment"]

    # 专业级：总数 = 活跃 + 历史覆盖 + 隔离（分母必须分开，不能把版本冗余算成缺口）
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        q = con.execute(
            "SELECT COUNT(*) FROM ref_major_employment "
            "WHERE coalesce(note,'') LIKE '%[QUARANTINED]%'").fetchone()[0]
    finally:
        con.close()
    ok(e["major_total"] == e["major_live"] + e["major_retired"] + q,
       f"专业级总数 = 活跃 {e['major_live']} + 历史覆盖 {e['major_retired']} + 隔离 {q}"
       f"（总数 {e['major_total']}）")
    # 按原因聚合必须等于实际隔离行数（两张表合计）
    reason_sum = sum(r["rows"] for r in e["by_reason"])
    ok(reason_sum == e["school_gap"] + q,
       f"按原因聚合 {reason_sum} = 校级隔离 {e['school_gap']} + 专业级隔离 {q}")
    ok(e["school_total"] == e["school_live"] + e["school_gap"],
       f"校级总数 = 活跃 + 隔离（{e['school_total']}）")

    print("=== 2. 不估算 ===")
    # 政策声明里会**否定式**提到「不用校级总体率反推」，那是承诺不是字段；
    # 因此只检查数据字段部分（items / 计数），不检查 policy 文案。
    blob = repr({"items": s["items"], "employment": s["employment"],
                 "reputation": s["reputation"], "website": s["website"],
                 "major_gap": s["major_gap"]})
    for bad in ("估算", "estimated", "interpolat", "反推", "均值填充", "imputed"):
        ok(bad not in blob, f"缺口数据不含估算类字段：{bad}")
    ok("不插值" in (s.get("policy") or ""), "总览显式声明「不插值」政策")

    print("=== 3. 可回溯 ===")
    items = s["items"]
    ok(bool(items), f"缺口明细非空（{len(items)} 行）")
    bad = [i for i in items
           if not i.get("school_id") or not i.get("reason_code")
           or not i.get("alternative") or not i.get("scope")]
    ok(not bad, f"每条缺口都有 school_id/原因/可替代路径/数据层（缺 {len(bad)} 条）")
    other = [i for i in items if i["reason_code"] == "OTHER"]
    ok(not other,
       f"没有落到「其他」兜底（{len(other)} 条：{[x['school_name'] for x in other[:5]]}）")

    print("=== 4. 原因字典覆盖 ===")
    cat = s["catalog"]
    ok(len(cat["reasons"]) >= 4, f"原因字典至少 4 类（实得 {len(cat['reasons'])}）")
    ok(bool(cat["reputation"]["detail"]), "社会评价缺口有独立说明")
    # 字典里每类都要有「可核验路径」，否则家长只知道缺、不知道怎么办
    no_alt = [x["code"] for x in cat["reasons"] if not x.get("alternative")]
    ok(not no_alt, f"每类原因都给可核验路径（缺 {no_alt}）")

    print("=== 5. 社会评价 / 官网缺口 ===")
    r = s["reputation"]
    ok(r["covered"] > 0 and r["gap"] >= 0, "社会评价覆盖与缺口都已给出")
    ok("不是「学校不好」" in r["note"], "社会评价缺口说明避免误导为「学校差」")
    ok(s["website"]["gap"] >= 0, "官网缺口计数存在")
    return s


COVER_CODES = {"SOURCE_BLOCKED", "NO_GRANULARITY", "NOT_COLLECTED", "PARTIAL"}


def check_major_coverage(s: dict) -> None:
    print("=== 5b. 专业级覆盖缺口 ===")
    mg = s["major_gap"]
    c = mg["coverage"]
    ok(c["covered_schools"] + c["zero_coverage_schools"] == c["schools_2026"],
       f"有数据院校 + 完全没数据院校 = 2026 招生院校"
       f"（{c['covered_schools']}+{c['zero_coverage_schools']}={c['schools_2026']}）")
    ok(c["covered_pairs"] + c["gap_pairs"] == c["pairs_2026"],
       f"覆盖组合 + 缺口组合 = 全部院校×专业组合"
       f"（{c['covered_pairs']}+{c['gap_pairs']}={c['pairs_2026']}）")
    ok(c["programs_2026"] >= c["pairs_2026"] >= c["schools_2026"],
       "招生单元数 ≥ 去重组合数 ≥ 院校数")
    ok(sum(r["schools"] for r in mg["by_reason"]) == c["schools_with_missing_pairs"],
       "按原因聚合的院校数 = 存在缺口的院校数")
    ok(sum(r["pairs"] for r in mg["by_reason"]) == c["gap_pairs"],
       "按原因聚合的组合数 = 缺口组合数")
    ok(not any(i["reason_code"] not in COVER_CODES for i in mg["items"]),
       "覆盖缺口原因码都在封闭集合内，没有兜底")
    bad = [i for i in mg["items"]
           if not i.get("school_id") or not i.get("reason_code")
           or not i.get("detail") or not i.get("alternative")
           or i["missing_pairs"] <= 0]
    ok(not bad, f"每条覆盖缺口都能回溯且缺口数大于 0（异常 {len(bad)} 条）")
    ok(all(x.get("label") and x.get("detail") and x.get("alternative")
           for x in s["catalog"]["major_gap"]),
       "覆盖缺口原因字典每类都有说明和可核验路径")
    ok("不代表" in c["note"],
       "覆盖缺口说明明确写了「没数据不代表学校差」")
    ok(bool(mg["items"]), f"覆盖缺口明细非空（{len(mg['items'])} 行）")


def check_school(s: dict) -> None:
    print("=== 6. 单校明细 ===")
    items = s["items"]
    ok(bool(items), "有可测试的缺口学校")
    if not items:
        return
    sid = items[0]["school_id"]
    d = gaps.by_school(sid)
    ok(d.get("school_id") == sid, "单校明细返回对应 school_id")
    ok(len(d.get("employment") or []) == 2,
       "单校明细同时给「专业级」和「校级」两层")
    for layer in d.get("employment") or []:
        ok(layer["scope"] in ("专业级", "校级"), f"数据层标注合法（{layer['scope']}）")
        if layer["quarantined_rows"]:
            ok(layer["reason_label"] and layer["detail"],
               f"{layer['scope']} 隔离行有原因说明")
    # 有数据 + 有隔离并存时，两层必须分别报，不能合并成一个「有/无」
    ok(all("live_rows" in x for x in d["employment"]), "每层都报可用行数")

    mc = d.get("major_coverage")
    ok(bool(mc), "单校明细带专业级覆盖信息")
    if mc:
        ok(mc["reason_code"] in COVER_CODES, f"单校覆盖原因码合法（{mc['reason_code']}）")
        ok(mc["covered_pairs"] + mc["missing_pairs"] == mc["programs_2026"],
           f"单校覆盖组合 + 缺口组合 = 该校 2026 专业数"
           f"（{mc['covered_pairs']}+{mc['missing_pairs']}={mc['programs_2026']}）")
        ok(bool(mc.get("alternative")) and bool(mc.get("detail")),
           "单校覆盖缺口给出说明与可核验路径")

    # 找一所有部分覆盖的学校，确认「部分有」不会被说成「全没有」
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        sid = con.execute(
            "SELECT m.school_id FROM ref_major_employment m "
            "JOIN core_program p ON p.school_id=m.school_id AND p.major_id=m.major_id "
            "WHERE coalesce(m.note,'') NOT LIKE '%[QUARANTINED]%' "
            "AND coalesce(m.note,'') NOT LIKE '%[SUPERSEDED]%' "
            "AND p.year=2026 AND p.is_active=1 LIMIT 1").fetchone()
    finally:
        con.close()
    if sid:
        partial = gaps.by_school(sid[0]).get("major_coverage") or {}
        ok(partial.get("reason_code") == "PARTIAL" and partial.get("covered_pairs") > 0,
           f"部分覆盖学校按 PARTIAL 归因（{sid[0]}: "
           f"{partial.get('reason_code')}/{partial.get('covered_pairs')}）")

    print("=== 7. 不存在院校 ===")
    ok(gaps.by_school("NOT_A_SCHOOL").get("error"), "不存在的 school_id 返回 error 而非空表")


def check_manual_status() -> None:
    """人工过闸进度：阻断原因与人工进度正交，且前端字典与后端一致。"""
    print("=== 7b. 人工过闸进度 ===")
    raw = json.loads((ROOT / "data" / "employment" / "employment_report_status.json")
                     .read_text(encoding="utf-8"))
    blocked = [r for r in raw if r.get("terminal_reason") in
               ("waf_403", "captcha_gate", "not_public", "dead_link_404")]
    ok(len(blocked) >= 4, f"站点阻断校都有终态记录（{len(blocked)} 条）")
    codes = {"pending", "dropped_in", "abandoned"}
    # 人工过闸进度只挂在人工清单校（其余阻断记录是自动终态，没有人工进度码）
    gated = [r for r in raw if r.get("manual_status")]
    ok(bool(gated) and all(r.get("manual_status") in codes for r in gated),
       "每条人工过闸记录都有合法的人工进度码")
    ok(all((r.get("manual_next") or "").strip() for r in gated),
       "每条人工过闸记录都写明人工下一步")
    four = {"安徽工商职业学院", "安徽财经大学", "沈阳大学", "滁州学院"}
    ok(four <= {r.get("school") for r in gated},
       "4 所人工过闸校都在人工进度清单里")

    catalog = gaps.quarantine_catalog().get("manual_status") or []
    ok({x["code"] for x in catalog} == codes, "后端人工进度字典封闭且完整")
    ok(all(x.get("label") and x.get("detail") for x in catalog),
       "人工进度字典有家长可读的说明")

    # 缺口接口要把人工进度带出来，不能只报「站点反爬」就停住。
    s = gaps.summary(limit=1000)
    with_manual = [it for it in s["major_gap"]["items"]
                   if (it.get("attempt") or {}).get("manual_status")]
    ok(len(with_manual) >= 2, f"覆盖缺口条目带出人工进度（{len(with_manual)} 条）")
    ok(all((it["attempt"].get("manual_next") or "").strip() for it in with_manual),
       "带人工进度的缺口条目同时带下一步")
    default_view = gaps.summary()
    pinned = [it for it in default_view["major_gap"]["items"]
              if (it.get("attempt") or {}).get("manual_status")]
    ok(len(pinned) >= 2, "默认 200 行视图固定列出人工过闸学校，不被缺口数淹没")
    ok(default_view["major_gap"]["pinned_manual"] == len(with_manual),
       "固定展示条数与全量人工过闸条数一致")

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT school_id FROM core_school WHERE name='安徽财经大学'").fetchone()
    finally:
        con.close()
    if row:
        att = gaps.by_school(row[0]).get("attempt") or {}
        # 2026-12-15：安徽财经 2023 原件已从 NCSS 官方专题页取回，
        # manual_status 由 pending 变 dropped_in（terminal_reason 仍是 waf_403）。
        # 这里守的是「单校接口带出人工进度」，不是钉死某一个进度值。
        ok(att.get("manual_status") in ("pending", "dropped_in")
           and bool(att.get("manual_next")),
           "单校缺口接口能取到人工进度")


def check_line_units() -> None:
    """压线单元是另一种「不知道」：必须进缺口页，但不能混入就业原因码。"""
    print("=== 8b. 压线单元缺口层 ===")
    s = gaps.summary(limit=5)
    line = s.get("line_units") or {}
    ok(line.get("total", {}).get("units") == 1681,
       "缺口总览含 2026 一段 1,140 + 二段 541 压线单元")
    ok("不估算" in (line.get("policy") or ""), "压线层明写不估算")
    ok(line.get("ranking") == "not_included" and line.get("confidence") == "not_provided",
       "压线层不排序、不给把握度")
    html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    ok("d.line_units?.batches" in html, "单校缺口查询展示压线层")
    ok("id=\"gaps-line-stats\"" in html, "缺口页有压线统计卡")


def check_frontend_entry() -> None:
    """院校详情 → 单校缺口的入口：既不丢入口，也不能借数值。"""
    print("=== 8. 院校详情缺口入口 ===")
    html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    ok("function gotoGapSchool" in html, "存在院校详情跳缺口页的统一入口")
    ok("data-gap-name" in html and "this.dataset.gapName" in html,
       "校名经 dataset 传递，不拼进 onclick 字符串")
    ok(html.count("gotoGapSchool(this.dataset.gapName)") >= 2,
       "招生单元详情与就业画像两处都接入了缺口入口")
    ok("'/api/gaps/school/'" in html, "就业画像复用单校缺口接口现算原因")
    ok("可参考同校其他专业的整体情况" not in html,
       "不再暗示可用同校其它专业数值顶替")
    ok("校方报告未单独公布本专业数据；这里不填其它专业或全校的数值" in html,
       "未公布本专业数据时明写不借用")
    ok("这里不填替代数值" in html, "无数据时明写不填替代数值")
    ok("const GAP_MANUAL_CN" in html and "manual_next" in html,
       "前端展示人工进度与下一步，而非只写阻断")
    fe = html.split("const GAP_MANUAL_CN", 1)[1].split("};", 1)[0]
    ok(all(f"{c}:" in fe for c in ("pending", "dropped_in", "abandoned")),
       "前端人工进度字典与后端三种码一致")


def check_grad_year_availability() -> None:
    """届次可用性：部分届次已入库、部分届次取不到，不能混成一句话。"""
    print("=== 8c. 就业数据届次可用性 ===")
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT school_id FROM core_school WHERE name='滁州学院'").fetchone()
    finally:
        con.close()
    if not row:
        ok(False, "滁州学院应在库内")
        return
    d = gaps.by_school(row[0])
    gy = d.get("grad_years") or []
    ok(bool(gy), "单校接口给出就业数据届次可用性")
    years = {g["grad_year"]: g for g in gy}
    ok(2024 in years and years[2024]["available"],
       "滁州学院 2024 届校方原件已入库，届次层要标为可用")
    ok(2025 in years and years[2025]["blocked"]
       and years[2025]["terminal_reason"] == "not_public",
       "滁州学院 2025 届官网明示暂不公开，届次层要标为阻断")
    ok(any(g["available"] for g in gy) and any(g["blocked"] for g in gy),
       "同校存在「有原件的届次」与「被阻断的届次」并存")
    # 归因：校级有值 + 某届阻断 → 说「原件只有校级总体」，不能说「原件取不到」
    mc = d.get("major_coverage") or {}
    ok(mc.get("reason_code") == "NO_GRANULARITY",
       f"滁州学院按「原件只有校级总体」归因（实际 {mc.get('reason_code')}）")
    html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    ok("d.grad_years" in html, "前端单校查询展示届次可用性")
    ok("部分届次有校方原件、部分届次取不到" in html,
       "前端明写部分届次缺失不代表没有就业数据")
    pr = (ROOT / "webapp" / "parent_report.py").read_text(encoding="utf-8")
    ok("_school_employment_years_block" in pr, "家长报告含就业数据届次块")
    ok("school_employment_years" in html, "前端渲染家长报告的届次块")


def check_pending_verification() -> None:
    """待核实冲突：库内值与候选不一致、双方都不能直接采信，必须标「待核实」。"""
    print("=== 8d. 就业指标冲突待核实层 ===")
    s = gaps.summary()
    pv = s.get("pending_verification") or {}
    items = pv.get("items") or []
    ok(pv.get("total") == len(items), "待核实总数与明细一致")
    ok(pv.get("total") == 4,
       f"浙财两项按校方原件订正后待核实从 6 降到 4（当前 {pv.get('total')}）")
    ok(len(items) >= 1, f"审计「需回原件」冲突进入缺口页（{len(items)} 项）")
    ok(all(it.get("school_id") and it.get("metric_label") and it.get("grad_year")
           for it in items), "每条待核实冲突带 school_id/届次/指标名")
    ok(all(it.get("db_values") and it.get("candidate_values") for it in items),
       "每条同时给出库内值与候选值，不隐藏任何一方")
    ok(all("待核实" in (it.get("status_label") or "") for it in items),
       "状态文案明写「待核实」")
    note = pv.get("note") or ""
    ok("不采用任何一方" in note and "不进入家长报告" in note,
       "待核实层明写不采用任何一方、不进家长报告")
    ok("可参考同校其它专业" not in json.dumps(pv, ensure_ascii=False),
       "待核实层不含「可参考同校其它专业」措辞")
    # 单校接口同样能取到本校的待核实冲突
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        row = con.execute(
            "SELECT school_id FROM core_school WHERE name='浙江财经大学'").fetchone()
    finally:
        con.close()
    if row:
        d = gaps.by_school(row[0])
        pvs = d.get("pending_verification") or []
        ok(len(pvs) == 1, "浙财单校只剩 2024 全体落实率一项待核实")
        rvs = (d.get("resolved_verification") or {}).get("items") or []
        ok(len(rvs) == 2, "浙财单校带出两项已订正记录，不混入待核实")
    rvs_all = (s.get("resolved_verification") or {}).get("items") or []
    ok(len(rvs_all) == 2, "总览显示两项按校方原件订正并读回的冲突")
    ok(all(x.get("new_value") in (25.21, 22.66) for x in rvs_all),
       "已订正项的新值与读回结果一致")
    html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    ok("id=\"gaps-pending-rows\"" in html, "缺口页有待核实冲突表")
    ok("id=\"gaps-resolved-stats\"" in html, "缺口页有已订正统计块")
    ok("d.pending_verification" in html, "单校缺口查询展示待核实冲突")
    ok("d.resolved_verification" in html, "单校缺口查询展示已订正冲突")


def check_autoclosed_consumption() -> None:
    """历史届次 autoclosed：缺口页消费并展示结案原因，但绝不污染当前缺口归因。"""
    print("=== 8e. 历史届次 autoclosed 结案层 ===")
    import sys as _sys
    _sys.path.insert(0, str(ROOT / "tools"))
    import status_hist_close as shc  # noqa: E402

    raw = json.loads((ROOT / "data" / "employment" / "employment_report_status.json")
                     .read_text(encoding="utf-8"))
    ac_expected = [r for r in raw if r.get("status") == "autoclosed"]

    s = gaps.summary()
    hc = s.get("history_closure") or {}
    items = hc.get("items") or []
    ok(bool(ac_expected), f"台账有 autoclosed 记录（{len(ac_expected)} 条）")
    ok(hc.get("total_rows") == len(ac_expected) and len(items) == len(ac_expected),
       f"缺口页透出全部 autoclosed（{hc.get('total_rows')} / {len(ac_expected)}）")
    ok(hc.get("total_schools") == len({r.get("school") for r in ac_expected}),
       f"已结案院校数一致（{hc.get('total_schools')}）")
    ok(sum(b["rows"] for b in (hc.get("by_reason") or [])) == hc.get("total_rows"),
       "按结案原因聚合之和 = autoclosed 总数")
    codes = {b["code"] for b in (hc.get("by_reason") or [])}
    ok(codes <= set(shc.CLOSE_REASONS), f"结案原因码都在 status_hist_close 封闭码表内（{codes}）")
    ok({x["code"] for x in s["catalog"].get("history_close", [])} == set(shc.CLOSE_REASONS),
       "前端图例 history_close 码表与 status_hist_close 一致")
    ok(all(it.get("school_id") and it.get("close_reason") in shc.CLOSE_REASONS
           and it.get("close_reason_label") and it.get("close_note") for it in items),
       "每条结案记录带 school_id / 封闭原因码 / 中文原因 / 说明")
    ok(all("terminal_reason" not in it and "blocked" not in it for it in items),
       "结案条目本身不携带 terminal_reason/blocked 字段")

    # 运城学院 2020：原 need_original 结案行保留，但后续裁决 0.43 已入库 → 标 available + covered_by_live
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        yuncheng = con.execute(
            "SELECT school_id FROM core_school WHERE name='运城学院'").fetchone()
        # 找一个「有 autoclosed、但全无任何 terminal_reason」的学校验证零污染
        clean_sid = None
        for r in items:
            cand_sname = r["school_name"]
            if any(s.get("school") == cand_sname and s.get("terminal_reason") for s in raw):
                continue
            row = con.execute("SELECT school_id FROM core_school WHERE name=?",
                              (cand_sname,)).fetchone()
            if row:
                clean_sid = row[0]
                break
    finally:
        con.close()

    if yuncheng:
        d = gaps.by_school(yuncheng[0])
        y20 = {g["grad_year"]: g for g in (d.get("grad_years") or [])}.get(2020) or {}
        ok(y20.get("available") is True and y20.get("autoclosed") is True,
           "运城 2020 同时标 available（裁决值已入库）与 autoclosed（历史行结案事实）")
        hc20 = [x for x in (d.get("history_closure") or {}).get("items", [])
                if x.get("grad_year") == 2020]
        ok(bool(hc20) and all(x.get("covered_by_live") is True for x in hc20),
           "运城 2020 结案记录标 covered_by_live=True，不误导为仍无数据")

    if clean_sid:
        d2 = gaps.by_school(clean_sid)
        gy2 = d2.get("grad_years") or []
        ok(d2.get("attempt") is None, "纯 autoclosed 学校 attempt 为空，不被误判为当前站点阻断")
        ok(all(not g.get("blocked") and not g.get("terminal_reason")
               for g in gy2 if g.get("autoclosed")),
           "纯 autoclosed 届次 blocked=False 且 terminal_reason 为空")
        ok((d2.get("history_closure") or {}).get("total_rows", 0) > 0
           and all(g.get("autoclosed") for g in gy2 if g.get("autoclosed")),
           "单校接口 history_closure 与 grad_years 同步带出结案状态")

    html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    ok("id=\"gaps-hist-rows\"" in html and "function renderHistoryClosed" in html,
       "前端有历史结案卡片、原因/校名筛选与表格")
    ok("d.history_closure" in html and "y.autoclosed" in html,
       "单校缺口查询与届次可用性均展示 autoclosed")
    ok("不代表 2026 届缺报告" in html or "不作为 2026 届缺口原因" in html,
       "界面明写历史结案不等于 2026 届当前缺口")


def check_blocked_backlog() -> None:
    """受阻台账分桶：56 行去重、已有 ok/存活值不假报缺口、inbox 核验结果界面可查。"""
    print("=== 8f. 受阻报告台账去重与人工补件层 ===")
    raw = json.loads((ROOT / "data" / "employment" / "employment_report_status.json")
                     .read_text(encoding="utf-8"))
    expected_rows = [r for r in raw
                     if r.get("status") in ("no_pdf_link", "pdf_error", "image_pdf")]
    s = gaps.summary()
    bl = s.get("blocked_backlog") or {}
    items = bl.get("items") or []
    ok(bl.get("total_rows") == len(expected_rows) and len(items) == len(expected_rows),
       f"受阻台账行数与 status 台账一致（{bl.get('total_rows')}）")
    ok(bl.get("unique_school_years") == len({(r.get("school"), r.get("grad_year"))
                                             for r in expected_rows}),
       f"去重校届数正确（{bl.get('unique_school_years')}）")
    ok(sum(b["rows"] for b in bl.get("by_bucket") or []) == bl.get("total_rows"),
       "各分桶行数之和 = 受阻台账总数")
    ok(sum(c["rows"] for c in bl.get("by_category") or []) == bl.get("total_rows"),
       "各受阻类型行数之和 = 受阻台账总数")
    codes = {b["code"] for b in (bl.get("by_bucket") or [])}
    ok({x["code"] for x in s["catalog"].get("blocked_bucket", [])} ==
       {"HAS_OK_PEER", "HAS_LIVE_METRIC", "NO_URL_PLACEHOLDER", "MANUAL_BACKLOG"},
       "分桶字典封闭且四类齐全")
    ok(codes <= {b["code"] for b in s["catalog"]["blocked_bucket"]},
       "实际出现的分桶码均在字典内")
    ok(all(it["bucket"] != "MANUAL_BACKLOG" or (it["official_url"]
                                              and not it["has_ok_peer"]
                                              and it["live_school_metric_count"] == 0)
           for it in items),
       "「需人工判断补件」桶全部有入口 URL 且无同校同届 ok/存活校级指标")
    ok(all(it["official_url"] == "" for it in items if it["bucket"] == "NO_URL_PLACEHOLDER"),
       "无 URL 占位桶全部 official_url 为空")
    ok(all((it.get("attempt") is None or it.get("bucket")) for it in items),
       "受阻台账独立成层，不覆盖现有缺口 attempt 结构")
    ok(bl.get("manual_priority_rows") == sum(1 for it in items if it.get("manual_priority"))
       and bl["manual_priority_unique_school_years"] >= 1,
       f"人工补件优先计数自洽（{bl.get('manual_priority_rows')} 行 / "
       f"{bl.get('manual_priority_unique_school_years')} 校届）")
    inbox = bl.get("inbox_review") or []
    ok(len(inbox) == 2 and {x.get("verdict") for x in inbox} ==
       {"SKIP_ALREADY_OK", "APPLIED"},
       "inbox 两份本地 PDF 的核验结论已带出（河南科技已拍板入库）")
    mc_item = next((y for y in inbox if y.get("metric_candidate")), {})
    mc = mc_item.get("metric_candidate") or {}
    ok(bool(mc) and mc.get("value_num") == 95.64 and mc.get("school_id")
       and (mc_item.get("applied") or {}).get("metric_id") == 545,
       "河南科技学院 2023 年终 95.64 台账带 school_id 与已入库 metric_id 545")
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        row545 = con.execute(
            "SELECT value_num, level_scope, school_id FROM ref_employment_metric "
            "WHERE metric_id=545").fetchone()
    finally:
        con.close()
    ok(bool(row545) and abs(row545[0] - 95.64) < 1e-9 and row545[1] == "全体"
       and row545[2] == mc.get("school_id"),
       "活库 metric 545 读回 = 河南科技学院 2023 全体 95.64")

    html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    ok("id=\"gaps-bl-rows\"" in html and "function renderBlockedBacklog" in html
       and "gaps-bl-bucket" in html, "前端受阻台账有筛选下拉、校名输入与表格")
    ok("gaps-bl-inbox" in html and "x.verdict === 'APPLIED'" in html,
       "前端展示 inbox 核验结果，并按 verdict 切换「已拍板入库 / 待拍板候选」标签")


def main() -> int:
    before = _fp()
    s = check_summary()
    check_major_coverage(s)
    check_school(s)
    check_manual_status()
    check_line_units()
    check_grad_year_availability()
    check_pending_verification()
    check_autoclosed_consumption()
    check_blocked_backlog()
    check_frontend_entry()
    print("=== 9. 只读性 ===")
    after = _fp()
    ok(before == after, f"接口调用后 DB 未被写入（{before} -> {after}）")

    print(f"\nPASS {PASS} FAIL {FAIL}")
    if FAIL:
        for f in FAILS:
            print(" -", f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
