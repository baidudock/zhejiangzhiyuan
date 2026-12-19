#!/usr/bin/env python3
"""校级就业展示回归（家长端 + 院校详情）。

钉住四个真实失效姿势：
  1. 校级指标必须带届次/学历层/校方原文链接，不能只显示一个裸数字；
  2. 隔离/作废行不得进入展示（[QUARANTINED] / [SUPERSEDED]）；
  3. 校级整体值不得冒充专业级就业（两块必须并存、且口径提示明确）；
  4. 前端必须真的渲染后端新增的 school_employment / school_metrics 字段。

用法：python tools/test_school_employment_display.py
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))
sys.path.insert(0, str(ROOT))

import analysis  # noqa: E402
import parent_report  # noqa: E402
import service  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", msg)


DB = ROOT / "data" / "gaokao.db"
con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
con.row_factory = sqlite3.Row

# 本批 11 条（metric_id 430–440）
batch = con.execute(
    "SELECT m.metric_id, s.name AS school, m.school_id, m.metric_code, "
    "m.value_num, m.grad_year, m.level_scope, m.source_url, m.note "
    "FROM ref_employment_metric m JOIN core_school s ON s.school_id=m.school_id "
    "WHERE m.metric_id BETWEEN 430 AND 440 ORDER BY m.metric_id").fetchall()
ok(len(batch) == 11, f"本批 11 条入库完整（实得 {len(batch)}）")
ok(all(r["source_url"] and r["grad_year"] and r["level_scope"] for r in batch),
   "本批每条都有届次/学历层/原文链接")

sids = list(dict.fromkeys(r["school_id"] for r in batch))
res = analysis.school_level_employment(sids)
ok(res["available"] and res["metric_count"] >= 11,
   f"共用查询覆盖本批（{res['metric_count']} 条）")
by_id = {m["metric_id"]: m for s in res["schools"] for m in s["metrics"]}
for r in batch:
    m = by_id.get(r["metric_id"])
    ok(m is not None, f"#{r['metric_id']} {r['school']} 出现在展示数据里")
    if m:
        ok(abs(m["value"] - r["value_num"]) < 0.001 and m["grad_year"] == r["grad_year"],
           f"#{r['metric_id']} 数值与届次一致")
        ok(m["source_url"] == r["source_url"] and bool(m["metric_name"]),
           f"#{r['metric_id']} 原文链接与中文指标名齐备")
    ok("[QUARANTINED]" not in (r["note"] or "") and
       "[SUPERSEDED]" not in (r["note"] or ""),
       f"#{r['metric_id']} 不是隔离/作废行")

# 隔离行不得展示：造一个明确带 [QUARANTINED] 的库内行，确认被排除
qrow = con.execute("""SELECT m.school_id, s.name FROM ref_employment_metric m
    JOIN core_school s ON s.school_id=m.school_id
    WHERE coalesce(m.note,'') LIKE '%[QUARANTINED]%' LIMIT 1""").fetchone()
if qrow:
    r2 = analysis.school_level_employment([qrow["school_id"]])
    ids = {m["metric_id"] for s in r2["schools"] for m in s["metrics"]}
    qids = {r[0] for r in con.execute(
        "SELECT metric_id FROM ref_employment_metric WHERE school_id=? "
        "AND coalesce(note,'') LIKE '%[QUARANTINED]%'", (qrow["school_id"],))}
    ok(not (ids & qids), "隔离行不进入校级展示")

# 家长报告：真实方案必须含校级块，且与专业级块并存、口径提示明确
plan = "web-2026-一段-20000-物理化学生物"
rep = parent_report.one_page_report(plan)
ok(not rep.get("error"), f"家长报告可生成（{rep.get('error')}）")
se = rep.get("school_employment") or {}
ok(se.get("available"), "家长报告含校级就业证据块")
ok("校级整体" in (se.get("note") or ""), "校级块明写「校级整体」口径")
ok(isinstance(rep.get("major_employment"), dict), "专业级块仍并存，未被校级替换")
n_metrics = se.get("metric_count") or 0
ok(n_metrics > 0, f"家长报告校级指标非空（{n_metrics}）")
for s in se.get("schools") or []:
    for m in s.get("metrics") or []:
        ok(bool(m.get("grad_year")) and bool(m.get("level_scope")),
           "家长端校级指标带届次与学历层")
        ok(bool(m.get("source_url")), "家长端校级指标带校方原文链接")

# 院校详情接口响应结构（不经 HTTP，直接调底层）
sid = sids[0]
one = analysis.school_employment(sid)
one["school_metrics"] = analysis.school_level_employment([sid])
ok("data" in one and one["school_metrics"]["available"],
   "院校详情响应同时含专业级数据数组与校级指标块")

# 前端必须渲染新增字段
html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
ok("r.school_employment" in html and "seBlock" in html,
   "家长报告前端渲染 school_employment")
ok("school_metrics" in html, "单校分析前端渲染 school_metrics")
ok("不代表您报的这个专业" in html or "不代表单个专业" in html,
   "前端明写校级值不代表具体专业")
con.close()
print(f"PASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
