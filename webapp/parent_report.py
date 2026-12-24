"""家长端一页纸报告 + 24 问风险卡片（P3-5 / P3-6 最小可用版）。

口径铁律（与 `parent_qa.py` 一致，违反即事故）：
  - 先结论、后依据；每个数字带来源与年份。
  - 禁止裸写「录取概率」，统一「相对把握度」；全文最多出现一次否定句
    （「不是录取概率」），其余一律写「频率概率」。
  - 不重算引擎档位/位次/概率，只读 `vol_plan_slot` 落库快照。
  - 命中不了就说未收录，禁止编造。

对外两个入口：
  `one_page_report(plan_id)` -> dict   一页纸结构化数据（前端/打印共用）
  `risk_cards(plan_id)`      -> dict   24 个家长高频问题 + 风险卡片定位

`docs/架构设计/36-家长学生需求与技能框架.md` §3 的 24 个问题即卡片题库，
本模块把它们与落库字段一一绑定，能算的算、算不出的标「需人工核对」。
"""
from __future__ import annotations

from typing import Any

import service
import analysis

ZJZS = "https://www.zjzs.net/col/col27/index.html"

# 档位 → 家长能看懂的一句话（不承诺录取）
TIER_MEANING = {
    "冲": "位次略高于你，属于「够得着但不稳」的档；放在前面是为了争取更好结果，落空是正常预期。",
    "稳": "位次与你的位置接近，是本方案的主力档；仍需按章程逐条核对门槛。",
    "保": "位次明显低于你，作为安全网放在后面；只要门槛不出问题，这是最不该落空的一段。",
}


def _fmt_rank(v: Any) -> str:
    try:
        return f"{int(round(float(v))):,}"
    except (TypeError, ValueError):
        return "—"


def _pct(v: Any) -> str:
    try:
        return f"{float(v) * 100:.1f}%"
    except (TypeError, ValueError):
        return "—"


def _safety_detail(all_safe_tier: bool, hard_risk: list[dict[str, Any]]) -> str:
    """末位安全网结论。两件事分开讲，不合并成一句「安全」。"""
    if hard_risk:
        names = "；".join(f"第{i['slot_no']}位 {i['school']}（{'/'.join(i['flags'])}）"
                         for i in hard_risk[:3])
        return (f"末 5 位里有 {len(hard_risk)} 条带会真退档的硬风险标记：{names}。"
                "这类位置一旦被投档却因门槛不合格退档，等于最后一道网破了，"
                "必须回引擎重生成或人工换成门槛可过的条目。")
    if all_safe_tier:
        return ("末 5 位档位全部为「保」，且没有体检/单科/章程类硬风险标记，"
                "构成有效的安全网。注意「保」仍不等于不会被退档——"
                "门槛不满足照样退，提交前仍要按章程逐条核。")
    return ("末 5 位没有会真退档的硬风险标记，但并非每条都落在「保」档："
            "档位是按「考生位次相对该条波动带的位置」判的，同一段位次里带宽不同"
            "就会判出不同档，所以末位出现「稳」属正常。"
            "真正要看的是这几条的门槛能不能过——过得了就兜得住。")


