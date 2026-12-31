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

import csv
import re
import sqlite3
from pathlib import Path
from typing import Any

import info_ai
import parent_cite as C
import school_aliases

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

ZJZS_URL = "https://www.zjzs.net/col/col27/index.html"
MOE_URL = "http://www.moe.gov.cn/"
CHSI_URL = "https://gaokao.chsi.com.cn/"

# 问题里出现这些词时，决定要取哪几类事实。
_ASPECT_HINTS: list[tuple[str, tuple[str, ...]]] = [
    ("fee", ("学费", "收费", "多少钱", "费用", "住宿费")),
    ("employment", ("就业", "薪资", "工资", "月薪", "落实率", "升学率", "升学", "毕业去向", "保研", "考研")),
    ("gate", ("体检", "色弱", "色盲", "色觉", "单科", "外语", "语种", "口试", "退档", "限制",
              "选考", "选科", "转专业", "男女", "录取规则", "调剂")),
    ("location", ("校区", "地址", "在哪", "哪个城市", "哪里", "位置")),
    ("life", ("食堂", "宿舍", "住宿", "寝室", "校园环境", "学风", "伙食", "生活条件", "空调", "独卫")),
    ("discipline", ("学科", "专业", "王牌", "优势", "评估", "排名", "一流", "双一流", "985", "211",
                    "层次", "性质", "公办", "民办", "实力")),
    ("admission", ("位次", "分数", "录取", "多少分", "投档", "招生", "计划", "名额", "能上", "能报", "线")),
]

