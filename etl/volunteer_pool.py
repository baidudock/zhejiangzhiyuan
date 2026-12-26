"""志愿填报引擎 · 候选池筛选（G-23 #58）。

职责：把「全部招生单元」收缩为「该考生真实可报且值得考虑」的候选池。

为什么不只是 WHERE 条件：
  浙江 1:1 投档，投档即录取。所以「能不能报」和「报了会不会被退」是两件
  完全不同的事，必须分层判定，且每条排除都要留下**可解释的原因码**——
  家长问「为什么这个专业不给我」时必须答得出具体理由，不能只说「不满足条件」。

五道闸门（顺序即成本顺序，先便宜后昂贵）：
  G1 选考科目（位掩码，纯整数运算，最便宜）
  G2 招生章程硬约束（单科成绩 / 语种 / 性别）
  G3 体检受限（按考生条件逐条判定，最昂贵）
  G4 军警专门准入（性别锁 + 岗位体检 + 政治考核/面试要求）
  G5 考生偏好（地域 / 专业方向 / 院校层次 / 学费上限）

重要设计：**排除与降级分开**。
  * exclude —— 考生根本不能报考（选考不符、性别锁）→ 出池
  * warn    —— 能报但存在真实退档风险（体检受限、单科差几分、外语语种/口试不符等章程硬条件）
              → 留在池内，带风险标记，交给编排层决定要不要放
  把 warn 当 exclude 会误杀大量合法志愿；把 exclude 当 warn 会产出废志愿。
"""
from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Iterable, Sequence

try:                                        # 作为包导入：python -m etl.volunteer_pool
    from .volunteer_engine import SUBJECT_BIT, SUBJECT_NAMES, subject_mask_to_bits
    from .physical_fingerprint import physical_profile_id
except ImportError:                         # 直接加 sys.path 后裸导入（tools/ 下的脚本都这样）
    from volunteer_engine import SUBJECT_BIT, SUBJECT_NAMES, subject_mask_to_bits
    from physical_fingerprint import physical_profile_id

# --------------------------------------------------------------------------
# 原因码：一旦发布就不能改名，前端 / 报告都按码表翻译
# --------------------------------------------------------------------------
R_SUBJECT_MISS = "SUBJECT_MISS"            # 选考科目不满足
R_REQ_UNKNOWN = "REQ_UNKNOWN"              # 选考要求缺失，无法判定
R_LANG_MISS = "LANG_MISS"                  # 外语语种限制不满足
R_GENDER_MISS = "GENDER_MISS"              # 性别锁不满足
R_MAJOR_AVOID = "MAJOR_AVOID"              # 命中考生「不考虑的专业」
R_SCHOOL_AVOID = "SCHOOL_AVOID"            # 命中考生「不考虑的院校」
R_LEVEL_AVOID = "LEVEL_AVOID"              # 招生层次不在考生接受范围
R_TUITION_CAP = "TUITION_CAP"              # 学费超出预算
R_NOT_IN_SEGMENT = "NOT_IN_SEGMENT"        # 段位不符（一段考生不看二段单元）
R_SPECIAL_LOCK = "SPECIAL_LOCK"            # 军警专门范围且考生未满足准入
R_NO_LINE = "NO_LINE"                      # 无可用历史投档线（新专业）
R_NO_PLAN = "NO_PLAN"                      # 计划数为 0 或缺失

# 降级（保留在池内，但带风险）
W_PHYSICAL = "PHYSICAL_LIMIT"
W_SINGLE_SUBJECT = "SINGLE_SUBJECT_MARGIN"
# ★ 单科门槛**带分档限定**（「浙江考生…外省考生…」「区内…区外…」）。
#   只提示、**不硬拦** —— 抽取侧认不出作用域时只能降级成校级，
#   但降级后的适用条件不能一起丢掉（否则「艺术类专业≥60」会拦全校）。
W_SINGLE_SUBJECT_UNSURE = "SINGLE_SUBJECT_TIERED"
W_TUITION_UNKNOWN = "TUITION_UNKNOWN"
W_CHARTER_MISSING = "CHARTER_MISSING"
W_NEW_MAJOR = "NEW_MAJOR"
W_PROXY_FORECAST = "PROXY_FORECAST"   # G-23q：本段无历史，预测来自同校同类 peer
W_SMALL_PLAN = "SMALL_PLAN"
W_SPECIAL_EXTRA = "SPECIAL_EXTRA_REQ"

COST_SCHOOL_SHORT = "SOFT"   # 民办/独立学院学费风险由 R_TUITION_CAP 负责，这里只标


@dataclass
class Candidate:
    """一个可报的招生单元。"""
    program_id: str
    school_id: str
    school_name: str
    enroll_name: str
    enroll_level: str | None
    year: int
    batch: str
    plan_count: int | None
    admit_count: int | None
    min_score: float | None
    min_rank: int | None
    tuition: float | None
    lineage_key: str | None
    risk_flags: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class Excluded:
    program_id: str
    school_name: str
    enroll_name: str
    reason: str
    detail: str = ""


@dataclass
class PoolResult:
    candidates: list[Candidate] = field(default_factory=list)
    excluded: list[Excluded] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)
    # 档位校准工件（etl/tier_calibration.TierCalibration）。
    # 由 attach_forecasts 填充；编排层用它把「相对把握度」算成
    # 误差分布的生存函数，而不是拍脑袋的 sigmoid。
    calibration: object = None

    def summary(self) -> str:
        keep = len(self.candidates)
        drop = len(self.excluded)
        lines = [f"候选池：保留 {keep} / 排除 {drop}（合计 {keep + drop}）"]
        for k in sorted(self.stats, key=lambda x: -self.stats[x]):
            lines.append(f"  {k:<22} {self.stats[k]:>6}")
        return "\n".join(lines)


