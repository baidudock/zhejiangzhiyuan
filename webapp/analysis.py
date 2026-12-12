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
from typing import Any

import service

LIVE = ("coalesce(note,'') NOT LIKE '%[QUARANTINED]%' "
        "AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'")


def _rows(con: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in con.execute(sql, args).fetchall()]


def search_schools(keyword: str, limit: int = 20) -> dict[str, Any]:
    """按校名找 school_id（分析页用；只返回身份信息，不返回指标）。"""
    con = service.connect()
    try:
        rows = _rows(con, """SELECT school_id, name, level, province, city
                              FROM core_school WHERE name LIKE ?
                              ORDER BY (name=?) DESC, name LIMIT ?""",
                     (f"%{keyword}%", keyword, limit))
        return {"keyword": keyword, "results": rows}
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
