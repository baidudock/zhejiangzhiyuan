#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""方案导出：把 80 志愿方案导出成家长/考生能直接用的表。

三种格式：
  --format csv    一张表（默认），UTF-8 BOM，Excel 双击能开
  --format md     Markdown 表格，便于贴进微信/文档
  --format json   结构化，便于二次开发

用法：
  python tools/plan_export.py --plan demo-2026-20000
  python tools/plan_export.py --plan demo-2026-20000 --format md --out out/plan.md
  python tools/plan_export.py --list
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
sys.path.insert(0, str(ROOT / "tools"))

from plan_boundary import boundary_notes  # noqa: E402

TIER_ORDER = {"冲": 0, "稳": 1, "保": 2}

# 「相对把握度」的口径脚注。只进 MD，不进 CSV ——
# CSV 是纯数据表，塞说明会破坏列数，家长拿去做透视就炸了。
# 实测锚点的来源见 tools/diag/diag_plan_prob_truth.py（可重跑复核）。
#
# ★ 2026-12-23 口径变更：把握度改由**校准误差分布的生存函数**给出
#   （etl/tier_calibration.py），不再用「相对波动带中点的 sigmoid」。
#   旧口径下保档只显示 78%（真实兑现 99.1%）、稳档 65%（真实 58.7%），
#   两档读数几乎重合；新口径下档位与读数来自同一个分布，彼此自洽。
PROB_FOOTNOTE = [
    "> **关于「相对把握度」：这不是录取概率。**",
    "> 录取是 1:1 投档的阈值判定（位次够就投档并录取），不是随机抽签。",
    "> 这个数表示「目标年的投档线会不会落在我后面」的把握程度，",
    "> 按历史预测误差分布校准而来，用于横向排序。",
    ">",
    "> **分档与把握度是同一套口径**：保档 = 把握度 ≥ 95%，稳档 = 75%–95%，",
    "> 冲档 = < 75%。档位边界就是把握度曲线上 95% / 75% 那两个点。",
    ">",
    "> 真实录取率的实测锚点（12 个 2026 方案、957 个可与当年投档线比对的槽位）：",
    "> 冲档 **72.9%**　稳档 **82.0%**　保档 **94.5%**",
    "> （同期引擎读数均值 74.2% / 87.0% / 97.4%）。",
    "> 换句话说：保档的实际含义是「几乎必录」，冲档才是真的要赌。",
]


