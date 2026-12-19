"""G-16 续：部属公安院校 + 军校 2026 招生计划导入（幂等）。

用法：
    python etl/special_plan_import.py --check
    python etl/special_plan_import.py --apply

两类数据严格分开：
  1. special_school_plan —— 院校层级总量（军校官方只到校，部属公安多数只到校）。
  2. 南京警察学院有官方 PDF 到专业，才建 core_program 真实招生单元。
绝不根据院校总量反推专业计划。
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
SCHEMA = ROOT / "data" / "schema.sql"
SCHOOL_PLAN = ROOT / "data" / "police" / "special_school_plan_2026.json"
POLICE_MAJOR_DIR = ROOT / "data" / "police" / "police_major"
sys.path.insert(0, str(ROOT / "etl"))

from normalize import h8, make_lineage_key, make_program_id, normalize_major_key  # noqa: E402

SUBJECT_MASK = {
    "思想政治": ("ONE", "ALL", 8, 9186108302, 15,
             "思想政治(1门科目考生必须选考方可报考)"),
    "物理,化学": ("TWO", "ALL", 3, 1049619, 5,
              "物理,化学(2门科目考生均须选考方可报考)"),
}


def ddl() -> str:
    """只重建院校层级计划表，绝不 DROP 分市配额表（police_plan_quota）。"""
    from schema_guard import assert_scoped, segment

    sql = segment("G16B")
    assert_scoped(sql, {"special_school_plan", "v_special_school_plan"})
    return sql


def load_police_books() -> list[dict]:
    """部属公安院校专业级计划，一校一个 JSON（目录驱动，与军校同约定）。"""
    return [json.loads(p.read_text(encoding="utf-8"))
            for p in sorted(POLICE_MAJOR_DIR.glob("*.json"))
            if not p.name.startswith("_")]


def validate(sp: dict, books: list[dict]) -> list[str]:
    errs = []
    m = sp["military"]
    if sum(x["total"] for x in m["schools"]) != m["total"]:
        errs.append("军校各校计划之和≠394")
    if sum(x["male"] for x in m["schools"]) != m["male"]:
        errs.append("军校男生之和≠357")
    if sum(x["female"] for x in m["schools"]) != m["female"]:
        errs.append("军校女生之和≠37")
    p = sp["police"]
    if sum(x["total"] for x in p["schools"]) != p["total"]:
        errs.append("公安院校各校计划之和≠191")
    official = {x["school"]: x for x in p["schools"]}
    for book in books:
        nm = book["meta"]
        tag = f"[{nm['school']}]"
        if nm["school"] not in official:
            errs.append(f"{tag} 不在部属公安院校名单内")
            continue
        sm = sum(x["male"] for x in book["majors"])
        sf = sum(x["female"] for x in book["majors"])
        # meta 可只写 total，也可写 male/female；两处口径必须自洽
        if "male" in nm and "female" in nm:
            if nm["male"] + nm["female"] != nm["total"]:
                errs.append(f"{tag} 男+女≠总")
            if sm != nm["male"] or sf != nm["female"]:
                errs.append(f"{tag} 专业合计 男{sm}/女{sf}≠{nm['male']}/{nm['female']}")
        if sm + sf != nm["total"]:
            errs.append(f"{tag} 专业合计 {sm + sf}≠meta.total {nm['total']}")
        o = official[nm["school"]]
        if o["total"] != nm["total"]:
            errs.append(f"{tag} 总量 {nm['total']} 与院校层级 {o['total']} 不一致")
    return errs


def ensure_req(con: sqlite3.Connection, school_id: str, school_code: str,
               school_name: str, major: str, subject: str) -> str:
    typ, mode, bits, mask, cnt, text = SUBJECT_MASK[subject]
    rid = f"XK2026-{school_code}-{h8(school_code + '|' + major + '|' + subject)}"
    con.execute(
        """INSERT OR IGNORE INTO core_subject_req
           (req_id,version,effective_from,effective_to,school_code,school_id,school_name_raw,
            level,major_name,major_key,contained_majors,req_text,req_type,req_mode,subjects,
            subject_bits,eligible_mask,eligible_count,raw_page)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rid, "2026", 2026, None, school_code, school_id, school_name, "本科",
         major, normalize_major_key(major), None, text, typ, mode, subject,
         bits, mask, cnt, None))
    return rid


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    if not (args.check or args.apply):
        args.check = True

    sp = json.loads(SCHOOL_PLAN.read_text(encoding="utf-8"))
    books = load_police_books()
    errs = validate(sp, books)
    if errs:
        print("校验失败：", file=sys.stderr)
        for e in errs:
            print("  ", e, file=sys.stderr)
        return 1
    print(f"校验通过：军校 {len(sp['military']['schools'])} 校/394 人；"
          f"公安院校 {len(sp['police']['schools'])} 校/191 人；"
          f"专业级 {len(books)} 校 / "
          f"{sum(len(b['majors']) for b in books)} 专业 / "
          f"{sum(b['meta']['total'] for b in books)} 人")

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    if args.apply:
        con.executescript(ddl())
        year = 2026
        n_school = n_prog = n_quota = n_subject = 0

        for typ, block in (("military", sp["military"]), ("police", sp["police"])):
            for x in block["schools"]:
                sid = None
                # ★ 2026-12-17：校名经 core_school_alias 归一（更名旧称 → 现行院校），
                #   避免旧校名查不到而把 school_id 留空。
                from school_alias_index import build_school_name_index
                sid = build_school_name_index(con).get((x["school"] or "").strip())
                if not sid:
                    row = con.execute("SELECT school_id FROM core_school WHERE name=?",
                                      (x["school"],)).fetchone()
                    if row:
                        sid = row[0]
                con.execute(
                    """INSERT OR REPLACE INTO special_school_plan
                       (year,school_name,school_id,special_type,plan_total,male,female,
                        source_type,source_url,confidence,note)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (year, x["school"], sid, typ, x["total"], x.get("male"), x.get("female"),
                     x.get("source_type", block["source_type"]),
                     x.get("source_url", block["source_url"]),
                     x.get("confidence", block["confidence"]),
                     None if sid else "core_school 未收录，school_id 留空"))
                n_school += 1

        # 部属公安院校专业级：目录驱动，一校一个 JSON（当前仅南京警察学院）
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for book in books:
            bmeta = book["meta"]
            school_name = bmeta["school"]
            from school_alias_index import build_school_name_index
            sid = bmeta.get("school_id") or build_school_name_index(con).get(
                (school_name or "").strip())
            if not sid:
                sid = con.execute(
                    "SELECT school_id FROM core_school WHERE name=?",
                    (school_name,)).fetchone()[0]
            school_code = con.execute(
                "SELECT moe_code FROM core_school WHERE school_id=?",
                (sid,)).fetchone()[0][-5:]
            for m in book["majors"]:
                total = m["male"] + m["female"]
                if total == 0:
                    # 浙江计划为 0 的专业不建空招生单元，否则会占用 80 志愿位
                    continue
                base, direction = m["base_name"], m["direction"]
                mid = "M" + h8(normalize_major_key(base))
                con.execute(
                    """INSERT OR IGNORE INTO core_major
                       (major_id,name,name_raw,first_year,last_year) VALUES (?,?,?,?,?)""",
                    (mid, base, m["enroll_name"], year, year))
                lineage = make_lineage_key(sid, base, direction, "B", "")
                pid = make_program_id(year, lineage)
                con.execute(
                    """INSERT OR IGNORE INTO core_program
                       (program_id,lineage_key,year,school_id,major_id,enroll_name,base_name,
                        direction,program_type,enroll_level,variant_tag,plan_total)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (pid, lineage, year, sid, mid, m["enroll_name"], base, direction,
                     "普通", "本科", None, total))
                con.execute("UPDATE core_program SET plan_total=? WHERE program_id=?",
                            (total, pid))
                n_prog += 1

                rid = ensure_req(con, sid, school_code, school_name, base, m["subject"])
                con.execute(
                    """INSERT OR REPLACE INTO core_program_subject
                       (program_id,req_id,basis_year,match_method,confidence)
                       VALUES (?,?,?,?,?)""", (pid, rid, year, "manual", 1.0))
                n_subject += 1

                if not con.execute(
                        "SELECT 1 FROM admit_record WHERE year=? AND program_id=? AND batch='提前批'",
                        (year, pid)).fetchone():
                    con.execute(
                        """INSERT INTO admit_record
                           (year,program_id,batch,segment,min_score,min_rank,plan_count,
                            admit_count,is_full,source,confidence,verified,created_at)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (year, pid, "提前批", 2, None, None, total, None, None,
                         bmeta.get("source", "police_plan_2026"), 0.99, 0, now))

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
        print(f"写入院校计划 {n_school}、招生单元 {n_prog}、配额 {n_quota}、选考 {n_subject}")
        print("命中专门范围的公安院校：")
        for r in con.execute(
                """SELECT school_name,COUNT(*) FROM v_special_gate_scope
                    GROUP BY school_name ORDER BY 2 DESC"""):
            print("  ", tuple(r))

    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
