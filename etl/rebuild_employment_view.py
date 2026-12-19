"""重建 v_school_employment，让隔离行不参与「最近年份」与「条数」判定。

问题（2026-12-11 复核发现）：
  隔离只是把 confidence 降为 low。视图里 metric_count 仍按全部行计数，
  latest_grad_year 仍取全部行的最大年份，于是 5 所学校在视图里「看起来有就业数据」，
  但每个展示字段都是 NULL —— 前端会显示「有 N 条数据」却一片空白。

修法（2026-12-11 首次修，2026-12-18 改口径）：
  - 六个取数子查询加 `AND coalesce(note,'') NOT LIKE '%[QUARANTINED]%'`；
  - metric_count 只数可用行；latest_grad_year 只取可用行的最大年份；
  - 另外单列 metric_quarantined，让「有数据但已隔离」这件事在数据层可见，
    而不是被静默抹掉（隔离 ≠ 删除）。

★ 2026-12-18：视图定义**不再自带副本**，改为从 `data/schema.sql` 取。

  事故记录：本文件此前自带一份 `VIEW_SQL`（与 `etl/subject_req.py` 自带
  `core_program_subject` 的 DDL 副本是**同一类缺陷**）。后果实测：
  `data/schema.sql` 里 G14 段带的 v_school_employment 是**陈旧版**
  （没有隔离过滤、没有 metric_quarantined），而活库用的是本文件的新版 ——
  活库比真源新。于是跑 `employment_import.py --apply`（走
  `apply_segment(DB, "G14")`）会 `DROP VIEW` + 用陈旧定义重建：
      · 隔离过滤消失 → 127 条隔离行又混进「有数据」判定；
      · `metric_quarantined` 列直接消失；
      · `metric_count>0` 的院校数从 **92 掉到 0**。
  真源才是唯一口径 → 定义必须住在真源里，脚本只负责把它落到活库。

用法：python etl/rebuild_employment_view.py [--apply]   默认 dry-run
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
sys.path.insert(0, str(ROOT / "etl"))

VIEW_NAME = "v_school_employment"


def view_sql_from_source() -> str:
    """从 `data/schema.sql`（DDL 唯一真源）切出本视图的定义。

    不自己拼 SQL —— 一旦这里再带一份副本，就会重演 2026-12-18 的回退事故。
    """
    from schema_guard import schema_text, split_sql_statements

    sql = schema_text()
    for stmt in split_sql_statements(sql):
        t = stmt.strip()
        if not t:
            continue
        if t.upper().startswith("CREATE VIEW ") and VIEW_NAME in t.split("(")[0]:
            return t
    raise RuntimeError(
        f"schema.sql 里找不到 {VIEW_NAME} 的 CREATE VIEW —— "
        "真源被改名或删了，拒绝用本地副本兜底（宁可报错，不要漂移）")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正重建视图（默认 dry-run）")
    args = ap.parse_args()

    view_sql = view_sql_from_source()
    print("视图定义来源：data/schema.sql（DDL 唯一真源）")

    con = sqlite3.connect(DB)
    old = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='view' AND name=?", (VIEW_NAME,)
    ).fetchone()
    if not old:
        print("视图不存在，中止")
        return 1

    old_has_quarantine = "metric_quarantined" in (old[0] or "")
    print(f"旧视图：{'含' if old_has_quarantine else '不含'} metric_quarantined "
          f"（{'已隔离过滤' if '[QUARANTINED]' in (old[0] or '') else '无隔离过滤'}）")
    print("新视图（真源）：六个字段 + metric_count/latest_grad_year 只算可用行，"
          "另加 metric_quarantined")

    if not args.apply:
        print("\n[DRY-RUN] 未修改视图。加 --apply 执行。")
        con.close()
        return 0

    with con:
        con.execute(f"DROP VIEW IF EXISTS {VIEW_NAME}")
        con.execute(view_sql)
    print("\n视图已重建。")

    # 读回验收：定义必须与真源一致，且隔离过滤必须生效。
    now = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='view' AND name=?", (VIEW_NAME,)
    ).fetchone()[0] or ""
    if "metric_quarantined" not in now:
        con.close()
        print("!! 读回失败：metric_quarantined 列不见了 —— 真源可能没改对")
        return 1
    if "[QUARANTINED]" not in now:
        con.close()
        print("!! 读回失败：隔离过滤不见了")
        return 1

    rows = con.execute(
        "SELECT count(*) FROM v_school_employment WHERE metric_count>0").fetchone()[0]
    q = con.execute(
        "SELECT count(*) FROM v_school_employment WHERE metric_quarantined>0").fetchone()[0]
    print(f"  可用院校 {rows} 所；含隔离数据院校 {q} 所")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
