"""分析工具箱 L1+L2：原子查询 + 可复用指标。

设计口径（与 `docs/架构设计/36` 的 skill 框架对齐）：
  L0 数据契约：只取存活行；位次越小越好；跨年只能按 `lineage_key` 串；
              就业指标必须按「本校 + 本专业 + 本层次」关联。
  L1 原子查询：`rank_trend` / `school_major_trend` / `live_employment`。
  L2 指标：`rank_deviation_scan`（位次偏差扫描）/ `school_employment`（校级专业就业汇总）。

★ 本模块只做查询与派生指标，**不重算引擎落库的档位与相对把握度**。
  所有结果都能回指到底表行（program_id / lineage_key / 就业行 id）。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path
from typing import Any

import service

ROOT = Path(__file__).resolve().parents[1]

LIVE = ("coalesce(note,'') NOT LIKE '%[QUARANTINED]%' "
        "AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'")


def _rows(con: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in con.execute(sql, args).fetchall()]


def search_schools(keyword: str, limit: int = 20) -> dict[str, Any]:
    """按校名找 school_id（分析页用；只返回身份信息，不返回指标）。

    ★ 2026-12-17：**更名旧称也能搜到**。旧名经 `core_school_alias` 归一到现行
      院校后再返回，避免家长搜「上海电力学院」查不到「上海电力大学」。
      命中结果按 canonical 去重（同一所学校不出现两次）。
    """
    con = service.connect()
    try:
        rows = _rows(con, """SELECT school_id, name, level, province, city
                              FROM core_school WHERE name LIKE ?
                              ORDER BY (name=?) DESC, name LIMIT ?""",
                     (f"%{keyword}%", keyword, limit))
        sys.path.insert(0, str(ROOT / "etl"))
        from school_alias_index import build_school_name_index
        idx = build_school_name_index(con)

        cands: list[str] = []
        exact = idx.get((keyword or "").strip())
        if exact:
            cands.append(exact)
        for r in rows:
            sid = idx.get((r["name"] or "").strip(), r["school_id"])
            if sid and sid not in cands:
                cands.append(sid)
        cands = cands[:max(1, limit)]
        if not cands:
            return {"keyword": keyword, "results": []}
        ph = ",".join("?" * len(cands))
        detail = _rows(con, """SELECT school_id, name, level, province, city
                               FROM core_school WHERE school_id IN (%s)
                               ORDER BY (name=?) DESC, name""" % ph,
                      tuple(cands) + (keyword,))
        return {"keyword": keyword, "results": detail}
    finally:
        con.close()


def rank_trend(program_id: str) -> dict[str, Any]:
    """同一血缘的历年投档位次趋势（改名/换代码后仍连得上）。"""
    con = service.connect()
    try:
        base = con.execute(
            """SELECT program_id, lineage_key, year, school_id FROM core_program
                WHERE program_id=?""", (program_id,)).fetchone()
        if base is None:
            return {"program_id": program_id, "history": [], "note": "招生单元不存在"}
        hist = _rows(con, """SELECT p.year, a.batch, a.min_score, a.min_rank,
                                    a.avg_score, a.plan_count, a.admit_count,
                                    a.program_id
                             FROM admit_record a
                             JOIN core_program p ON p.program_id=a.program_id
                            WHERE p.lineage_key=?
                            ORDER BY p.year, a.batch""",
                     (base["lineage_key"],))
        for h in hist:
            prev = None
            for x in hist:
                if x["year"] == h["year"] - 1 and x["batch"] == h["batch"]:
                    prev = x
                    break
            h["rank_delta"] = (h["min_rank"] - prev["min_rank"]
                               if prev and h["min_rank"] and prev["min_rank"] else None)
        return {"program_id": program_id, "lineage_key": base["lineage_key"],
                "history": hist}
    finally:
        con.close()


def rank_deviation_scan(year: int = 2025, baseline_year: int = 2024,
                        threshold: int = 3000, batch: str | None = None,
                        limit: int = 100) -> dict[str, Any]:
    """近两年位次偏差扫描：`|target - baseline| >= threshold` 的血缘。

    位次越小越好，所以 delta>0 表示「门槛放松/位次变大」，
    delta<0 表示「门槛收紧/位次变小」。两者都可能值得关注，故取绝对值。
    """
    if year == baseline_year:
        raise ValueError("目标年与基准年不能相同")
    if threshold < 0:
        raise ValueError("阈值不能为负")
    con = service.connect()
    try:
        cond, args = "", []
        if batch:
            cond = " AND a.batch=?"
            args.append(batch)
        # ★ 必须按 (lineage_key, batch) 配对：一段与二段是两次独立投档，
        #   位次量级差一个数量级。只按 lineage 配对会把跨段误报成
        #   「偏差 17 万名」（南昌工学院 66648→246346 就是这种假阳性）。
        cte = f"""
            WITH r AS (
              SELECT p.lineage_key, p.year, a.batch, MIN(a.min_rank) min_rank
                FROM admit_record a JOIN core_program p ON p.program_id=a.program_id
               WHERE a.min_rank IS NOT NULL AND p.lineage_key IS NOT NULL
                 AND p.year IN (?,?){cond}
               GROUP BY p.lineage_key, p.year, a.batch)
            SELECT b.lineage_key, b.batch, b.min_rank base_rank,
                   t.min_rank target_rank, t.min_rank-b.min_rank delta
              FROM r b JOIN r t
                ON b.lineage_key=t.lineage_key AND b.batch=t.batch
             WHERE b.year=? AND t.year=? AND ABS(t.min_rank-b.min_rank)>=?"""
        base_args = (baseline_year, year, *(args or []),
                     baseline_year, year, threshold)
        total = con.execute("WITH x AS (" + cte + ") SELECT COUNT(*) FROM x",
                            base_args).fetchone()[0]
        rows = _rows(con, cte + " ORDER BY ABS(t.min_rank-b.min_rank) DESC LIMIT ?",
                     base_args + (limit,))
        for r in rows:
            info = con.execute("""SELECT p.school_id, p.base_name, p.enroll_name,
                                         a.program_id
                                    FROM core_program p JOIN admit_record a
                                      ON a.program_id=p.program_id
                                   WHERE p.lineage_key=? AND a.year=? AND a.batch=?
                                   ORDER BY a.program_id LIMIT 1""",
                               (r["lineage_key"], year, r["batch"])).fetchone()
            if info:
                r["school_id"] = info["school_id"]
                r["major"] = info["base_name"] or info["enroll_name"]
                r["program_id"] = info["program_id"]
                sch = con.execute("SELECT name FROM core_school WHERE school_id=?",
                                  (info["school_id"],)).fetchone()
                r["school"] = sch["name"] if sch else ""
        return {"year": year, "baseline_year": baseline_year,
                "threshold": threshold, "batch": batch, "total": total,
                "returned": len(rows), "rows": rows}
    finally:
        con.close()


def school_major_trend(school_id: str, major: str) -> dict[str, Any]:
    """某校某专业（按 base_name）的逐年位次趋势。"""
    con = service.connect()
    try:
        rows = _rows(con, """SELECT p.year, p.program_id, a.batch, a.min_rank,
                                    a.min_score, a.plan_count
                             FROM core_program p JOIN admit_record a
                               ON a.program_id=p.program_id
                            WHERE p.school_id=? AND p.base_name=?
                              AND a.min_rank IS NOT NULL
                            ORDER BY p.year, a.batch""", (school_id, major))
        return {"school_id": school_id, "major": major, "rows": rows}
    finally:
        con.close()


SCHOOL_METRIC_CN = {
    "graduation_rate": ("毕业去向落实率", "校级总体/对应学历层的毕业去向落实率"),
    "employment_rate": ("就业率", "该校该届的就业率（与落实率不同口径，不混用）"),
    "further_study_rate": ("境内升学率", "只含境内升学，不含出国出境"),
    "overseas_study_rate": ("出国出境率", "出国出境留学的占比"),
    "avg_monthly_salary": ("平均月收入", "校方报告的毕业生实际月收入，不是期待薪酬"),
    "region_zhejiang_share": ("省内就业占比", "在浙江省内就业的毕业生占比"),
}


def school_level_employment(school_ids: list[str]) -> dict[str, Any]:
    """方案内院校的校级就业指标（只读、只取存活行）。

    与专业级就业严格分层：校级值不能顶替专业级，前端必须明写这一点。
    每条携带届次、学历层、来源标题与原文链接，供家长逐条核对。
    """
    ids: list[str] = []
    seen: set[str] = set()
    for sid in school_ids:
        if sid and sid not in seen:
            seen.add(sid)
            ids.append(sid)
    if not ids:
        return {"available": False, "schools": []}
    con = service.connect()
    try:
        rows: list[dict[str, Any]] = []
        for i in range(0, len(ids), 200):
            chunk = ids[i:i + 200]
            ph = ",".join("?" * len(chunk))
            rows.extend(_rows(con, f"""SELECT m.school_id, s.name AS school_name,
                       m.metric_id, m.metric_code, m.value_num, m.unit, m.grad_year,
                       m.level_scope, m.source_title, m.source_url,
                       m.source_type, m.confidence, coalesce(m.note, '') AS note
                  FROM ref_employment_metric m
                  JOIN core_school s ON s.school_id = m.school_id
                 WHERE m.school_id IN ({ph}) AND m.grad_year IS NOT NULL AND {LIVE}
                 ORDER BY s.name, m.grad_year DESC, m.metric_code, m.level_scope""",
                             tuple(chunk)))
    finally:
        con.close()
    grouped: dict[str, dict[str, Any]] = {}
    for r in rows:
        cn, note = SCHOOL_METRIC_CN.get(
            r["metric_code"], (r["metric_code"], "按校方报告原文口径"))
        # ★ 2026-12-24 G-19 方案 B：离校快照口径行带 [CALIBER_TAG:...] 标注，
        #   必须显著透出，不得与年终值混排、不冒充年终口径。
        caliber_tag = ""
        if "[CALIBER_TAG:" in r["note"]:
            caliber_tag = r["note"].split("[CALIBER_TAG:", 1)[1].split("]", 1)[0]
            note = f"{note}（离校快照口径，非年终值）"
        e = grouped.setdefault(r["school_id"], {
            "school_id": r["school_id"], "school_name": r["school_name"],
            "metrics": []})
        e["metrics"].append({
            "metric_id": r["metric_id"], "metric_code": r["metric_code"],
            "metric_name": cn, "caliber_note": note,
            "caliber_tag": caliber_tag,
            "value": r["value_num"], "unit": r["unit"] or "%",
            "grad_year": r["grad_year"], "level_scope": r["level_scope"] or "全体",
            "source_title": r["source_title"], "source_url": r["source_url"],
            "source_type": r["source_type"], "confidence": r["confidence"],
        })
    out = [grouped[sid] for sid in ids if sid in grouped]
    return {
        "available": bool(out), "schools": out,
        "metric_count": sum(len(x["metrics"]) for x in out),
        "note": ("这里是校方就业质量报告中的校级整体指标，已核到原件并标注届次、"
                 "学历层与来源链接。校级数值不代表某个具体专业的就业情况；"
                 "某届未列出可能是校方未发布或尚未取到原件，均不代表就业好坏。"),
    }


def school_employment(school_id: str, grad_year: int | None = None) -> dict[str, Any]:
    """某校各专业就业画像汇总：按专业×层次×指标取最新届、样本量最大的存活行。"""
    con = service.connect()
    try:
        cond, args = "", [school_id]
        if grad_year:
            cond = " AND grad_year=?"
            args.append(grad_year)
        rows = _rows(con, f"""SELECT * FROM ref_major_employment
                              WHERE school_id=? AND {LIVE}{cond}
                              ORDER BY major_name, level_scope, metric_code, grad_year DESC""",
                     tuple(args))
        picked: dict[tuple, dict[str, Any]] = {}
        for r in rows:
            k = (r["major_name"], r["level_scope"] or "", r["metric_code"])
            prev = picked.get(k)
            if prev is None or ((r["grad_year"] or 0), (r["grad_count"] or 0)) > (
                    (prev["grad_year"] or 0), (prev["grad_count"] or 0)):
                picked[k] = r
        out: dict[tuple, dict[str, Any]] = {}
        for r in picked.values():
            k = (r["major_name"], r["level_scope"] or "")
            e = out.setdefault(k, {"major": r["major_name"],
                                   "level": r["level_scope"] or "", "metrics": []})
            e["metrics"].append({
                "id": r["id"], "metric_code": r["metric_code"],
                "value_num": r["value_num"], "unit": r["unit"],
                "grad_year": r["grad_year"], "grad_count": r["grad_count"],
                "employed_count": r["employed_count"],
                "source_url": r["source_url"], "source_type": r["source_type"],
            })
        result = sorted(out.values(), key=lambda x: (x["major"], x["level"]))
        return {"school_id": school_id, "grad_year": grad_year,
                "majors": len(result), "rows": len(rows), "data": result}
    finally:
        con.close()


# ---------------------------------------------------------------------------
# L2 指标：按门类 / 专业类聚合的位次与计划
# ---------------------------------------------------------------------------
GROUP_DIMS = ("category", "major_class")


def _round(v: float | None) -> int | None:
    return None if v is None else int(round(v))


def _median_rank(con: sqlite3.Connection, dim: str, grp: str, year: int,
                 batch: str, level: str | None) -> int | None:
    """组内本年最低位次的中位数（SQLite 无 median，用 OFFSET 取中位）。"""
    cond_lv, args = "", []
    if level:
        cond_lv, args = " AND p.enroll_level = ?", [level]
    row = con.execute(f"""
        WITH x AS (
          SELECT MIN(a.min_rank) v
            FROM admit_record a
            JOIN core_program p ON p.program_id = a.program_id
            JOIN core_major m ON m.major_id = p.major_id
           WHERE p.year = ? AND a.batch = ? AND m.{dim} = ?{cond_lv}
             AND a.min_rank IS NOT NULL
           GROUP BY p.lineage_key
           ORDER BY v)
        SELECT AVG(v) FROM (SELECT v FROM x
                             LIMIT 2 - (SELECT COUNT(*) FROM x) % 2
                            OFFSET (SELECT (COUNT(*) - 1) / 2 FROM x))""",
        (year, batch, grp, *args)).fetchone()
    return _round(row[0]) if row else None


def group_analysis(dim: str = "category", year: int = 2025,
                   baseline_year: int = 2024, batch: str = "一段",
                   level: str | None = None,
                   min_samples: int = 20, limit: int = 100) -> dict[str, Any]:
    """按学科门类（category）或专业类（major_class）聚合位次与计划。

    口径（不可省的几条）：
      · 分类只取 `core_major` 已由官方目录回填的门类/专业类；
        目录外名称（category IS NULL）单独计入分母，绝不猜分类。
      · 位次必须按 (lineage_key, batch) 配对，且**只在同一批次内**聚合；
        一段/二段量级差一个数量级，混算会把口径差异说成「门槛变化」。
      · 均值给「组内配对血缘均值」，另附 `median_rank` 中位数；
        位次分布长尾，只报均值容易被个别极端值带走。
      · 每组都给样本量 n（配对血缘数），n < min_samples 的组剔除并列进
        `dropped`，避免用几条样本讲趋势。
    """
    if dim not in GROUP_DIMS:
        raise ValueError(f"dim 只能是 {GROUP_DIMS}")
    if year == baseline_year:
        raise ValueError("目标年与基准年不能相同")
    if min_samples < 1:
        raise ValueError("min_samples 至少为 1")
    con = service.connect()
    try:
        # 1) 先给分母：本批次本年有分类的血缘 / 全部血缘
        cov = con.execute("""
            SELECT COUNT(DISTINCT p.lineage_key) total,
                   COUNT(DISTINCT CASE WHEN m.category IS NOT NULL
                                       THEN p.lineage_key END) classified
              FROM core_program p
              LEFT JOIN core_major m ON m.major_id = p.major_id
              JOIN admit_record a ON a.program_id = p.program_id
             WHERE p.year = ? AND a.batch = ?""",
            (year, batch)).fetchone()
        total_lineage, classified = cov["total"], cov["classified"]

        cond_lv, lv_args = "", []
        if level:
            cond_lv, lv_args = " AND p.enroll_level = ?", [level]
        sql = f"""
            WITH r AS (
              SELECT p.lineage_key, p.year, a.batch, m.{dim} AS grp,
                     MIN(a.min_rank) min_rank, SUM(a.plan_count) plan_count
                FROM admit_record a
                JOIN core_program p ON p.program_id = a.program_id
                JOIN core_major m ON m.major_id = p.major_id
               WHERE p.year IN (?, ?) AND a.batch = ?{cond_lv}
                 AND m.{dim} IS NOT NULL
               GROUP BY p.lineage_key, p.year, a.batch, m.{dim}),
            paired AS (
              SELECT b.grp grp, b.min_rank base_rank, t.min_rank target_rank,
                     b.plan_count base_plan, t.plan_count target_plan
                FROM r b JOIN r t
                  ON b.lineage_key = t.lineage_key AND b.batch = t.batch
               WHERE b.year = ? AND t.year = ?)
            SELECT grp, COUNT(*) n,
                   AVG(base_rank) base_rank, AVG(target_rank) target_rank,
                   AVG(target_rank - base_rank) delta,
                   AVG(base_plan) base_plan, AVG(target_plan) target_plan
              FROM paired GROUP BY grp"""
        raw = _rows(con, sql, (baseline_year, year, batch, *lv_args,
                               baseline_year, year))
        rows: list[dict[str, Any]] = []
        for r in raw:
            base_plan, target_plan = r["base_plan"], r["target_plan"]
            rows.append({
                "group": r["grp"], "n": r["n"],
                "base_rank": _round(r["base_rank"]),
                "target_rank": _round(r["target_rank"]),
                "median_rank": _median_rank(con, dim, r["grp"], year, batch, level),
                "delta": _round(r["delta"]),
                "base_plan": _round(base_plan),
                "target_plan": _round(target_plan),
                "plan_pct": (_round((target_plan - base_plan) / base_plan * 100)
                             if base_plan else None),
            })
        kept = [r for r in rows if r["n"] >= min_samples]
        dropped = [r for r in rows if r["n"] < min_samples]
        kept.sort(key=lambda x: (-x["n"], x["group"]))
        dropped.sort(key=lambda x: -x["n"])
        return {
            "dim": dim, "year": year, "baseline_year": baseline_year,
            "batch": batch, "level": level, "min_samples": min_samples,
            "denominator": {"total_lineage": total_lineage,
                            "classified_lineage": classified,
                            "unclassified_lineage": total_lineage - classified},
            "groups": kept[:limit], "returned": min(len(kept), limit),
            "group_count": len(kept), "dropped": dropped[:limit],
            "note": ("位次越小越好；delta>0 表示门槛放松。均值按组内配对血缘计算，"
                     "另给中位数。目录外名称不计入任何分组。"),
        }
    finally:
        con.close()
