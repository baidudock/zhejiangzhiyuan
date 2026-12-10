"""志愿填报引擎 · 位次预测批量落地（G-23 #57 落库 / #58 输入）。

把 `v_program_line` 的历年投档线按 lineage 聚合，调用
`volunteer_engine.forecast_lineage` 生成目标年预测，写入 `vol_rank_forecast`。

口径要点（回测已证，改之前先看 tools/volunteer_backtest.py 的结论）：
  * point='last'：点估计取最近一年的**难度漂移修正后**位次。
  * 波动带用该专业自身实测年际变化；不足 2 年退化为全局 GLOBAL_DELTA。
  * 不做计划数调整（plan_factor）—— 实测单调变差，已移除。

幂等：按 (target_year, batch, lineage_key) 主键 UPSERT，重跑不膨胀。

★ 批次是口径，不是标签
  一段 / 二段是两次独立投档，同一单元在两段的位次量级不同（2026 一段
  min_rank ∈ [15, 184,813]，二段 ∈ [29,161, 292,551]）。预测表若不带
  batch，二段单元会继承一段历史：实测二段方案里 80 个槽位全拿到
  11–12 万的预测（考生位次 20 万），保档塌缩到 1 个槽位。
  所以本脚本**必须**按批次分别构建，两段各自只用自己的历史与自己段线的漂移。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

try:                                        # 作为包导入：python -m etl.forecast_import
    from .volunteer_engine import (
        HistPoint, ScoreRankIndex, forecast_lineage, load_control_lines,
        load_score_rank_indexes,
    )
except ImportError:                         # 直接加 sys.path 后裸导入
    from volunteer_engine import (
        HistPoint, ScoreRankIndex, forecast_lineage, load_control_lines,
        load_score_rank_indexes,
    )


# 批次 → 难度漂移的基准线。段线漂移是「当年整体难度」的代理量，
# 两段的漂移方向可以相反（2023→2026 一段线 +6、二段线 −8），
# 用错基准线等于给二段单元加了 6~14 分的系统偏差。
BATCH_LINE = {"一段": "一段线", "二段": "二段线"}


def load_lineage_points(con: sqlite3.Connection, batch: str = "一段") -> dict[str, list[HistPoint]]:
    """从 v_program_line 抽每个 lineage 的历史点。

    注意必须按 lineage_key 聚合而不是 program_id —— program_id 是年度内
    唯一的，跨年同一个招生单元靠 lineage_key 串起来。
    """
    sql = """
        SELECT lineage_key, year, min_score, min_rank, plan_count, admit_count
          FROM v_program_line
         WHERE lineage_key IS NOT NULL
           AND batch = ?
           AND min_score IS NOT NULL
           AND min_rank  IS NOT NULL
    """
    out: dict[str, list[HistPoint]] = {}
    for lk, y, ms, mr, pc, ac in con.execute(sql, (batch,)):
        out.setdefault(lk, []).append(
            HistPoint(year=int(y), min_score=float(ms), min_rank=int(mr),
                      plan_count=int(pc) if pc else None,
                      admit_count=int(ac) if ac else None))
    return out


def build_forecasts(con: sqlite3.Connection, target_year: int, batch: str = "一段",
                    kappa: float = 1.0, point: str = "last",
                    only_active: bool = True) -> list[tuple]:
    """生成目标年预测。

    only_active=True 时只保留目标年仍在招的 lineage：
    历史上一段有 33,006 个 lineage，但 2026 在招只有 17,403 个
    （其中 14,105 个有历史、3,298 个是新专业）。已停招的 18,901 个算出来
    也没有填报意义，只会在表里占位并让统计口径失真。

    ★ 「在招」必须按**本批次**判断：2026 二段在招 6,696 个 lineage，其中
    6,588 个不在一段名单里。若用一段的 active 集合过滤二段的候选，
    二段会几乎全被丢掉 —— 这正是修复前二段方案「保档 0%」的另一半原因。
    """
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)
    points = load_lineage_points(con, batch)
    line_name = BATCH_LINE.get(batch, "一段线")

    active: set[str] | None = None
    if only_active:
        active = {r[0] for r in con.execute(
            "SELECT DISTINCT lineage_key FROM v_program_line "
            "WHERE year=? AND batch=? AND lineage_key IS NOT NULL", (target_year, batch))}

    rows: list[tuple] = []
    for lk, pts in points.items():
        if active is not None and lk not in active:
            continue
        f = forecast_lineage(pts, target_year, lines, idx, point=point,
                             kappa=kappa, line_name=line_name)
        if f is None:
            continue
        ref_year = max(p.year for p in pts if p.year < target_year)
        rows.append((
            target_year, batch, lk, ref_year,
            f.pred_rank, f.band_lo, f.band_hi,
            f.hist_years, f.volatility, f.volatility_source, f.method,
        ))
    return rows


def apply(con: sqlite3.Connection, target_year: int, batch: str = "一段",
          kappa: float = 1.0, point: str = "last", dry_run: bool = True,
          only_active: bool = True) -> int:
    rows = build_forecasts(con, target_year, batch, kappa, point, only_active)
    now = datetime.now().isoformat(timespec="seconds")
    if dry_run:
        return len(rows)
    con.executemany(
        """INSERT INTO vol_rank_forecast
             (target_year, batch, lineage_key, ref_year, pred_rank, band_lo, band_hi,
              hist_years, volatility, volatility_source, method, computed_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(target_year, batch, lineage_key) DO UPDATE SET
             ref_year=excluded.ref_year, pred_rank=excluded.pred_rank,
             band_lo=excluded.band_lo,  band_hi=excluded.band_hi,
             hist_years=excluded.hist_years, volatility=excluded.volatility,
             volatility_source=excluded.volatility_source,
             method=excluded.method, computed_at=excluded.computed_at""",
        [r + (now,) for r in rows])
    con.commit()
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="生成 vol_rank_forecast 位次预测")
    ap.add_argument("--db", default="data/gaokao.db")
    ap.add_argument("--year", type=int, default=2026)
    ap.add_argument("--batch", default="一段", choices=list(BATCH_LINE))
    ap.add_argument("--both", action="store_true",
                    help="一段与二段一起构建（推荐；两段各自独立，缺一段就有一段考生看不到方案）")
    ap.add_argument("--kappa", type=float, default=1.0)
    ap.add_argument("--point", default="last", choices=["last", "wmed"])
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--all-lineages", action="store_true",
                    help="连已停招的 lineage 一起算（默认只算目标年仍在招的）")
    a = ap.parse_args(argv)

    con = sqlite3.connect(a.db)
    batches = list(BATCH_LINE) if a.both else [a.batch]
    tag = "写入" if a.apply else "预演（--apply 才写库）"
    for b in batches:
        n = apply(con, a.year, b, a.kappa, a.point, dry_run=not a.apply,
                  only_active=not a.all_lineages)
        print(f"{tag}：{a.year} {b} 预测 {n} 个 lineage")

    if a.apply:
        for b in batches:
            q = con.execute(
                "SELECT COUNT(*), ROUND(AVG(pred_rank)), MIN(pred_rank), MAX(pred_rank), "
                "SUM(volatility_source='self'), SUM(volatility_source='global') "
                "FROM vol_rank_forecast WHERE target_year=? AND batch=?",
                (a.year, b)).fetchone()
            print(f"  {b}：库内 {q[0]} 行，预测位次 {q[2]:.0f}–{q[3]:.0f}（均值 {q[1]:.0f}），"
                  f"自身波动 {q[4]} / 全局波动 {q[5]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