def fetch(con: sqlite3.Connection, plan_id: str) -> tuple[dict, list[dict]]:
    """取一个方案的 (head, slots) 与 profile。

    ★ 不用 `v_vol_plan_output` 一条 SQL 取槽位：该视图 `LEFT JOIN
      v_program_gate_all`（141,462 行）且用标量子查询取 target_year/segment，
      SQLite 无法把 `program_id` 下推，只能整份物化 —— 实测 80 个槽位 3.28 秒。

      改成两步（3.28s → 0.42s）：
        ① 读 `vol_plan_slot` + 两张小表（`school_fee_range` / `school_location`）；
        ② 用这 80 个 program_id 做 `IN (...)` 查闸门字段（IN 能下推）。
      字段是**读**出来的，不是算出来的 —— 与「API 层绝不重算」不冲突。

      这一步同时解决了口径问题：`v_vol_plan_output` 的 `school_tuition` 是章程
      原始拼接串（混着奖学金/住宿费），只有 `school_fee_range` 是清洗后的区间。
    """
    con.row_factory = sqlite3.Row
    head = con.execute(
        "SELECT * FROM v_vol_plan_overview WHERE plan_id = ?", (plan_id,)).fetchone()
    if head is None:
        raise SystemExit(f"方案不存在：{plan_id}")
    head = dict(head)
    prof = con.execute(
        "SELECT * FROM vol_candidate_profile WHERE profile_id = ?", (plan_id,)).fetchone()
    prof = dict(prof) if prof else {}

    ty, seg = head.get("target_year"), head.get("segment")
    slots = con.execute(
        """SELECT s.slot_no, s.tier, s.program_id, s.school_id, s.school_name,
                  s.enroll_name, s.enroll_level, s.plan_count, s.tuition,
                  s.predicted_rank, s.band_lo, s.band_hi, s.admit_prob,
                  s.tier_lo, s.tier_hi,
                  s.rank_gap, s.risk_flags, s.note AS slot_note,
                  f.tuition_lo, f.tuition_hi,
                  l.province, l.city, l.campus_name
             FROM vol_plan_slot s
             LEFT JOIN school_fee_range f ON f.school_id = s.school_id AND f.year = ?
             LEFT JOIN school_location  l ON l.school_id = s.school_id AND l.year = ?
            WHERE s.plan_id = ?
            ORDER BY s.slot_no""", (ty, ty, plan_id)).fetchall()
    rows = [dict(r) for r in slots]
    if not rows:
        return (head, rows), prof

    pids = [r["program_id"] for r in rows]
    marks = ",".join("?" * len(pids))
    gates = {
        g["program_id"]: dict(g)
        for g in con.execute(
            f"""SELECT program_id, charter_match, language_limit, gender_limit,
                       program_language_limit, program_gender_lock,
                       physical_limit, physical_ref, physical_advice,
                       school_tuition, school_campus, charter_url,
                       req_text AS subject_req, special_type, gender_lock
                  FROM v_program_gate_all
                 WHERE program_id IN ({marks}) AND year = ? AND batch = ?""",
            (*pids, ty, seg)).fetchall()
    }
    phys_id = prof.get("physical_profile_id") or "DEFAULT"
    pgates = {
        g["program_id"]: dict(g)
        for g in con.execute(
            f"""SELECT program_id, decision, condition_cn, reason
                  FROM cached_physical_gate
                 WHERE profile_id = ? AND program_id IN ({marks})""",
            (phys_id, *pids)).fetchall()
    }

    for r in rows:
        g = gates.get(r["program_id"], {})
        for k in ("charter_match", "language_limit", "gender_limit",
                  "program_language_limit", "program_gender_lock",
                  "physical_limit", "physical_ref", "physical_advice",
                  "school_tuition", "school_campus", "charter_url",
                  "subject_req", "special_type", "gender_lock"):
            r[k] = g.get(k)
        pg = pgates.get(r["program_id"], {})
        # 缓存里没有就保持 None —— 「查不到」≠「判定为无限制」
        r["physical_decision"] = pg.get("decision")
        r["physical_condition"] = pg.get("condition_cn")
        r["physical_reason"] = pg.get("reason")
    return (head, rows), prof


def _fmt_pct(v) -> str:
    return "" if v is None else f"{float(v) * 100:.0f}%"


def _fmt_num(v) -> str:
    if v is None:
        return ""
    f = float(v)
    return str(int(f)) if f == int(f) else f"{f:.1f}"


def _tuition_span(v) -> str:
    """校级学费是「多档拼接」字符串，如 "15000元/年; 8000元/年; 5000元/年"。

    它不是该专业的学费（专业学费要靠招生计划书逐专业取，库内覆盖率仅 1.9%）。
    所以这里只给**校级区间**，明确标成「校级」而不是冒充专业学费。
    一校一档 → 直接给数；多档 → 给「min–max」。

    ★ 新链路请优先用 `_fee_span(r)`：它读的是 `school_fee_range`（已清洗），
      而本函数只是对**原始拼接串**兜底。原始串混着奖学金/住宿费
      （4,286 条里 1,605 条不是学费），区间会变成「300–5000」。
    """
    if v is None or v == "":
        return ""
    nums = [float(x) for x in re.findall(r"\d{3,6}(?:\.\d+)?", str(v).replace(",", ""))]
    if not nums:
        return ""
    if len(nums) == 1:
        return f"{int(nums[0])}"
    return f"{int(min(nums))}–{int(max(nums))}"


def _fee_span(r: dict) -> str:
    """校级学费区间（读 `school_fee_range.tuition_lo/hi`，已剔除奖助/住宿/杂费）。"""
    lo, hi = r.get("tuition_lo"), r.get("tuition_hi")
    if lo is None:
        return ""
    return f"{int(lo)}" if int(lo) == int(hi) else f"{int(lo)}–{int(hi)}"


def _fee_text(r: dict) -> str:
    """学费展示：专业级优先 → 校级区间（标明「校级」）→ 未知。

    ★ 专业级值 <2000 元一律判为**不可信**并回落校级区间。
      历史方案槽位里混进了 48 个 500/700/800 元的值 —— 那是奖学金或住宿费
      （章程原文 4,286 条学费条款里 1,605 条不是学费），不是学费。
      公办专科最低约 2,500 元，2,000 以下不可能是学费。
      这一层是**展示侧兜底**：引擎侧已改为只落专业级值，但已存库的旧方案
      不会被重算，必须在这里挡住。
    """
    major = _fmt_num(r.get("tuition"))
    if major:
        try:
            if float(major) >= 2000:
                return major
        except (TypeError, ValueError):
            return major
    span = _fee_span(r)
    return f"校级{span}" if span else "未知"