# --------------------------------------------------------------------------
# 考生画像
# --------------------------------------------------------------------------
@dataclass
class Profile:
    year: int
    segment: str = "一段"
    score: float | None = None
    rank_c: int | None = None
    subjects: tuple[str, ...] = ()
    subject_mask: int = 0
    # 体检：只放考生真实条件，缺省即「无已知异常」
    physical: dict = field(default_factory=dict)
    language: str = "英语"
    gender: str | None = None
    # 偏好
    prefer_majors: tuple[str, ...] = ()
    avoid_majors: tuple[str, ...] = ()
    prefer_schools: tuple[str, ...] = ()
    avoid_schools: tuple[str, ...] = ()
    levels: tuple[str, ...] = ("本科",)   # 本科 / 高职（专科） / 本科预科
    tuition_cap: float | None = None
    # 军警
    special_ok: bool = False             # 是否愿意并满足军警报名条件（政审/面试/体测）
    special_gender: str | None = None

    def __post_init__(self) -> None:
        # subject_mask 必须由 subjects 推导，绝不能让调用方手工填。
        # 漏填会让 7 位掩码为 0，进而 combo_index 查不到、subject_ok 全部
        # 判 REQ_UNKNOWN —— 候选池会「看起来正常但全是白名单」，这是最危险的失效姿势。
        #
        # 反过来也要防：科目名不认识时**必须报错**，不能静默跳过。
        # 「历史,政治,地理」里的「政治」若被丢掉，掩码变成 48（合法值是 56），
        # 同样会落进 REQ_UNKNOWN，但真实语义是「选考不符」。
        # 两种错误方向相反（一个误放、一个误杀），却共用同一个原因码 ——
        # 家长看到的解释就成了假话。归一化见 volunteer_engine.normalize_subject。
        if not self.subject_mask:
            if not self.subjects:
                raise ValueError("Profile 缺少选考科目：subjects 不能为空")
            self.subject_mask = subject_mask_to_bits(list(self.subjects))
        if self.rank_c is not None and self.rank_c < 1:
            raise ValueError(f"位次必须 ≥1，收到 {self.rank_c}")

    @classmethod
    def from_row(cls, row: sqlite3.Row | dict) -> "Profile":
        d = dict(row)
        subs = tuple(s for s in (d.get("subjects") or "").split(",") if s.strip())
        return cls(
            year=int(d["year"]),
            segment=d.get("segment") or "一段",
            score=d.get("score"),
            rank_c=d.get("rank_c"),
            subjects=subs,
            subject_mask=subject_mask_to_bits([s.strip() for s in subs]),
            physical=json.loads(d.get("conditions") or "{}")
            if isinstance(d.get("conditions"), str) and (d.get("conditions") or "").startswith("{")
            else {},
            language=d.get("language") or "英语",
            gender=d.get("gender"),
            prefer_majors=tuple(x for x in (d.get("prefer_majors") or "").split(",") if x.strip()),
            avoid_majors=tuple(x for x in (d.get("avoid_majors") or "").split(",") if x.strip()),
            prefer_schools=tuple(x for x in (d.get("prefer_schools") or "").split(",") if x.strip()),
            avoid_schools=tuple(x for x in (d.get("avoid_schools") or "").split(",") if x.strip()),
            levels=tuple(x for x in (d.get("levels") or "本科").split(",") if x.strip()),
            tuition_cap=d.get("tuition_cap"),
            special_ok=bool(d.get("special_ok", 0)),
            special_gender=d.get("special_gender"),
        )


# --------------------------------------------------------------------------
# G1 选考科目
# --------------------------------------------------------------------------
def subject_ok(profile: Profile, eligible_mask: int | None, req_text: str | None) -> tuple[bool, str]:
    """eligible_mask 是 35 位组合掩码，bit i = 第 i 号组合可报。

    考生 3 门选科唯一确定一个 combo_index；查该位即可。
    三种退化：
      * 原文是「不提科目要求」→ 一律可报（mask 常为全 1，也兼容 mask 缺失）
      * mask 缺失但有原文且原文不含「不限」→ 无法判定，判 REQ_UNKNOWN
      * 考生选科不是合法 35 组合之一 → REQ_UNKNOWN（应先校验画像输入）
    """
    txt = (req_text or "").strip()
    if not txt or "不提科目要求" in txt or "不限" in txt:
        return True, ""
    if eligible_mask is None or eligible_mask <= 0:
        return False, R_REQ_UNKNOWN
    ci = _combo_index_of_mask(profile.subject_mask)
    if ci is None:
        return False, R_REQ_UNKNOWN
    if (eligible_mask >> ci) & 1:
        return True, ""
    return False, f"{R_SUBJECT_MISS}:{txt}"


_COMBO_CACHE: dict[int, int] | None = None


