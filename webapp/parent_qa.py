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

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

import parent_cite as C
import service

ROOT = Path(__file__).resolve().parents[1]
QUESTION_BANK_JSON = ROOT / "docs" / "家长问答-题库草案.json"

ZJZS = "https://www.zjzs.net/col/col27/index.html"
MOE = "http://www.moe.gov.cn/"

# 规则出处写法（2026-12-30 用户纠偏：出处必须是能点开的原文，不能只是网站首页/表名）：
#   - C.qa_original(url, title, org)   具体原文页（由 _resolve_rule_source 复核官方域+文章页）
#   - C.qa_entry(url, title, org)      官网入口（栏目页/首页），前端标「入口，非原文」
#   - C.qa_db_template(table, title=…) 库内结构化记录（暂无原文链接），前端明说
#   - "REF:xxx" 特殊标记：由 _citations_from_sources 从活库取「库内参考原文」
#     （取数失败即退回对应官网入口，绝不硬编码假链接）。
REF_CHARTER = "REF:charter"            # 库内 2026 校方招生章程原文（三位一体）
REF_MOE_LIST = "REF:moe_list"          # 教育部全国高等学校名单原文
REF_DUAL_HIGH = "REF:dual_high"        # 教育部 双高计划名单原文
REF_SPECIAL = "REF:special_rule"       # 考试院/阳光高考 军警院校招生通知原文
REF_EMPLOY = "REF:employment"          # 校方官方就业质量报告原文
REF_FCM = "REF:first_class_major"      # 一流本科专业建设点名单原文
REF_DEGREE = "REF:degree_eval"         # 学位中心学科评估公布页入口
REF_SCHOOL = "REF:school_plan"         # 校方招生计划原文
REF_RULE_ZJZS = "REF:rule_zjzs"        # 考试院热点问答原文（台账 ZJZS-HOTQA-2026）
REF_ADMIT_PLAN = "REF:admission_plan"  # 网上填报志愿通知原文（台账 ZJZS-POLICY-VOLUNTEER-2026）
REF_MAJOR_CATALOG = "REF:major_catalog"  # 教育部专业目录原件（.doc 附件原文）
# 精确对应规则的考试院原文（source_id 见 data/registry/zjzs_source_ledger.json）
LEDGER_RANK_2026 = "LEDGER:ZJZS-RANK-2026"          # 成绩分数段表（一分一段）
LEDGER_PLAN_2026 = "LEDGER:ZJZS-POLICY-PLAN-2026"   # 招生工作通知 + 实施方案
LEDGER_LINE_2026 = "LEDGER:ZJZS-POLICY-LINE-2026"   # 各类别分数线公告
LEDGER_POLICE_2026 = "LEDGER:ZJZS-POLICE-NOTICE-2026"  # 公安警察院校招生通知

_ZJZS_HOME = "https://www.zjzs.net/"
_ZJZS_RULES = ZJZS
_ZJZS_SPECIAL = "https://www.zjzs.net/col/col392/index.html"
_MOE_HOME = "http://www.moe.gov.cn/"
_CHSI_HOME = "https://gaokao.chsi.com.cn/"
_CHSI_CATALOG = "https://xz.chsi.com.cn/speciality/index.action"

def _rule_src(src: str | dict[str, Any]) -> dict[str, Any]:
    """规则库 sources 的每个条目统一成 source dict（不改变已有字符串写法）。"""
    if isinstance(src, dict):
        return src
    s = str(src or "").strip()
    return {"url": s, "title": "", "org": "", "note": ""} if s.startswith("http") else {"db": s}


