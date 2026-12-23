"""给档位校准口径做一次性结构迁移（2026-12-23 · 可重跑）。

背景
----
档位（冲/稳/保）的边界从「预测波动带」改成「按历史预测误差分布校准的
录取信心边界」，于是需要两处结构变化：

  1. `vol_plan_slot` 增加 `tier_lo` / `tier_hi` 两列
     —— 落库每个槽位实际生效的保/稳分界与稳/冲分界，
        导出表与网页要能显示「这个档是从哪条线划出来的」。
        旧的 band_lo/band_hi **不动**：它保留原义（预测波动带）。

  2. 新增 `vol_tier_calibration` 表
     —— 落库 (目标年, 批次) 的校准工件（q_safe / q_steady / 误差分位数网格），
        生产运行时直接读它，零计算成本。

做法
----
    1. 快照（SQLite backup API）
    2. 幂等加列（SQLite 的 ADD COLUMN 不幂等，必须先查 PRAGMA table_info）
    3. 建表 + 重建视图：**DDL 全部从 data/schema.sql 真源取**
       （schema_guard.segment / subject_req._extract_ddl），
       本文件绝不自带副本 —— 副本漂移会把错误主键固化成新库（踩坑 #62/#94）
    4. 校验：列存在、类型对、表可读、视图定义与真源一致

注意：槽位里的 tier_lo/tier_hi 是**快照**，历史槽位会保持 NULL。
那是诚实的 —— 它们是旧口径生成的，不该被追认成新口径。
要统一口径请跑 `python etl/rebuild_plans.py --apply` 重跑方案。

用法：
    python etl/migrate_tier_calibration.py            # 预演
    python etl/migrate_tier_calibration.py --apply    # 真正执行
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

from schema_guard import (assert_scoped, emergency_snapshot,  # noqa: E402
                           schema_text, segment)
from subject_req import _extract_ddl  # noqa: E402

DB = ROOT / "data" / "gaokao.db"

# vol_plan_slot 新增列：名 → DDL 片段
NEW_SLOT_COLS = {
    "tier_lo": "REAL",
    "tier_hi": "REAL",
}

# 需要重建的视图（口径变了，视图定义必须跟上）
REBUILD_VIEWS = ("v_vol_plan_output",)


def table_columns(con: sqlite3.Connection, table: str) -> dict[str, dict]:
    return {r[1]: dict(zip(("cid", "name", "type", "notnull", "dflt", "pk"), r))
            for r in con.execute(f"PRAGMA table_info({table})")}


def ensure_slot_columns(con: sqlite3.Connection) -> list[str]:
    """幂等补列；返回实际新增的列名。"""
    cols = table_columns(con, "vol_plan_slot")
    added: list[str] = []
    for name, ddl in NEW_SLOT_COLS.items():
        if name in cols:
            continue
        con.execute(f"ALTER TABLE vol_plan_slot ADD COLUMN {name} {ddl}")
        added.append(name)
    if added:
        con.commit()
    return added


def ensure_calibration_table(con: sqlite3.Connection) -> bool:
    """建 vol_tier_calibration（DDL 从真源取）。返回是否新建。"""
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='vol_tier_calibration'").fetchone()
    if row:
        return False
    con.executescript(_extract_ddl(schema_text(), "vol_tier_calibration"))
    con.commit()
    return True


def rebuild_views(con: sqlite3.Connection) -> list[str]:
    """重建受影响的视图。

    ★ 为什么必须先 DROP
    ------------------
    `CREATE VIEW IF NOT EXISTS` 遇到同名视图会**静默跳过**（踩坑 #62），
    于是「执行了 DDL」不等于「结构变了」—— 旧视图照样返回旧列集，
    而且不报任何错。必须 DROP 后再从真源重建。

    走 schema_guard.segment("G23")：DDL 只有一个真源，本文件不抄副本。
    """
    rebuilt: list[str] = []
    ddl = segment("G23")
    assert_scoped(ddl, allowed={"v_program_collect"})
    for v in REBUILD_VIEWS:
        con.execute(f"DROP VIEW IF EXISTS {v}")
        rebuilt.append(v)
    con.executescript(ddl)
    con.commit()
    return rebuilt


def verify(con: sqlite3.Connection) -> list[str]:
    bad: list[str] = []
    cols = table_columns(con, "vol_plan_slot")
    for name, ddl in NEW_SLOT_COLS.items():
        if name not in cols:
            bad.append(f"vol_plan_slot 缺列 {name}")
        elif cols[name]["type"].upper() != ddl:
            bad.append(f"vol_plan_slot.{name} 类型 = {cols[name]['type']}，应为 {ddl}")

    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='vol_tier_calibration'").fetchone()
    if not row:
        bad.append("缺表 vol_tier_calibration")
    else:
        c2 = table_columns(con, "vol_tier_calibration")
        for need in ("target_year", "batch", "q_safe", "q_steady",
                     "n_errors", "error_grid", "computed_at"):
            if need not in c2:
                bad.append(f"vol_tier_calibration 缺列 {need}")

    # 视图列必须含 tier_lo / tier_hi（口径变更的最后一环）
    for v in REBUILD_VIEWS:
        try:
            vcols = {r[1] for r in con.execute(f"PRAGMA table_info({v})")}
        except sqlite3.Error:
            bad.append(f"视图 {v} 不存在")
            continue
        for need in ("tier_lo", "tier_hi"):
            if need not in vcols:
                bad.append(f"视图 {v} 缺列 {need}（口径变更后必须带上档位边界）")
    return bad


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="档位校准口径结构迁移")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)

    db = Path(a.db)
    con = sqlite3.connect(db)
    try:
        if not a.apply:
            cols = table_columns(con, "vol_plan_slot")
            missing = [n for n in NEW_SLOT_COLS if n not in cols]
            has_tbl = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='vol_tier_calibration'").fetchone() is not None
            vcols = {r[1] for r in con.execute("PRAGMA table_info(v_vol_plan_output)")}
            print(f"预演：vol_plan_slot 缺列 {missing or '无'}；"
                  f"vol_tier_calibration 表{'已存在' if has_tbl else '不存在'}；"
                  f"视图 v_vol_plan_output 缺档位列 "
                  f"{[c for c in ('tier_lo', 'tier_hi') if c not in vcols] or '无'}")
            print("预演结束：--apply 才写库")
            return 0

        print(f"快照：{emergency_snapshot(db, 'pre_migrate_tier_calibration')}")
        added = ensure_slot_columns(con)
        print(f"vol_plan_slot 新增列：{added or '无（已存在）'}")
        created = ensure_calibration_table(con)
        print(f"vol_tier_calibration：{'新建' if created else '已存在'}")
        rebuilt = rebuild_views(con)
        print(f"已重建视图：{rebuilt}")

        bad = verify(con)
        if bad:
            print("校验未通过：")
            for b in bad:
                print(f"  ✗ {b}")
            return 1
        print("校验通过：结构就绪")
        print("下一步：python -m etl.tier_calibration --year 2026 --both --apply"
              "（落库校准工件）")
        print("      python etl/rebuild_plans.py --apply（重跑存量方案）")
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
