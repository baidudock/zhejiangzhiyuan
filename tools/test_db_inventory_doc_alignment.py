#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""DB 信息清单 ↔ 活库 一致性回归（只读）——BB95 守门脚本。

守的是什么
----------
`docs/架构设计/42-数据库信息清单.md` 是全项目唯一的结构 / 行数 / 覆盖率速查页，
但它的数字**既没有生成器，也没有守卫**：
  · 表行数抄一次就永久定格，ETL 扩面后没人回写；
  · 覆盖率来自 `data/slim/core_data_inventory.json`（手工生成），
    后续 G-01 选考兜底、就业/学科评估增量都不会自动落进去。
2026-12-18 对照活库逐项核对，查出 6 处已脱节：
  · 视图数 31（活库 32；§9 正文自己就列了 32 个）；
  · `core_school_alias` 94（活库 95）；
  · `core_program_subject` 71,230（活库 74,407，G-01 校名兜底后）；
  · 选考科目 68.0%（活库 70.2%，17,434）；
  · 学科评估 35.7%（活库 35.8%，8,878）；
  · 专业级就业 1.6%（活库 2.5%，617）。

断言
----
  1. 头部「N 张表 + M 个视图」与活库一致。
  2. §9 标题里的视图数与活库一致，且 §9 列出的视图名集合 == 活库视图集合。
  3. §1–§8 每张表的行数与活库一致；活库每张表都必须出现在文档里（不漏不增）。
     例外：`RUNTIME_GROW_TABLES`（`vol_candidate_profile` / `vol_plan` /
     `vol_plan_slot`）是网页端保存方案的运行期表，活库只增不减；文档记
     快照值，只要求「活库 ≥ 文档」（文档高报仍报错，其余表仍精确相等）。
  4. §10 覆盖率的百分比 == 从活库按固定口径重算的值。
  5. `core_data_inventory.json` 的 2026覆盖 / 覆盖率 == 从活库重算的值。
  6. **合成漂移自检**：把文档/JSON 改坏多种方式（含运行期表文档高报），
     断言校验器必须报错（守卫只会通过 = 等于没有守卫）；运行期表活库
     正常增长则不得误报。

用法
----
    python tools/test_db_inventory_doc_alignment.py
    python tools/test_db_inventory_doc_alignment.py --db D:/tmp/xxx.db
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "gaokao.db"
DOC = ROOT / "docs" / "架构设计" / "42-数据库信息清单.md"
INVENTORY = ROOT / "data" / "slim" / "core_data_inventory.json"

PASS = 0
FAIL = 0
FAILS: list[str] = []

# 运行期表：网页端每保存一次方案就增长（画像 +1、方案头 +1、志愿槽位 +80）。
# 2026-12-25/26 网页端新建 2 个方案导致 BB95 误报（文档 30/17/1360 vs 活库
# 31/18/1440）→ 文档记快照值，这三张表只要求「活库 ≥ 文档」：仍能抓文档高报
# 或活库被删，正常增长不再阻断门禁；其余表维持精确相等。
RUNTIME_GROW_TABLES = frozenset({
    "vol_candidate_profile", "vol_plan", "vol_plan_slot",
})


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(msg)


# ---------------------------------------------------------------- 覆盖率口径
#
# 每个键 = (covered_sql, total_sql)。SQL 均以 2026 年招生单元为基准，
# 口径与 `core_data_inventory.json` 的「说明」一致。
#
# 注意：这些口径是**本文档 + JSON 的对外承诺**，改口径必须同时改三处
# （这里的 SQL、JSON 的说明、文档 §10 的口径备注），否则家长端读到的
# 「覆盖率」与真实库对不上。

TOT_2026 = "SELECT COUNT(*) FROM core_program WHERE year=2026"