RULES: list[tuple[tuple[str, ...], str, list[Any]]] = [
    (("位次", "分数", "哪个重要"),
     "位次优先。跨年分数因试卷难度和人数变化不可直接比，位次才是跨年可比的锚点；投档线是投档后自然形成的结果。",
     [LEDGER_RANK_2026, REF_RULE_ZJZS,
      C.qa_entry(ZJZS, "浙江省教育考试院 · 通知公告栏目（查当年一分一段表、投档线原文）", "浙江省教育考试院"),
      C.qa_db_template("admit_record", title="库内 2026 年投档录取数据（位次口径）")]),
    (("平行志愿",),
     "浙江普通类实行专业平行志愿：1 校 1 专业 = 1 个志愿，按「位次优先、遵循志愿」一轮投档，投档比例 1:1；"
     "档案一旦投出，不再检索后面的志愿。",
     [REF_RULE_ZJZS, LEDGER_PLAN_2026,
      C.qa_entry(ZJZS, "浙江省教育考试院 · 通知公告栏目（查当年普通类招生工作通知原文）", "浙江省教育考试院")]),
    (("80个志愿", "80 个志愿", "几个志愿", "多少个志愿", "志愿数量", "可以填多少"),
     "浙江普通类平行志愿最多可填 80 个，1 校 1 专业 = 1 个志愿；建议按冲/稳/保拉开梯度，保底志愿要留足，"
     "并逐条核对选考、体检、单科、学费等章程门槛。",
     [REF_ADMIT_PLAN, REF_RULE_ZJZS,
      C.qa_entry(ZJZS, "浙江省教育考试院 · 通知公告栏目（查当年志愿填报办法原文）", "浙江省教育考试院")]),
    (("一段线", "本科线"),
     "一段线不等于本科线。浙江一段线按实考人数比例划定，过线不保证本科录取；二段还有剩余计划和征求志愿机会。",
     [LEDGER_LINE_2026,
      C.qa_entry(ZJZS, "浙江省教育考试院 · 通知公告栏目（查当年分段线公告原文）", "浙江省教育考试院"),
      C.qa_db_template("admit_control_line", title="库内历年分段线记录")]),
    (("退档", "第二志愿", "补投"),
     "专业平行志愿一轮一次投档。退档后不会再补投到后面的志愿，只能等下一轮或征求志愿；提前批传统志愿规则不同。",
     [REF_RULE_ZJZS, REF_CHARTER,
      C.qa_entry(ZJZS, "浙江省教育考试院 · 通知公告栏目（查当年投档录取规则原文）", "浙江省教育考试院")]),
    (("滑档",),
     "滑档是指所填志愿的投档线都高于你的位次，档案一个都没投出去；浙江普通类一轮投档，滑档后只能等下一段或征求志愿，"
     "不会补投到下一轮之前的志愿。保底志愿要留足，并核对选考、体检等门槛。",
     [REF_RULE_ZJZS,
      C.qa_entry(ZJZS, "浙江省教育考试院 · 通知公告栏目（查当年投档录取规则原文）", "浙江省教育考试院")]),
    (("服从调剂", "专业调剂"),
     "普通类专业平行志愿是 1 校 1 专业 = 1 个志愿，没有专业服从调剂；提前批传统志愿（5×6）才涉及服从。",
     [REF_ADMIT_PLAN, REF_RULE_ZJZS,
      C.qa_entry(ZJZS, "浙江省教育考试院 · 通知公告栏目（查当年志愿设置原文）", "浙江省教育考试院")]),
    (("相对把握度", "概率", "99%"),
     "系统的「相对把握度」是排序用的相对位置分，不是录取概率，也不是随机抽签。保档阈值按落库判定，末位仍需看门槛风险。",
     [C.qa_db_template("vol_plan_slot", title="库内方案槽位（相对把握度口径）")]),
    (("毕业去向落实率", "就业率", "口径"),
     "毕业去向落实率与就业率不是一回事：前者含升学、出国、灵活就业等去向，后者口径更窄，不能互相替代，也不能跨年份混比。",
     [REF_EMPLOY,
      C.qa_entry(_MOE_HOME, "中华人民共和国教育部官网（查高校毕业生就业统计口径相关文件）", "中华人民共和国教育部"),
      C.qa_db_template("ref_employment_metric", title="库内就业指标（仅 official_school / official_edu）")]),
    (("选考", "科目", "不符合"),
     "选考要求以当年招生章程和考试院计划为准；系统在方案门槛账本里逐条给出通过/不通过与原因，可点开章程原文复核。",
     [REF_CHARTER,
      C.qa_entry(_ZJZS_SPECIAL, "浙江省教育考试院 · 三位一体报考专题（2026）", "浙江省教育考试院"),
      C.qa_db_template("v_program_gate_all", title="库内招生单元门槛账本（逐条通过/不通过）")]),
    (("体检", "色弱", "色盲"),
     "体检限制以章程为准；色觉等限制按结构化规则判定，通常以「降级提示」而非直接剔除呈现，请按章程原文和体检结论核对。",
     [REF_CHARTER,
      C.qa_db_template("charter_clause", title="库内章程条款摘录（体检要求）"),
      C.qa_db_template("ref_physical_rule", title="库内体检限制判定规则")]),
    (("学费", "民办", "独立学院"),
     "办学性质、学费和校区都在招生章程与计划字段里；校级学费不写进专业表，避免把全校区间误当成某个专业的价格。",
     [REF_CHARTER, C.qa_db_template("school_fee_range", title="库内校级学费区间（2026）")]),
    (("提前批", "三位一体", "强基"),
     "提前批与后续普通类批次是不同投档轮次；未录取不影响后续，已录取则不再参加后续批次。三位一体/强基需看专门招生简章。",
     [REF_ADMIT_PLAN, LEDGER_POLICE_2026,
      C.qa_entry(_ZJZS_SPECIAL, "浙江省教育考试院 · 三位一体报考专题（2026）", "浙江省教育考试院"),
      C.qa_entry(_CHSI_HOME, "教育部阳光高考平台（强基计划等特殊类型招生专栏）", "教育部阳光高考平台")]),
    (("核心课程", "培养", "前景", "就业方向"),
     "专业课程与就业方向建议查教育部专业目录和高校官方专业介绍；本项目已收录教育部《普通高等学校本科专业目录（2026年）》原件，但尚未完成逐专业课程入库。",
     [REF_MAJOR_CATALOG,
      C.qa_original(_CHSI_CATALOG, "教育部《普通高等学校本科专业目录（2026年）》（学信网专业洞察）", "教育部学信网"),
      C.qa_db_template("core_major", title="库内专业目录原件摘录（2026 版 883 条）")]),
]