def _combo_index_of_mask(mask7: int) -> int | None:
    """7 位选科掩码 -> combo_index。与 ref_subject_combo 的 35 行一一对应。

    ★ 缓存必须**先建好再一次性赋值**（2026-12-10 修，踩坑 #80）。

    旧写法是 `_COMBO_CACHE = {}` 之后逐条 `_COMBO_CACHE[m] = ci`。
    单线程下没问题，但 Web 端把生成请求丢进线程池之后就有了真并发：
    线程 A 刚把空字典挂上、还没填完，线程 B 进来看到「不是 None」
    就直接 `.get()` —— 拿到 None，`subject_gate()` 于是返回
    `R_REQ_UNKNOWN`，该招生单元被当成「选考要求无法判定」踢出候选池。
    结果是**同一个考生、同样的条件，两次生成的方案不一样**，
    而且少掉的那几个单元没有任何报错，属于最难查的一类静默少算。

    现在改成局部变量建完再整体赋值：两个线程可能各建一份，但内容相同，
    谁最后赋值都一样；读到的永远是完整字典。
    """
    global _COMBO_CACHE
    cache = _COMBO_CACHE
    if cache is None:
        cache = {m: ci for ci, m in sorted(_ALL_COMBOS, key=lambda x: x[0])}
        _COMBO_CACHE = cache
    return cache.get(mask7)


# 由 ref_subject_combo 生成（见 _load_combos）；先给一份内置兜底，
# 避免工具在没连库时崩掉。
_ALL_COMBOS: list[tuple[int, int]] = []


def _physical_profile_id(profile: Profile) -> str:
    """把 Profile 映射到 cached_physical_gate 里的 profile_id。

    实现**委托给共享模块** etl/physical_fingerprint.py —— 引擎侧与判定器侧
    必须算出同一个字符串，否则体检判定永远查不到缓存，
    会静默退回关键词粗判（36 个误报 vs 结构化判定的 14 个真命中）。

    这里曾经自己实现一份，于是漂移过一次（踩坑 #35）。
    同理，int 1 与 float 1.0 必须归一成同一个字符串，
    否则同一份体检条件会分裂成两个缓存分区，其中一个永远是空的。
    """
    return physical_profile_id(profile.physical or {})


def load_combos(con: sqlite3.Connection) -> None:
    global _ALL_COMBOS, _COMBO_CACHE
    _ALL_COMBOS = [(int(ci), int(m)) for ci, m in
                   con.execute("SELECT combo_index, mask7 FROM ref_subject_combo WHERE is_valid=1")]
    _COMBO_CACHE = None


# --------------------------------------------------------------------------
# G2 章程约束
# --------------------------------------------------------------------------
_RULE_RE = re.compile(r"(?P<scope>[^:;]*):(?P<subject>[^>]+)>=?(?P<value>\d+)")


def single_subject_warn(profile: Profile, subject_min: str | None,
                        program_subject_min: str | None = None,
                        seg_text: str | None = None) -> list[str]:
    """单科门槛闸门。`subject_min` 形如 `all:外语>=115; 涉外警务:外语>=115`。

    ★★ 2026-12-08 修复（Task #89）：**作用域必须真正生效**。

    旧实现的三处缺陷：
      ① 抽取侧把整段列表塞进 scope（`6.英语、翻译`、`（四）"高本贯通"`）；
      ② 视图侧 `v_charter_gate.subject_min` 不过滤 scope，**所有**作用域的
         条款都被拼进校级字段；
      ③ 本函数解析出了 `m.group("scope")` 却**从没用过** —— 只比分数。
         实测「scope 前 4 字能在专业名里对上」的比例只有 46/2000。

    失效姿势是**误杀**：`SINGLE_SUBJECT_MARGIN` 在 `volunteer_plan.HARD_RISK`
    里（硬拦截），「英语专业英语≥110」被当成全校门槛后，
    该校**所有**专业的考生都被拦掉。

    现在的口径：
      · `subject_min`        —— 校级，只含 scope='all'（视图已过滤）
      · `program_subject_min`—— 专业级，只在该单元上生效
      · 两者是**并集**，不是覆盖：校级门槛对全校生效（含该专业），
        专业级门槛只对这一个专业生效。两条都要判。
        ★ 不能「专业级优先就丢掉校级」—— 校级那條对该专业同样有效。
      · 「英语」与「外语」**互认**（浙江考生只报一科外语）。
      · 未提供该科分数时不假警报（只留空）。

    ★★ 分档条件（2026-12-08 二次修复）：`seg_text` 是该校章程里
    单科门槛条款的原句。**凡原句带分档限定**（`浙江考生…外省考生…`、
    `区内…区外…`、`普通类…单列类…`）的一律**不产生硬拦截**，
    只留 `W_SINGLE_SUBJECT_UNSURE` 提示。

    失效姿势（实测）：温州大学「艺术类和体育类专业，浙江省考生要求
    外语单科成绩不低于60分，外省考生要求…不低于50分」——两个分数都是
    **艺术/体育专业**的，被提升成校级后，一名外语 55 分的考生
    **报温州大学的数学专业**也会被硬拦。抽取侧认不出
    「艺术类和体育类专业」这个作用域（`core_program.base_name` 是
    「视觉传达设计」这类具体名，没有「艺术类」前缀），于是只能降级成校级 ——
    降级可以，但**降级后的适用条件必须一起降级**，不能把
    「艺术/体育专业 + 浙江考生」两个条件都丢掉、只剩「≥60」。
    """
    scores = _norm_subject_scores(profile.physical.get("subject_scores") or {})
    if not scores:
        return []
    warns: list[str] = []
    seen: set[tuple[str, int]] = set()
    unsure: list[str] = []
    for blob in (subject_min, program_subject_min):
        if not blob:
            continue
        for m in _RULE_RE.finditer(blob):
            scope = (m.group("scope") or "").strip()
            # ★ 作用域过滤：`all` / `全校` / `所有专业` 才通吃；
            #   其它（专业名/群组词）已经在视图侧按专业匹配过了，
            #   走到这里说明**这个单元确实命中**，不再二次过滤。
            #   （视图侧 `v_program_scoped_gate` 只输出命中该 program_id 的行。）
            if scope in ("", "all", "全校", "所有专业", "各专业"):
                pass
            subj = normalize_subject(m.group("subject").strip()) or m.group("subject").strip()
            val = int(m.group("value"))
            have = scores.get(subj)
            if have is None:
                continue
            if have < val:
                key = (subj, val)
                if key in seen:
                    continue
                seen.add(key)
                if seg_text and _is_conditional(seg_text, subj, val):
                    unsure.append(f"{W_SINGLE_SUBJECT_UNSURE}:{subj}{int(have)}<{val}")
                else:
                    warns.append(f"{W_SINGLE_SUBJECT}:{subj}{int(have)}<{val}")
    return warns + unsure


