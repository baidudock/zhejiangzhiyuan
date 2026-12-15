"""压线招生单元：投档分等于当年批次线、但位次未公布的单元（只读展示）。

为什么单独一层（2026-12-15）：
  `v_program_line` 只收 `min_rank IS NOT NULL` 的行。2026 一段有 1,140 个
  投档分恰好等于一段线 494 的单元没有公布位次，它们被视图整体过滤掉，
  于是前端既搜不到、点不开，也没有任何解释 —— 家长只会以为系统漏了。
  正确做法不是给它造一个位次，而是**显式展示并说明我们不知道什么**。

铁律：
  1. 位次未公布就是未公布，禁止用批次线对应的累计人数冒充该专业位次；
  2. 不参与候选池排序、不进 80 志愿方案、不给相对把握度；
  3. 只做事实陈述，不推测「压线就能上」或「压线等于末位」。
"""
from __future__ import annotations

from typing import Any

BATCH_LINE = {"一段": "一段线", "二段": "二段线"}
DEFAULT_YEAR = 2026

NOTICE = (
    "这条记录的投档最低分等于当年批次线，官方没有公布对应的末位录取位次。"
    "系统不推测其位次，不把这条压线记录纳入排序与 80 志愿方案，也不给相对把握度；"
    "同一专业若在另一段另有公布位次的记录，那段按该段数据单独处理。"
    "请以当年实际投档结果为准。"
)

POLICY = (
    "投档分等于批次线只说明「最低分压在批次线上」，不等于位次已知，"
    "更不等于一定能录取。这里如实列出这些单元，不估算、不补位次、不参与排序。"
)

JOIN_LINE = """
JOIN admit_control_line l
  ON l.year = a.year
 AND l.category = '普通类'
 AND l.line_name = CASE a.batch
        WHEN '一段' THEN '一段线'
        WHEN '二段' THEN '二段线'
      END
 AND l.score = a.min_score
"""
BASE_FROM = f"""
FROM admit_record a
JOIN core_program p ON p.program_id = a.program_id
JOIN core_school s ON s.school_id = p.school_id
{JOIN_LINE}
"""
BASE_WHERE = """
WHERE a.min_rank IS NULL
  AND a.min_score IS NOT NULL
  AND a.batch IN ('一段', '二段')
"""


def summary(con, year: int = DEFAULT_YEAR) -> dict[str, Any]:
    """按批次统计压线单元（总数、院校数、批次线、批次线位次）。"""
    rows = con.execute(
        f"""SELECT a.batch AS batch, l.score AS line_score, l.rank_at AS rank_at,
                   COUNT(*) AS units, COUNT(DISTINCT p.school_id) AS schools,
                   SUM(a.plan_count) AS plan_count
            {BASE_FROM} {BASE_WHERE}
              AND a.year = ?
            GROUP BY a.batch, l.score, l.rank_at
            ORDER BY CASE a.batch WHEN '一段' THEN 1 ELSE 2 END""",
        (year,)).fetchall()
    batches = [{
        "batch": r["batch"], "line_score": r["line_score"],
        "line_rank_at": r["rank_at"], "units": r["units"],
        "schools": r["schools"], "plan_count": r["plan_count"],
        "note": NOTICE,
    } for r in rows]
    total = con.execute(
        f"""SELECT COUNT(*) AS units, COUNT(DISTINCT p.school_id) AS schools
            {BASE_FROM} {BASE_WHERE} AND a.year = ?""", (year,)).fetchone()
    return {
        "generated_from": "data/gaokao.db（只读：admit_record + admit_control_line）",
        "year": year,
        "policy": POLICY,
        "notice": NOTICE,
        "batches": batches,
        "total": {"units": total["units"], "schools": total["schools"]},
        # 这两个字段是给回归测试用的硬约束：有值即为口径击穿。
        "ranking": "not_included",
        "confidence": "not_provided",
    }