# 组合意图（比单条 RULES 更具体，必须先匹配）。
# 家长常把「门槛」和「退档」连在一句里问，例如「我家孩子色弱，会被退档吗？」。
# 若只按 RULES 的 any() 顺序匹配，泛化的「退档」规则会先命中，答成投档机制，
# 而用户真正关心的是章程硬条件这类门槛。每条为 (门槛词组, 结果词组, 回答, 来源)，
# 两组词各命中至少一个才算命中。
# 2026-12-19 泛化：从体检一族扩展到选考/单科/学费，修掉同类误命中（ADR-007）。
COMBO_RULES: list[tuple[tuple[str, ...], tuple[str, ...], str, list[Any]]] = [
    (("体检", "色弱", "色盲", "色觉", "身体条件"),
     ("退档", "被退", "不符合", "限制"),
     "会不会退档要看招生章程的硬条件：色觉等体检限制按结构化规则判定，通常作「降级提示」"
     "而非直接剔除；只有在章程明确设限且考生不符合时才会退档，且一轮一次投档后不能补投。"
     "请以章程原文和体检结论逐条核对。",
     [REF_CHARTER,
      C.qa_db_template("charter_clause", title="库内章程条款摘录（体检要求）"),
      C.qa_db_template("ref_physical_rule", title="库内体检限制判定规则")]),
    (("选考", "选科", "科目要求"),
     ("退档", "被退", "不符合"),
     "选考科目不满足是投档前的资格门槛，不是投档后的退档：系统在方案门槛账本里按当年招生章程"
     "和考试院计划逐条判定通过/不通过，不满足的招生单元不会进入可报范围。"
     "请点开章程原文和 v_program_gate_all 复核。",
     [REF_CHARTER,
      C.qa_entry(_ZJZS_SPECIAL, "浙江省教育考试院 · 三位一体报考专题（2026）", "浙江省教育考试院"),
      C.qa_db_template("v_program_gate_all", title="库内招生单元门槛账本（逐条通过/不通过）")]),
    (("单科", "外语", "语种", "口试"),
     ("退档", "被退", "不符合"),
     "单科成绩、外语语种、口试等要求以招生章程为准，属于投档前就要核对的硬条件；"
     "不满足会在门槛账本里判不通过，而不是投档后再退档。请按章程原文逐条核对。",
     [REF_CHARTER,
      C.qa_db_template("charter_clause", title="库内章程条款摘录（单科/外语/口试要求）"),
      C.qa_db_template("v_program_gate_all", title="库内招生单元门槛账本（逐条通过/不通过）")]),
    (("学费", "民办", "独立学院", "办学性质"),
     ("退档", "被退", "不符合", "退学"),
     "学费与办学性质在招生章程和计划字段里明示，属于报考前须知；是否缴费、欠费如何处理"
     "由校方章程规定，与投档阶段的退档是两回事。请按章程原文和 school_fee_range 核对。",
     [REF_CHARTER, C.qa_db_template("school_fee_range", title="库内校级学费区间（2026）")]),
]

FALLBACK = ("这个问题暂未收录到标准答案，不做猜测。此问题库内没有可核验记录，"
            "建议查浙江省教育考试院官网原文，或在「专业查询」里点开具体招生单元看来源与口径。")

# 无校名、无主题的「泛问」（如「食堂怎么样」「宿舍条件怎么样」）：库内确实没有可核验记录。
GENERIC_PATTERNS = (
    "怎么样", "怎样", "如何", "好不好", "可以吗", "能吗", "行吗", "有用吗", "值得吗", "重要吗",
)


def _is_generic_question(q: str) -> bool:
    """是否属于「泛泛而问」：没有院校名，也没有任何主题词/数字/规则词。"""
    if re.search(r"\d", q):
        return False
    for keys, _text, _sources in RULES:
        if any(k in q for k in keys):
            return False
    for keys_a, keys_b, _text, _sources in COMBO_RULES:
        if any(k in q for k in keys_a) and any(k in q for k in keys_b):
            return False
    topic_hints = ("一段线", "二段线", "特控线", "批次线", "省控线", "控制线", "分数线",
                   "有哪些", "哪些", "名单", "什么大学", "什么学校", "能上", "能报",
                   "就业", "薪资", "工资", "学费", "收费", "专业", "学科", "报名人数", "人数")
    return not any(k in q for k in topic_hints)

# 已收录标准问题清单（100 条 / 6 类 / 599 个别问法）。
# 权威数据源 = docs/家长问答-题库草案.json（配套 CSV 供人工审阅），
# 与代码同源加载，题号、题干、分类、别名、答案类型、出处不再双份维护。
def _load_question_bank() -> list[dict[str, Any]]:
    doc = json.loads(QUESTION_BANK_JSON.read_text(encoding="utf-8"))
    out: list[dict[str, Any]] = []
    for it in doc["items"]:
        d = dict(it)
        d["hints"] = list(it["hints"])
        d["aliases"] = list(it["aliases"])
        d["sources"] = list(it["sources"])
        out.append(d)
    return out


QUESTION_BANK: list[dict[str, Any]] = _load_question_bank()


def questions() -> dict[str, Any]:
    """按分类返回已收录的标准问题，供界面下拉选择（不暴露内部规则实现）。"""
    cats: list[dict[str, Any]] = []
    idx: dict[str, dict[str, Any]] = {}
    for it in QUESTION_BANK:
        c = it["category"]
        if c not in idx:
            idx[c] = {"category": c, "items": []}
            cats.append(idx[c])
        idx[c]["items"].append({"id": it["id"], "question": it["question"],
                                "hints": list(it["hints"]),
                                "aliases": list(it["aliases"]),
                                "alias_count": len(it["aliases"]),
                                "answer_type": it["answer_type"]})
    return {"total": len(QUESTION_BANK), "categories": cats,
            "note": "下拉按分类选择已收录的标准问题；也可以自由输入。未收录的问题不会编造，只给相近的可问问题。"}


_SUGGEST_STOP = set("？?，,。.、；;：:的了呢吗啊是你们我他她这那个在有会就能可以怎么样请问")
_SUGGEST_STOP_BIGRAMS = {"哪个", "什么", "怎么", "可以", "多少", "是不", "不是", "哪些", "如何", "我们", "你们"}