def one_page_report(plan_id: str) -> dict[str, Any]:
    """一页纸报告：结论 → 风险 → 依据 → 待办。

    结构刻意扁平，前端直接渲染、打印直接出 A4，不需要再做二次计算。
    """
    ov = service.plan_overview(plan_id)
    if ov is None:
        return {"plan_id": plan_id, "error": "方案不存在"}
    slots = service.plan_slots(plan_id)
    prof = ov.get("profile") or {}

    n = len(slots)
    by_tier = {"冲": [], "稳": [], "保": []}
    for s in slots:
        by_tier.setdefault(s.get("tier") or "稳", []).append(s)

    # ---- 1. 一句话结论 ----
    tail5 = slots[-5:]
    tail5_safe = all(s.get("tier") == "保" for s in tail5)
    headline = (
        f"本方案共 {n} 个志愿（浙江普通类平行志愿 1 校 1 专业 = 1 个志愿），"
        f"覆盖 {ov.get('n_schools')} 所院校；冲 {ov.get('n_chase')} / 稳 {ov.get('n_steady')} / "
        f"保 {ov.get('n_safe')}。预测位次区间 {_fmt_rank(ov.get('pred_min'))}–"
        f"{_fmt_rank(ov.get('pred_max'))}。"
    )

    # ---- 2. 三条必须盯住的事 ----
    must_watch: list[dict[str, Any]] = []

    risky = [s for s in slots if s.get("risk_flags")]
    must_watch.append({
        "level": "high" if risky else "ok",
        "title": "带硬风险标记的志愿",
        "detail": (f"{len(risky)} 条带风险标记，需逐条点开章程核对："
                   + "；".join(f"第{s['slot_no']}位 {s.get('school_name')}"
                               f" {s.get('enroll_name')}（{s['risk_flags']}）"
                               for s in risky[:3])
                   ) if risky else "本方案没有带硬风险标记的志愿。",
        "slots": [s["slot_no"] for s in risky][:20],
    })

    phys = [s for s in slots if (s.get("physical_decision") or "pass") != "pass"]
    must_watch.append({
        "level": "high" if phys else "ok",
        "title": "体检判定不是「通过」的志愿",
        "detail": (f"{len(phys)} 条体检判定非通过，必须拿体检结论对章程原文逐条核："
                   + "；".join(f"第{s['slot_no']}位 {s.get('school_name')}"
                               f"（{s.get('physical_decision_cn') or s.get('physical_decision')}）"
                               for s in phys[:3])
                   ) if phys else "本方案所有志愿的体检判定均为通过。",
        "slots": [s["slot_no"] for s in phys][:20],
    })

    no_charter = [s for s in slots if not s.get("charter_url")]
    must_watch.append({
        "level": "medium" if no_charter else "ok",
        "title": "缺章程原文链接的志愿",
        "detail": (f"{len(no_charter)} 条没有章程原文链接，意味着该条的选考/单科/体检"
                   "要求暂时无法一键复核，建议人工去学校本科招生网找当年章程。"
                   ) if no_charter else "本方案每条志愿都能点到章程原文。",
        "slots": [s["slot_no"] for s in no_charter][:20],
    })

    # ---- 3. 三段位说明（家长最需要「为什么这样排」）----
    # 口径（2026-12-23 起，对齐 etl/tier_calibration.py）：档位是「考生位次
    # 相对该条**校准档位边界**的位置」——
    # rank_c < tier_lo 判保、落在 [tier_lo, tier_hi) 判稳、≥ tier_hi 判冲。
    # 边界按历史预测误差分布校准（保/稳 = 预测位次×0.842，稳/冲 = ×0.942），
    # **不是**预测波动带（band_lo/band_hi，那是「真实线可能落在哪」）。
    # 它**不是**按槽位顺序单调的：同一段位次区间里，预测位次不同，判出的档
    # 自然不同。
    # 所以这里只报「条数 + 预测位次范围 + 该档含义」，绝不写成「第 X 位到第 Y 位
    # 都是冲/稳/保」——那会把不连续的真实序列讲成连续，误导家长。
    tiers = []
    for name in ("冲", "稳", "保"):
        group = by_tier.get(name, [])
        ranks = [float(s["predicted_rank"]) for s in group
                 if s.get("predicted_rank") is not None]
        tiers.append({
            "tier": name,
            "count": len(group),
            "pred_rank_from": _fmt_rank(min(ranks)) if ranks else "—",
            "pred_rank_to": _fmt_rank(max(ranks)) if ranks else "—",
            "slots_sample": [s["slot_no"] for s in group[:5]],
            "contiguous": False,
            "meaning": TIER_MEANING[name],
        })

    # ---- 4. 末位安全网 ----
    # 两个条件必须分开看，不能混成一句「安全」：
    #   a) 档位：末 5 位是不是「保」（考生位次低于该条的保/稳档位边界）；
    #   b) 硬风险：末 5 位有没有 PHYSICAL_LIMIT / SINGLE_SUBJECT_MARGIN /
    #      CHARTER_MISSING —— 这三类会真退档，等于把兜底押在录不了的位置上（BB17）。
    # 档位不是按槽位单调的（见上），所以 a) 不成立不代表方案有问题，
    # 只代表「末 5 位里有条目对这位考生而言并非保底」，要如实说出来。
    tail5_hard = []
    for s in tail5:
        flags = (s.get("risk_flags") or "")
        hit = [f for f in ("PHYSICAL_LIMIT", "SINGLE_SUBJECT_MARGIN", "CHARTER_MISSING")
               if f in flags]
        if hit:
            tail5_hard.append({"slot_no": s["slot_no"], "school": s.get("school_name"),
                               "major": s.get("enroll_name"), "flags": hit})
    safety = {
        "slots": [s["slot_no"] for s in tail5],
        "all_safe_tier": tail5_safe,
        "hard_risk_count": len(tail5_hard),
        "hard_risk_items": tail5_hard,
        "detail": _safety_detail(tail5_safe, tail5_hard),
        "items": [{"slot_no": s["slot_no"], "school": s.get("school_name"),
                   "major": s.get("enroll_name"), "tier": s.get("tier"),
                   "predicted_rank": _fmt_rank(s.get("predicted_rank")),
                   # ★ 显示的是**档位边界**（决定这一档的那条线），
                   #   不是预测波动带（真实投档线可能落在哪）。
                   "band": (f"{_fmt_rank(s.get('tier_lo'))}–{_fmt_rank(s.get('tier_hi'))}"
                            if s.get("tier_lo") else
                            f"{_fmt_rank(s.get('band_lo'))}–{_fmt_rank(s.get('band_hi'))}")}
                  for s in tail5],
    }

    # ---- 4c. 专业级就业证据（同校 + 同专业，绝不跨专业借用）----
    # 家长最容易误读的就是这里：学校没给专业级数据时，任何「拿全校数凑一下」
    # 都是造数。所以只按 (school_id, major_id) 精确匹配，命中不了就明确说未收录。
    major_emp = _major_employment_block(slots)

    # ---- 4b. 社会评价（D 级，仅参考，禁入引擎）----
    # 家长最常问「这学校算不算好」。软科/校友会都是民间榜单，只做**同一条志愿
    # 的年度趋势**，绝不做跨校比较、绝不进入档位/位次/概率计算。
    # 措辞铁律：本页全页只允许 Q15 一处「录取概率」否定句，这里也不能写
    # 「不代表录取概率」，只能正面说它是「民间榜单，仅供参考」。
    reputation = _reputation_block(slots)
    # ---- 4b-2. 社会评价（学科级，D 级，仅参考，禁入引擎）----
    # 与校级榜单分开成块：校级看「学校整体名次趋势」，学科级看「该校学科覆盖面」，
    # 两者口径不同，混在一张表里会被当成同一把尺子。
    discipline_rep = _discipline_reputation_block(slots)

    # ---- 4c. 办学身份（教育部官方建设计划；不是排名，不进排序）----
    dual_high = _dual_high_block(slots)

    # ---- 4d. 国家统一体检限制（基线层，与校级条款分层展示）----
    phys_base = _physical_baseline_block(slots)

    # ---- 4e. 校级就业数据届次可用性 ----
    # 家长看到「这个专业没有就业数据」时容易推出「这学校就业不行」。
    # 但真实情况常常是：某几届报告已入库、另几届官网明示暂不公开。
    # 这里按学校给出届次可用性，避免把「某届没发布」说成「什么都没有」。
    school_emp = _school_employment_years_block(slots)
    school_emp_evidence = analysis.school_level_employment(
        [s.get("school_id") for s in slots])

    # ---- 5. 数据依据（来源徽章 + 年份 + 口径）----
    n_verified = sum(1 for s in slots if s.get("site_badge") == "verified")
    evidence = {
        "pool_year": ov.get("pool_year"),
        "target_year": ov.get("target_year"),
        "segment": ov.get("segment"),
        "school_site_verified": n_verified,
        "school_site_total": n,
        "sources": [
            {"name": "浙江省教育考试院（一分一段 / 投档线 / 计划）", "url": ZJZS, "level": "A"},
            {"name": "各校本科招生章程（校方官网原件）", "url": "见每条志愿的章程链接", "level": "A"},
            {"name": "软科中国大学排名（D 级民间榜单，仅参考）",
             "url": "https://www.shanghairanking.cn/rankings/bcur/2025", "level": "D"},
            {"name": "校友会中国大学排名（D 级民间榜单，仅参考）",
             "url": "http://www.chinaxy.com/2022index/news/news.jsp?information_id=15885",
             "level": "D"},
            {"name": "软科中国最好学科排名（D 级民间榜单，仅参考）",
             "url": "https://www.shanghairanking.cn/rankings/bcsr/2026", "level": "D"},
            {"name": "项目内落库快照 vol_plan_slot", "url": "只读，不重算", "level": "内部"},
        ],
        # 措辞铁律：全页只允许 Q15 出现一次否定句。这里不能再说
        # 「不使用录取概率这一表述」——那会变成第二处否定，违反口径。
        # 改为正面定义「相对把握度」本身是什么。
        "note": ("位次为跨年可比锚点，分数不可跨年直接比较；"
                 "「相对把握度」是排序用的相对位置分，用于比较先后顺序，"
                 "不代表任何录取承诺，实际录取以考试院投档结果为准。"),
    }

    # ---- 6. 待办清单 ----
    todo = []
    if risky:
        todo.append(f"逐条核对 {len(risky)} 条硬风险标记志愿的章程原文")
    if phys:
        todo.append(f"拿体检结论核对 {len(phys)} 条体检非通过志愿")
    if no_charter:
        todo.append(f"人工补齐 {len(no_charter)} 条缺失的章程链接")
    if tail5_hard:
        todo.append(f"末 5 位有 {len(tail5_hard)} 条硬风险，必须换掉或重新生成方案")
    todo.append("导出 CSV/PDF 与家人一起过一遍，确认地域、学费、校区可接受")
    todo.append("提交前在系统里再跑一次「提交前核对清单」")
    if reputation["schools_with_labels"] or discipline_rep["schools_with_labels"]:
        todo.append("民间榜单只当参考：想验证学校实力，去看学科评估、"
                    "国家一流专业和校方就业质量报告原件")

    return {
        "plan_id": plan_id,
        "profile": {
            "score": prof.get("score"),
            "rank": prof.get("rank"),
            "segment": prof.get("segment") or ov.get("segment"),
            "subjects": prof.get("subjects"),
        },
        "headline": headline,
        "must_watch": must_watch,
        "tiers": tiers,
        "safety_net": safety,
        "reputation": reputation,
        "discipline_reputation": discipline_rep,
        "dual_high": dual_high,
        "major_employment": major_emp,
        "school_employment_years": school_emp,
        "school_employment": school_emp_evidence,
        "physical_baseline": phys_base,
        "evidence": evidence,
        "todo": todo,
        "wording": {"metric_name": "相对把握度", "forbidden": ["录取概率"]},
    }


