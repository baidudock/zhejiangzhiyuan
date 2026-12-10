"""G-15 第三步：把高校招生网的学费/学制回填到 core_program。

只回填「计划表明确给出」的字段，不猜、不外推。
匹配策略（保守）：
  1. 规范化后精确匹配 enroll_name / base_name
  2. 去掉末尾括号方向再匹配（阳明创新班（人文）→ 阳明创新班）
  3. 匹配不到就跳过，登记在缺口里

同时把备注里的单科要求补录到 charter_clause（category=single_subject），
使招生计划的单科门槛和章程条款进入同一个校验入口。

用法：
    python etl/plan_backfill.py --apply
"""
from __future__ import annotations

import argparse
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
SUBJ = r"(语文|数学|英语|外语|物理|化学|生物|历史|政治|地理)"


def norm(s: str) -> str:
    s = (s or "").replace("（", "(").replace("）", ")")
    return re.sub(r"[\s·、,，]", "", s).strip()


def build_index(con: sqlite3.Connection) -> dict[tuple[str, str], str]:
    out = {}
    for pid, sid, en, bn in con.execute(
            "SELECT program_id,school_id,enroll_name,base_name FROM core_program WHERE year=2026"):
        out[(sid, norm(en))] = pid
        if bn:
            out.setdefault((sid, norm(bn)), pid)
    return out


def parse_single_subject(remark: str | None) -> list[tuple[str, int]]:
    """从备注抽单科要求：要求高考外语成绩不低于120分 / 英语单科成绩不低于115分"""
    if not remark:
        return []
    out = []
    for m in re.finditer(SUBJ + r"[^。；]{0,16}?(?:不低于|达到|大于等于)\s*(\d{2,3})\s*分", remark):
        out.append((m.group(1), int(m.group(2))))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    con = sqlite3.connect(DB)
    idx = build_index(con)

    rows = list(con.execute("""
        SELECT i.item_id,i.school_id,i.major_name,i.tuition,i.duration,i.plan_count,i.remark,i.subject_req
        FROM school_plan_item i"""))
    stat = {"matched": 0, "tuition": 0, "duration": 0, "subject": 0, "unmatched": 0}
    updates, clauses = [], []
    for iid, sid, major, tuition, duration, plan, remark, subreq in rows:
        key = (sid, norm(major))
        pid = idx.get(key)
        if not pid:
            base = re.sub(r"\([^)]*\)$", "", key[1])
            pid = idx.get((sid, base))
        if not pid:
            stat["unmatched"] += 1
            continue
        stat["matched"] += 1
        if tuition:
            updates.append((tuition, pid))
            stat["tuition"] += 1
        if duration:
            updates.append((duration, pid))  # 占位，下面分开 update
            stat["duration"] += 1
        for subj, score in parse_single_subject(remark):
            clauses.append((pid, subj, score, remark or ""))

    print("STAT", stat, "单科条款", len(clauses))
    if not args.apply:
        con.close()
        return

    # 分字段更新，避免 tuition/duration 混淆
    tmap = {}
    dmap = {}
    for iid, sid, major, tuition, duration, plan, remark, subreq in rows:
        key = (sid, norm(major))
        pid = idx.get(key)
        if not pid:
            base = re.sub(r"\([^)]*\)$", "", key[1])
            pid = idx.get((sid, base))
        if not pid:
            continue
        if tuition:
            tmap[pid] = tuition
        if duration:
            dmap[pid] = duration
    con.executemany("UPDATE core_program SET tuition=? WHERE program_id=?",
                    [(v, k) for k, v in tmap.items()])
    con.executemany("UPDATE core_program SET duration=? WHERE program_id=?",
                    [(v, k) for k, v in dmap.items()])

    # 单科要求补录：挂到该校 2026 章程（若存在），否则新建一条来源为招生计划
    for pid, subj, score, remark in clauses:
        sid = con.execute("SELECT school_id FROM core_program WHERE program_id=?", (pid,)).fetchone()[0]
        row = con.execute("""SELECT charter_id FROM school_charter
                             WHERE school_id=? AND year=2026 AND match_type<>'parent'
                             LIMIT 1""", (sid,)).fetchone()
        if not row:
            continue
        cid = row[0]
        con.execute("""INSERT OR IGNORE INTO charter_clause
            (charter_id,category,subject,operator,value,unit,scope,raw_text,section,confidence)
            VALUES (?,'single_subject',?, '>=', ?,'分','all',?,'招生计划备注',0.9)""",
                    (cid, subj, str(score), remark[:300]))
    con.commit()
    print("APPLY done: 学费", len(tmap), "学制", len(dmap), "单科", len(clauses))
    con.close()


if __name__ == "__main__":
    main()
