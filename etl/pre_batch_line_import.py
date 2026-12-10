"""G-06 提前批投档线台账导入（幂等）。

数据来源两部分：

1. `data/pre_batch_lines_raw.json` —— 投档线册「普通类提前录取」章节中
   **没有对应招生单元**的行。旧版 `admit_detail.py` 直接把它们丢弃，
   未匹配数 1,774 里的 584 条就是这些。这里原样保留，不做任何模糊挂接。
2. `admit_record` 中 `batch='提前批' AND source='official_pdf'` 的 10 条
   （公费师范生 / 定向培养），它们有真实 unit，标为 resolved。

刻意不建 `core_program` 单元：提前批是传统志愿（5 院校 × 6 专业），
不占 80 个专业平行志愿位。没有提前批招生计划时凭投档线造单元会同时
伪造 plan_total，属于「宁可留缺口」的典型场景。

用 `INSERT OR IGNORE` 保证幂等；已 resolved 的行不会被降级覆盖。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DB = ROOT / "data" / "gaokao.db"
RAW = ROOT / "data" / "pre_batch_lines_raw.json"

FIELDS = (
    "year", "school_code", "school_name", "school_place", "major_name",
    "subject_raw", "duration", "admit_count", "avg_score", "min_score",
    "min_rank", "min_score_s2", "min_rank_s2", "page",
)


def ddl() -> str:
    from schema_guard import assert_scoped, segment

    sql = segment("G06")
    assert_scoped(sql, {"pre_batch_line"})
    return sql


def _school_lookup(con: sqlite3.Connection) -> tuple[dict[str, str], dict[str, str]]:
    """(院校代号 → school_id, 院校名 → school_id)；更名旧名也要能落到现行校。"""
    from etl.normalize import normalize_school_key

    by_code: dict[str, str] = {}
    by_name: dict[str, list[str]] = {}
    for sid, name, code in con.execute(
            "SELECT school_id, name, zj_code FROM core_school"):
        if code:
            by_code[str(code).strip()] = sid
        by_name.setdefault(normalize_school_key(name), []).append(sid)

    # 已归并院校的旧名（别名）也指向现行校，避免港校以外的历史行落空
    for alias, sid in con.execute(
            "SELECT alias, school_id FROM core_school_alias"):
        by_name.setdefault(normalize_school_key(alias), []).append(sid)

    single = {k: v[0] for k, v in by_name.items() if len(v) == 1}
    return by_code, single


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只报告）")
    args = ap.parse_args()

    if not DB.exists():
        print(f"数据库不存在：{DB}")
        return 2
    if not RAW.exists():
        print(f"暂存数据不存在：{RAW}")
        return 2

    con = sqlite3.connect(DB)
    if args.apply:
        con.executescript(ddl())

    staged = __import__("json").loads(RAW.read_text(encoding="utf-8"))["rows"]
    by_code, by_name = _school_lookup(con)
    from etl.normalize import normalize_school_key

    # 1) 未挂接行
    todo: list[tuple] = []
    no_school: set[str] = set()
    for r in staged:
        sid = by_code.get(str(r["school_code"]).strip()) \
            or by_name.get(normalize_school_key(r["school_name"]))
        if not sid:
            no_school.add(r["school_name"])
        todo.append(tuple(r.get(f) for f in FIELDS) +
                    (sid, None, "unresolved", "official_pdf"))

    # 2) 已挂接的 10 条真实提前批
    resolved: list[tuple] = []
    for row in con.execute("""SELECT a.year, a.program_id, a.min_score, a.min_rank,
                                     a.min_score_s2, a.min_rank_s2, a.admit_count,
                                     a.avg_score, p.school_id, s.name, s.zj_code,
                                     p.enroll_name, p.year
                                FROM admit_record a
                                JOIN core_program p ON p.program_id=a.program_id
                                JOIN core_school s ON s.school_id=p.school_id
                               WHERE a.batch='提前批' AND a.source='official_pdf'
                                 AND p.year=a.year"""):
        (year, pid, score, rank, s2s, s2r, admit, avg,
         sid, sname, code, enroll, _py) = row
        resolved.append((
            year, str(code or "").strip(), sname, None, enroll, None, None,
            admit, avg, score, rank, s2s, s2r, None,
            sid, pid, "resolved", "official_pdf",
        ))

    print(f"未挂接行 {len(todo)} 条，已挂接行 {len(resolved)} 条")
    print("未匹配到 core_school 的院校：", sorted(no_school) or "无")

    if not args.apply:
        print("dry-run，未写库。加 --apply 执行。")
        con.close()
        return 0

    cols = FIELDS + ("school_id", "program_id", "resolve_status", "source")
    ph = ",".join("?" * len(cols))
    sql = f"INSERT OR IGNORE INTO pre_batch_line({','.join(cols)}) VALUES({ph})"
    con.executemany(sql, todo)
    con.executemany(sql, resolved)
    con.commit()

    n = con.execute("SELECT COUNT(*) FROM pre_batch_line").fetchone()[0]
    by_status = dict(con.execute(
        "SELECT resolve_status, COUNT(*) FROM pre_batch_line GROUP BY 1").fetchall())
    print(f"落库完成：共 {n} 条，按状态 {by_status}")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
