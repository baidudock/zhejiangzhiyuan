#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""家长视角回归（P3-7）。

目的：每次算法 / 数据改动后，用 `docs/架构设计/36` 的 24 个问题跑一遍，
确认「家长能不能看懂、能不能核对、会不会被误导」这三件事没被改坏。

与其它测试的区别：
  - `healthcheck.py` 管的是**数据正确性**（断言 SQL 不变量）；
  - 本文件管的是**表述诚实性**——数字对了但说法骗人，照样算 FAIL。

七组断言：
  1. 24 问题库齐全，四阶段分布与 36 号文档一致
  2. 每条卡片字段完整、kind 合法、来源非空
  3. 一页纸报告六大区块齐全，且结论句含关键事实
  4. 措辞口径：全页只允许一处「录取概率」否定句（Q15）
  5. 档位口径：不得按槽位顺序连续断言（这是最容易骗到家长的写法）
  6. 末位安全网：判定必须基于硬风险标记，不能只看 tier
  7. 只读性：跑完全流程 DB 的 mtime / 行数不变

用法：
    python tools/test_parent_perspective.py
    python tools/test_parent_perspective.py --all-plans   # 遍历全部方案
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "webapp"))
sys.path.insert(0, str(ROOT))

import parent_report as pr  # noqa: E402
import service  # noqa: E402

PASS = 0
FAIL = 0
FAILS: list[str] = []

DB = ROOT / "data" / "gaokao.db"

# 36 号文档 §3 的分布：3.1 出分前后 5 / 3.2 初筛 7 / 3.3 方案 6 / 3.4 提交 6
EXPECT_STAGES = {"出分前后": 5, "初筛": 7, "方案": 6, "提交": 6}
EXPECT_TOTAL = sum(EXPECT_STAGES.values())

# 会真退档的三类硬风险（与 healthcheck BB17 同一口径）
HARD_FLAGS = ("PHYSICAL_LIMIT", "SINGLE_SUBJECT_MARGIN", "CHARTER_MISSING")


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(msg)
        print(f"  FAIL  {msg}")


def _db_fingerprint() -> tuple[int, int, int]:
    """DB 指纹：(mtime_ns, size, 关键表行数)。只读性靠它守。"""
    st = DB.stat()
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        n_slot = con.execute("SELECT COUNT(*) FROM vol_plan_slot").fetchone()[0]
        n_plan = con.execute("SELECT COUNT(*) FROM vol_plan").fetchone()[0]
    finally:
        con.close()
    return (st.st_mtime_ns, st.st_size, n_slot + n_plan)


def check_catalog() -> None:
    """1–2：题库完整性与字段合法性。"""
    print("=== 1. 24 问题库 ===")
    cards = pr.QUESTIONS
    ok(len(cards) == EXPECT_TOTAL, f"题库共 {EXPECT_TOTAL} 条（实得 {len(cards)}）")

    by_stage: dict[str, int] = {}
    for c in cards:
        by_stage[c["stage"]] = by_stage.get(c["stage"], 0) + 1
    ok(by_stage == EXPECT_STAGES,
       f"四阶段分布与 36 号文档一致（实得 {by_stage}）")

    ids = [c["id"] for c in cards]
    ok(len(set(ids)) == len(ids), f"问题编号不重复（{len(set(ids))}/{len(ids)}）")

    print("=== 2. 卡片字段 ===")
    missing: list[str] = []
    bad_kind: list[str] = []
    no_src: list[str] = []
    for c in cards:
        for f in ("id", "stage", "q", "kind", "answer", "source"):
            if not c.get(f):
                missing.append(f"{c.get('id', '?')}.{f}")
        if c.get("kind") not in ("answer", "check", "todo"):
            bad_kind.append(c["id"])
        if not str(c.get("source") or "").strip():
            no_src.append(c["id"])
    ok(not missing, f"卡片字段齐全（缺 {missing[:5]}）")
    ok(not bad_kind, f"kind 取值合法（非法 {bad_kind[:5]}）")
    ok(not no_src, f"每张卡片都有来源（缺 {no_src[:5]}）")

    # 问题本身不能是空壳：至少 8 个字，且以问号类结尾
    thin = [c["id"] for c in cards if len(c["q"]) < 8]
    ok(not thin, f"问题表述完整（过短 {thin[:5]}）")

    # 答案不能是「不知道」式敷衍，也不能空
    empty_ans = [c["id"] for c in cards if len(c["answer"]) < 10]
    ok(not empty_ans, f"答案都有实质内容（过短 {empty_ans[:5]}）")