def units(con, year: int = DEFAULT_YEAR, batch: str = "一段",
          school_id: str | None = None, keyword: str | None = None,
          limit: int = 200, offset: int = 0) -> dict[str, Any]:
    """压线单元清单，按校名/专业名排序，可分页、可按校筛。"""
    if batch not in BATCH_LINE:
        raise ValueError(f"不支持的批次：{batch}")
    where = BASE_WHERE + " AND a.year = ? AND a.batch = ?"
    args: list[Any] = [year, batch]
    if school_id:
        where += " AND p.school_id = ?"
        args.append(school_id)
    if keyword:
        where += " AND (s.name LIKE ? OR p.enroll_name LIKE ?)"
        args.extend([f"%{keyword}%", f"%{keyword}%"])
    total = con.execute(
        f"SELECT COUNT(*) {BASE_FROM} {where}", args).fetchone()[0]
    rows = con.execute(
        f"""SELECT a.program_id, p.school_id, s.name AS school_name,
                   p.enroll_name, p.enroll_level, p.major_id, p.lineage_key,
                   a.year, a.batch, a.min_score, l.score AS line_score,
                   l.rank_at AS line_rank_at, a.min_rank,
                   a.plan_count, a.admit_count, a.source
            {BASE_FROM} {where}
            ORDER BY s.name, p.enroll_name, a.program_id
            LIMIT ? OFFSET ?""",
        (*args, limit, offset)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["status_code"] = "RANK_NOT_PUBLISHED"
        d["rank_text"] = "未公布"
        d["notice"] = NOTICE
        out.append(d)
    return {
        "generated_from": "data/gaokao.db（只读）",
        "year": year, "batch": batch, "policy": POLICY, "notice": NOTICE,
        "total": total, "limit": limit, "offset": offset, "rows": out,
    }


def by_school(con, school_id: str, year: int = DEFAULT_YEAR) -> dict[str, Any]:
    """单校的压线单元：让「这所学校为什么搜不到/进不了方案」有答案。"""
    s = con.execute("SELECT school_id, name FROM core_school WHERE school_id = ?",
                    (school_id,)).fetchone()
    if s is None:
        return {"error": "院校不存在"}
    rows = con.execute(
        f"""SELECT a.batch, COUNT(*) AS units,
                   l.score AS line_score, l.rank_at AS line_rank_at
            {BASE_FROM} {BASE_WHERE}
              AND a.year = ? AND p.school_id = ?
            GROUP BY a.batch, l.score, l.rank_at
            ORDER BY CASE a.batch WHEN '一段' THEN 1 ELSE 2 END""",
        (year, school_id)).fetchall()
    sample = con.execute(
        f"""SELECT a.program_id, p.enroll_name, a.batch, a.min_score,
                   a.plan_count, l.score AS line_score
            {BASE_FROM} {BASE_WHERE}
              AND a.year = ? AND p.school_id = ?
            ORDER BY a.batch, p.enroll_name LIMIT 20""",
        (year, school_id)).fetchall()
    return {
        "school_id": s["school_id"], "school_name": s["name"], "year": year,
        "policy": POLICY, "notice": NOTICE,
        "batches": [dict(r) for r in rows],
        "total_units": sum(r["units"] for r in rows),
        "sample": [dict(r) for r in sample],
    }


def line_only_detail(con, program_id: str) -> dict[str, Any] | None:
    """给压线单元一个可点开的详情：只讲事实，不给位次/预测/把握度。"""
    r = con.execute(
        f"""SELECT a.program_id, a.year, a.batch, a.min_score, a.min_rank,
                   a.plan_count, a.admit_count, a.source,
                   p.school_id, p.enroll_name, p.enroll_level, p.major_id,
                   p.lineage_key, s.name AS school_name,
                   s.website, s.admission_url, s.career_url,
                   s.website_verify, s.website_source, s.website_checked_at,
                   l.score AS line_score, l.rank_at AS line_rank_at
            {BASE_FROM}
            WHERE a.program_id = ? AND a.min_rank IS NULL
            LIMIT 1""",
        (program_id,)).fetchone()
    if r is None:
        return None
    d = dict(r)
    return {
        "program_id": d["program_id"], "school_id": d["school_id"],
        "school_name": d["school_name"], "enroll_name": d["enroll_name"],
        "enroll_level": d["enroll_level"], "year": d["year"],
        "batch": d["batch"], "min_score": d["min_score"],
        "min_rank": None, "line_score": d["line_score"],
        "line_rank_at": d["line_rank_at"], "plan_count": d["plan_count"],
        "admit_count": d["admit_count"], "source": d["source"],
        "lineage_key": d["lineage_key"],
        "line_unit": True, "line_status": "RANK_NOT_PUBLISHED",
        "notice": NOTICE, "policy": POLICY,
        "forecast": None, "forecast_note": NOTICE,
        "history": [], "own_history": [], "employment": [],
        "employment_state": "not_applicable",
        "reputation_labels": [],
        "school_site": {
            "website": d["website"], "admission_url": d["admission_url"],
            "career_url": d["career_url"],
            "website_verify": d["website_verify"],
            "website_source": d["website_source"],
            "website_checked_at": d["website_checked_at"],
        },
    }
