"""志愿填报引擎 · 核心算法库（普通类专业平行志愿，80 槽位）。

浙江规则要点（不可违背，写在这里是为了防止以后被当成提前批那套混用）：
  * 1 校 1 专业 = 1 个招生单元 = 1 个志愿，合计 80 个志愿槽位。
  * 1:1 投档 —— 不存在「投进去又被分数刷掉」的分数性退档。
    退档来自招生章程的硬条件：体检、单科成绩、外语语种、英语口试、
    学考等级、综合素质评价等不符合高校要求；一旦退档，本段机会用完，
    不能补投到后续志愿。浙江普通类「不存在专业服从调剂」（省考试院问答），
    所以专业的真实风险不在投档线，在招生章程。
  * 分一段 / 二段分段投档，两段各自独立的 80 个志愿。
  * 提前批是传统志愿（5 院校 × 6 专业、第一志愿 120% 投档），
    投档规则完全不同，本模块的算法一条都不能套用。

本库只做三件事：
  1. 位次归一：把不同年份的投档线换算到同一年的位次口径。
  2. 位次预测：用历史投档线预测目标年份该专业的录取位次。
  3. 冲稳保分档 + 相对把握度估计。
     （注意：`admit_prob()` 给的是「考生位次相对历年投档线的平滑位置」，
      未做概率校准，不是频率意义上的录取概率 —— 见踩坑 #81。）

分档方向（容易搞反，先钉死）：
  位次小 = 排名靠前。某专业某年投档位次 R，表示「R 名及以后被录取」。
    考生位次 r < R  → 考生比投档线更靠前，当年能录取 → 这是【保】
    考生位次 r ≈ R  → 临界 → 【稳】
    考生位次 r > R  → 考生比投档线更靠后，当年录不上 → 这是【冲】
  所以【冲】= 报比现在更挑剔的专业；【保】= 报更稳妥的专业。
"""
from __future__ import annotations

import bisect
import statistics
import math
import sqlite3
from dataclasses import dataclass, field
from typing import Iterable, Sequence

# 一分一段的 7 门选考科目位序，与 ref_subject.subject_id 对齐
SUBJECT_BIT = {
    "物理": 0, "化学": 1, "生物": 2, "思想政治": 3, "历史": 4, "地理": 5, "技术": 6,
}
SUBJECT_NAMES = ["物理", "化学", "生物", "思想政治", "历史", "地理", "技术"]

# 俗称 → 标准科目名。
#
# 为什么必须有这张表（2026-12-07 发现的真实缺陷）：
#   `subject_mask_to_bits` 对不在 SUBJECT_BIT 里的名字**静默跳过**，不报错。
#   于是 "政治" 被丢掉 → 「历史,政治,地理」算出 mask=48，
#   而合法的「思想政治,历史,地理」是 mask=56。
#   48 在 ref_subject_combo 的 35 个组合里**不存在** →
#   `_combo_index_of_mask` 返回 None → `subject_ok` 对每一个有选考要求的单元
#   都判 REQ_UNKNOWN（「无法判定」）。
#
#   实测后果（位次 20000，一段）：
#     输入「历史,政治,地理」→ 保留 8,544 / 判 REQ_UNKNOWN 7,847
#     输入「思想政治,历史,地理」→ 保留 8,869 / 判 SUBJECT_MISS 7,521
#   也就是说，用俗称输入的考生，看到的是「大量专业无法判定」而不是
#   「这些专业你的选科不匹配」——这是把「明确不符」谎报成「信息缺失」，
#   而且方向是**误伤**（既可能误放也可能误杀，取决于 mask 落在哪一侧）。
#
#   这是踩坑 #26 的同类变体：**静默跳过导致掩码错误**，不报错、不崩，
#   只是大量专业被归到一个听起来很合理的原因码下。
SUBJECT_ALIASES = {
    "政治": "思想政治",
    "思政": "思想政治",
    "技术": "技术",
    "信息技术": "技术",
    "通用技术": "技术",
}


