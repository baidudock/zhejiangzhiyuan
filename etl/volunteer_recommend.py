# -*- coding: utf-8 -*-
"""AI 辅助推荐：按「个人喜好（兴趣专业优先级）+ 学校档次 + 专业前景」给 80 志愿排序。

设计边界（先读再改）
--------------------
* 不修改 `etl/volunteer_plan.py` 默认 80 志愿引擎的任何行为。本模块是**推荐视图**：
  复用 `build_pool`（选考/章程/体检/军警/偏好五道闸门）与 `vol_rank_forecast`
  的同一套预测，只额外加两件引擎目前没有的东西：
    1. 地域（省/市）与「兴趣专业族」的硬约束 —— 家长说「不想离家太远、只想学
       计算机/人工智能/临床医学」时，不能拿 80 个槽位去铺外语、法学、能源；
    2. 档内显式多因子排序 —— 兴趣优先级 > 学校档次 > 专业前景，分数与依据全部
       随行返回，可解释、可复算。
* 档位仍由 `tier_of` 判定（预测带宽与考生位次比较），**不重算**；相对把握度仍用
  `_prob_of`（口径与落库方案一致）。对外文案是「相对把握度」，不写「录取概率」。
* 投档顺序必须保持「冲 → 稳 → 保」梯度：档内按综合分排，但保档最后 `TAIL_SAFE`
  个槽位强制留给预测位次最高（最稳）且无硬风险的单元，综合分再高也不能把
  安全垫挤掉。
* 「专业前景」只使用有出处的字段：教育部第四轮学科评估（`ref_discipline_eval`）、
  一流本科专业建设点（`ref_first_class_major`，仅 142 校已入库，未收录记 0 分并
  不代表没有）、临床医学长学制（5+3 一体化 / 八年制）。软科等第三方排名
  `ref_school_reputation` 的 note 写明「不参与任何排序」，本模块**不**把它计入分数。
"""
from __future__ import annotations

import bisect
import re
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

try:
    from . import city_province
    from .volunteer_pool import Profile, attach_forecasts, build_pool
    from .volunteer_plan import (CHASE_FLOOR, DEFAULT_QUOTA, HARD_RISK, MAX_PER_SCHOOL,
                                 MAX_SAFE_RATIO, _prob_of, _to_forecast)
    from .volunteer_engine import Forecast, tier_of
except ImportError:  # 直接 python etl/volunteer_recommend.py 时
    import city_province
    from volunteer_pool import Profile, attach_forecasts, build_pool
    from volunteer_plan import (CHASE_FLOOR, DEFAULT_QUOTA, HARD_RISK, MAX_PER_SCHOOL,
                                MAX_SAFE_RATIO, _prob_of, _to_forecast)
    from volunteer_engine import Forecast, tier_of

YEAR = 2026
BATCH = "一段"
TIERS = ("冲", "稳", "保")
TAIL_SAFE = 8            # 保档末位强制安全垫槽位数
# 「往年实际位次」的年份（相对 YEAR）：目标年 2026 → 2025 / 2024 / 2023。
# 之前这里是 (2024, 2023)，并且 rank25 取了候选池 c.min_rank（= 目标年自己的实际值），
# 等于拿 2026 年结果当 2025 年历史（预测看起来「全中」，实为数据泄漏）。
PREV_YEARS = (2025, 2024, 2023)
PROXY_BAND = 0.15        # 代理预测校正：无往年血缘的单元改用最近一年实际位次 ±15%
SAFE_PER_FAMILY = 2      # 保档每个兴趣族留给「该族最稳单元」的名额

# ---------------------------------------------------------------------------
# 2026-12-26 新增：比例预设 / 准入红线 / 系数触发修补 / S0–S3 补充稳保包
# ---------------------------------------------------------------------------
# 预设全部合计 80；默认仍为 8/34/38（100 画像模拟四项指标整体最优，尤其前 16/32 命中）。
QUOTA_PRESETS: tuple[dict[str, Any], ...] = (
    {"key": "steady", "label": "稳为主 8:34:38（默认）", "ratio": "1:4.25:4.75",
     "quota": {"冲": 8, "稳": 34, "保": 38},
     "desc": "前 32/48 命中与低浪费兼顾，建议配合补充稳保采纳使用"},
    {"key": "ratio_2_5_3", "label": "冲稳保 2:5:3（16:40:24）", "ratio": "2:5:3",
     "quota": {"冲": 16, "稳": 40, "保": 24},
     "desc": "适度多冲，非冲 64 条"},
    {"key": "ratio_3_5_2", "label": "冲稳保 3:5:2（24:40:16）", "ratio": "3:5:2",
     "quota": {"冲": 24, "稳": 40, "保": 16},
     "desc": "传统 3:5:2 偏好；实测前 16 命中会明显后移，建议把非冲补齐开启后再用"},
    {"key": "safe_max", "label": "压冲强保 4:28:48", "ratio": "1:7:12",
     "quota": {"冲": 4, "稳": 28, "保": 48},
     "desc": "尽量少冲、放大保底"},
)

# 准入红线（针对主表实际执行结构，而不是标称配额）
RED_LINE_NON_CHONG = 30        # 实际非冲 < 30 → 红灯（方案过度激进）
RED_LINE_NONPROXY_BAO = 10     # 实际非代理保 < 10 → 红灯（高把握兜底不足）
YELLOW_LINE_NON_CHONG = 40     # 非冲 < 40 → 黄灯提醒
YELLOW_LINE_NONPROXY_BAO = 15  # 非代理保 < 15 → 黄灯提醒

# 顶段防断层：现行稳窗口等效分跨度 < 3 分时，把预测等效分落在 [s_lo-2, s_hi] 的非代理
# 候选并入稳档（s_lo/s_hi 为原稳窗最低/最高等效分；只向「更容易」一侧下延 2 分，不向更难侧扩，
# 否则会把相对把握度仅 ~25% 的偏难行误标成稳——2026 样本外验证 [s_lo-2,s_hi] 兑现 90.9%–100%）。
STEADY_SPAN_TRIGGER = 3        # 触发阈值（分，严格小于）
STEADY_DOWN_EXTEND = 2         # 向易侧下延分数（分）

# 补充稳保包（S0–S3）：只收非代理预测、非硬风险、稳/保档，且剔除预测分跌破一段线的伪保
SUPP_RELATED_KEYWORDS = (
    "电子信息", "通信工程", "自动化", "软件工程", "网络工程", "信息安全",
    "数字媒体", "智能科学", "数据科学", "统计学", "数学与应用数学", "信息与计算科学",
    "物联网", "微电子", "集成电路", "光电信息",
)
SUPP_LEVELS = ("S0", "S1", "S2", "S3")
SUPP_META = {
    "S0": {"label": "S0·原地域原兴趣（仅豁免 3.5 倍上限）",
           "relax_note": "保留原地域、原兴趣族、公办、非合作，仅取消保档预测位次 ≤ 考生位次×3.5 的限制"},
    "S1": {"label": "S1·放宽地域到全国",
           "relax_note": "地域放宽到全国；保留原兴趣族、公办、非合作"},
    "S2": {"label": "S2·放宽到相近工科专业",
           "relax_note": "地域全国；专业放宽到计算机/电子/通信/自动化/数学统计等相近工科；公办、非合作"},
    "S3": {"label": "S3·放宽到民办本科（托底）",
           "relax_note": "地域全国、保留原兴趣族；允许民办本科（请重点核对学费），非合作"},
}
SUPP_CAP_PER_LEVEL = {"S0": 120, "S1": 120, "S2": 120, "S3": 100}


# ---------------------------------------------------------------------------
# 兴趣专业族：按招生单元「基础专业名」（括号前）归类
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Family:
    key: str
    label: str
    base_names: tuple[str, ...]      # 括号前主名精确匹配
    keywords: tuple[str, ...]        # 试验班/大类括号内关键词
    disciplines: tuple[str, ...]     # 教育部学科评估代码（专业前景依据）
    priority: int                    # 默认优先级（用户给出顺序时以用户为准）


FAMILIES: tuple[Family, ...] = (
    Family("cs", "计算机",
           ("计算机科学与技术", "计算机类", "软件工程", "软件工程类", "网络空间安全",
            "信息安全", "网络工程", "物联网工程", "空间信息与数字技术", "数字媒体技术"),
           ("计算机",), ("0812", "0835", "0839"), 1),
    Family("bigdata", "大数据",
           ("数据科学与大数据技术", "大数据管理与应用", "数据科学", "数据计算及应用"),
           ("大数据",), ("0812", "0714"), 2),
    Family("ai", "人工智能",
           ("人工智能", "智能科学与技术", "人工智能工程技术"),
           ("人工智能", "智能科学"), ("0812", "0811"), 3),
    Family("fintech", "互联网金融",
           ("互联网金融", "金融科技"),
           ("互联网金融", "金融科技"), ("0202",), 4),
    Family("med", "临床医学",
           ("临床医学", "临床医学类"),
           ("临床医学",), ("1002",), 5),
)
FAMILY_BY_LABEL = {f.label: f for f in FAMILIES}
FAMILY_BY_KEY = {f.key: f for f in FAMILIES}