# ---------------------------------------------------------------------------
# 校级就业数据的届次可用性：区分「该届已入库」与「该届取不到」。
#
# 为什么需要这一层：滁州学院 2024 届有校方原件（校级落实率 96.52% 已入库），
# 2025 届官网明示暂不公开。如果只报一个「原件取不到」，家长会误以为该校
# 完全没有就业数据；反过来若只报「有数据」，又会掩盖某届确实没有。
# 规则：只报库里真实存在的届次，不推测、不补齐。
# ---------------------------------------------------------------------------
def _school_employment_years_block(slots: list[dict[str, Any]]) -> dict[str, Any]:
    """方案内各校的就业数据届次可用性（只读，不补任何数值）。"""
    sids = []
    seen = set()
    for s in slots:
        sid = s.get("school_id")
        if sid and sid not in seen:
            seen.add(sid)
            sids.append(sid)
    if not sids:
        return {"available": False, "schools": []}
    try:
        con = service.connect()
        try:
            rows = []
            for i in range(0, len(sids), 200):
                chunk = sids[i:i + 200]
                ph = ",".join("?" * len(chunk))
                rows.extend(con.execute(
                    f"""SELECT m.school_id, s.name, m.grad_year,
                               COUNT(*) n
                          FROM ref_employment_metric m
                          JOIN core_school s ON s.school_id = m.school_id
                         WHERE m.school_id IN ({ph})
                           AND m.grad_year IS NOT NULL
                           AND coalesce(m.note,'') NOT LIKE '%[QUARANTINED]%'
                           AND coalesce(m.note,'') NOT LIKE '%[SUPERSEDED]%'
                         GROUP BY m.school_id, m.grad_year""", chunk).fetchall())
                rows.extend(con.execute(
                    f"""SELECT m.school_id, s.name, m.grad_year, COUNT(*) n
                          FROM ref_major_employment m
                          JOIN core_school s ON s.school_id = m.school_id
                         WHERE m.school_id IN ({ph})
                           AND m.grad_year IS NOT NULL
                           AND coalesce(m.note,'') NOT LIKE '%[QUARANTINED]%'
                           AND coalesce(m.note,'') NOT LIKE '%[SUPERSEDED]%'
                         GROUP BY m.school_id, m.grad_year""", chunk).fetchall())
        finally:
            con.close()
    except Exception:  # 表缺失/只读异常 → 降级为空块，不阻断报告
        return {"available": False, "schools": []}

    per: dict[str, dict[str, Any]] = {}
    for r in rows:
        e = per.setdefault(r["school_id"], {"school_id": r["school_id"],
                                            "school_name": r["name"], "years": {}})
        e["years"][r["grad_year"]] = e["years"].get(r["grad_year"], 0) + r["n"]
    out = []
    for sid in sids:
        e = per.get(sid)
        if not e:
            continue
        e["years"] = [{"grad_year": y, "rows": n}
                      for y, n in sorted(e["years"].items(), reverse=True)]
        out.append(e)
    return {
        "available": bool(out),
        "schools": out,
        "note": ("这里只列该校**已经落库**的就业数据届次；某一届没有数据，"
                 "可能是该校当年未公开发布，也可能我们还没取到原件，"
                 "两种情况都不代表该校就业情况好坏。"),
    }


