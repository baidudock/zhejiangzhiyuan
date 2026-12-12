"""G-03e：把「更名/转设」院校的历史招生单元归并到现行院校记录下。

## 为什么需要这一步

浙江投档线表用的是**当年校名**，而 `core_program` 的 2026 单元用**现行校名**。
同一所学校因此在库里留下两条 `core_school` 记录：

    重庆三峡学院   SX00043      2021–2025 有单元，2026 无
    重庆三峡科技大学 S4150010643  2026 有单元，2021–2025 无

`core_school.zj_code` 只有一列，被最近一次导入覆盖，于是院校代号映射
指向了**没有历史单元的那条**。结果：投档线表里的旧校名解析到新记录，
`_match_program` 找不到任何单元，整行被丢弃 —— 这就是 G-03e 未匹配的主体。

## 做法

对每一对 (old_id → new_id)：

1. 保留旧 `lineage_key` 的哈希段，只替换 school_id 前缀
   `SX00043-1a2b3c4d` → `S4150010643-1a2b3c4d`
   —— **不能重算哈希**：`h8` 的输入含 `major_code`（专业代号），
   该字段未落库，重算会得到不同的哈希，等于把血缘键全部打乱。
   哈希只要求唯一且稳定，保留旧值即可。
2. 级联更新所有引用 `program_id` 的表（7 张）
3. 旧 `core_school` 记录保留但写入 `merged_into=<new_id>`
   —— 不删，留审计线索；它的单元已全部迁走，不再参与查询。
   不用 `match_status` 是因为该列有 CHECK 约束，扩值要重建整表（core_school
   被 14 张表引用），代价远大于加一列。
4. 写入 `core_school_alias`，让**未来重跑 ETL** 也能正确解析旧校名

## 幂等

已迁移过的单元 school_id 已是 new_id，第二轮取不到，天然幂等。
alias 用 `INSERT OR IGNORE`。

用法：
    python etl/merge_renamed_schools.py            # 预演
    python etl/merge_renamed_schools.py --apply    # 写库
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "etl"))

DB = ROOT / "data" / "gaokao.db"
PAIRS = ROOT / "data" / "school_renames.json"

# 所有引用 program_id 的表
CHILD_TABLES = (
    "admit_record",
    "admit_plan",
    "core_program_subject",
    "program_post_scope",
    "cached_physical_gate",
    "cached_special_gate",
)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--pairs", default=str(PAIRS))
    args = ap.parse_args()

    conf = json.loads(Path(args.pairs).read_text(encoding="utf-8"))
    pairs = conf["accepted"]
    strays = conf.get("stray", [])

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    existing = {r[0] for r in con.execute("SELECT program_id FROM core_program")}

    total_moved = 0
    total_children = 0
    conflicts: list[tuple[str, str]] = []
    per_pair: list[tuple[str, str, int, int]] = []

    for p in pairs:
        oid, nid = p["old_id"], p["new_id"]
        rows = list(con.execute(
            "SELECT program_id, lineage_key, year FROM core_program WHERE school_id=?",
            (oid,)))
        if not rows:
            continue
        moved = 0
        child_upd = 0
        for r in rows:
            old_pid = r["program_id"]
            lk = r["lineage_key"] or ""
            if "-" not in lk:
                conflicts.append((old_pid, "lineage_key 无哈希段"))
                continue
            h8 = lk.split("-", 1)[1]
            new_lk = f"{nid}-{h8}"
            new_pid = f"{r['year']}-{new_lk}"
            if new_pid in existing:
                conflicts.append((old_pid, f"目标已存在 {new_pid}"))
                continue

            for t in CHILD_TABLES:
                cur = con.execute(
                    f"UPDATE {t} SET program_id=? WHERE program_id=?", (new_pid, old_pid))
                child_upd += cur.rowcount
            con.execute(
                "UPDATE core_program SET program_id=?, lineage_key=?, school_id=?"
                " WHERE program_id=?", (new_pid, new_lk, nid, old_pid))
            existing.discard(old_pid)
            existing.add(new_pid)
            moved += 1

        # 旧校记录保留但标记已归并（用独立列，match_status 的 CHECK 不接受新值）
        con.execute("UPDATE core_school SET merged_into=? WHERE school_id=?",
                    (nid, oid))
        # 更名别名：让未来重跑 ETL 时旧校名也能解析到新记录
        con.execute(
            "INSERT OR IGNORE INTO core_school_alias(alias, school_id, alias_type, source)"
            " VALUES(?,?,'rename','g03e_merge')", (p["old_name"], nid))

        total_moved += moved
        total_children += child_upd
        per_pair.append((p["old_name"], p["new_name"], moved, child_upd))

    # ---- 残留重复记录：年份有重叠，但同校同专业同一年被拆成两条 ----
    # 不能走上面的「年份不相交」判据，单列处理，且必须按批次去重后再删源单元，
    # 否则同一年同名专业会出现两个招生单元，v_program_risk 的「一单元一行」被破坏。
    for p in strays:
        oid, nid = p["old_id"], p["new_id"]
        rows = list(con.execute(
            "SELECT program_id, lineage_key, year, enroll_name FROM core_program"
            " WHERE school_id=?", (oid,)))
        moved = child_upd = 0
        for r in rows:
            old_pid, year, nm = r["program_id"], r["year"], r["enroll_name"]
            twin = con.execute(
                "SELECT program_id FROM core_program"
                " WHERE year=? AND school_id=? AND enroll_name=? AND program_id<>?",
                (year, nid, nm, old_pid)).fetchone()
            if twin:
                # 目标已有同名单元：按批次把投档记录并过去，批次已存在则丢弃重复行
                twin_pid = twin[0]
                for rec in con.execute(
                        "SELECT record_id, batch FROM admit_record WHERE program_id=?",
                        (old_pid,)).fetchall():
                    dup = con.execute(
                        "SELECT record_id FROM admit_record"
                        " WHERE year=? AND program_id=? AND batch=?",
                        (year, twin_pid, rec[1])).fetchone()
                    if dup:
                        con.execute("DELETE FROM admit_record WHERE record_id=?",
                                    (rec[0],))
                    else:
                        con.execute("UPDATE admit_record SET program_id=?"
                                    " WHERE record_id=?", (twin_pid, rec[0]))
                        child_upd += 1
                # admit_plan 必须像 admit_record 一样搬迁，不能直接删。
                # 实测 28 组 stray 的旧单元上有 410 条计划行，而新单元同名 2021
                # 单元往往一条计划都没有（如嘉兴学院 44 / 嘉兴大学 0）。
                # 直接 DELETE 会静默丢掉整年计划数，巡检还查不出来。
                for pl in con.execute(
                        "SELECT plan_id, batch, segment FROM admit_plan"
                        " WHERE program_id=?", (old_pid,)).fetchall():
                    dup = con.execute(
                        "SELECT plan_id FROM admit_plan WHERE year=? AND program_id=?"
                        " AND batch=? AND segment IS ?",
                        (year, twin_pid, pl["batch"], pl["segment"])).fetchone()
                    if dup:
                        con.execute("DELETE FROM admit_plan WHERE plan_id=?",
                                    (pl["plan_id"],))
                    else:
                        # plan_id 形如 {program_id}-{batch}，改挂载必须同步改主键
                        new_plan_id = f"{twin_pid}-{pl['batch']}"
                        if con.execute("SELECT 1 FROM admit_plan WHERE plan_id=?",
                                       (new_plan_id,)).fetchone():
                            new_plan_id = f"{new_plan_id}-{old_pid[-8:]}"
                        con.execute(
                            "UPDATE admit_plan SET plan_id=?, program_id=? WHERE plan_id=?",
                            (new_plan_id, twin_pid, pl["plan_id"]))
                        child_upd += 1
                for t in ("core_program_subject", "program_post_scope",
                          "cached_physical_gate", "cached_special_gate"):
                    con.execute(f"DELETE FROM {t} WHERE program_id=?", (old_pid,))
                con.execute("DELETE FROM core_program WHERE program_id=?", (old_pid,))
                existing.discard(old_pid)
                moved += 1
                continue
            # 无同名单元：正常改名迁移
            lk = r["lineage_key"] or ""
            if "-" not in lk:
                conflicts.append((old_pid, "lineage_key 无哈希段"))
                continue
            new_lk = f"{nid}-{lk.split('-', 1)[1]}"
            new_pid = f"{year}-{new_lk}"
            if new_pid in existing:
                conflicts.append((old_pid, f"目标已存在 {new_pid}"))
                continue
            for t in CHILD_TABLES:
                child_upd += con.execute(
                    f"UPDATE {t} SET program_id=? WHERE program_id=?",
                    (new_pid, old_pid)).rowcount
            con.execute("UPDATE core_program SET program_id=?, lineage_key=?, school_id=?"
                        " WHERE program_id=?", (new_pid, new_lk, nid, old_pid))
            existing.discard(old_pid)
            existing.add(new_pid)
            moved += 1

        con.execute("UPDATE core_school SET merged_into=? WHERE school_id=?", (nid, oid))
        con.execute(
            "INSERT OR IGNORE INTO core_school_alias(alias, school_id, alias_type, source)"
            " VALUES(?,?,'rename','g03e_merge')", (p["old_name"], nid))
        total_moved += moved
        total_children += child_upd
        per_pair.append((p["old_name"], p["new_name"], moved, child_upd))

    print(f"{'旧名':<26}{'新名':<26}{'单元':>6}{'子表行':>8}")
    print("-" * 70)
    for on, nn, m, c in sorted(per_pair, key=lambda x: -x[2]):
        print(f"{str(on)[:24]:<26}{str(nn)[:24]:<26}{m:>6}{c:>8}")
    print("-" * 70)
    print(f"合计迁移招生单元 {total_moved} 个，级联更新子表行 {total_children} 行")
    if conflicts:
        print(f"\n冲突 {len(conflicts)} 个（未迁移）：")
        for a, b in conflicts[:20]:
            print(f"  {a}  {b}")

    if args.apply:
        # 迁移会增删 core_program 行，必须先刷新 core_major 聚合缓存再提交，
        # 否则 program_count/first_year/last_year  quietly 滞后（见 core_major_agg）。
        from core_major_agg import refresh as refresh_core_major
        changed = refresh_core_major(con)
        con.commit()
        print(f"\n已提交；core_major 聚合缓存同步刷新 {changed} 行。")
    else:
        con.rollback()
        print("\n预演结束，未写库。加 --apply 提交。")


if __name__ == "__main__":
    main()
