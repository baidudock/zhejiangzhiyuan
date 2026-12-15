"""本段无历史 lineage 的「同校同类」代理预测（G-23q / G-23r）。

解决什么
--------
`vol_rank_forecast` 只给有本段投档位次历史的 lineage 出预测，本段无历史的
单元在 `build_plan()` 里被 `if not f: continue` 整批跳过，从来进不了 80 志愿：
  * 2026 二段：1,941 个 lineage 无本段历史（1,809 全库无历史 / 132 只有一段历史）；
  * 2026 一段：3,298 个在招 lineage 无本段历史（另有 1,140 个压一段线、
    `min_rank=NULL`，它们不在 `v_program_line` 里，**不得造位次**，保持不进方案）。

为什么批次是口径而不是标签
--------------------------
一段 / 二段是两次独立投档，位次量级不同（2026 一段 ≤184,816，
二段 29,161–292,753），段线漂移方向还可能相反（2025→2026 一段线 490→494
= +4，二段线 268→266 = −2）。所以：

  * 只用**本批次**历史，绝不跨段（BB39 / G-23a）；
  * 难度漂移必须用**本批次段线**：一段→`一段线`，二段→`二段线`。
    曾经此处硬编码 `line_name='二段线'`，而 CLI 又允许 `--batch 一段`，
    于是给一段历史套上二段线的漂移，预测系统性偏移 —— 已修（G-23r）；
  * 带宽上限也按批次取：一段夹到当年**一段线 rank_at**（2026 = 184,816），
    二段沿用一分一段表上限（2026 = 292,753）。用全局上限会让一段的
    带宽越界到二段量级，在物理上宣称「预计录到第 25 万名」。

代理口径
--------
对目标年每个「本段无历史」的在招 lineage：

  1. 取**同校 + 同办学层次**、目标年之前的二段投档点；
  2. 排除 lineage 自己（防止把「无历史」伪装成「有历史」）；
  3. 只取最近 3 个不同年份；
  4. 每个点用 `adjust_rank_to_target(..., line_name='二段线')` 修正到目标年；
  5. 点位次先取中位数；再用**同名专业跨校的二段 peer 中位数**做 20% 修正
     （同校中位数 80%），打破「同校同学历专业共用同一中位数」的塌缩；
  6. 波动取同校 peer 相对偏差的 P99，且不低于 DELTA_FLOOR；
  7. 带宽沿用全局 DOWN_RATIO / UP_RATIO，并夹到目标年一分一段上限。

min_peers=2 是实测门槛：只有 1 个 peer 时，2025 年有 7/45 个「冲档」
真实命中（15.6%，超过 15% 验收线）；≥2 个 peer 后降到 4.5%。
宁可少覆盖 51 个 lineage，也不把代理预测做成掷硬币。

标注
----
代理行写入 `vol_rank_forecast` 时：
  * `method` = `proxy_school_level_major20_peers=<n>_majorpeers=<m>_q99`
  * `volatility_source` = `proxy`
  * `hist_years` = 0（**自身**本段历史年数，不把 peer 数冒充自己的历史）
  * `ref_year` = peer 最近年份
候选池会给这些单元打 `PROXY_FORECAST` 标记，绝不伪装成有本段历史。

幂等：`ON CONFLICT DO NOTHING`，且只写目标年 + 批次里**尚无预测**的
lineage。重跑不会把已有本段预测改成代理预测。
"""
from __future__ import annotations

import argparse
import sqlite3
import statistics
import sys
from datetime import datetime
from pathlib import Path

try:                                        # 作为包导入：python -m etl.forecast_proxy
    from .volunteer_engine import (
        HistPoint, adjust_rank_to_target, load_control_lines,
        load_score_rank_indexes, DOWN_RATIO, UP_RATIO, DELTA_FLOOR, DELTA_CAP,
    )
except ImportError:                         # 直接加 sys.path 后裸导入
    from volunteer_engine import (
        HistPoint, adjust_rank_to_target, load_control_lines,
        load_score_rank_indexes, DOWN_RATIO, UP_RATIO, DELTA_FLOOR, DELTA_CAP,
    )


SCOPE = "school_level"
MIN_PEERS = 2
RECENT_YEARS = 3
DEV_Q = 0.99
MAJOR_WEIGHT = 0.20          # 同名专业跨校中位数的权重，实测兼顾精度与区分度
MIN_MAJOR_PEERS = 2
PROXY_PREFIX = "proxy_school_level"

# 批次 → 难度漂移基准线。与 forecast_import.BATCH_LINE 同口径，必须显式映射：
# 2023→2026 一段线 488→494（+6）、二段线 274→266（−8），方向相反。
BATCH_LINE = {"一段": "一段线", "二段": "二段线"}