# ---------------------------------------------------------------------------
# 专业级就业证据：同校 + 同 major_id 精确匹配。
# 三条铁律：
#   1. **绝不跨专业借用**：专业没数据就用全校数，家长会把它当成本专业的就业率。
#   2. **绝不用旧版行**：`[QUARANTINED]` / `[SUPERSEDED]` 一律不参与展示。
#   3. **样本量不足要明说**：同一口径多年/多行时，取「届次最新 → 样本量最大」，
#      并把届次、样本量、口径名一起报出来；样本 < MIN_SAMPLE 标注「样本不足」。
# ---------------------------------------------------------------------------
METRIC_CN = {
    "graduation_rate": "毕业去向落实率",
    "employment_rate": "就业率",
    "further_study_rate": "升学率",
    "major_relatedness": "专业相关度",
    "avg_monthly_salary": "月收入",
}
METRIC_NOTE = {
    "graduation_rate": "口径最宽，含升学、出国、灵活就业",
    "employment_rate": "口径较窄，不含升学与出国",
    "further_study_rate": "含国内升学与出国（境）深造",
    "major_relatedness": "工作与所学专业的相关程度，非就业率",
    "avg_monthly_salary": "月收入，单位与统计口径各校不同，不可跨校比",
}
MIN_SAMPLE = 10


def _major_employment_block(slots: list[dict[str, Any]]) -> dict[str, Any]:
    """给每条志愿挂上「同校同专业」的就业指标；命中不了就如实说未收录。"""
    empty = {"available": False, "covered": 0, "total": len(slots),
             "note": "本项目只展示校方就业质量报告中的专业级指标，"
                     "未收录的专业不会用全校数据顶替。"}
    pairs: dict[tuple[str, str], list[dict[str, Any]]] = {}
    try:
        con = service.connect()
        try:
            # 方案的 program_id → major_id（core_program 是唯一可信映射）
            pid2mid: dict[str, str] = {}
            pids = [s["program_id"] for s in slots if s.get("program_id")]
            for i in range(0, len(pids), 500):
                chunk = pids[i:i + 500]
                for r in con.execute(
                        f"SELECT program_id, major_id FROM core_program "
                        f"WHERE program_id IN ({','.join('?' * len(chunk))})", chunk):
                    if r["major_id"]:
                        pid2mid[r["program_id"]] = r["major_id"]
            if not pid2mid:
                return empty
            keys = {(s["school_id"], pid2mid[s["program_id"]])
                    for s in slots if s.get("program_id") in pid2mid}
            # ★ 层次必须与招生层次对齐（2026-12-15 修正）：
            #   硕士专业名与在浙本科招生专业常常同名且共用 major_id，
            #   不筛层次就会把研究生的毕业去向落实率当成本科专业的数据
            #   写进家长报告 —— 家长看到的是「我孩子这个专业」的就业情况，
            #   实际是硕士数据。
            #   本科招生单元只接受「本科生/全体」，专科只接受「专科生/全体」。
            level_of = {}
            for s in slots:
                pid = s.get("program_id")
                if pid and pid in pid2mid:
                    level_of[(s["school_id"], pid2mid[pid])] = (
                        "专科" if s.get("enroll_level") == "专科" else "本科")
            rows = con.execute(
                """SELECT school_id, major_id, metric_code, value_num, unit,
                          level_scope, grad_year, grad_count, confidence, note,
                          source_title, source_url, source_caption, source_line
                     FROM ref_major_employment
                    WHERE coalesce(note,'') NOT LIKE '%[QUARANTINED]%'
                      AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'""").fetchall()
        finally:
            con.close()
    except Exception:  # 表缺失/只读异常 → 不出这一块，不影响主报告
        return empty

    for r in rows:
        k = (r["school_id"], r["major_id"])
        if k not in keys:
            continue
        want = level_of.get(k, "本科")
        allowed = ("专科生", "全体") if want == "专科" else ("本科生", "全体")
        if (r["level_scope"] or "全体") not in allowed:
            continue
        pairs.setdefault(k, []).append(dict(r))

    items: list[dict[str, Any]] = []
    covered = 0
    for s in slots:
        mid = pid2mid.get(s.get("program_id"))
        cand = pairs.get((s["school_id"], mid), []) if mid else []
        if not cand:
            items.append({
                "slot_no": s["slot_no"], "school": s.get("school_name"),
                "major": s.get("enroll_name"), "status": "not_collected",
                "detail": "校方报告未提供该专业级数据，或我们还没取到原件。",
            })
            continue
        # 每个指标取一行：届次最新 → 样本量最大 → confidence 高
        by_metric: dict[str, dict[str, Any]] = {}
        for r in cand:
            cur = by_metric.get(r["metric_code"])
            score = (r["grad_year"] or 0,
                     r["grad_count"] or 0,
                     1 if r["confidence"] == "high" else 0)
            if cur is None:
                by_metric[r["metric_code"]] = r
                by_metric[r["metric_code"]]["_score"] = score
            elif score > cur["_score"]:
                by_metric[r["metric_code"]] = r
                by_metric[r["metric_code"]]["_score"] = score
        metrics = []
        for code, r in by_metric.items():
            n = r.get("grad_count")
            metrics.append({
                "metric_code": code,
                "metric_name": METRIC_CN.get(code, code),
                "caliber_note": METRIC_NOTE.get(code, ""),
                "value": r["value_num"],
                "unit": r.get("unit") or "%",
                "grad_year": r.get("grad_year"),
                "level_scope": r.get("level_scope"),
                "sample": n,
                "sample_low": bool(n is not None and n < MIN_SAMPLE),
                "confidence": r.get("confidence"),
                "source_title": r.get("source_title"),
                "source_url": r.get("source_url"),
                "source_caption": r.get("source_caption"),
            })
        metrics.sort(key=lambda m: (m["metric_code"] != "graduation_rate",
                                    m["metric_name"]))
        covered += 1
        items.append({
            "slot_no": s["slot_no"], "school": s.get("school_name"),
            "major": s.get("enroll_name"), "status": "ok",
            "metrics": metrics,
        })

    return {
        "available": covered > 0,
        "covered": covered,
        "total": len(slots),
        "items": items,
        "min_sample": MIN_SAMPLE,
        "note": ("只展示「同校 + 同专业」的校方报告指标；命中不了就写未收录，"
                 "不会用全校总体数替代本专业。样本量小于 "
                 f"{MIN_SAMPLE} 人的条目标注「样本不足」，只能当参考。"),
    }


# ---------------------------------------------------------------------------
# D 级社会评价：只读 `ref_school_reputation`，表结构 CHECK 已禁止入引擎。
# 展示口径三条铁律：
#   1. 只做**年度趋势**（同一学校 2022→2025），不做跨校排名比较——
#      跨校比会被家长当成「选校结论」，而这两张榜单的方法论各不相同。
#   2. 只呈现名次，不呈现分数（分数口径各家不同，容易被当成录取分）。
#   3. 一定带上「民间榜单、非官方」的警示与原件链接，不遮挡、不美化。
# ---------------------------------------------------------------------------
REPUTATION_WARNING = (
    "以下为民间机构发布的大学排名（软科、校友会），属 D 级社会评价，"
    "非教育主管部门发布，仅供参考。它们不参与本方案的档位划分、"
    "位次预测与把握度排序；判断学校实力请以学科评估、国家一流专业、"
    "校方就业质量报告原件为准。"
)


