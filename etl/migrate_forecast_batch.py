"""给 `vol_rank_forecast` 加 batch 维度（G-23a 修正 · 一次性迁移，可重跑）。

问题
----
主键原本是 `(target_year, lineage_key)`，没有批次。一段与二段是**两次独立
投档**，同一个招生单元在两段的投档位次量级完全不同：

    2026 一段 min_rank ∈ [15, 184,813]      2026 二段 min_rank ∈ [29,161, 292,551]

于是二段单元会继承一段历史算出的预测。实测二段方案（考生位次 200,000）：
80 个槽位全部拿到 111,498–254,493 的预测（一段量级），
26 个槽位判成「冲、概率 0.6%」，**保档只剩 1 个槽位**（正常应 16 个）。
`v_vol_candidate` 同样只按 year+lineage 关联，二段考生的候选池会混进一段单元。

做法
----
预测是**纯派生数据**（全部来自 `v_program_line` 的历年投档线，可随时重算），
没有任何人工输入，所以整表重建是安全的 —— 这也是为什么可以直接 DROP。

    1. 快照
    2. DROP VIEW v_vol_candidate / DROP TABLE vol_rank_forecast
    3. 执行 schema.sql 的 [[G23]] 段（**唯一** DDL 来源，不在这里重抄 DDL）
    4. 校验：表有 batch 列且在**主键**里；v_vol_candidate 关联条件带 batch
    5. 一段 + 二段各自重建

第 4 步不是形式主义。`CREATE TABLE IF NOT EXISTS` / `CREATE VIEW IF NOT EXISTS`
遇到同名对象会**静默跳过**（踩坑 #62：重建视图的工具曾因此「跑成功但没生效」），
所以「执行完 DDL」不等于「结构变了」，必须回头查 `sqlite_master` 和主键。

用法：
    python etl/migrate_forecast_batch.py                # 预演
    python etl/migrate_forecast_batch.py --apply        # 真正执行
    python etl/migrate_forecast_batch.py --apply --skip-build   # 只改结构不重算
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

from schema_guard import assert_scoped, emergency_snapshot, segment  # noqa: E402
from forecast_import import BATCH_LINE, apply as build_forecast  # noqa: E402

DB = ROOT / "data" / "gaokao.db"


def table_columns(con: sqlite3.Connection, table: str) -> dict[str, dict]:
    """{列名: PRAGMA table_info 行}。"""
    return {r[1]: dict(zip(("cid", "name", "type", "notnull", "dflt", "pk"), r))
            for r in con.execute(f"PRAGMA table_info({table})")}


def ensure_levels_column(con: sqlite3.Connection) -> bool:
    """给 `vol_candidate_profile` 补 `levels` 列（同一轮修的「方案不可复现」）。

    `Profile.from_row` 一直在读 `d.get("levels")`，但表里从来没有这一列，
    于是永远退化成默认「本科」。一段看不出问题（一段本来就几乎全是本科），
    二段则是灾难：6,696 个单元里 6,154 个是专科（91.9%），
    按本科筛只剩 542 个，且本科在二段的最高投档位次只到 206,636 ——
    位次 20 万的考生按本科筛**客观上不可能有保档**（实测保档 0 个）。

    SQLite 的 ADD COLUMN 不能带非常量默认值以外的约束，这里用常量默认
    '本科'，与 `Profile.levels` 的缺省值一致。
    """
    cols = table_columns(con, "vol_candidate_profile")
    if "levels" in cols:
        return False
    con.execute("ALTER TABLE vol_candidate_profile "
                "ADD COLUMN levels TEXT NOT NULL DEFAULT '本科'")
    con.commit()
    return True


def verify(con: sqlite3.Connection) -> list[str]:
    """返回问题列表；空列表 = 结构正确。"""
    bad: list[str] = []

    cols = table_columns(con, "vol_rank_forecast")
    if "batch" not in cols:
        bad.append("vol_rank_forecast 没有 batch 列（DDL 被 IF NOT EXISTS 静默跳过）")
    else:
        if not cols["batch"]["notnull"]:
            bad.append("vol_rank_forecast.batch 允许 NULL")
        if cols["batch"]["pk"] == 0:
            bad.append("vol_rank_forecast.batch 不在主键里 —— "
                       "两段会互相覆盖，等于没改")

    # 主键列序必须是 (target_year, batch, lineage_key)
    pk = [c["name"] for c in cols.values() if c["pk"] > 0]
    pk.sort(key=lambda n: cols[n]["pk"])
    if pk and pk != ["target_year", "batch", "lineage_key"]:
        bad.append(f"vol_rank_forecast 主键是 {pk}，期望 "
                   "['target_year','batch','lineage_key']")

    row = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='view' AND name='v_vol_candidate'"
    ).fetchone()
    if not row:
        bad.append("v_vol_candidate 视图不存在")
    elif "f.batch = c.batch" not in (row[0] or ""):
        bad.append("v_vol_candidate 的关联条件没有 batch —— "
                   "二段考生的候选池仍会混进一段单元")

    if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' "
            "AND name='idx_vol_forecast_batch'").fetchone():
        bad.append("缺少 idx_vol_forecast_batch 索引（两段按 batch 取数会全表扫）")

    if "levels" not in table_columns(con, "vol_candidate_profile"):
        bad.append("vol_candidate_profile 缺 levels 列 —— 方案不可复现"
                   "（重跑会退化成按本科筛，二段丢掉 91.9% 的单元）")
    return bad


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="vol_rank_forecast 加 batch 维度")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--year", type=int, default=2026)
    ap.add_argument("--apply", action="store_true", help="真正执行（默认预演）")
    ap.add_argument("--skip-build", action="store_true",
                    help="只改结构，不重算预测")
    a = ap.parse_args(argv)

    db = Path(a.db)
    con = sqlite3.connect(db)
    try:
        cols = table_columns(con, "vol_rank_forecast")
        # 「batch 迁移是否还需要做」只看 batch 相关的结构问题；
        # levels 列是独立的加列操作，混在一起会让 batch 已经迁好时又整表重建一遍。
        batch_bad = [p for p in verify(con) if "levels" not in p]
        need_batch = "batch" not in cols or bool(batch_bad)
        if not need_batch:
            print("vol_rank_forecast 结构已是新口径。")
            if "levels" in table_columns(con, "vol_candidate_profile"):
                print("vol_candidate_profile.levels 列已存在。")
            elif a.apply:
                ensure_levels_column(con)
                print("已补 vol_candidate_profile.levels 列")
            else:
                print("vol_candidate_profile 仍缺 levels 列（--apply 才补）")
        else:
            before = con.execute("SELECT COUNT(*) FROM vol_rank_forecast").fetchone()[0]
            print(f"现有 vol_rank_forecast {before} 行，结构待迁移")
            if not a.apply:
                print("预演：--apply 才执行（会 DROP 并重建该表）")
                return 0

            snap = emergency_snapshot(db, "pre_forecast_batch")
            print(f"快照：{snap}")

            ddl = segment("G23")
            # G23 段本身没有 DROP；DROP 只在这里显式做，且只针对这两个对象。
            assert_scoped(ddl, allowed=set())
            con.executescript(
                "DROP VIEW  IF EXISTS v_vol_candidate;\n"
                "DROP TABLE IF EXISTS vol_rank_forecast;\n")
            con.executescript(ddl)
            con.commit()

            if ensure_levels_column(con):
                print("已补 vol_candidate_profile.levels 列")

            problems = verify(con)
            if problems:
                print("!! 结构校验失败：")
                for p in problems:
                    print(f"   - {p}")
                return 1
            print("结构校验通过：batch 在主键内，v_vol_candidate 关联带 batch")

        if a.skip_build:
            print("已跳过重算（--skip-build）")
            return 0

        if not a.apply:
            for b in BATCH_LINE:
                n = build_forecast(con, a.year, b, dry_run=True, only_active=True)
                print(f"  预演 {a.year} {b}：将写入 {n} 个 lineage")
            print("预演结束：--apply 才写库")
            return 0

        for b in BATCH_LINE:
            n = build_forecast(con, a.year, b, dry_run=False, only_active=True)
            q = con.execute(
                "SELECT COUNT(*), MIN(pred_rank), MAX(pred_rank) "
                "FROM vol_rank_forecast WHERE target_year=? AND batch=?",
                (a.year, b)).fetchone()
            print(f"重建 {a.year} {b}：写入 {n} 个 lineage，"
                  f"库内 {q[0]} 行，预测位次 {q[1]:.0f}–{q[2]:.0f}")
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