# 分档限定词。**必须**成对出现才算分档 —— 单独一个「浙江省考生」
# 也可能是「浙江省考生一律 ≥60」，那是真校级门槛。
_TIER_ZH = re.compile(r"(?:浙江|本省|我省)(?:省)?(?:籍)?考生")
_TIER_OUT = re.compile(r"(?:外省|区外|其他省|其它省|非浙江)(?:籍)?考生")
_TIER_IN = re.compile(r"(?:区内|区內)")
_TIER_PLAN_A = re.compile(r"(?:普通类|汉语言|民考汉)")
_TIER_PLAN_B = re.compile(r"(?:单列类|双语类|民语言|民考民|南疆单列|援疆)")


def _is_conditional(seg_text: str, subj: str, val: int) -> bool:
    """原句里这个门槛是否**只对某一档考生**生效。

    判据：门槛数字附近（±60 字）同时出现**两个互斥的考生档位词**。
    只出现一个不算 —— 「浙江省考生外语不低于60分」是真·校级门槛。

    ★ 只认**成对**出现，是为了避免把
      「我校对浙江考生外语单科成绩不低于60分」误判成分档。
    """
    t = re.sub(r"\s+", "", seg_text)
    hits = [m.start() for m in re.finditer(rf"(?<!\d){val}(?!\d)", t)]
    if not hits:
        return False
    for p in hits:
        win = t[max(0, p - 60):p + 60]
        pairs = (
            (bool(_TIER_ZH.search(win)), bool(_TIER_OUT.search(win))),
            (bool(_TIER_IN.search(win)), bool(_TIER_ZH.search(win) or _TIER_OUT.search(win))),
            (bool(_TIER_PLAN_A.search(win)), bool(_TIER_PLAN_B.search(win))),
        )
        if any(a and b for a, b in pairs):
            return True
    return False


def normalize_subject(subject: str | None) -> str | None:
    """把科目名归一成闸门侧可比的 key。

    ★ 「英语」和「外语」必须**互认**：章程写「英语单科成绩不低于95分」，
      考生报的是「外语」科目分；章程写「外语单科不低于100分」，
      考生报的是英语分。浙江考生只报一科外语（含日/俄/法等语种）。
    """
    if not subject:
        return None
    s = subject.strip()
    if s in ("英语", "外语"):
        return "外语"
    return s


