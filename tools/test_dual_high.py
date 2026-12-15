#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""双高计划导入回归：只读。

守三件事：
  1. 原件可核：docx 表结构/档次分布与官方附件一致，来源登记 sha256 对得上；
  2. 挂接诚实：只按权威别名精确挂，升格更名未核实的留 NULL，不按相似猜；
  3. 展示克制：只讲办学身份，不是排名、不进档位与排序。

用法：
    python tools/test_dual_high.py
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "webapp"))
sys.path.insert(0, str(ROOT))

from dual_high_import import DOCX, EXPECTED, REGISTRY, parse_docx  # noqa: E402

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


def main() -> int:
    entries = parse_docx(DOCX)
    counts = Counter((e["plan_type"], e["grade"]) for e in entries)
    ok([(k, g, counts.get((k, g), 0)) for k, g, _ in EXPECTED]
       == list(EXPECTED), f"官方档次分布异常：{counts}")
    ok(len(entries) == 197, f"名单应 197 条，实际 {len(entries)}")
    reg = json.loads(REGISTRY.read_text(encoding="utf-8"))
    ok(reg["sha256"] == hashlib.sha256(DOCX.read_bytes()).hexdigest(),
       "来源登记 sha256 与本地方正附件不一致")
    ok("教职成函〔2019〕14号" == reg["doc_no"], "文号须与原件一致")
    ok("建设计划身份" in reg["semantics"], "来源登记须写明不是排名")

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT official_name, school_id, plan_type, grade, match_status"
            " FROM ref_dual_high_plan").fetchall()
        ok(len(rows) == 197, f"库内应 197 条，实际 {len(rows)}")
        ok(len({r[0] for r in rows}) == 197, "官方校名有重复")
        ok(all(r[4] in ("matched", "unmatched") for r in rows), "挂接状态异常")
        ok(all((r[1] is None) == (r[4] == "unmatched") for r in rows),
           "match_status 与 school_id 不一致")
        bad = con.execute(
            """SELECT COUNT(*) FROM ref_dual_high_plan d
                 LEFT JOIN core_school s ON s.school_id=d.school_id
                WHERE d.school_id IS NOT NULL AND s.school_id IS NULL""").fetchone()[0]
        ok(bad == 0, f"有 {bad} 条挂到不存在的 school_id")
        # 升格更名的真实院校：必须挂正式代码，不能挂 SX 占位行
        upgraded = {n: sid for n, sid in con.execute(
            """SELECT official_name, school_id FROM ref_dual_high_plan
                WHERE official_name IN
                 ('金华职业技术学院','温州职业技术学院','常州信息职业技术学院')""")}
        ok(upgraded.get("金华职业技术学院", "").startswith("S4"),
           f"金华职院应挂正式院校，实际 {upgraded.get('金华职业技术学院')}")
        ok(upgraded.get("温州职业技术学院", "").startswith("S4"),
           f"温州职院应挂正式院校，实际 {upgraded.get('温州职业技术学院')}")
        # 未核实的更名不许猜
        unmatched = {n for n, sid in con.execute(
            "SELECT official_name, school_id FROM ref_dual_high_plan"
            " WHERE school_id IS NULL")}
        ok("深圳职业技术学院" in unmatched, "未核实升格的旧名须保持未挂接")
        # 有标签的院校确实在 2026 招生单元里出现
        cov = con.execute(
            """SELECT COUNT(DISTINCT p.school_id) FROM core_program p
                 JOIN ref_dual_high_plan d ON d.school_id=p.school_id
                WHERE p.year=2026""").fetchone()[0]
        ok(cov > 100, f"2026 命中双高院校数异常：{cov}")
    finally:
        con.close()

    import parent_report  # noqa: E402
    src = Path(parent_report.__file__).read_text(encoding="utf-8")
    ok('"dual_high": dual_high' in src, "报告 payload 未挂双高块")
    ok("这是建设计划，不是排名、没有分数" in src, "报告未说明双高语义")
    ok("不参与本页档位与排序" in src, "报告未声明双高不参与排序")
    html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    ok("dhBlock" in html and "${dhBlock}" in html, "前端未渲染双高块")
    ok("办学身份（官方建设计划" in html, "前端标题未标明官方属性")

    print(f"\n{PASS} PASS / {FAIL} FAIL")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