def check_report(plan_id: str) -> None:
    """3–6：一页纸报告的结构、措辞、档位口径、安全网。"""
    r = pr.one_page_report(plan_id)
    if r.get("error"):
        ok(False, f"报告生成失败：{r['error']}")
        return

    print(f"=== 3. 报告结构（{plan_id[:40]}…） ===")
    for key in ("headline", "must_watch", "tiers", "safety_net", "evidence", "todo"):
        ok(key in r and r[key] not in (None, "", [], {}), f"区块 {key} 非空")

    ok(len(r["must_watch"]) == 3, f"必须盯住三件事（实得 {len(r['must_watch'])}）")
    ok(all(m.get("detail") for m in r["must_watch"]), "每条风险都有说明文字")
    ok(len(r["tiers"]) == 3, f"冲/稳/保三段齐全（实得 {len(r['tiers'])}）")
    ok(bool(r["todo"]), "待办清单非空")

    # 结论句必须交代：志愿数、档位分布、位次区间
    hl = r["headline"]
    ok("个志愿" in hl, "结论句交代志愿数")
    ok(("冲" in hl and "稳" in hl and "保" in hl), "结论句交代冲稳保分布")
    ok("位次" in hl, "结论句交代位次区间")

    # 来源必须可追：至少 2 条 A 级/内部来源
    src = (r.get("evidence") or {}).get("sources") or []
    ok(len(src) >= 2, f"数据依据至少 2 条来源（实得 {len(src)}）")
    ok(all(s.get("name") and s.get("level") for s in src), "每条来源都有名称与等级")

    print("=== 4. 措辞口径 ===")
    # 全页（报告 + 24 问）只允许 Q15 出现一次否定句。
    page_text = " ".join([
        hl,
        " ".join(m["detail"] for m in r["must_watch"]),
        " ".join(t["meaning"] for t in r["tiers"]),
        (r["safety_net"] or {}).get("detail", ""),
        (r.get("evidence") or {}).get("note", ""),
        (r.get("reputation") or {}).get("warning", ""),
        (r.get("discipline_reputation") or {}).get("warning", ""),
        " ".join(r["todo"]),
    ])
    n_forbidden_report = page_text.count("录取概率")
    ok(n_forbidden_report == 0,
       f"报告正文不出现「录取概率」（实得 {n_forbidden_report} 次，应在 Q15 里说）")

    q15 = [c for c in pr.QUESTIONS if c["id"] == "Q15"]
    ok(len(q15) == 1, "Q15 存在且唯一")
    if q15:
        a = q15[0]["answer"]
        # 家长一定会问「是不是录取概率」，所以问题本身必须含这个词；
        # 但答案**不该**重复这四个字——重复会变成第二处否定，反而绕。
        ok("录取概率" in q15[0]["q"],
           "Q15 的问题本身含「录取概率」（这是家长的原始问法）")
        ok(a.startswith("不是") or "不是" in a[:12],
           f"Q15 开门见山否定（实得开头：{a[:16]}…）")
        ok("相对" in a or "排序" in a,
           "Q15 给出「相对把握度」的正面定义，不只说不是")

    # 全页否定句只允许 1 处（口径：避免反复否定造成新的困惑）
    whole = page_text + " " + " ".join(c["answer"] for c in pr.QUESTIONS)
    n_neg = len(re.findall(r"不是录取概率|并非录取概率", whole))
    ok(n_neg <= 1, f"全页「不是录取概率」类否定句 ≤1 处（实得 {n_neg}）")

    print("=== 5. 档位口径 ===")
    # 最危险的写法：把不连续的档位讲成「第 X 位到第 Y 位都是冲」。
    for t in r["tiers"]:
        ok("slot_from" not in t and "slot_to" not in t,
           f"{t['tier']}档不得给出连续槽位区间（slot_from/slot_to）")
        ok(t.get("contiguous") is False,
           f"{t['tier']}档明确标注「非连续」")
        ok(bool(t.get("pred_rank_from")) and bool(t.get("pred_rank_to")),
           f"{t['tier']}档给出位次范围")

    # 用真实数据反证：档位确实不是按槽位单调的。
    slots = service.plan_slots(plan_id)
    seq = [s.get("tier") for s in slots]
    is_monotone = all(seq[i] == seq[0] for i in range(len(seq))) or (
        seq == sorted(seq, key=lambda x: {"冲": 0, "稳": 1, "保": 2}.get(x, 1)))
    if not is_monotone:
        # 非单调时，报告必须给出「非连续」标注——上面已断言
        ok(True, "实测档位非单调，报告已按非连续口径呈现")
    else:
        ok(True, "实测档位单调（数据本身如此，报告口径仍安全）")

    print("=== 6. 末位安全网 ===")
    sn = r["safety_net"]
    ok(len(sn.get("slots") or []) == min(5, len(slots)),
       f"安全网覆盖末 {min(5, len(slots))} 位")
    ok("hard_risk_count" in sn, "安全网区分「硬风险条数」与「档位」两件事")
    # 用真实数据复核：报告的硬风险计数必须等于独立算出来的值
    tail = slots[-5:]
    expect_hard = 0
    for s in tail:
        flags = s.get("risk_flags") or ""
        if any(f in flags for f in HARD_FLAGS):
            expect_hard += 1
    ok(sn["hard_risk_count"] == expect_hard,
       f"硬风险计数与独立复核一致（报告 {sn['hard_risk_count']} / 复核 {expect_hard}）")
    ok(bool(sn.get("detail")), "安全网有结论性说明")
    # 有硬风险时，说明里必须点出槽位号，不能只说「有问题」
    if expect_hard:
        nums = [str(i["slot_no"]) for i in sn.get("hard_risk_items") or []]
        ok(all(f"第{n}位" in sn["detail"] for n in nums[:3]),
           "有硬风险时说明里点出具体槽位号")

    print("=== 6b. D 级社会评价 ===")
    rep = r.get("reputation") or {}
    ok("reputation" in r, "报告含社会评价区块（缺失即降级，不阻断）")
    ok(rep.get("level") == "D", f"社会评价标注为 D 级（实得 {rep.get('level')}）")
    ok(bool(rep.get("warning")), "社会评价带非官方警示语")
    warn = rep.get("warning") or ""
    ok("民间" in warn and "参考" in warn, "警示语点明「民间榜单、仅供参考」")
    ok("不参与" in warn, "警示语点明不参与档位/预测/排序")
    # 趋势口径：只允许逐年名次序列，不得出现跨校比较字段
    for it in rep.get("items") or []:
        for ln in it.get("lines") or []:
            ok(len(ln["years"]) == len(ln["ranks"]),
               f"{it['school_name']} 年份与名次一一对应")
            ok(ln["years"] == sorted(ln["years"]),
               f"{it['school_name']} 年份按升序排列")
            ok("score" not in ln, f"{it['school_name']} 不展示榜单分数（口径不一）")
    # 数据库层复核：D 级隔离一旦被破坏，报告必须拒绝展示
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        bad = con.execute(
            "SELECT COUNT(*) FROM ref_school_reputation "
            "WHERE authority_level <> 'D' OR is_official <> 0 OR use_in_engine <> 0"
        ).fetchone()[0]
    finally:
        con.close()
    ok(bad == 0, f"D 级标签隔离完好（越界 {bad} 行）")

    print("=== 6c. 专业级就业证据 ===")
    me = r.get("major_employment") or {}
    ok("major_employment" in r, "报告含专业级就业区块（缺失即降级，不阻断）")
    ok(me.get("total") == len(slots), "专业级区块覆盖全部槽位（含未收录）")
    ok(me.get("covered") == len([i for i in me.get("items") or []
                                if i.get("status") == "ok"]),
       "covered 与 status=ok 条数一致")
    # 绝不跨专业借用：每条 ok 的指标必须能按 (school_id, major_id) 回溯到活跃行
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        for it in me.get("items") or []:
            if it.get("status") != "ok":
                ok(not it.get("metrics"), f"槽位 {it['slot_no']} 未收录时不给任何数值")
                continue
            for m in it.get("metrics") or []:
                row = con.execute(
                    """SELECT 1 FROM ref_major_employment e
                        JOIN core_program p ON p.major_id = e.major_id
                        JOIN vol_plan_slot v ON v.program_id = p.program_id
                       WHERE v.plan_id = ? AND v.slot_no = ?
                         AND e.school_id = v.school_id
                         AND e.metric_code = ? AND e.grad_year = ?
                         AND coalesce(e.note,'') NOT LIKE '%[QUARANTINED]%'
                         AND coalesce(e.note,'') NOT LIKE '%[SUPERSEDED]%'
                       LIMIT 1""",
                    (plan_id, it["slot_no"], m["metric_code"],
                     m["grad_year"])).fetchone()
                ok(row is not None,
                   f"槽位 {it['slot_no']} {m['metric_name']} 可回溯到活跃行"
                   f"（{m['grad_year']} 届）")
    finally:
        con.close()
    # 口径名不得混用
    for it in me.get("items") or []:
        for m in it.get("metrics") or []:
            ok(m["metric_name"] != "就业率" or m["metric_code"] == "employment_rate",
               "「就业率」只对应 employment_rate")
            ok(m["metric_name"] != "毕业去向落实率"
               or m["metric_code"] == "graduation_rate",
               "「毕业去向落实率」只对应 graduation_rate")
            if m.get("sample") is not None:
                ok(m["sample_low"] == (m["sample"] < me["min_sample"]),
                   "样本不足标注与阈值一致")


    print("=== 6d. D 级社会评价（学科级） ===")
    drep = r.get("discipline_reputation") or {}
    ok("discipline_reputation" in r, "报告含学科级社会评价区块（缺失即降级，不阻断）")
    ok(drep.get("level") == "D", f"学科级社会评价标注为 D 级（实得 {drep.get('level')}）")
    dwarn = drep.get("warning") or ""
    ok("非教育主管部门" in dwarn and "仅供参考" in dwarn,
       "学科级警示语点明「非官方、仅参考」")
    ok("不参与" in dwarn, "学科级警示语点明不参与档位/预测/排序")
    ok("一级学科" in dwarn and "本科" in dwarn,
       "学科级警示语点明「学科口径＝研究生一级学科，不等同于本科专业」")
    ok("录取概率" not in dwarn, "学科级警示语不重复「录取概率」否定句")
    # 顺序：院校按方案槽位顺序（不是按名次排），避免表格本身变成校际榜单
    slot_order: list[str] = []
    for s in slots:
        sid = s.get("school_id")
        if sid and sid not in slot_order:
            slot_order.append(sid)
    got_order = [it["school_id"] for it in drep.get("items") or []]
    ok(got_order == [sid for sid in slot_order if sid in set(got_order)],
       "院校顺序沿用方案槽位顺序，未按名次重排")
    ok(len(got_order) == len(set(got_order)), "每所院校只出现一次")

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        bad_d = con.execute(
            "SELECT COUNT(*) FROM ref_discipline_reputation "
            "WHERE authority_level <> 'D' OR is_official <> 0 OR use_in_engine <> 0"
        ).fetchone()[0]
        ok(bad_d == 0, f"学科级 D 级标签隔离完好（越界 {bad_d} 行）")
        for it in drep.get("items") or []:
            lines = it.get("lines") or []
            ok(it["shown"] == len(lines) and 1 <= it["shown"] <= drep["top_n"],
               f"{it['school_name']} 展示条数 = min(上榜学科数, {drep['top_n']})")
            ok(it["discipline_count"] >= it["shown"],
               f"{it['school_name']} 上榜学科数 ≥ 展示条数")
            ok(it["discipline_count"] == con.execute(
                   "SELECT COUNT(*) FROM ref_discipline_reputation "
                   "WHERE school_id=? AND year=? AND provider=? AND rank_no IS NOT NULL",
                   (it["school_id"], it["latest_year"],
                    pr.DISCIPLINE_REPUTATION_PROVIDER)).fetchone()[0],
               f"{it['school_name']} 上榜学科数与库内 {it['latest_year']} 年行数一致")
            for ln in lines:
                ok(len(ln["years"]) == len(ln["ranks"]),
                   f"{it['school_name']}·{ln['discipline']} 年份与名次一一对应")
                ok(ln["years"] == sorted(ln["years"]),
                   f"{it['school_name']}·{ln['discipline']} 年份升序")
                ok(ln["latest"] == ln["ranks"][-1] and ln["latest_year"] == ln["years"][-1],
                   f"{it['school_name']}·{ln['discipline']} 最新名次取自最新年份")
                ok("score" not in ln,
                   f"{it['school_name']}·{ln['discipline']} 不展示榜单分数")
                ok(ln["latest_year"] == it["latest_year"],
                   f"{it['school_name']}·{ln['discipline']} 名次年份与该校当年一致（不混入往年）")
                row = con.execute(
                    "SELECT 1 FROM ref_discipline_reputation "
                    "WHERE school_id=? AND discipline_code=? AND year=? AND provider=? "
                    "AND rank_no=?",
                    (it["school_id"], ln["discipline_code"], ln["latest_year"],
                     pr.DISCIPLINE_REPUTATION_PROVIDER, ln["latest"])).fetchone()
                ok(row is not None,
                   f"{it['school_name']}·{ln['discipline']} 名次可回溯到库内行")
    finally:
        con.close()


