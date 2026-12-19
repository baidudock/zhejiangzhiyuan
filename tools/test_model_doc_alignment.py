#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""02-数据模型落地与缺口报告 ↔ 活库 一致性回归（只读）——BB96 守门脚本。

守的是什么
----------
`docs/架构设计/02-数据模型落地与缺口报告.md` 是 README 推荐的第二篇必读文档，
但它的表规模数字抄一次就永久定格：2026-12-19 评审时（F-04）实测 14 行表规模
里 12 行已与活库脱节——`ref_discipline_eval` 写 0（实库 5,160）、
`ref_school_metric` 写 0（实库 1,695）、`core_program` 写 116,198（实库 128,727）。
G-08 叙述已修为 35.8%，表格却仍写 0，同页自相矛盾。

BB95 守的是 `42-数据库信息清单.md`；本文是历史 P0 报告，两者口径不同，
因此单列 BB96 守 02 的「表规模 + 一句话结论 + 一分一段行数」三处对外承诺。

断言
----
  1. §3.1 表规模表中每张表的行数 == 活库（不漏不增）。
  2. §0 一句话结论的投档记录/招生单元/院校数 == 活库。
  3. §2 一分一段行数 == 活库。
  4. §3.3 归并口径（ADR-006）存在且含 `lineage_key` 与 `(lineage_key, batch)` 约束。
  5. **合成漂移自检**：把文档数字/口径改坏 7 种方式，校验器必须报错
     （守卫只会通过 = 等于没有守卫）。

用法
----
    python tools/test_model_doc_alignment.py
    python tools/test_model_doc_alignment.py --db D:/tmp/xxx.db
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "gaokao.db"
DOC = ROOT / "docs" / "架构设计" / "02-数据模型落地与缺口报告.md"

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


def live_counts(con: sqlite3.Connection) -> dict[str, int]:
    """只读取文档承诺的表；不枚举活库全表（02 是历史报告，非全量清单）。"""
    tables = [
        "core_school", "core_school_alias", "core_major", "core_program",
        "admit_plan", "admit_record", "admit_score_rank", "admit_control_line",
        "ref_discipline_eval", "ref_school_metric", "ref_major_metric",
        "ops_import_batch", "ops_data_issue", "qc_quarantine",
    ]
    out: dict[str, int] = {}
    for t in tables:
        out[t] = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    return out


def parse_table(doc: str) -> dict[str, int]:
    """解析 §3.1 表规模段：| `table` | 1,234 | ... |"""
    m = re.search(r"^### 3\.1 表规模\s*$(.*?)(?=^### |^---)", doc, re.S | re.M)
    if not m:
        return {}
    out: dict[str, int] = {}
    for line in m.group(1).splitlines():
        mm = re.match(r"\|\s*`(\w+)`\s*\|\s*([\d,]+)\s*\|", line)
        if mm:
            out[mm.group(1)] = int(mm.group(2).replace(",", ""))
    return out


def parse_summary(doc: str) -> dict[str, int]:
    """解析 §0 一句话结论的 3 个数字。"""
    m = re.search(r"共 \*\*([\d,]+) 条投档记录 / ([\d,]+) 个招生单元 / ([\d,]+) 所院校\*\*", doc)
    if not m:
        return {}
    return {
        "admit_record": int(m.group(1).replace(",", "")),
        "core_program": int(m.group(2).replace(",", "")),
        "core_school": int(m.group(3).replace(",", "")),
    }


def parse_rank_rows(doc: str) -> int | None:
    m = re.search(r"一分一段覆盖年份：.*?共 ([\d,]+) 行", doc)
    return int(m.group(1).replace(",", "")) if m else None


def check_all(doc: str, live: dict[str, int]) -> list[str]:
    fails: list[str] = []

    doc_tables = parse_table(doc)
    if not doc_tables:
        fails.append("§3.1 表规模段解析失败（标题或表格格式被改动）")
    for t, n in live.items():
        if t not in doc_tables:
            fails.append(f"§3.1 缺表：{t}")
        elif doc_tables[t] != n:
            fails.append(f"§3.1 {t} 行数 {doc_tables[t]:,} ≠ 活库 {n:,}")
    for t in doc_tables:
        if t not in live:
            fails.append(f"§3.1 多出未守表：{t}")

    summary = parse_summary(doc)
    if not summary:
        fails.append("§0 一句话结论数字解析失败")
    for k, n in summary.items():
        if k in live and n != live[k]:
            fails.append(f"§0 一句话结论 {k} {n:,} ≠ 活库 {live[k]:,}")

    rows = parse_rank_rows(doc)
    if rows is None:
        fails.append("§2 一分一段行数解析失败")
    elif rows != live["admit_score_rank"]:
        fails.append(f"§2 一分一段 {rows:,} ≠ 活库 {live['admit_score_rank']:,}")

    # ADR-006：§3.3 归并口径必须存在且写明 lineage_key + 批次约束
    m33 = re.search(r"^### 3\.3 跨年可衔接性(.*?)(?=^### )", doc, re.S | re.M)
    if not m33:
        fails.append("§3.3 跨年可衔接性章节缺失")
    else:
        sec = m33.group(1)
        if "lineage_key" not in sec:
            fails.append("§3.3 归并口径未提 lineage_key")
        if "(lineage_key, batch)" not in sec:
            fails.append("§3.3 归并口径未写明按 (lineage_key, batch) 比较")
        if "core_school_alias" not in sec or "core_school_parent" not in sec:
            fails.append("§3.3 归并口径未覆盖别名/母子表")

    return fails


def synthetic_selftest(doc: str, live: dict[str, int]) -> None:
    """把文档改坏 6 种方式，断言 check_all 必须报错。"""
    def must_catch(name: str, bad_doc: str) -> None:
        got = check_all(bad_doc, live)
        ok(bool(got), f"合成漂移未被抓：{name}")

    must_catch("表规模改为旧值 0", doc.replace("| `ref_discipline_eval` | 5,160 |",
                                          "| `ref_discipline_eval` | 0 |", 1))
    must_catch("表规模改小 1", doc.replace("| `core_program` | 128,727 |",
                                       "| `core_program` | 128,726 |", 1))
    must_catch("删表", doc.replace("| `qc_quarantine` | 6 | 隔离区（拒绝行） |\n", "", 1))
    must_catch("一句话结论改旧值", doc.replace("136,654 条投档记录", "123,383 条投档记录", 1))
    must_catch("一分一段改旧值", doc.replace("共 2,921 行", "共 2,089 行", 1))
    must_catch("表规模段标题改坏", doc.replace("### 3.1 表规模", "### 3.1 表规模（旧）", 1))
    m33 = re.search(r"^### 3\.3 跨年可衔接性(.*?)(?=^### )", doc, re.S | re.M)
    must_catch("归并口径整段删除", doc.replace(m33.group(0), "### 3.3 跨年可衔接性\n\n（略）\n\n", 1) if m33 else doc)


def main() -> int:
    ap = argparse.ArgumentParser(description="BB96 02-数据模型报告一致性回归")
    ap.add_argument("--db", default=str(DB), help="数据库路径（测试用）")
    args = ap.parse_args()

    doc = DOC.read_text(encoding="utf-8")
    con = sqlite3.connect(args.db)
    live = live_counts(con)

    fails = check_all(doc, live)
    for f in fails:
        ok(False, f)
    ok(not fails, f"02 文档与活库一致（失败 {len(fails)} 项）")

    synthetic_selftest(doc, live)

    print(f"BB96 数据模型报告一致性回归：{PASS} 通过 / {FAIL} 失败")
    for f in FAILS:
        print("FAIL:", f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
