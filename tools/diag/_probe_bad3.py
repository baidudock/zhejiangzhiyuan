"""诊断 2 类：① 选考科目串入专业名  ② 大分数差异行"""
from __future__ import annotations

import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from etl import sources                       # noqa: E402
from etl.admit_detail import BOOKS            # noqa: E402

con = sqlite3.connect(ROOT / "data" / "gaokao.db")

print("### ① 未匹配专业名里可疑的（含 物理/化学/不限/& 等选考词）")
for year, rel, _ in BOOKS:
    rows, st = sources.read_admit_detail_pdf(ROOT / rel, year)
    bad = Counter()
    for r in rows:
        m = r["major_name"]
        if any(t in m for t in ("物理", "化学", "生物", "思想政治", "历史", "地理", "技术", "不限")) \
                and len(m) < 12:
            bad[m] += 1
    print(f" {year}: {bad.most_common(12)}")

print("\n### ② 分数差异样例的原文行定位")
TARGETS = {("2023", "S4133010345"), ("2024", "S4133010345"), ("2025", "S4133010345")}
for year, rel, _ in BOOKS:
    rows, st = sources.read_admit_detail_pdf(ROOT / rel, year)
    for r in rows:
        if r["major_name"] == "小学教育(师范)" and "师范" in r["school_name"] and year == 2023:
            print(f"  {year} {r['school_name']}|{r['school_place']}|{r['section']}"
                  f"|{r['major_name']} s1={r['s1_min']}/{r['s1_rank']} s2={r['s2_min']}/{r['s2_rank']}")

print("\n### ③ 这 3 条差异记录的库内真相")
for pid in ("2023-S4133010345-37b17a57", "2024-S4133010345-37b17a57",
            "2025-S4133010345-37b17a57"):
    for r in con.execute("SELECT p.program_id, p.year, s.name, p.enroll_name, p.campus"
                         " FROM core_program p JOIN core_school s USING(school_id)"
                         " WHERE p.program_id=?", (pid,)):
        print(" ", r)
    for r in con.execute("SELECT batch, min_score, min_rank, plan_count, admit_count, avg_score"
                         " FROM admit_record WHERE program_id=?", (pid,)):
        print("    rec:", r)