def _location_text(r: dict) -> str:
    """办学地点：省·市 + 校区名。提不出就留空，不猜。"""
    prov, city = r.get("province"), r.get("city")
    if city and prov and city != prov:
        txt = f"{prov}·{city}"
    else:
        txt = city or prov or ""
    campus = r.get("campus_name")
    return f"{txt} {campus}".strip() if campus else txt


# --------------------------------------------------------------------------
# 已移除：条款裁剪（_physical_relevant / _major_matches / _split_outside_brackets）
#
# 曾经试图把校级体检条款裁剪成「与本专业真正相关」的片段。实测失败：
#   · 括号内标点会把条款切成碎片（「色盲、色弱」→ 「色觉异常（色盲」「色弱）…」）
#   · 引号边界会产出半截专业名（「"大气科学」）
#   · 条款里「不予录取医学类」与专业名「临床医学」的类映射能漏判
# 现在改为**结构化判定**：cached_physical_gate 做专业级匹配，
# 判定结论（block/warn + 受限条件）直接进导出表，条款原文作为备查列保留。
# 裁剪逻辑留着反而会让人误以为导出列是裁剪过的。
# --------------------------------------------------------------------------


COLUMNS = [
    ("slot_no", "序号"),
    ("tier", "档位"),
    ("school_name", "院校"),
    ("enroll_name", "专业"),
    ("enroll_level", "层次"),
    ("plan_count", "计划数"),
    ("tuition", "专业学费"),
    ("school_tuition", "校级学费区间"),
    ("predicted_rank", "预测位次"),
    ("band_lo", "预测波动带下沿"),
    ("band_hi", "预测波动带上沿"),
    # ★ 档位边界（2026-12-23）：保/稳分界、稳/冲分界。
    #   与上面的「预测波动带」不是一回事 ——
    #     预测波动带 = 真实投档线**可能落在哪**（预测区间）
    #     档位边界 = 我**能不能录**（录取信心区间），按历史预测误差分布校准
    #   分档用的是这一对边界，不是波动带。
    ("tier_lo", "档位边界下沿"),
    ("tier_hi", "档位边界上沿"),
    # ★ 曾经叫「录取概率」（2026-12-10 改，踩坑 #81）。
    #   这个数来自 volunteer_plan._prob_of()：把「考生位次相对档位边界
    #   的位置」过一遍**校准误差分布的生存函数**
    #   （P(真实投档位次 ≥ 考生位次)），锚点与档位边界一一对应：
    #     保/稳分界 → 95%，稳/冲分界 → 75%。
    #   它是**相对把握度**，不是频率概率：录取是阈值判定（1:1 投档，位次
    #   够就录），不是抽签；这里估的是「目标年的线会落在哪里」这个不确定性。
    #   实测（12 个 2026 方案 / 957 个可与当年投档线比对的槽位）：
    #     冲档 引擎 74.2% → 真实 72.9%
    #     稳档 引擎 87.0% → 真实 82.0%
    #     保档 引擎 97.4% → 真实 94.5%
    #   （旧口径是 冲 24.3%→18.5% / 稳 54.8%→58.7% / 保 81.1%→99.1%，
    #     保档差 18pp，家长会把安全网读弱；而且稳档真实兑现率只有 51.4%，
    #     说「稳」却只有一半录得上。）
    #   继续叫「概率」等于让家长拿一个未校准的数去做取舍。改名为
    #   「相对把握度」，并在 MD 脚注里给出实测锚点，把真实口径还回去。
    ("admit_prob", "相对把握度"),
    ("rank_gap", "位次差"),
    ("subject_req", "选考要求"),
    ("language_limit", "语种限制"),
    ("gender_limit", "性别限制"),
    # ★ 专业级限制**单独一列**，家长要能看出「这个限制只针对本专业，
    #   不是全校」。否则「语种限制=英语」会被误读成「该校只招英语考生」。
    ("program_language_limit", "语种限制(专业级)"),
    ("program_gender_lock", "性别限制(专业级)"),
    ("physical_decision", "体检结论"),
    ("physical_condition", "体检受限条件"),
    ("physical_limit", "体检条款原文"),
    ("special_type", "专项类型"),
    ("school_location", "办学地点"),
    ("charter_match", "章程匹配"),
]

