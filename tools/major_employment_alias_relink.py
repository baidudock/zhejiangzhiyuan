"""把专业级就业行从「归并前的别名 school_id」重挂到现行院校 ID。

背景（2026-12-15）
------------------
`core_school.merged_into` 记录了「旧记录 → 现行院校」的归并关系：

    SX00027  杭州职业技术学院  →  S4133012872  杭州职业技术大学
    SX00020  绍兴文理学院      →  S4133010349  绍兴大学

早期导入工具用 `core_school.name` 直接取 `school_id`，**没有跟随
`merged_into`**，于是这两校的 217 行专业级就业数据挂在了别名 ID 上。

后果不是「多了一行」，而是**这批数据永远不可见**：

  - `v_program_employment` / `v_major_employment` 按 `school_id` join
    `core_program`，而 `core_program` 里只有现行院校 ID（SX00027 有 0 条、
    SX00020 有 0 条），所以这些行永远 join 不上；
  - `webapp/service.py` 的专业详情按 `m.school_id = p.school_id` 匹配，
    同样匹配不到；
  - 家长端表现为「杭州职业技术大学 / 绍兴大学 的就业数据一片空白」，
    明明库里有 217 行。

判定
----
别名 ID 上有数据 **不等于** 数据错了 —— 值和来源都是对的，只是挂错了主体。
所以这里**不删行、不改值**，只改 `school_id`。

铁律
----
1. 只重挂 `core_school.merged_into` 明确指向的行，不猜、不按名称模糊匹配。
2. 重挂前必须检查目标 ID 上是否已存在同唯一键的行 —— 表上有
   `UNIQUE(school_id, major_name, metric_code, level_scope, grad_year,
   value_num, source_url)`，撞了就必须先停下来报告，而不是删行让路。
3. 默认 dry-run；`--apply` 才写库，写前调用方须先做 db_snapshot。
4. 行数不变、值不变，只改 school_id（可回滚）。

用法
----
    python tools/major_employment_alias_relink.py            # dry-run
    python tools/major_employment_alias_relink.py --apply
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "gaokao.db"

TABLES = ("ref_major_employment", "ref_major_target")
UNIQ_COLS = ("school_id", "major_name", "metric_code", "level_scope",
             "grad_year", "value_num", "source_url")
TGT_UNIQ_COLS = ("school_id", "major_name", "target_type", "target_value",
                 "grad_year", "source_url")


def canon_map(con: sqlite3.Connection) -> dict[str, str]:
    """别名 school_id → 现行 school_id（多跳解析到终点）。"""
    rows = con.execute(
        "SELECT school_id, name, merged_into FROM core_school").fetchall()
    merged = {r["school_id"]: (r["merged_into"] or "") for r in rows}
    out: dict[str, str] = {}
    for r in rows:
        sid, seen = r["school_id"], set()
        while sid not in seen:
            seen.add(sid)
            nxt = merged.get(sid) or ""
            if not nxt:
                break
            sid = nxt
        out[r["school_id"]] = sid
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--db", default=str(DB))
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    canon = canon_map(con)

    # 别名 ID = merged_into 指向别人的行（自己不是终点）
    aliases = {a: c for a, c in canon.items() if a != c}

    plan: list[tuple[str, int, str, str]] = []   # (table, id, alias, canon)
    for t in TABLES:
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({t})")}
        if "school_id" not in cols:
            continue
        for r in con.execute(f"SELECT id, school_id FROM {t}"):
            tgt = aliases.get(r["school_id"])
            if tgt:
                plan.append((t, r["id"], r["school_id"], tgt))

    if not plan:
        print("没有挂在别名 school_id 上的行，无需重挂。")
        con.close()
        return 0

    by_alias: dict[str, int] = defaultdict(int)
    for _t, _i, a, _c in plan:
        by_alias[a] += 1
    print("待重挂行：")
    for a, n in sorted(by_alias.items()):
        row = con.execute("SELECT name, merged_into FROM core_school "
                           "WHERE school_id=?", (a,)).fetchone()
        print(f"  {a}（{row['name']}）→ {row['merged_into']}"
              f"（{con.execute('SELECT name FROM core_school WHERE school_id=?', (row['merged_into'],)).fetchone()['name']}）"
              f"：{n} 行")

    # ★ 唯一键碰撞检查：目标 ID 上若已有同键行，必须先报告，不自动删行。
    collisions = []
    for t, i, a, c in plan:
        ucols = UNIQ_COLS if t == "ref_major_employment" else TGT_UNIQ_COLS
        row = con.execute(
            f"SELECT {','.join(ucols)} FROM {t} WHERE id=?", (i,)).fetchone()
        vals = [row[k] for k in ucols]
        vals[0] = c                      # 改成目标 school_id
        where = " AND ".join(f"{k}=?" for k in ucols)
        n = con.execute(f"SELECT COUNT(*) FROM {t} WHERE {where}", vals).fetchone()[0]
        if n:
            collisions.append((t, i, a, c, dict(zip(ucols, vals))))
    if collisions:
        print(f"\n★ 唯一键碰撞 {len(collisions)} 行（目标 ID 上已有同键行）：")
        for t, i, a, c, v in collisions[:10]:
            print(f"   {t} id={i} {a}→{c} {v}")
        print("   需人工判断保留哪一条；本工具不做删除，交由 quarantine 流程处理。")
        if not args.apply:
            print("\n[DRY-RUN] 未写库。加 --apply 执行。")
            con.close()
            return 0

    if not args.apply:
        print(f"\n[DRY-RUN] 未写库。将重挂 {len(plan)} 行。加 --apply 执行。")
        con.close()
        return 0

    stamp = time.strftime("%Y%m%d_%H%M")
    backup = ROOT / "data" / f"alias_relink.bak_{stamp}.json"
    backup.write_text(json.dumps(
        [{"table": t, "id": i, "from": a, "to": c} for t, i, a, c in plan],
        ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"计划备份 → {backup.name}")

    con.execute("BEGIN")
    n = 0
    for t, i, a, c in plan:
        con.execute(f"UPDATE {t} SET school_id=? WHERE id=?", (c, i))
        n += 1
    con.commit()
    print(f"已重挂 {n} 行（值、来源、行数均未变，只改 school_id）")

    # 读回验收
    left = 0
    for t in TABLES:
        for a in aliases:
            left += con.execute(
                f"SELECT COUNT(*) FROM {t} WHERE school_id=?", (a,)).fetchone()[0]
    print(f"读回：别名 ID 上剩余行 {left}")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