def _max_rank_of_batch(con: sqlite3.Connection, target_year: int, batch: str,
                       idx: dict) -> int | None:
    """本批次预测位次的物理上限；取不到就返回 None，不瞎猜。

    一段必须夹到当年一段线 rank_at，而不是一分一段表的全局最大位次
    （2026 两者是 184,816 vs 292,753）。二段沿用表上限，与既有口径一致。
    """
    if batch == "一段":
        row = con.execute(
            "SELECT rank_at FROM admit_control_line "
            "WHERE year=? AND line_name='一段线' AND rank_at IS NOT NULL",
            (target_year,)).fetchone()
        if row and int(row[0]) > 0:
            return int(row[0])
    i = idx.get(target_year)
    return int(i.max_rank) if i is not None and i.max_rank > 0 else None


def _method(n: int, nm: int) -> str:
    return (f"{PROXY_PREFIX}_major{int(MAJOR_WEIGHT * 100)}"
            f"_peers={n}_majorpeers={nm}_q{int(DEV_Q * 100)}")


def is_proxy(method: str | None) -> bool:
    return bool(method and method.startswith(PROXY_PREFIX))


def proxy_rows(
    con: sqlite3.Connection,
    target_year: int,
    batch: str = "二段",
    *,
    min_peers: int = MIN_PEERS,
    recent_years: int = RECENT_YEARS,
    dev_q: float = DEV_Q,
    active_only: bool = True,
    require_no_local_history: bool = True,
    skip_existing: bool = True,
) -> list[tuple]:
    """构造代理预测行；不写库。返回顺序可直接 executemany 到 vol_rank_forecast。"""
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)
    max_rank = _max_rank_of_batch(con, target_year, batch, idx)
    line_name = BATCH_LINE.get(batch)
    if line_name is None:
        raise ValueError(f"未知批次 {batch!r}，无法选择难度漂移基准线")

    active: set[str] | None = None
    if active_only:
        active = {r[0] for r in con.execute(
            "SELECT DISTINCT lineage_key FROM v_program_line "
            "WHERE year=? AND batch=? AND lineage_key IS NOT NULL",
            (target_year, batch))}

    local_hist: set[str] | None = None
    if require_no_local_history:
        local_hist = {r[0] for r in con.execute(
            "SELECT DISTINCT lineage_key FROM v_program_line "
            "WHERE batch=? AND year<? AND lineage_key IS NOT NULL "
            "AND min_rank IS NOT NULL AND min_rank >= 1", (batch, target_year))}

    existing: set[str] | None = None
    if skip_existing:
        existing = {r[0] for r in con.execute(
            "SELECT lineage_key FROM vol_rank_forecast "
            "WHERE target_year=? AND batch=?", (target_year, batch))}

    # peer 必须先调整到目标年口径再做中位数；同校同层次但年份不同，
    # 直接比较原始 min_rank 会把「难度漂移」误当成「专业差异」。
    groups: dict[tuple[str, str], list[tuple[str, int, float]]] = {}
    major_groups: dict[str, list[tuple[str, int, float]]] = {}
    sql = """
        SELECT lineage_key, school_id, enroll_level, enroll_name, year, min_score,
               min_rank, plan_count, admit_count
          FROM v_program_line
         WHERE batch=? AND year<? AND lineage_key IS NOT NULL
           AND school_id IS NOT NULL AND min_rank IS NOT NULL AND min_rank >= 1
    """
    for lk, sid, lvl, name, y, ms, mr, pc, ac in con.execute(sql, (batch, target_year)):
        h = HistPoint(int(y), float(ms), int(mr), int(pc) if pc else None,
                      int(ac) if ac else None)
        adj = adjust_rank_to_target(h, target_year, lines, idx, line_name=line_name)
        groups.setdefault((str(sid), str(lvl or "")), []).append((str(lk), int(y), adj))
        major_groups.setdefault(str(name or ""), []).append((str(lk), int(y), adj))

    targets = con.execute(
        "SELECT DISTINCT lineage_key, school_id, enroll_level, enroll_name "
        "FROM v_program_line "
        "WHERE year=? AND batch=? AND lineage_key IS NOT NULL AND school_id IS NOT NULL",
        (target_year, batch)).fetchall()

    rows: list[tuple] = []
    for lk, sid, lvl, name in targets:
        lk, sid = str(lk), str(sid)
        if active is not None and lk not in active:
            continue
        if local_hist is not None and lk in local_hist:
            continue                      # 有本段历史 → 绝不能用代理覆盖
        if existing is not None and lk in existing:
            continue                      # 已有预测（含正常预测）→ 不动
        arr = [x for x in groups.get((sid, str(lvl or "")), ()) if x[0] != lk]
        if len(arr) < min_peers:
            continue
        years = sorted({x[1] for x in arr}, reverse=True)[:recent_years]
        vals = [x[2] for x in arr if x[1] in years]
        if len(vals) < min_peers:
            continue

        pred = statistics.median(vals)

        # 同名专业跨校 peer 只占 20%：不足以单独定档（同专业在不同学校的
        # 位次可以差 10 万），但足以打破「同校同学历 23 个专业共用一个中位数」
        # 的塌缩（BB28）。实测权重 0.2 时中位相对误差 4.4%、最大同值组 6 个。
        majors = [x for x in major_groups.get(str(name or ""), ()) if x[0] != lk]
        mvals: list[float] = []
        if len(majors) >= MIN_MAJOR_PEERS:
            myears = sorted({x[1] for x in majors}, reverse=True)[:recent_years]
            mvals = [x[2] for x in majors if x[1] in myears]
        if len(mvals) >= MIN_MAJOR_PEERS:
            pred = (1.0 - MAJOR_WEIGHT) * pred + MAJOR_WEIGHT * statistics.median(mvals)
        if pred <= 0:
            continue
        # 点估计本身也不得越过本批次上限：一段 184,816 / 二段 292,753。
        # 只夹带宽不夹点估计会出现 pred=186,732 > band_hi=184,816 的自相矛盾行
        # （实测修前 1 行、库内既有直接预测另有 108 行同类越界，后者属另一口径）。
        if max_rank:
            pred = min(pred, float(max_rank))

        # 波动仍按同校 peer 的相对偏差取 P99：这是「同校同类」代理的主要不确定性，
        # 把跨校专业偏差再乘进带宽会让保档过宽、稳档失真。
        devs = sorted(abs(v - pred) / pred for v in vals)
        k = min(len(devs) - 1, int(dev_q * len(devs)))
        vol = min(max(DELTA_FLOOR, devs[k]), DELTA_CAP)
        lo = pred * (1.0 - DOWN_RATIO * vol)
        hi = pred * (1.0 + UP_RATIO * vol)
        if max_rank:
            lo = min(lo, float(max_rank))
            hi = min(hi, float(max_rank))

        rows.append((
            target_year, batch, lk, max(years), pred, lo, hi,
            0, vol, "proxy", _method(len(vals), len(mvals)),
        ))
    return rows


