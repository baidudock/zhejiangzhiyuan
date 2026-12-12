"""G-06 回归断言：解析出 0 行时绝不删掉已有计划（踩坑 #83）。

2026-12-10 事故：对 2026 全量 `--apply`，三个源的这次解析结果为 0 行，
`write_one()` 仍然走 `ON CONFLICT ... UPDATE` 命中旧 source，
然后 `DELETE FROM g06_plan_item WHERE source_id=?`，
静默抹掉 47 行 / 1320 人的计划 —— 而这些行是 OCR 采集器此前落库的真实数据。

判据：**「这次没读到」不等于「这份数据不存在」。**
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import g06_plan_collect as G  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {msg}")
    else:
        FAIL += 1
        print(f"  FAIL  {msg}")


def new_db() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.execute("""CREATE TABLE g06_plan_source (
        source_id INTEGER PRIMARY KEY AUTOINCREMENT, year INTEGER, school_name TEXT,
        school_id TEXT, charter_url TEXT, topic_url TEXT, plan_type TEXT,
        local_path TEXT, sha256 TEXT, header TEXT, item_count INTEGER,
        parse_status TEXT, fetched_at TEXT, UNIQUE(year, charter_url))""")
    con.execute("""CREATE TABLE g06_plan_item (
        item_id INTEGER PRIMARY KEY AUTOINCREMENT, source_id INTEGER, year INTEGER,
        school_id TEXT, school_name TEXT, batch TEXT, plan_type TEXT, category TEXT,
        major_name TEXT, plan_count INTEGER, duration TEXT, tuition TEXT,
        subject_req TEXT, remark TEXT, raw_snippet TEXT)""")
    return con


SRC = {"school_name": "测试大学", "charter_url": "https://zs.example.edu.cn/2026.htm"}
ITEM = {"major_name": "测试专业", "plan_count": 30, "category": None,
        "duration": None, "tuition": None, "subject_req": "不提科目要求",
        "remark": None}


con = new_db()
n = G.write_one(con, 2026, "topic", SRC, [ITEM], "表头", "ok",
                "p.html", "sha1", "S001")
ok(n == 1, f"正常写入 1 行（实得 {n}）")
ok(con.execute("SELECT COUNT(*) FROM g06_plan_item").fetchone()[0] == 1,
   "初始 1 行计划")

n2 = G.write_one(con, 2026, "topic", SRC, [], None, "no_table",
                 "p.html", "sha2", "S001")
ok(n2 == 0, "空结果返回 0（不写入）")
ok(con.execute("SELECT COUNT(*) FROM g06_plan_item").fetchone()[0] == 1,
   "★ 空结果不会删掉先前落库的计划")
ok(con.execute("SELECT parse_status, item_count FROM g06_plan_source").fetchone()
   == ("ok", 1), "★ 空结果连 source 行的状态都不覆盖")

n3 = G.write_one(con, 2026, "topic", SRC, [dict(ITEM, plan_count=42)],
                 "表头", "ok", "p.html", "sha3", "S001")
ok(n3 == 1, "非空结果正常替换")
row = con.execute("SELECT plan_count FROM g06_plan_item").fetchone()
ok(row and row[0] == 42, f"替换后值为 42（实得 {row and row[0]}）")
ok(con.execute("SELECT COUNT(*) FROM g06_plan_item").fetchone()[0] == 1,
   "替换不产生重复行")

# URL 覆盖必须指向校方官网，且只在明确登记的键上生效
ok(("2026", "温州肯恩大学") not in G.URL_OVERRIDES,
   "URL_OVERRIDES 的键是 (int, str)，不是字符串元组")
u = G.URL_OVERRIDES[(2026, "温州肯恩大学")]
ok(u.endswith("edu.cn/zh-hans/node/3270"), f"温肯覆盖链接指向校方正文页（{u}）")
ok("温州肯恩大学" not in {k[1] for k in G.URL_OVERRIDES if k[0] != 2026},
   "覆盖只作用于 2026，不改历史年份")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
