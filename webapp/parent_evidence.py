"""家长问答的证据检索：只从活库与权威机构原件取事实，每条事实带出处。

来源边界（用户铁律）：
  - 活库结构化表：core_school / school_fee_range / school_location /
    ref_discipline_eval / ref_first_class_major / ref_employment_metric（仅
    official_school、official_edu）/ core_program / admit_record / charter_clause；
  - 权威机构：教育部全国高等学校名单、教育部学科评估、省级/教育部一流本科
    专业建设点、高校招生章程、浙江省教育考试院投档录取数据。
  - 第三方/媒体/榜单（source_type=third_party、media_quote 等）一律不进证据；
    查不到就返回「没有可核验记录」，不拿第三方数据顶替。
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any

import info_ai

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

# 问题里出现这些词时，决定要取哪几类事实。
_ASPECT_HINTS: list[tuple[str, tuple[str, ...]]] = [
    ("fee", ("学费", "收费", "多少钱", "费用", "住宿费")),
    ("employment", ("就业", "薪资", "工资", "月薪", "落实率", "升学率", "升学", "毕业去向", "保研", "考研")),
    ("gate", ("体检", "色弱", "色盲", "色觉", "单科", "外语", "语种", "口试", "退档", "限制",
              "选考", "选科", "转专业", "男女", "录取规则", "调剂")),
    ("location", ("校区", "地址", "在哪", "哪个城市", "哪里", "位置", "住宿")),
    ("discipline", ("学科", "专业", "王牌", "优势", "评估", "排名", "一流", "双一流", "985", "211",
                    "层次", "性质", "公办", "民办", "实力")),
    ("admission", ("位次", "分数", "录取", "多少分", "投档", "招生", "计划", "名额", "能上", "能报", "线")),
]

_MAJOR_STOP = re.compile(
    r"浙江大学|大学|学院|学校|专业|怎么样|怎样|如何|就业|薪资|工资|学费|多少|什么|哪些|哪个|"
    r"可以|能不能|能上|能报|录取|分数|位次|投档|计划|招生|名额|体检|色弱|色盲|选考|选科|"
    r"单科|外语|语种|口试|退档|限制|要求|校区|地址|在哪|城市|学科|评估|排名|一流|双一流|"
    r"985|211|层次|性质|公办|民办|这个|那个|我家|孩子|考生|请问|一下|大概|左右|今年|去年|"
    r"2024|2025|2026|年|吗|呢|啊|的|了|在|有|是|和|与|及|或|能|会|要|想|问|请|好|不|我|你|他|她"
)


def _conn() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB.resolve()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def _fact(**kwargs: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "", "tier": "A", "topic": "school", "title": "", "value": None,
        "unit": None, "year": None, "org": "", "source_url": None,
        "source_type": "official", "table": "", "row_id": "", "note": "",
    }
    base.update(kwargs)
    return base


def find_school(question: str) -> tuple[str | None, str]:
    """从问题里识别院校（含更名旧称），返回 (school_id, 规范校名)。"""
    names, _ids = info_ai.school_index()
    q = question or ""
    matched = ""
    for name in sorted(names, key=len, reverse=True):
        if len(name) >= 4 and name in q:
            matched = name
            break
    if not matched:
        return None, ""
    sid = names.get(matched)
    if not sid:
        return None, ""
    con = _conn()
    try:
        r = con.execute("SELECT name FROM core_school WHERE school_id=?", (sid,)).fetchone()
        return sid, (r["name"] if r else matched)
    finally:
        con.close()


def aspects_of(question: str) -> set[str]:
    q = question or ""
    out = {code for code, hints in _ASPECT_HINTS if any(h in q for h in hints)}
    if not out:
        out = {"profile", "admission"}
    out.add("profile")
    return out


def _major_keywords(question: str, school_name: str) -> list[str]:
    q = (question or "").replace(school_name, " ")
    q = _MAJOR_STOP.sub(" ", q)
    toks = [t for t in re.split(r"[^\u4e00-\u9fffA-Za-z0-9]+", q) if len(t) >= 2]
    out: list[str] = []
    for t in toks:
        if t not in out:
            out.append(t)
    return out[:2]


def _school_profile(con: sqlite3.Connection, sid: str, aspects: set[str]) -> list[dict[str, Any]]:
    r = con.execute(
        "SELECT s.school_id,s.name,s.province_std,s.province,s.city,s.level,s.authority,"
        " s.school_type,s.ownership,s.is_985,s.is_211,s.is_dfc,s.dfc_type,s.website,"
        " s.admission_url,"
        " (SELECT m.source_url FROM ref_moe_school_list m WHERE m.school_id=s.school_id"
        "  AND COALESCE(m.source_url,'')<>'' LIMIT 1) AS moe_url"
        " FROM core_school s WHERE s.school_id=?", (sid,)).fetchone()
    if not r:
        return []
    tags = []
    if r["is_985"]:
        tags.append("985")
    if r["is_211"]:
        tags.append("211")
    if r["is_dfc"]:
        tags.append("双一流" + (f"（{r['dfc_type']}）" if r["dfc_type"] else ""))
    prov = r["province_std"] or r["province"] or ""
    place = f"{prov}{('·' + r['city']) if r['city'] and r['city'] not in prov else ''}"
    parts = [r["name"], r["level"] or "", f"{r['authority']}主管" if r["authority"] else "",
             r["ownership"] or "", f"{r['school_type']}类" if r["school_type"] else "",
             "/".join(tags), place, f"官网 {r['website']}" if r["website"] else ""]
    value = "｜".join(p for p in parts if p)
    facts = [_fact(
        id=f"db:core_school:{sid}", title=f"{r['name']} · 院校基本登记信息",
        value=value, org="教育部全国高等学校名单 + 院校官网",
        source_url=r["moe_url"] or r["website"], table="core_school", row_id=sid,
        note="院校名称、层次、主管单位、办学性质来自教育部全国高等学校名单；官网经核验",
    )]
    if "location" in aspects:
        loc = con.execute(
            "SELECT year,province,city,campus_name FROM school_location"
            " WHERE school_id=? ORDER BY year DESC LIMIT 1", (sid,)).fetchone()
        if loc:
            camps = loc["campus_name"] or ""
            value = f"{loc['province'] or ''}{loc['city'] or ''}" + (f"；{camps}" if camps else "")
            facts.append(_fact(
                id=f"db:school_location:{sid}:{loc['year']}",
                title=f"{loc['year']} 年办学地点",
                value=value, year=loc["year"],
                org="高校招生章程（库内 school_location）",
                source_url=r["admission_url"] or r["website"],
                table="school_location", row_id=f"{sid}:{loc['year']}",
                note="办学地点来自当年招生章程",
            ))
    if "fee" in aspects:
        fee = con.execute(
            "SELECT year,tuition_lo,tuition_hi,n_amounts,source FROM school_fee_range"
            " WHERE school_id=? ORDER BY year DESC LIMIT 1", (sid,)).fetchone()
        if fee and fee["tuition_lo"] is not None:
            lo, hi = fee["tuition_lo"], fee["tuition_hi"]
            val = (f"{lo:g} 元/年" if hi in (None, lo) else f"{lo:g}–{hi:g} 元/年")
            facts.append(_fact(
                id=f"db:school_fee_range:{sid}:{fee['year']}",
                title=f"{fee['year']} 年招生章程学费区间",
                value=val, unit="元/年", year=fee["year"],
                org="高校招生章程（库内 school_fee_range）",
                source_url=r["admission_url"] or r["website"],
                table="school_fee_range", row_id=f"{sid}:{fee['year']}",
                note=f"校级区间（{fee['n_amounts'] or 0} 个收费项），具体专业收费以当年计划/章程为准",
            ))
    return facts


def _discipline_facts(con: sqlite3.Connection, sid: str, name: str) -> list[dict[str, Any]]:
    rows = con.execute(
        "SELECT discipline_name,grade FROM ref_discipline_eval WHERE school_id=?", (sid,)).fetchall()
    if not rows:
        return []
    order = {"A+": 0, "A": 1, "A-": 2, "B+": 3, "B": 4, "B-": 5, "C+": 6, "C": 7, "C-": 8}
    groups: dict[str, list[str]] = {}
    for r in rows:
        groups.setdefault(r["grade"] or "", []).append(r["discipline_name"] or "")
    grades = sorted(groups, key=lambda g: order.get(g, 99))[:3]
    val = "；".join(f"{g}：{'、'.join(groups[g][:6])}" + ("等" if len(groups[g]) > 6 else "")
                   for g in grades)
    facts = [_fact(
        id=f"db:ref_discipline_eval:{sid}", title=f"{name} · 教育部第四轮学科评估（部分）",
        value=val, org="教育部学位与研究生教育发展中心（第四轮学科评估）",
        source_url=None, table="ref_discipline_eval", row_id=sid,
        note="仅列评估等级较高的学科；完整结果以教育部公布为准",
    )]
    fcm = con.execute(
        "SELECT level,COUNT(*) c FROM ref_first_class_major WHERE school_id=? GROUP BY level",
        (sid,)).fetchall()
    if fcm:
        meta = con.execute(
            "SELECT source_url,doc_no FROM ref_first_class_major"
            " WHERE school_id=? AND COALESCE(source_url,'')<>'' LIMIT 1", (sid,)).fetchone()
        val = "；".join(f"{r['level']} {r['c']} 个" for r in fcm)
        note = "一流本科专业建设点名单"
        if meta and meta["doc_no"]:
            note += f"（文号 {meta['doc_no']}）"
        facts.append(_fact(
            id=f"db:ref_first_class_major:{sid}", title=f"{name} · 一流本科专业建设点",
            value=val, org="教育部/省级教育部门一流本科专业建设点名单",
            source_url=meta["source_url"] if meta else None,
            table="ref_first_class_major", row_id=sid, note=note,
        ))
    return facts


def _employment_facts(con: sqlite3.Connection, sid: str, name: str) -> list[dict[str, Any]]:
    rows = con.execute(
        "SELECT m.metric_id,m.metric_code,COALESCE(d.name_cn,m.metric_code) AS metric_name,"
        " m.grad_year,m.level_scope,m.value_num,m.unit,m.source_type,m.source_url,m.note"
        " FROM ref_employment_metric m"
        " JOIN core_school s ON s.school_id=m.school_id"
        " LEFT JOIN ref_employment_indicator d ON d.metric_code=m.metric_code"
        " WHERE (s.school_id=? OR s.merged_into=?)"
        "   AND m.source_type IN ('official_school','official_edu')"
        " ORDER BY m.grad_year DESC, m.metric_id DESC LIMIT 6", (sid, sid)).fetchall()
    facts: list[dict[str, Any]] = []
    for r in rows:
        note = r["note"] or ""
        if any(k in note for k in ("QUARANTINED", "SUPERSEDED", "待核实")):
            continue
        facts.append(_fact(
            id=f"db:ref_employment_metric:{r['metric_id']}",
            title=f"{r['metric_name']}（{r['grad_year']}届 {r['level_scope'] or '全体'}）",
            value=r["value_num"], unit=r["unit"], year=r["grad_year"],
            org="高校官方就业质量报告（official_school / official_edu）",
            source_url=r["source_url"], table="ref_employment_metric",
            row_id=str(r["metric_id"]), note=note[:160],
        ))
    if not facts:
        facts.append(_fact(
            id=f"db:ref_employment_metric:{sid}:none", tier="C",
            title=f"{name} · 官方就业指标", value=None,
            org="项目内 ref_employment_metric",
            table="ref_employment_metric", row_id=sid,
            note="库内没有该校官方就业指标记录（official_school/official_edu）；第三方与媒体数据不作为回答依据",
        ))
    return facts


def _admission_facts(con: sqlite3.Connection, sid: str, name: str,
                     question: str) -> list[dict[str, Any]]:
    yr_row = con.execute("SELECT MAX(year) y FROM core_program WHERE school_id=?", (sid,)).fetchone()
    year = yr_row["y"] if yr_row and yr_row["y"] else None
    if not year:
        return []
    facts: list[dict[str, Any]] = []
    plan = con.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(plan_total),0) total FROM core_program"
        " WHERE school_id=? AND year=?", (sid, year)).fetchone()
    if plan and plan["n"]:
        facts.append(_fact(
            id=f"db:core_program:{sid}:{year}", title=f"{name} · {year} 年招生计划",
            value=f"{plan['n']} 个招生单元，计划 {int(plan['total'])} 人", year=year,
            org="浙江省教育考试院招生计划（库内 core_program）",
            table="core_program", row_id=f"{sid}:{year}",
            note="招生单元数与计划数来自当年招生计划",
        ))
    kws = _major_keywords(question, name)
    prog_rows: list[sqlite3.Row] = []
    if kws:
        for kw in kws:
            like = f"%{kw}%"
            prog_rows = con.execute(
                "SELECT p.program_id,p.enroll_name,p.plan_total,a.year,a.batch,a.min_rank,a.min_score"
                " FROM core_program p LEFT JOIN admit_record a ON a.program_id=p.program_id"
                " WHERE p.school_id=? AND p.year=?"
                "   AND (p.enroll_name LIKE ? OR COALESCE(p.base_name,'') LIKE ?)"
                " ORDER BY (a.min_rank IS NULL), a.min_rank LIMIT 3",
                (sid, year, like, like)).fetchall()
            if prog_rows:
                break
    if prog_rows:
        for r in prog_rows:
            if r["min_rank"] is None:
                continue
            val = f"{r['min_score']} 分 / 最低位次 {r['min_rank']}（{r['batch'] or '一段'}）"
            facts.append(_fact(
                id=f"db:admit_record:{r['program_id']}",
                title=f"{r['enroll_name']}（{r['year']} 年录取）",
                value=val, year=r["year"],
                org="浙江省教育考试院投档录取数据（库内 admit_record）",
                table="admit_record", row_id=r["program_id"],
                note=f"招生计划 {r['plan_total']} 人" if r["plan_total"] else "",
            ))
    else:
        agg = con.execute(
            "SELECT a.year,a.batch,COUNT(*) n,MIN(a.min_rank) best,MAX(a.min_rank) worst,"
            " COALESCE(SUM(a.plan_count),0) plan"
            " FROM admit_record a JOIN core_program p ON p.program_id=a.program_id"
            " WHERE p.school_id=? AND a.year=? AND a.batch='一段'"
            " GROUP BY a.year,a.batch", (sid, year)).fetchone()
        if agg and agg["best"] is not None:
            facts.append(_fact(
                id=f"db:admit_record:{sid}:{year}:一段",
                title=f"{name} · {year} 年一段录取概况",
                value=(f"{agg['n']} 个招生单元，最低录取位次从 {agg['best']} 到 {agg['worst']}，"
                       f"合计计划 {int(agg['plan'])} 人"),
                year=year, org="浙江省教育考试院投档录取数据（库内 admit_record）",
                table="admit_record", row_id=f"{sid}:{year}:一段",
                note="位次数值越小越靠前；各专业差异大，具体专业请点名查询",
            ))
    return facts


def _charter_facts(con: sqlite3.Connection, sid: str, name: str,
                   question: str) -> list[dict[str, Any]]:
    q = question or ""
    cats: list[str] = []
    if any(k in q for k in ("体检", "色弱", "色盲", "色觉", "身体")):
        cats.append("physical")
    if "单科" in q:
        cats.append("single_subject")
    if any(k in q for k in ("外语", "语种", "口试")):
        cats.append("language")
    if any(k in q for k in ("学费", "收费")):
        cats.append("tuition")
    if any(k in q for k in ("校区", "地址", "办学地点")):
        cats.append("campus")
    if "男女" in q:
        cats.append("gender")
    like = None
    for kw in ("转专业", "退档", "录取规则", "调剂", "专业级差", "分数优先"):
        if kw in q:
            like = f"%{kw}%"
            break
    if not cats and not like:
        return []
    cond = ""
    params: list[Any] = [sid]
    if cats:
        cond = "c.category IN (" + ",".join("?" * len(cats)) + ")"
        params.extend(cats)
    if like:
        cond = (cond + " OR " if cond else "") + "c.raw_text LIKE ?"
        params.append(like)
    rows = con.execute(
        "SELECT c.clause_id,c.category,c.value,c.raw_text,s.year,s.charter_id"
        " FROM charter_clause c JOIN school_charter s ON s.charter_id=c.charter_id"
        " WHERE s.school_id=? AND (" + cond + ")"
        " ORDER BY s.year DESC, c.clause_id LIMIT 2", tuple(params)).fetchall()
    if not rows:
        return []
    meta = con.execute("SELECT website,admission_url FROM core_school WHERE school_id=?", (sid,)).fetchone()
    url = (meta["admission_url"] or meta["website"]) if meta else None
    labels = {"physical": "体检要求", "single_subject": "单科要求", "language": "外语语种/口试",
              "tuition": "学费", "campus": "办学地点", "gender": "男女比例"}
    facts: list[dict[str, Any]] = []
    for r in rows:
        val = (r["value"] or "").strip()
        raw = (r["raw_text"] or "").strip().replace("\n", " ")
        # 章程条款的 value 常只是裸数字（如「10350」），信息量不足时用原文片段。
        txt = raw if (len(val) < 8 or re.fullmatch(r"[\d.,%]+", val)) else val
        txt = txt.strip()
        if len(txt) > 140:
            txt = txt[:140] + "…"
        facts.append(_fact(
            id=f"db:charter_clause:{r['clause_id']}",
            title=f"{name} · 招生章程条款（{labels.get(r['category'], r['category'] or '录取规则')}）",
            value=txt, year=r["year"],
            org="高校招生章程（库内 charter_clause）",
            source_url=url, table="charter_clause", row_id=str(r["clause_id"]),
            note="条款摘自高校招生章程；原文以高校本科招生网为准",
        ))
    return facts


def _topic_facts(question: str) -> list[dict[str, Any]]:
    """无具体校名时，支持「省份 + 双一流/985/211」这类权威名单查询。"""
    q = question or ""
    if not any(k in q for k in ("双一流", "985", "211")):
        return []
    con = _conn()
    try:
        provs = [r[0] for r in con.execute(
            "SELECT DISTINCT province_std FROM core_school WHERE COALESCE(province_std,'')<>''")]
        hit = ""
        for p in sorted(provs, key=len, reverse=True):
            short = p.replace("省", "").replace("市", "").replace("壮族自治区", "").replace("回族自治区", "") \
                     .replace("维吾尔自治区", "").replace("自治区", "").replace("特别行政区", "")
            if p in q or (short and len(short) >= 2 and short in q):
                hit = p
                break
        if not hit:
            return []
        col = "is_dfc=1" if "双一流" in q else ("is_985=1" if "985" in q else "is_211=1")
        label = "双一流" if "双一流" in q else ("985" if "985" in q else "211")
        rows = con.execute(
            f"SELECT name FROM core_school WHERE province_std=? AND {col}"
            " AND COALESCE(merged_into,'')='' ORDER BY name", (hit,)).fetchall()
        if not rows:
            return []
        names = [r["name"] for r in rows]
        val = f"{hit}共 {len(names)} 所：" + "、".join(names[:20]) + ("等" if len(names) > 20 else "")
        return [_fact(
            id=f"db:core_school:list:{hit}:{col}", title=f"{hit} · {label} 高校名单",
            value=val, org="教育部全国高等学校名单（库内 core_school）",
            table="core_school", row_id=f"{hit}:{col}",
            note="名单按教育部公布的院校标识整理",
        )]
    finally:
        con.close()


def gather(question: str) -> list[dict[str, Any]]:
    """返回按问题检索到的证据事实（每条带出处）；查不到返回空列表。"""
    sid, name = find_school(question)
    if not sid:
        return _topic_facts(question)
    aspects = aspects_of(question)
    con = _conn()
    try:
        facts = _school_profile(con, sid, aspects)
        if "discipline" in aspects:
            facts += _discipline_facts(con, sid, name)
        if "employment" in aspects:
            facts += _employment_facts(con, sid, name)
        if "admission" in aspects:
            facts += _admission_facts(con, sid, name, question)
        if "gate" in aspects:
            facts += _charter_facts(con, sid, name, question)
        return facts
    finally:
        con.close()