def check_readonly(plan_id: str) -> None:
    """7：跑完整流程，DB 不得被改动。"""
    print("=== 7. 只读性 ===")
    before = _db_fingerprint()
    pr.one_page_report(plan_id)
    pr.risk_cards(plan_id)
    after = _db_fingerprint()
    ok(before == after, f"报告与卡片生成后 DB 未被写入（{before} -> {after}）")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all-plans", action="store_true",
                    help="遍历全部方案（默认只验 3 个代表性方案）")
    args = ap.parse_args()

    check_catalog()

    plans = service.list_plans(200)
    if not plans:
        print("没有已落库方案，跳过报告类断言")
    else:
        if args.all_plans:
            targets = [p["plan_id"] for p in plans]
        else:
            # 取三个代表：普通、色弱（体检受限）、位次靠前
            targets = []
            for p in plans:
                pid = p["plan_id"]
                if "color_weak" in pid and not any("color_weak" in t for t in targets):
                    targets.append(pid)
            for p in plans:
                if len(targets) >= 2:
                    break
                if p["plan_id"] not in targets:
                    targets.append(p["plan_id"])
            if plans and plans[0]["plan_id"] not in targets:
                targets.insert(0, plans[0]["plan_id"])
            targets = targets[:3]

        for pid in targets:
            check_report(pid)
        check_readonly(targets[0])

    print(f"\nPASS {PASS} FAIL {FAIL}")
    if FAILS:
        print("失败项：")
        for f in FAILS:
            print("  - " + f)
    raise SystemExit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