def _reputation_block(slots: list[dict[str, Any]]) -> dict[str, Any]:
    """按方案里的院校聚合软科历年名次。任何异常都降级成空块，不阻断报告。"""
    empty = {"available": False, "warning": REPUTATION_WARNING,
             "schools_with_labels": 0, "items": []}
    sids = []
    seen = set()
    for s in slots:
        sid = s.get("school_id")
        if sid and sid not in seen:
            seen.add(sid)
            sids.append(sid)
    if not sids:
        return empty
    try:
        con = service.connect()
        try:
            rows = con.execute(
                f"""SELECT r.school_id, s.name, r.provider, r.year, r.rank_no,
                           r.source_url, r.authority_level, r.is_official,
                           r.use_in_engine
                      FROM ref_school_reputation r
                      JOIN core_school s ON s.school_id = r.school_id
                     WHERE r.school_id IN ({','.join('?' * len(sids))})
                       AND r.label_type = 'ranking'
                     ORDER BY s.name, r.provider, r.year""",
                sids).fetchall()
        finally:
            con.close()
    except Exception:  # 表缺失 / 只读库异常 → 不出社会评价，不影响主报告
        return empty
    if not rows:
        return empty

    # 结构校验：一旦发现非 D 级或标记入引擎，整块不展示（宁可缺，不可错）
    for r in rows:
        if r["authority_level"] != "D" or r["is_official"] or r["use_in_engine"]:
            return dict(empty, error="D 级隔离被破坏，已拒绝展示")

    by_school: dict[str, dict[str, Any]] = {}
    for r in rows:
        d = by_school.setdefault(r["school_id"], {
            "school_id": r["school_id"], "school_name": r["name"],
            "series": {}, "sources": {},
        })
        d["series"].setdefault(r["provider"], []).append(
            {"year": r["year"], "rank_no": r["rank_no"]})
        d["sources"][r["provider"]] = r["source_url"]

    items = []
    for d in by_school.values():
        lines = []
        for provider in ("软科",):
            pts = sorted(d["series"].get(provider, []),
                         key=lambda x: x["year"])
            if len(pts) < 2:
                continue
            lines.append({
                "provider": provider,
                "years": [p["year"] for p in pts],
                "ranks": [p["rank_no"] for p in pts],
                "latest": pts[-1]["rank_no"],
                "earliest": pts[0]["rank_no"],
                "trend": ("名次上升" if pts[-1]["rank_no"] < pts[0]["rank_no"]
                          else "名次下降" if pts[-1]["rank_no"] > pts[0]["rank_no"]
                          else "名次持平"),
                "source_url": d["sources"].get(provider),
            })
        if not lines:
            continue
        items.append({
            "school_id": d["school_id"],
            "school_name": d["school_name"],
            "lines": lines,
            "note": "名次数字越小越靠前；仅反映该榜单自身的评价体系。",
        })

    items.sort(key=lambda x: (x["lines"][0]["latest"] or 9999))
    return {
        "available": bool(items),
        "warning": REPUTATION_WARNING,
        "level": "D",
        "schools_with_labels": len(items),
        "items": items,
    }


# ---------------------------------------------------------------------------
# D 级社会评价（学科级）：只读 `ref_discipline_reputation`（软科中国最好学科排名），
# 与校级榜单物理分表，CHECK 约束同样禁止官方化/入引擎。口径在校级三条之上再加两条：
#   4. 学科口径是**研究生一级学科**，与本科招生专业不是一一对应——不能把「哲学学科
#      名次」读成「哲学专业排名」，这里只说明该校的学科覆盖面与强项方向。
#   5. 只在**同一所学校内部**按名次挑前几个学科展示，不跨校排序、不露分数；
#      院校顺序沿用方案槽位顺序，避免表格本身变成一张校际榜单。
# ---------------------------------------------------------------------------
DISCIPLINE_REPUTATION_WARNING = (
    "以下为软科「中国最好学科排名」的学科级名次，属 D 级社会评价，非教育主管部门发布，"
    "仅供参考。学科口径为研究生一级学科，与本科招生专业不是一一对应，不能当作专业排名使用。"
    "它不参与本方案的档位划分、位次预测与把握度排序；判断学科实力请以教育部学科评估为准。"
)
DISCIPLINE_REPUTATION_PROVIDER = "软科中国最好学科排名"
DISCIPLINE_TOP_N = 5