COVERAGE_SQL: dict[str, tuple[str, str]] = {
    "score": (
        "SELECT COUNT(*) FROM core_program p WHERE p.year=2026 AND EXISTS("
        "SELECT 1 FROM admit_record a WHERE a.program_id=p.program_id)",
        TOT_2026),
    "plan": (
        "SELECT COUNT(*) FROM core_program WHERE year=2026 AND plan_total IS NOT NULL",
        TOT_2026),
    "charter_text": (
        "SELECT COUNT(*) FROM core_program p WHERE p.year=2026 AND EXISTS("
        "SELECT 1 FROM school_charter c WHERE c.school_id=p.school_id)",
        TOT_2026),
    "charter_clause": (
        "SELECT COUNT(*) FROM core_program p WHERE p.year=2026 AND EXISTS("
        "SELECT 1 FROM school_charter c JOIN charter_clause cl "
        "ON cl.charter_id=c.charter_id WHERE c.school_id=p.school_id)",
        TOT_2026),
    "catalog": (
        "SELECT COUNT(*) FROM core_program p JOIN core_major m "
        "ON m.major_id=p.major_id WHERE p.year=2026 AND m.category IS NOT NULL "
        "AND m.category<>''",
        TOT_2026),
    "catalog_benke": (
        "SELECT COUNT(*) FROM core_program p JOIN core_major m "
        "ON m.major_id=p.major_id WHERE p.year=2026 AND p.enroll_level='本科' "
        "AND m.category IS NOT NULL AND m.category<>''",
        "SELECT COUNT(*) FROM core_program WHERE year=2026 AND enroll_level='本科'"),
    "catalog_zhuanke": (
        "SELECT COUNT(*) FROM core_program p JOIN core_major m "
        "ON m.major_id=p.major_id WHERE p.year=2026 AND p.enroll_level='专科' "
        "AND m.category IS NOT NULL AND m.category<>''",
        "SELECT COUNT(*) FROM core_program WHERE year=2026 AND enroll_level='专科'"),
    "tuition": (
        "SELECT COUNT(*) FROM core_program p WHERE p.year=2026 AND ("
        "p.tuition IS NOT NULL OR EXISTS(SELECT 1 FROM school_fee_range f "
        "WHERE f.school_id=p.school_id AND f.year=p.year))",
        TOT_2026),
    "subject": (
        "SELECT COUNT(*) FROM core_program WHERE year=2026 AND subject_req_id IS NOT NULL",
        TOT_2026),
    "phys_school": (
        "SELECT COUNT(*) FROM core_program p WHERE p.year=2026 AND EXISTS("
        "SELECT 1 FROM school_physical_rule r WHERE r.school_id=p.school_id)",
        TOT_2026),
    # 国家体检基线：规则表非空 → 全部 2026 单元都受基线约束（100%）。
    # 规则表被清空时这里会变成 0%，文档的「100% 基线」就会报错。
    "phys_base": (
        "SELECT COUNT(*) FROM core_program WHERE year=2026 AND EXISTS("
        "SELECT 1 FROM ref_physical_rule)",
        TOT_2026),
    "rep_all": (
        "SELECT COUNT(*) FROM core_program p WHERE p.year=2026 AND EXISTS("
        "SELECT 1 FROM ref_school_reputation r WHERE r.school_id=p.school_id)",
        TOT_2026),
    "rep_benke": (
        "SELECT COUNT(*) FROM core_program p WHERE p.year=2026 "
        "AND p.enroll_level='本科' AND EXISTS("
        "SELECT 1 FROM ref_school_reputation r WHERE r.school_id=p.school_id)",
        "SELECT COUNT(*) FROM core_program WHERE year=2026 AND enroll_level='本科'"),
    "rep_zhuanke": (
        "SELECT COUNT(*) FROM core_program p WHERE p.year=2026 "
        "AND p.enroll_level='专科' AND EXISTS("
        "SELECT 1 FROM ref_school_reputation r WHERE r.school_id=p.school_id)",
        "SELECT COUNT(*) FROM core_program WHERE year=2026 AND enroll_level='专科'"),
    "disc": (
        # ★ 用 IN 子查询而不是相关 EXISTS：EXISTS 会对 24,823 个单元逐个扫
        #   ref_discipline_eval（5,175 行），实测 18.8s；IN 物化一次 0.02s，
        #   两者结果完全相同（8,878）。
        "SELECT COUNT(*) FROM core_program WHERE year=2026 AND school_id IN "
        "(SELECT school_id FROM ref_discipline_eval)",
        TOT_2026),
    "dual": (
        "SELECT COUNT(*) FROM core_program p WHERE p.year=2026 "
        "AND p.enroll_level='专科' AND p.school_id IN "
        "(SELECT school_id FROM ref_dual_high_plan)",
        "SELECT COUNT(*) FROM core_program WHERE year=2026 AND enroll_level='专科'"),
    "maj_emp": (
        # 同上：物化 IN 子查询（1.7s → 0.02s），结果一致（617）。
        "SELECT COUNT(*) FROM core_program p WHERE p.year=2026 "
        "AND (p.school_id, p.major_id) IN ("
        "SELECT school_id, major_id FROM ref_major_employment "
        "WHERE COALESCE(note,'') NOT LIKE '%[QUARANTINED]%' "
        "AND COALESCE(note,'') NOT LIKE '%[SUPERSEDED]%')",
        TOT_2026),
    "maj_met": (
        "SELECT COUNT(*) FROM core_program p WHERE p.year=2026 AND EXISTS("
        "SELECT 1 FROM ref_major_metric m WHERE m.school_id=p.school_id "
        "AND m.major_id=p.major_id)",
        TOT_2026),
    "g06": (
        "SELECT COUNT(*) FROM core_program p WHERE p.year=2026 AND p.school_id IN "
        "(SELECT school_id FROM g06_plan_item WHERE year=2026)",
        TOT_2026),
    # 一流本科专业建设点：官方身份（教育部/省厅名单），只对本科单元成立，
    # 故分母用 2026 本科单元（与「双高计划」用专科单元同理）。
    # 只认已挂接 school_id 的行（unmatched 行不构成院校覆盖）。
    "first_class": (
        "SELECT COUNT(*) FROM core_program WHERE year=2026 AND enroll_level='本科' "
        "AND school_id IN (SELECT school_id FROM ref_first_class_major "
        "WHERE school_id IS NOT NULL)",
        "SELECT COUNT(*) FROM core_program WHERE year=2026 AND enroll_level='本科'"),
    # 院校口径（2026 有本科招生单元的院校中，有一流专业数据的院校占比）
    "first_class_school": (
        "SELECT COUNT(DISTINCT school_id) FROM core_program WHERE year=2026 "
        "AND enroll_level='本科' AND school_id IN (SELECT school_id "
        "FROM ref_first_class_major WHERE school_id IS NOT NULL)",
        "SELECT COUNT(DISTINCT school_id) FROM core_program WHERE year=2026 "
        "AND enroll_level='本科'"),
    "loc": (
        "SELECT COUNT(*) FROM core_program p WHERE p.year=2026 AND EXISTS("
        "SELECT 1 FROM school_location l WHERE l.school_id=p.school_id "
        "AND l.year=p.year)",
        TOT_2026),
    "web": (
        "SELECT COUNT(*) FROM core_school WHERE latest_year>=2026 "
        "AND merged_into IS NULL AND website IS NOT NULL AND website<>''",
        "SELECT COUNT(*) FROM core_school WHERE latest_year>=2026 "
        "AND merged_into IS NULL"),
}

