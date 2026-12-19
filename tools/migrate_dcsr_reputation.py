#!/usr/bin/env python3
"""把 schema.sql 中 [[DMJR]] 段（学科级 D 级社会评价表）应用到活库。

设计约束：
  - DDL 唯一真源是 data/schema.sql；本脚本从文件里切段执行，不自带副本
    （healthcheck BB94 会拒绝任何脚本自带表 DDL）。
  - 写库前强制快照（db_snapshot.create），失败可回滚。
  - 幂等：CREATE TABLE / INDEX IF NOT EXISTS，重复执行无副作用。
  - 只建空表，不写任何数据；数据由 etl/reputation_discipline_import.py --apply 负责。

用法：
  python tools/migrate_dcsr_reputation.py --dry-run
  python tools/migrate_dcsr_reputation.py --apply
"""
from __future__ import annotations

import argparse
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "gaokao.db"
SCHEMA = ROOT / "data" / "schema.sql"


def ddl_block() -> str:
    sql = SCHEMA.read_text(encoding="utf-8")
    m = re.search(r"-- \[\[DMJR START\]\].*?\n(.*?)\n-- \[\[DMJR END\]\]", sql, re.S)
    if not m:
        raise RuntimeError("schema.sql 里找不到 [[DMJR START]]/[[DMJR END]] 段")
    return m.group(1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="显式干跑（默认即干跑）")
    args = ap.parse_args()
    block = ddl_block()
    stmts = [s.strip() for s in block.split(";") if s.strip()]
    print(f"从 schema.sql 切出 {len(stmts)} 条 DDL：")
    for s in stmts:
        # 去掉前导注释行再取对象名
        body = "\n".join(ln for ln in s.splitlines() if not ln.strip().startswith("--"))
        mm = re.search(r"CREATE\s+(?:UNIQUE\s+)?(?:TABLE|INDEX)\s+"
                       r"(?:IF\s+NOT\s+EXISTS\s+)?([\w]+)", body, re.I)
        print("  " + (mm.group(1) if mm else s[:50]))

    if not args.apply:
        print("[干跑] 未写库；确认后加 --apply（会先自动快照）")
        return 0

    import sys
    sys.path.insert(0, str(ROOT / "tools"))
    from db_snapshot import create
    create("pre_dcsr_reputation")

    con = sqlite3.connect(DB)
    try:
        for s in stmts:
            con.execute(s)
        con.commit()
        cols = [r[1] for r in con.execute("PRAGMA table_info(ref_discipline_reputation)")]
        print("已建表 ref_discipline_reputation，列：", ", ".join(cols))
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