_MAJOR_STOP = re.compile(
    r"浙江大学|大学|学院|学校|专业|怎么样|怎样|如何|就业|薪资|工资|学费|多少|什么|哪些|哪个|"
    r"可以|能不能|能上|能报|录取|分数|位次|投档|计划|招生|名额|体检|色弱|色盲|选考|选科|"
    r"单科|外语|语种|口试|退档|限制|要求|校区|地址|在哪|城市|学科|评估|排名|一流|双一流|"
    r"985|211|层次|性质|公办|民办|这个|那个|我家|孩子|考生|请问|一下|大概|左右|今年|去年|"
    r"2024|2025|2026|年|吗|呢|啊|的|了|在|有|是|和|与|及|或|能|会|要|想|问|请|好|不|我|你|他|她|"
    r"报|考|读|填|选"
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


def _original_url(citation: dict[str, Any] | None, fallback: str = ZJZS_URL) -> str:
    """按年份/主题从考试院原件台账取具体原文页；取不到才退回官网入口。"""
    return str(citation.get("source_url") or "") if citation else fallback


def _question_year(q: str) -> int | None:
    """提取问题中明确点名的近年（2021–2026），不把分数/位次误当年份。"""
    m = re.search(r"(?<!\d)(20[12]\d)(?=\s*年|(?:\D|$))", q or "")
    if not m:
        return None
    y = int(m.group(1))
    return y if 2021 <= y <= 2026 else None


def _charter_url(sid: str, *years: int | None, fallback: str | None = None) -> str:
    """按年份优先取校方本科招生网当年普通高校招生章程原文；取不到退回官网入口。"""
    for y in years:
        if y is None:
            continue
        c = C.ref_school_charter_original(sid, y)
        if c:
            return _original_url(c, fallback or ZJZS_URL)
    return fallback or ZJZS_URL


def find_school(question: str) -> tuple[str | None, str]:
    """从问题里识别院校（含更名旧称、口语简称），返回 (school_id, 规范校名)。"""
    names, _ids = info_ai.school_index()
    hits = school_aliases.resolve_in_question(question, names, info_ai.school_canonicals())
    if not hits:
        return None, ""
    sid = hits[0]["school_id"]
    con = _conn()
    try:
        r = con.execute("SELECT name FROM core_school WHERE school_id=?", (sid,)).fetchone()
        return sid, (r["name"] if r else hits[0]["canonical"])
    finally:
        con.close()


def aspects_of(question: str) -> set[str]:
    q = question or ""
    out = {code for code, hints in _ASPECT_HINTS if any(h in q for h in hints)}
    if not out:
        out = {"profile"}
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


def _school_profile(con: sqlite3.Connection, sid: str, aspects: set[str],
                    year: int | None = None) -> list[dict[str, Any]]:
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
    fallback = r["admission_url"] or r["website"] or ZJZS_URL
    if "location" in aspects:
        loc = None
        if year:
            loc = con.execute(
                "SELECT year,province,city,campus_name FROM school_location"
                " WHERE school_id=? AND year=?", (sid, year)).fetchone()
        if loc is None:
            loc = con.execute(
                "SELECT year,province,city,campus_name FROM school_location"
                " WHERE school_id=? ORDER BY year DESC LIMIT 1", (sid,)).fetchone()
        if loc:
            camps = loc["campus_name"] or ""
            value = f"{loc['province'] or ''}{loc['city'] or ''}" + (f"；{camps}" if camps else "")
            note = "办学地点来自当年招生章程"
            if year and loc["year"] != year:
                note = f"库内无 {year} 年办学地点记录，以下为 {loc['year']} 年数据；{year} 年请点开当年招生章程原文核对"
            facts.append(_fact(
                id=f"db:school_location:{sid}:{loc['year']}",
                title=f"{loc['year']} 年办学地点",
                value=value, year=loc["year"],
                org="高校招生章程（库内 school_location）",
                source_url=_charter_url(sid, year, loc["year"], fallback=fallback),
                table="school_location", row_id=f"{sid}:{loc['year']}",
                note=note,
            ))
    if "fee" in aspects:
        fee = None
        if year:
            fee = con.execute(
                "SELECT year,tuition_lo,tuition_hi,n_amounts,source FROM school_fee_range"
                " WHERE school_id=? AND year=?", (sid, year)).fetchone()
        if fee is None:
            fee = con.execute(
                "SELECT year,tuition_lo,tuition_hi,n_amounts,source FROM school_fee_range"
                " WHERE school_id=? ORDER BY year DESC LIMIT 1", (sid,)).fetchone()
        if fee and fee["tuition_lo"] is not None:
            lo, hi = fee["tuition_lo"], fee["tuition_hi"]
            val = (f"{lo:g} 元/年" if hi in (None, lo) else f"{lo:g}–{hi:g} 元/年")
            note = f"校级区间（{fee['n_amounts'] or 0} 个收费项），具体专业收费以当年计划/章程为准"
            if year and fee["year"] != year:
                note = (f"库内无 {year} 年结构化学费记录，以下为 {fee['year']} 年数据；"
                        f"{year} 年请点开当年招生章程原文核对") + "；" + note
            facts.append(_fact(
                id=f"db:school_fee_range:{sid}:{fee['year']}",
                title=f"{fee['year']} 年招生章程学费区间",
                value=val, unit="元/年", year=fee["year"],
                org="高校招生章程（库内 school_fee_range）",
                source_url=_charter_url(sid, year, fee["year"], fallback=fallback),
                table="school_fee_range", row_id=f"{sid}:{fee['year']}",
                note=note,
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
    # 问题明确点名某一往年且活库确有该校该年记录时，按该年真实数据回答并挂该年原文。
    m = re.search(r"(20\d{2})", question or "")
    if m:
        want = int(m.group(1))
        if want <= year and con.execute(
                "SELECT 1 FROM core_program WHERE school_id=? AND year=? LIMIT 1",
                (sid, want)).fetchone():
            year = want
    facts: list[dict[str, Any]] = []
    plan = con.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(plan_total),0) total FROM core_program"
        " WHERE school_id=? AND year=?", (sid, year)).fetchone()
    if plan and plan["n"]:
        facts.append(_fact(
            id=f"db:core_program:{sid}:{year}", title=f"{name} · {year} 年招生计划",
            value=f"{plan['n']} 个招生单元，计划 {int(plan['total'])} 人", year=year,
            org="浙江省教育考试院招生计划（库内 core_program）",
            source_url=_original_url(C.ref_plan_policy(year)),
            table="core_program", row_id=f"{sid}:{year}",
            note="招生单元数与计划数来自当年招生计划；出处为当年招生工作通知/实施方案原文",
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
                source_url=_original_url(C.ref_admit_record(r["year"], r["batch"] or "一段")),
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
                source_url=_original_url(C.ref_admit_record(year, "一段")),
                table="admit_record", row_id=f"{sid}:{year}:一段",
                note="位次数值越小越靠前；各专业差异大，具体专业请点名查询",
            ))
    return facts


def _charter_facts(con: sqlite3.Connection, sid: str, name: str,
                   question: str, year: int | None = None) -> list[dict[str, Any]]:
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
    sql = ("SELECT c.clause_id,c.category,c.value,c.raw_text,s.year,s.charter_id"
           " FROM charter_clause c JOIN school_charter s ON s.charter_id=c.charter_id"
           " WHERE s.school_id=? AND (" + cond + ")")
    rows: list[sqlite3.Row] = []
    if year:
        rows = con.execute(sql + " AND s.year=? ORDER BY c.clause_id LIMIT 2",
                           (*params, year)).fetchall()
    if not rows:
        rows = con.execute(sql + " ORDER BY s.year DESC, c.clause_id LIMIT 2",
                           tuple(params)).fetchall()
    if not rows:
        return []
    meta = con.execute("SELECT website,admission_url FROM core_school WHERE school_id=?", (sid,)).fetchone()
    fallback = (meta["admission_url"] or meta["website"]) if meta else None
    url = _charter_url(sid, year, rows[0]["year"], fallback=fallback or ZJZS_URL)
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
        note = "条款摘自高校招生章程；原文以高校本科招生网当年章程为准（库内第三方转载站不作为出处）"
        if year and r["year"] != year:
            note = (f"库内无 {year} 年该类章程条款记录，以下为 {r['year']} 年条款；"
                    f"{year} 年请点开当年招生章程原文核对") + "；" + note
        facts.append(_fact(
            id=f"db:charter_clause:{r['clause_id']}",
            title=f"{name} · {r['year']} 年招生章程条款（{labels.get(r['category'], r['category'] or '录取规则')}）",
            value=txt, year=r["year"],
            org="高校招生章程（库内 charter_clause）",
            source_url=url, table="charter_clause", row_id=str(r["clause_id"]),
            note=note,
        ))
    return facts


def _life_facts(con: sqlite3.Connection, sid: str, name: str) -> list[dict[str, Any]]:
    """食堂/宿舍/校园生活条件：库内没有官方结构化记录，如实给 C 层「不知道」+ 官网入口。"""
    r = con.execute(
        "SELECT website,admission_url FROM core_school WHERE school_id=?", (sid,)).fetchone()
    url = (r["admission_url"] or r["website"]) if r else None
    return [_fact(
        id=f"db:life:{sid}", tier="C",
        title=f"{name} · 食宿/校园生活条件", value=None,
        org="项目内无结构化记录", source_url=url,
        table="core_school", row_id=sid,
        note="库内没有该校食堂、宿舍等生活条件的官方结构化记录（第三方点评/论坛不作为回答依据）；"
             "请查学校官网、本科招生网或招生章程，以校方当年公布为准",
    )]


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


def _short_prov(p: str) -> str:
    return (p.replace("省", "").replace("市", "").replace("壮族自治区", "")
             .replace("回族自治区", "").replace("维吾尔自治区", "")
             .replace("自治区", "").replace("特别行政区", ""))


def _latest_program_year(con: sqlite3.Connection) -> int | None:
    r = con.execute("SELECT MAX(year) y FROM core_program").fetchone()
    return int(r["y"]) if r and r["y"] else None


def _control_line_facts(con: sqlite3.Connection, question: str) -> list[dict[str, Any]]:
    """浙江省普通类分段线（一段线/二段线/特控线），来自官方公布并入库的 admit_control_line。"""
    q = question or ""
    if not any(k in q for k in ("一段线", "二段线", "特控线", "批次线", "省控线", "控制线", "分数线")):
        return []
    years = [int(r[0]) for r in con.execute(
        "SELECT DISTINCT year FROM admit_control_line ORDER BY year DESC")]
    if not years:
        return []
    m = re.search(r"(20\d{2})", q)
    year = int(m.group(1)) if m and int(m.group(1)) in years else years[0]
    rows = con.execute(
        "SELECT line_name,score,rank_at FROM admit_control_line"
        " WHERE year=? AND category='普通类'"
        " ORDER BY CASE line_name WHEN '一段线' THEN 1 WHEN '二段线' THEN 2 ELSE 3 END",
        (year,)).fetchall()
    if not rows:
        return []
    parts = []
    for r in rows:
        s = f"{r['line_name']} {r['score']} 分"
        if r["rank_at"]:
            s += f"（累计位次 {r['rank_at']}）"
        parts.append(s)
    return [_fact(
        id=f"db:admit_control_line:{year}", title=f"{year} 年浙江普通类分段线",
        value="；".join(parts), year=year,
        org="浙江省教育考试院（库内 admit_control_line）",
        source_url=_original_url(C.ref_control_line(year)),
        table="admit_control_line", row_id=str(year),
        note="官方公布分数与累计位次；一段线不等于本科线",
    )]


def _region_school_facts(con: sqlite3.Connection, question: str) -> list[dict[str, Any]]:
    """「杭州有哪些大学」「浙江有哪些师范大学」这类地区/类型院校名单查询。"""
    q = question or ""
    if not (any(k in q for k in ("有哪些", "哪些", "名单", "有什么", "什么大学", "什么学校")) and
            any(k in q for k in ("大学", "学校", "高校", "学院", "本科", "专科", "高职"))):
        return []
    provs = [r[0] for r in con.execute(
        "SELECT DISTINCT province_std FROM core_school WHERE COALESCE(province_std,'')<>''")]
    hit_prov = ""
    for p in sorted(provs, key=len, reverse=True):
        short = _short_prov(p)
        if p in q or (len(short) >= 2 and short in q):
            hit_prov = p
            break
    cities = [r[0] for r in con.execute(
        "SELECT DISTINCT city FROM core_school WHERE COALESCE(city,'')<>''")]
    hit_city = ""
    for c in sorted(cities, key=len, reverse=True):
        short = c.rstrip("市")
        if c in q or (len(short) >= 2 and short in q):
            hit_city = c
            break
    if not hit_prov and not hit_city:
        return []
    where = ["COALESCE(merged_into,'')=''"]
    params: list[Any] = []
    desc: list[str] = []
    if hit_city:
        where.append("city=?")
        params.append(hit_city)
        place = hit_city
    else:
        where.append("province_std=?")
        params.append(hit_prov)
        place = hit_prov
    if "公办" in q:
        where.append("ownership='公办'")
        desc.append("公办")
    if "民办" in q:
        where.append("ownership='民办'")
        desc.append("民办")
    if "本科" in q:
        where.append("level='本科'")
        desc.append("本科")
    if "专科" in q or "高职" in q:
        where.append("level='专科'")
        desc.append("专科")
    for kw, col, label in (("985", "is_985=1", "985"), ("211", "is_211=1", "211"),
                           ("双一流", "is_dfc=1", "双一流")):
        if kw in q:
            where.append(col)
            desc.append(label)
    for st in ("师范", "医药", "理工", "财经", "政法", "农林", "艺术", "语言", "民族", "体育", "军事", "综合"):
        if st in q:
            where.append("(school_type=? OR name LIKE ?)")
            params.extend([st, f"%{st}%"])
            desc.append(st + "类")
            break
    rows = con.execute(
        "SELECT name FROM core_school WHERE " + " AND ".join(where) + " ORDER BY name",
        params).fetchall()
    if not rows:
        return []
    names = [r["name"] for r in rows]
    label = ("、".join(desc) + "高校") if desc else "高校"
    val = f"{place}{label}共 {len(rows)} 所：" + "、".join(names[:18]) + (" 等" if len(rows) > 18 else "")
    return [_fact(
        id=f"db:core_school:region:{place}:{'+'.join(desc) or 'all'}",
        title=f"{place} · {label}名单（库内）", value=val,
        org="教育部全国高等学校名单（库内 core_school）", source_url=MOE_URL,
        table="core_school", row_id=f"{place}:{len(rows)}",
        note="按教育部全国高等学校名单筛选；院校名单以教育部当年公布为准",
    )]


_MAJOR_GENERIC = {"技术", "工程", "科学", "管理", "方向", "专业", "学校", "大学", "学院", "类"}


def _major_keyword(con: sqlite3.Connection, question: str, year: int) -> str:
    """从问题中提取能在 2026 招生计划里命中的专业关键词（数据驱动，不靠猜）。"""
    q = _MAJOR_STOP.sub(" ", question or "")
    toks = [t for t in re.split(r"[^\u4e00-\u9fffA-Za-z0-9]+", q) if len(t) >= 2]
    bases = [r[0] for r in con.execute(
        "SELECT DISTINCT base_name FROM core_program WHERE year=? AND COALESCE(base_name,'')<>''",
        (year,))]
    for tok in toks[:4]:
        subs = sorted({tok[i:j] for i in range(len(tok)) for j in range(i + 2, len(tok) + 1)},
                      key=len, reverse=True)
        for s in subs[:24]:
            if s in _MAJOR_GENERIC:
                continue
            if not any(s in b for b in bases):
                continue
            like = f"%{s}%"
            cnt = con.execute(
                "SELECT COUNT(*) FROM core_program WHERE year=?"
                " AND (base_name LIKE ? OR enroll_name LIKE ?)", (year, like, like)).fetchone()[0]
            if cnt >= 3:
                return s
    return ""


def _major_facts(con: sqlite3.Connection, question: str) -> list[dict[str, Any]]:
    """专业层面事实：招生计划规模、2026 一段录取位次区间、位次靠前院校示例。"""
    year = _latest_program_year(con)
    if not year:
        return []
    kw = _major_keyword(con, question, year)
    if not kw:
        return []
    like = f"%{kw}%"
    stat = con.execute(
        "SELECT COUNT(*) n, COUNT(DISTINCT school_id) ns, COALESCE(SUM(plan_total),0) plan"
        " FROM core_program WHERE year=? AND (base_name LIKE ? OR enroll_name LIKE ?)",
        (year, like, like)).fetchone()
    if not stat or not stat["n"]:
        return []
    facts = [_fact(
        id=f"db:core_program:major:{kw}:{year}",
        title=f"{year} 年浙江招生 ·「{kw}」相关专业",
        value=f"{stat['ns']} 所院校、{stat['n']} 个招生单元，合计计划 {int(stat['plan'])} 人",
        year=year, org="浙江省教育考试院招生计划（库内 core_program）",
        source_url=_original_url(C.ref_plan_policy(year)),
        table="core_program", row_id=f"major:{kw}:{year}",
        note="按专业基名/招生名称包含关键词统计，含大类招生",
    )]
    rk = con.execute(
        "SELECT MIN(a.min_rank) best, MAX(a.min_rank) worst, COUNT(*) n"
        " FROM core_program p JOIN admit_record a ON a.program_id=p.program_id"
        " WHERE p.year=? AND a.year=? AND a.batch='一段'"
        "   AND (p.base_name LIKE ? OR p.enroll_name LIKE ?)",
        (year, year, like, like)).fetchone()
    if rk and rk["best"] is not None:
        facts.append(_fact(
            id=f"db:admit_record:major:{kw}:{year}",
            title=f"{year} 年「{kw}」相关专业一段录取位次区间",
            value=f"最低录取位次从 {rk['best']} 到 {rk['worst']}（共 {rk['n']} 条一段录取记录）",
            year=year,             org="浙江省教育考试院投档录取数据（库内 admit_record）",
            source_url=_original_url(C.ref_admit_record(year, "一段")),
            table="admit_record", row_id=f"major:{kw}:{year}",
            note="位次数值越小越靠前；不同院校差异大，仅作范围参考",
        ))
    top = con.execute(
        "SELECT s.name, MIN(a.min_rank) best FROM core_program p"
        " JOIN core_school s ON s.school_id=p.school_id"
        " JOIN admit_record a ON a.program_id=p.program_id"
        " WHERE p.year=? AND a.year=? AND a.batch='一段'"
        "   AND (p.base_name LIKE ? OR p.enroll_name LIKE ?) AND a.min_rank IS NOT NULL"
        " GROUP BY p.school_id ORDER BY best LIMIT 6",
        (year, year, like, like)).fetchall()
    if top:
        val = "、".join(f"{r['name']}（{r['best']}）" for r in top)
        facts.append(_fact(
            id=f"db:admit_record:major:{kw}:{year}:top",
            title=f"{year} 年「{kw}」一段最低位次较靠前的院校（示例）",
            value=val, year=year,
            org="浙江省教育考试院投档录取数据（库内 admit_record）",
            source_url=_original_url(C.ref_admit_record(year, "一段")),
            table="admit_record", row_id=f"major:{kw}:{year}:top",
            note="按各校该关键词专业 2026 年一段最低位次升序取前 6，仅作择校参考，不代表综合排名",
        ))
    if any(k in (question or "") for k in ("就业", "前景", "薪资", "工资", "工作", "出路")):
        facts.append(_fact(
            id=f"db:ref_employment_metric:major:{kw}:none", tier="C",
            title=f"「{kw}」相关专业官方就业指标", value=None,
            org="项目内 ref_employment_metric", table="ref_employment_metric",
            row_id=f"major:{kw}",
            note="库内没有该专业层面的官方就业指标；培养方向可查教育部专业目录/阳光高考专业库，"
                 "第三方薪资数据不作为回答依据",
        ))
    return facts


def _rank_band_facts(con: sqlite3.Connection, question: str) -> list[dict[str, Any]]:
    """「位次 5000 能上什么学校」「620 分能报哪些学校」：按往年一段最低位次附近给范围参考。"""
    q = question or ""
    if not any(k in q for k in ("能上", "能报", "什么学校", "哪些学校", "哪些大学", "冲", "稳", "保")):
        return []
    rank: int | None = None
    m = re.search(r"(?:位次|排名)\s*(\d{3,6})", q) or re.search(r"(\d{3,6})\s*名", q)
    if m:
        rank = int(m.group(1))
    if rank is None:
        m2 = re.search(r"(\d{3})\s*分", q)
        if m2:
            score = int(m2.group(1))
            r = con.execute(
                "SELECT cumulative FROM admit_score_rank"
                " WHERE year=(SELECT MAX(year) FROM admit_score_rank)"
                "   AND category='普通类' AND score=?", (score,)).fetchone()
            if r and r["cumulative"]:
                rank = int(r["cumulative"])
    if rank is None or rank < 100:
        return []
    year = con.execute("SELECT MAX(year) FROM admit_record WHERE batch='一段'").fetchone()[0]
    if not year:
        return []
    m3 = re.search(r"(20\d{2})", q)
    if m3:
        want = int(m3.group(1))
        if want <= year and con.execute(
                "SELECT 1 FROM admit_record WHERE year=? AND batch='一段' LIMIT 1",
                (want,)).fetchone():
            year = want
    lo, hi = int(rank * 0.92), int(rank * 1.12)
    rows = con.execute(
        "SELECT s.name, MIN(a.min_rank) best FROM admit_record a"
        " JOIN core_program p ON p.program_id=a.program_id"
        " JOIN core_school s ON s.school_id=p.school_id"
        " WHERE a.year=? AND a.batch='一段' AND a.min_rank BETWEEN ? AND ?"
        "   AND COALESCE(s.merged_into,'')=''"
        " GROUP BY s.school_id ORDER BY ABS(MIN(a.min_rank) - ?) LIMIT 8",
        (year, lo, hi, rank)).fetchall()
    if not rows:
        return []
    facts = _control_line_facts(con, f"{year} 年一段线")
    val = "、".join(f"{r['name']}（{r['best']}）" for r in rows)
    facts.append(_fact(
        id=f"db:admit_record:band:{year}:{rank}",
        title=f"位次约 {rank} 名附近的院校参考（{year} 年一段最低位次）",
        value=val, year=year,
        org="浙江省教育考试院投档录取数据（库内 admit_record）",
        source_url=_original_url(C.ref_admit_record(year, "一段")),
        table="admit_record", row_id=f"band:{year}:{rank}",
        note=f"按 {year} 年一段最低位次在考生位次约 0.92–1.12 倍区间筛选，仅作范围参考，"
             "不构成录取承诺；具体以当年计划和「相对把握度」为准",
    ))
    return facts


def _authority_source_facts() -> list[dict[str, Any]]:
    """权威机构官网入口（来自项目 authority_sources 台账），供 AI 回答与用户查证引用。"""
    want = {
        "AUTH-ZJZS-001": ("浙江省教育考试院", "https://www.zjzs.net"),
        "AUTH-MOE-001": ("教育部", "http://www.moe.gov.cn"),
        "AUTH-CHSI-001": ("教育部阳光高考平台", "https://gaokao.chsi.com.cn"),
    }
    out: list[dict[str, Any]] = []
    path = ROOT / "data" / "registry" / "authority_sources.csv"
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                sid = (row.get("source_id") or "").strip()
                if sid not in want:
                    continue
                name, url = want[sid]
                types = (row.get("data_types") or "").strip()
                if len(types) > 80:
                    types = types[:80] + "…"
                out.append(_fact(
                    id=f"authority:{sid}", title=f"{name}官网",
                    value=f"{url}（{types}）" if types else url,
                    org=name, source_url=url, table="authority_sources", row_id=sid,
                    note="权威机构官网入口，可用于核对原文",
                ))
    except OSError:
        pass
    if not out:
        out = [_fact(
            id="authority:AUTH-ZJZS-001", title="浙江省教育考试院官网",
            value="https://www.zjzs.net", org="浙江省教育考试院",
            source_url="https://www.zjzs.net", table="authority_sources",
            row_id="AUTH-ZJZS-001", note="权威机构官网入口",
        )]
    return out


def find_schools(question: str) -> list[tuple[str, str]]:
    """识别问题中提到的全部院校（含口语简称，长名优先、互不重叠、按出现顺序），用于多校对比。"""
    names, _ids = info_ai.school_index()
    hits = school_aliases.resolve_in_question(question, names, info_ai.school_canonicals())
    if not hits:
        return []
    out: list[tuple[str, str]] = []
    con = _conn()
    try:
        for h in hits:
            sid = h["school_id"]
            r = con.execute("SELECT name FROM core_school WHERE school_id=?", (sid,)).fetchone()
            out.append((sid, r["name"] if r else h["canonical"]))
    finally:
        con.close()
    return out


def _multi_school_facts(question: str, schools: list[tuple[str, str]]) -> list[dict[str, Any]]:
    """多校对比：每校取基本登记 + 学费 + 学科评估 + 最新一段录取概况，控制总条数。"""
    aspects = aspects_of(question) | {"fee", "discipline", "admission"}
    y = _question_year(question)
    con = _conn()
    try:
        facts: list[dict[str, Any]] = []
        for sid, name in schools[:4]:
            facts += _school_profile(con, sid, {"profile", "fee", "location"}, year=y)
            facts += _discipline_facts(con, sid, name)[:1]
            adm = _admission_facts(con, sid, name, question)
            # 多校对比只保留 2026 一段概况，避免明细淹没对比
            facts += [f for f in adm if "一段录取概况" in f["title"]][:1]
        return facts
    finally:
        con.close()


def gather_general(question: str) -> list[dict[str, Any]]:
    """AI 通用参考回答的资料集合：库内证据 + 权威机构官网入口（每条带出处）。

    任何问题都会返回非空列表（最差也会带 3 个权威机构官网入口），供「AI 资讯助手」
    在规则库/证据检索均未命中时，仍能结合库内信息与权威机构入口给出精要参考。
    """
    facts = gather(question)
    if not facts:
        sid, name = find_school(question)
        if sid:
            con = _conn()
            try:
                facts = _school_profile(con, sid, {"profile", "fee", "location"},
                                        year=_question_year(question))
                facts += _discipline_facts(con, sid, name)
                facts += [f for f in _admission_facts(con, sid, name, question) if "招生计划" in f["title"]][:1]
            finally:
                con.close()
    facts = list(facts) + _authority_source_facts()
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for f in facts:
        if f["id"] in seen:
            continue
        seen.add(f["id"])
        out.append(f)
    return out[:10]


def gather(question: str) -> list[dict[str, Any]]:
    """返回按问题检索到的证据事实（每条带出处）；查不到返回空列表。"""
    schools = find_schools(question)
    if len(schools) >= 2:
        return _multi_school_facts(question, schools)
    if len(schools) == 1:
        sid, name = schools[0]
        aspects = aspects_of(question)
        y = _question_year(question)
        con = _conn()
        try:
            facts = _school_profile(con, sid, aspects, year=y)
            # 「XX怎么样」这类无具体主题的泛问：只给基本登记太单薄，补上学科与招生概况。
            if len(aspects) == 1 and any(k in (question or "") for k in ("怎么样", "怎样", "好不好", "如何", "介绍", "了解")):
                aspects = aspects | {"discipline", "admission"}
                facts = _school_profile(con, sid, aspects, year=y)
            if "discipline" in aspects:
                facts += _discipline_facts(con, sid, name)
            if "employment" in aspects:
                facts += _employment_facts(con, sid, name)
            if "admission" in aspects:
                adm = _admission_facts(con, sid, name, question)
                if len(aspects) == 1:
                    adm = [f for f in adm if "招生计划" in f["title"]][:1]
                facts += adm
            if "gate" in aspects:
                facts += _charter_facts(con, sid, name, question, year=y)
            if "life" in aspects:
                facts += _life_facts(con, sid, name)
            # 明确索取某年招生章程原文时，直接附校方当年原文页（只给可点开链接，不编造条款）
            if y and "章程" in (question or ""):
                orig = C.ref_school_charter_original(sid, y)
                if orig:
                    url = orig["source_url"]
                    if not any((f.get("source_url") or "") == url for f in facts):
                        facts.append(_fact(
                            id=f"db:school_charter_original:{sid}:{y}",
                            title=f"{name} · {y} 年普通高校招生章程原文",
                            value=f"请点开校方本科招生网 {y} 年招生章程原文核对完整条款",
                            year=y, org=orig.get("org") or "高校本科招生网",
                            source_url=url, table="school_charter_original",
                            row_id=f"{sid}:{y}",
                            note="校方当年招生章程原文页，供核对学费、体检、录取规则等全部条款",
                        ))
            return facts
        finally:
            con.close()
    facts = _topic_facts(question)
    if facts:
        return facts
    con = _conn()
    try:
        for fn in (_control_line_facts, _region_school_facts, _major_facts, _rank_band_facts):
            facts = fn(con, question)
            if facts:
                return facts
        return []
    finally:
        con.close()