def _suggest(q: str, limit: int = 3) -> list[dict[str, str]]:
    """未命中时按关键词/字面重合度给出相近的标准问题（只做引导，不改判定）。

    打分：命中该题关键词 +5；与题干共享 2 字词 +2；共享单字 +1（只计汉字，数字/英文不参与）；
    低于 4 分不展示，避免用无关问题凑数。
    """
    def _cjk(s: str) -> str:
        return "".join(ch for ch in s if "\u4e00" <= ch <= "\u9fff")

    q_cjk = _cjk(q)
    q_bigrams = {q_cjk[i:i + 2] for i in range(len(q_cjk) - 1)} if len(q_cjk) > 1 else set()
    q_bigrams -= _SUGGEST_STOP_BIGRAMS
    scored: list[tuple[int, int, dict[str, Any]]] = []
    for i, it in enumerate(QUESTION_BANK):
        if it["answer_type"] == "none":
            continue  # 未收录题不进建议，保证点进去都有确定答案
        score = 0
        for h in it["hints"]:
            if h and h in q:
                score += 5
        qq = _cjk(it["question"])
        qb = {qq[j:j + 2] for j in range(len(qq) - 1)}
        score += 2 * len(q_bigrams & qb)
        score += sum(1 for ch in set(q_cjk)
                     if ch not in _SUGGEST_STOP and ch in qq)
        if score >= 4:
            scored.append((-score, i, it))
    scored.sort()
    if not scored:
        # 未收录题若只命中 none 类，仍给最相近的几个可回答标准题作引导。
        for i, it in enumerate(QUESTION_BANK):
            if it["answer_type"] == "none":
                continue
            qq = _cjk(it["question"])
            score = 5 * sum(1 for h in it["hints"] if h and h in q)
            score += 2 * len(q_bigrams & {qq[j:j + 2] for j in range(len(qq) - 1)})
            score += sum(1 for ch in set(q_cjk) if ch not in _SUGGEST_STOP and ch in qq)
            if score > 0:
                scored.append((-score, i, it))
        scored.sort()
    return [{"id": it["id"], "category": it["category"], "question": it["question"]}
            for _, _, it in scored[:limit]]


_BY_ID: dict[str, dict[str, Any]] = {it["id"]: it for it in QUESTION_BANK}

# ---------------------------------------------------------------------------
# 别名索引：一条标准问题 + 5–10 个常见别问法映射到同一个 id（2026-12-30 蓝图落地）
# ---------------------------------------------------------------------------
_POLITE_PREFIXES = ("请问一下", "请问", "老师好", "老师", "您好", "想问一下", "想问下",
                    "问一下", "我家孩子", "孩子", "帮我看看")


def _norm_q(s: str) -> str:
    """归一化问句：全半角统一、去礼貌前缀、去空白标点，便于别名精确/包含匹配。"""
    s = unicodedata.normalize("NFKC", s or "").strip()
    changed = True
    while changed and s:
        changed = False
        for p in _POLITE_PREFIXES:
            if s.startswith(p) and len(s) > len(p):
                s = s[len(p):].lstrip("，,。.、！!？? ")
                changed = True
                break
    return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", "", s).lower()


def _build_alias_index() -> tuple[dict[str, tuple[str, str]], list[tuple[str, str, str]]]:
    """返回 (精确索引, 子串索引)：key → (id, "question"/"alias")。

    冲突按「更具体的那条」优先：标准问题 > 别名；同层取题干更长者。
    """
    exact: dict[str, tuple[str, str]] = {}
    substr: list[tuple[str, str, str]] = []
    # 标准问题先入索引（优先级最高）
    for it in QUESTION_BANK:
        k = _norm_q(it["question"])
        if k and len(k) >= 4 and k not in exact:
            exact[k] = (it["id"], "question")
    # 别名：同一归一化别名只归属一个 id
    for it in QUESTION_BANK:
        for a in it["aliases"]:
            k = _norm_q(a)
            if len(k) < 4 or k in exact:
                continue
            exact[k] = (it["id"], "alias")
            substr.append((k, it["id"], "alias"))
    # 题干也纳入子串索引（如「请问什么是平行志愿啊」包含题干）
    for it in QUESTION_BANK:
        k = _norm_q(it["question"])
        if len(k) >= 4:
            substr.append((k, it["id"], "question"))
    substr.sort(key=lambda x: -len(x[0]))
    return exact, substr


_ALIAS_EXACT, _ALIAS_SUBSTR = _build_alias_index()


def _match_alias(q: str) -> tuple[dict[str, Any], str] | None:
    """按归一化精确 → 别名包含匹配已收录题目；返回 (题目, "alias"/"question")。"""
    nq = _norm_q(q)
    if not nq:
        return None
    hit = _ALIAS_EXACT.get(nq)
    if hit:
        return _BY_ID[hit[0]], "alias"
    # 别名长度 ≥ 4 才允许包含匹配；多个命中取最长别名（最具体），
    # 且要求问句与别名长度差不超过 12 字，防止超长无关问句被 4 字别名误吸。
    best: tuple[int, str, str] | None = None
    for k, qid, _kind in _ALIAS_SUBSTR:
        if len(k) < 4:
            continue
        if k in nq and len(nq) - len(k) <= 12:
            if best is None or len(k) > best[0]:
                best = (len(k), qid, "alias")
        elif nq in k and len(k) - len(nq) <= 12:
            if best is None or len(nq) > best[0]:
                best = (len(nq), qid, "alias")
    if best:
        return _BY_ID[best[1]], best[2]
    return None