def _discipline_reputation_block(slots: list[dict[str, Any]]) -> dict[str, Any]:
    """按方案里的院校聚合软科最好学科名次。任何异常都降级成空块，不阻断报告。"""
    empty = {"available": False, "warning": DISCIPLINE_REPUTATION_WARNING,
             "level": "D", "top_n": DISCIPLINE_TOP_N,
             "schools_with_labels": 0, "items": []}
    order: list[str] = []
    names: dict[str, str] = {}
    for s in slots:
        sid = s.get("school_id")
        if sid and sid not in names:
            names[sid] = s.get("school_name") or ""
            order.append(sid)
    if not order:
        return empty
    try:
        con = service.connect()
        try:
            rows = con.execute(
                f"""SELECT r.school_id, r.discipline_code, r.discipline_name,
                           r.year, r.rank_no, r.source_url,
                           r.authority_level, r.is_official, r.use_in_engine
                      FROM ref_discipline_reputation r
                     WHERE r.school_id IN ({','.join('?' * len(order))})
                       AND r.provider = ?
                     ORDER BY r.school_id, r.discipline_code, r.year""",
                (*order, DISCIPLINE_REPUTATION_PROVIDER)).fetchall()
        finally:
            con.close()
    except Exception:  # 表缺失 / 只读库异常 → 不出学科级社会评价，不影响主报告
        return empty
    if not rows:
        return empty

    # 结构校验：一旦发现非 D 级或标记入引擎，整块不展示（宁可缺，不可错）
    for r in rows:
        if r["authority_level"] != "D" or r["is_official"] or r["use_in_engine"]:
            return dict(empty, error="D 级隔离被破坏，已拒绝展示")

    by_school: dict[str, dict[str, dict[str, Any]]] = {}
    for r in rows:
        disc = by_school.setdefault(r["school_id"], {}).setdefault(
            r["discipline_code"], {"name": r["discipline_name"], "pts": [],
                                   "source_url": r["source_url"]})
        if r["rank_no"] is not None:
            disc["pts"].append({"year": r["year"], "rank_no": r["rank_no"]})

    items = []
    for sid in order:
        discs = by_school.get(sid)
        if not discs:
            continue
        # 先定该校最新年份，再只保留**该年上榜**的学科——否则会把往年的名次
        # 混进当年榜单，出现「2026 年 42 个学科上榜」但实际只有 26 个的错。
        school_latest = max((p["year"] for d in discs.values() for p in d["pts"]),
                            default=None)
        lines = []
        for code, d in discs.items():
            pts = sorted(d["pts"], key=lambda x: x["year"])
            if not pts or pts[-1]["year"] != school_latest:
                continue
            latest, earliest = pts[-1]["rank_no"], pts[0]["rank_no"]
            if len(pts) < 2:
                trend = "仅一年上榜"
            elif latest < earliest:
                trend = "名次上升"
            elif latest > earliest:
                trend = "名次下降"
            else:
                trend = "名次持平"
            lines.append({
                "discipline_code": code,
                "discipline": d["name"],
                "years": [p["year"] for p in pts],
                "ranks": [p["rank_no"] for p in pts],
                "latest_year": pts[-1]["year"],
                "latest": latest,
                "earliest": earliest,
                "trend": trend,
                "source_url": d["source_url"],
            })
        if not lines:
            continue
        lines.sort(key=lambda x: (x["latest"], x["discipline_code"]))
        shown = lines[:DISCIPLINE_TOP_N]
        items.append({
            "school_id": sid,
            "school_name": names.get(sid) or sid,
            "discipline_count": len(lines),
            "latest_year": school_latest,
            "shown": len(shown),
            "lines": shown,
            "note": (f"{school_latest} 年有 {len(lines)} 个一级学科上榜，此处按该校自身名次"
                     f"列前 {len(shown)} 个；名次数字越小越靠前。"),
        })

    return {
        "available": bool(items),
        "warning": DISCIPLINE_REPUTATION_WARNING,
        "level": "D",
        "top_n": DISCIPLINE_TOP_N,
        "schools_with_labels": len(items),
        "items": items,
    }