def _norm_subject_scores(raw: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    for k, v in (raw or {}).items():
        try:
            out[normalize_subject(k) or k] = float(v)
        except (TypeError, ValueError):
            continue
    return out


def language_ok(profile: Profile, language_limit: str | None, language_free: str | None,
                program_limit: str | None = None) -> tuple[bool, str]:
    """语种闸门。

    ★★ 优先级：**专业级 restrict > 校级 free**（2026-12-08 修复）。

    为什么不能「free 一票通过」：
      「英语专业只招收英语考生，其它专业不限考生语种」——
      这条章程同时产生
        · 专业级 restrict：英语专业 → 英语
        · 校级 free：其它专业 → 不限
      若 free 优先，英语专业会被放行 → **漏报**（考生能报一个必退档的专业）。
      反过来若 restrict 优先而作用域判错，代价是**误杀**。
      所以取舍是：**作用域判定必须在抽取侧做对**
      （判不出作用域 → 不落硬约束），闸门侧只负责「谁更具体谁生效」。

    `program_limit` 来自 v_program_scoped_gate（专业级）；`language_limit` 是
    v_program_gate_all 里已经 COALESCE 过的**有效**限制值。
    """
    if program_limit:
        # 专业级限制**优先**：校级 free 不能取消它。
        limit = program_limit
    else:
        if language_free:
            return True, ""
        limit = language_limit
    if not limit:
        return True, ""
    allowed = [x.strip() for x in re.split(r"[,，、/;；]", limit) if x.strip()]
    if not allowed:
        return True, ""
    if any(a in profile.language or profile.language in a for a in allowed):
        return True, ""
    return False, f"{R_LANG_MISS}:{limit}"


def gender_ok(profile: Profile, gender_limit: str | None, gender_free: str | None,
              gender_lock: str | None = None,
              program_lock: str | None = None,
              enroll_name: str | None = None) -> tuple[bool, str]:
    """性别闸门。

    ★ 优先级：**招生计划名称明确标记 (限女)/(限男) > 专业级锁 > 校级 free > 校级限**。
      2026-12-26 修复：中华女子学院章程「播音与主持艺术专业男女兼招……其余各专业
      只招收女生」同时抽出 `gender_limit='女生'` 与 `gender_free='不限'` 两条
      scope='all' 记录，而 `gender_free` 是非空字符串 `'不限'`，原代码 `if gender_free:`
      直接 return True，导致 11 个名称明确带 `(限女)` 的专业全部漏给男生。
      浙江省正式招生计划在 `enroll_name` 括号里标注的 `(限女)`/`(限男)` 是该招生单元
      最权威、最具体的性别约束，优先于校级 `gender_free`。

    ★ `program_lock`（章程专业级）与 `gender_lock`（军警专门准入）都是硬锁。
      两者若**冲突**（一个要男一个要女），说明数据有问题 ——
      此时**不锁**（宁可不拦，也不误杀），并让上层看到冲突。
    """
    m_name = re.search(r"[（(]\s*限\s*(女|男)\s*[）)]", enroll_name or "")
    if m_name:
        lock = m_name.group(1)
        g = (profile.special_gender or profile.gender or "").strip()
        if not g:
            return False, f"{R_GENDER_MISS}:未知考生性别"
        if g in lock:
            return True, ""
        return False, f"{R_GENDER_MISS}:限{lock}"
    hard = [x for x in (program_lock, gender_lock) if x]
    if hard:
        if len(set(hard)) > 1:
            # 硬锁互相矛盾 → 无法同时满足，不做锁定（避免误杀）
            return True, ""
        lock = hard[0]
    else:
        if gender_free:
            return True, ""
        lock = gender_limit
    if not lock:
        return True, ""
    if lock == "男女":
        return True, ""          # 条款本身是比例表述，不做硬锁
    g = (profile.special_gender or profile.gender or "").strip()
    if not g:
        return False, f"{R_GENDER_MISS}:未知考生性别"
    if g in lock:
        return True, ""
    return False, f"{R_GENDER_MISS}:限{lock}"


# --------------------------------------------------------------------------
# G3 体检
# --------------------------------------------------------------------------
def physical_flags(profile: Profile, physical_limit: str | None,
                   physical_ref: str | None, physical_advice: str | None,
                   gate_decision: str | None = None,
                   gate_condition: str | None = None) -> list[str]:
    """体检只降级不排除 —— 教学〔2003〕3号第三部分原文明确「学校不得以此为依据
    拒绝录取」，做成 block 会大面积误杀（踩坑 #5 / #13）。

    真正的排除只能来自：考生已知条件与「不宜就读」条款的直接冲突，
    且即便冲突也只 warn，由编排层决定是否舍弃。

    优先用**结构化判定**（cached_physical_gate，由 tools/physical_gate.py 生成）。
    它做的是专业级匹配：条款写「色弱不予录取医学类、药学类」，判定器会
    判断「临床医学」是否真在受限清单里。
    早先只用关键词粗判（条款里出现「色盲/色弱/色觉」就打标记），
    结果色弱考生 80 个志愿里 36 个被标，连金融学、英语、汉语国际教育
    这些完全不受限的专业也被牵连 —— 噪音大到不可用。
    实测结构化判定只标 14 个，全是真受限的专业。

    没有结构化结论时回退到关键词粗判，并加「粗判」后缀标明精度，
    避免家长把粗判当成精确结论。
    """
    flags: list[str] = []
    cond = profile.physical or {}
    if not cond:
        return flags

    # --- 结构化判定优先 ---
    # gate_decision 是 None 表示该单元**没有**判定记录（不是 pass）。
    # 只有在判定系统完全没覆盖这个单元时，才允许回退到关键词粗判。
    # 判定器覆盖 2026 全部单元后，粗判就再也不会触发。
    if gate_decision is not None:
        if gate_decision in ("block", "warn"):
            label = gate_condition or "体检受限"
            flags.append(f"{W_PHYSICAL}:{label}")
        return flags

    # 色盲 / 色弱
    if cond.get("color_blind") or cond.get("color_weak"):
        blob = f"{physical_limit or ''}{physical_ref or ''}{physical_advice or ''}"
        if "色盲" in blob or "色弱" in blob or "色觉" in blob:
            flags.append(f"{W_PHYSICAL}:色觉异常(粗判)")
    # 视力
    for key, label in (("myopia_degree", "近视度数"), ("vision_na_l", "裸眼视力"),
                       ("vision_na_r", "裸眼视力"), ("vision_corr", "矫正视力")):
        v = cond.get(key)
        if v is None:
            continue
        blob = f"{physical_limit or ''}{physical_advice or ''}"
        if "视力" in blob or "矫正" in blob or "裸眼" in blob:
            flags.append(f"{W_PHYSICAL}:{label}{v}(粗判)")
            break
    # 身高体重
    for key, label in (("height", "身高"), ("weight", "体重"), ("bmi", "BMI")):
        if cond.get(key) is not None and re.search(r"身高|体重|BMI", f"{physical_limit or ''}{physical_advice or ''}"):
            flags.append(f"{W_PHYSICAL}:{label}{cond[key]}(粗判)")
            break
    # 乙肝 / 传染病
    for key, label in (("hbsag", "乙肝表面抗原"), ("infectious", "传染性疾病")):
        if cond.get(key) and re.search(r"肝炎|乙肝|传染病", f"{physical_limit or ''}{physical_advice or ''}"):
            flags.append(f"{W_PHYSICAL}:{label}(粗判)")
    return flags


# --------------------------------------------------------------------------
# G4 军警专门准入
# --------------------------------------------------------------------------
def special_ok(profile: Profile, special_type: str | None,
               gender_lock: str | None, post_scopes: str | None) -> tuple[bool, list[str]]:
    """军警单元：考生没主动选择「愿意军警 + 满足政审体测」时一律排除。

    理由：军事/公安院校需政审、面试、体测、军检，是**前置资格**而不是可选项。
    把它放进 80 志愿池会让普通考生看到一个永远录不上的志愿，浪费槽位。
    """
    if not special_type:
        return True, []
    if not profile.special_ok:
        return False, [f"{R_SPECIAL_LOCK}:{special_type}需政审体测"]
    if gender_lock:
        g = (profile.special_gender or profile.gender or "").strip()
        if g and g not in gender_lock:
            return False, [f"{R_GENDER_MISS}:军警限{gender_lock}"]
        if not g:
            return False, [f"{R_GENDER_MISS}:军警性别未知"]
    flags = []
    if post_scopes:
        flags.append(f"{W_SPECIAL_EXTRA}:{post_scopes}")
    return True, flags


# --------------------------------------------------------------------------
# G5 偏好
# --------------------------------------------------------------------------
def _to_float(v) -> float | None:
    """把 int/float 转成 float；**不再接受章程原文串**。

    ★ 2026-12-08 修复（Task #85）：旧实现会对 `v_charter_gate.tuition`
      这类 GROUP_CONCAT 串取所有数字的最小值。但串里混着奖学金、住宿费、
      暖气费 —— 实测 186 个校年与清洗后的 `school_fee_range.tuition_lo`
      不一致，最离谱的承德护理取 500 元（住宿费）而真学费 18,000 元。
      现在闸门侧只读数值：
        · 专业级 `core_program.tuition`
        · 校级 `school_fee_range.tuition_lo`（G-05 逐金额清洗后的结果）
      章程原文串只作展示，绝不参与比较。
    """
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    # 兼容 sqlite 返回的数字字符串；含「元/年」的原始串直接放弃。
    t = str(v).strip().replace(",", "")
    if re.fullmatch(r"\d+(?:\.\d+)?", t):
        return float(t)
    return None


def _hit(name: str, pats: Iterable[str]) -> bool:
    return any(p and p in (name or "") for p in pats)


def norm_school(name: str | None) -> str:
    """校名归一，用于**排除名单的精确比对**。

    只做不影响身份的处理：去空白、全角括号转半角、去掉结尾的「(…教学点)」
    这类**办学点后缀**——它们不是另一所学校，只是同一所学校的不同办学地点。
    """
    s = (name or "").strip()
    s = s.replace("（", "(").replace("）", ")")
    s = re.sub(r"\s+", "", s)
    s = re.sub(r"\((?:[^()]*教学点|[^()]*办学点)\)$", "", s)
    return s


def school_matches(school_name: str | None, pats: Iterable[str]) -> bool:
    """校名归一后**整名相等**判定（排除与偏好共用同一口径）。"""
    target = norm_school(school_name)
    return any(p and norm_school(p) == target for p in pats)


def school_avoided(school_name: str | None, pats: Iterable[str]) -> bool:
    """排除院校必须**整名相等**，不能用子串。

    ★ 子串匹配的失效姿势（2026-12-10 实测）：
      `avoid_schools=["浙江工业大学"]` 会把「浙江工业大学之江学院」
      ——一所独立学院、录取位次低几万——一起排除掉。
      家长想避开主校区，却静默失去了一个本来能上的学校，
      而且池子里少的那 2 所院校在任何界面上都看不出来。
    归一后再比整名，独立学院与主校区就是两个不同的名字，不会被连带。
    """
    return school_matches(school_name, pats)


def preference_check(profile: Profile, school_name: str, enroll_name: str,
                     enroll_level: str | None, tuition: float | None) -> tuple[bool, str, list[str]]:
    # 专业名保留子串语义：「临床医学」应当能命中「临床医学(5+3一体化)」，
    # 专业名的括号里是学制/方向，不是另一个专业。
    if _hit(enroll_name, profile.avoid_majors):
        return False, f"{R_MAJOR_AVOID}:{enroll_name}", []
    if school_avoided(school_name, profile.avoid_schools):
        return False, f"{R_SCHOOL_AVOID}:{school_name}", []
    if profile.levels and enroll_level:
        lv = enroll_level.strip()
        if not any(x in lv or lv in x for x in profile.levels):
            return False, f"{R_LEVEL_AVOID}:{lv}", []
    warns: list[str] = []
    if profile.tuition_cap and tuition:
        if tuition > profile.tuition_cap:
            return False, f"{R_TUITION_CAP}:{int(tuition)}>{int(profile.tuition_cap)}", []
    elif profile.tuition_cap and not tuition:
        warns.append(W_TUITION_UNKNOWN)
    # ★ 不再产出 PREFER_MISS（2026-12-10）：
    #   它曾经是「偏好未命中」的唯一痕迹，但全库没有任何消费者 ——
    #   只写不读，等于把「偏好完全无效」包装成「已记录」。
    #   现在偏好由 volunteer_plan._prefer_partition() 真正参与挑选，
    #   警告反而会把 80 个槽位刷满噪声，故删除。
    return True, "", warns


# --------------------------------------------------------------------------
# 主入口
# --------------------------------------------------------------------------
def build_pool(con: sqlite3.Connection, profile: Profile,
               batch: str | None = None, limit: int | None = None,
               program_ids: Sequence[str] | None = None) -> PoolResult:
    """从 `v_program_gate_all` 拉全量单元，逐条过五道闸门。

    `batch` 缺省取 profile.segment 同名的批（一段 / 二段）。

    `program_ids` 只评估指定的招生单元（对比页用）。
    闸门判定是**逐单元独立**的 —— 一个单元是否被选考/语种/性别/军警/偏好
    挡住，只取决于它自己和 profile，与池子里其他单元无关，
    所以「只算这几十个」和「算全量再挑出这几十个」结果完全一致。
    加这个参数不是为了省时间而牺牲正确性。
    """
    load_combos(con)
    batch = batch or profile.segment
    sql = """
        SELECT v_program_gate_all.program_id, v_program_gate_all.school_id, v_program_gate_all.school_name, v_program_gate_all.enroll_name, v_program_gate_all.enroll_level,
               v_program_gate_all.year, v_program_gate_all.duration, v_program_gate_all.tuition, v_program_gate_all.campus, v_program_gate_all.plan_total, v_program_gate_all.subject_req_id,
               v_program_gate_all.lineage_key, v_program_gate_all.variant_tag, v_program_gate_all.batch, v_program_gate_all.min_score, v_program_gate_all.min_rank, v_program_gate_all.avg_score,
               v_program_gate_all.plan_count, v_program_gate_all.admit_count,
               v_program_gate_all.charter_year, v_program_gate_all.charter_match, v_program_gate_all.subject_min,
               v_program_gate_all.program_subject_min, v_program_gate_all.subject_min_text,
               v_program_gate_all.program_subject_text, v_program_gate_all.language_limit,
               v_program_gate_all.program_language_limit, v_program_gate_all.language_free, v_program_gate_all.gender_limit,
               v_program_gate_all.program_gender_lock, v_program_gate_all.gender_free, v_program_gate_all.physical_limit,
               v_program_gate_all.physical_ref, v_program_gate_all.physical_advice, v_program_gate_all.school_tuition,
               v_program_gate_all.school_tuition_lo, v_program_gate_all.school_tuition_hi,
               v_program_gate_all.school_campus,
               v_program_gate_all.req_text, v_program_gate_all.req_type, v_program_gate_all.req_mode, v_program_gate_all.req_subjects, v_program_gate_all.eligible_mask,
               v_program_gate_all.eligible_count, v_program_gate_all.special_type, v_program_gate_all.special_scope, v_program_gate_all.gender_lock, v_program_gate_all.post_scopes,
               pg.decision AS gate_decision, pg.condition_cn AS gate_condition
          FROM v_program_gate_all
          LEFT JOIN cached_physical_gate pg
                 ON pg.program_id = v_program_gate_all.program_id
                AND pg.profile_id = ?
         WHERE v_program_gate_all.year = ? AND v_program_gate_all.batch = ?
    """
    # 体检判定的缓存按 profile_id 索引；没有该画像的缓存时全部为 NULL，
    # 此时体检走关键词粗判（并标注「粗判」）。
    params: list = [_physical_profile_id(profile), profile.year, batch]
    if program_ids:
        pids = [p for p in program_ids if p]
        if not pids:
            return PoolResult(stats={"KEEP": 0})
        sql += " AND v_program_gate_all.program_id IN (%s)" % ",".join("?" * len(pids))
        params.extend(pids)
    if limit:
        sql += " LIMIT ?"
        params.append(limit)

    res = PoolResult()
    inc = lambda k: res.stats.__setitem__(k, res.stats.get(k, 0) + 1)

    # 连接可能是外部传进来的，不能假设它设了 row_factory；也不改它的全局状态。
    old_factory = con.row_factory
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(sql, params).fetchall()
    finally:
        con.row_factory = old_factory

    for r in rows:
        d = dict(r)
        pid = d["program_id"]
        sname = d["school_name"] or ""
        ename = d["enroll_name"] or ""

        def drop(reason: str):
            res.excluded.append(Excluded(pid, sname, ename, reason, ""))
            inc(reason.split(":")[0])

        # --- 计划数为 0 / 缺失：不占志愿位（踩坑 #30）
        if not d["plan_count"]:
            drop(f"{R_NO_PLAN}")
            continue

        # --- G1 选考
        ok, why = subject_ok(profile, d["eligible_mask"], d["req_text"])
        if not ok:
            drop(f"{why}" if not why.startswith(R_SUBJECT_MISS) else f"{R_SUBJECT_MISS}:{d['req_text'] or '未知'}")
            continue

        # --- G2 章程
        # ★ 专业级限制**优先于**校级 free：
        #   「英语专业只招英语考生，其它专业不限语种」这类章程同时产生
        #   校级 free 与专业级 restrict，若 free 优先 → 漏报（能报必退档的专业）。
        ok, why = language_ok(profile, d["language_limit"], d["language_free"],
                               d.get("program_language_limit"))
        if not ok:
            drop(why)
            continue
        ok, why = gender_ok(profile, d["gender_limit"], d["gender_free"], d["gender_lock"],
                             d.get("program_gender_lock"), d.get("enroll_name"))
        if not ok:
            drop(why)
            continue

        # --- G4 军警（放在偏好之前：这是资格问题，不是偏好问题）
        ok, sflags = special_ok(profile, d["special_type"], d["gender_lock"], d["post_scopes"])
        if not ok:
            drop(f"{R_SPECIAL_LOCK}:{d['special_type']}")
            continue

        # --- G5 偏好
        # ★ 闸门口径：专业级学费 > 校级**清洗后**区间下沿。
        #   `school_tuition`（章程原文串）只作展示，绝不参与比较 ——
        #   里面混着奖助/住宿费，实测 186 校年取错（承德护理 500 vs 18,000）。
        #   没有清洗值时宁可给「学费未知」提示，也不拿脏串硬算。
        raw_tuition = d["tuition"] if d["tuition"] not in (None, "") else d.get("school_tuition_lo")
        tuition = _to_float(raw_tuition)
        ok, why, pflags = preference_check(profile, sname, ename, d["enroll_level"], tuition)
        if not ok:
            drop(why)
            continue

        # --- G3 体检（只降级）
        flags: list[str] = list(sflags) + list(pflags)
        flags += physical_flags(profile, d["physical_limit"], d["physical_ref"],
                                d["physical_advice"],
                                d.get("gate_decision"), d.get("gate_condition"))
        flags += single_subject_warn(
            profile, d["subject_min"], d["program_subject_min"],
            seg_text=" ".join(x for x in (d.get("subject_min_text"),
                                          d.get("program_subject_text")) if x) or None)
        if d["charter_year"] is None:
            flags.append(W_CHARTER_MISSING)
        if d["min_rank"] is None:
            flags.append(W_NO_LINE)
        pc = d["plan_count"] or 0
        if 0 < pc <= 2:
            flags.append(f"{W_SMALL_PLAN}:{pc}")

        res.candidates.append(Candidate(
            program_id=pid, school_id=d["school_id"], school_name=sname,
            enroll_name=ename, enroll_level=d["enroll_level"], year=d["year"],
            batch=d["batch"], plan_count=d["plan_count"], admit_count=d["admit_count"],
            min_score=d["min_score"], min_rank=d["min_rank"],
            # ★ 只落**专业级**学费。`tuition`（上面那个变量）可能是章程校级串
            #   解析出来的第一个数字，里面混着奖学金/住宿费（实测 960 个槽位里
            #   48 个 <2000 元），写进槽位就会被导出成「专业学费 500 元」。
            #   校级区间走 school_fee_range，导出时单独一列并标「校级」。
            tuition=_to_float(d["tuition"]),
            lineage_key=d["lineage_key"], risk_flags=flags,
        ))

    inc("KEEP")
    return res


def attach_forecasts(con: sqlite3.Connection, pool: PoolResult,
                     target_year: int, batch: str = "一段") -> None:
    """把 `vol_rank_forecast` 的预测结果贴回候选（就地补齐 lineage 维度的预测）。

    ★ 必须带 batch 查询。一段 / 二段是两次独立投档，同一 lineage 在两段的
    预测位次量级不同（2026 一段 ≤184,813，二段 29,161–292,551）。只按
    target_year+lineage_key 查会让二段单元拿到一段的预测 —— 实测二段方案
    （考生位次 20 万）80 个槽位全是 11–12 万的预测，保档塌缩到 1 个。

    没有预测的单元（新专业 / 首次招生 / 本段无历史）标 W_NEW_MAJOR，
    不排除 —— 新专业往往有捡漏机会，只是风险高，应由编排层给低权重。
    G-23q 起，本段无历史的单元可能有 `method='proxy_*'` 的同校同类代理预测：
    它照常贴 PRED 进入编排，但额外标 W_PROXY_FORECAST，不冒充自身历史。

    实现上一次查完整个批次再在内存里查表，不要按 lineage 逐个 SELECT：
    一段候选池 1.6 万个单元，逐个查是 1.6 万次往返。
    """
    if not pool.candidates:
        return
    keys = {c.lineage_key for c in pool.candidates if c.lineage_key}
    fc: dict[str, tuple] = {}
    for lk, pr, lo, hi, method in con.execute(
            "SELECT lineage_key, pred_rank, band_lo, band_hi, method "
            "FROM vol_rank_forecast WHERE target_year=? AND batch=?",
            (target_year, batch)):
        if lk in keys:
            fc[lk] = (pr, lo, hi, method or "")

    # ★ 档位校准工件（2026-12-23）
    #   档位边界不再取 band_lo/band_hi（那是「预测区间」），改取按历史
    #   预测误差分布校准出来的边界（q_safe / q_steady）。
    #   两者随 PRED 一起贴到候选上，编排层据此分档、算把握度。
    cal = None
    try:
        from .tier_calibration import load_calibration
    except ImportError:
        from tier_calibration import load_calibration
    cal = load_calibration(con, target_year, batch)
    pool.calibration = cal
    q_safe = getattr(cal, "q_safe", 0.0) or 0.0
    q_steady = getattr(cal, "q_steady", 0.0) or 0.0

    for c in pool.candidates:
        hit = fc.get(c.lineage_key) if c.lineage_key else None
        if hit:
            c.notes.append(f"PRED:{hit[0]:.0f}|{hit[1]:.0f}|{hit[2]:.0f}"
                           f"|{q_safe:.6f}|{q_steady:.6f}")
            # G-23q：代理预测可以进方案，但绝不能伪装成「这个专业自己有历史」。
            # 标记不进 HARD_RISK，只是让家长/导出看得见口径；末位安全网照常可用。
            if str(hit[3]).startswith("proxy_") and W_PROXY_FORECAST not in c.risk_flags:
                c.risk_flags.append(W_PROXY_FORECAST)
                c.notes.append(f"PROXY:{hit[3]}")
        elif W_NEW_MAJOR not in c.risk_flags:
            c.risk_flags.append(W_NEW_MAJOR)


# --------------------------------------------------------------------------
# 自检
# --------------------------------------------------------------------------
def _selftest(db: str = "data/gaokao.db") -> None:
    con = sqlite3.connect(db)
    p = Profile(year=2026, segment="一段", score=620, rank_c=32000,
                subjects=("物理", "化学", "生物"), levels=("本科",))
    res = build_pool(con, p)
    print(res.summary())
    attach_forecasts(con, res, 2026, p.segment)
    pred = sum(1 for c in res.candidates if any(n.startswith("PRED:") for n in c.notes))
    print(f"有预测的候选: {pred}")
    risky = sum(1 for c in res.candidates if c.risk_flags)
    print(f"带风险标记的候选: {risky}")
    print("\n样例（前 5 条）:")
    for c in res.candidates[:5]:
        print(f"  {c.school_name[:14]:<16}{c.enroll_name[:20]:<22}"
              f"plan={c.plan_count} rank={c.min_rank} flags={c.risk_flags}")


if __name__ == "__main__":
    _selftest()
