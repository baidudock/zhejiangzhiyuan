"""家长问答助手 + 提交前清单（最小可用版）。

口径铁律：
  - 先结论、后依据；每个回答带来源，来源只引考试院/教育部/学信网或项目内落库表。
  - 禁止裸写「录取概率」，统一「相对把握度」。
  - 不在问答里重算引擎档位；涉及个人方案的回答只读 `vol_plan_slot` 快照。
  - 命中不了就如实说未收录，禁止编造。
  - 多意图问题按「最具体的落点」回答：门槛词与「退档」同时出现时，落点是门槛
    本身，不能让泛化的「退档」关键词抢答（见 COMBO_RULES，2026-12-19）。
"""
from __future__ import annotations

import re
from typing import Any

import service

ZJZS = "https://www.zjzs.net/col/col27/index.html"
MOE = "http://www.moe.gov.cn/"

RULES: list[tuple[tuple[str, ...], str, list[str]]] = [
    (("位次", "分数", "哪个重要"),
     "位次优先。跨年分数因试卷难度和人数变化不可直接比，位次才是跨年可比的锚点；投档线是投档后自然形成的结果。",
     [ZJZS]),
    (("一段线", "本科线"),
     "一段线不等于本科线。浙江一段线按实考人数比例划定，过线不保证本科录取；二段还有剩余计划和征求志愿机会。",
     [ZJZS]),
    (("退档", "第二志愿", "补投"),
     "专业平行志愿一轮一次投档。退档后不会再补投到后面的志愿，只能等下一轮或征求志愿；提前批传统志愿规则不同。",
     [ZJZS]),
    (("服从调剂", "专业调剂"),
     "普通类专业平行志愿是 1 校 1 专业 = 1 个志愿，没有专业服从调剂；提前批传统志愿（5×6）才涉及服从。",
     [ZJZS]),
    (("相对把握度", "概率", "99%"),
     "系统的「相对把握度」是排序用的相对位置分，不是录取概率，也不是随机抽签。保档阈值按落库判定，末位仍需看门槛风险。",
     [ZJZS]),
    (("毕业去向落实率", "就业率", "口径"),
     "毕业去向落实率与就业率不是一回事：前者含升学、出国、灵活就业等去向，后者口径更窄，不能互相替代，也不能跨年份混比。",
     ["https://www.moe.gov.cn/", "项目内 ref_employment_indicator 指标字典"]),
    (("选考", "科目", "不符合"),
     "选考要求以当年招生章程和考试院计划为准；系统在方案门槛账本里逐条给出通过/不通过与原因，可点开章程原文复核。",
     [ZJZS, "项目内 v_program_gate_all / gate_ledger"]),
    (("体检", "色弱", "色盲"),
     "体检限制以章程为准；色觉等限制按结构化规则判定，通常以「降级提示」而非直接剔除呈现，请按章程原文和体检结论核对。",
     [ZJZS, "项目内 charter_clause / ref_physical_rule"]),
    (("学费", "民办", "独立学院"),
     "办学性质、学费和校区都在招生章程与计划字段里；校级学费不写进专业表，避免把全校区间误当成某个专业的价格。",
     [ZJZS, "项目内 school_fee_range"]),
    (("提前批", "三位一体", "强基"),
     "提前批与后续普通类批次是不同投档轮次；未录取不影响后续，已录取则不再参加后续批次。三位一体/强基需看专门招生简章。",
     [ZJZS]),
    (("核心课程", "培养", "前景", "就业方向"),
     "专业课程与就业方向建议查教育部专业目录和高校官方专业介绍；本项目已收录教育部《普通高等学校本科专业目录（2026年）》原件，但尚未完成逐专业课程入库。",
     ["https://xz.chsi.com.cn/speciality/index.action",
      "data/registry/major_catalog_2026.json"]),
]

# 组合意图（比单条 RULES 更具体，必须先匹配）。
# 家长常把「门槛」和「退档」连在一句里问，例如「我家孩子色弱，会被退档吗？」。
# 若只按 RULES 的 any() 顺序匹配，泛化的「退档」规则会先命中，答成投档机制，
# 而用户真正关心的是章程硬条件这类门槛。每条为 (门槛词组, 结果词组, 回答, 来源)，
# 两组词各命中至少一个才算命中。
# 2026-12-19 泛化：从体检一族扩展到选考/单科/学费，修掉同类误命中（ADR-007）。
COMBO_RULES: list[tuple[tuple[str, ...], tuple[str, ...], str, list[str]]] = [
    (("体检", "色弱", "色盲", "色觉", "身体条件"),
     ("退档", "被退", "不符合", "限制"),
     "会不会退档要看招生章程的硬条件：色觉等体检限制按结构化规则判定，通常作「降级提示」"
     "而非直接剔除；只有在章程明确设限且考生不符合时才会退档，且一轮一次投档后不能补投。"
     "请以章程原文和体检结论逐条核对。",
     [ZJZS, "项目内 charter_clause / ref_physical_rule"]),
    (("选考", "选科", "科目要求"),
     ("退档", "被退", "不符合"),
     "选考科目不满足是投档前的资格门槛，不是投档后的退档：系统在方案门槛账本里按当年招生章程"
     "和考试院计划逐条判定通过/不通过，不满足的招生单元不会进入可报范围。"
     "请点开章程原文和 v_program_gate_all 复核。",
     [ZJZS, "项目内 v_program_gate_all / gate_ledger"]),
    (("单科", "外语", "语种", "口试"),
     ("退档", "被退", "不符合"),
     "单科成绩、外语语种、口试等要求以招生章程为准，属于投档前就要核对的硬条件；"
     "不满足会在门槛账本里判不通过，而不是投档后再退档。请按章程原文逐条核对。",
     [ZJZS, "项目内 charter_clause / charter_scoped_clause"]),
    (("学费", "民办", "独立学院", "办学性质"),
     ("退档", "被退", "不符合", "退学"),
     "学费与办学性质在招生章程和计划字段里明示，属于报考前须知；是否缴费、欠费如何处理"
     "由校方章程规定，与投档阶段的退档是两回事。请按章程原文和 school_fee_range 核对。",
     [ZJZS, "项目内 school_fee_range"]),
]