# ---------------------------------------------------------------------------
# 24 问风险卡片：题库来自 docs/架构设计/36 第 3 节，逐条绑定落库字段。
# `kind` 决定前端呈现：answer=直接回答 / check=带定位槽位 / todo=需人工动作
# ---------------------------------------------------------------------------
QUESTIONS: list[dict[str, Any]] = [
    # 3.1 出分前 / 出分当天
    {"id": "Q01", "stage": "出分前后", "q": "我这个分数大概什么位次？一分一段表去哪查？",
     "kind": "answer", "answer": "用考试院一分一段表按累计人数反查；系统「数据分析」页可直接查分数↔位次。",
     "source": ZJZS},
    {"id": "Q02", "stage": "出分前后", "q": "分数和位次哪个更重要？为什么去年能上今年不能上？",
     "kind": "answer", "answer": "位次优先。分数受试卷难度和报考人数影响，跨年不可直接比；投档线是投档完成后自然形成的结果。",
     "source": ZJZS},
    {"id": "Q03", "stage": "出分前后", "q": "特殊类型控制线、一段线、二段线分别是什么意思？",
     "kind": "answer", "answer": "三条线划定口径不同：一段线按实考人数比例划，二段线是另一档，特殊类型控制线只对特定招生类型有效。具体比例以当年考试院文件为准。",
     "source": ZJZS},
    {"id": "Q04", "stage": "出分前后", "q": "一段线上的考生一定上本科吗？",
     "kind": "answer", "answer": "不一定。一段线按实考人数比例划定，不等于本科招生计划数，过线不保证本科录取。",
     "source": ZJZS},
    {"id": "Q05", "stage": "出分前后", "q": "三位一体/强基/军警的报名和录取时间怎么排？",
     "kind": "todo", "answer": "各类型有独立招生简章和时间轴，本项目未收录完整日程，请以各校当年简章和考试院通知为准。",
     "source": ZJZS},

    # 3.2 初筛院校专业时
    {"id": "Q06", "stage": "初筛", "q": "这个专业我选考科目符合吗？1 科、2 科、不提要求分别怎么理解？",
     "kind": "check", "answer": "每条志愿都有选考要求判定，方案里逐条给出通过/不通过与原因；「不提要求」表示任何选考组合都可报。",
     "source": ZJZS, "field": "subject_req"},
    {"id": "Q07", "stage": "初筛", "q": "这所学校是公办、民办、独立学院还是中外合作？学费多少？",
     "kind": "check", "answer": "办学性质看院校主数据，学费看专业级学费字段；校级学费区间不等于某专业的价格，不能混用。",
     "source": ZJZS, "field": "tuition"},
    {"id": "Q08", "stage": "初筛", "q": "专业在哪里办学？校区和招生简章写的校址一致吗？",
     "kind": "check", "answer": "看校区字段（campus_name / school_campus）；多校区学校必须以当年章程明确的培养校区为准。",
     "source": ZJZS, "field": "campus_name"},
    {"id": "Q09", "stage": "初筛", "q": "有无单科成绩、外语语种、口试、体检、综合素质评价要求？",
     "kind": "check", "answer": "这五类要求都在章程门槛账本里，逐条给出通过/不通过；体检类只做降级提示，不直接剔除。",
     "source": ZJZS, "field": "physical_decision"},
    {"id": "Q10", "stage": "初筛", "q": "这个专业真实就业率/升学率/留浙比例是多少？数据哪一年、哪个口径？",
     "kind": "todo", "answer": "就业指标按校/专业分别落库并标注年份与口径；样本量不足的条目系统不给结论。请在「数据分析」页按学校查看。",
     "source": "项目内 ref_employment_indicator"},
    {"id": "Q11", "stage": "初筛", "q": "「毕业去向落实率」和「就业率」是不是一回事？",
     "kind": "answer", "answer": "不是。落实率口径更宽，含升学、出国、灵活就业等；就业率口径更窄。两者不能互相替代，也不能跨年份混比。",
     "source": "https://www.moe.gov.cn/"},
    {"id": "Q12", "stage": "初筛", "q": "录取分数高的专业是不是就一定好？",
     "kind": "answer", "answer": "不是。投档线高低反映的是报考热度和计划数，不等于培养质量或就业好坏，要分开看。",
     "source": ZJZS},

    # 3.3 方案生成与排序
    {"id": "Q13", "stage": "方案", "q": "80 个志愿为什么要按这个顺序？第 1 个和第 80 个对学校有区别吗？",
     "kind": "answer", "answer": "平行志愿按顺序检索，投中即停。排在前面的先被检索，所以顺序决定「先碰到谁」；对学校而言只看是否被投中，不看是第几个。",
     "source": ZJZS},
    {"id": "Q14", "stage": "方案", "q": "冲/稳/保是怎么分的？",
     "kind": "check", "answer": "按历史预测误差分布校准出的边界分档：你的位次比「预测位次×0.842」更靠前是保，比「预测位次×0.942」更靠后是冲，之间是稳。相当于保档把握度≥95%、稳档75%–95%、冲档<75%。本方案的三段分布见一页纸报告。",
     "source": "项目内 vol_plan_slot", "field": "tier"},
    {"id": "Q15", "stage": "方案", "q": "「相对把握度」是不是录取概率？",
     "kind": "answer", "answer": "不是。它表示「目标年的投档线会不会落在我后面」的把握程度，是按历史预测误差分布校准出的「相对把握度」——一个用于排序、比较先后顺序的相对位置分，不是随机抽签的结果。分档与它是同一套口径：保档 ≥95%、稳档 75%–95%、冲档 <75%。实测（2026 年 12 个方案、957 个可比槽位）真实录取率为冲档 72.9%、稳档 82.0%、保档 94.5%，用来比较先后，不是承诺。",
     "source": ZJZS},
    {"id": "Q16", "stage": "方案", "q": "能不能把某大学/某专业放到前面？代价是什么？",
     "kind": "todo", "answer": "可以，但每前移一位就可能挤掉原本更稳的一条。建议改完后重新生成并对比两套方案的档位分布。",
     "source": "项目内 compare_plans"},
    {"id": "Q17", "stage": "方案", "q": "为什么同一个分数，别人排的志愿和我不一样？",
     "kind": "answer", "answer": "因为偏好不同：地域、专业方向、院校层次、可接受学费和校区都会改变候选池，同分不等于同方案。",
     "source": ZJZS},
    {"id": "Q18", "stage": "方案", "q": "末位 5 个志愿是不是一定安全？什么情况下仍会退档？",
     "kind": "check", "answer": "末 5 位是安全网，但不是保险。浙江普通类没有专业调剂环节；退档来自招生章程里的硬条件——体检、单科成绩、外语语种、英语口试、学考等级、综合素质评价等不符合高校要求。一旦退档，本段机会用完，不能补投到后面的志愿。",
     "source": ZJZS, "field": "risk_flags"},

    # 3.4 提交前后
    {"id": "Q19", "stage": "提交", "q": "投档后被退档，还能补投到第 2、第 3 志愿吗？",
     "kind": "answer", "answer": "不能。专业平行志愿一轮一次投档，退档后不会再补投到后面的志愿，只能等下一轮或征求志愿。",
     "source": ZJZS},
    {"id": "Q20", "stage": "提交", "q": "专业平行志愿有专业服从调剂吗？",
     "kind": "answer", "answer": "普通类平行志愿是 1 校 1 专业 = 1 个志愿，没有专业服从调剂；提前批传统志愿（5×6）才涉及服从。",
     "source": ZJZS},
    {"id": "Q21", "stage": "提交", "q": "提前批录不上，会影响普通类吗？",
     "kind": "answer", "answer": "提前批未录取不影响后续普通类；一旦被提前批录取，就不再参加后续批次投档。",
     "source": ZJZS},
    {"id": "Q22", "stage": "提交", "q": "同分怎么排序？看文化总分、语数、外语还是选考？",
     "kind": "answer", "answer": "同分按考试院当年公布的排序规则依次比较（通常为文化总分之后比语数等单科），具体顺序以当年文件为准。",
     "source": ZJZS},
    {"id": "Q23", "stage": "提交", "q": "提交后还能修改吗？以哪次提交为准？",
     "kind": "answer", "answer": "在规定填报时段内可以多次修改，以最后一次成功提交为准；截止后不能再改。",
     "source": ZJZS},
    {"id": "Q24", "stage": "提交", "q": "志愿表能不能导出成 PDF/CSV 给家人一起看？",
     "kind": "todo", "answer": "可以。系统支持导出 CSV/MD/JSON，本页的一页纸报告可直接打印成 PDF。",
     "source": "项目内 tools/plan_export.py"},
]


# ---------------------------------------------------------------------------
# 国家统一体检限制（基线层）：教学〔2003〕3号，按专业类/专业名匹配。
# 与 `school_physical_rule`（校方章程逐专业写的补充）**分两层**，绝不合并：
#   基线层 = 与学校无关的国家标准，覆盖全部招生单元；
#   校级层 = 该校章程另有要求，只覆盖 17.9% 的单元。
# 三部分不能混说：part1 全校通用（6 条）、part2 专业限制（9 条，主体）、
# part3 建议性「不宜就读」（9 条，不是不予录取）。
# ---------------------------------------------------------------------------
PHYS_BASELINE_SOURCE = "教育部《普通高等学校招生体检工作指导意见》（教学〔2003〕3号）"


