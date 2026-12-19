"""G-20：军校专业级招生计划导入（目录驱动、幂等）。

用法：
    python etl/military_plan_import.py --check        # 只校验
    python etl/military_plan_import.py --apply        # 校验并写库
    python etl/military_plan_import.py --status       # 22 所提前批院校覆盖情况
    python etl/military_plan_import.py --template 陆军工程大学   # 生成填空骨架

数据源约定：
    data/police/military_school_2026.json   18 所军校总量 + 2025 录取分 + 提前批录取模式
    data/police/military/*.json             逐校专业级计划（当前仅国防科技大学）
    data/police/police_major/*.json         部属公安专业级计划（当前仅南京警察学院，走 special_plan_import）

三条铁律：
  1. military_plan_major 只写官方逐专业公布的计划。院校总量不反推专业级。
  2. 提前批是传统志愿（第一志愿 120% 投档），与平行志愿 1:1「投档即录取」
     是两套引擎，任何冲稳保推算不得混用。
  3. 岗位合格标准（电子对抗/通信导航/装甲/舰艇…）未入库时只能 warn，
     不得默认「通用标准合格」= 全部通过。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
SCHEMA = ROOT / "data" / "schema.sql"
SCHOOLS = ROOT / "data" / "police" / "military_school_2026.json"
MAJOR_DIR = ROOT / "data" / "police" / "military"
sys.path.insert(0, str(ROOT / "etl"))

from normalize import make_lineage_key, make_program_id, normalize_major_key  # noqa: E402
from subject_req import BIT, SUBJECTS, eligible_mask  # noqa: E402

# 军校院校 ID 采用保留段 SX9xxxx（X + 内部序号，见架构文档 ID 规则），
# 9 段与浙江计划书中军队院校代号 9xxx 呼应，且不与既有 SX00001-SX00127 冲突。
SID_BASE = 90000
SID_OVERRIDE = {"海军军医大学": "SX00051"}

SUBJECT_REQ_TEXT = {
    "不提科目要求": (0, "NONE", "不提科目要求"),
    "物理": (BIT["物理"], "ALL", "物理(1门科目考生必须选考方可报考)"),
    "物理,化学": (BIT["物理"] | BIT["化学"], "ALL",
              "物理,化学(2门科目考生均须选考方可报考)"),
    "思想政治": (BIT["思想政治"], "ALL", "思想政治(1门科目考生必须选考方可报考)"),
    "历史": (BIT["历史"], "ALL", "历史(1门科目考生必须选考方可报考)"),
    "历史,政治": (BIT["历史"] | BIT["思想政治"], "ALL",
              "历史,思想政治(2门科目考生均须选考方可报考)"),
    # 武警工程大学 2026 浙江「思想政治教育」原文要求同时选考物理、思想政治。
    # 浙江 2 科要求是 AND，不能只取首选科目放行。
    "物理,思想政治": (BIT["物理"] | BIT["思想政治"], "ALL",
                 "物理,思想政治(2门科目考生均须选考方可报考)"),
}


def h8(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]


def ddl() -> str:
    """只重建 G-20 三张表，不碰 G-16/G-16B 的计划表。"""
    from schema_guard import assert_scoped, segment

    sql = segment("G20")
    assert_scoped(sql, {"military_plan_major", "ref_admission_mode",
                        "ref_special_school_score", "v_military_plan"})
    return sql


def scope_view_sql() -> str:
    """从 schema 里取出 v_special_gate_scope 的最新定义单独重建。

    G-13 的 DDL 块会连带 DROP ref_special_rule / cached_special_gate，
    军校单元新增后只想刷新视图，不能整块重跑。
    """
    sql = SCHEMA.read_text(encoding="utf-8")
    head = "DROP VIEW IF EXISTS v_special_gate_scope;"
    tail = "CREATE TABLE cached_special_gate"
    body = sql.split(head, 1)[1].split(tail, 1)[0]
    return head + body


def load_schools() -> dict:
    return json.loads(SCHOOLS.read_text(encoding="utf-8"))


def load_posts() -> list[dict]:
    """岗位字典来自 special_rules.json（与规则同源，避免两处漂移）。"""
    return json.loads((ROOT / "data" / "special_rules.json")
                      .read_text(encoding="utf-8")).get("posts", [])


def resolve_posts(physical_std: str, target: str, posts: list[dict]) -> tuple[set[str], str]:
    """把招生计划的「体格检查标准」翻译成岗位代码集合。

    铁律：以 physical_std 为准。官方写「通用标准合格」就是不叠加岗位标准，
    绝不能因为专业名叫「导弹工程」就套上导弹类补充标准——那会把官方认定
    「通用即可」的单元误判成不合格。match_target 只兜底中央警卫团/仪仗这类
    计划书不写体检标准类别的纯岗位定向。
    """
    std = (physical_std or "").strip()
    hit: set[str] = set()
    basis: list[str] = []
    for p in posts:
        for kw in (p.get("match_std") or "").split(","):
            kw = kw.strip()
            if kw and kw in std:
                hit.add(p["post_code"])
                basis.append(f"体检标准「{std}」→{p['post_code']}")
    if not hit and std in ("", "通用标准合格", "通用标准"):
        for p in posts:
            for kw in (p.get("match_target") or "").split(","):
                kw = kw.strip()
                if kw and kw in (target or ""):
                    hit.add(p["post_code"])
                    basis.append(f"培养目标「{target}」→{p['post_code']}")
    return hit, "; ".join(basis)


def load_majors() -> list[dict]:
    out = []
    for p in sorted(MAJOR_DIR.glob("*.json")):
        if p.name.startswith("_"):
            continue
        out.append(json.loads(p.read_text(encoding="utf-8")))
    return out


def validate(sc: dict, books: list[dict]) -> list[str]:
    errs: list[str] = []
    m = sc["meta"]
    schools = sc["schools"]
    if len(schools) != 18:
        errs.append(f"军校应为 18 所，实际 {len(schools)}")
    if sum(x["total"] for x in schools) != m["total"]:
        errs.append(f"各校小计之和 {sum(x['total'] for x in schools)} ≠ {m['total']}")
    if sum(x["male"] for x in schools) != m["male"]:
        errs.append(f"各校男生之和 {sum(x['male'] for x in schools)} ≠ {m['male']}")
    if sum(x["female"] for x in schools) != m["female"]:
        errs.append(f"各校女生之和 {sum(x['female'] for x in schools)} ≠ {m['female']}")
    for x in schools:
        if x["male"] + x["female"] != x["total"]:
            errs.append(f"{x['school']} 男+女≠小计")
        lo, hi = x.get("min_score_2025"), x.get("avg_score_2025")
        if lo is not None and hi is not None and lo > hi:
            errs.append(f"{x['school']} 最低分 {lo} > 平均分 {hi}")

    official = {x["school"]: x for x in schools}
    for book in books:
        nm = book["meta"]
        name = nm["school"]
        tag = f"[{name}]"
        if name not in official:
            errs.append(f"{tag} 不在 18 所军校官方名单内")
            continue
        rows = book["majors"]
        if not rows:
            errs.append(f"{tag} 专业行为空")
            continue
        tot = sum(r["plan"] for r in rows)
        if tot != nm["total"]:
            errs.append(f"{tag} 专业行合计 {tot} ≠ meta.total {nm['total']}")
        mt = sum(r["plan"] for r in rows if r["gender"] == "男")
        ft = sum(r["plan"] for r in rows if r["gender"] == "女")
        if (mt, ft) != (nm["male"], nm["female"]):
            errs.append(f"{tag} 男{mt}/女{ft} ≠ meta {nm['male']}/{nm['female']}")
        o = official[name]
        if (o["total"], o["male"], o["female"]) != (tot, mt, ft):
            errs.append(f"{tag} 与省军区指南院校总量不一致 "
                        f"（指南 {o['total']}/{o['male']}/{o['female']}）")
        for r in rows:
            if r["subject"] not in SUBJECT_REQ_TEXT:
                errs.append(f"{tag} 未知选考科目要求：{r['subject']}")
            if r["plan"] <= 0:
                errs.append(f"{tag} {r['major']} 计划数非正")
            if r["gender"] not in ("男", "女"):
                errs.append(f"{tag} {r['major']} 性别取值异常：{r['gender']}")
            if not r.get("physical_std"):
                errs.append(f"{tag} {r['major']} 缺体格检查标准分类")
            if not r.get("target"):
                errs.append(f"{tag} {r['major']} 缺培养目标（岗位指向）")
    return errs


def ensure_school(con: sqlite3.Connection, idx: int, x: dict, year: int) -> str:
    name = x["school"]
    # ★ 2026-12-17：先按 core_school_alias 归一（更名旧称 → 现行院校）。
    #   此前只按 `WHERE name=?` 精确匹配：若计划表里出现旧校名，
    #   查不到就**新建一条 core_school 记录** → 同一所学校被拆成两条血缘。
    from school_alias_index import build_school_name_index
    sid = build_school_name_index(con).get((name or "").strip())
    if sid:
        return sid
    row = con.execute("SELECT school_id FROM core_school WHERE name=?", (name,)).fetchone()
    if row:
        return row[0]
    sid = SID_OVERRIDE.get(name) or f"SX{SID_BASE + idx:05d}"
    con.execute(
        """INSERT INTO core_school
           (school_id,moe_code,name,name_raw,short_name,province,city,level,authority,
            school_type,ownership,is_985,is_211,is_dfc,dfc_type,zj_code,in_zj,
            first_year,latest_year,match_status,created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (sid, None, name, name, None, x.get("province"), x.get("city"), "本科",
         "中央军委", "军事", "公办", 0, 0, 0, None, None, 1,
         year, year, "manual", datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    return sid


def ensure_req(con: sqlite3.Connection, school_id: str, school_name: str,
               major: str, subject: str, year: int) -> str:
    bits, mode, text = SUBJECT_REQ_TEXT[subject]
    mask = (1 << 35) - 1 if mode == "NONE" else eligible_mask(bits, mode)
    cnt = bin(mask).count("1")
    rid = f"XK{year}-{school_id[-5:]}-{h8(school_id + '|' + major + '|' + subject)}"
    con.execute(
        """INSERT OR IGNORE INTO core_subject_req
           (req_id,version,effective_from,effective_to,school_code,school_id,school_name_raw,
            level,major_name,major_key,contained_majors,req_text,req_type,req_mode,subjects,
            subject_bits,eligible_mask,eligible_count,raw_page)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (rid, str(year), year, None, school_id[-5:], school_id, school_name, "本科",
         major, normalize_major_key(major), None, text,
         "NONE" if mode == "NONE" else
         ("ONE" if bin(bits).count("1") == 1 else "TWO"),
         mode, ",".join(SUBJECTS[i] for i in range(7) if bits >> i & 1) if bits else "",
         bits, mask, cnt, None))
    return rid


def show_status(con: sqlite3.Connection, year: int) -> None:
    rows = list(con.execute(
        """SELECT p.school_name, p.plan_total, p.male, p.female,
                  COALESCE(m.n, 0) AS major_level, COALESCE(m.rows, 0),
                  s.min_score, s.avg_score
             FROM special_school_plan p
             LEFT JOIN (SELECT school_name, SUM(plan_count) n, COUNT(*) rows
                          FROM military_plan_major WHERE year=? GROUP BY school_name) m
               ON m.school_name = p.school_name
             LEFT JOIN ref_special_school_score s
               ON s.school_name = p.school_name AND s.special_type='military'
            WHERE p.year=? AND p.special_type='military'
            ORDER BY p.plan_total DESC""", (year, year)))
    print(f"{'院校':<24}{'计划':>5}{'男':>4}{'女':>4}{'专业级':>6}{'行数':>5}"
          f"{'2025最低':>9}{'2025平均':>9}  状态")
    done = 0
    for r in rows:
        ok = r[1] == r[4]
        done += ok
        state = "专业级完整" if ok else ("仅院校级" if r[4] == 0 else "数量不符")
        print(f"{r[0]:<24}{r[1]:>5}{r[2]:>4}{r[3]:>4}{r[4]:>6}{r[5]:>5}"
              f"{r[6] if r[6] is not None else '-':>9}"
              f"{r[7] if r[7] is not None else '-':>9}  {state}")
    print(f"\n专业级覆盖 {done}/{len(rows)} 所；院校级覆盖 18/18 所")

    # 公安院校的「专业级已落地」只能以 police_plan_quota 为准：
    # 部属公安院校在 core_program 里还有普通批/法学等大量单元，
    # 直接数 core_program 会把非公安专业算进来（曾把公安大学算成 6 个）。
    pol = list(con.execute(
        """SELECT p.school_name, p.plan_total,
                  COALESCE((SELECT COUNT(DISTINCT q.major_name) FROM police_plan_quota q
                             WHERE q.year=p.year AND q.school_id=p.school_id), 0) AS n_major
             FROM special_school_plan p
            WHERE p.year=? AND p.special_type='police'
            ORDER BY p.plan_total DESC""", (year,)))
    print("\n部属公安院校：")
    for r in pol:
        state = "有分市专业计划" if r[2] else "仅院校级"
        print(f"  {r[0]:<22}{r[1]:>5}{r[2]:>6} 个专业  {state}")


def write_template(school: str, total: int, male: int, female: int,
                   source_url: str, year: int) -> Path:
    name = school.replace(" ", "")
    path = MAJOR_DIR / f"_pending_{h8(school)}.json"
    tpl = {
        "meta": {
            "year": year, "school": school,
            "title": f"{school}{year}年在浙江省招收普通高中毕业生计划（生长军官本科学员）",
            "source_url": source_url,
            "total": total, "male": male, "female": female,
            "note": "待填：逐行转录官方计划书。每行必须给出 major/target/gender/subject/physical_std/plan。",
        },
        "majors": [
            {"major": "示例专业", "target": "示例培养目标初级指挥军官",
             "gender": "男", "subject": "物理,化学",
             "physical_std": "通用标准合格", "plan": 1},
        ],
    }
    path.write_text(json.dumps(tpl, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--template", metavar="学校名")
    args = ap.parse_args()
    if not (args.check or args.apply or args.status or args.template):
        args.check = True

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    if args.status:
        show_status(con, 2026)
        con.close()
        return 0

    sc = load_schools()
    if args.template:
        o = next((x for x in sc["schools"] if x["school"] == args.template), None)
        if not o:
            print(f"不在 18 所军校名单内：{args.template}", file=sys.stderr)
            con.close()
            return 2
        p = write_template(args.template, o["total"], o["male"], o["female"],
                           sc["meta"]["source_url"], sc["meta"]["year"])
        print(f"已生成填空骨架：{p.relative_to(ROOT)}")
        con.close()
        return 0

    books = load_majors()
    errs = validate(sc, books)
    if errs:
        print("校验失败：", file=sys.stderr)
        for e in errs:
            print("  ", e, file=sys.stderr)
        con.close()
        return 1
    m = sc["meta"]
    covered = sum(b["meta"]["total"] for b in books)
    print(f"校验通过：军校 {len(sc['schools'])} 校 / {m['total']} 人"
          f"（男 {m['male']} / 女 {m['female']}）；"
          f"专业级 {len(books)} 校 / {sum(len(b['majors']) for b in books)} 行 / {covered} 人")

    if not args.apply:
        con.close()
        return 0

    con.executescript(ddl())
    year = 2026
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # 1) 军校主数据 + 院校层级计划回填 school_id + 往年录取分
    sid_map: dict[str, str] = {}
    for i, x in enumerate(sc["schools"], 1):
        sid = ensure_school(con, i, x, year)
        sid_map[x["school"]] = sid
        con.execute(
            """UPDATE special_school_plan SET school_id=?, note=NULL
                WHERE year=? AND school_name=? AND special_type='military'""",
            (sid, year, x["school"]))
        con.execute(
            """INSERT INTO ref_special_school_score
               (score_year,school_name,special_type,min_score,avg_score,
                source_url,confidence,note)
               VALUES (?,?,?,?,?,?,?,?)""",
            (sc["meta"]["score_year"], x["school"], "military",
             x.get("min_score_2025"), x.get("avg_score_2025"),
             sc["meta"]["source_url"], "high", x.get("note")))

    # 2) 提前批录取模式（传统志愿 vs 平行志愿）
    am = sc["admission_mode"]
    con.execute(
        """INSERT OR REPLACE INTO ref_admission_mode
           (batch,mode,school_vol,major_vol,ratio,adjust,note,source)
           VALUES (?,?,?,?,?,?,?,?)""",
        (am["batch"], am["mode"], am["school_vol"], am["major_vol"],
         am["ratio"], am["adjust"], am["note"], am["source"]))
    con.execute(
        """INSERT OR REPLACE INTO ref_admission_mode
           (batch,mode,school_vol,major_vol,ratio,adjust,note,source)
           VALUES (?,?,?,?,?,?,?,?)""",
        ("普通类平行志愿", "parallel", 80, 1, 1.0, "无调剂（专业即志愿）",
         "1 校 1 专业 = 1 个志愿，共 80 个；1:1 投档，投档即录取。",
         "浙江省2026年普通高校招生工作实施方案"))

    # 3) 逐校专业级：军籍单元全部来自本脚本，先按 program_type='军籍' 精确回收再重建
    con.execute(
        """DELETE FROM program_post_scope WHERE program_id IN
           (SELECT program_id FROM core_program WHERE year=? AND program_type='军籍')""",
        (year,))
    con.execute(
        """DELETE FROM admit_record WHERE program_id IN
           (SELECT program_id FROM core_program WHERE year=? AND program_type='军籍')""",
        (year,))
    con.execute(
        """DELETE FROM core_program_subject WHERE program_id IN
           (SELECT program_id FROM core_program WHERE year=? AND program_type='军籍')""",
        (year,))
    con.execute("DELETE FROM core_program WHERE year=? AND program_type='军籍'", (year,))

    n_prog = n_quota = n_subj = n_post = 0
    post_dict = load_posts()
    for book in books:
        nm = book["meta"]
        school = nm["school"]
        sid = sid_map[school]
        for r in book["majors"]:
            major, base = r["major"], r["major"]
            mid = "M" + h8(normalize_major_key(base))
            con.execute(
                """INSERT OR IGNORE INTO core_major
                   (major_id,name,name_raw,first_year,last_year) VALUES (?,?,?,?,?)""",
                (mid, base, major, year, year))

            # 男生/女生是两条独立计划、两条独立投档线 → 性别必须进血缘键。
            # 同名同性别但培养目标不同（如侦察情报两行）→ 培养目标进 direction。
            lineage = make_lineage_key(sid, base, r["target"], "B", r["gender"])
            pid = make_program_id(year, lineage)
            con.execute(
                """INSERT OR IGNORE INTO core_program
                   (program_id,lineage_key,year,school_id,major_id,enroll_name,base_name,
                    direction,program_type,enroll_level,variant_tag,plan_total)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (pid, lineage, year, sid, mid, major, base, r["target"],
                 "军籍", "本科", r["gender"], r["plan"]))
            con.execute("UPDATE core_program SET plan_total=? WHERE program_id=?",
                        (r["plan"], pid))
            n_prog += 1

            rid = ensure_req(con, sid, school, base, r["subject"], year)
            con.execute(
                """INSERT OR REPLACE INTO core_program_subject
                   (program_id,req_id,basis_year,match_method,confidence)
                   VALUES (?,?,?,?,?)""", (pid, rid, year, "manual", 1.0))
            n_subj += 1

            if not con.execute(
                    "SELECT 1 FROM admit_record WHERE year=? AND program_id=? AND batch='提前批'",
                    (year, pid)).fetchone():
                con.execute(
                    """INSERT INTO admit_record
                       (year,program_id,batch,segment,min_score,min_rank,plan_count,
                        admit_count,is_full,source,confidence,verified,created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (year, pid, "提前批", None, None, None, r["plan"], None, None,
                     nm.get("source", "military_plan_2026"), 0.95, 0, now))

            plan_id = "MP" + h8("|".join(
                [str(year), sid, major, r["gender"], r["target"], r["physical_std"]]))
            posts, basis = resolve_posts(r["physical_std"], r["target"], post_dict)
            if posts:
                n_post += 1
            con.execute(
                """INSERT OR REPLACE INTO program_post_scope
                   (program_id,post_scopes,basis,note) VALUES (?,?,?,?)""",
                (pid, ",".join(sorted(posts)), basis or None,
                 None if posts else "官方声明通用标准即可，不叠加岗位补充标准"))
            con.execute(
                """INSERT OR REPLACE INTO military_plan_major
                   (plan_id,year,school_id,school_name,major_name,base_name,target,gender,
                    subject_req,physical_std,plan_count,source_url,confidence,note)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (plan_id, year, sid, school, major, base, r["target"], r["gender"],
                 r["subject"], r["physical_std"], r["plan"], nm.get("source_url"),
                 "high",
                 None if posts else
                 "官方体检标准为通用标准；如实际岗位另有要求以军检结论为准"))
            n_quota += 1

    # 本脚本会 DELETE+INSERT core_program，必须同步刷新 core_major 聚合缓存，
    # 否则 program_count/first_year/last_year 滞后（见 etl/core_major_agg.py）。
    from core_major_agg import refresh as refresh_core_major
    changed = refresh_core_major(con)
    con.commit()
    con.executescript(scope_view_sql())
    con.commit()
    print(f"core_major 聚合缓存同步刷新 {changed} 行")
    print(f"写入：军校主数据 {len(sid_map)}、专业级计划 {n_quota} 行 / {n_prog} 个招生单元、"
          f"选考要求 {n_subj}、院校录取分 {len(sc['schools'])}")
    print(f"岗位标注：{n_post}/{n_prog} 个单元命中补充标准（G-18），其余按通用标准判定")
    print()
    show_status(con, year)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