# 体检判定结论 → 家长看得懂的话。
# 内部是英文枚举，直接印给家长没有意义。
# 注意：block / warn 都只是**提示**，不是「不能报」。
# 教学〔2003〕3号第三部分明确「学校不得以此为依据拒绝录取」，
# 所以 warn 的措辞必须比 block 轻，否则家长会误以为整个志愿作废。
_PHYSICAL_DECISION = {
    "pass": "无限制",
    "warn": "有退档风险（可报，需自行确认）",
    "block": "不符合体检要求（1:1 投档会退档）",
}


def _risk_text(flags: str | None) -> str:
    """把内部风险码翻译成家长看得懂的话。

    内部码是为机器设计的（PHYSICAL_LIMIT / SMALL_PLAN:2 …），
    直接印给家长等于没翻译。这里做一层映射：
      · SMALL_PLAN:n  → 小计划(n人)：投档线容易因大小年波动
      · PHYSICAL_LIMIT:x → 体检受限(x)
      · CHARTER_MISSING → 无章程数据（需自行核对）
      · W_NO_LINE / NO_LINE → 无往年投档线
      · PROXY_FORECAST → 同校同类估算（本段无历史，非该专业自身数据）
      · 其余原样保留
    """
    if not flags:
        return ""
    out = []
    for f in flags.split(";"):
        f = f.strip()
        if not f:
            continue
        code, _, val = f.partition(":")
        if code == "SMALL_PLAN":
            out.append(f"小计划({val}人)")
        elif code == "PHYSICAL_LIMIT":
            out.append(f"体检受限({val})" if val else "体检受限")
        elif code == "CHARTER_MISSING":
            out.append("无章程数据")
        elif code in ("NO_LINE", "W_NO_LINE"):
            out.append("无往年投档线")
        elif code == "SINGLE_SUBJECT_MARGIN":
            out.append(f"单科临界({val})" if val else "单科临界")
        elif code == "PROXY_FORECAST":
            out.append("同校同类估算（非自身历史）")
        else:
            out.append(f)
    return " / ".join(out)


def to_csv_text(head: dict, rows: list[dict]) -> str:
    """渲染成 CSV 文本（不含 BOM —— 由调用方决定要不要加）。

    拆出纯文本版本是为了让 Web 层能直接返回响应体，
    而不必在磁盘上落一个临时文件再读回来。
    """
    buf = io.StringIO()
    # utf-8-sig：Excel 直接双击能正确识别中文，不会乱码
    w = csv.writer(buf)
    w.writerow([c[1] for c in COLUMNS])
    for r in rows:
        vals = []
        for k, _ in COLUMNS:
            if k == "admit_prob":
                vals.append(_fmt_pct(r.get(k)))
            elif k == "tuition":
                # 「专业学费」只认真实专业级值；<2000 判为奖助/住宿费残留 → 留空，
                # 由「校级学费区间」列兜底（口径不混）
                m = _fmt_num(r.get(k))
                try:
                    vals.append(m if m and float(m) >= 2000 else "")
                except (TypeError, ValueError):
                    vals.append(m)
            elif k == "school_tuition":
                # 优先用清洗后的区间；没有才退回原始拼接串（标「校级」口径不变）
                vals.append(_fee_span(r) or _tuition_span(r.get("school_tuition")))
            elif k == "school_location":
                vals.append(_location_text(r))
            elif k == "physical_limit":
                # 原文备查：不做裁剪，完整保留，家长可自行核对
                vals.append(r.get(k))
            elif k == "physical_decision":
                vals.append(_PHYSICAL_DECISION.get(r.get(k), r.get(k)))
            else:
                vals.append(r.get(k))
        w.writerow(vals)
    return buf.getvalue()


