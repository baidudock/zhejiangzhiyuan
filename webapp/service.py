"""Web 应用的服务层：把 80 志愿引擎包成可调用的接口。

设计原则（很重要）：
  **不重算引擎已经算过的东西。**
  概率、档位、位次预测全部来自 etl/volunteer_plan.py 的 build_plan，
  前端拿到的每个数字都是引擎落库的快照（vol_plan_slot）。

  理由：编排算法里有一堆反直觉的规则（档内排序方向、概率零点、
  末位安全网）。一旦在 API 层"顺手重算一遍"，两套口径必然漂移，
  而且漂移是静默的 —— 家长看到的表和实际志愿顺序不一致。
  所以这里只做三件事：**调引擎 → 落库 → 读回**。

数据库直连 sqlite3，不引 ORM —— 与 etl/ 现有代码风格一致，
避免 SQLAlchemy 的 lazy load 在大表上把 80 个槽位的查询拖垮。
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools"))

from volunteer_pool import Profile, build_pool  # noqa: E402
import plan_export  # noqa: E402
from plan_boundary import boundary_notes  # noqa: E402
from volunteer_plan import build_plan, save_plan  # noqa: E402
import line_units  # noqa: E402

# 就业指标展示门槛：同一学校同一指标至少要有这么多个专业有值，
# 才允许出现在页面上。1 个专业构不成任何可比性，展示即误导。
MIN_EMPLOYMENT_SAMPLES = 3


def _headcount(source_line: str | None) -> int:
    """从抽取原文里取该行的「毕业生总数」，用于同组去重时选代表行。

    抽取器把「同专业不同学院/校区」拆成多行时，唯一能区分它们的就是人数：
    `软件工程 77 130 1 34 18 260 50.00% 93.08%`（130 人）与
    `软件工程 2 4 6 66.67% 100.00%`（6 人）是两条真实记录。
    取百分比之前、专业名之后的数字里最大的那个作为总人数。
    解析不出时返回 -1，保证它在比较中永远输给能解析出的行。
    """
    if not source_line:
        return -1
    m = re.search(r"\d+(?:\.\d+)?%", source_line)
    head = source_line[:m.start()] if m else source_line
    nums = [int(x) for x in re.findall(r"\d+", head)]
    return max(nums) if nums else -1

# 体检条件的「俗称 → 标准 key」映射（前端下拉用中文，引擎要标准 key）。
# 口径与 etl/physical_fingerprint.py 的 ALIASES 一致。
PHYSICAL_OPTIONS: list[dict[str, Any]] = [
    {"key": "color_weak", "label": "色弱（轻度色觉异常）", "value": 1},
    {"key": "color_blind", "label": "色盲", "value": 1},
    {"key": "heart_disease", "label": "心脏病", "value": 1},
    {"key": "hepatitis_abnormal_liver", "label": "乙肝 / 肝功能异常", "value": 1},
    {"key": "epilepsy_psychosis", "label": "癫痫 / 精神病史", "value": 1},
    {"key": "tuberculosis_active", "label": "结核病（活动期）", "value": 1},
    {"key": "corrected_800", "label": "矫正视力不足 4.8（高度近视）", "value": 800},
    {"key": "corrected_400", "label": "矫正视力不足 5.0", "value": 400},
    {"key": "naked_eye_50", "label": "裸眼视力低于 5.0", "value": 5.0},
    {"key": "naked_eye_48", "label": "裸眼视力低于 4.8", "value": 4.8},
    {"key": "limb_disability", "label": "肢体残疾", "value": 1},
    {"key": "strabismus", "label": "斜视", "value": 1},
    {"key": "hearing_loss", "label": "听力问题", "value": 1},
]

SUBJECT_OPTIONS = ["物理", "化学", "生物", "思想政治", "历史", "地理", "技术"]

# 一分一段的 category 取值
SCORE_RANK_CATEGORY = "普通类"


def connect() -> sqlite3.Connection:
    """开一个只读友好的连接。"""
    con = sqlite3.connect(DB, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


# --------------------------------------------------------------------------
# 分数 ↔ 位次
# --------------------------------------------------------------------------
def score_to_rank(con: sqlite3.Connection, year: int, score: int,
                  category: str = SCORE_RANK_CATEGORY) -> dict[str, Any]:
    """分数 → 位次。

    一分一段表的 cumulative 是「分数 ≥ 该分的累计人数」，也就是位次。
    考生分数落在某个分数段里时，取该分数的累计人数（这是官方口径）。

    注意：表中 score 是离散的（只有实际有考生的分数才有行），
    考生报的分数若不在表里，取**不高于该分的最近一行**。
    """
    row = con.execute(
        """SELECT score, count_at_score, cumulative FROM admit_score_rank
           WHERE year = ? AND category = ? AND score <= ?
           ORDER BY score DESC LIMIT 1""",
        (year, category, score)).fetchone()
    if row is None:
        return {"score": score, "rank": None, "message": f"{year} 年没有 {score} 分的位次数据"}

    # 若考生分数高于表内最高分，位次比最高分还靠前
    top = con.execute(
        """SELECT score, cumulative FROM admit_score_rank
           WHERE year = ? AND category = ? ORDER BY score DESC LIMIT 1""",
        (year, category)).fetchone()
    if top and score > top["score"]:
        return {"score": score, "rank": 1,
                "message": f"分数高于 {year} 年一分一段表最高分 {top['score']}，按第 1 名计"}

    return {
        "score": score,
        "rank": row["cumulative"],
        "table_score": row["score"],
        "message": "" if row["score"] == score
                   else f"{score} 分无精确记录，取不高于该分的最近分数 {row['score']} 的位次",
    }


def rank_to_score(con: sqlite3.Connection, year: int, rank: int,
                  category: str = SCORE_RANK_CATEGORY) -> dict[str, Any]:
    """位次 → 分数（用于家长只知道自己位次的情况）。"""
    row = con.execute(
        """SELECT score, cumulative FROM admit_score_rank
           WHERE year = ? AND category = ? AND cumulative >= ?
           ORDER BY cumulative ASC LIMIT 1""",
        (year, category, rank)).fetchone()
    if row is None:
        return {"rank": rank, "score": None, "message": f"{year} 年没有该位次对应的分数"}
    return {"rank": rank, "score": row["score"], "message": ""}


# --------------------------------------------------------------------------
# 方案生成
# --------------------------------------------------------------------------
def _split_csv(s: str | None) -> list[str]:
    return [x.strip() for x in (s or "").split(",") if x.strip()]


def build_and_save(profile: Profile, plan_id: str | None = None) -> dict[str, Any]:
    """调引擎生成方案并落库，返回方案概要。

    plan_id 缺省用「段位-位次-选考-体检指纹-偏好指纹」拼一个可读且可复现的 id，
    同一个条件重复生成会覆盖同一个方案（引擎的 save_plan 是幂等的）。

    ★ 为什么必须带偏好指纹（2026-12-10）：
      旧 id 只编码「年/段/位次/选考/体检」。偏好此前**完全无效**，
      所以两个偏好不同的画像撞同一个 id 也没有可见后果。
      偏好真正参与挑选之后，同样的 id 就意味着「后生成的方案覆盖先生的」，
      家长看到的是别人（或自己上一次）的偏好结果 —— 静默的数据丢失。
      偏好非空时追加 `-p<8位哈希>`：可复现（同偏好同哈希）、不碰撞、
      且不会把长中文塞进 URL 与文件名。
    """
    con = connect()
    try:
        plan = build_plan(con, profile)
        if plan_id is None:
            phys = "-".join(f"{k}{v}" for k, v in sorted((profile.physical or {}).items()))
            plan_id = (f"web-{profile.year}-{profile.segment}-{profile.rank_c}"
                       f"-{''.join(profile.subjects)[:6]}"
                       + (f"-{phys}" if phys else "")
                       + _pref_fingerprint(profile))
        save_plan(con, plan, plan_id=plan_id)
        return plan_overview(plan_id) or {}
    finally:
        con.close()


def _pref_fingerprint(profile: Profile) -> str:
    """偏好指纹后缀；无偏好时返回空串，保证旧 id 完全不变。"""
    parts = [
        "ps:" + "|".join(profile.prefer_schools or ()),
        "pm:" + "|".join(profile.prefer_majors or ()),
        "as:" + "|".join(profile.avoid_schools or ()),
        "am:" + "|".join(profile.avoid_majors or ()),
        "lv:" + "|".join(profile.levels or ()),
        "tc:" + str(profile.tuition_cap or ""),
    ]
    blob = "\x1f".join(parts)
    if not any(p.split(":", 1)[1] for p in parts[:4]) and not profile.tuition_cap:
        return ""
    return "-p" + hashlib.sha1(blob.encode("utf-8")).hexdigest()[:8]


def plan_overview(plan_id: str) -> dict[str, Any] | None:
    """方案概要（不含槽位明细）。"""
    con = connect()
    try:
        row = con.execute(
            "SELECT * FROM v_vol_plan_overview WHERE plan_id = ?", (plan_id,)).fetchone()
        if row is None:
            return None
        head = dict(row)
        prof = con.execute(
            "SELECT * FROM vol_candidate_profile WHERE profile_id = ?", (plan_id,)).fetchone()
        head["profile"] = dict(prof) if prof else {}
        # G-23p：二段分档边界提示。只根据**落库的画像**说明数据事实，
        # 不重算概率/档位/位次（见文件头铁律）。独立字段，不与生成时的
        # 分数换算 notes 混在一起，避免 build_and_save 覆盖它。
        head["boundary_notes"] = boundary_notes(head["profile"])
        # rule_json 是 JSON 字符串，解开给前端
        try:
            head["rule"] = json.loads(head.get("rule_json") or "{}")
        except (ValueError, TypeError):
            head["rule"] = {}
        head.pop("rule_json", None)
        return head
    finally:
        con.close()


def site_badges(con: sqlite3.Connection) -> dict[str, str]:
    """G-WEB 轻量来源徽章：verified=已自证 / pending=线索待核验 / 缺省=无收录。

    搜索结果与方案槽位共用这一套口径，避免两处判据不一致。
    rejected（已拒收）与无收录同等对待——前端不展示为可用入口。
    """
    return {
        sid: ("verified" if verify == "verified" else "pending")
        for sid, verify in con.execute(
            "SELECT school_id, website_verify FROM core_school "
            "WHERE website IS NOT NULL")
    }


def plan_slots(plan_id: str) -> list[dict[str, Any]]:
    """方案槽位明细（读引擎落库的快照，不重算）。

    取数逻辑复用 `tools/plan_export.fetch` —— 导出与网页必须是**同一套**口径，
    否则会出现「网页看到的」和「下载下来的」不一致（本项目踩过的坑）。
    该函数内部用两步查避开 141,462 行的 `v_program_gate_all` 整份物化
    （详见其 docstring：3.28s → 0.42s）。
    """
    con = connect()
    try:
        # fetch 返回 ((head, rows), prof) —— 必须解两层，否则 rows 拿到的是 prof
        (_, rows), _prof = plan_export.fetch(con, plan_id)
        badges = site_badges(con)
        for s in rows:
            s["physical_decision_cn"] = PHYSICAL_DECISION_CN.get(
                s.get("physical_decision") or "pass", s.get("physical_decision") or "")
            s["site_badge"] = badges.get(s.get("school_id"), "none")
        return rows
    finally:
        con.close()


def _segment_of(con: sqlite3.Connection, plan_id: str) -> str | None:
    r = con.execute("SELECT segment FROM vol_plan WHERE plan_id = ?", (plan_id,)).fetchone()
    return r[0] if r else None


def list_plans(limit: int = 50) -> list[dict[str, Any]]:
    con = connect()
    try:
        rows = con.execute(
            """SELECT plan_id, target_year, segment, declared_slots, actual_slots,
                      n_chase, n_steady, n_safe, n_schools,
                      prob_min, prob_max, pred_min, pred_max, created_at
                 FROM v_vol_plan_overview ORDER BY created_at DESC, plan_id LIMIT ?""",
            (limit,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        con.close()


# --------------------------------------------------------------------------
# 单个招生单元的详情（家长点进去看"这个专业到底什么情况"）
# --------------------------------------------------------------------------
def program_detail(program_id: str, batch: str | None = None,
                   year: int | None = None) -> dict[str, Any] | None:
    """招生单元详情：历年投档线 + 风险门字段。

    这里的历年投档线**按 lineage_key** 关联 —— 同一个专业改名、
    合并招生代码后仍是同一个「血缘」，这样跨年趋势才连得起来。

    ★ batch/year 必须能显式指定：同一 program_id 可能同时有一段（压线、
      位次未公布）和二段（有位次）两条记录。不带 batch 时旧查询会任意取
      一行，家长从压线清单点进去却看到另一段的预测位次 —— 这是静默串段。
    """
    extra = ""
    args: list[Any] = [program_id]
    if year is not None:
        extra += " AND v.year = ?"
        args.append(year)
    if batch is not None:
        extra += " AND v.batch = ?"
        args.append(batch)
    con = connect()
    try:
        base = con.execute(
            f"""SELECT v.*, g.match_type AS charter_match, g.subject_min,
                      g.language_limit, g.language_free, g.gender_limit, g.gender_free,
                      ps.program_language_limit, ps.program_gender_lock,
                      ps.program_scope_text,
                      g.physical_limit, g.physical_ref, g.physical_advice,
                      g.tuition AS school_tuition, g.campus AS school_campus_raw,
                      f.tuition_lo, f.tuition_hi,
                      l.province, l.city, l.campus_name,
                      g.source_url AS charter_url,
                      sr.req_text, sr.req_mode, sr.subjects AS req_subjects
                 FROM v_program_line v
                 LEFT JOIN v_charter_gate g
                        ON g.school_id = v.school_id
                       AND g.year = (SELECT MAX(g2.year) FROM v_charter_gate g2
                                      WHERE g2.school_id = v.school_id)
                 LEFT JOIN v_program_scoped_gate ps ON ps.program_id = v.program_id
                 LEFT JOIN school_fee_range f
                        ON f.school_id = v.school_id AND f.year = v.year
                 LEFT JOIN school_location l
                        ON l.school_id = v.school_id AND l.year = v.year
                 LEFT JOIN core_subject_req sr ON sr.req_id = v.subject_req_id
                WHERE v.program_id = ? {extra}
                GROUP BY v.program_id, v.batch""",
            args).fetchone()
        if base is None:
            # 压线单元（投档分=批次线、位次未公布）被 v_program_line 整层过滤。
            # 不是「不存在」：要能点开，但只能讲事实，不给位次/预测/把握度。
            return line_units.line_only_detail(con, program_id)
        detail = dict(base)

        # G-WEB 院校官网三入口（2026-12-12）。
        # ★ website_verify 必须原样透出，前端据此区分「已自证 / 待核验」。
        #   unverified 表示线索尚未回源确认，不是「已验证」，更不是错误；
        #   绝不能在这里把它改写成 yes/ok 之类的肯定值。
        site = con.execute(
            """SELECT website, admission_url, career_url,
                      website_verify, website_source, website_checked_at
                 FROM core_school WHERE school_id = ?""",
            (detail.get("school_id"),)).fetchone()
        detail["school_site"] = dict(site) if site else None

        # D 级社会评价标签（软科/校友会）。物理分表 + CHECK 约束禁止入引擎。
        # ★ 必须原样透出 authority_level/is_official/use_in_engine，
        #   前端据此显著标注「非官方」，不得在此改写成官方口径。
        rep = con.execute(
            """SELECT label_type, provider, rank_no, score, year, source_url,
                      authority_level, is_official, use_in_engine, note
                 FROM ref_school_reputation
                WHERE school_id = ?
                ORDER BY year DESC, rank_no ASC""",
            (detail.get("school_id"),)).fetchall()
        detail["reputation_labels"] = [dict(r) for r in rep]

        # 历年投档线（同血缘）
        hist = con.execute(
            """SELECT a.year, a.batch, a.min_score, a.min_rank, a.avg_score,
                      a.plan_count, a.admit_count
                 FROM admit_record a
                 JOIN core_program p ON p.program_id = a.program_id
                WHERE p.lineage_key = ?
                ORDER BY a.year DESC, a.batch""",
            (detail.get("lineage_key"),)).fetchall()
        detail["history"] = [dict(r) for r in hist]

        # 历年投档线（同一 program_id，更严格）
        own = con.execute(
            """SELECT year, batch, min_score, min_rank, avg_score,
                      plan_count, admit_count
                 FROM admit_record WHERE program_id = ?
                ORDER BY year DESC, batch""",
            (program_id,)).fetchall()
        detail["own_history"] = [dict(r) for r in own]

        # 位次预测（必须带 batch：一段 / 二段各自独立预测，
        # 只按 year+lineage 取会拿到另一段的预测 —— 两段位次量级差一个量级）
        fc = con.execute(
            """SELECT * FROM vol_rank_forecast
                WHERE target_year = ? AND batch = ? AND lineage_key = ?""",
            (detail.get("year"), detail.get("batch"), detail.get("lineage_key"))).fetchone()
        detail["forecast"] = dict(fc) if fc else None
        if fc is None:
            # 不是查错了，而是**该招生单元当年新设**（没有历史投档线可预测）。
            # 家长看到「无预测」会以为是系统坏了，所以把原因写清楚。
            detail["forecast_note"] = (
                "该招生单元为本年度新设，无历史投档线可供预测，"
                "参考价值以当年实际投档为准"
                if len(detail.get("own_history") or []) <= 1
                else "暂无可用的位次预测记录"
            )
        else:
            detail["forecast_note"] = ""

        # 就业画像（专业级）
        # ref_major_employment 用 major_name 关联，不是 base_name ——
        # core_program.base_name 是去括号后的专业基数名，两者口径不同。
        #
        # ★ 必须限定本校（m.school_id = p.school_id）。
        #   旧实现只按 major_name 匹配，导致「计算机科学与技术」把 15 所学校的
        #   数据混在一起展示给用户，且不带校名，属于严重误导。
        #   全表 78.8% 的行落在跨校同名专业里，不限定学校就等于串数据。
        #
        # ★ 已隔离行（note 带 [QUARANTINED]）不得展示：它们未通过权威源核验。
        # ★ 已覆盖行（note 带 [SUPERSEDED]）也不展示：它们是同一张表里被
        #   学院行/实验班行拆出来的更细切片（3 人 100% vs 72 人 97.22%），
        #   保留代表行即可，否则同一指标会并排出现两个不同的数。
        #
        # ★ 层次必须与招生层次对齐（2026-12-15 修正）：
        #   硕士专业名与在浙本科招生专业常常同名（「计算机科学与技术」
        #   「法学」「学前教育」…），旧实现不筛层次，50 个本科招生专业页面
        #   会把研究生的毕业去向落实率当成自己的数据展示，其中 12 个专业
        #   **只有**研究生数据 —— 页面等于在拿硕士就业画像冒充本科。
        #   本科招生单元只接受「本科生/全体」，专科只接受「专科生/全体」。
        emp = con.execute(
            """SELECT m.* FROM ref_major_employment m
                JOIN core_program p ON p.program_id = ?
                WHERE m.major_name = p.base_name
                  AND m.school_id  = p.school_id
                  AND (
                        (p.enroll_level = '专科'
                         AND m.level_scope IN ('专科生', '全体'))
                     OR (coalesce(p.enroll_level, '') <> '专科'
                         AND m.level_scope IN ('本科生', '全体'))
                      )
                  AND coalesce(m.note, '') NOT LIKE '%[QUARANTINED]%'
                  AND coalesce(m.note, '') NOT LIKE '%[SUPERSEDED]%'""",
            (program_id,)).fetchall()
        emp = [dict(r) for r in emp]

        # ★ 同专业同指标同层次去重。
        #   抽取器会把「同专业不同学院/校区」拆成多行（如软件工程 130 人 93.08%
        #   与 6 人 100.00% 并存），不分层次时本科/研究生也会混在一起。
        #   展示层按 (指标, 层次) 分组，取样本量最大的一条 —— 6 人的 100%
        #   不具代表性，用它覆盖 130 人的 93.08% 就是误导。
        #
        # ★ 但「样本量最大」只能在**最新届次内部**比较。
        #   只按样本量选会拿旧年份盖住新年份：嘉兴南湖学院 工商管理
        #   2023 届（第三方转载 96.67%）与 2025 届（校方原件 98.00%）并存时，
        #   旧行因为样本量大而被选中，用户看到的是两年前的数据。
        #   所以排序键是 (届次, 样本量)，届次优先。
        picked: dict[tuple, dict] = {}
        for e in emp:
            k = (e["metric_code"], e.get("level_scope") or "")
            prev = picked.get(k)
            if prev is None or (
                    (e.get("grad_year") or 0), _headcount(e.get("source_line"))
            ) > (
                    (prev.get("grad_year") or 0), _headcount(prev.get("source_line"))
            ):
                picked[k] = e
        emp = list(picked.values())

        # ★ 交叉验证标注，而不是隐藏。
        #   744 个 (校, 专业) 只有 1 种指标，隐藏它们等于让绝大多数专业
        #   变成「无就业数据」——信息量反而更低。正确做法是如实展示，
        #   同时标明「本专业仅 1 项指标、无交叉验证」，把判断权交给用户。
        #
        #   真正必须隐藏的是「全校只有 1 个专业有值」的指标：那连本校
        #   内部都构不成比较，等同于单点噪声（与校级 avg_monthly_salary
        #   仅剩 1 校同理）。
        #
        #   ★ 门槛必须在**全校范围**统计。上面的查询只取回本专业的行，
        #     若在本结果集里数，分母永远是「本专业有几个指标」，
        #     必然小于门槛，导致所有就业数据被静默清空。
        #   ★ 层次筛选与上面保持一致：本科专业页面的「全校样本量」
        #     不能把研究生的专业数算进来，否则门槛被另一层的数据撑开，
        #     出现「本专业只有研究生数据却按全校本科样本量放行」的倒挂。
        school_wide = {
            r[0]: r[1] for r in con.execute(
                """SELECT m.metric_code, count(DISTINCT m.major_name)
                     FROM ref_major_employment m
                     JOIN core_program p ON p.program_id = ?
                    WHERE m.school_id = p.school_id
                      AND (
                            (p.enroll_level = '专科'
                             AND m.level_scope IN ('专科生', '全体'))
                         OR (coalesce(p.enroll_level, '') <> '专科'
                             AND m.level_scope IN ('本科生', '全体'))
                          )
                      AND coalesce(m.note, '') NOT LIKE '%[QUARANTINED]%'
                      AND coalesce(m.note, '') NOT LIKE '%[SUPERSEDED]%'
                    GROUP BY m.metric_code""",
                (program_id,))
        }
        shown = [e for e in emp
                 if school_wide.get(e["metric_code"], 0) >= MIN_EMPLOYMENT_SAMPLES]
        for e in shown:
            e["single_source"] = len(shown) == 1
        detail["employment"] = shown
        detail["employment_suppressed"] = len(emp) - len(shown)

        # ★ 区分「本专业无数据」与「全校无数据」。
        #   两者在页面上必须说不同的话：前者是「该专业未单独公布」，
        #   后者是「该校就业数据尚未采集/待核验」。混成一句「暂无数据」，
        #   用户会以为是学校不就业，或者以为系统坏了。
        school_has_any = con.execute(
            """SELECT 1 FROM ref_major_employment m
                JOIN core_program p ON p.program_id = ?
                WHERE m.school_id = p.school_id
                  AND (
                        (p.enroll_level = '专科'
                         AND m.level_scope IN ('专科生', '全体'))
                     OR (coalesce(p.enroll_level, '') <> '专科'
                         AND m.level_scope IN ('本科生', '全体'))
                      )
                  AND coalesce(m.note, '') NOT LIKE '%[QUARANTINED]%'
                  AND coalesce(m.note, '') NOT LIKE '%[SUPERSEDED]%'
                LIMIT 1""",
            (program_id,)).fetchone() is not None
        detail["employment_state"] = (
            "ok" if shown
            else "program_missing" if school_has_any
            else "school_missing"
        )
        return detail
    finally:
        con.close()


# --------------------------------------------------------------------------
# 搜索：按院校名 / 专业名查招生单元
# --------------------------------------------------------------------------
def search_programs(keyword: str, year: int = 2026, batch: str = "一段",
                    limit: int = 50) -> list[dict[str, Any]]:
    """按院校名或专业名模糊搜索招生单元。"""
    con = connect()
    try:
        rows = con.execute(
            """SELECT v.program_id, v.school_id, v.school_name, v.enroll_name,
                      v.enroll_level, v.min_score, v.min_rank, v.plan_count,
                      v.min_rank AS last_rank, v.year, v.batch,
                      sr.req_text AS subject_req
                 FROM v_program_line v
                 LEFT JOIN core_subject_req sr ON sr.req_id = v.subject_req_id
                WHERE v.year = ? AND v.batch = ?
                  AND (v.school_name LIKE ? OR v.enroll_name LIKE ?)
                GROUP BY v.program_id, v.batch
                ORDER BY v.min_rank ASC LIMIT ?""",
            (year, batch, f"%{keyword}%", f"%{keyword}%", limit)).fetchall()
        badges = site_badges(con)
        out = []
        for r in rows:
            d = dict(r)
            d["site_badge"] = badges.get(d.get("school_id"), "none")
            out.append(d)
        return out
    finally:
        con.close()


def data_stats() -> dict[str, Any]:
    """数据资产概览（首页展示）。"""
    con = connect()
    try:
        def one(sql: str, *a) -> int:
            return con.execute(sql, a).fetchone()[0]

        years = [r[0] for r in con.execute(
            "SELECT DISTINCT year FROM admit_record ORDER BY year DESC")]
        return {
            "schools": one("SELECT COUNT(*) FROM core_school"),
            "programs": one("SELECT COUNT(*) FROM core_program"),
            "admit_records": one("SELECT COUNT(*) FROM admit_record"),
            "charters": one("SELECT COUNT(*) FROM school_charter"),
            "forecasts": one("SELECT COUNT(*) FROM vol_rank_forecast WHERE target_year=2026"),
            "plans": one("SELECT COUNT(*) FROM vol_plan"),
            "years": years,
        }
    finally:
        con.close()


# --------------------------------------------------------------------------
# 方案对比
#
# 为什么不能「按闸门归因」了事（这是本节最重要的一条）：
#
# 最初的设计是「把差异逐个归到某道闸门（选考/体检/偏好）」，听起来最讲道理，
# 但实测直接否掉了它。同一位考生（位次 20000、2026 一段）：
#     物化生 vs 物化技   → 80 个槽位只重合 36 个
#     仅 A 独有的 44 个 → **43 个仍在 B 的候选池里**（只是没抢到槽位），
#                          真正被闸门排除的只有 1 个（SUBJECT_MISS）
#     仅 B 独有的 44 个 → 被 A 的池排除的有 0 个
# 也就是说，按闸门归因会把 44 个差异里的 43 个解释错（98%）。
# 真实机制是**槽位竞争挤出**：池子足够大，但只有 80 个位置。
#
# 第二个实测结论：**位次比选考重要得多**。
#     位次 20000 vs 20001 → 80 个槽位完全一致
#     位次 20000 vs 23000 → 只重合 2 个
# 所以对比页必须把「位次变了」放在第一位解释，而不是把差异都算给选考。
#
# 第三个：**体检条件不改变任何槽位**。
#     物化生 vs 物化生+色弱 → 80/80 完全一致，0 个差异；
#     但有 11 个槽位的风险标注从「无限制」变成「有退档风险」。
# 这与「体检只降级不排除」的铁律一致，因此体检差异只能作为**标注差异**呈现，
# 绝不能伪造出「因为色弱所以这个专业没了」——那是假话。
# --------------------------------------------------------------------------

# 排除原因码 → 家长能看懂的话。
# 措辞要能直接回答「为什么这个专业在我的方案里没有」。
REASON_CN: dict[str, str] = {
    "SUBJECT_MISS": "选考科目不匹配",
    "REQ_UNKNOWN": "选考要求无法判定",
    "LANG_MISS": "外语语种受限",
    "GENDER_MISS": "性别不符",
    "MAJOR_AVOID": "你排除了这个专业",
    "SCHOOL_AVOID": "你排除了这所院校",
    "LEVEL_AVOID": "办学层次不符合你的选择",
    "TUITION_CAP": "学费超过你设定的上限",
    "NOT_IN_SEGMENT": "不在本段次招生",
    "SPECIAL_LOCK": "军警类专门准入条件不符",
    "NO_LINE": "当年无投档线",
    "NO_PLAN": "该单元不占志愿位（计划数为 0 或未下达）",
}

# 体检结论 → 家长能看懂的话（与 tools/plan_export.py 保持同一套措辞，
# 避免「网页看到的」和「下载下来的」说的是两套话）。
PHYSICAL_DECISION_CN: dict[str, str] = {
    "pass": "无限制",
    "warn": "有退档风险（可报，需自行确认）",
    "block": "不符合体检要求（1:1 投档会退档）",
}

# 「差异是怎么来的」——三类，互斥。
DIFF_REASON = {
    "GATE": "资格不符",
    "CROWDED": "槽位竞争挤出",
    "RANK": "位次变化引起",
}


def _physical_fingerprint(profile: Profile) -> str:
    """体检指纹（与缓存分区同名，让家长/客服一眼对上号）。"""
    try:
        from physical_fingerprint import physical_profile_id
        return physical_profile_id(profile.physical or {})
    except Exception:  # noqa: BLE001 — 指纹只是展示字段，算不出来不能拖垮对比
        return "DEFAULT"


def _load_plan_side(con: sqlite3.Connection, plan_id: str) -> dict[str, Any] | None:
    """读一个方案的全部展示数据：概要 + 槽位 + 考生画像。不重算任何数字。

    ⚠️ 这里**故意绕开 v_vol_plan_output**，直接读底表 + 单独 join 体检缓存。

    原因（实测）：v_vol_plan_output 里对 v_program_gate_all 的 join 用了
    相关子查询取年份/段位：

        ON g.program_id = s.program_id
       AND g.year  = (SELECT pl.target_year FROM vol_plan pl WHERE pl.plan_id = s.plan_id)
       AND g.batch = (SELECT pl.segment    FROM vol_plan pl WHERE pl.plan_id = s.plan_id)

    SQLite 因此要为**每一行**重新物化整个 v_program_gate_all（141,462 行，
    还带章程 join）。实测单方案 80 个槽位要 **5.07 秒**，
    对比页要读两个方案 + 重跑两次候选池，直接 29 秒 —— 家长端完全不可接受。

    对比页实际只需要：槽位本体（vol_plan_slot 已经有 school_name/enroll_name/
    tier/predicted_rank/band/admit_prob/plan_count/tuition/risk_flags）
    + 体检结论（cached_physical_gate 一次 LEFT JOIN）。
    这两条路实测都是 **0.00 秒**。

    结论：**不是引擎慢，是视图的连接方式慢**。
    引擎算方案时同样要过 v_program_gate_all，但那里是一次性取全量、
    在 Python 里过闸门，代价可以接受；API 层按行查视图就完全不成比例。

    注意：这里仍然**不重算任何概率/档位/位次**，全部是引擎落库的快照，
    遵守「API 层绝不重算」的铁律。
    """
    head = con.execute(
        "SELECT * FROM v_vol_plan_overview WHERE plan_id = ?", (plan_id,)).fetchone()
    if head is None:
        return None
    prof = con.execute(
        "SELECT * FROM vol_candidate_profile WHERE profile_id = ?", (plan_id,)).fetchone()
    slots = con.execute(
        """SELECT s.slot_no, s.tier, s.program_id, s.school_id, s.school_name,
                  s.enroll_name, s.enroll_level, s.plan_count, s.tuition,
                  s.predicted_rank, s.band_lo, s.band_hi, s.admit_prob,
                  s.tier_lo, s.tier_hi,
                  s.rank_gap, s.risk_flags, s.note AS slot_note,
                  pg.decision AS physical_decision,
                  pg.condition_cn AS physical_condition,
                  pg.reason AS physical_reason,
                  f.tuition_lo, f.tuition_hi,
                  l.province, l.city, l.campus_name
             FROM vol_plan_slot s
             JOIN vol_candidate_profile p ON p.profile_id = s.plan_id
             LEFT JOIN cached_physical_gate pg
                    ON pg.program_id = s.program_id
                   AND pg.profile_id = COALESCE(p.physical_profile_id, 'DEFAULT')
             LEFT JOIN school_fee_range f
                    ON f.school_id = s.school_id AND f.year = ?
             LEFT JOIN school_location l
                    ON l.school_id = s.school_id AND l.year = ?
            WHERE s.plan_id = ?
            ORDER BY s.slot_no""",
        (head["target_year"], head["target_year"], plan_id)).fetchall()

    head_d = dict(head)
    prof_d = dict(prof) if prof else {}
    try:
        head_d["rule"] = json.loads(head_d.get("rule_json") or "{}")
    except (ValueError, TypeError):
        head_d["rule"] = {}
    head_d.pop("rule_json", None)

    # 槽位里 physical_decision 是枚举值，补一个人话字段给前端直接用
    slot_list: list[dict[str, Any]] = []
    for r in slots:
        s = dict(r)
        s["physical_decision_cn"] = PHYSICAL_DECISION_CN.get(
            s.get("physical_decision") or "pass", s.get("physical_decision") or "")
        slot_list.append(s)

    return {"plan_id": plan_id, "head": head_d, "profile": prof_d, "slots": slot_list}


def _side_summary(side: dict[str, Any]) -> dict[str, Any]:
    """一侧方案的人话摘要（对比页顶部并排展示）。"""
    slots = side["slots"]
    probs = [s["admit_prob"] for s in slots if s.get("admit_prob") is not None]
    preds = [s["predicted_rank"] for s in slots if s.get("predicted_rank") is not None]
    head = side["head"]
    prof = side["profile"]

    physical = {}
    if (prof.get("conditions") or "").startswith("{"):
        try:
            physical = json.loads(prof["conditions"])
        except (ValueError, TypeError):
            physical = {}

    return {
        "plan_id": side["plan_id"],
        "year": head.get("target_year"),
        "segment": head.get("segment"),
        "rank": prof.get("rank_c"),
        "score": prof.get("score"),
        "subjects": [x for x in (prof.get("subjects") or "").split(",") if x.strip()],
        "physical": physical,
        "physical_fingerprint": prof.get("physical_profile_id") or "DEFAULT",
        "slots_declared": head.get("declared_slots"),
        "slots_actual": head.get("actual_slots"),
        "n_chase": head.get("n_chase") or 0,
        "n_steady": head.get("n_steady") or 0,
        "n_safe": head.get("n_safe") or 0,
        "n_schools": head.get("n_schools"),
        "prob_min": round(min(probs), 4) if probs else None,
        "prob_max": round(max(probs), 4) if probs else None,
        "pred_min": min(preds) if preds else None,
        "pred_max": max(preds) if preds else None,
        "physical_block": sum(1 for s in slots if s.get("physical_decision") == "block"),
        "physical_warn": sum(1 for s in slots if s.get("physical_decision") == "warn"),
    }


def _profile_of(side: dict[str, Any]) -> Profile:
    """从落库画像还原 Profile（用于重跑候选池做归因）。"""
    return Profile.from_row(side["profile"])


def gate_ledger(plan_id: str) -> dict[str, Any] | None:
    """单个方案的「闸门台账」：每个原因码挡掉了多少招生单元。

    为什么要单独暴露这个：家长问「为什么这所学校没有」，
    最常见的原因其实是**位次不够（竞争挤出）**，而不是资格不符。
    把这些数字摆出来，比解释算法更有说服力。
    """
    con = connect()
    try:
        side = _load_plan_side(con, plan_id)
        if side is None:
            return None
        prof = _profile_of(side)
        pool = build_pool(con, prof)
    finally:
        con.close()

    hist: dict[str, int] = {}
    samples: dict[str, list[str]] = {}
    for e in pool.excluded:
        code = (e.reason or "").split(":")[0]
        hist[code] = hist.get(code, 0) + 1
        bucket = samples.setdefault(code, [])
        if len(bucket) < 5:
            bucket.append(f"{e.school_name} · {e.enroll_name}")

    rows = [{
        "code": code,
        "label": REASON_CN.get(code, code),
        "count": n,
        "samples": samples.get(code, []),
    } for code, n in sorted(hist.items(), key=lambda kv: -kv[1])]

    return {
        "plan_id": plan_id,
        "pool_keep": len(pool.candidates),
        "pool_excluded": len(pool.excluded),
        "rows": rows,
    }


def compare_plans(plan_a: str, plan_b: str) -> dict[str, Any]:
    """对比两个方案：槽位差异 + 归因 + 共用槽位的数值漂移 + 体检标注漂移。

    归因方式是**真跑一遍另一侧的候选池**，读它真实的排除原因，
    而不是凭「条件不同」去推断 —— 推断会把 98% 的差异解释错（见本节顶部注释）。
    """
    con = connect()
    try:
        side_a = _load_plan_side(con, plan_a)
        side_b = _load_plan_side(con, plan_b)
        if side_a is None or side_b is None:
            missing = [p for p, s in ((plan_a, side_a), (plan_b, side_b)) if s is None]
            return {"ok": False, "error": f"方案不存在：{', '.join(missing)}"}

        slots_a = {(s["program_id"]): s for s in side_a["slots"]}
        slots_b = {(s["program_id"]): s for s in side_b["slots"]}
        only_a = [s for pid, s in slots_a.items() if pid not in slots_b]
        only_b = [s for pid, s in slots_b.items() if pid not in slots_a]
        both_pids = [pid for pid in slots_a if pid in slots_b]

        # 只需要判断「对方方案里缺的那些单元」在对方池子里是什么下场。
        # 闸门判定逐单元独立（见 build_pool 的 program_ids 参数说明），
        # 所以只算这几十个单元，结果与算全量再挑出来完全一致。
        # 全量一次约 1.2–1.6 秒，只算差异部分约 0.3 秒。
        diff_pids_a = [s["program_id"] for s in only_a]
        diff_pids_b = [s["program_id"] for s in only_b]

        # 没有差异时（比如只改了体检条件）**根本不需要重跑候选池** ——
        # 归因表会是空的，重跑纯属浪费。
        # 这一步把「色弱 vs 无色弱」这类对比从 3.6 秒降到 0.01 秒。
        if not diff_pids_a and not diff_pids_b:
            pool_b = pool_a = None
        else:
            prof_a = _profile_of(side_a)
            prof_b = _profile_of(side_b)
            pool_b = build_pool(con, prof_b, program_ids=diff_pids_a) if diff_pids_a else None
            pool_a = build_pool(con, prof_a, program_ids=diff_pids_b) if diff_pids_b else None
    finally:
        con.close()

    # 池子成员与排除原因（program_id → Excluded）
    in_b = {c.program_id for c in (pool_b.candidates if pool_b else [])}
    in_a = {c.program_id for c in (pool_a.candidates if pool_a else [])}
    excl_b = {(e.program_id): e for e in (pool_b.excluded if pool_b else [])}
    excl_a = {(e.program_id): e for e in (pool_a.excluded if pool_a else [])}

    def attribute(slot: dict[str, Any], other_pool: set[str],
                  other_excl: dict[str, Any]) -> dict[str, Any]:
        """这个槽位在对方方案里为什么没有。"""
        pid = slot["program_id"]
        if pid in other_pool:
            # 池子里有它，只是没抢到 80 个位置里的一席 —— 这才是最常见的原因
            return {"kind": "CROWDED", "code": "", "label": DIFF_REASON["CROWDED"],
                    "detail": "该单元在对方候选池内，但未入选 80 个槽位"}
        e = other_excl.get(pid)
        if e is not None:
            code = (e.reason or "").split(":")[0]
            return {"kind": "GATE", "code": code,
                    "label": REASON_CN.get(code, code),
                    "detail": e.detail or e.reason or ""}
        # 既不在池里也不在排除表里：该单元不在对方的招生年度/段次范围内
        return {"kind": "GATE", "code": "NOT_IN_SEGMENT",
                "label": REASON_CN["NOT_IN_SEGMENT"], "detail": "不在对方的招生年度/段次范围"}

    rows: list[dict[str, Any]] = []

    for s in only_a:
        att = attribute(s, in_b, excl_b)
        rows.append({
            "side": "only_a", "program_id": s["program_id"],
            "school_name": s.get("school_name"), "enroll_name": s.get("enroll_name"),
            "slot_a": s.get("slot_no"), "slot_b": None,
            "tier": s.get("tier"), "plan_count": s.get("plan_count"),
            "predicted_rank": s.get("predicted_rank"),
            "admit_prob": s.get("admit_prob"),
            "attribution": att,
        })
    for s in only_b:
        att = attribute(s, in_a, excl_a)
        rows.append({
            "side": "only_b", "program_id": s["program_id"],
            "school_name": s.get("school_name"), "enroll_name": s.get("enroll_name"),
            "slot_a": None, "slot_b": s.get("slot_no"),
            "tier": s.get("tier"), "plan_count": s.get("plan_count"),
            "predicted_rank": s.get("predicted_rank"),
            "admit_prob": s.get("admit_prob"),
            "attribution": att,
        })

    # 共用槽位：档位/概率/位次/体检标注的漂移
    shared: list[dict[str, Any]] = []
    annotation_changed = 0
    for pid in both_pids:
        a, b = slots_a[pid], slots_b[pid]
        phys_changed = (a.get("physical_decision") or "pass") != (b.get("physical_decision") or "pass")
        tier_changed = a.get("tier") != b.get("tier")
        if phys_changed:
            annotation_changed += 1
        shared.append({
            "program_id": pid,
            "school_name": b.get("school_name"),
            "enroll_name": b.get("enroll_name"),
            "slot_a": a.get("slot_no"), "slot_b": b.get("slot_no"),
            "slot_shift": (b.get("slot_no") or 0) - (a.get("slot_no") or 0),
            "tier_a": a.get("tier"), "tier_b": b.get("tier"),
            "tier_changed": tier_changed,
            "prob_a": a.get("admit_prob"), "prob_b": b.get("admit_prob"),
            "pred_a": a.get("predicted_rank"), "pred_b": b.get("predicted_rank"),
            "physical_a": a.get("physical_decision_cn") or "",
            "physical_b": b.get("physical_decision_cn") or "",
            "physical_changed": phys_changed,
            "physical_condition": b.get("physical_condition") or a.get("physical_condition") or "",
        })

    # 共用里档位真变了的（通常因为位次变了，档位边界随之移动）
    tier_shifts = [r for r in shared if r["tier_changed"]]

    def tally(side: str) -> dict[str, int]:
        out: dict[str, int] = {}
        for r in rows:
            if r["side"] != side:
                continue
            k = r["attribution"]["kind"]
            out[k] = out.get(k, 0) + 1
        return out

    sum_a = _side_summary(side_a)
    sum_b = _side_summary(side_b)

    # 差异的「主因」：先看是不是条件本来就没变，再看位次/选考/体检哪一项变了
    drivers: list[str] = []
    if sum_a["rank"] != sum_b["rank"]:
        drivers.append(f"位次 {sum_a['rank']} → {sum_b['rank']}")
    if sum_a["subjects"] != sum_b["subjects"]:
        drivers.append(f"选考 {'+'.join(sum_a['subjects'])} → {'+'.join(sum_b['subjects'])}")
    if sum_a["physical"] != sum_b["physical"]:
        drivers.append("体检条件不同")
    if (sum_a["year"], sum_a["segment"]) != (sum_b["year"], sum_b["segment"]):
        drivers.append(f"{sum_a['year']}{sum_a['segment']} → {sum_b['year']}{sum_b['segment']}")

    return {
        "ok": True,
        "a": sum_a,
        "b": sum_b,
        "drivers": drivers,
        "counts": {
            "shared": len(both_pids),
            "only_a": len(only_a),
            "only_b": len(only_b),
            "tier_shifted": len(tier_shifts),
            "physical_annotation_changed": annotation_changed,
        },
        "attribution": {
            "only_a": tally("only_a"),
            "only_b": tally("only_b"),
            # 按出现频次排序：家长最先看到的应该是**主要原因**，
            # 而不是固定顺序里的第一个。实测「竞争挤出」占 98%，
            # 它必须排在最前面，否则整张表会让人误以为主要是资格问题。
            "order": sorted(
                DIFF_REASON,
                key=lambda k: -((tally("only_a").get(k, 0) or 0)
                                + (tally("only_b").get(k, 0) or 0)),
            ),
            "labels": DIFF_REASON,
        },
        "rows_diff": rows,
        "rows_shared": shared,
    }