# 文档 §10 行定位子串 → 该行必须出现的覆盖键
DOC_COVERAGE_CHECKS: list[tuple[str, list[str]]] = [
    ("录取分数/位次、招生计划数", ["score", "plan"]),
    ("办学地点", ["loc"]),
    ("章程正文/条款", ["charter_text", "charter_clause"]),
    ("专业目录分类", ["catalog", "catalog_benke", "catalog_zhuanke"]),
    ("学费", ["tuition"]),
    ("选考科目", ["subject"]),
    ("体检", ["phys_school", "phys_base"]),
    ("社会评价", ["rep_all", "rep_benke", "rep_zhuanke"]),
    ("学科评估", ["disc"]),
    ("双高计划", ["dual"]),
    ("专业级就业 / 专业级指标", ["maj_emp", "maj_met"]),
    ("G-06 三位一体计划", ["g06"]),
    ("一流本科专业建设点", ["first_class", "first_class_school"]),
    ("院校官网", ["web"]),
]

# 文档 §10 行定位子串 → 该行必须出现的「覆盖/总数」字面（带千分位）
DOC_COUNT_CHECKS: list[tuple[str, str]] = [
    ("院校官网", "web"),
]

# JSON 维度名 → 覆盖键
JSON_CHECKS: list[tuple[str, str]] = [
    ("录取分数/位次", "score"),
    ("招生计划数", "plan"),
    ("章程正文", "charter_text"),
    ("章程条款", "charter_clause"),
    ("选考科目", "subject"),
    ("学费(单元或校级)", "tuition"),
    ("办学地点", "loc"),
    ("体检规则", "phys_school"),
    ("专业目录分类", "catalog"),
    ("学科评估", "disc"),
    ("校级社会评价", "rep_all"),
    ("双高计划办学身份", "dual"),
    ("专业级就业", "maj_emp"),
    ("专业级指标", "maj_met"),
    ("G-06三位一体计划", "g06"),
    ("一流本科专业建设点", "first_class"),
    ("院校官网", "web"),
]


