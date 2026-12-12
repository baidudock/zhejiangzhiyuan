"""G-16 公安院校提前批招生计划导入器（幂等）。

用法：
    python etl/police_plan_import.py --check     # 只校验图片转录的一致性
    python etl/police_plan_import.py --apply     # 校验通过后写库

数据源 data/police/zj_2026_plan.json 来自 2026 浙江公安招生通知附件1（图片表格）
与附件2（选考科目要求）。写入对象：
  core_major / core_program / core_program_subject / admit_record / police_plan_quota

关键约束：
  - 每个专业 男+女=总计，分市配额求和=性别总计，全部专业求和=950。
  - program_id 走 normalize.make_lineage_key，跨年稳定，不与既有单元冲突。
  - 提前批目前没有投档线，min_score/min_rank 留 NULL，绝不填段线占位。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
SEED = ROOT / "data" / "police" / "zj_2026_plan.json"
SCHEMA = ROOT / "data" / "schema.sql"
sys.path.insert(0, str(ROOT / "etl"))

from normalize import h8, make_lineage_key, make_program_id, normalize_major_key  # noqa: E402


def ddl() -> str:
    from schema_guard import assert_scoped, segment

    sql = segment("G16")
    assert_scoped(sql, {"police_plan_quota", "special_school_plan",
                        "v_police_plan", "v_special_school_plan"})
    return sql


def validate(data: dict) -> list[str]:
    errors = []
    cities = data["cities"]
    for m in data["majors"]:
        if m["male"] + m["female"] != m["total"]:
            errors.append(f"{m['enroll_name']}: 男{m['male']}+女{m['female']}≠总{m['total']}")
        q = m.get("quota")
        if q is None:
            if m["scope"] != "全省统招":
                errors.append(f"{m['enroll_name']}: 无分市配额但 scope={m['scope']}")
            continue
        if len(q) != len(cities):
            errors.append(f"{m['enroll_name']}: 配额列数 {len(q)}≠城市数 {len(cities)}")
            continue
        sm = sum(x[0] for x in q)
        sf = sum(x[1] for x in q)
        if sm != m["male"] or sf != m["female"]:
            errors.append(f"{m['enroll_name']}: 分市合计 男{sm}/女{sf}≠{m['male']}/{m['female']}")
    if sum(m["total"] for m in data["majors"]) != data["grand_total"]:
        errors.append("专业总计之和≠950")
    for i, city in enumerate(cities):
        sm = sum((m["quota"] or [])[i][0] for m in data["majors"] if m.get("quota"))
        sf = sum((m["quota"] or [])[i][1] for m in data["majors"] if m.get("quota"))
        if sm != data["city_totals_male"][i] or sf != data["city_totals_female"][i]:
            errors.append(f"{city}: 纵向合计 男{sm}/女{sf}≠"
                          f"{data['city_totals_male'][i]}/{data['city_totals_female'][i]}")
    return errors


def find_req_id(con: sqlite3.Connection, school_id: str, base_name: str) -> str | None:
    row = con.execute(
        """SELECT req_id FROM core_subject_req
            WHERE school_id=? AND (major_name=? OR major_name=? OR major_key=?)
            ORDER BY req_id LIMIT 1""",
        (school_id, base_name, base_name.replace("（", "(").replace("）", ")"),
         normalize_major_key(base_name))).fetchone()
    return row[0] if row else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    if not (args.check or args.apply):
        args.check = True

    data = json.loads(SEED.read_text(encoding="utf-8"))
    errors = validate(data)
    if errors:
        print("转录校验失败：", file=sys.stderr)
        for e in errors:
            print("  ", e, file=sys.stderr)
        return 1
    print(f"转录校验通过：{len(data['majors'])} 个专业 / {data['grand_total']} 人 / "
          f"{len(data['cities'])} 个地市")

    con = sqlite3.connect(DB)
    if args.apply:
        con.executescript(ddl())
        year = data["meta"]["year"]
        sid = data["meta"]["school_id"]
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        n_prog = n_quota = n_subject = 0

        for m in data["majors"]:
            base = m["base_name"]
            direction = m["direction"]
            mid = "M" + h8(normalize_major_key(base))
            con.execute(
                """INSERT OR IGNORE INTO core_major
                   (major_id,name,name_raw,first_year,last_year)
                   VALUES (?,?,?,?,?)""", (mid, base, m["enroll_name"], year, year))
            con.execute("UPDATE core_major SET last_year=? WHERE major_id=? AND last_year<?",
                        (year, mid, year))

            lineage = make_lineage_key(sid, base, direction, "B", "")
            pid = make_program_id(year, lineage)
            con.execute(
                """INSERT OR IGNORE INTO core_program
                   (program_id,lineage_key,year,school_id,major_id,enroll_name,base_name,
                    direction,program_type,enroll_level,variant_tag,plan_total)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (pid, lineage, year, sid, mid, m["enroll_name"], base, direction,
                 "普通", "本科", None, m["total"]))
            con.execute("UPDATE core_program SET plan_total=? WHERE program_id=?",
                        (m["total"], pid))
            n_prog += 1

            # 选考科目：附件2明确公安学类思想政治、公安技术类物理+化学，
            # 库内已有 2024 版要求，直接复用并标 manual。
            req = find_req_id(con, sid, base)
            if req:
                con.execute(
                    """INSERT OR REPLACE INTO core_program_subject
                       (program_id,req_id,basis_year,match_method,confidence)
                       VALUES (?,?,?,?,?)""", (pid, req, year, "manual", 1.0))
                n_subject += 1

            # 提前批没有投档线，只写计划数与来源；NULL 分不是段线占位。
            if not con.execute(
                    "SELECT 1 FROM admit_record WHERE year=? AND program_id=? AND batch='提前批'",
                    (year, pid)).fetchone():
                con.execute(
                    """INSERT INTO admit_record
                       (year,program_id,batch,segment,min_score,min_rank,plan_count,
                        admit_count,is_full,source,confidence,verified,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (year, pid, "提前批", 2, None, None, m["total"], None, None,
                     "police_plan_2026", 0.99, 0, now))

            if m.get("quota"):
                for city, (male, female) in zip(data["cities"], m["quota"]):
                    for gender, cnt in (("男", male), ("女", female)):
                        con.execute(
                            """INSERT OR REPLACE INTO police_plan_quota
                               (year,school_id,major_name,city,gender,plan_count)
                               VALUES (?,?,?,?,?,?)""",
                            (year, sid, m["enroll_name"], city, gender, cnt))
                        n_quota += 1
            else:
                for gender, cnt in (("男", m["male"]), ("女", m["female"])):
                    con.execute(
                        """INSERT OR REPLACE INTO police_plan_quota
                           (year,school_id,major_name,city,gender,plan_count)
                           VALUES (?,?,?,?,?,?)""",
                        (year, sid, m["enroll_name"], "全省", gender, cnt))
                    n_quota += 1

        # 本脚本会 INSERT core_program，须同步刷新 core_major 聚合缓存后再提交。
        from core_major_agg import refresh as refresh_core_major
        changed = refresh_core_major(con)
        con.commit()
        print(f"core_major 聚合缓存同步刷新 {changed} 行")
        print(f"写入招生单元 {n_prog}、分市配额 {n_quota}、选考关联 {n_subject}")
        print("命中专门范围的浙江警察学院单元：", con.execute(
            """SELECT COUNT(*) FROM v_special_gate_scope WHERE school_name='浙江警察学院'"""
        ).fetchone()[0])

    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