# 括号前主名是「试验班 / 大类」时，才允许按括号内关键词归类；
# 否则「法学(法学、计算机双学士学位)」「保险学(智能精算与大数据)」这类
# 辅修/方向名称会把非兴趣专业误收进来。
_TRIAL_SUFFIX = ("试验班", "试验班类", "大类")


def split_enroll_name(enroll_name: str | None) -> tuple[str, str]:
    """拆成（括号前主名, 首个括号内文字）。兼容全角/半角括号。"""
    s = (enroll_name or "").strip()
    m = re.match(r"^([^（(]+)[（(]([^）)]*)[）)]?", s)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return s, ""


def classify_major(enroll_name: str | None) -> Family | None:
    """招生单元 → 兴趣专业族；不属于五个兴趣族返回 None。"""
    base, paren = split_enroll_name(enroll_name)
    for fam in FAMILIES:
        if base in fam.base_names:
            return fam
    if paren and (base.endswith(_TRIAL_SUFFIX) or "试验班" in base):
        for fam in FAMILIES:
            if any(k in paren for k in fam.keywords):
                return fam
    return None


# ---------------------------------------------------------------------------
# 评分口径（满分 100：兴趣 60 + 学校档次 25 + 专业前景 15）
# ---------------------------------------------------------------------------
INTEREST_POINTS = {1: 60.0, 2: 52.0, 3: 45.0, 4: 36.0, 5: 28.0}
SCHOOL_POINTS = {"985": 25.0, "双一流": 17.0, "普通公办": 8.0}
GRADE_POINTS = {"A+": 10.0, "A": 9.0, "A-": 8.0, "B+": 6.5, "B": 5.5,
                "B-": 4.5, "C+": 3.0, "C": 2.0, "C-": 1.0}
FIRST_CLASS_POINTS = {"国家级": 3.0, "省级": 1.5}
LONG_TRACK_POINTS = 2.0
_LONG_TRACK_KEYS = ("5+3", "八年制", "本博", "5+3一体化", "8年")

WEIGHTS = {
    "interest": 60, "school": 25, "prospect": 15,
    "interest_points": INTEREST_POINTS,
    "school_points": SCHOOL_POINTS,
    "grade_points": GRADE_POINTS,
    "first_class_points": FIRST_CLASS_POINTS,
    "long_track_points": LONG_TRACK_POINTS,
}


def _norm_province(p: str | None) -> str:
    s = (p or "").strip()
    for suf in ("壮族自治区", "回族自治区", "维吾尔自治区", "自治区", "省", "市"):
        if s.endswith(suf) and len(s) > len(suf):
            return s[: -len(suf)]
    # 库里的港澳台写作「中国香港/中国澳门/中国台湾」，统一成「香港/澳门/台湾」
    # 作为内部键（对外展示仍用「中国香港/中国澳门/中国台湾」，见 REGION_DISPLAY）。
    return {"中国香港": "香港", "中国澳门": "澳门", "中国台湾": "台湾"}.get(s, s)


def _norm_city(c: str | None) -> str:
    s = (c or "").strip()
    if s.endswith("市") and len(s) > 1:
        return s[:-1]
    return s


def _school_tier(is_985, is_211, is_dfc) -> str:
    if is_985:
        return "985"
    if is_dfc or is_211:
        return "双一流"
    return "普通公办"


# core_school.province 对很多学校存的其实是城市（如南京大学 → "南京市"），
# 所以省份要靠城市反查，不能直接信 province 字段。
_CITY_PROVINCE: dict[str, str] = {}
for _c in ("杭州", "宁波", "温州", "绍兴", "金华", "嘉兴", "湖州", "台州", "舟山",
           "丽水", "衢州"):
    _CITY_PROVINCE[_c] = "浙江"
for _c in ("南京", "苏州", "无锡", "常州", "镇江", "徐州", "扬州", "南通", "泰州",
           "盐城", "淮安", "连云港", "宿迁"):
    _CITY_PROVINCE[_c] = "江苏"
_CITY_PROVINCE.update({"上海": "上海", "北京": "北京", "西安": "西安", "成都": "成都",
                       "广州": "广州"})
_REAL_PROVINCES = {"浙江", "江苏", "上海", "北京", "天津", "重庆", "河北", "山西",
                   "内蒙古", "辽宁", "吉林", "黑龙江", "安徽", "福建", "江西", "山东",
                   "河南", "湖北", "湖南", "广东", "广西", "海南", "四川", "贵州",
                   "云南", "西藏", "陕西", "甘肃", "青海", "宁夏", "新疆", "香港",
                   "澳门", "台湾"}


# 界面展示用：库里的省份名用「中国香港/中国澳门/中国台湾」表述。
REGION_DISPLAY = {"香港": "中国香港", "澳门": "中国澳门", "台湾": "中国台湾"}


def _province_of(cs: dict) -> str:
    """学校的省份：province 字段是省份就直接用；是城市名（如「南京市」）或
    city 字段能对上全国的「城市→省份」对照表就反查。查不到返回 ""（不猜）。"""
    p = cs.get("province") or ""
    if p in _REAL_PROVINCES:
        return p
    q = city_province.to_province(p)
    if q:
        return q
    q = city_province.to_province(cs.get("city") or "")
    if q:
        return q
    return _CITY_PROVINCE.get(cs.get("city") or "", "")


# ---------------------------------------------------------------------------
# 地域索引（给界面「按省/按市直接选」用）
# ---------------------------------------------------------------------------
_REGION_CACHE: dict[str, list[dict[str, Any]]] = {}


