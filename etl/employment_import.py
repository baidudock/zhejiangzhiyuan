"""G-14 就业率/薪资画像导入器（幂等）。

用法：
    python etl/employment_import.py --apply
    python etl/employment_import.py --apply --stats

数据源是 data/employment_seed.json —— 只收录能在原文逐字核对的数字，
每条都带 source_type / confidence / source_url。商业薪酬榜标 low，不与官方报告混为一谈。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
SEED = ROOT / "data" / "employment_seed.json"
REPORT_SEED = ROOT / "data" / "employment_report_seed.json"
SCHEMA = ROOT / "data" / "schema.sql"
sys.path.insert(0, str(ROOT / "etl"))

CONF_RANK = {"high": 3, "medium": 2, "low": 1}


# ref_employment_indicator 是纯字典表（15 行随 DDL 一起 INSERT），
# DROP 后重建会自愈；其余三张是数据表，靠本脚本从 seed 重灌。
# ★ 必须走 apply_segment，不能裸 executescript：
#   2026-12-09 一次坏 SQL 让 4 条 DROP 先落地、字典 INSERT 才报错，
#   活库留下「表被清空 + 0 行字典」的半截状态。apply_segment 会先快照、
#   校验作用域，并把整块 DDL 包进一个事务，失败时整体回滚。
ALLOWED_G14 = {"ref_employment_metric", "ref_occupation_salary",
               "ref_major_outlook", "ref_employment_indicator",
               "v_major_outlook", "v_school_employment"}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--stats", action="store_true")
    args = ap.parse_args()

    data = json.loads(SEED.read_text(encoding="utf-8"))
    if REPORT_SEED.exists():
        rep = json.loads(REPORT_SEED.read_text(encoding="utf-8"))
        data["sources"].update(rep.get("sources", {}))
        data["employment_metrics"].extend(rep.get("employment_metrics", []))
        data["occupation_salaries"].extend(rep.get("occupation_salaries", []))
        data["major_outlooks"].extend(rep.get("major_outlooks", []))
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    if args.apply:
        from schema_guard import apply_segment
        apply_segment(DB, "G14", allowed=ALLOWED_G14, allow_data_loss=True)

    from charter_extract import build_matcher
    match = build_matcher(con)

    unknown, n_metric, n_occ, n_outlook = [], 0, 0, 0
    if args.apply:
        con.execute("DELETE FROM ref_employment_metric")
        con.execute("DELETE FROM ref_occupation_salary")
        con.execute("DELETE FROM ref_major_outlook")

        for m in data["employment_metrics"]:
            src = data["sources"][m["source"]]
            sid = ""
            if m["school"]:
                sid, how = match(m["school"])
                if not sid:
                    unknown.append((m["school"], how))
                    continue
                # 更名归并后，别名 ID 不能作为画像主体，统一落到 canonical school_id。
                merged = con.execute(
                    "SELECT merged_into FROM core_school WHERE school_id=?", (sid,)
                ).fetchone()
                if merged and merged[0]:
                    sid = merged[0]
            con.execute(
                """INSERT OR REPLACE INTO ref_employment_metric
                   (school_id,metric_code,grad_year,level_scope,value_num,unit,
                    source_type,source_title,source_url,confidence,note)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (sid or "", m["metric_code"], m["grad_year"], m["level_scope"],
                 m["value"], m.get("unit"), src["type"], src["title"], src["url"],
                 m["confidence"], m.get("note")))
            n_metric += 1

        for o in data["occupation_salaries"]:
            src = data["sources"][o["source"]]
            con.execute(
                """INSERT OR REPLACE INTO ref_occupation_salary
                   (occupation,salary_month,grad_year,source_type,source_url,note)
                   VALUES (?,?,?,?,?,?)""",
                (o["occupation"], o["salary"], o["grad_year"], src["type"],
                 src["url"], o.get("note")))
            n_occ += 1

        for o in data["major_outlooks"]:
            con.execute(
                """INSERT OR REPLACE INTO ref_major_outlook
                   (major_name,occupation,relation,note) VALUES (?,?,?,?)""",
                (o["major"], o["occupation"], o.get("relation", "primary"), o.get("note")))
            n_outlook += 1

        con.commit()
        print(f"导入就业指标 {n_metric} 条、职业薪酬 {n_occ} 条、专业去向 {n_outlook} 条")
        if unknown:
            print("未匹配院校：", unknown, file=sys.stderr)

    if args.stats or not args.apply:
        print("院校指标数：", con.execute(
            "SELECT COUNT(*) FROM ref_employment_metric WHERE school_id<>''").fetchone()[0])
        print("全国基准数：", con.execute(
            "SELECT COUNT(*) FROM ref_employment_metric WHERE school_id=''").fetchone()[0])
        print("有就业画像的院校：")
        for r in con.execute("""SELECT school_name,further_study_rate,direct_employment_rate,
                                       latest_grad_year,metric_count
                                FROM v_school_employment WHERE metric_count>0
                                ORDER BY school_name"""):
            print("  ", tuple(r))
        print("专业薪资样例：")
        for r in con.execute("SELECT * FROM v_major_outlook LIMIT 5"):
            print("  ", tuple(r)[:5])
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
