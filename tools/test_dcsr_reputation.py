#!/usr/bin/env python3
"""学科级 D 级社会评价（软科中国最好学科排名）回归。

守三件事：
  1. 解析器不漏变量引用的 score/ranking（旧解析器会静默丢 18% 行）；
  2. 落库表 CHECK 约束把「官方化 / 进引擎」从结构上堵死；
  3. 一行 = 一校 × 一学科 × 一年，幂等键不被绕过。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "etl"))
import reputation_discipline_import as dcsr  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
ok_count = 0
fail_count = 0


def ok(cond: bool, msg: str) -> None:
    global ok_count, fail_count
    if cond:
        ok_count += 1
    else:
        fail_count += 1
        print("FAIL:", msg)


# ---- 1. 解析器：变量引用的 score / ranking 必须展开 ----
SAMPLE = (
    '__NUXT_JSONP__("/rankings/bcsr/2025/0101", (function(a,b,c,d){'
    'return {data:[{univData:[{univCode:"RC1",univNameCn:"甲大学",ranking:b,score:100},'
    '{univCode:"RC2",univNameCn:"乙大学",ranking:c,score:d},'
    '{univCode:"RC3",univNameCn:"丙大学",ranking:2,score:80}]}]}}}(null,1,3,90));'
)
rows = dcsr.parse_detail(SAMPLE)
ok(len(rows) == 3, f"解析 3 行（含变量 score/ranking），实际 {len(rows)}")
ok({(r["name"], r["rank"], r["score"]) for r in rows} ==
   {("甲大学", 1, 100.0), ("乙大学", 3, 90.0), ("丙大学", 2, 80.0)},
   f"变量展开正确：{rows}")

CATALOG = (
    '__NUXT_JSONP__("/rankings/bcsr/2025", (function(a,b){return {data:['
    '{subjData:[{code:"01",nameCn:"哲学",subjs:['
    '{code:"0101",nameCn:a},{code:"0102",nameCn:b}]}]}]}}})'
    '("理论经济学","应用经济学"));'
)
cat = dcsr.parse_catalog(CATALOG)
ok(cat == {"0101": "理论经济学", "0102": "应用经济学"}, f"目录解析：{cat}")

# ---- 2. 落库表 CHECK 约束 ----
con = sqlite3.connect(DB)
has = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                  "AND name='ref_discipline_reputation'").fetchone()
ok(bool(has), "ref_discipline_reputation 表存在")
if has:
    cols = {r[1] for r in con.execute("PRAGMA table_info(ref_discipline_reputation)")}
    ok({"discipline_code", "discipline_name", "rank_no", "score", "year",
        "authority_level", "is_official", "use_in_engine"} <= cols, "关键列齐全")

    # 用事务尝试越权写入，必须被 CHECK 拒绝
    sid = con.execute("SELECT school_id FROM core_school LIMIT 1").fetchone()[0]
    for label, sql in [
        ("authority_level!='D'",
         "INSERT INTO ref_discipline_reputation "
         "(school_id,discipline_code,discipline_name,provider,year,source_url,authority_level) "
         "VALUES (?,?,?,?,?,?,'A')"),
        ("is_official=1",
         "INSERT INTO ref_discipline_reputation "
         "(school_id,discipline_code,discipline_name,provider,year,source_url,is_official) "
         "VALUES (?,?,?,?,?,?,1)"),
        ("use_in_engine=1",
         "INSERT INTO ref_discipline_reputation "
         "(school_id,discipline_code,discipline_name,provider,year,source_url,use_in_engine) "
         "VALUES (?,?,?,?,?,?,1)"),
    ]:
        con.execute("SAVEPOINT t")
        try:
            con.execute(sql, (sid, "9999", "测试学科", "测试", 2099, "https://example.com"))
            ok(False, f"CHECK 必须拒绝 {label}")
        except sqlite3.IntegrityError:
            ok(True, f"CHECK 拒绝 {label}")
        finally:
            con.execute("ROLLBACK TO t")
            con.execute("RELEASE t")

    # 幂等键：同校同学科同 provider 同年不可重复
    con.execute("SAVEPOINT t")
    try:
        vals = (sid, "9998", "测试学科2", "测试", 2099,
                "https://www.shanghairanking.cn/rankings/bcsr/2099/9998")
        con.execute("INSERT INTO ref_discipline_reputation "
                    "(school_id,discipline_code,discipline_name,provider,year,source_url) "
                    "VALUES (?,?,?,?,?,?)", vals)
        con.execute("INSERT INTO ref_discipline_reputation "
                    "(school_id,discipline_code,discipline_name,provider,year,source_url) "
                    "VALUES (?,?,?,?,?,?)", vals)
        ok(False, "UNIQUE(school,discipline,provider,year) 必须拒绝重复")
    except sqlite3.IntegrityError:
        ok(True, "UNIQUE 键拒绝重复")
    finally:
        con.execute("ROLLBACK TO t")
        con.execute("RELEASE t")

    # 实际数据必须全部是 D 级 / 非官方 / 禁入引擎
    bad = con.execute(
        "SELECT COUNT(*) FROM ref_discipline_reputation "
        "WHERE authority_level<>'D' OR is_official<>0 OR use_in_engine<>0").fetchone()[0]
    ok(bad == 0, f"实际数据零越权（越权 {bad} 行）")
con.close()

print(f"test_dcsr_reputation: PASS {ok_count} / FAIL {fail_count}")
sys.exit(1 if fail_count else 0)
