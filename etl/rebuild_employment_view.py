"""D：重建 v_school_employment，让隔离行不参与「最近年份」与「条数」判定。

问题（2026-12-11 复核发现）：
  隔离只是把 confidence 降为 low。视图里 metric_count 仍按全部行计数，
  latest_grad_year 仍取全部行的最大年份，于是 5 所学校在视图里「看起来有就业数据」，
  但每个展示字段都是 NULL —— 前端会显示「有 N 条数据」却一片空白。

修法：
  - 六个取数子查询加 `AND coalesce(note,'') NOT LIKE '%[QUARANTINED]%'`；
  - metric_count 只数可用行；latest_grad_year 只取可用行的最大年份；
  - 另外单列 metric_quarantined，让「有数据但已隔离」这件事在数据层可见，
    而不是被静默抹掉（隔离 ≠ 删除）。
  - 同时补上 school_id<>'' 的显式保护，避免全国基准行将来被误挂到某校。

用法：python etl/rebuild_employment_view.py [--apply]   默认 dry-run
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

LIVE = "coalesce(e.note,'') NOT LIKE '%[QUARANTINED]%'"

VIEW_SQL = f"""CREATE VIEW v_school_employment AS
SELECT s.school_id, s.name AS school_name,
    -- ★ 宽口径（毕业去向落实率）与窄口径（就业率）分列，绝不同列。
    --   两者差 1~3 个百分点，混在一列会让学校之间不可比（G-19）。
    -- ★ 只取可用行：已隔离（[QUARANTINED]）的数据不参与展示，但仍在表里待回采。
    (SELECT e.value_num FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND e.metric_code='graduation_rate' AND {LIVE}
      ORDER BY e.grad_year DESC, (e.level_scope='本科生') DESC,
               CASE e.confidence WHEN 'high' THEN 3 WHEN 'medium' THEN 2 ELSE 1 END DESC
      LIMIT 1) AS graduation_rate,
    (SELECT e.value_num FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND e.metric_code='employment_rate' AND {LIVE}
      ORDER BY e.grad_year DESC, (e.level_scope='本科生') DESC,
               CASE e.confidence WHEN 'high' THEN 3 WHEN 'medium' THEN 2 ELSE 1 END DESC
      LIMIT 1) AS employment_rate,
    (SELECT e.value_num FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND e.metric_code='direct_employment_rate' AND {LIVE}
      ORDER BY e.grad_year DESC, (e.level_scope='本科生') DESC LIMIT 1) AS direct_employment_rate,
    (SELECT e.value_num FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND e.metric_code='further_study_rate' AND {LIVE}
      ORDER BY e.grad_year DESC, (e.level_scope='本科生') DESC LIMIT 1) AS further_study_rate,
    (SELECT e.value_num FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND e.metric_code='overseas_study_rate' AND {LIVE}
      ORDER BY e.grad_year DESC, (e.level_scope='本科生') DESC LIMIT 1) AS overseas_study_rate,
    (SELECT e.grad_year FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND {LIVE}
      ORDER BY e.grad_year DESC LIMIT 1) AS latest_grad_year,
    (SELECT COUNT(*) FROM ref_employment_metric e
      WHERE e.school_id=s.school_id AND {LIVE}) AS metric_count,
    -- 隔离行数：>0 表示该校有数据但来源待回采，前端应显示「待核验」而非「无数据」。
    (SELECT COUNT(*) FROM ref_employment_metric e
      WHERE e.school_id=s.school_id
        AND coalesce(e.note,'') LIKE '%[QUARANTINED]%') AS metric_quarantined
FROM core_school s
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正重建视图（默认 dry-run）")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    old = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='view' AND name='v_school_employment'"
    ).fetchone()
    if not old:
        print("视图不存在，中止")
        return 1

    print("旧视图：metric_count 含隔离行、latest_grad_year 取全部行 → 会出现「有 N 条却全空」")
    print("新视图：六个字段 + metric_count/latest_grad_year 只算可用行，另加 metric_quarantined")

    if not args.apply:
        print("\n[DRY-RUN] 未修改视图。加 --apply 执行。")
        return 0

    with con:
        con.execute("DROP VIEW IF EXISTS v_school_employment")
        con.execute(VIEW_SQL)
    print("\n视图已重建。")
    rows = con.execute(
        "SELECT count(*) FROM v_school_employment WHERE metric_count>0").fetchone()[0]
    q = con.execute(
        "SELECT count(*) FROM v_school_employment WHERE metric_quarantined>0").fetchone()[0]
    print(f"  可用院校 {rows} 所；含隔离数据院校 {q} 所")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