# ---------------------------------------------------------------------------
# 题库出处映射：AUTH-* → 具体原文页 / 官网入口；库表:* → 库内结构化记录。
# 按题目主题从考试院原文台账选最贴切的原文，不把网站首页冒充原文。
# ---------------------------------------------------------------------------
_AUTH_ORG: dict[str, tuple[str, str]] = {
    "AUTH-ZJZS-001": ("www.zjzs.net", "浙江省教育考试院"),
    "AUTH-ZJGOV-001": ("www.zj.gov.cn", "浙江省人民政府"),
    "AUTH-MOE-001": ("www.moe.gov.cn", "中华人民共和国教育部"),
    "AUTH-CHSI-001": ("gaokao.chsi.com.cn", "教育部阳光高考平台"),
    "AUTH-CHSI-CATALOG-001": ("xz.chsi.com.cn", "教育部学信网专业库"),
    "AUTH-MOE-VOC-CATALOG-001": ("www.moe.gov.cn", "中华人民共和国教育部"),
    "AUTH-EDU-SCHOOL-001": ("gaokao.chsi.com.cn", "高校官方招生网"),
    "AUTH-ZJEDU-001": ("jyt.zj.gov.cn", "浙江省教育厅"),
    "AUTH-ZJZS-LINKS-001": ("www.zjzs.net", "浙江省教育考试院"),
}


def _zjzs_original_for(text: str) -> dict[str, Any] | None:
    """按题目主题从考试院台账选对应原文页（取不到返回 None → 退回官网入口）。"""
    sid = "ZJZS-HOTQA-2026"  # 默认：高考招生志愿填报热点问答（覆盖绝大多数口径）
    if any(k in text for k in ("军校", "军检", "报考流程")) and "提前批" not in text[:4]:
        sid = "ZJZS-MILITARY-GUIDE-2026"
    elif any(k in text for k in ("公安", "警察", "体能")):
        sid = "ZJZS-POLICE-NOTICE-2026"
    elif any(k in text for k in ("分数线", "一段线", "二段线", "特控线", "分段线")):
        sid = "ZJZS-POLICY-LINE-2026"
    elif any(k in text for k in ("一分一段", "分数段表", "位次", "分数")):
        sid = "ZJZS-RANK-2026"
    elif any(k in text for k in ("平行投档", "投档线", "最低位次")):
        sid = "ZJZS-REC-2026-D1"
    elif any(k in text for k in ("网上填报", "密码", "提交", "80 个", "80个", "志愿填报时间", "提前批")):
        sid = "ZJZS-POLICY-VOLUNTEER-2026"
    elif any(k in text for k in ("章程", "选考", "学费", "中外合作", "校区")):
        sid = "ZJZS-POLICY-PLAN-2026"
    return C.ref_ledger_article(sid)


def _auth_citation(auth: str, con: Any, text: str = "") -> dict[str, Any] | None:
    host, org = _AUTH_ORG.get(auth, ("", ""))
    if not host:
        return None
    if auth == "AUTH-ZJZS-001":
        if any(k in text for k in ("就业", "升学", "保研", "毕业去向", "月薪", "薪资")):
            return C.ref_employment_report(con) or C.ref_ledger_article("ZJZS-HOTQA-2026")
        return _zjzs_original_for(text) or C.official_entry(host, title="浙江省教育考试院官网", org=org)
    if auth == "AUTH-MOE-001":
        if any(k in text for k in ("双高", "高职")):
            return C.ref_dual_high(con) or C.official_entry(host, title="教育部官网", org=org)
        if any(k in text for k in ("985", "211", "双一流", "名单", "高校", "层次", "性质")):
            return C.ref_official_list(con) or C.official_entry(host, title="教育部官网", org=org)
        return C.official_entry(host, title="中华人民共和国教育部官网", org=org)
    if auth in ("AUTH-CHSI-CATALOG-001", "AUTH-MOE-VOC-CATALOG-001"):
        return C.ref_major_catalog(con) or C.official_entry(host, title="教育部专业目录公布页", org=org)
    if auth == "AUTH-EDU-SCHOOL-001":
        return C.ref_charter_article(con) or C.official_entry(
            "gaokao.chsi.com.cn", title="教育部阳光高考平台 · 高校招生章程", org="教育部阳光高考平台")
    path = "/col/col15/index.html" if auth == "AUTH-ZJZS-LINKS-001" else "/"
    return C.official_entry(host, path=path, title=org + (" · 友情链接目录" if path != "/" else "官网"),
                            org=org)

# 规则 → 标准问题 id 的显式映射（界面回填「已收录问题」用；不靠关键词反查，避免撞车）。
# test_parent_qa 断言：每条 RULES / COMBO_RULES 都有映射，且映射指向的问题确实能命中。
_RULE_QID: dict[tuple[str, ...], str] = {
    ("位次", "分数", "哪个重要"): "Q15",
    ("平行志愿",): "Q01",
    ("80个志愿", "80 个志愿", "几个志愿", "多少个志愿", "志愿数量", "可以填多少"): "Q02",
    ("一段线", "本科线"): "Q07",
    ("退档", "第二志愿", "补投"): "Q03",
    ("滑档",): "Q04",
    ("服从调剂", "专业调剂"): "Q05",
    ("相对把握度", "概率", "99%"): "Q18",
    ("毕业去向落实率", "就业率", "口径"): "Q19",
    ("选考", "科目", "不符合"): "Q12",
    ("体检", "色弱", "色盲"): "Q13",
    ("学费", "民办", "独立学院"): "Q14",
    ("提前批", "三位一体", "强基"): "Q06",
    ("核心课程", "培养", "前景", "就业方向"): "Q20",
}
_COMBO_QID: dict[tuple[str, ...], str] = {
    ("体检", "色弱", "色盲", "色觉", "身体条件"): "Q08",
    ("选考", "选科", "科目要求"): "Q09",
    ("单科", "外语", "语种", "口试"): "Q10",
    ("学费", "民办", "独立学院", "办学性质"): "Q11",
}