def region_index(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """省 → 该省在库城市（含每城学校数），供界面直接勾选。

    只列**库里真的有学校**的省份与城市：空省份进了选择器，考生选完只会发现
    一个志愿都没有（比不给选更糟）。学校数一并给出，让人知道勾了以后大概
    还剩多少可报学校。数据量小（3000 余校），结果按库路径缓存。
    """
    con.row_factory = sqlite3.Row
    path = ""
    try:
        row = con.execute("PRAGMA database_list").fetchone()
        path = (row[2] if row else "")
    except sqlite3.Error:
        pass
    try:
        n = int(con.execute("SELECT COUNT(*) FROM core_school").fetchone()[0])
    except sqlite3.Error:
        n = -1
    key = f"{path}|{n}"
    hit = _REGION_CACHE.get(key)
    if hit is not None:
        return hit
    prov_cities: dict[str, dict[str, int]] = {}
    for cs in _load_schools(con).values():
        p = _province_of(cs)
        if not p:
            continue
        c = cs["city"] or p
        prov_cities.setdefault(p, {})
        prov_cities[p][c] = prov_cities[p].get(c, 0) + 1
    out: list[dict[str, Any]] = []
    for p, cities in prov_cities.items():
        items = sorted(({"name": c, "schools": n} for c, n in cities.items()),
                       key=lambda x: (-x["schools"], x["name"]))
        out.append({
            "key": p,
            "label": REGION_DISPLAY.get(p, p),
            "schools": sum(x["schools"] for x in items),
            "cities": items,
        })
    out.sort(key=lambda x: (-x["schools"], x["key"]))
    _REGION_CACHE.clear()
    _REGION_CACHE[key] = out
    return out


_PLAN_GAP_CACHE: dict[str, list[dict[str, Any]]] = {}


def plan_gap_schools(con: sqlite3.Connection) -> list[dict[str, Any]]:
    """2025 一段有真实录取、但 2026 官方计划（core_program）无任何单元的院校。

    这些院校不是被「地域 / 兴趣 / 选考」筛掉的，而是 2026 年浙江省考试院官方
    平行投档计划里**根本没有投放**（或当年停招 / 改由主校统一招生）。候选池
    严格取自 2026 官方已投放计划，所以它们不可能出现在 2026 模拟推荐中——
    这是官方招生计划的事实，不是筛选故障，也不补数。供界面如实查询、点名说明。

    只读、结果按库路径 + core_school 行数缓存；数据量小（十余所）。
    """
    con.row_factory = sqlite3.Row
    path = ""
    try:
        row = con.execute("PRAGMA database_list").fetchone()
        path = (row[2] if row else "")
    except sqlite3.Error:
        pass
    try:
        n = int(con.execute("SELECT COUNT(*) FROM core_school").fetchone()[0])
    except sqlite3.Error:
        n = -1
    key = f"{path}|{n}"
    hit = _PLAN_GAP_CACHE.get(key)
    if hit is not None:
        return hit
    rows = con.execute(
        """SELECT DISTINCT p.school_id
             FROM core_program p
             JOIN admit_record a ON a.program_id = p.program_id
            WHERE a.year = 2025 AND a.batch = '一段'
              AND NOT EXISTS (
                  SELECT 1 FROM core_program p2
                   WHERE p2.school_id = p.school_id AND p2.year = 2026)
            ORDER BY p.school_id"""
    ).fetchall()
    schools = _load_schools(con)
    counts = dict(con.execute(
        """SELECT p.school_id, COUNT(*) AS n
             FROM core_program p
             JOIN admit_record a ON a.program_id = p.program_id
            WHERE a.year = 2025 AND a.batch = '一段'
            GROUP BY p.school_id"""
    ).fetchall())
    out: list[dict[str, Any]] = []
    for r in rows:
        sid = r["school_id"]
        cs = schools.get(sid) or {}
        out.append({
            "school_id": sid,
            "name": cs.get("name") or sid,
            "province": _province_of(cs) or cs.get("province") or "",
            "city": cs.get("city") or "",
            "ownership": cs.get("ownership") or "",
            "units_2025": int(counts.get(sid, 0) or 0),
        })
    out.sort(key=lambda x: (-x["units_2025"], x["school_id"]))
    _PLAN_GAP_CACHE.clear()
    _PLAN_GAP_CACHE[key] = out
    return out


# ---------------------------------------------------------------------------
# 数据装载（每次调用现查，SQLite 本地查询 <50ms；候选池另做进程内缓存）
# ---------------------------------------------------------------------------
_POOL_CACHE: dict[tuple, Any] = {}


def _db_sig(con: sqlite3.Connection) -> tuple:
    try:
        row = con.execute("PRAGMA database_list").fetchone()
        return (row[2] if row else "", con.total_changes)
    except sqlite3.Error:
        return ("", 0)


def _get_pool(con: sqlite3.Connection, profile: Profile, year: int, batch: str):
    """按（选考, 性别, 年, 段）缓存候选池 —— 候选池与位次、兴趣、地域无关。"""
    key = (year, batch, tuple(sorted(profile.subjects)), profile.gender or "",
           profile.year, profile.segment)
    hit = _POOL_CACHE.get(key)
    if hit is not None:
        return hit
    pool = build_pool(con, profile, batch=batch)
    attach_forecasts(con, pool, year, batch)
    if len(_POOL_CACHE) > 8:
        _POOL_CACHE.clear()
    _POOL_CACHE[key] = pool
    return pool


def clear_cache() -> None:
    _POOL_CACHE.clear()
    _SCORE_CTX_CACHE.clear()
    _REF_DATA_CACHE.clear()


_REF_DATA_CACHE: dict[tuple, Any] = {}


def _db_key(con: sqlite3.Connection) -> str:
    try:
        row = con.execute("PRAGMA database_list").fetchone()
        return str(row[2] or "") if row else ""
    except sqlite3.Error:
        return ""


_SCORE_CTX_CACHE: dict[tuple[str, int], tuple] = {}


def _score_ctx(con: sqlite3.Connection, year: int):
    """返回 (score_at(rank)->int, line_score)。

    score_at(rk) = 满足 cumulative>=rk 的最高分（整数等效分），与一分一段表口径一致；
    line_score = 当年一段线分（admit_control_line）。按 (库路径, 年份) 缓存，
    避免同进程切换测试库时串用一分一段表。
    """
    ck = (_db_key(con), year)
    hit = _SCORE_CTX_CACHE.get(ck)
    if hit is not None:
        return hit
    rows = con.execute(
        "SELECT score, cumulative FROM admit_score_rank WHERE year=? AND category='普通类' "
        "ORDER BY cumulative ASC", (year,)).fetchall()
    cums = [int(r[1]) for r in rows]
    scores = [int(r[0]) for r in rows]
    lrow = con.execute(
        "SELECT score FROM admit_control_line WHERE year=? AND line_name='一段线' LIMIT 1",
        (year,)).fetchone()
    line_score = int(lrow[0]) if lrow and lrow[0] is not None else 494

    def score_at(rk: float) -> int:
        if not scores:
            return line_score
        i = bisect.bisect_left(cums, rk)
        if i >= len(cums):
            return scores[-1]
        return scores[i]

    out = (score_at, line_score)
    _SCORE_CTX_CACHE[ck] = out
    return out


def assess_admission(rows: list[dict], q: dict[str, int], target: int, total: int) -> dict[str, Any]:
    """标称配额 vs 实际执行结构 + 准入红线诊断（满 80 也可能亮红灯）。"""
    actual = {t: sum(1 for r in rows if r["tier"] == t) for t in TIERS}
    non_chong = actual["稳"] + actual["保"]
    nonproxy_bao = sum(1 for r in rows if r["tier"] == "保" and not r.get("proxy"))
    nonproxy_steady_bao = sum(1 for r in rows if r["tier"] in ("稳", "保") and not r.get("proxy"))
    level = "ok"
    alerts: list[str] = []
    if total < target:
        level = "red"
        alerts.append(
            f"符合当前全部硬条件的志愿只有 {total} 条，未满目标 {target} 条"
            "（宁缺勿滥，不拿不符条件的单元凑数）")
    if non_chong < RED_LINE_NON_CHONG:
        level = "red"
        alerts.append(
            f"实际非冲只有 {non_chong} 条（红线 <{RED_LINE_NON_CHONG}），方案过度依赖冲档，落榜风险高；"
            "建议从下方补充稳保包中采纳「非冲补齐」或放宽约束")
    elif non_chong < YELLOW_LINE_NON_CHONG and level != "red":
        level = "yellow"
        alerts.append(f"实际非冲 {non_chong} 条，低于建议值 {YELLOW_LINE_NON_CHONG} 条，可酌情采纳补充稳保包")
    if nonproxy_bao < RED_LINE_NONPROXY_BAO:
        level = "red"
        alerts.append(
            f"非代理保底只有 {nonproxy_bao} 条（红线 <{RED_LINE_NONPROXY_BAO}）；"
            "代理预测保底实测兑现率明显偏低，不能当作可靠保底")
    elif nonproxy_bao < YELLOW_LINE_NONPROXY_BAO and level != "red":
        level = "yellow"
        alerts.append(f"非代理保底 {nonproxy_bao} 条，低于建议值 {YELLOW_LINE_NONPROXY_BAO} 条")
    return {
        "level": level, "alerts": alerts,
        "nominal_quota": dict(q), "actual_by_tier": actual,
        "non_chong": non_chong, "nonproxy_bao": nonproxy_bao,
        "nonproxy_steady_bao": nonproxy_steady_bao,
        "thresholds": {
            "non_chong_red": RED_LINE_NON_CHONG, "nonproxy_bao_red": RED_LINE_NONPROXY_BAO,
            "non_chong_yellow": YELLOW_LINE_NON_CHONG, "nonproxy_bao_yellow": YELLOW_LINE_NONPROXY_BAO,
        },
    }


def _supp_base_ok(cs: dict, provs: set[str], cts: set[str],
                  narrow: dict[str, set[str]], allow_private: bool) -> bool:
    if not allow_private and cs["ownership"] != "公办":
        return False
    return _in_region(cs, provs, cts, narrow)


def _build_supplement(con: sqlite3.Connection, *, rank: int, pool, cal, schools: dict,
                      disc, first_class, hist: dict, fams: list[Family], fam_rank: dict,
                      provs: set[str], cts: set[str], narrow: dict,
                      score_at, line_score: int, exclude_ids: set[str],
                      year: int, batch: str) -> tuple[list[dict], dict[str, int]]:
    """分级生成超约束稳/保补充包（全部非代理、非硬风险、稳/保档，剔除伪保）。

    桶内按 `pred` 升序（相对更好的学校在前）：平行志愿下，补充包接在主表之后，
    只有前序全部未投档才检索后面的志愿，因此把相对好的放前面不会损失机会。
    """
    orig_fams = {f.key for f in fams}
    all_fams = set(FAMILY_BY_KEY.keys())
    buckets: dict[str, list[dict]] = {k: [] for k in SUPP_LEVELS}
    seen: set[str] = set()
    fc_map = getattr(pool, f"_rec_fc_{year}", None)

    for c in pool.candidates:
        pid = c.program_id
        if pid in seen or pid in exclude_ids:
            continue
        flags = c.risk_flags or ()
        if "PROXY_FORECAST" in flags:
            continue
        if any(x.split(":")[0] in HARD_RISK or x.startswith("GENDER_MISS") for x in flags):
            continue
        f = fc_map.get(pid) if fc_map is not None else _to_forecast(c)
        if f is None or f.pred_rank < rank / CHASE_FLOOR:
            continue
        tier = tier_of(rank, f)
        if tier not in ("稳", "保"):
            continue
        pred_s = score_at(f.pred_rank)
        if tier == "保" and pred_s < line_score:
            continue
        fam = classify_major(c.enroll_name)
        fkey = fam.key if fam else None
        is_orig_fam = fkey in orig_fams
        ename = c.enroll_name or ""
        is_related = (fkey in all_fams) or any(k in ename for k in SUPP_RELATED_KEYWORDS)
        if not is_related:
            continue

        cs = schools.get(c.school_id) or {
            "name": c.school_name, "province": "", "city": "", "is_985": 0,
            "is_211": 0, "is_dfc": 0, "dfc_type": None, "ownership": "公办"}
        if "中外合作" in ename or "合作办学" in ename:
            continue

        for level, lv_provs, lv_cts, lv_narrow, fam_ok, allow_priv in (
            ("S0", provs, cts, narrow, is_orig_fam, False),
            ("S1", set(), set(), {}, is_orig_fam, False),
            ("S2", set(), set(), {}, True, False),
            ("S3", set(), set(), {}, is_orig_fam, True),
        ):
            if not fam_ok:
                continue
            if not _supp_base_ok(cs, lv_provs, lv_cts, lv_narrow, allow_priv):
                continue
            seen.add(pid)
            # 先存轻量中间结构，等排序并截取前 N 名后再算把握度/专业前景（省时）
            buckets[level].append({
                "_c": c, "_f": f, "_fam": fam, "_cs": cs, "_prob_pred": f.pred_rank,
                "program_id": pid, "school_id": c.school_id,
                "school": cs["name"] or c.school_name,
                "school_tier": _school_tier(cs["is_985"], cs["is_211"], cs["is_dfc"]),
                "ownership": cs["ownership"],
                "enroll_level": c.enroll_level, "major": ename,
                "family": fam.label if fam else "相近工科",
                "family_key": fkey or "related",
                "interest_rank": fam_rank.get(fkey) if fam else None,
                "city": cs["city"] or "", "province": _province_of(cs),
                "pred": round(f.pred_rank), "pred_score": pred_s,
                "band_lo": round(f.band_lo), "band_hi": round(f.band_hi),
                "tier_lo": round(f.tier_lo), "tier_hi": round(f.tier_hi),
                "plan": c.plan_count, "tuition": c.tuition,
                "risk_flags": [x for x in flags if x != "W_NEW_MAJOR"],
                "hard_risk": False, "proxy": False,
                "forecast_src": "引擎预测", "tier_adjust": None,
                "tier": tier,
                "supp_level": level, "supp_label": SUPP_META[level]["label"],
                "relax_note": SUPP_META[level]["relax_note"],
            })
            break

    out: list[dict] = []
    full_counts: dict[str, int] = {}
    for level in SUPP_LEVELS:
        arr = buckets[level]
        full_counts[level] = len(arr)
        arr.sort(key=lambda r: (r["pred"], 0 if r["tier"] == "稳" else 1,
                                r["program_id"]))
        for r in arr[:SUPP_CAP_PER_LEVEL[level]]:
            c, f, fam, cs = r.pop("_c"), r.pop("_f"), r.pop("_fam"), r.pop("_cs")
            r.pop("_prob_pred", None)
            h = hist.get(c.lineage_key) or {}
            prev25, prev24, prev23 = h.get(PREV_YEARS[0]), h.get(PREV_YEARS[1]), h.get(PREV_YEARS[2])
            latest_prev = prev25 or prev24 or prev23
            r["rank25"] = int(prev25) if prev25 else None
            r["rank24"] = int(prev24) if prev24 else None
            r["rank23"] = int(prev23) if prev23 else None
            prob = _prob_of(rank, f, cal)
            r["prob"] = round(prob, 3)
            r["prob_pct"] = round(prob * 100)
            st = r["school_tier"]
            ir = r["interest_rank"]
            s_int = INTEREST_POINTS.get(ir, 0.0) if ir else 20.0
            s_sch = SCHOOL_POINTS.get(st, 8.0)
            pros = (_prospect(fam, cs, c.school_id, c.enroll_name or "", disc, first_class)
                    if fam else {
                        "disc_grade": None, "disc_name": None, "first_class": None,
                        "long_track": False, "score_prospect": 0.0,
                        "prospect_basis": "相近工科补充（非五兴趣族，未计学科前景分）"})
            r["safety"] = min(r["pred"], int(latest_prev)) if latest_prev else r["pred"]
            r.update(pros)
            r["score_interest"] = s_int
            r["score_school"] = s_sch
            r["score_total"] = round(s_int + s_sch + pros["score_prospect"], 2)
            out.append(r)
    return out, full_counts


def apply_supplement(rows: list[dict], supp: list[dict], mode: str = "A",
                     non_chong_target: int = 40, limit: int = 80) -> list[dict]:
    """两档采纳补充稳保包（纯函数，返回新列表，不修改入参）：
      mode='A'：只填主表空位（主表一行不动，最多到 limit 条）；
      mode='B'：非冲不足 non_chong_target 时补到该数，腾出位置从主表末尾优先移除冲行。
    补充行统一接在保留的主表之后，且按 `pred` 升序，不抢主表原有志愿的位置。
    """
    base = [dict(r) for r in rows if not r.get("adopted")]
    if mode == "A":
        ids = {r["program_id"] for r in base}
        for s in supp:
            if len(base) >= limit:
                break
            if s["program_id"] in ids:
                continue
            base.append(dict(s, adopted=True,
                             adopt_note=f"补充填空位（{s.get('supp_level', '')}）"))
            ids.add(s["program_id"])
    elif mode == "B":
        nc = sum(1 for r in base if r["tier"] != "冲")
        target_nc = max(0, min(int(non_chong_target), limit))
        if nc < target_nc:
            need = min(target_nc - nc, limit - nc)
            ids = {x["program_id"] for x in base}
            extra_pool = [s for s in supp if s["program_id"] not in ids]
            add = extra_pool[:max(0, need)]
            excess = len(base) + len(add) - limit
            if excess > 0:
                remove_idx: set[int] = set()
                for idx in range(len(base) - 1, -1, -1):
                    if len(remove_idx) >= excess:
                        break
                    if base[idx]["tier"] == "冲":
                        remove_idx.add(idx)
                base = [r for i, r in enumerate(base) if i not in remove_idx]
            for s in add[:max(0, limit - len(base))]:
                base.append(dict(s, adopted=True,
                                 adopt_note=f"非冲补齐采纳（{s.get('supp_level', '')}）"))
    else:
        raise ValueError(f"未知采纳模式: {mode}")
    for i, r in enumerate(base, 1):
        r["no"] = i
    return base


def _load_schools(con: sqlite3.Connection) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for r in con.execute(
            "SELECT school_id, name, province, city, is_985, is_211, is_dfc, "
            "dfc_type, ownership FROM core_school"):
        out[r["school_id"]] = {
            "name": r["name"],
            "province": _norm_province(r["province"]),
            "city": _norm_city(r["city"]) or _norm_province(r["province"]),
            "is_985": int(r["is_985"] or 0),
            "is_211": int(r["is_211"] or 0),
            "is_dfc": int(r["is_dfc"] or 0),
            "dfc_type": r["dfc_type"],
            "ownership": (r["ownership"] or "公办").strip(),
        }
    # core_school 有 100+ 所学校 province/city 全空（如「淮阴工学院」「安徽科技学院」
    # 「重庆市…」），用招生章程解析出的 school_location（按年取最新）兜底。
    for r in con.execute(
            "SELECT school_id, province, city FROM school_location "
            "ORDER BY year"):
        cs = out.get(r["school_id"])
        if not cs:
            continue
        if not cs["province"] and r["province"]:
            cs["province"] = _norm_province(r["province"])
        if not cs["city"] and r["city"]:
            cs["city"] = _norm_city(r["city"])
    return out


def _load_disciplines(con: sqlite3.Connection) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for r in con.execute(
            "SELECT school_id, discipline_code, discipline_name, grade "
            "FROM ref_discipline_eval WHERE school_id IS NOT NULL"):
        d = out.setdefault(r["school_id"], {})
        code = r["discipline_code"]
        if code not in d:
            d[code] = (r["grade"], r["discipline_name"])
    return out


def _load_first_class(con: sqlite3.Connection) -> dict[tuple[str, str], str]:
    out: dict[tuple[str, str], str] = {}
    for r in con.execute(
            "SELECT school_id, major_name, level FROM ref_first_class_major "
            "WHERE school_id IS NOT NULL"):
        k = (r["school_id"], r["major_name"])
        if out.get(k) != "国家级":
            out[k] = r["level"]
    return out


def _load_history(con: sqlite3.Connection) -> dict[str, dict[int, int]]:
    """往年实际位次：{lineage_key: {年份: 位次}}，年份 = PREV_YEARS（2025/2024/2023）。

    ★ 绝不能用候选池的 c.min_rank：池子是目标年（2026）的单元，c.min_rank 是
    **目标年自己的实际投档位次**——拿它当 2025 历史，就是把结果当预测（数据泄漏）。
    这里只读 v_program_line 的往年行（year IN PREV_YEARS），与目标年无关。
    """
    out: dict[str, dict[int, int]] = {}
    for r in con.execute(
            "SELECT lineage_key, year, min_rank FROM v_program_line "
            "WHERE year IN (?, ?, ?) AND batch = ? AND enroll_level = '本科' "
            "AND min_rank IS NOT NULL AND lineage_key IS NOT NULL",
            (*PREV_YEARS, BATCH)):
        out.setdefault(r["lineage_key"], {})[int(r["year"])] = int(r["min_rank"])
    return out


# ---------------------------------------------------------------------------
# 地域白名单
# ---------------------------------------------------------------------------
NEAR_PROVINCES = ("浙江", "上海", "江苏")     # 浙江考生「不想离家太远」的默认近程
FAR_CITIES = ("北京", "西安", "成都", "广州")  # 考生明确说「可以考虑」的四个城市

REGION_PRESETS: dict[str, dict[str, tuple[str, ...]]] = {
    "near": {"provinces": NEAR_PROVINCES, "cities": ()},
    "bj": {"provinces": (), "cities": ("北京",)},
    "xa": {"provinces": (), "cities": ("西安",)},
    "cd": {"provinces": (), "cities": ("成都",)},
    "gz": {"provinces": (), "cities": ("广州",)},
}
REGION_LABELS = {
    "near": "长三角（浙江/上海/江苏）",
    "bj": "北京", "xa": "西安", "cd": "成都", "gz": "广州",
}


def _in_region(cs: dict, provinces: set[str], cities: set[str],
               narrow: dict[str, set[str]] | None = None) -> bool:
    """地域匹配。

    语义（界面直选后必须符合直觉）：
    * 选中的**省份**：默认整省可报；若该省下又勾了城市，则该省**收窄**为这些城市；
    * 勾了但不属于任何已选省份的**城市**（如「长三角 + 北京西安成都广州」里的四城）：
      视为额外可报城市，与省份取并集；
    * 省份和城市都没选：不限地域。
    """
    prov = _province_of(cs)
    city = cs["city"]
    if narrow:
        if prov in narrow:                 # 该省被指定了子城市 → 只认这些城市
            return city in narrow[prov]
        if prov in provinces:              # 该省没指定子城市 → 整省可报
            return True
    if prov in provinces:
        return True
    if city in cities:
        return True
    return not provinces and not cities


def _narrow_map(con: sqlite3.Connection, provinces: set[str],
                cities: set[str]) -> dict[str, set[str]]:
    """已选省份里被进一步指定了城市的那些省 → 该省允许的城市集合。

    城市→省份用**库里实际数据**反查（与界面「按市选择」列出的城市完全一致），
    而不是静态对照表：县级市（义乌、江阴…）静态表里没有，用静态表会导致
    「选了义乌却没生效」。
    一个城市名可能跨省（如「朝阳」既是辽宁朝阳市也是北京朝阳区），所以按
    「该城市与该省的交集」判定，不硬绑到唯一省份。
    """
    out: dict[str, set[str]] = {}
    if not provinces or not cities:
        return out
    cmap = _city_province_map(con)
    for p in provinces:
        inner = {c for c in cities if p in cmap.get(c, ())}
        if inner:
            out[p] = inner
    return out


_CITY_PROV_CACHE: dict[str, dict[str, set[str]]] = {}


def _city_province_map(con: sqlite3.Connection) -> dict[str, set[str]]:
    """城市 → 该城市名在库里出现过的省份集合，带缓存。"""
    con.row_factory = sqlite3.Row
    path = ""
    try:
        row = con.execute("PRAGMA database_list").fetchone()
        path = (row[2] if row else "")
    except sqlite3.Error:
        pass
    try:
        n = int(con.execute("SELECT COUNT(*) FROM core_school").fetchone()[0])
    except sqlite3.Error:
        n = -1
    key = f"{path}|{n}"
    hit = _CITY_PROV_CACHE.get(key)
    if hit is not None:
        return hit
    out: dict[str, set[str]] = {}
    for cs in _load_schools(con).values():
        p = _province_of(cs)
        c = cs["city"]
        if p and c:
            out.setdefault(c, set()).add(p)
    _CITY_PROV_CACHE.clear()
    _CITY_PROV_CACHE[key] = out
    return out


# ---------------------------------------------------------------------------
# 单条候选打分
# ---------------------------------------------------------------------------
def _prospect(fam: Family, cs: dict, school_id: str, enroll_name: str,
              disc: dict[str, dict[str, str]],
              first_class: dict[tuple[str, str], str]) -> dict[str, Any]:
    base, _ = split_enroll_name(enroll_name)
    best: tuple[float, str, str] | None = None
    dmap = disc.get(school_id) or {}
    for code in fam.disciplines:
        hit = dmap.get(code)
        if not hit:
            continue
        pts = GRADE_POINTS.get(hit[0], 0.0)
        if best is None or pts > best[0]:
            best = (pts, hit[0], hit[1])
    grade = best[1] if best else None
    grade_name = best[2] if best else None
    disc_pts = best[0] if best else 0.0
    fc = first_class.get((school_id, base))
    fc_pts = FIRST_CLASS_POINTS.get(fc or "", 0.0)
    long_track = fam.key == "med" and any(k in enroll_name for k in _LONG_TRACK_KEYS)
    lt_pts = LONG_TRACK_POINTS if long_track else 0.0
    return {
        "disc_grade": grade,
        "disc_name": grade_name,
        "first_class": fc,
        "long_track": long_track,
        "score_prospect": round(disc_pts + fc_pts + lt_pts, 2),
        "prospect_basis": "；".join(x for x in (
            f"第四轮学科评估 {grade_name} {grade}" if grade else "",
            f"{fc}一流本科专业" if fc else "",
            "长学制（5+3/八年制）" if long_track else "",
        ) if x) or "—（未收录/未上榜）",
    }


def _take(cands: list[dict], n: int, cap: int, per: dict[str, int]) -> list[dict]:
    """从已排序候选里取 n 个，同校（per 计数）不超过 cap。"""
    out: list[dict] = []
    for r in cands:
        if len(out) >= n:
            break
        if per.get(r["school_id"], 0) >= cap:
            continue
        per[r["school_id"]] = per.get(r["school_id"], 0) + 1
        out.append(r)
    return out


def _largest_remainder(total: int, weights: dict[str, float]) -> dict[str, int]:
    """最大余额法把 total 个名额按权重分完，保证合计恰好等于 total。"""
    s = sum(weights.values())
    if total <= 0 or s <= 0:
        return {k: 0 for k in weights}
    raw = {k: total * v / s for k, v in weights.items()}
    base = {k: int(v) for k, v in raw.items()}
    left = total - sum(base.values())
    for k in sorted(raw, key=lambda k: (-(raw[k] - base[k]), k))[:left]:
        base[k] += 1
    return base


# 兴趣族名额权重（按兴趣优先级）：合计 80 → 计算机 44 / 大数据 12 / 人工智能 10 /
# 互联网金融 4 / 临床医学 10。只选部分兴趣时按权重重新归一。
# 为什么不让综合分自然铺满：计算机 60 分对临床 28 分是压倒性的，纯择优会得到
# 「72 个计算机 + 1 个临床」，等于把用户写的 5 个兴趣忽略了 4 个。
FAMILY_WEIGHT = {"cs": 0.55, "bigdata": 0.15, "ai": 0.125, "fintech": 0.05, "med": 0.125}
# 五个兴趣全选时的默认名额（= _largest_remainder(80, FAMILY_WEIGHT) 的结果）
FAMILY_QUOTA = {"cs": 44, "bigdata": 12, "ai": 10, "fintech": 4, "med": 10}

# 冲档「够得着」的**配额内**门槛（推荐视图专用，不改默认引擎 CHASE_FLOOR=12）。
# 10 人模拟里 16 个冲档只有 3–4 个命中（3.7%），且命中的都是 pred/rank 0.3–0.76
# 的临床医学；其余大量是 pred/rank 0.1–0.2 的「够不着」单元，只是占着冲档槽位。
# 在冲档 8 个配额内，优先只从 pred/rank ≥ CHASE_PREFERRED 的单元里挑；
# 挑不满才退回全量（仍受引擎 CHASE_FLOOR=12 的硬下限约束）。
CHASE_PREFERRED = 0.25

# 推荐视图的档位配额（默认沿用引擎 DEFAULT_QUOTA；此处只做说明）


def _order_safe_tail(rows: list[dict], tail: int) -> list[dict]:
    """保档排序：前段按综合分，末位 tail 个强制为「最稳」单元（安全垫）。

    「最稳」按 `safety = min(预测位次, 最近一年实际位次)` 降序判定 —— 不能只看预测
    位次：代理预测可以把 2025 实际 4851 的单元标成 19670，拿它垫底等于没有保底。
    硬风险（体检/单科/章程缺失）与没有往年实际的代理单元不进安全垫。
    """
    if len(rows) <= tail:
        head, rest = [], sorted(rows, key=lambda r: (-r["safety"], r["program_id"]))
    else:
        by_safety = sorted(rows, key=lambda r: (-r["safety"], r["program_id"]))
        safe = [r for r in by_safety
                if not r["hard_risk"] and not (r["proxy"] and not r["rank25"])][:tail]
        if len(safe) < tail:                       # 硬风险/代理单元太多时如实保留
            extra = [r for r in by_safety if r not in safe][: tail - len(safe)]
            safe += extra
        ids = {id(r) for r in safe}
        head = sorted((r for r in rows if id(r) not in ids),
                      key=lambda r: (-r["score_total"], r["rank25"] or 10 ** 9,
                                     r["pred"], r["program_id"]))
        rest = sorted(safe, key=lambda r: (-r["safety"], r["program_id"]))
    return head + rest


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def recommend(con: sqlite3.Connection, *, rank: int,
              subjects: Sequence[str], gender: str | None,
              interests: Sequence[str],
              provinces: Iterable[str] = (), cities: Iterable[str] = (),
              quota: dict[str, int] | None = None,
              per_school: dict[str, int] | None = None,
              year: int = YEAR, batch: str = BATCH,
              tail_safe: int = TAIL_SAFE,
              max_safe_ratio: float | None = None,
              chase_floor: float | None = None,
              include_supplement: bool = True) -> dict[str, Any]:
    """生成 80 志愿推荐表（按综合分档内排序，整体保持冲→稳→保梯度）。"""
    rank = int(rank)
    if rank < 1:
        raise ValueError("位次必须 ≥1")
    subs = [s for s in (subjects or ()) if s]
    if not subs:
        raise ValueError("缺少选考科目")
    # 兴趣族：按用户给出的顺序定优先级，去重、忽略不认识的名字
    fams: list[Family] = []
    for name in interests or ():
        f = FAMILY_BY_LABEL.get((name or "").strip()) or FAMILY_BY_KEY.get((name or "").strip())
        if f and f not in fams:
            fams.append(f)
    if not fams:
        raise ValueError("至少给出一个兴趣专业（可选：计算机、大数据、人工智能、互联网金融、临床医学）")
    fam_rank = {f.key: i + 1 for i, f in enumerate(fams)}

    provs = {_norm_province(p) for p in (provinces or ()) if p}
    cts = {_norm_city(c) for c in (cities or ()) if c}

    con.row_factory = sqlite3.Row
    narrow = _narrow_map(con, provs, cts)

    dbk = _db_key(con)
    for key, fn in (("schools", _load_schools), ("disc", _load_disciplines),
                    ("fc", _load_first_class), ("hist", _load_history)):
        ck = (key, dbk, PREV_YEARS)
        if ck not in _REF_DATA_CACHE:
            _REF_DATA_CACHE[ck] = fn(con)
    schools = _REF_DATA_CACHE[("schools", dbk, PREV_YEARS)]
    disc = _REF_DATA_CACHE[("disc", dbk, PREV_YEARS)]
    first_class = _REF_DATA_CACHE[("fc", dbk, PREV_YEARS)]
    hist = _REF_DATA_CACHE[("hist", dbk, PREV_YEARS)]
    score_at, line_score = _score_ctx(con, year)
    cand_score = score_at(rank)

    profile = Profile(year=year, segment=batch, rank_c=rank, subjects=tuple(subs),
                      gender=gender or None, physical={})
    pool = _get_pool(con, profile, year, batch)
    # 档位校准工件（attach_forecasts 挂在 pool 上）：把握度按误差分布生存函数算
    cal = getattr(pool, "calibration", None)

    # 顶段防断层触发判定：现行稳窗口 (rank/q_steady, rank/q_safe] 换算成等效分跨度
    q_safe_rep, q_steady_rep = 0.8419, 0.9424
    for c in pool.candidates:
        if "PROXY_FORECAST" in (c.risk_flags or ()):
            continue
        f0 = _to_forecast(c)
        if f0 is not None and f0.pred_rank > 0 and f0.tier_lo > 0 and f0.tier_hi > 0:
            q_safe_rep = f0.tier_lo / f0.pred_rank
            q_steady_rep = f0.tier_hi / f0.pred_rank
            break
    s_steady_hi = score_at(rank / q_steady_rep)
    s_steady_lo = score_at(rank / q_safe_rep)
    steady_span = s_steady_hi - s_steady_lo
    expand_steady = steady_span < STEADY_SPAN_TRIGGER
    patch_counts = {"pseudo_safe_removed": 0, "steady_expand": 0}

    fc_attr = f"_rec_fc_{year}"
    fc_map = getattr(pool, fc_attr, None)
    if fc_map is None:
        fc_map = {c.program_id: _to_forecast(c) for c in pool.candidates}
        try:
            setattr(pool, fc_attr, fc_map)
        except Exception:
            pass

    rows: list[dict] = []
    excluded = {"not_public": 0, "coop": 0, "region": 0, "major": 0, "no_forecast": 0,
                "below_line_safe": 0}
    for c in pool.candidates:
        f = fc_map.get(c.program_id)
        if f is None:
            excluded["no_forecast"] += 1
            continue
        fam = classify_major(c.enroll_name)
        if fam is None or fam.key not in fam_rank:
            excluded["major"] += 1
            continue
        cs = schools.get(c.school_id) or {
            "name": c.school_name, "province": "", "city": "", "is_985": 0,
            "is_211": 0, "is_dfc": 0, "dfc_type": None, "ownership": "公办"}
        if cs["ownership"] != "公办":
            excluded["not_public"] += 1
            continue
        if "中外合作" in (c.enroll_name or "") or "合作办学" in (c.enroll_name or ""):
            excluded["coop"] += 1
            continue
        if not _in_region(cs, provs, cts, narrow):
            excluded["region"] += 1
            continue

        # 往年实际位次：只取 PREV_YEARS（2025/2024/2023）该血缘的真实投档位次。
        # ★ 不能用 c.min_rank —— 那是目标年（2026）自己的实际位次，拿它当历史就是
        #   把结果当预测（数据泄漏），会让预测与「历史」精确吻合、看起来全中。
        h = hist.get(c.lineage_key) or {}
        prev25 = h.get(PREV_YEARS[0])          # 最近一年（2025）
        prev24 = h.get(PREV_YEARS[1])
        prev23 = h.get(PREV_YEARS[2])
        latest_prev = prev25 or prev24 or prev23

        # 代理预测（PROXY_FORECAST）：本段无往年血缘的新单元，引擎用同校同层次
        # peer 的预测（method='proxy_*'，见 26-G23q 文档）。它**不是**自身历史，
        # 这是既定口径、不能拿「目标年自己的实际位次」去校正（那正是原 bug 的
        # 出处：西安交大 网络空间安全 2026 实际 4851 曾被当成 2025 实际）。
        # 现在只在「往年确实有该血缘的实际位次」时才用往年值做参考带宽；
        # 完全没有往年数据时，如实沿用引擎的代理预测并保留 PROXY_FORECAST 标记。
        proxy = "PROXY_FORECAST" in (c.risk_flags or ())
        forecast_src = "引擎预测"
        if proxy and latest_prev:
            p = float(latest_prev)
            # ★ 档位边界跟着换掉（2026-12-23）
            #   代理预测的档位边界不能沿用「往年实际位次 ± PROXY_BAND」——
            #   那是预测波动带，不是录取信心边界。这里从**原预测**反解出
            #   校准系数（q_safe = tier_lo / pred，恒等式），再用同一系数
            #   换算到新的点估计上，保证代理单元与正常单元口径一致。
            q_safe = (f.tier_lo / f.pred_rank) if (f.pred_rank > 0 and f.tier_lo > 0) else 0.0
            q_steady = (f.tier_hi / f.pred_rank) if (f.pred_rank > 0 and f.tier_hi > 0) else 0.0
            f = Forecast(lineage_key=c.lineage_key or "", target_year=year,
                         pred_rank=p, band_lo=p * (1 - PROXY_BAND),
                         band_hi=p * (1 + PROXY_BAND), adj_ranks=[],
                         hist_years=0, volatility=PROXY_BAND * 2,
                         volatility_source=f"rank{str(PREV_YEARS[0])[-2:]}",
                         method="proxy_fixed",
                         q_safe=q_safe, q_steady=q_steady)
            forecast_src = f"往年实际位次±{int(PROXY_BAND * 100)}%（代理预测已校正）"
        elif proxy:
            forecast_src = "代理预测（同校同类 peer，本单元无往年历史）"

        tier = tier_of(rank, f)
        # 与默认引擎同一套「冲够得着 / 保不浪费」边界：
        #   冲：预测位次 ≥ 考生位次 / CHASE_FLOOR；保：预测位次 ≤ 考生位次 × MAX_SAFE_RATIO
        _floor = CHASE_FLOOR if chase_floor is None else float(chase_floor)
        _safe = MAX_SAFE_RATIO if max_safe_ratio is None else float(max_safe_ratio)
        if tier == "冲" and f.pred_rank < rank / _floor:
            continue
        if tier == "保" and f.pred_rank > rank * _safe:
            continue
        # 底部防「伪保」：被标保但预测等效分已跌破当年一段线，实测兑现仅 12%–22%，不进主表
        pred_s = score_at(f.pred_rank)
        if tier == "保" and pred_s < line_score:
            patch_counts["pseudo_safe_removed"] += 1
            excluded["below_line_safe"] += 1
            continue
        tier_adjust = None
        # 顶段防断层：仅当稳窗分数跨度 <3 分时，把预测等效分在原稳窗 [s_lo-2, s_hi] 内的非代理候选并入稳档
        if (tier != "稳" and expand_steady and not proxy
                and s_steady_lo - STEADY_DOWN_EXTEND <= pred_s <= s_steady_hi):
            tier = "稳"
            tier_adjust = (f"顶段稳窗仅跨{steady_span}分，按原稳窗分数[{s_steady_lo},{s_steady_hi}]"
                           f"向易侧下延{STEADY_DOWN_EXTEND}分并入")
            patch_counts["steady_expand"] += 1
        prob = _prob_of(rank, f, cal)
        st = _school_tier(cs["is_985"], cs["is_211"], cs["is_dfc"])
        ir = fam_rank[fam.key]
        s_int = INTEREST_POINTS.get(ir, 0.0)
        s_sch = SCHOOL_POINTS.get(st, 0.0)
        pros = _prospect(fam, cs, c.school_id, c.enroll_name or "", disc, first_class)
        hard = any(x.split(":")[0] in HARD_RISK for x in (c.risk_flags or ()))
        rows.append({
            "program_id": c.program_id,
            "school_id": c.school_id,
            "school": cs["name"] or c.school_name,
            "school_tier": st,
            "enroll_level": c.enroll_level,
            "major": c.enroll_name,
            "family": fam.label,
            "family_key": fam.key,
            "interest_rank": ir,
            "city": cs["city"],
            "province": _province_of(cs),
            # 三年「往年实际位次」（2025/2024/2023），缺失为 None（显示「—」），
            # 绝不拿目标年的实际位次冒充往年。
            "rank25": int(prev25) if prev25 else None,
            "rank24": int(prev24) if prev24 else None,
            "rank23": int(prev23) if prev23 else None,
            "pred": round(f.pred_rank),
            "pred_score": pred_s,
            "tier_adjust": tier_adjust,
            "ownership": cs["ownership"],
            "band_lo": round(f.band_lo),
            "band_hi": round(f.band_hi),
            # ★ 档位边界（保/稳分界、稳/冲分界），与 band 口径不同
            "tier_lo": round(f.tier_lo),
            "tier_hi": round(f.tier_hi),
            "prob": round(prob, 3),
            "plan": c.plan_count,
            "tuition": c.tuition,
            "risk_flags": [x for x in (c.risk_flags or ()) if x != "W_NEW_MAJOR"],
            "hard_risk": hard,
            "proxy": proxy,
            "forecast_src": forecast_src,
            # 安全垫 = min(预测位次, 最近一年实际位次)，只认往年真实数据
            "safety": min(round(f.pred_rank), int(latest_prev)) if latest_prev else round(f.pred_rank),
            "tier": tier,
            **pros,
            "score_interest": s_int,
            "score_school": s_sch,
            "score_total": round(s_int + s_sch + pros["score_prospect"], 2),
        })

    # 名额：档位配额（默认冲8/稳34/保38，合计 80）× 兴趣族名额（按兴趣权重），
    # 每个 (档位, 兴趣族) 内按综合分挑；保档每个族再留 SAFE_PER_FAMILY 个名额给
    # 该族最稳的单元（安全垫）。
    q = dict(quota or DEFAULT_QUOTA)
    target = sum(q.get(t, 0) for t in TIERS)      # 目标条数 = 档位配额之和
    caps = dict(per_school or MAX_PER_SCHOOL)
    fam_keys = [f.key for f in fams]
    weights = {fk: FAMILY_WEIGHT.get(fk, 0.1) for fk in fam_keys}
    fam_quota = _largest_remainder(target, weights)
    remain = dict(fam_quota)
    by_tf: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        by_tf.setdefault((r["tier"], r["family_key"]), []).append(r)
    for k in by_tf:
        by_tf[k].sort(key=lambda r: (-r["score_total"], r["rank25"] or 10 ** 9,
                                     r["pred"], r["program_id"]))
    picked: dict[str, list[dict]] = {t: [] for t in TIERS}
    chosen: set[str] = set()
    for t in TIERS:
        cap = caps.get(t, 2)
        per: dict[str, int] = {}
        tier_cap = q.get(t, 0)
        alloc = _largest_remainder(
            tier_cap, {fk: remain[fk] for fk in fam_keys if remain[fk] > 0})
        # 冲档：配额内优先 pred/rank ≥ CHASE_PREFERRED 的「够得着」单元；
        # 该族里够得着的不到名额数才退回全量（仍受引擎 CHASE_FLOOR 硬下限）。
        chase_pref = None
        if t == "冲":
            chase_pref = lambda r: r["pred"] >= rank * CHASE_PREFERRED
        for fk in fam_keys:
            a = alloc.get(fk, 0)
            if a <= 0:
                continue
            cand = [r for r in by_tf.get((t, fk), []) if r["program_id"] not in chosen]
            if chase_pref is not None:
                good = [r for r in cand if chase_pref(r)]
                if len(good) >= a:
                    cand = good
            if t == "保" and a >= 4:
                # 保档：每个族留 SAFE_PER_FAMILY 个名额给该族最稳的单元（安全垫）
                safe_k = min(SAFE_PER_FAMILY, a)
                got = _take(cand, a - safe_k, cap, per)
                ids = {id(r) for r in got}
                rest = sorted((r for r in cand if id(r) not in ids),
                              key=lambda r: (-r["safety"], r["program_id"]))
                got += _take(rest, a - len(got), cap, per)
            else:
                got = _take(cand, a, cap, per)
            picked[t].extend(got)
            chosen.update(r["program_id"] for r in got)
            remain[fk] -= len(got)
        # 本档还有空位：从仍有名额的兴趣族里按综合分补（如互联网金融候选不足）
        gap = tier_cap - len(picked[t])
        if gap > 0:
            spare = [r for r in rows if r["tier"] == t and r["program_id"] not in chosen
                     and remain.get(r["family_key"], 0) > 0]
            spare.sort(key=lambda r: (-r["score_total"], r["rank25"] or 10 ** 9,
                                      r["pred"], r["program_id"]))
            got = _take(spare, gap, cap, per)
            picked[t].extend(got)
            chosen.update(r["program_id"] for r in got)
            for r in got:
                remain[r["family_key"]] -= 1
        # 还有空位且各族名额已用完（如互联网金融候选不足）：不限兴趣族按综合分补满
        gap = tier_cap - len(picked[t])
        if gap > 0:
            spare = [r for r in rows if r["tier"] == t and r["program_id"] not in chosen]
            spare.sort(key=lambda r: (-r["score_total"], r["rank25"] or 10 ** 9,
                                      r["pred"], r["program_id"]))
            got = _take(spare, gap, cap, per)
            picked[t].extend(got)
            chosen.update(r["program_id"] for r in got)
    total = sum(len(v) for v in picked.values())
    # 某一档候选不足（如地域收窄后冲档不够 8 个）：缺口从保→稳→冲补满，
    # 补不到目标条数就如实少给（宁缺勿滥，不拿不符合条件的单元凑数）。
    if total < target:
        for t in ("保", "稳", "冲"):
            need = target - sum(len(v) for v in picked.values())
            if need <= 0:
                break
            per: dict[str, int] = {}
            for r in picked[t]:
                per[r["school_id"]] = per.get(r["school_id"], 0) + 1
            spare = [r for r in rows if r["tier"] == t and r["program_id"] not in chosen]
            spare.sort(key=lambda r: (-r["score_total"], r["rank25"] or 10 ** 9,
                                      r["pred"], r["program_id"]))
            got = _take(spare, need, caps.get(t, 2), per)
            picked[t].extend(got)
            chosen.update(r["program_id"] for r in got)
    total = sum(len(v) for v in picked.values())
    # 档内排序：冲/稳按综合分；保档前段综合分 + 末位安全垫
    ordered: list[dict] = []
    for t in ("冲", "稳"):
        ordered.extend(sorted(picked[t], key=lambda r: (-r["score_total"], r["rank25"] or 10 ** 9,
                                                        r["pred"], r["program_id"])))
    ordered.extend(_order_safe_tail(picked["保"], tail_safe))
    for i, r in enumerate(ordered, 1):
        r["no"] = i
        r["prob_pct"] = round(r["prob"] * 100)

    def tally(key: str) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in ordered:
            out[r[key]] = out.get(r[key], 0) + 1
        return out

    # 目标条数：档位配额之和（界面允许调冲/稳/保，合计应为 80）
    target = sum(q.get(t, 0) for t in TIERS)
    shortfall: dict[str, Any] = {"target": target, "actual": total}
    if total < target:
        # 说清为什么不够：地域太窄 / 兴趣族候选不足 / 某档候选不足
        reasons: list[str] = []
        if excluded["region"]:
            reasons.append(f"因地域限制排除 {excluded['region']} 个单元")
        if excluded["major"]:
            reasons.append(f"不属于所选兴趣专业族排除 {excluded['major']} 个")
        tier_pool = {t: sum(1 for r in rows if r["tier"] == t) for t in TIERS}
        for t in TIERS:
            if tier_pool[t] < q.get(t, 0):
                reasons.append(f"{t}档候选只有 {tier_pool[t]} 个（配额 {q.get(t, 0)}）")
        if len(rows) < target:
            reasons.append(f"通过全部筛选的候选单元仅 {len(rows)} 个")
        shortfall["reasons"] = reasons
        shortfall["tier_pool"] = tier_pool
    else:
        shortfall["reasons"] = []
        shortfall["tier_pool"] = {t: sum(1 for r in rows if r["tier"] == t) for t in TIERS}

    admission = assess_admission(ordered, q, target, total)
    shortfall["non_chong"] = admission["non_chong"]
    shortfall["nonproxy_bao"] = admission["nonproxy_bao"]
    shortfall["level"] = admission["level"]

    supplement: list[dict] = []
    supp_full_counts = {k: 0 for k in SUPP_LEVELS}
    if include_supplement:
        supplement, supp_full_counts = _build_supplement(
            con, rank=rank, pool=pool, cal=cal, schools=schools,
            disc=disc, first_class=first_class, hist=hist,
            fams=fams, fam_rank=fam_rank, provs=provs, cts=cts, narrow=narrow,
            score_at=score_at, line_score=line_score, exclude_ids=set(chosen),
            year=year, batch=batch)

    return {
        "year": year, "batch": batch, "rank": rank,
        "subjects": list(subs), "gender": gender or "",
        "interests": [f.label for f in fams],
        "provinces": sorted(provs), "cities": sorted(cts),
        "total": total, "quota": q, "caps": caps,
        "family_quota": fam_quota,
        "family_weights": weights,
        "summary": {
            "by_tier": {t: sum(1 for r in ordered if r["tier"] == t) for t in TIERS},
            "by_family": tally("family"),
            "by_family_quota": {FAMILY_BY_KEY[k].label: v for k, v in fam_quota.items()},
            "by_school_tier": tally("school_tier"),
            "by_city": dict(sorted(tally("city").items(), key=lambda kv: -kv[1])),
            "school_count": len({r["school_id"] for r in ordered}),
            "candidate_count": len(rows),
            "shortfall": shortfall,
            "admission": admission,
            "hard_risk_count": sum(1 for r in ordered if r["hard_risk"]),
        },
        "admission": admission,
        "tier_patch": {
            "candidate_score": cand_score, "line_score": line_score,
            "steady_score_lo": s_steady_lo, "steady_score_hi": s_steady_hi,
            "steady_span": steady_span, "steady_span_trigger": STEADY_SPAN_TRIGGER,
            "steady_down_extend": STEADY_DOWN_EXTEND,
            "expand_steady": expand_steady, **patch_counts,
        },
        "supplement": supplement,
        "supplement_meta": SUPP_META,
        "supplement_full_counts": supp_full_counts,
        "excluded": excluded,
        "weights": WEIGHTS,
        "rows": ordered,
    }


# ---------------------------------------------------------------------------
# 自然语言描述 → 结构化条件（规则解析，不依赖外部模型）
# ---------------------------------------------------------------------------
_ALL_SUBJECTS = ("物理", "化学", "生物", "思想政治", "历史", "地理", "技术")
_SUBJ_SHORT = {"物": "物理", "化": "化学", "生": "生物", "政": "思想政治",
               "史": "历史", "地": "地理", "技": "技术"}
_ALL_CITIES = ("北京", "上海", "天津", "重庆", "广州", "深圳", "西安", "成都", "武汉",
               "南京", "杭州", "苏州", "宁波", "温州", "合肥", "长沙", "厦门", "青岛",
               "大连", "哈尔滨", "长春", "沈阳", "济南", "郑州", "福州", "南昌", "昆明",
               "贵阳", "兰州", "太原", "石家庄", "南宁", "海口")
_INTEREST_WORDS = ("计算机", "大数据", "人工智能", "互联网金融", "临床医学")


def parse_description(text: str) -> dict[str, Any]:
    """把「2026年考生，物理化学技术，位次5800，女生，对计算机…感兴趣，不想离家太远，
    北京西安成都广州可以考虑」这类描述解析成结构化条件。

    只做**规则抽取**：抽不到的字段留空，由界面让用户补，不猜。
    """
    s = (text or "").strip()
    out: dict[str, Any] = {
        "rank": None, "subjects": [], "gender": "", "interests": [],
        "regions": [], "cities": [], "provinces": [], "notes": [],
    }
    if not s:
        return out

    # 位次
    m = (re.search(r"位次\s*(?:为|是|在|约|大约|大概)?\s*(\d{2,6})", s)
         or re.search(r"排名\s*(?:为|是|在|约|大约|大概)?\s*(\d{2,6})", s)
         or re.search(r"全省\s*(?:第)?\s*(\d{2,6})\s*名", s)
         or re.search(r"(\d{3,6})\s*名(?:左右|上下|以内|左右)?", s))
    if m:
        out["rank"] = int(m.group(1))
    m = re.search(r"(\d{3})\s*分", s)
    if m:
        out["score"] = int(m.group(1))

    # 选考科目：先认全称，再认「物化技」这类连写缩写
    subs = [x for x in _ALL_SUBJECTS if x in s]
    if not subs:
        for run in re.findall(r"[物化生政史地技]{2,3}", s):
            subs = []
            for ch in run:
                v = _SUBJ_SHORT[ch]
                if v not in subs:
                    subs.append(v)
            if len(subs) >= 2:
                break
    out["subjects"] = subs

    # 性别
    if re.search(r"女生|女孩|女考生|性别[:：]?\s*女|\b女\b", s):
        out["gender"] = "女"
    elif re.search(r"男生|男孩|男考生|性别[:：]?\s*男|\b男\b", s):
        out["gender"] = "男"

    # 兴趣专业：取含「感兴趣/兴趣/喜欢/想学/意向」的分句
    seg = None
    for part in re.split(r"[。；;\n]", s):
        if re.search(r"感兴趣|兴趣|喜欢|想学|意向|偏好", part):
            seg = part
            break
    if seg:
        seg = re.sub(r"^.*?对", "", seg) if "对" in seg else seg
        seg = re.split(r"感兴趣|有兴趣|比较喜欢|喜欢|（|\(|已经按|按兴趣", seg)[0]
        for name in sorted(_INTEREST_WORDS, key=len, reverse=True):
            if name in seg and name not in out["interests"]:
                out["interests"].append(name)
        # 按出现位置重排，保留用户写的优先级
        out["interests"].sort(key=lambda x: seg.find(x))
    if not out["interests"]:
        found = [n for n in _INTEREST_WORDS if n in s]
        out["interests"] = sorted(found, key=lambda x: s.find(x))

    # 地域：近程词 + 城市名 + 省份名
    if re.search(r"离家(太)?远|离家近|不想出省|省内|留在浙江|浙江(省)?内|长三角|江浙沪", s):
        out["regions"].append("near")
        out["provinces"].extend(["浙江", "上海", "江苏"])
    for c in _ALL_CITIES:
        if c in s and c not in out["cities"]:
            out["cities"].append(c)
    for p in ("浙江", "江苏", "上海"):
        if p in s and p not in out["provinces"]:
            out["provinces"].append(p)
    out["provinces"] = list(dict.fromkeys(out["provinces"]))
    return out


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------
def _selftest(db: str = "data/gaokao.db") -> None:  # pragma: no cover
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    r = recommend(con, rank=5800, subjects=("物理", "化学", "技术"), gender="女",
                  interests=["计算机", "大数据", "人工智能", "互联网金融", "临床医学"],
                  provinces=NEAR_PROVINCES, cities=FAR_CITIES)
    print(r["summary"], r["excluded"])
    for x in r["rows"][:5] + r["rows"][-3:]:
        print(x["no"], x["tier"], x["school"], x["major"], x["city"], x["score_total"])


if __name__ == "__main__":  # pragma: no cover
    _selftest()