# --------------------------------------------------------------------------
# 一分一段索引：分数 <-> 位次
# --------------------------------------------------------------------------
class ScoreRankIndex:
    """某年一分一段表。cumulative(S) = 分数 >= S 的考生人数，即 S 分考生的位次。

    表内是 1 分一档的完整序列（已核对 2021-2026 每年覆盖 [最低分, 最高分] 全整数），
    所以区间内查表是精确的；区间外做线性插值/截断。
    """

    def __init__(self, year: int, rows: Iterable[tuple[int, int]]):
        self.year = year
        cum = {int(s): int(c) for s, c in rows if c is not None}
        if not cum:
            raise ValueError(f"{year} 年一分一段为空")
        self._cum = cum
        self._scores = sorted(cum)              # 升序
        self._cums = [cum[s] for s in self._scores]

    @property
    def max_rank(self) -> int:
        """该年最低分对应的累计人数 = 该年一分一段覆盖到的最大位次。

        注意这是「表内最大位次」，不等于全省考生总数（表通常只统计到
        一段/二段线以上），但足以作为带宽上限 —— 超过它的预测位次
        在现实中没有对应的考生。
        """
        return int(self._cums[0]) if self._scores else 0

    # -- 分数 -> 位次 ---------------------------------------------------
    def rank_of_score(self, score: float) -> float:
        """给定分数返回位次（越小越靠前）。区间内线性插值。"""
        ss = self._scores
        if score <= ss[0]:
            return float(self._cums[0])
        if score >= ss[-1]:
            return float(self._cums[-1])
        i = bisect.bisect_left(ss, score)
        if ss[i] == score:
            return float(self._cums[i])
        s0, s1 = ss[i - 1], ss[i]
        c0, c1 = self._cums[i - 1], self._cums[i]
        w = (score - s0) / (s1 - s0)
        return c0 + (c1 - c0) * w

    # -- 位次 -> 分数 ---------------------------------------------------
    def score_of_rank(self, rank: float) -> float:
        """给定位次返回分数（用于校验插值与反查一致）。"""
        cs = self._cums                            # 升序分数对应递减累计
        ss = self._scores
        if rank >= cs[0]:
            return float(ss[0])
        if rank <= cs[-1]:
            return float(ss[-1])
        # cumulative 随分数递减，用负数二分
        neg = [-c for c in cs]
        i = bisect.bisect_right(neg, -rank)
        i = min(max(i, 1), len(ss) - 1)
        s0, s1 = ss[i - 1], ss[i]
        c0, c1 = cs[i - 1], cs[i]
        if c0 == c1:
            return float(s1)
        w = (c0 - rank) / (c0 - c1)
        return s0 + (s1 - s0) * w

    @property
    def score_range(self) -> tuple[int, int]:
        return self._scores[0], self._scores[-1]


# --------------------------------------------------------------------------
# 基础数据加载
# --------------------------------------------------------------------------
def load_control_lines(con: sqlite3.Connection) -> dict[int, dict[str, int]]:
    """{年份: {线名: 分数}}，用于跨年难度归一。"""
    out: dict[int, dict[str, int]] = {}
    for y, name, score in con.execute(
        "SELECT year,line_name,score FROM admit_control_line WHERE score IS NOT NULL"
    ):
        out.setdefault(int(y), {})[name] = int(score)
    return out


def load_score_rank_indexes(con: sqlite3.Connection) -> dict[int, ScoreRankIndex]:
    """加载各年一分一段（category='普通类'）。

    注意：表里还有 category='普通类二段线上未录取' 的另一张分布，
    是二段线以下考生的去向统计，不是普通类一分一段，混进来会算错位次。
    """
    out: dict[int, list[tuple[int, int]]] = {}
    for year, score, cum in con.execute(
        "SELECT year,score,cumulative FROM admit_score_rank "
        "WHERE category='普通类' AND cumulative IS NOT NULL ORDER BY year,score"
    ):
        out.setdefault(int(year), []).append((int(score), int(cum)))
    return {y: ScoreRankIndex(y, rows) for y, rows in out.items()}


# --------------------------------------------------------------------------
# 历史投档线
# --------------------------------------------------------------------------
@dataclass
class HistPoint:
    year: int
    min_score: float
    min_rank: float
    plan_count: int | None = None
    admit_count: int | None = None