def to_csv(head: dict, rows: list[dict], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig：Excel 直接双击能正确识别中文，不会乱码
    with out.open("w", encoding="utf-8-sig", newline="") as f:
        f.write(to_csv_text(head, rows))


def to_md_text(head: dict, rows: list[dict], prof: dict) -> str:
    """渲染成 Markdown 文本。"""
    L: list[str] = []
    L.append(f"# 80 志愿方案 · {head['plan_id']}")
    L.append("")
    L.append(f"- 目标年度：{head['target_year']}　段位：{head['segment']}")
    L.append(f"- 考生位次：{prof.get('rank_c', '-')}　选考：{prof.get('subjects', '-')}")
    L.append(f"- 槽位：{head['actual_slots']} 个　覆盖院校：{head['n_schools']} 所"
             f"　冲 {head['n_chase']} / 稳 {head['n_steady']} / 保 {head['n_safe']}")
    L.append(f"- 预测位次区间：{_fmt_num(head['pred_min'])} – {_fmt_num(head['pred_max'])}"
             f"　相对把握度区间：{_fmt_pct(head['prob_min'])} – {_fmt_pct(head['prob_max'])}")
    if head.get("rule_json"):
        try:
            rule = json.loads(head["rule_json"])
            if rule.get("short_reason"):
                L.append("")
                L.append(f"> ⚠️ {rule['short_reason']}")
        except (ValueError, TypeError):
            pass
    # G-23p 二段边界提示：与网页共用同一实现，不另写一套口径。
    # CSV 是纯数据表，加提示会破坏列数，只在这里与网页呈现。
    for note in boundary_notes(prof):
        L.append(f"> ⚠️ {note}")
    L.append("")
    L.append("| # | 档 | 院校 | 专业 | 地点 | 计划 | 学费 | 预测位次 | 把握度 | 备注 |")
    L.append("|---:|:--:|---|---|---|--:|---:|---:|---:|---|")
    for r in rows:
        note = _risk_text(r.get("risk_flags"))
        if r.get("special_type"):
            note = (note + " · " if note else "") + f"专项:{r['special_type']}"
        # 学费：专业级优先，缺失时给校级区间并标明来源（校级值来自清洗后的
        # school_fee_range，不含奖学金/住宿费）
        fee = _fee_text(r)
        # 体检：risk_flags 里已经带了 PHYSICAL_LIMIT 标记（由结构化判定生成），
        # 这里不再重复追加。视图里的 physical_decision / physical_condition
        # 是给 CSV 与二次开发用的结构化字段。
        # 两者必须一致 —— 由 BB25 断言守住（引擎标记 vs 视图判定）。
        L.append(
            f"| {r['slot_no']} | {r['tier']} | {r['school_name']} | {r['enroll_name']} | "
            f"{_location_text(r) or '-'} | "
            f"{_fmt_num(r.get('plan_count'))} | {fee} | "
            f"{_fmt_num(r.get('predicted_rank'))} | {_fmt_pct(r.get('admit_prob'))} | {note} |")
    L.append("")
    L.extend(PROB_FOOTNOTE)
    L.append("")
    return "\n".join(L)


def to_md(head: dict, rows: list[dict], prof: dict, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(to_md_text(head, rows, prof), encoding="utf-8")


def to_json(head: dict, rows: list[dict], prof: dict, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {"plan": head, "profile": prof, "slots": rows}
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def list_plans(con: sqlite3.Connection) -> None:
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT * FROM v_vol_plan_overview ORDER BY plan_id").fetchall()
    if not rows:
        print("库里还没有方案。")
        return
    print(f"{'plan_id':24s} {'槽位':>4s} {'冲':>4s} {'稳':>4s} {'保':>4s} "
          f"{'院校':>4s}  把握度区间")
    for r in rows:
        print(f"{r['plan_id']:24s} {r['actual_slots']:4d} {r['n_chase']:4d} "
              f"{r['n_steady']:4d} {r['n_safe']:4d} {r['n_schools']:4d}  "
              f"{_fmt_pct(r['prob_min'])}–{_fmt_pct(r['prob_max'])}")


def main() -> None:
    ap = argparse.ArgumentParser(description="导出 80 志愿方案")
    ap.add_argument("--plan", help="方案 ID")
    ap.add_argument("--format", choices=["csv", "md", "json"], default="csv")
    ap.add_argument("--out", help="输出路径（默认写到 out/）")
    ap.add_argument("--list", action="store_true", help="列出全部方案")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    if args.list or not args.plan:
        list_plans(con)
        return

    (head, rows), prof = fetch(con, args.plan)
    out = Path(args.out) if args.out else ROOT / "data" / "exports" / f"{args.plan}.{args.format}"
    if args.format == "csv":
        to_csv(head, rows, out)
    elif args.format == "md":
        to_md(head, rows, prof, out)
    else:
        to_json(head, rows, prof, out)
    print(f"已导出 {len(rows)} 个槽位 → {out}")


if __name__ == "__main__":
    main()
