#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""压线单元诚实展示回归（只读）。

守四件事：
  1. 计数口径：只认「投档分 = 当年批次线 AND min_rank IS NULL」；
  2. 不造位次：详情里没有预测/档位/把握度字段，也不给批次线位次冒充专业位次；
  3. 不串段：同一 program_id 有一段压线与二段实位次时，按 batch 精确取；
  4. 缺口页打通：总览与单校页都能看到这层「不知道」。

用法：
    python tools/test_line_units.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "webapp"))
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT))

import gaps  # noqa: E402
import line_units  # noqa: E402
import service  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
PASS = 0
FAIL = 0
FAILS: list[str] = []


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(msg)
        print(f"  FAIL  {msg}")


def ro() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def check_counts(con: sqlite3.Connection) -> dict:
    print("=== 1. 计数口径 ===")
    s = line_units.summary(con, 2026)
    by_batch = {b["batch"]: b for b in s["batches"]}
    for batch, line_name in (("一段", "一段线"), ("二段", "二段线")):
        n = con.execute(
            """SELECT COUNT(*) FROM admit_record a
               JOIN core_program p ON p.program_id=a.program_id
               JOIN admit_control_line l
                 ON l.year=a.year AND l.category='普通类' AND l.line_name=?
                AND l.score=a.min_score
               WHERE a.year=2026 AND a.batch=? AND a.min_rank IS NULL""",
            (line_name, batch)).fetchone()[0]
        ok(by_batch.get(batch, {}).get("units") == n,
           f"{batch}压线单元计数 {by_batch.get(batch, {}).get('units')} = 库内 {n}")
    ok(by_batch["一段"]["units"] == 1140, "2026 一段压线单元为 1,140（与 G-23 口径一致）")
    ok(by_batch["一段"]["line_score"] == 494, "一段线与投档分都是 494")
    ok(by_batch["一段"]["line_rank_at"] == 184816, "一段线位次 184,816 只作线说明，不当专业位次")
    ok(s["total"]["units"] == sum(b["units"] for b in s["batches"]), "总数等于各批次之和")
    return s


def check_list(con: sqlite3.Connection) -> None:
    print("=== 2. 清单不造位次 ===")
    d = line_units.units(con, 2026, "一段", limit=25)
    ok(d["total"] == 1140, "清单总数与总览一致")
    ok(len(d["rows"]) == 25, "分页生效")
    for r in d["rows"]:
        ok(r["min_rank"] is None and r["rank_text"] == "未公布",
           f"{r['program_id']} 位次字段保持未公布")
        ok(r["min_score"] == r["line_score"],
           f"{r['program_id']} 投档分等于批次线")
    # 只查字段名：notice 文案里必须**否定式**出现「不给把握度」。
    keys = set().union(*(set(r) for r in d["rows"]))
    for bad in ("pred_rank", "admit_prob", "tier", "prob_min", "estimated"):
        ok(bad not in keys, f"压线清单不含误导字段：{bad}")
    ok("不给相对把握度" in d["rows"][0]["notice"], "文案明确不给相对把握度")
    ok(d["rows"][0]["notice"] == line_units.NOTICE,
       "文案位由 notice 统一承载，数据字段保持事实陈述")


def check_detail(con: sqlite3.Connection) -> None:
    print("=== 3. 可点开但不给位次 / 不串段 ===")
    pid = line_units.units(con, 2026, "一段", limit=1)["rows"][0]["program_id"]
    d = service.program_detail(pid, batch="一段", year=2026)
    ok(d is not None and d.get("line_unit") is True, "压线单元详情可打开")
    ok(d.get("min_rank") is None and d.get("forecast") is None, "详情不提供末位位次与预测")
    ok(d.get("notice") and "不" in d["notice"], "详情写明不推测、不进方案、不给把握度")
    for bad in ("admit_prob", "tier", "prob_min", "pred_rank"):
        ok(bad not in d, f"压线详情不含引擎字段：{bad}")
    # 同 program_id 在二段有真实位次：按 batch 取不能被压线详情顶掉。
    two = con.execute(
        "SELECT 1 FROM admit_record WHERE program_id=? AND batch='二段' AND min_rank IS NOT NULL",
        (pid,)).fetchone()
    if two:
        d2 = service.program_detail(pid, batch="二段", year=2026)
        ok(d2 and d2.get("batch") == "二段" and not d2.get("line_unit"),
           "同一单元按二段查询仍返回真实二段行（批次隔离）")
    else:
        ok(True, "该样例没有二段行，跳过批次隔离检查")

    cnt = con.execute(
        """SELECT COUNT(*) FROM vol_rank_forecast f
           WHERE f.target_year=2026 AND f.batch='一段'
             AND f.lineage_key IN (
                 SELECT p.lineage_key FROM admit_record a
                 JOIN core_program p ON p.program_id=a.program_id
                 WHERE a.year=2026 AND a.batch='一段' AND a.min_rank IS NULL)"""
    ).fetchone()[0]
    ok(cnt == 0, "压线血缘没有任何位次预测行")


def check_gaps(con: sqlite3.Connection) -> None:
    print("=== 4. 缺口页打通 ===")
    g = gaps.summary(limit=5)
    line = g.get("line_units") or {}
    ok(line.get("total", {}).get("units") == 1140 + 541, "总览包含全部压线单元")
    ok(line.get("ranking") == "not_included" and line.get("confidence") == "not_provided",
       "总览显式声明不排序、不给把握度")
    sid = line_units.units(con, 2026, "一段", limit=1)["rows"][0]["school_id"]
    one = gaps.by_school(sid)
    ok((one.get("line_units") or {}).get("school_id") == sid, "单校缺口页包含压线层")
    ok(one["line_units"]["total_units"] >= 1, "该校压线单元计数非空")


def check_frontend() -> None:
    print("=== 5. 前端入口与措辞 ===")
    html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    for token in ('data-view="line"', 'id="view-line"', 'id="line-rows"',
                  '/api/line-units/summary', '/api/line-units/list',
                  '/api/reference/program/', "位次未公布", "不进方案"):
        ok(token in html, f"前端包含入口/文案：{token}")
    # 「投档分=一段线」不能写成「录取概率」；对外统一「相对把握度」。
    ok("录取概率" not in html.split('id="view-line"')[1].split("</section>")[0],
       "压线页不使用「录取概率」措辞")


def main() -> int:
    before = DB.stat()
    con = ro()
    try:
        check_counts(con)
        check_list(con)
        check_detail(con)
        check_gaps(con)
    finally:
        con.close()
    check_frontend()
    after = DB.stat()
    ok(before.st_mtime_ns == after.st_mtime_ns and before.st_size == after.st_size,
       "回归只读：DB 文件未变")
    print(f"\n=== 结果：{PASS} PASS / {FAIL} FAIL ===")
    if FAILS:
        print("\n".join(" - " + x for x in FAILS))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