@dataclass
class Forecast:
    """某个血缘（学校 × 专业）在目标年的预测结果。

    pred_rank 是点估计；band_lo / band_hi 是「该专业今年可能的录取位次区间」。
    区间不是拍脑袋来的：用该专业历史年际位次波动的实测分位数构造。

    ★ q_safe / q_steady 是**档位边界系数**（2026-12-23 起）
      band_lo/band_hi 是「预测区间」（真实线可能落在哪），
      q_safe/q_steady 定义的才是「录取信心区间」（我能不能录）：
          保：rank_c <  pred × q_safe
          稳：pred × q_safe ≤ rank_c < pred × q_steady
          冲：rank_c ≥ pred × q_steady
      两者不是一回事（详见 etl/tier_calibration.py 的模块说明）。
      q_safe=0 表示该 Forecast 没有校准信息 → tier_of 退回 band 口径。
    """
    lineage_key: str
    target_year: int
    pred_rank: float                 # 点估计（最近一年调整后位次）
    band_lo: float                   # 可能录取位次区间下界（最挑剔口径）
    band_hi: float                   # 可能录取位次区间上界（最宽松口径）
    adj_ranks: list[tuple[int, float]] = field(default_factory=list)  # (历史年, 调整后位次)
    hist_years: int = 0
    volatility: float = 0.0          # 该专业历史年际位次相对波动中位数
    volatility_source: str = "global"   # self | global
    method: str = ""
    q_safe: float = 0.0              # 档位边界系数：保/稳分界（0 = 未校准）
    q_steady: float = 0.0            # 档位边界系数：稳/冲分界（0 = 未校准）

    @property
    def spread(self) -> float:
        return self.band_hi - self.band_lo

    @property
    def tier_lo(self) -> float:
        """保/稳分界的绝对位次。"""
        return self.pred_rank * self.q_safe if self.q_safe > 0 else self.band_lo

    @property
    def tier_hi(self) -> float:
        """稳/冲分界的绝对位次。"""
        return self.pred_rank * self.q_steady if self.q_steady > 0 else self.band_hi


def _weighted_percentile(pairs: Sequence[tuple[float, float]], q: float) -> float:
    """pairs = [(值, 权重)]，返回加权分位数。"""
    if not pairs:
        raise ValueError("空集合")
    s = sorted(pairs)
    total = sum(w for _, w in s)
    target = q * total
    acc = 0.0
    for v, w in s:
        acc += w
        if acc >= target:
            return v
    return s[-1][0]


def _weighted_median(pairs: Sequence[tuple[float, float]]) -> float:
    return _weighted_percentile(pairs, 0.5)


def _sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    e = math.exp(x)
    return e / (1.0 + e)


DEFAULT_WEIGHTS = (0.40, 0.30, 0.20, 0.10)   # 近 4 年，由近及远

# 全库实测（2024→2025 一段投档位次年际相对变化，n=15,694）：
#   中位 -0.85%，绝对值中位 4.31%，P10 = -8.4%，P90 = +13.3%
# 变化是**不对称**的：变挑剔的幅度收得比变宽松紧，所以区间上下界不同比。
GLOBAL_DELTA = 0.0431          # 绝对变化中位
DOWN_RATIO = 0.084 / 0.0431    # 下行（变挑剔）倍率 ≈ 1.95
UP_RATIO = 0.133 / 0.0431      # 上行（变宽松）倍率 ≈ 3.09

# 波动下限：原为 0.010，2026-12-07 按实测尾部风险上调至 0.060。
# 依据（tools/pool_acceptance.py 三年 34,156 个 (lineage, 目标年) 样本，按历史年数分组）：
#   hist_years=1 下行 P05 -15.2% / P10 -10.7%
#   hist_years=2 下行 P05 -14.6% / P10 -10.4%
#   hist_years=4 下行 P05 -14.1% / P10  -9.7%
#   hist_years=5 下行 P05 -11.6% / P10  -9.1%
# 即「变得比预测更挑剔」的尾部风险大致是常数，不随历史年数缩小。
# 而 0.010 * DOWN_RATIO(1.95) = 1.95% 下行带宽，比 P05 的 12–16% 小一个数量级，
# 导致 2024 年 13 万位次考生的「保档」真实录取率掉到 93.5%。
# 取 0.060：0.060 * 1.95 = 11.7%，恰好覆盖最紧的 P05（11.6%）。
# 注意不能直接拿 0.12 当 vol，否则上限也会被抬到 0.12*3.09=37%，保档会被压得太窄。
DELTA_FLOOR = 0.060
DELTA_CAP = 0.300              # 波动再大也不超过 ±30%（防止个别异常专业撑爆区间）