# 题库里其余 answer_type=rule 的题目也补进 RULES + _RULE_QID，
# 让「规则题必有显式映射」成立，且在别名未精确覆盖时仍有关键词兜底。
def _extend_rules_from_bank() -> None:
    mapped = set(_RULE_QID.values()) | set(_COMBO_QID.values())
    used = set(_RULE_QID)
    for it in QUESTION_BANK:
        if it["answer_type"] != "rule" or it["id"] in mapped:
            continue
        # 关键词至少 4 个汉字（或 3 字符含数字/字母），避免「浙江」「报名」「专业」
        # 这类 2 字词在宽泛兜底里串台（蓝图 §10 第 5 条同源纪律）。
        keys = tuple(dict.fromkeys(
            h.strip() for h in it["hints"]
            if isinstance(h, str) and (len(h.strip()) >= 4
                                       or (len(h.strip()) >= 3 and re.search(r"[\dA-Za-z]", h)))))
        if not keys:
            cand = _norm_q(it["question"])
            keys = (cand[:8],) if len(cand) >= 6 else ()
        if not keys:
            continue
        # 与已有规则撞键时用题干片段/题号消歧，保证每条 rule 题都有显式映射
        if keys in used:
            cand = _norm_q(it["question"])[:10]
            keys = tuple(dict.fromkeys((*keys, cand)))
        if keys in used:
            keys = (*keys, it["id"].lower())
        RULES.append((keys, it["answer"], it["sources"]))
        _RULE_QID[keys] = it["id"]
        used.add(keys)


_extend_rules_from_bank()


def _dynamic(q: str) -> tuple[str, str, list[Any]] | None:
    """分数↔位次这类能直接查落库表的问答；返回 (回答, 标准问题 id)。"""
    m = re.search(r"(\d{3})\s*分.*(位次|排名)", q)
    if m:
        score = int(m.group(1))
        con = service.connect()
        try:
            r = service.score_to_rank(con, 2026, score)
        finally:
            con.close()
        return ((f"按 2026 年一分一段表，{score} 分对应累计位次约 {r.get('rank_c', r.get('rank'))}。"
                 "跨年请以位次而非分数比较。来源：浙江省教育考试院一分一段表。"),
                "Q16", [LEDGER_RANK_2026,
                        C.qa_db_template("admit_score_rank", title="库内 2026 年一分一段表（位次口径）")])
    m = re.search(r"(?:位次\s*(\d{3,6})|(\d{3,6})\s*名).*?(?:分数|多少分)", q)
    if m:
        rank = int(m.group(1) or m.group(2))
        con = service.connect()
        try:
            r = service.rank_to_score(con, 2026, rank)
        finally:
            con.close()
        return ((f"按 2026 年一分一段表，位次 {rank} 对应分数约 {r.get('score')}。"
                 "来源：浙江省教育考试院一分一段表。"),
                "Q17", [LEDGER_RANK_2026,
                        C.qa_db_template("admit_score_rank", title="库内 2026 年一分一段表（位次口径）")])
    return None


def _citation_from_source(src: Any, con: Any = None, context: dict[str, Any] | None = None) -> dict[str, Any]:
    """把一条规则出处还原成结构化引用：kind ∈ original / entry / db。

    - dict 带 "original"/"entry"/"table"：直接构造（文章页判定在下方统一复核）。
    - "REF:*"：从活库取参考原文（取不到 → 退化到对应官网入口，绝不伪造 URL）。
    - "http…"：旧写法兼容（按 url 判原文/入口）。
    - 其它字符串：旧写法「项目内 xxx」→ 库内记录。
    """
    if isinstance(src, dict):
        if src.get("original"):
            url = src["original"]
            kind = "original" if (C.is_official_url(url) and C.looks_like_article(url)) else "entry"
            return C.make_citation(title=src.get("title") or "", org=src.get("org") or "",
                                   url=url, kind=kind, note=src.get("note") or "")
        if src.get("entry"):
            return C.make_citation(title=src.get("title") or "", org=src.get("org") or "",
                                   url=src["entry"], kind="entry", note=src.get("note") or "")
        if src.get("table"):
            return C.make_citation(title=src.get("title") or "", org=src.get("org") or "项目内落库表",
                                   url=None, kind="db", table=src["table"],
                                   note=src.get("note") or "库内结构化记录（暂无原文链接）")
        url = src.get("url") or ""
        if not url:
            return C.make_citation(title=src.get("title") or "", org=src.get("org") or "",
                                   url=None, kind="db", table=src.get("table") or "",
                                   note=src.get("note") or "库内结构化记录（暂无原文链接）")
        return C.make_citation(title=src.get("title") or "", org=src.get("org") or "",
                               url=url, note=src.get("note") or "")
    s = str(src or "").strip()
    if s.startswith("AUTH-"):
        text = ""
        if context:
            text = " ".join([str(context.get("question", "")),
                             " ".join(context.get("hints") or []),
                             " ".join((context.get("aliases") or [])[:3])])
        return _auth_citation(s, con, text) or C.official_entry(_ZJZS_HOME,
            title="浙江省教育考试院官网", org="浙江省教育考试院")
    if s.startswith("库表:"):
        table = s[3:].strip()
        return C.make_citation(title=f"库内 {table} 记录", org="项目内落库表",
                               url=None, kind="db", table=table,
                               note="库内结构化记录（暂无原文链接）")
    if s.startswith("LEDGER:"):
        return C.ref_ledger_article(s[7:]) or C.official_entry(_ZJZS_HOME,
            title="浙江省教育考试院官网", org="浙江省教育考试院")
    if s.startswith("REF:"):
        got = _ref_from_db(s[4:], con)
        if got:
            return got
        # 取不到参考原文 → 退回官网入口（绝不写假链接）
        return C.official_entry(_ZJZS_HOME, title="浙江省教育考试院官网", org="浙江省教育考试院")
    if s.startswith("http"):
        return C.make_citation(title="", org="", url=s)
    name = s.replace("项目内 ", "").strip()
    return C.make_citation(title=name, org="项目内落库表", url=None, kind="db",
                           table=name.split(" ")[0].split("/")[0], note="库内结构化记录（暂无原文链接）")


