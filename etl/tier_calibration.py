"""档位口径校准模块 —— 决定「冲 / 稳 / 保」三条边界放在哪里。

★ 为什么需要这个模块（2026-12-23）
-----------------------------------
原来的档位边界来自 `volunteer_engine.forecast_lineage` 里的**波动带**：

    band_lo = pred × (1 − DOWN_RATIO × vol)
    band_hi = pred × (1 + UP_RATIO × vol)

其中 vol 是**该专业投档线自身的年际抖动**（今年比去年难了多少）。

但考生面对的不确定度不是这个，而是**预测误差**：
    「我以为这个专业今年在 X 位次录，实际在 Y 位次录」

两者不是一回事，实测后果很严重：
    * 波动带的中位是 [0.883×pred, 1.185×pred]，对称包住 pred；
    * 真实误差中位是 1.022×pred；
    * 于是「稳」档区间的**一半必然落在真实投档线之上** ——
      说「稳」却只有约一半录得上。

实测（滚动回测，2024/2025/2026）：
    旧口径（波动带）：稳档兑现率 52.7% / 55.3%
    新口径（本模块）  ：稳档兑现率 93.7% / 92.9%

根因一句话：**把「预测区间（真实线可能落在哪）」当成了
「录取信心区间（我能不能录）」。**

★ 本模块怎么定边界
------------------
边界由**误差分布的下侧分位数**给出，而不是波动带：

    q_safe   = 误差分布 p05   （比这更靠前 → 稳录）
    q_steady = 误差分布 p25   （比这更靠后 → 录不上）

    保：rank <  pred × q_safe
    稳：pred × q_safe ≤ rank < pred × q_steady
    冲：rank ≥ pred × q_steady

为什么用下侧分位数而不是中位数：
    误差分布的**形状**跨年稳定，**中心**跨年不稳定。
    实测三年：
      p05  0.830 / 0.868 / 0.887   跨度 0.057
      p10  0.860 / 0.910 / 0.914   跨度 0.054
      p25  0.916 / 0.956 / 0.949   跨度 0.040
      p50  1.119 / 1.001 / 1.022   跨度 0.118  ← 中心不稳
      p90  1.467 / 1.206 / 1.215   跨度 0.261  ← 长尾更不稳
    所以边界取下侧分位数（形状稳），不取中心（不稳）。

★ 无泄漏保证
------------
给目标年 Y 定边界时，分位数只用 **Y 之前年份**的预测误差算出来。
2026 的边界来自 2024+2025 的误差分布；2026 自己的实际录取线全程不参与。
（这一点很关键：拿目标年的实际结果反推自己的边界，是自欺欺人。）

★ 校准工件（TierCalibration）
----------------------------
本模块对外只暴露一个工件：`(target_year, batch)` 对应的一份校准结果，
里面有三样东西，全部来自**同一份误差样本**，因此彼此自洽：

    q_safe / q_steady   档位边界系数（保/稳分界、稳/冲分界）
    grid                误差分布的分位数网格 [(q, value), ...]
    admit_estimate()    把握度 = 误差分布的生存函数 1 − F(rank_c / pred)

档位与把握度因此是同一个分布的两种读法：

    考生位次 rank_c，预测位次 pred，误差 R = 真实投档位次 / pred
    被录取  ⟺  真实投档位次 ≥ rank_c  ⟺  R ≥ rank_c / pred

    保：rank_c <  pred × F⁻¹(0.05)  → 把握度 ≥ 95%
    稳：… ≤ rank_c < pred × F⁻¹(0.25) → 把握度 75%–95%
    冲：rank_c ≥ pred × F⁻¹(0.25)  → 把握度 < 75%

★ 与「预测层偏差校正」的区别（为什么不做那个）
------------------------------------------------
也试过「按专业族/位次段给预测乘一个偏差系数」（临床医学 1.13–1.38、
高分段 1.29–1.58，三年方向一致）。但样本外检验不成立：
    * 用前一年的系数校正下一年，比值看似改善，中位APE 反而变大
    * 10 名考生对照：0 人改善、1 人变差
根因是预测的**判别准确率已达 98.98%**，误差主要在**档位边界**而非中心。
所以正确动作是改边界，不是改预测值。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Sequence

try:
    from .volunteer_engine import (HistPoint, ScoreRankIndex, forecast_lineage,
                                   load_control_lines, load_score_rank_indexes)
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from volunteer_engine import (HistPoint, ScoreRankIndex, forecast_lineage,
                                  load_control_lines, load_score_rank_indexes)

# 边界取误差分布的这两个分位数
Q_SAFE = 0.05       # p05：比这更靠前 → 保
Q_STEADY = 0.25     # p25：比这更靠后 → 冲

# 误差样本少于这个数就不取分位数（样本太少中位数不稳）
MIN_ERROR_SAMPLES = 200

# 用目标年之前多少年的历史来算误差分布。
#
# ★ 为什么只用近 2 年（而不是 3 年）
# ------------------------------------
# 2023 年的预测误差分布是**坏的**：p05=0.485 / p25=0.744，远低于其他年份。
# 根因（tools/forecast_err_2023_probe.py 已定位）：2023 年有一批顶尖高校的
# 「试验班类」在 `adjust_rank_to_target` 的「顶端溢出保护」分支里，
# 预测位次全部塌缩成同一个值（实测 2650），而实际位次是 1 / 2 / 13 / 69…
#   err<0.7 的样本占 2023 全年的 21.3%（2022/2024/2025 都不到 1%）。
# 这不是市场规律，是那一年的算法/数据缺陷，把它算进校准样本会
# 把 p05/p25 整体拉低、边界变得过严（实测 q_safe 0.842 → 0.601）。
#
# 所以校准样本只用**近 2 年**（对 2026 是 2024+2025），既避开 2023 的坏数据，
# 又保留足够的样本量（2024+2025 合计约 2.6 万个误差样本）。
#
# ★ 另一个坑：更早的年份（2021/2022）历史样本极少，预测误差天然更大
#   （只有 1 年历史时预测就是那一年的位次，误差全靠难度漂移），
#   同样会把分位数拉低。两者叠加时 q_safe 从 0.842 掉到 0.601。
CALIB_HISTORY_YEARS = 2

# 误差分布的分位数网格（把握度曲线用它插值）。
# 选点理由：
#   * 两端要够远（0.01 / 0.99），否则极端位次的把握度会外插到负数；
#   * 中间要密（0.10/0.20/0.30/…），因为「稳档」区间的把握度变化最陡；
#   * 0.05 / 0.25 必在（它们就是两条档位边界）。
GRID_QUANTILES = (0.01, 0.05, 0.10, 0.20, 0.30, 0.40, 0.50,
                  0.60, 0.70, 0.80, 0.90, 0.95, 0.99)

# 缓存：{db_path|target_year|batch: (q_safe, q_steady, n_errors)}
_CACHE: dict[str, tuple[float, float, int]] = {}

# 校准工件缓存：{db_path|target_year|batch: TierCalibration}
_CALIB_CACHE: dict[str, "TierCalibration"] = {}


def _percentile(values: Sequence[float], q: float) -> float:
    """线性插值分位数。values 不用预先排序。"""
    if not values:
        return 1.0
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    pos = q * (len(s) - 1)
    lo = int(pos)
    hi = min(len(s) - 1, lo + 1)
    frac = pos - lo
    return float(s[lo] * (1 - frac) + s[hi] * frac)


def _db_path(con: sqlite3.Connection) -> str:
    try:
        row = con.execute("PRAGMA database_list").fetchone()
        return (row[2] if row else "") or "?"
    except sqlite3.Error:
        return "?"


def load_error_quantiles(con: sqlite3.Connection, target_year: int,
                         batch: str = "一段",
                         prior_years: Sequence[int] | None = None
                         ) -> tuple[float, float, int]:
    """算出目标年该用的档位边界系数 (q_safe, q_steady, 误差样本数)。

    误差样本来自**目标年之前**年份的滚动回测：
        对每个历史年 H，只用 H 之前的年份预测 H，与 H 的实际录取位次比。

    prior_years=None 时自动取「库里有数据的、比目标年早的所有年份」。
    """
    key = f"{_db_path(con)}|{target_year}|{batch}|{Q_SAFE}|{Q_STEADY}"
    hit = _CACHE.get(key)
    if hit is not None:
        return hit

    if prior_years is None:
        prior_years = _available_prior_years(con, target_year, batch)
    if not prior_years:
        # 没有历史可比 → 退回中性边界（= 不改变原有语义太多）
        _CACHE[key] = (1.0, 1.0, 0)
        return _CACHE[key]

    errors: list[float] = []
    for hy in prior_years:
        errors.extend(_errors_for_year(con, hy, batch, lines=None, idx=None))

    if len(errors) < MIN_ERROR_SAMPLES:
        _CACHE[key] = (1.0, 1.0, len(errors))
        return _CACHE[key]

    qs = _percentile(errors, Q_SAFE)
    qst = _percentile(errors, Q_STEADY)
    _CACHE[key] = (qs, qst, len(errors))
    return _CACHE[key]


def _available_prior_years(con: sqlite3.Connection, target_year: int,
                           batch: str) -> list[int]:
    """目标年之前、且**近 3 年内**的年份。

    为什么只取近 3 年：
        早期年份（2021/2022）的历史样本极少，预测误差天然大得多
        （只有 1 年历史时，预测就是那一年的位次，误差全靠难度漂移）。
        把它们算进误差分布，会把 p05/p25 整体拉低，边界变得过严。
        实测：含 2021–2025 全部年份时 q_safe=0.654 / q_steady=0.908；
        只取 2024+2025 时 q_safe=0.842 / q_steady=0.942（与诊断一致）。
    """
    rows = con.execute(
        "SELECT DISTINCT year FROM v_program_line "
        "WHERE year < ? AND year >= ? AND batch = ? ORDER BY year",
        (target_year, target_year - CALIB_HISTORY_YEARS, batch)).fetchall()
    return [int(r[0]) for r in rows]


def _errors_for_year(con: sqlite3.Connection, year: int, batch: str,
                     lines=None, idx=None) -> list[float]:
    """某历史年的预测误差 real/pred（只用该年之前的年份训练）。"""
    if lines is None:
        lines = load_control_lines(con)
    if idx is None:
        idx = load_score_rank_indexes(con)

    sql = """
        SELECT p.lineage_key, ar.year, ar.min_score, ar.min_rank
          FROM core_program p
          JOIN admit_record ar ON ar.program_id = p.program_id
         WHERE ar.batch = ? AND ar.min_rank IS NOT NULL AND ar.min_score IS NOT NULL
           AND ar.record_id NOT IN (SELECT record_id FROM v_admit_one_placeholder)
           AND ar.min_rank >= 1
         ORDER BY ar.year
    """
    hist: dict[str, dict[int, HistPoint]] = {}
    for lk, y, ms, mr in con.execute(sql, (batch,)):
        hist.setdefault(lk, {})[int(y)] = HistPoint(int(y), float(ms), float(mr))

    out: list[float] = []
    for lk, byyear in hist.items():
        actual = byyear.get(year)
        if actual is None or not actual.min_rank:
            continue
        # 只用该年**之前**的年份训练（不能偷看目标年）
        points = [p for y2, p in byyear.items() if y2 <= year]
        f = forecast_lineage(points, year, lines, idx, point="last")
        if f is None or f.hist_years == 0 or f.pred_rank <= 0:
            continue
        out.append(actual.min_rank / f.pred_rank)
    return out


def tier_bounds(pred_rank: float, q_safe: float, q_steady: float
                ) -> tuple[float, float]:
    """给定预测位次，返回档位边界的绝对位次 (lo, hi)。

    lo = 保/稳 分界（考生位次 < lo → 保）
    hi = 稳/冲 分界（考生位次 ≥ hi → 冲）
    """
    return pred_rank * q_safe, pred_rank * q_steady


def calibrated_tier(rank_c: float, pred_rank: float,
                    q_safe: float, q_steady: float) -> str:
    """校准口径下的档位判定。

    q_safe / q_steady 传 1.0 时等价于「考生位次 < 预测位次 → 保，
    等于 → 稳，更靠后 → 冲」，即退化为最朴素的判定。
    """
    lo, hi = tier_bounds(pred_rank, q_safe, q_steady)
    if rank_c < lo:
        return "保"
    if rank_c < hi:
        return "稳"
    return "冲"


def calibrated_band(pred_rank: float, q_safe: float, q_steady: float
                    ) -> tuple[float, float]:
    """给 `_prob_of` 用的带宽：把校准边界换算成它要的 (band_lo, band_hi)。

    `_prob_of` 的语义是「考生位次相对**波动带中点**的位置」：
        带下沿 → 0.73，带中点 → 0.50，带上沿 → 0.27
    （tools/test_prob_label.py 锁死了这三个锚点，改尺度就是改口径。）

    新口径下「稳」的区间是 [pred×q_safe, pred×q_steady)。要让把握度
    读数与新档位一致，把这条区间映射成 _prob_of 的等效带：
        lo = pred×q_safe（稳的下界）→ 该处把握度仍应是 0.73
        hi = 稳/冲分界 → 该处把握度应是 0.27
    但 _prob_of 的零点取 (lo+hi)/2，新口径的零点若用中点会偏。
    这里改为让 **q_steady×pred 对应 0.27**、**q_safe×pred 对应 0.73**，
    做法是给一个「对称展开」的等效带：
        mid = (q_safe + q_steady) / 2 × pred   （等效零点）
        half = (q_steady − q_safe) / 2 × pred
    这样 _prob_of(lo) ≈ 0.73、_prob_of(hi) ≈ 0.27，与旧口径的锚点语义一致，
    只是零点从「预测位次」换成了「校准区间的中心」。
    """
    q_safe = max(1e-6, min(1.0, q_safe))
    q_steady = max(q_safe + 1e-6, min(2.0, q_steady))
    mid = (q_safe + q_steady) / 2.0 * pred_rank
    half = (q_steady - q_safe) / 2.0 * pred_rank
    return mid - half, mid + half


def clear_cache() -> None:
    _CACHE.clear()
    _CALIB_CACHE.clear()


def describe(q_safe: float, q_steady: float, n_errors: int) -> str:
    """给界面/导出用的口径说明（不写「录取概率」）。"""
    return (f"档位边界按历史预测误差分布校准：保/稳分界 = 预测位次×{q_safe:.3f}，"
            f"稳/冲分界 = 预测位次×{q_steady:.3f}"
            f"（样本 {n_errors} 个，取自目标年之前的历史年份）。")


# --------------------------------------------------------------------------
# 校准工件
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class TierCalibration:
    """(目标年, 批次) 对应的一份档位校准结果。

    三样东西来自**同一份误差样本**，因此彼此自洽：
        q_safe / q_steady  两条档位边界系数
        grid               误差分布分位数网格 [(q, value), ...]
        admit_estimate()   把握度 = 生存函数 1 − F(rank_c / pred)
    """

    target_year: int
    batch: str
    q_safe: float
    q_steady: float
    n_errors: int
    grid: tuple[tuple[float, float], ...] = field(default_factory=tuple)
    source: str = "computed"          # computed | persisted

    # -- 档位边界 ---------------------------------------------------------
    def bounds(self, pred_rank: float) -> tuple[float, float]:
        """返回 (保/稳分界, 稳/冲分界) 的绝对位次。"""
        return pred_rank * self.q_safe, pred_rank * self.q_steady

    def tier(self, rank_c: float, pred_rank: float) -> str:
        lo, hi = self.bounds(pred_rank)
        if rank_c < lo:
            return "保"
        if rank_c < hi:
            return "稳"
        return "冲"

    # -- 把握度 ------------------------------------------------------------
    def cdf(self, x: float) -> float:
        """误差分布的累积分布 F(x)，用分位数网格反插值。"""
        g = self.grid
        if not g:
            return 0.5
        if x <= g[0][1]:
            return g[0][0]
        if x >= g[-1][1]:
            return g[-1][0]
        for i in range(len(g) - 1):
            q0, v0 = g[i]
            q1, v1 = g[i + 1]
            if v0 <= x <= v1:
                if v1 <= v0:            # 分位数有并列（同一批同值）
                    return q1
                return q0 + (q1 - q0) * (x - v0) / (v1 - v0)
        return g[-1][0]

    def admit_estimate(self, rank_c: float, pred_rank: float) -> float:
        """「这条投档线会不会落在我后面」的把握度估计 ∈ [0, 1]。

        推导：记误差 R = 真实投档位次 / 预测位次。被录取 ⟺ 真实投档位次 ≥
        考生位次 ⟺ R ≥ rank_c / pred。所以把握度 = P(R ≥ rank_c/pred)
        = 1 − F(rank_c/pred)。

        ★ 这不是「录取概率」：录取是 1:1 投档的**阈值判定**，位次够就录，
        不是随机抽签。这里估的是「目标年的线会落在哪里」这个**不确定性**，
        对外一律叫「相对把握度」。
        """
        if pred_rank <= 0:
            return 0.0
        return max(0.0, min(1.0, 1.0 - self.cdf(rank_c / pred_rank)))

    # -- 序列化 ------------------------------------------------------------
    def to_json(self) -> str:
        return json.dumps({"grid": [[q, v] for q, v in self.grid]},
                          ensure_ascii=False)

    @staticmethod
    def from_json(text: str) -> tuple[tuple[float, float], ...]:
        try:
            raw = json.loads(text)
            return tuple((float(q), float(v)) for q, v in raw.get("grid", []))
        except (ValueError, TypeError, AttributeError):
            return ()

    def describe(self) -> str:
        return (f"档位边界按历史预测误差分布校准：保/稳分界 = 预测位次×{self.q_safe:.3f}，"
                f"稳/冲分界 = 预测位次×{self.q_steady:.3f}"
                f"（误差样本 {self.n_errors} 个，取自 {self.target_year} 之前的历史年份）。"
                f"相对把握度 = 误差分布生存函数 P(真实投档位次 ≥ 考生位次)。")


def _collect_errors(con: sqlite3.Connection, prior_years: Sequence[int],
                    batch: str) -> list[float]:
    """把各历史年的滚动回测误差汇总成一个列表。"""
    errors: list[float] = []
    for hy in prior_years:
        errors.extend(_errors_for_year(con, hy, batch, lines=None, idx=None))
    return errors


def build_calibration(con: sqlite3.Connection, target_year: int,
                      batch: str = "一段",
                      prior_years: Sequence[int] | None = None) -> TierCalibration:
    """从库里现算一份校准工件（不落库）。"""
    if prior_years is None:
        prior_years = _available_prior_years(con, target_year, batch)
    errors = _collect_errors(con, prior_years, batch) if prior_years else []

    if len(errors) < MIN_ERROR_SAMPLES:
        # 样本不足 → 退回中性边界（q=1.0：考生位次 < 预测位次 即保）
        return TierCalibration(target_year=target_year, batch=batch,
                               q_safe=1.0, q_steady=1.0, n_errors=len(errors),
                               grid=(), source="computed")

    q_safe = _percentile(errors, Q_SAFE)
    q_steady = _percentile(errors, Q_STEADY)
    grid = tuple((q, _percentile(errors, q)) for q in GRID_QUANTILES)
    return TierCalibration(target_year=target_year, batch=batch,
                           q_safe=q_safe, q_steady=q_steady,
                           n_errors=len(errors), grid=grid, source="computed")


def ensure_table(con: sqlite3.Connection) -> None:
    """确保 vol_tier_calibration 表存在。

    ★ DDL 只能从真源 data/schema.sql 取（etl/subject_req._extract_ddl），
      本模块绝不自带副本 —— 副本漂移会把错误主键固化成新库（BB94 守的就是这条）。
    """
    try:
        from .schema_guard import schema_text
        from .subject_req import _extract_ddl
    except ImportError:
        from schema_guard import schema_text
        from subject_req import _extract_ddl
    con.executescript(_extract_ddl(schema_text(), "vol_tier_calibration"))
    con.commit()


def save_calibration(con: sqlite3.Connection, cal: TierCalibration) -> None:
    """把校准工件落库（供生产运行时零成本读取）。"""
    ensure_table(con)
    con.execute(
        """INSERT INTO vol_tier_calibration
               (target_year, batch, q_safe, q_steady, n_errors, error_grid, computed_at)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(target_year, batch) DO UPDATE SET
               q_safe=excluded.q_safe, q_steady=excluded.q_steady,
               n_errors=excluded.n_errors, error_grid=excluded.error_grid,
               computed_at=excluded.computed_at""",
        (cal.target_year, cal.batch, cal.q_safe, cal.q_steady, cal.n_errors,
         cal.to_json(), datetime.now().isoformat(timespec="seconds")))
    con.commit()


def load_calibration(con: sqlite3.Connection, target_year: int,
                     batch: str = "一段") -> TierCalibration:
    """读一份校准工件。

    优先读落库的（生产零成本）；没有就现算并缓存（首次约 3 秒）。
    """
    key = f"{_db_path(con)}|{target_year}|{batch}"
    hit = _CALIB_CACHE.get(key)
    if hit is not None:
        return hit

    try:
        row = con.execute(
            "SELECT q_safe, q_steady, n_errors, error_grid FROM vol_tier_calibration "
            "WHERE target_year=? AND batch=?", (target_year, batch)).fetchone()
    except sqlite3.Error:
        row = None
    if row is not None:
        cal = TierCalibration(target_year=target_year, batch=batch,
                              q_safe=float(row[0]), q_steady=float(row[1]),
                              n_errors=int(row[2]),
                              grid=TierCalibration.from_json(row[3]),
                              source="persisted")
        _CALIB_CACHE[key] = cal
        return cal

    cal = build_calibration(con, target_year, batch)
    _CALIB_CACHE[key] = cal
    return cal


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="计算/落库档位校准工件（vol_tier_calibration）")
    ap.add_argument("--db", default="data/gaokao.db")
    ap.add_argument("--year", type=int, default=2026)
    ap.add_argument("--batch", default="一段", choices=["一段", "二段"])
    ap.add_argument("--both", action="store_true")
    ap.add_argument("--apply", action="store_true", help="写入 vol_tier_calibration")
    a = ap.parse_args(argv)

    con = sqlite3.connect(a.db)
    batches = ["一段", "二段"] if a.both else [a.batch]
    for b in batches:
        cal = build_calibration(con, a.year, b)
        print(f"{a.year} {b}：q_safe={cal.q_safe:.4f} q_steady={cal.q_steady:.4f} "
              f"n={cal.n_errors}")
        for q, v in cal.grid:
            print(f"    p{int(q * 100):02d} = {v:.4f}")
        if a.apply:
            save_calibration(con, cal)
            print("    已落库 vol_tier_calibration")
    return 0


if __name__ == "__main__":
    sys.exit(main())