def adjust_rank_to_target(
    hist: HistPoint,
    target_year: int,
    lines: dict[int, dict[str, int]],
    idx: dict[int, ScoreRankIndex],
    line_name: str = "一段线",
) -> float:
    """把某年投档线换算成目标年口径的位次。

    做法：**位次 → 小数分数 → 加段线漂移 → 目标年查位次**。
    一段线的年度漂移近似反映当年整体难度漂移，是行业标准做法。

    为什么用「位次还原成小数分数」而不是直接用 min_score
    --------------------------------------------------
    min_rank 是**末位录取生的精确位次**（已核对：2025 一段 101 个分数档的
    末位录取生位次 100% 落在官方区间 [cum(S+1)+1, cum(S)] 内），
    信息量远高于 min_score —— 一分一段表每分对应 800~900 人，
    min_score 只能把位次定位到「这一档」，min_rank 能定位到「这一档里的
    具体某个人」。

    旧口径直接用 `hist.min_score + (lt - lh)` 去查表，查表结果恒等于
    cum(S)，**与专业本身无关** —— 于是同分的专业全部塌缩成同一个位次。
    实测 2026 一段 18,813 个 lineage 里 99.6% 落在塌缩组内，
    最大一组 138 个 lineage 共用 pred_rank；2025 一段 490 分这一档
    就有 1,390 个专业挤在一起。

    改用 `score_of_rank(hist.min_rank)` 拿到**小数分数**后再平移，
    等于保留了该专业末位录取生在本分数档内的相对位置，
    区分度得以跨年保留。

    A/B 实测（tools/forecast_ab.py，滚动回测 2024/2025/2026）：
      | 指标              | 旧口径 | 新口径 |
      |-------------------|--------|--------|
      | 判别准确率 2026   | 96.1%  | 96.2%  |
      | 判别准确率 2025   | 97.2%  | 97.3%  |
      | MAE 2026          | 7,475  | 7,414  |
      | 预测位次取值数    | 275    | 14,102 |
      | 塌缩占比          | 99.6%  | 0.0%   |
    准确率没有下降（略升），区分度从 275 个取值恢复到 14,102 个。

    若任一缺失（该年没有段线、或目标年没有一分一段表），退化为直接用原位次。
    """
    li = idx.get(target_year)
    if li is None:
        return hist.min_rank
    lh = lines.get(hist.year, {}).get(line_name)
    lt = lines.get(target_year, {}).get(line_name)
    if lh is None or lt is None:
        return hist.min_rank

    hi_idx = idx.get(hist.year)

    # 表顶截断区保护（2026-12-23 修）：一分一段表顶部只统计到「XX 分及以上
    # 共 N 人」（如 2022 年 687 分累计 301 人），前 N 名的具体分数分布没有
    # 单列，score_of_rank 会把它们全部压成同一个表顶分数 687，丢失顶端区分度。
    # 当目标年段线**下降**（如 2022→2023 497→488，lt-lh=-9）时，
    # 687-9=678 不超 2023 表顶 697，因而绕过下面的溢出保护，落进表内
    # 678 分 = 2650 位 —— 全省前 300 名的 15 个专业全部塌缩成 2650，
    # 与真实位次（1/2/13/69/…/306）相差数十至数千倍。
    # 顶端位次的年际变化本身极小（实测 1→2、13→14、69→67、306→201），
    # 直接用原位次远优于任何按分数外推，与下方溢出保护同理。
    if hi_idx is not None and hist.min_rank <= hi_idx._cums[-1]:
        return float(hist.min_rank)

    # 历史年：精确位次 → 小数分数（保留分数档内的相对位置）
    base_score = (hi_idx.score_of_rank(hist.min_rank)
                   if hi_idx is not None else hist.min_score)
    adj_score = base_score + (lt - lh)

    # 顶端溢出保护：一段线差 4 分在 490 分附近是几万人，在 700 分附近
    # 却是「超过全省最高分」—— 一分一段表顶部稀疏，一两分就跨几十个位次。
    # 若直接取表顶，北大人大所有专业的预测位次会全部塌缩成同一个「第 1 名」
    # （实测 3 个不同专业都是 392），彻底失去区分度。
    # 处理办法：溢出时**不做分数换算，直接用原位次**。
    # 理由：能溢出表顶的都是全省前 400 名的专业，位次的年际变化本身很小
    # （实测北大元培 3→5→15，人大 PPE 418→484→633），
    # 而任何按分数外推的做法都会把区分度抹平，比不换算更糟。
    hi = li._scores[-1]
    if adj_score > hi:
        return float(hist.min_rank)
    return li.rank_of_score(adj_score)