def _ref_from_db(kind: str, con: Any = None) -> dict[str, Any] | None:
    """从库内取参考原文（具体文章页）。取数失败返回 None，由调用方退回官网入口。"""
    own = con is None
    if own:
        try:
            con = service.connect()
        except Exception:
            return None
    try:
        fn = {"charter": C.ref_charter_article, "moe_list": C.ref_official_list,
              "dual_high": C.ref_dual_high, "degree_eval": C.ref_degree_eval,
              "employment": C.ref_employment_report, "first_class_major": C.ref_first_class_major,
              "special_rule": C.ref_special_rule, "school_plan": C.ref_charter_article_any,
              "rule_zjzs": C.ref_rule_zjzs, "admission_plan": C.ref_admission_plan,
              "major_catalog": C.ref_major_catalog}.get(kind)
        if fn is None:
            return None
        if kind == "special_rule":
            return fn(con, "police")
        return fn(con)
    except Exception:
        return None
    finally:
        if own and con is not None:
            try:
                con.close()
            except Exception:
                pass


def _citations_from_sources(sources: list[Any], context: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """把规则库的来源整理成结构化出处（界面可点击核对）。

    2026-12-30 起每条出处带 kind：
      - original：可点开的原文页（高校招生章程/考试院通知/教育部名单原文）
      - entry：官网入口/栏目页（非具体原文，界面会标注「入口，非原文」）
      - db：库内结构化记录（暂无原文链接，界面明说）
    """
    con = None
    try:
        con = service.connect()
    except Exception:
        con = None
    try:
        out = [_citation_from_source(s, con, context) for s in sources]
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    if not out and context is not None:
        # 平台自述类题目（无外部权威源）：如实标「库内/平台口径」，不伪造外链。
        out.append(C.make_citation(title="平台功能与口径说明（项目内规则）",
                                   org="项目内口径", url=None, kind="db",
                                   note="平台自身功能说明，非外部政策文件；政策以考试院原文为准"))
    return C.finalize(out)


def _matched(q: str, text: str, sources: list[Any], item: dict[str, Any] | None,
             plan_id: str | None = None, matched_by: str = "rule",
             source_kind: str = "rule") -> dict[str, Any]:
    cites = _citations_from_sources(sources, item)
    # 对外 sources 统一成「出处标题」字符串（与 evidence/general 两条链路一致），
    # 结构化出处看 citations（带 kind / source_url）。
    out: dict[str, Any] = {"question": q, "answer": text,
                           "sources": [c["title"] for c in cites], "matched": True,
                           "source_kind": source_kind, "citations": cites,
                           "matched_by": matched_by}
    if item is not None:
        out["matched_id"] = item["id"]
        out["matched_question"] = item["question"]
        out["category"] = item["category"]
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


def _match_rule(q: str) -> tuple[str, list[Any], dict[str, Any] | None] | None:
    """按规则库找答案；命中时回填对应的标准问题（用于界面显示「已收录问题」）。"""
    for keys_a, keys_b, text, sources in COMBO_RULES:
        if any(k in q for k in keys_a) and any(k in q for k in keys_b):
            return text, sources, _BY_ID.get(_COMBO_QID.get(keys_a, ""))
    for keys, text, sources in RULES:
        if any(k in q for k in keys):
            return text, sources, _BY_ID.get(_RULE_QID.get(keys, ""))
    return None


def answer(question: str, plan_id: str | None = None, use_ai: bool = True,
           model: Any = None) -> dict[str, Any]:
    """家长问答入口。

    顺序：动态换算 → 规则库标准答案（逐字保留、不交给模型改写）→ 库内/权威证据
    检索 + 可选 AI 表述（后置校验，带出处）→ 未收录兜底（给相近问题引导）。
    """
    q = (question or "").strip()
    if not q:
        return {"question": q, "answer": "请输入问题。", "sources": [], "matched": False,
                "source_kind": "none", "citations": [], "suggestions": [],
                "matched_by": "general"}
    dyn = _dynamic(q)
    if dyn is not None:
        text, qid, sources = dyn
        out = _matched(q, text, sources, _BY_ID.get(qid), plan_id,
                       matched_by="dynamic", source_kind="evidence")
        out["ai_used"] = False
        out["degraded"] = False
        return out

    def _evidence_out(res: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {
            "question": q, "answer": res["answer"],
            "sources": [c["title"] for c in res["citations"]],
            "citations": res["citations"],
            "matched": True, "source_kind": "evidence", "matched_by": "evidence",
            "ai_used": res["ai_used"], "degraded": res["degraded"],
            "model_note": res["model_note"], "validation": res["validation"],
            "policy": res["policy"],
        }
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

    import parent_ai
    import parent_evidence
    eff_model = model if use_ai else None

    # 100 条标准问题 + 599 个别问法：归一化后精确/包含命中，先于宽泛关键词与证据分支，
    # 保证「换个说法」稳定回到同一条标准问题（蓝图 §5.3）。
    alias_hit = _match_alias(q)
    if alias_hit is not None:
        item, how = alias_hit
        atype = item["answer_type"]
        if atype == "none":
            # 库内确实没有可核验记录：如实未收录 + 权威出处 + 相近引导，不编造。
            # 回填 matched_id：让埋点台账能看出「已核定为 Qxx（库内无记录）」，避免重复人工核定。
            cites = _citations_from_sources(item["sources"], item)
            return {"question": q, "answer": "暂未收录：" + item["answer"],
                    "sources": [c["title"] for c in cites], "citations": cites,
                    "matched": False, "source_kind": "none", "matched_by": "alias",
                    "matched_id": item["id"], "matched_question": item["question"],
                    "category": item["category"], "suggestions": _suggest(q)}
        if atype == "evidence":
            facts = parent_evidence.gather(q)
            if facts:
                res = parent_ai.answer(q, model=eff_model, facts=facts)
                if res is not None:
                    out = _evidence_out(res)
                    out.update({"matched_id": item["id"],
                                "matched_question": item["question"],
                                "category": item["category"]})
                    return out
            # 点名院校类标准题（如「这个学校的就业率」）未带校名时，不编造数字，
            # 给出该题的「如何查证」口径 + 库表/权威出处。
            return _matched(q, item["answer"], item["sources"], item, plan_id,
                            matched_by="evidence", source_kind="evidence")
        return _matched(q, item["answer"], item["sources"], item, plan_id, matched_by=how)

    # 点名院校的「事实型」问题（学费/就业/学科/录取位次/地点）优先走库内证据；
    # 点名院校 + 明确年份 + 章程条款类门槛词（体检/单科/外语/转专业等）也优先走
    # 当年招生章程条款证据，以便挂对应年份校方章程原文。退档等通用政策仍由规则库逐字回答。
    # 注意：证据检索本身不依赖模型（界面查询优先）；use_ai 只控制是否让模型改写表述。
    sid, _sname = parent_evidence.find_school(q)
    if sid:
        aspects = parent_evidence.aspects_of(q)
        y = parent_evidence._question_year(q)
        gate_year = bool(
            y and "gate" in aspects
            and any(k in q for k in ("体检", "色弱", "色盲", "色觉", "单科", "外语", "语种",
                                     "口试", "转专业", "录取规则", "调剂", "男女", "章程",
                                     "专业级差", "分数优先"))
        )
        if (aspects & {"fee", "employment", "discipline", "admission", "location", "life"}) or gate_year:
            facts = parent_evidence.gather(q)
            if gate_year:
                facts = [f for f in facts
                         if f["table"] in ("charter_clause", "school_charter_original")]
            # 只有基本登记信息时（如「XX怎么样」），若问题不是在问院校本身则不算证据命中
            if any("院校基本登记信息" not in f["title"] for f in facts):
                res = parent_ai.answer(q, model=eff_model, facts=facts)
                if res is not None:
                    return _evidence_out(res)

    # 无校名、但能查到具体数值的主题（分段线数值 / 位次能上什么学校 / 专业 / 地区名单）：
    # 先于规则库，避免「位次 5000 能上什么学校」被「位次优先」规则抢答。
    # 例外：标准问题库里「一段线是不是本科线」「学费/民办/独立学院怎么看」这类口径题，
    # 仍由规则库逐字回答（界面下拉/回填 matched_id 都依赖规则库）。
    standard_q = any(it["question"] == q for it in QUESTION_BANK)
    if not sid and not standard_q:
        facts = parent_evidence.gather(q)
        if facts:
            res = parent_ai.answer(q, model=eff_model, facts=facts)
            if res is not None:
                return _evidence_out(res)

    hit = _match_rule(q)
    if hit is not None:
        text, sources, item = hit
        return _matched(q, text, sources, item, plan_id)

    res = parent_ai.answer(q, model=eff_model)
    if res is not None:
        return _evidence_out(res)

    # 泛问（没有任何主题词/院校/数字，查库必然无果）：如实说未收录，不调用模型凑话。
    if _is_generic_question(q):
        facts = parent_evidence.gather_general(q)
        return {"question": q, "answer": FALLBACK,
                "sources": [c["title"] for c in parent_ai._citations(facts)],
                "citations": parent_ai._citations(facts), "matched": False,
                "source_kind": "none", "matched_by": "general",
                "suggestions": _suggest(q)}

    # 规则库与定向证据都未命中：给出「通用参考回答」——库内要点 + 权威机构官网入口。
    # 开启 AI 时由模型组织语言（数字/专业名/出处仍要过校验），界面标注为「通用参考」以便区分标准答案。
    gen = parent_ai.general_answer(q, model=eff_model)
    out: dict[str, Any] = {
        "question": q, "answer": gen["answer"],
        "sources": [c["title"] for c in gen["citations"]],
        "citations": gen["citations"],
        "matched": True, "source_kind": "general", "matched_by": "general",
        "ai_used": gen["ai_used"], "degraded": gen["degraded"],
        "model_note": gen["model_note"], "validation": gen["validation"],
        "policy": gen["policy"],
        "suggestions": _suggest(q),
    }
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