def pct_candidates(covered: int, total: int) -> set[str]:
    """百分比候选写法：`70.2%`；整数时同时接受 `100%` 与 `100.0%`。"""
    if not total:
        return set()
    p = covered * 100.0 / total
    cands = {f"{p:.1f}%"}
    if f"{p:.1f}".endswith(".0"):
        cands.add(f"{p:.0f}%")
    return cands


def pct_in(text: str, covered: int, total: int) -> bool:
    return any(c in text for c in pct_candidates(covered, total))


# ---------------------------------------------------------------- 解析

def compute_coverage(con: sqlite3.Connection) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for key, (csql, tsql) in COVERAGE_SQL.items():
        out[key] = (con.execute(csql).fetchone()[0],
                    con.execute(tsql).fetchone()[0])
    return out


def live_schema(con: sqlite3.Connection) -> tuple[dict[str, int], set[str]]:
    """活库：表名 → 行数；视图名集合。"""
    tables = {}
    for (name,) in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%'"):
        tables[name] = con.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
    views = {r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='view'")}
    return tables, views


def parse_doc_tables(text: str) -> dict[str, int]:
    """解析 §1–§8 的 markdown 行：`| \\`t\\` / \\`t2\\` | 7 / 35 | ...`。"""
    head = text.split("## 9.", 1)[0]
    out: dict[str, int] = {}
    for line in head.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        parts = [p.strip() for p in s.strip("|").split("|")]
        if len(parts) < 2:
            continue
        names = re.findall(r"`([A-Za-z_][A-Za-z0-9_]*)`", parts[0])
        if not names:
            continue
        nums = re.findall(r"\d[\d,]*", parts[1])
        nums = [int(n.replace(",", "")) for n in nums]
        if len(nums) != len(names):
            continue  # 分隔行或非计数行
        for n, v in zip(names, nums):
            out[n] = v
    return out


def parse_doc_coverage_rows(text: str) -> list[str]:
    """§10 覆盖表的所有数据行（去掉表头/分隔行）。"""
    if "## 10." not in text:
        return []
    sec = text.split("## 10.", 1)[1]
    if "## 11." in sec:
        sec = sec.split("## 11.", 1)[0]
    rows = []
    for line in sec.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        if re.fullmatch(r"\|[\s:|-]+\|?", s):
            continue
        if "维度" in s and "覆盖" in s:
            continue
        rows.append(s)
    return rows


def parse_doc_views(text: str) -> set[str]:
    if "## 9." not in text:
        return set()
    sec = text.split("## 9.", 1)[1].split("## 10.", 1)[0]
    return set(re.findall(r"`(v_[A-Za-z0-9_]+)`", sec))


def parse_doc_header(text: str) -> tuple[int | None, int | None]:
    m = re.search(r"\*\*(\d+)\s*张表\s*\+\s*(\d+)\s*个视图\*\*", text)
    if not m:
        return None, None
    return int(m.group(1)), int(m.group(2))


def parse_doc_section9_count(text: str) -> int | None:
    m = re.search(r"##\s*9\.\s*派生读层（(\d+)\s*个视图", text)
    return int(m.group(1)) if m else None


def parse_doc_section10_total(text: str) -> int | None:
    m = re.search(r"##\s*10\.\s*2026\s*年\s*([\d,]+)\s*个招生单元", text)
    return int(m.group(1).replace(",", "")) if m else None


# ---------------------------------------------------------------- 校验核心

def check_all(doc_text: str, inv: dict, tables: dict[str, int],
              views: set[str], cov: dict[str, tuple[int, int]]) -> list[str]:
    """返回失败列表（空 = 全过）。活库快照由调用方传入，合成自检复用同一份。"""
    fails: list[str] = []

    # ---- 1. 头部表/视图数 ----
    ht, hv = parse_doc_header(doc_text)
    if ht is None or hv is None:
        fails.append("文档头部找不到「**N 张表 + M 个视图**」")
    else:
        if ht != len(tables):
            fails.append(f"头部表数 {ht} ≠ 活库 {len(tables)}")
        if hv != len(views):
            fails.append(f"头部视图数 {hv} ≠ 活库 {len(views)}")

    # ---- 2. §9 视图数 + 视图名单 ----
    s9 = parse_doc_section9_count(doc_text)
    if s9 is None:
        fails.append("文档 §9 找不到「派生读层（N 个视图…）」")
    elif s9 != len(views):
        fails.append(f"§9 视图数 {s9} ≠ 活库 {len(views)}")
    listed = parse_doc_views(doc_text)
    missing_v = sorted(views - listed)
    extra_v = sorted(listed - views)
    if missing_v:
        fails.append(f"§9 漏列视图：{missing_v[:5]}")
    if extra_v:
        fails.append(f"§9 列了活库不存在的视图：{extra_v[:5]}")

    # ---- 3. 表行数 ----
    doc_tables = parse_doc_tables(doc_text)
    for name, cnt in sorted(tables.items()):
        if name not in doc_tables:
            fails.append(f"文档漏列表：{name}")
        elif name in RUNTIME_GROW_TABLES:
            # 运行期表：文档为快照值，只允许活库 ≥ 文档；文档高报/活库被删仍报错
            if cnt < doc_tables[name]:
                fails.append(
                    f"{name} 行数 文档 {doc_tables[name]} > 活库 {cnt}"
                    "（运行期表只允许活库增长，文档不得高报）")
        elif doc_tables[name] != cnt:
            fails.append(f"{name} 行数 文档 {doc_tables[name]} ≠ 活库 {cnt}")
    for name in sorted(set(doc_tables) - set(tables)):
        fails.append(f"文档列了活库不存在的表：{name}")

    # ---- 4. §10 覆盖率 ----
    rows = parse_doc_coverage_rows(doc_text)
    s10 = parse_doc_section10_total(doc_text)
    tot = cov["plan"][1]
    if s10 is None:
        fails.append("文档 §10 找不到「2026 年 N 个招生单元」标题")
    elif s10 != tot:
        fails.append(f"§10 标题单元总数 {s10:,} ≠ 活库 {tot:,}")
    for label, keys in DOC_COVERAGE_CHECKS:
        hit = [r for r in rows if label in r]
        if not hit:
            fails.append(f"§10 找不到覆盖行「{label}」")
            continue
        row = hit[0]
        for k in keys:
            c, t = cov[k]
            if not pct_in(row, c, t):
                fails.append(
                    f"§10「{label}」缺 {k} 的覆盖率 {sorted(pct_candidates(c, t))}"
                    f"（活库 {c}/{t}）")
    for label, k in DOC_COUNT_CHECKS:
        hit = [r for r in rows if label in r]
        if not hit:
            fails.append(f"§10 找不到覆盖行「{label}」")
            continue
        c, t = cov[k]
        lit = f"{c:,}/{t:,}"
        if lit not in hit[0]:
            fails.append(f"§10「{label}」缺覆盖/总数「{lit}」（活库 {lit}）")

    # ---- 5. JSON 覆盖数字 ----
    items = {it.get("维度"): it for it in inv.get("items", [])}
    for dim, key in JSON_CHECKS:
        it = items.get(dim)
        if it is None:
            fails.append(f"inventory JSON 缺维度「{dim}」")
            continue
        c, t = cov[key]
        if int(it.get("2026覆盖", -1)) != c:
            fails.append(f"JSON「{dim}」2026覆盖 {it.get('2026覆盖')} ≠ 活库 {c}")
        if int(it.get("总数", -1)) != t:
            fails.append(f"JSON「{dim}」总数 {it.get('总数')} ≠ 活库 {t}")
        if not pct_in(str(it.get("覆盖率", "")), c, t):
            fails.append(f"JSON「{dim}」覆盖率 {it.get('覆盖率')!r} 与活库 {c}/{t} 不符")

    return fails


# ---------------------------------------------------------------- 合成漂移自检

def synthetic_selftest(doc_text: str, inv: dict, tables: dict[str, int],
                       views: set[str], cov: dict[str, tuple[int, int]]) -> None:
    """把文档/JSON 改坏，断言校验器必须报错（守卫要能抓，不能只会过）。"""
    import copy

    def run(d: str, j: dict) -> list[str]:
        return check_all(d, j, tables, views, cov)

    base = run(doc_text, inv)
    ok(not base, f"基线文档/JSON 自身就对不上活库：{base[:3]}")

    def must_catch(name: str, d: str, j: dict) -> None:
        got = run(d, j)
        ok(bool(got), f"合成漂移未被抓：{name}")

    # ① 头部视图数 32 → 31
    must_catch("头部视图数改小",
               doc_text.replace("+ 32 个视图", "+ 31 个视图", 1), inv)
    # ② §9 标题视图数 32 → 31
    must_catch("§9 视图数改小",
               doc_text.replace("派生读层（32 个视图", "派生读层（31 个视图", 1), inv)
    # ③ 表行数改错（core_school 3,093 → 3,092）
    must_catch("表行数改错",
               doc_text.replace("| `core_school` | 3,093 |", "| `core_school` | 3,092 |", 1),
               inv)
    # ④ 删掉一张表的整行
    dropped = "\n".join(ln for ln in doc_text.splitlines()
                        if not ln.strip().startswith("| `core_school` |"))
    must_catch("漏列一张表", dropped, inv)
    # ⑤ 多列一张活库不存在的表
    must_catch("多列不存在的表",
               doc_text.replace("| `qc_quarantine` | 6 |",
                                "| `qc_quarantine` | 6 |\n| `ghost_table` | 1 |", 1),
               inv)
    # ⑥ §10 覆盖率改回旧值（70.2% → 68.0%）
    must_catch("覆盖率改回旧值", doc_text.replace("| 选考科目 | 70.2% |",
                                                  "| 选考科目 | 68.0% |", 1), inv)
    # ⑦ JSON 覆盖数改回旧值（17,434 → 16,888）
    j2 = copy.deepcopy(inv)
    for it in j2.get("items", []):
        if it.get("维度") == "选考科目":
            it["2026覆盖"] = 16888
            it["覆盖率"] = "68.0%"
    must_catch("JSON 覆盖数改回旧值", doc_text, j2)
    # ⑧ 专业目录本科分项改错（92.5% → 92.4%）
    must_catch("专业目录本科分项改错",
               doc_text.replace("本科 92.5%", "本科 92.4%", 1), inv)
    # ⑨ 体检基线改错（100% 基线 → 99% 基线）
    must_catch("体检基线改错",
               doc_text.replace("100% 基线", "99% 基线", 1), inv)
    # ⑩ 院校官网覆盖/总数改错（1,694/1,704 → 1,693/1,704）
    must_catch("官网覆盖数改错",
               doc_text.replace("1,694/1,704", "1,693/1,704", 1), inv)
    # ⑪ §10 标题单元总数改错（24,823 → 24,822）
    must_catch("§10 单元总数改错",
               doc_text.replace("## 10. 2026 年 24,823 个招生单元",
                                "## 10. 2026 年 24,822 个招生单元", 1), inv)
    # ⑪b 一流本科专业建设点覆盖率改错（单元 13.1% / 院校 11.2%）
    must_catch("一流专业单元覆盖率改错",
               doc_text.replace("| 一流本科专业建设点 | 13.1%",
                                "| 一流本科专业建设点 | 13.0%", 1), inv)
    must_catch("一流专业院校覆盖率改错",
               doc_text.replace("院校 11.2%", "院校 11.1%", 1), inv)
    # ⑫ 运行期表：文档高报（活库 < 文档）仍必须被抓
    m = re.search(r"(\| `vol_plan` / `vol_plan_slot` \| \d+ / )([\d,]+)( \|)",
                  doc_text)
    if m:
        cur = int(m.group(2).replace(",", ""))
        # 活库运行期表持续增长（活库 ≥ 文档），合成「文档高报」须高于 max(活库, 文档)
        over = max(int(tables.get("vol_plan_slot", 0)), cur) + 1
        must_catch("运行期表文档高报",
                   doc_text[:m.start(2)] + f"{over:,}" + doc_text[m.end(2):], inv)
    else:
        ok(False, "合成漂移自检找不到 vol_plan_slot 文档行，无法验证运行期表高报")
    # ⑬ 运行期表活库正常增长（+1 画像 / +1 方案 / +80 槽位）不得误报
    grown = dict(tables)
    for t, inc in (("vol_candidate_profile", 1), ("vol_plan", 1),
                   ("vol_plan_slot", 80)):
        grown[t] = grown[t] + inc
    ok(not check_all(doc_text, inv, grown, views, cov),
       f"运行期表活库正常增长被误报：{check_all(doc_text, inv, grown, views, cov)[:2]}")


# ---------------------------------------------------------------- 入口

def main() -> int:
    ap = argparse.ArgumentParser(description="BB95 DB 信息清单一致性回归")
    ap.add_argument("--db", default=str(DB), help="数据库路径（测试用）")
    args = ap.parse_args()

    doc_text = DOC.read_text(encoding="utf-8")
    inv = json.loads(INVENTORY.read_text(encoding="utf-8"))
    con = sqlite3.connect(args.db)
    tables, views = live_schema(con)
    cov = compute_coverage(con)

    fails = check_all(doc_text, inv, tables, views, cov)
    for f in fails:
        ok(False, f)
    ok(not fails, f"文档/JSON 与活库一致（失败 {len(fails)} 项）")

    synthetic_selftest(doc_text, inv, tables, views, cov)

    print(f"DB 信息清单一致性回归：{PASS} 通过 / {FAIL} 失败")
    for f in FAILS:
        print("FAIL:", f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