def _max_rank_of_year(
    lines: dict[int, dict[str, int]],
    idx: dict[int, "ScoreRankIndex"],
    target_year: int,
) -> int | None:
    """目标年一分一段覆盖到的最大位次（= 该年最低分对应的累计人数）。

    用作预测带宽的物理上限。取不到就返回 None，调用方跳过夹紧
    （宁可不用上限，也不要瞎猜一个数把带宽压坏）。
    """
    i = idx.get(target_year)
    return i.max_rank if i is not None and i.max_rank > 0 else None


def volatility_of(adj_ranks: Sequence[float]) -> float | None:
    """年际相对波动中位数：|r_i - r_{i-1}| / r_{i-1}。"""
    s = sorted(adj_ranks)
    ch = []
    for a, b in zip(s, s[1:]):
        if a > 0:
            ch.append(abs(b - a) / a)
    if not ch:
        return None
    return statistics.median(ch)


def forecast_lineage(
    points: Sequence[HistPoint],
    target_year: int,
    lines: dict[int, dict[str, int]],
    idx: dict[int, ScoreRankIndex],
    weights: Sequence[float] = DEFAULT_WEIGHTS,
    point: str = "last",
    kappa: float = 1.0,
    line_name: str = "一段线",
) -> Forecast | None:
    """用历史投档线预测目标年的录取位次。

    points 必须含全部历史年份。
    point='last'  : 点估计取最近一年的调整后位次。
                    回测实测（2024/2025/2026 三个目标年）该口径明显优于
                    多年加权：判别准确率 94.9% / 97.2% / 96.1%，
                    而等权多年只有 94.9% / 96.2% / 94.8%。
                    原因是位次预测的误差主要来自「难度漂移修正」本身，
                    越久远的年份修正误差越大，加进来只会稀释信号。
    point='wmed' : 保留加权中位口径（供对比与敏感性分析）。

    line_name 必须与 points 的批次一致（一段 → 一段线，二段 → 二段线）。
    段线漂移是「当年整体难度」的代理量，二段单元用一段线的漂移修正是错的：
    2023→2026 一段线 488→494（+6），二段线 274→266（−8），方向相反。
    """
    pts = sorted(points, key=lambda p: p.year, reverse=True)
    # 只用目标年之前的数据（回测时不能偷看目标年）
    usable = [p for p in pts if p.year < target_year]
    if not usable:
        return None

    adj: list[tuple[int, float]] = []
    for p in usable:
        r = adjust_rank_to_target(p, target_year, lines, idx, line_name=line_name)
        adj.append((p.year, r))
    vals = [r for _y, r in adj]

    if point == "last":
        pred = vals[0]
    else:
        pairs = [(r, w) for (_y, r), w in zip(adj, list(weights) + [weights[-1]] * len(adj))]
        pred = _weighted_median(pairs)

    # 波动：用**同一目标年口径**下的历史年际变化衡量
    vol = volatility_of(vals)
    if vol is None:
        vol, vsrc = GLOBAL_DELTA, "global"
    else:
        vol, vsrc = vol, "self"
    vol = min(max(vol, DELTA_FLOOR), DELTA_CAP)
    k = kappa
    band_lo = pred * (1.0 - DOWN_RATIO * vol * k)
    band_hi = pred * (1.0 + UP_RATIO * vol * k)

    # 位次上限硬约束：浙江普通类考生总量约 29–30 万，位次不可能超过这个数。
    # 若不夹紧，位次 28 万的专业在 vol=0.30 时会算出 band_hi=54 万，
    # 即在物理上宣称「预计录取到第 54 万名」—— 一个不存在的考生。
    # 这会同时污染 admit_prob（概率被拉高）与 tier_of（冲档被误判成稳/保）。
    max_rank = _max_rank_of_year(lines, idx, target_year)
    if max_rank:
        band_hi = min(band_hi, float(max_rank))
        band_lo = min(band_lo, float(max_rank))

    return Forecast(
        lineage_key="",
        target_year=target_year,
        pred_rank=pred,
        band_lo=band_lo,
        band_hi=band_hi,
        adj_ranks=adj,
        hist_years=len(adj),
        volatility=vol,
        volatility_source=vsrc,
        method=f"last_adj_rank+vol_band(k={k})" if point == "last" else "wmed_adj_rank",
    )