FALLBACK = ("这个问题暂未收录到标准答案，不做猜测。建议查浙江省教育考试院官网原文，"
            "或在「专业查询」里点开具体招生单元看来源与口径。")


def _dynamic(q: str) -> str | None:
    """分数↔位次这类能直接查落库表的问答。"""
    m = re.search(r"(\d{3})\s*分.*(位次|排名)", q)
    if m:
        score = int(m.group(1))
        con = service.connect()
        try:
            r = service.score_to_rank(con, 2026, score)
        finally:
            con.close()
        return (f"按 2026 年一分一段表，{score} 分对应累计位次约 {r.get('rank_c', r.get('rank'))}。"
                "跨年请以位次而非分数比较。来源：浙江省教育考试院一分一段表。")
    m = re.search(r"(\d{3,6})\s*名.*(分数|多少分)", q)
    if m:
        rank = int(m.group(1))
        con = service.connect()
        try:
            r = service.rank_to_score(con, 2026, rank)
        finally:
            con.close()
        return (f"按 2026 年一分一段表，位次 {rank} 对应分数约 {r.get('score')}。"
                "来源：浙江省教育考试院一分一段表。")
    return None


def answer(question: str, plan_id: str | None = None) -> dict[str, Any]:
    q = (question or "").strip()
    if not q:
        return {"question": q, "answer": "请输入问题。", "sources": [], "matched": False}
    dyn = _dynamic(q)
    if dyn:
        return {"question": q, "answer": dyn, "sources": [ZJZS], "matched": True}
    # 组合意图优先：两组词各命中其一，回答更具体的那一类问题。
    for keys_a, keys_b, text, sources in COMBO_RULES:
        if any(k in q for k in keys_a) and any(k in q for k in keys_b):
            out: dict[str, Any] = {"question": q, "answer": text,
                                   "sources": sources, "matched": True}
            if plan_id:
                ov = service.plan_overview(plan_id)
                if ov:
                    out["plan"] = {"plan_id": plan_id,
                                   "actual_slots": ov.get("actual_slots"),
                                   "n_chase": ov.get("n_chase"),
                                   "n_steady": ov.get("n_steady"),
                                   "n_safe": ov.get("n_safe"),
                                   "boundary_notes": ov.get("boundary_notes", [])}
            return out
    for keys, text, sources in RULES:
        if any(k in q for k in keys):
            out: dict[str, Any] = {"question": q, "answer": text,
                                   "sources": sources, "matched": True}
            if plan_id:
                ov = service.plan_overview(plan_id)
                if ov:
                    out["plan"] = {"plan_id": plan_id,
                                   "actual_slots": ov.get("actual_slots"),
                                   "n_chase": ov.get("n_chase"),
                                   "n_steady": ov.get("n_steady"),
                                   "n_safe": ov.get("n_safe"),
                                   "boundary_notes": ov.get("boundary_notes", [])}
            return out
    return {"question": q, "answer": FALLBACK,
            "sources": [ZJZS], "matched": False}


def final_checklist(plan_id: str) -> dict[str, Any]:
    """提交前核对清单：只读落库方案，逐项给出状态与证据，不做新判断。"""
    ov = service.plan_overview(plan_id)
    if ov is None:
        return {"plan_id": plan_id, "error": "方案不存在"}
    slots = service.plan_slots(plan_id)
    checks = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "status": "ok" if ok else "attention",
                       "detail": detail})

    n = len(slots)
    add("志愿数量", n == 80, f"实际 {n} 个；浙江普通类平行志愿 80 个")
    risky = [s for s in slots if s.get("risk_flags")]
    add("硬风险标记", not risky,
        f"{len(risky)} 条带风险标记" + (f"（示例：{risky[0]['slot_no']} {risky[0]['risk_flags']}）"
                                  if risky else ""))
    phys = [s for s in slots if (s.get("physical_decision") or "pass") != "pass"]
    add("体检判定", not phys, f"{len(phys)} 条非 pass，需按章程原文复核")
    no_charter = [s for s in slots if not s.get("charter_url")]
    add("章程可追溯", not no_charter, f"{len(no_charter)} 条没有章程原文链接")
    last5 = slots[-5:]
    add("末位五档", all(s.get("tier") == "保" for s in last5),
        "末五位档位：" + "/".join(str(s.get("tier")) for s in last5))
    add("措辞口径", True, "系统使用「相对把握度」，不是录取概率")
    return {"plan_id": plan_id, "target_year": ov.get("target_year"),
            "segment": ov.get("segment"), "checks": checks,
            "boundary_notes": ov.get("boundary_notes", [])}