def _physical_baseline_block(slots: list[dict[str, Any]]) -> dict[str, Any]:
    """按国家统一标准给方案里的志愿打基线体检标记；任何异常都降级成空块。"""
    empty = {"available": False, "source": PHYS_BASELINE_SOURCE, "items": []}
    pids = [s.get("program_id") for s in slots if s.get("program_id")]
    if not pids:
        return empty
    try:
        from etl.physical_baseline import load_rules, match
        con = service.connect()
        try:
            rows = con.execute(
                f"""SELECT p.program_id, p.enroll_name, m.name, m.category, m.major_class
                      FROM core_program p JOIN core_major m ON m.major_id = p.major_id
                     WHERE p.program_id IN ({','.join('?' * len(pids))})""",
                pids).fetchall()
            rules, unresolved = load_rules(con)
        finally:
            con.close()
    except Exception:  # 表缺失 / 模块异常 → 不出基线块，不影响主报告
        return empty
    if unresolved:
        # token 解析不了 = 整条限制静默失效，宁可不出，也不出错的
        return dict(empty, error=f"基线 token 未解析 {len(unresolved)} 条，已拒绝展示")
    by_pid = {r["program_id"]: r for r in rows}

    groups: dict[str, dict[str, Any]] = {}
    part1: dict[str, dict[str, Any]] = {}
    n_part2 = n_part3 = 0
    for s in slots:
        r = by_pid.get(s.get("program_id"))
        if r is None:
            continue
        hits = match(rules, r["name"], r["category"], r["major_class"],
                     r["enroll_name"])
        p2 = [h for h in hits if h["part"] == 2]
        p3 = [h for h in hits if h["part"] == 3]
        if p2:
            n_part2 += 1
        if p3:
            n_part3 += 1
        for h in hits:
            if h["part"] == 1:
                part1.setdefault(h["rule_id"], {
                    "rule_id": h["rule_id"], "condition_cn": h["condition_cn"]})
            elif h["part"] == 2:
                g = groups.setdefault(h["rule_id"], {
                    "rule_id": h["rule_id"], "condition_cn": h["condition_cn"],
                    "slots": [], "schools": []})
                g["slots"].append({"slot_no": s.get("slot_no"),
                                   "school": s.get("school_name"),
                                   "major": s.get("enroll_name")})
                if s.get("school_name") not in g["schools"]:
                    g["schools"].append(s.get("school_name"))

    items = sorted(groups.values(), key=lambda g: (-len(g["slots"]), g["rule_id"]))
    return {
        "available": True,
        "source": PHYS_BASELINE_SOURCE,
        "note": ("这是国家统一的体检限制，与报考哪所学校无关；"
                 "学校章程另有加严要求的，见每条志愿的『校级体检限制』，两层要分开看。"),
        "total_slots": len(slots),
        "part2_slots": n_part2,
        "part3_slots": n_part3,
        "part1": sorted(part1.values(), key=lambda x: x["rule_id"]),
        "items": items,
        "part3_note": ("另有「不宜就读」类建议（如矫正视力、听力、嗅觉等），"
                       "属指导性意见、不是不予录取，本块不逐条展开。"),
    }


def _dual_high_block(slots: list[dict[str, Any]]) -> dict[str, Any]:
    """教育部「双高计划」建设单位标签：官方身份，不是排名、无分数。

    名单是 2019 年公布的 197 个单位，2019 年后升格/更名的学校只按精确别名挂接，
    挂不上的保持未挂接；本块只做事实陈述，不参与档位、排序或任何概率计算。
    """
    empty = {"available": False, "items": [], "total_schools": 0,
             "schools_with_label": 0}
    sids = sorted({s.get("school_id") for s in slots if s.get("school_id")})
    if not sids:
        return empty
    try:
        con = service.connect()
        try:
            rows = con.execute(
                f"""SELECT d.school_id, d.official_name, d.plan_type, d.grade,
                           d.major_groups, d.source_url
                      FROM ref_dual_high_plan d
                     WHERE d.school_id IN ({','.join('?' * len(sids))})""",
                sids).fetchall()
        finally:
            con.close()
    except Exception:
        return empty
    by_sid = {r["school_id"]: r for r in rows}
    items: list[dict[str, Any]] = []
    for s in slots:
        r = by_sid.get(s.get("school_id"))
        if r is None:
            continue
        if any(i["school_id"] == r["school_id"] for i in items):
            continue
        items.append({
            "school_id": r["school_id"], "school": s.get("school_name"),
            "official_name": r["official_name"],
            "label": f"{r['plan_type']}{r['grade']}档",
            "major_groups": r["major_groups"], "source_url": r["source_url"],
        })
    return {
        "available": bool(items),
        "items": items,
        "total_schools": len({s.get("school_id") for s in slots if s.get("school_id")}),
        "schools_with_label": len(items),
        "note": ("教育部、财政部「中国特色高水平高职学校和专业建设计划」"
                 "（教职成函〔2019〕14号）公布的建设单位身份；"
                 "这是建设计划，不是排名、没有分数，也不参与本页档位与排序。"),
    }


def risk_cards(plan_id: str | None = None) -> dict[str, Any]:
    """24 问 + 本方案的风险卡片定位。

    `plan_id` 为空时只返回题库（前端「常见问答」页），
    给了方案则额外把 check 类问题挂上具体槽位号，点一下就能跳到那条志愿。
    """
    cards: list[dict[str, Any]] = []
    slots = service.plan_slots(plan_id) if plan_id else []

    def locate(field: str) -> list[dict[str, Any]]:
        """按字段把「值得点开看」的槽位挑出来，最多 8 条。"""
        if not slots:
            return []
        out = []
        for s in slots:
            v = s.get(field)
            if field == "risk_flags" and v:
                out.append({"slot_no": s["slot_no"], "school": s.get("school_name"),
                            "major": s.get("enroll_name"), "value": v})
            elif field == "physical_decision" and (v or "pass") != "pass":
                out.append({"slot_no": s["slot_no"], "school": s.get("school_name"),
                            "major": s.get("enroll_name"),
                            "value": s.get("physical_decision_cn") or v})
            elif field == "tier" and v:
                out.append({"slot_no": s["slot_no"], "school": s.get("school_name"),
                            "major": s.get("enroll_name"), "value": v})
            elif field in ("tuition", "campus_name", "subject_req") and v:
                out.append({"slot_no": s["slot_no"], "school": s.get("school_name"),
                            "major": s.get("enroll_name"), "value": v})
            if len(out) >= 8:
                break
        return out

    for q in QUESTIONS:
        item = dict(q)
        if q["kind"] == "check" and q.get("field"):
            item["slots"] = locate(q["field"])
        cards.append(item)

    by_stage: dict[str, int] = {}
    for c in cards:
        by_stage[c["stage"]] = by_stage.get(c["stage"], 0) + 1

    return {
        "plan_id": plan_id,
        "total": len(cards),
        "by_stage": by_stage,
        "cards": cards,
        "wording": {"metric_name": "相对把握度", "forbidden": ["录取概率"]},
    }