def admit_prob(
    rank_c: float,
    f: Forecast,
    alpha: float = 0.08,
    weights: Sequence[float] = DEFAULT_WEIGHTS,
) -> float:
    """考生位次 rank_c 被该专业录取的估计概率。

    对每个历史年：考生位次比当年投档位次更靠前 -> sigmoid 给一个平滑的似然，
    再按年份权重加权平均。alpha 是「离投档线多远算稳」的相对尺度（8%）。
    """
    if not f.adj_ranks:
        return 0.0
    tot = 0.0
    wsum = 0.0
    for i, (_, r) in enumerate(f.adj_ranks):
        w = weights[i] if i < len(weights) else weights[-1]
        if r <= 0:
            continue
        tot += w * _sigmoid((r - rank_c) / (alpha * r))
        wsum += w
    return tot / wsum if wsum else 0.0


def tier_of(rank_c: float, f: Forecast) -> str:
    """冲 / 稳 / 保 三档。

    ★ 口径（2026-12-23 修正）
    --------------------------
    档位边界**不再**取波动带（band_lo/band_hi），改取**校准边界**
    （q_safe / q_steady，见 etl/tier_calibration.py）：

        r <  pred × q_safe   -> 保   （历史误差分布里比这更严的只有 5%）
        … ≤ r < pred × q_steady -> 稳 （比这更严的有 25%）
        r ≥ pred × q_steady  -> 冲

    为什么不能直接用波动带：波动带回答的是「真实投档线可能落在哪」，
    考生需要的是「我能不能录」。两者混用的后果实测是稳档兑现率只有
    51.4%（说「稳」却只有一半录得上）；换成校准边界后升到 91.4%。

    未校准（q_safe=0）的 Forecast 退回旧的 band 口径，保证老数据可用。
    """
    lo, hi = f.tier_lo, f.tier_hi
    if rank_c < lo:
        return "保"
    if rank_c < hi:
        return "稳"
    return "冲"


# --------------------------------------------------------------------------
# 选考科目
# --------------------------------------------------------------------------
def combo_index_of(mask7: int, combos: dict[int, int]) -> int | None:
    """mask7（7 位选科掩码）-> combo_index。combos: {mask7: combo_index}。"""
    return combos.get(mask7)


def normalize_subject(s: str) -> str | None:
    """把考生/表单输入的科目名归一到标准科目名；不认识返回 None。

    `strip()` 是必须的：前端带空格、Excel 复制粘贴都常见，
    " 政治" 与 "政治" 必须是同一门课。
    """
    t = (s or "").strip()
    if t in SUBJECT_BIT:
        return t
    return SUBJECT_ALIASES.get(t)


def subject_mask_to_bits(subjects: Sequence[str]) -> int:
    """3 门（或更多）选考科目 → 7 位掩码。

    **未知科目名必须抛错，不能静默跳过。**
    早先的实现是 `if s in SUBJECT_BIT: m |= ...`，不认识的直接丢掉：
    输入「历史,政治,地理」得到 mask=48（丢了政治），
    而合法组合是 56 → combo_index 查不到 → 全部判 REQ_UNKNOWN。
    一个 `try/except` 都不用写的「宽容」写法，换来了 7,847 个专业
    被归类到错误的原因码下，而且系统看起来一切正常（踩坑 #26 同类）。
    """
    m = 0
    unknown: list[str] = []
    for s in subjects:
        name = normalize_subject(s)
        if name is None:
            unknown.append(str(s))
            continue
        m |= 1 << SUBJECT_BIT[name]
    if unknown:
        raise ValueError(
            f"未知选考科目：{unknown}；合法取值为 {SUBJECT_NAMES}"
            "（俗称「政治」会自动归一到「思想政治」）")
    return m


def subject_mask_of(subjects: Sequence[str]) -> int | None:
    """宽松版：无法归一化时返回 None，供「只做展示、不做判定」的路径使用。"""
    try:
        return subject_mask_to_bits(subjects)
    except ValueError:
        return None