def apply(
    con: sqlite3.Connection,
    target_year: int,
    batch: str = "二段",
    *,
    dry_run: bool = True,
    **kwargs,
) -> int:
    rows = proxy_rows(con, target_year, batch, **kwargs)
    if dry_run:
        return len(rows)
    now = datetime.now().isoformat(timespec="seconds")
    con.executemany(
        """INSERT INTO vol_rank_forecast
             (target_year, batch, lineage_key, ref_year, pred_rank, band_lo, band_hi,
              hist_years, volatility, volatility_source, method, computed_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(target_year, batch, lineage_key) DO NOTHING""",
        [r + (now,) for r in rows])
    con.commit()
    return len(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="本段无历史 lineage 的同校同类代理预测（按批次自动选段线与位次上限）")
    ap.add_argument("--db", default="data/gaokao.db")
    ap.add_argument("--year", type=int, default=2026)
    ap.add_argument("--batch", default="二段", choices=["一段", "二段"])
    ap.add_argument("--min-peers", type=int, default=MIN_PEERS)
    ap.add_argument("--recent-years", type=int, default=RECENT_YEARS)
    ap.add_argument("--dev-q", type=float, default=DEV_Q)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--replace-proxy", action="store_true",
                    help="先删掉本批次已有 proxy_* 行再重建；只删代理，绝不碰自身历史预测")
    a = ap.parse_args(argv)

    con = sqlite3.connect(a.db)
    kwargs = dict(min_peers=a.min_peers, recent_years=a.recent_years, dev_q=a.dev_q)
    if a.apply and a.replace_proxy:
        old = con.execute(
            "DELETE FROM vol_rank_forecast WHERE target_year=? AND batch=? "
            "AND method LIKE 'proxy_%'", (a.year, a.batch)).rowcount
        con.commit()
        print(f"已清除旧代理预测 {old} 行（自身历史预测未动）")
    n = apply(con, a.year, a.batch, dry_run=not a.apply, **kwargs)
    print(f"{'写入' if a.apply else '预演（--apply 才写库）'}："
          f"{a.year} {a.batch} 代理预测 {n} 个本段无历史 lineage")
    if a.apply:
        q = con.execute(
            "SELECT COUNT(*), SUM(method LIKE 'proxy_%'), MIN(pred_rank), MAX(pred_rank), "
            "SUM(volatility_source='proxy') FROM vol_rank_forecast "
            "WHERE target_year=? AND batch=?", (a.year, a.batch)).fetchone()
        print(f"  {a.batch}：库内 {q[0]} 行，其中代理 {q[1]} 行，预测位次 {q[2]:.0f}–{q[3]:.0f}，"
              f"来源标记正确 {q[4]} 行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
