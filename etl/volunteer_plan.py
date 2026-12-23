"""志愿填报引擎 · 80 槽位编排（G-23 #59）。

浙江普通类平行志愿的规则决定了编排的本质：
  * 系统按考生填报的**顺序**逐个检索，第一个够线的就投档，
    而且 1:1 投档即录取，后面所有志愿直接作废。
  * 所以顺序 = 偏好优先级。排在前面的必须是「更想去」的，
    而不只是「更难的」。

三个反直觉点（都是写代码时最容易搞错的）：

1) **不能按概率升序排。**
   把所有保底放前面会立刻被第 1 志愿录取，等于放弃后面所有更好目标。
   正确顺序是「梦想 → 现实 → 保底」，即按预测位次从高到低
   （位次小 = 更难 = 更想去的通常也更难）。

2) **同校多专业会刷屏。**
   浙江是 1 校 1 专业 = 1 志愿，同一所学校常有 20+ 个专业都够线。
   不限流的话，80 个槽位可能只覆盖 4 所学校，家长看到的就是
   「一堆差不多的专业」，方案没有信息量。
   必须做**院校分散**：同一院校在同一档位内限制槽位数。

3) **保底必须真的保得住。**
   最后一个志愿是安全网。如果它是「预测位次 8 万、考生 3.2 万」，
   那确实保得住；但如果它命中体检受限或单科门槛，1:1 投档下会直接退档，
   安全网就漏了。所以末位必须优先选**零风险标记**的单元。

槽位分配采用「配额 + 兜底」：
  冲 20% / 稳 40% / 保 40%，稳定后若不足 80 则从保档补足，
  因为保档永远是最充裕的（实测 32,000 位次时保档有 9,811 个）。
"""
from __future__ import annotations

import json
import os
import math
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Sequence

try:
    from .volunteer_engine import Forecast, admit_prob, tier_of
    from .volunteer_pool import (Candidate, PoolResult, Profile, _combo_index_of_mask,
                                 _physical_profile_id, _to_float, attach_forecasts, build_pool,
                                 school_matches)
except ImportError:
    from volunteer_engine import Forecast, admit_prob, tier_of
    from volunteer_pool import (Candidate, PoolResult, Profile, _combo_index_of_mask,
                                _physical_profile_id, _to_float, attach_forecasts, build_pool,
                                school_matches)

# 默认档位配额（合计 80）。
# 2026-12-22 由 16/32/32 调为 8/34/38：10 名考生模拟回测（tools/_sim/profiles10.py，
# 用 2026 实际投档线当「真实结果」）显示 16 个冲档里大量是 pred/rank 只有 0.1–0.2
# 的「够不着」单元（命中率 3.7%），而稳档是唯一真正产生录取结果的档；把冲档从 16
# 压到 8、稳档加到 34、保档加到 38 后，前 16 个志愿里能录的数量从 22/142 升到 30/142。
DEFAULT_QUOTA = {"冲": 8, "稳": 34, "保": 38}

# 同一院校在同一档位内最多占几个槽位
MAX_PER_SCHOOL = {"冲": 2, "稳": 3, "保": 2}

# 保底下沿相对考生位次的上限倍数。
# 3.5 倍意味着一段 3.2 万位次的考生最远看到 11.2 万位次 ——
# 已经是「闭眼都能上」的程度，再往下铺只是浪费槽位。
MAX_SAFE_RATIO = 3.5
# 冲档「够得着」系数：预测位次不得小于考生位次 / CHASE_FLOOR。
# 12 的含义是「冲档最多搏 12 倍差距的专业」。实测位次 2 万 → 下界 1,667，
# 把 pred 5–520 的北大清华挡在冲档外，同时保留 pred 1,800–10,600 的真冲档。
CHASE_FLOOR = 12.0

# 命中这些风险标记的单元不得放在最后 N 个槽位（安全网不能有洞）。
#   PHYSICAL_LIMIT / SINGLE_SUBJECT_MARGIN —— 1:2 投档后会真退档
#   CHARTER_MISSING —— 章程未采集，等于不知道有没有单科门槛
# 注意 SMALL_PLAN 不算硬风险：计划 2 人不会导致退档，只会让投档线波动，
# 但它仍不该出现在第 80 位 —— 所以另外做「末位零风险」偏好。
HARD_RISK = {"PHYSICAL_LIMIT", "SINGLE_SUBJECT_MARGIN", "CHARTER_MISSING"}

# 偏好替换允许的概率让步（百分点）。偏好只能在「把握度相差不超过 3 个点」
# 的范围内换专业 —— 这是偏好唯一被允许付出的代价。
# 为什么不用「位次窗口」：实测 1% 位次窗口会因为 _spread_by_rank 的等距抽样
# 被放大成 38 个槽位变动、概率最大下降 16.3 个百分点，只换来 1 个偏好槽位。
# 顺序扰动在等距抽样里会连锁，代价完全失控；定点替换的代价则是可计算的。
PREF_PROB_DELTA = 0.03


def _pref_score(profile: Profile, c: Candidate) -> int:
    """偏好命中分：院校命中 +1，专业命中 +1，两者都中记 2。"""
    s = 0
    if profile.prefer_schools and school_matches(c.school_name, profile.prefer_schools):
        s += 1
    if profile.prefer_majors and any(
            p and p in (c.enroll_name or "") for p in profile.prefer_majors):
        s += 1
    return s


def _prob_of_cand(profile: Profile, c: Candidate, cal=None) -> float | None:
    f = _to_forecast(c)
    if f is None or not profile.rank_c:
        return None
    return _prob_of(profile.rank_c, f, cal)


def _apply_preference(chosen: dict[str, list[Candidate]],
                      groups: dict[str, list[Candidate]],
                      profile: Profile,
                      quota: dict[str, int],
                      cal=None) -> dict[str, int]:
    """把同档内未选中的「偏好单元」换进已选槽位，代价上限 PREF_PROB_DELTA。

    规则（每一条都是为了不让偏好偷偷削弱保底）：
      1. **只在同档内换**。保档的偏好单元只能顶掉保档的槽位，
         绝不会用冲档去换 —— 档位由 tier_of 决定，偏好无权改变。
      2. **只能换成把握度更高的**（`prob_new >= prob_old` 优先），
         实在没有才接受最多低 PREF_PROB_DELTA 的；低于这个就放弃，
         宁可不满足偏好，也不拿安全性做交换。
      3. **尊重院校分散上限**，替换后单校槽位数不得超标。
      4. **一对一替换**：槽位总数恒定，不会因为偏好出现缺口或超员。
      5. 无偏好时**一次都不进循环**，输出与改动前完全一致。

    返回统计，供方案概要展示「偏好满足情况」——让家长知道偏好生效了多少，
    而不是像以前那样静默无效。
    """
    stat = {"swapped": 0, "requested": 0, "hit": 0}
    if not (profile.prefer_schools or profile.prefer_majors):
        return stat

    picked_ids = {c.program_id for t in chosen for c in chosen[t]}
    school_cnt: dict[str, int] = {}
    for t in chosen:
        for c in chosen[t]:
            school_cnt[c.school_id] = school_cnt.get(c.school_id, 0) + 1

    for t in ("保", "稳", "冲"):
        slots_t = chosen.get(t) or []
        if not slots_t:
            continue
        q = quota.get(t, len(slots_t))
        n_school = len({c.school_id for c in groups.get(t, [])}) or 1
        cap = min(max(MAX_PER_SCHOOL.get(t, 99), -(-q // n_school)), 10)

        # 候选替换源：同档、未选中、偏好命中，按把握度降序（同分按位次/id 定序）
        spare = [c for c in groups.get(t, [])
                 if c.program_id not in picked_ids
                 and _pref_score(profile, c) > 0
                 and (p := _prob_of_cand(profile, c, cal)) is not None]
        spare.sort(key=lambda c: (-_pref_score(profile, c),
                                  -(_prob_of_cand(profile, c, cal) or 0.0),
                                  _rank_key(c)))

        # 被替换对象：本档中**未命中偏好**的槽位，从把握度最低的换起
        victims = [c for c in slots_t if _pref_score(profile, c) == 0]
        victims.sort(key=lambda c: ((_prob_of_cand(profile, c, cal) or 0.0), _rank_key(c)))

        if os.environ.get("PREF_DEBUG"):
            print(f"    [pref] t={t} cap={cap} q={q} spare={len(spare)} "
                  f"victims={len(victims)}")
        if not spare or not victims:
            continue

        vi = 0
        for new in spare:
            if vi >= len(victims):
                break
            p_new = _prob_of_cand(profile, new, cal) or 0.0
            p_old = _prob_of_cand(profile, victims[vi], cal) or 0.0
            # victims 按把握度**升序**（最不稳的在前），spare 按把握度**降序**。
            # 一旦最不稳的那个都换不动，后面的槽位只会更稳，更不可能换 —— 收工。
            if p_new + 1e-9 < p_old - PREF_PROB_DELTA:
                break
            # 院校分散已满：换**下一个候选**，不要消耗槽位。
            # ★ 这里曾经写成「消耗槽位继续找」，结果某校达上限时
            #   一次就把 31 个可换槽位全耗光、直接退出循环，
            #   表现为稳档/冲档一个都没换（实测 27 次替换全挤在保档）。
            if school_cnt.get(new.school_id, 0) >= cap:
                continue
            old = victims[vi]
            idx = slots_t.index(old)
            slots_t[idx] = new
            school_cnt[old.school_id] = school_cnt.get(old.school_id, 0) - 1
            school_cnt[new.school_id] = school_cnt.get(new.school_id, 0) + 1
            picked_ids.discard(old.program_id)
            picked_ids.add(new.program_id)
            stat["swapped"] += 1
            vi += 1

    stat["requested"] = 1 if (profile.prefer_schools or profile.prefer_majors) else 0
    stat["hit"] = sum(1 for t in chosen for c in chosen[t]
                      if _pref_score(profile, c) > 0)
    return stat


@dataclass
class Slot:
    slot_no: int
    tier: str
    program_id: str
    school_id: str
    school_name: str
    enroll_name: str
    enroll_level: str | None
    plan_count: int | None    # 该招生单元当年计划数；末位安全网要看它
    tuition: float | None
    predicted_rank: float
    band_lo: float
    band_hi: float
    prob: float
    rank_gap: float          # 考生位次 - 预测位次；正=考生更靠后（更难），负=更容易
    hist_years: int
    risk_flags: str
    note: str = ""
    # ★ 档位边界（2026-12-23）：保/稳分界、稳/冲分界。
    #   与 band_lo/band_hi（预测波动带）不是一回事，见 etl/tier_calibration.py。
    tier_lo: float = 0.0
    tier_hi: float = 0.0


@dataclass
class Plan:
    profile: Profile
    target_year: int
    slots: list[Slot] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    def by_tier(self) -> dict[str, list[Slot]]:
        out: dict[str, list[Slot]] = {"冲": [], "稳": [], "保": []}
        for s in self.slots:
            out[s.tier].append(s)
        return out

    def summary(self) -> str:
        t = self.by_tier()
        schools = {s.school_id for s in self.slots}
        lines = [f"方案：{self.target_year} {self.profile.segment} "
                 f"位次 {self.profile.rank_c} 选科 {'/'.join(self.profile.subjects)}",
                 f"共 {len(self.slots)} 个志愿  "
                 f"冲 {len(t['冲'])} / 稳 {len(t['稳'])} / 保 {len(t['保'])}",
                 f"覆盖院校 {len(schools)} 所"]
        short = self.meta.get("short", 0)
        if short:
            lines.append(f"缺口 {short} 个：候选不足以填满 80 —— {self.meta.get('short_reason', '')}")
        return "\n".join(lines)


# --------------------------------------------------------------------------
# 内部工具
# --------------------------------------------------------------------------
def _to_forecast(c: Candidate) -> Forecast | None:
    """从 Candidate.notes 里取回预测信息。

    note 格式：`PRED:{pred}|{band_lo}|{band_hi}[|{q_safe}|{q_steady}]`
    后两段是**档位边界系数**（2026-12-23 起），缺失时退回旧的 band 口径。

    注意 adj_ranks 留空：`admit_prob` 依赖它，但候选池的 note 里只有
    最终三元组，没有逐年明细。所以编排侧改用 `_prob_of` 直接对
    校准后的档位边界做判定，不调 admit_prob —— 见下方说明。
    """
    for n in c.notes:
        if n.startswith("PRED:"):
            parts = n[5:].split("|")
            if len(parts) < 3:
                continue
            p, lo, hi = (float(x) for x in parts[:3])
            q_safe = float(parts[3]) if len(parts) >= 5 and parts[3] else 0.0
            q_steady = float(parts[4]) if len(parts) >= 5 and parts[4] else 0.0
            return Forecast(lineage_key=c.lineage_key or "", target_year=c.year,
                            pred_rank=p, band_lo=lo, band_hi=hi, adj_ranks=[],
                            hist_years=0, volatility=0.0,
                            volatility_source="", method="from_pool",
                            q_safe=q_safe, q_steady=q_steady)
    return None


def _prob_of(rank_c: float, f: Forecast, cal=None) -> float:
    """考生相对把握度。

    ★ 口径（2026-12-23 修正）
    -------------------------
    把握度不再用「相对波动带的 sigmoid」，改用**校准误差分布的生存函数**：

        R = 真实投档位次 / 预测位次
        被录取 ⟺ 真实投档位次 ≥ 考生位次 ⟺ R ≥ rank_c / pred
        把握度 = P(R ≥ rank_c / pred) = 1 − F(rank_c / pred)

    F 来自历史年份的滚动回测误差（目标年之前，不泄漏），由
    `etl/tier_calibration.TierCalibration` 提供。传 cal 就走这条；
    没有 cal（老调用方 / 单测）时退回旧的波动带 sigmoid。

    好处是**档位与把握度来自同一个分布**，读数自洽：
        保档 → 把握度 ≥ 95%
        稳档 → 把握度 75%–95%
        冲档 → 把握度 < 75%
    而旧口径下保档只显示 78%（真实兑现 99.1%）、稳档 65%（真实 58.7%），
    两档读数几乎重合，方案读起来像「32 个稳 = 32 个保」。

    **它不是录取概率**（踩坑 #81）：录取是 1:1 投档的阈值判定，位次够就录，
    不是随机抽签；这里估的是「目标年的投档线会落在哪里」这个不确定性。
    对外一律叫「相对把握度」。
    """
    if f.pred_rank <= 0:
        return 0.0

    if cal is not None and getattr(cal, "grid", None):
        return float(cal.admit_estimate(rank_c, f.pred_rank))

    # 旧口径：相对波动带中点的 sigmoid（保留给未校准的老数据 / 单测）
    half = (f.band_hi - f.band_lo) / 2.0
    mid = (f.band_hi + f.band_lo) / 2.0
    if half <= 0:                       # 退化带（无历史波动）→ 退回 pred 局部尺度
        mid, half = f.pred_rank, max(f.pred_rank * 0.05, 1.0)
    z = (rank_c - mid) / half
    # 数值保护：z 超出 ±50 时 sigmoid 已饱和到 1e-22 / 1-1e-22，
    # 直接返回极限值，避免 math.exp 溢出（考生位次 13 万 vs 预测 400 时必崩）。
    if z > 50:
        return 0.0
    if z < -50:
        return 1.0
    return 1.0 / (1.0 + math.exp(z))


def _hard_risk(c: Candidate) -> bool:
    return any(f.split(":")[0] in HARD_RISK for f in c.risk_flags)


def _rank_key(c: Candidate) -> tuple:
    """排序键：(预测位次, 计划数降序, program_id)。

    为什么不能只按预测位次排：
      实测稳档/保档有大量**预测位次完全相同**的单元（17214 出现 3 次、
      36890 出现 3 次），因为位次是从一分一段按分数查出来的，
      同分的专业必然同位次。只按位次排序会让 SQL 的返回顺序决定结果，
      而那个顺序是 program_id 的物理顺序 —— 表现为「永远是那几所」。
      加计划数降序做第二键：同分时优先大计划专业，录取更稳、更不容易
      因为小计划的年际波动而失手。最后用 program_id 保证结果可复现。
    """
    for n in c.notes:
        if n.startswith("PRED:"):
            return (float(n[5:].split("|")[0]), -(c.plan_count or 0), c.program_id)
    return (float("inf"), 0, c.program_id)


def _spread_by_rank(cands: Sequence[Candidate], quota: int,
                    max_per_school: int, whole_band: bool = False) -> list[Candidate]:
    """按位次分层抽样，而不是从头顺取。

    问题：保档有 9,811 个候选，若顺取前 32 个，它们全挤在同一分数段
    （实测 32 个名额只跨了 940 个位次），等于把 32 个志愿塞进一个
    极窄的窗口，一旦该窗口整体上浮就全军覆没。
    做法：把候选按位次排好后**等距抽样**，让 32 个槽位覆盖整个候选区间，
    形成真正的梯度。仍遵守院校分散。

    区间上界有两种：
      * `whole_band=False`（保档）——上界取首位与中位的几何中点。
        实测位次 500 的保档首位 1,061、中位 54,000 → 上界 ≈ 7,570，
        只覆盖该考生真正的保底区间；若铺到 18 万就是纯浪费槽位。
      * `whole_band=True`（稳档）——上界就是候选尾部，必须铺满整个稳档带。
        稳档的语义就是「覆盖带内全部可能」，截掉后一半会退化成「半个保档」。
    """
    if len(cands) <= quota:
        return _pick(cands, quota, max_per_school, {}, set())

    if whole_band:
        band = list(cands)
    else:
        r_first = _rank_key(cands[0])[0]
        r_med = _rank_key(cands[len(cands) // 2])[0]
        cap_rank = math.sqrt(max(r_first, 1.0) * max(r_med, 1.0))
        band = [c for c in cands if _rank_key(c)[0] <= cap_rank]
        if len(band) < quota * 2:             # 带内太稀就放宽到中位数
            band = [c for c in cands if _rank_key(c)[0] <= r_med]
        if len(band) < quota:                 # 仍然不够就退回全量
            band = list(cands)

    step = len(band) / quota
    picked: list[Candidate] = []
    used: dict[str, int] = {}
    # 先等距抽，抽不满再回头补（因为院校上限会跳掉一些）
    for k in range(quota):
        idx = int(k * step)
        picked.append(band[idx])
        used[band[idx].school_id] = used.get(band[idx].school_id, 0) + 1

    # 院校超限的清掉，再用顺取的补
    final: list[Candidate] = []
    cnt: dict[str, int] = {}
    for c in picked:
        if cnt.get(c.school_id, 0) >= max_per_school:
            continue
        final.append(c)
        cnt[c.school_id] = cnt.get(c.school_id, 0) + 1

    if len(final) < quota:
        taken = {c.program_id for c in final}
        for c in cands:
            if len(final) >= quota:
                break
            if c.program_id in taken:
                continue
            if cnt.get(c.school_id, 0) >= max_per_school:
                continue
            final.append(c)
            cnt[c.school_id] = cnt.get(c.school_id, 0) + 1

    final.sort(key=_rank_key)
    return final[:quota]


def _pick(cands: Sequence[Candidate], quota: int, max_per_school: int,
          used_school: dict[str, int], exclude: set[str]) -> list[Candidate]:
    """从候选里挑 quota 个，遵守院校分散。按传入顺序（已排好序）取。"""
    picked: list[Candidate] = []
    local: dict[str, int] = {}
    for c in cands:
        if len(picked) >= quota:
            break
        if c.program_id in exclude:
            continue
        n = used_school.get(c.school_id, 0) + local.get(c.school_id, 0)
        if n >= max_per_school:
            continue
        picked.append(c)
        local[c.school_id] = local.get(c.school_id, 0) + 1
    return picked


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------
def build_plan(con: sqlite3.Connection, profile: Profile,
               slots: int = 80,
               quota: dict[str, int] | None = None,
               max_per_school: dict[str, int] | None = None,
               target_year: int | None = None,
               batch: str | None = None) -> Plan:
    """生成 80 志愿方案。

    步骤：
      1. 建候选池（#58）并贴回预测
      2. 按档分组，档内按预测位次升序（越难越前）
      3. 按配额挑，遵守院校分散
      4. 不足则从保档补，仍不足就如实报告（宁缺勿滥，不造假志愿）
      5. 拼接顺序：冲 → 稳 → 保，并做末位安全网清洗
    """
    target_year = target_year or profile.year
    # base_quota = 调用方指定的档位配额（不给就用引擎默认）。
    # 下面分配名额时全程用它，不允许中途被 DEFAULT_QUOTA 覆盖。
    base_quota = dict(quota or DEFAULT_QUOTA)
    max_per_school = dict(max_per_school or MAX_PER_SCHOOL)
    batch = batch or profile.segment

    pool: PoolResult = build_pool(con, profile, batch=batch)
    attach_forecasts(con, pool, target_year, batch)
    # 档位校准工件（attach_forecasts 挂上来的）：把握度按误差分布生存函数算。
    cal = getattr(pool, "calibration", None)

    # 按档分组；无预测的单元不参与编排（无法判定冲稳保）
    groups: dict[str, list[Candidate]] = {"冲": [], "稳": [], "保": []}
    for c in pool.candidates:
        f = _to_forecast(c)
        if not f or not profile.rank_c:
            continue
        groups[tier_of(profile.rank_c, f)].append(c)

    # 档内排序方向——三档**不一样**，这是最反直觉的一点。
    #   · 档内一律按预测位次升序（最难在前）→ 位次 2 万的考生，冲档
    #     前面 16 个全是北大清华（pred 5–520），录取概率 0.0%，
    #     等于白填 16 个志愿。实测就是这么发生的。
    #   · 冲档要「够得着的冲」：取 pred 最接近考生位次的 16 个（升序的尾部）。
    #   · 稳档同理：先取 pred 最接近的（= 概率最高的一端，接近保），
    #     再由后面的偏置校正拉回 0.4–0.6。
    #   · 保档要「梯度」：从最容易的一端排起，让 32 个槽位形成跨度的安全网。
    for t in groups:
        groups[t].sort(key=_rank_key)
    for t in ("冲", "稳"):
        groups[t].reverse()          # 变成 pred 降序 = 最接近考生的在前
    # 保档保持升序（pred 小的在前 = 越难越靠前），最终拼接时全表仍按难→易。

    # 冲档的「够得着」硬阈值：pred 不得小于考生位次的 1/CHASE_FLOOR。
    # 位次 2 万 → 冲档下界 20000/12 ≈ 1,667，北大清华（pred 5–520）自动出局；
    # 位次 500 → 下界 42，北大医学部（pred 41）刚好卡在边缘 —— 这正是
    # 顶尖考生的合理「冲」范围，不会误杀。
    if profile.rank_c:
        floor = profile.rank_c / CHASE_FLOOR
        groups["冲"] = [c for c in groups["冲"] if _rank_key(c)[0] >= floor]

    # 保底下限：保底志愿可以宽松，但不该低到毫无意义。
    # 位次 3.2 万的考生把志愿铺到 17 万位次的民办学院，等于浪费 30 个槽位 ——
    # 那些位置本该用于「同一梯度内更想去的专业」。
    # 阈值：保底下沿不超过考生位次的 MAX_SAFE_RATIO 倍。
    safe_cap = (profile.rank_c * MAX_SAFE_RATIO) if profile.rank_c else float("inf")
    groups["保"] = [c for c in groups["保"] if _rank_key(c)[0] <= safe_cap]

    avail = {t: len(groups[t]) for t in groups}

    # 配额分配：以调用方给的配额为基准，某一档候选不足时它的缺口按比例转给其他档。
    # 不走「先给下限、余额按缺口比例分」——实测那样会让稳档被压到 16、保档涨到 46
    # （双一流 20000 位次），彻底偏离「冲 2 : 稳 4 : 保 4」的填报常识。
    # 也不走「缺口全给最充裕的一档」——实测位次 500 会把 40 个名额全塞进保档，
    # 而冲档的 18 个、稳档的 20 个本来都填得进去。
    # 正确的做法：谁装不下，把它装不下的部分**按各档期望比例**分给别人。
    #
    # ★ 这里必须用 base_quota（调用方传入的配额），不能写死 DEFAULT_QUOTA。
    #   早先写成 `min(DEFAULT_QUOTA[t], avail[t])`，把传进来的 quota 参数整个
    #   覆盖掉了 —— 界面/接口传的配额是**死参数**，用户改了不起任何作用。
    quota = {t: min(base_quota[t], avail[t]) for t in groups}
    for _ in range(3):                                   # 三轮足够收敛
        short_q = slots - sum(quota.values())
        if short_q <= 0:
            break
        room = {t: avail[t] - quota[t] for t in groups}
        if sum(room.values()) <= 0:
            break
        soft = sum(base_quota[t] for t in groups if room[t] > 0) or 1
        moved = 0
        for t in ("稳", "保", "冲"):                      # 稳保优先，冲最后
            if short_q <= moved or room[t] <= 0:
                continue
            add = min(room[t], int(round(short_q * base_quota[t] / soft)))
            if add <= 0:
                continue
            quota[t] += add
            moved += add
        if moved == 0:                                   # 取整全抹零 → 逐档补 1
            for t in ("稳", "保", "冲"):
                if short_q <= moved:
                    break
                if room[t] > 0:
                    quota[t] += 1
                    moved += 1
        if moved == 0:                                   # 一点都动不了，退出防死循环
            break

    used: dict[str, int] = {}
    chosen: dict[str, list[Candidate]] = {"冲": [], "稳": [], "保": []}
    taken: set[str] = set()

    for t in ("冲", "稳", "保"):
        q = quota.get(t, 0)
        if q <= 0:
            continue
        # 院校分散上限动态放宽：顶尖考生可选的院校本来就少
        # （位次 500 实测冲档只有 6 所院校、稳档只有 8 所），死守 2–3 个上限
        # 会让方案出现大规模缺口。按「候选院校数 / 配额」反推合理上限。
        n_school = len({c.school_id for c in groups[t]}) or 1
        base = max_per_school.get(t, 99)
        dyn = max(base, -(-q // n_school))        # ceil(q / n_school)
        cap = min(dyn, 10)                         # 单校最多 10 个，再多没有信息量

        if t == "保" and len(groups[t]) > q * 3:
            pick = _spread_by_rank(groups[t], q, cap)
        elif t == "稳" and len(groups[t]) > q:
            # 稳档同样必须分层。若按「最接近考生位次」顺取 32 个，会全部落在
            # 稳档最容易的一端（实测概率 70–73%，与保档 73–94% 几乎重叠），
            # 方案读起来像「32 个稳 = 32 个保」，失去「稳」的语义。
            # 分层后 32 个覆盖整个稳档带，概率自然摊成 40%–80%。
            pick = _spread_by_rank(groups[t], q, cap, whole_band=True)
        else:
            pick = _pick(groups[t], q, cap, used, taken)
        chosen[t] = pick
        taken.update(c.program_id for c in pick)
        for c in pick:
            used[c.school_id] = used.get(c.school_id, 0) + 1

    # 补足：配额受 avail 限制时可能仍有空洞，按冲→稳→保顺序再取。
    # 注意这里**不收窄到保档**：位次 500 的保档只有 42 个单元，
    # 而冲档的 18 个、稳档的 20 个才是真正的可选空间。
    #
    # chosen 必须**三档都预先初始化**（见上方）：
    # 顶尖考生的某一档可能一个候选都没有（位次 3 名时冲档为空，
    # 位次 50 名时稳档为空），此时 quota[t]=0 → 上面 `continue` 跳过，
    # 若不预置就会在这里 KeyError('冲')，整个方案生成直接崩。
    # 这种崩溃很隐蔽：只影响顶尖位次，且是 500 人量级的边缘场景。
    short = slots - sum(len(v) for v in chosen.values())
    for t in ("冲", "稳", "保"):
        if short <= 0:
            break
        extra = _pick(groups.get(t, []), short, 10, used, taken)
        chosen[t].extend(extra)
        taken.update(c.program_id for c in extra)
        short = slots - sum(len(v) for v in chosen.values())

    # ★ 偏好定点替换（2026-12-10）：挑完之后再换，而不是挑之前调序。
    #   理由见 PREF_PROB_DELTA 的注释：在挑之前动顺序会被 _spread_by_rank
    #   的等距抽样放大，代价失控。这里只在**已选中的槽位**和**同档未选中的
    #   偏好单元**之间做一对一替换，槽位数、档位归属、配额全都不变。
    pref_stat = _apply_preference(chosen, groups, profile, quota, cal)

    # 拼接 + 生成 Slot
    # 关键：整表必须按**预测位次升序**排列（越难越靠前），不能按档位顺序拼。
    # 因为冲/稳两档的档内排序被我反转成「最接近考生的在前」，那是为了挑人；
    # 一旦直接按 冲→稳→保 拼，位次 2 万会出现
    #   冲 16568 … 稳 37830–48151 … 保 22717–33221
    # 保档比稳档还难，整张表失去梯度。挑人和排序必须分开处理。
    plan = Plan(profile=profile, target_year=target_year)
    flat: list[tuple[str, Candidate]] = []
    for t in ("冲", "稳", "保"):
        flat.extend((t, c) for c in chosen[t])
    flat.sort(key=lambda tc: _rank_key(tc[1]))

    for no, (t, c) in enumerate(flat, start=1):
        f = _to_forecast(c)
        assert f is not None
        gap = (profile.rank_c - f.pred_rank) if profile.rank_c else 0.0
        plan.slots.append(Slot(
            slot_no=no, tier=t, program_id=c.program_id, school_id=c.school_id,
            school_name=c.school_name, enroll_name=c.enroll_name,
            enroll_level=c.enroll_level,
            plan_count=c.plan_count, tuition=_to_float(c.tuition),
            predicted_rank=f.pred_rank,
            band_lo=f.band_lo, band_hi=f.band_hi,
            prob=_prob_of(profile.rank_c, f, cal) if profile.rank_c else 0.0,
            rank_gap=gap, hist_years=0,
            risk_flags=";".join(c.risk_flags),
            tier_lo=f.tier_lo, tier_hi=f.tier_hi,
        ))

    # 末位安全网：最后 5 个不得带硬风险。
    # 需要候选池来「补位」，所以把 pool 传进去 —— 见 _harden_tail 的说明。
    _harden_tail(plan, pool=pool, groups=groups, profile=profile, tail=5)

    # 末位清洗可能把硬风险单元**移出**方案（它排位靠后，往前挪会破坏梯度），
    # 于是方案少了 1–2 个志愿。这里按 rank 升序补回来，
    # 补进来的单元要求零硬风险（否则等于把洞换个位置）。
    if len(plan.slots) < slots and pool is not None and profile is not None:
        need = slots - len(plan.slots)
        taken = {s.program_id for s in plan.slots}
        used_school: dict[str, int] = {}
        for s in plan.slots:
            used_school[s.school_id] = used_school.get(s.school_id, 0) + 1
        last_rank = plan.slots[-1].predicted_rank if plan.slots else 0.0
        extras = []
        for c in pool.candidates:
            if need <= 0:
                break
            if c.program_id in taken:
                continue
            if {f.split(":")[0] for f in c.risk_flags} & HARD_RISK:
                continue
            f = _to_forecast(c)
            if not f or f.pred_rank <= last_rank:
                continue
            if used_school.get(c.school_id, 0) >= 5:
                continue
            extras.append(c)
        # rank 升序（梯度最接近），同 rank 计划数降序（抗大小年）
        extras.sort(key=lambda c: (_rank_key(c)[0], -(c.plan_count or 0), c.program_id))
        for c in extras[:need]:
            f = _to_forecast(c)
            assert f is not None
            taken.add(c.program_id)
            used_school[c.school_id] = used_school.get(c.school_id, 0) + 1
            tier = tier_of(profile.rank_c, f) if profile.rank_c else "保"
            plan.slots.append(Slot(
                slot_no=0, tier=tier, program_id=c.program_id,
                school_id=c.school_id, school_name=c.school_name,
                enroll_name=c.enroll_name, enroll_level=c.enroll_level,
                plan_count=c.plan_count, tuition=_to_float(c.tuition),
                predicted_rank=f.pred_rank, band_lo=f.band_lo, band_hi=f.band_hi,
                prob=_prob_of(profile.rank_c, f, cal) if profile.rank_c else 0.0,
                rank_gap=(profile.rank_c - f.pred_rank) if profile.rank_c else 0.0,
                hist_years=0, risk_flags=";".join(c.risk_flags),
                tier_lo=f.tier_lo, tier_hi=f.tier_hi,
            ))
        plan.slots.sort(key=lambda s: s.predicted_rank)
        for k, s in enumerate(plan.slots, 1):
            s.slot_no = k

    plan.meta = {
        "pool_size": len(pool.candidates),
        "excluded": len(pool.excluded),
        "with_forecast": sum(1 for c in pool.candidates if _to_forecast(c)),
        "short": max(0, short),
        "short_reason": _short_reason(groups, profile, short),
        "quota": quota,
        "max_per_school": max_per_school,
        # 偏好满足情况：让家长看得到「填的意向到底生效了多少」，
        # 而不是像 2026-12-10 之前那样静默无效、也无从察觉。
        "pref_hit": pref_stat["hit"],
        "pref_swapped": pref_stat["swapped"],
        "pref_delta_cap": PREF_PROB_DELTA,
    }
    return plan


def _short_reason(groups: dict[str, list[Candidate]], profile: Profile, short: int) -> str:
    """解释为什么填不满 80 个。填满了返回空串。

    填不满是**正常现象**，不该用垃圾志愿凑数：
      * 顶尖考生（位次 <2000）：全国能录到该位次的专业本来就少
      * 二段末端考生：位次序列已到尽头，后面没有更多专业
    如实报告比塞满 80 个更有价值 —— 家长需要知道「你的位次能吃到的专业就这些」。
    """
    if short <= 0:
        return ""
    if profile.rank_c and profile.rank_c < 2000:
        return (f"位次 {profile.rank_c} 已进入全国顶尖区间，"
                f"能录取到该位次的招生单元本就有限（冲 {len(groups['冲'])} / "
                f"稳 {len(groups['稳'])} / 保 {len(groups['保'])}），"
                f"填不满 80 个是客观情况，不建议用低价值志愿凑数")
    if profile.segment == "二段":
        return (f"二段位次已接近序列末端，预测位次比考生更靠后的专业极少"
                f"（保档仅 {len(groups['保'])} 个），"
                f"该段考生实际可报范围本身就窄于 80 个")
    return (f"满足选科 / 章程 / 偏好的候选不足（冲 {len(groups['冲'])} / "
            f"稳 {len(groups['稳'])} / 保 {len(groups['保'])}），"
            f"可放宽地域或专业偏好后重试")


def _harden_tail(plan: Plan, pool=None, groups=None, profile=None, tail: int = 5) -> None:
    """整理末位安全网。

    两道处理：
      1. 硬风险单元（会真退档的）必须移出最后 tail 位；
      2. 第 80 位必须是**零风险标记且计划数充足**的单元 —— 它决定
         「万一前面全落空」时的兜底质量。计划 2 人的专业可能因大小年
         把投档线抬上去，不适合当最后一道网。

    ★ 核心难点：整表按 predicted_rank 升序是硬约束（1:1 投档、按顺序检索），
      而「末段」完全由 rank 决定。这两条约束合在一起，会让一个朴素做法失效：

        「把末段的硬风险单元和前面某个零风险单元对调」

      对调之后只要再按 rank 重排（必须重排，否则破坏单调性），
      硬风险单元就会被**原样送回末段** —— 因为它的 rank 没变，
      而 rank 排序是绝对的。
      实测（位次 20000、色弱）：槽位 78 = 浙江中医药大学 口腔医学
      rank 33604 带 PHYSICAL_LIMIT，对调后重排，它仍然落在第 78 位，
      BB17「方案末 5 位存在硬风险单元」失败。

    正确解法：**从候选池里补位**，而不是在方案内部交换。
      末段要装的是「rank 落在末段区间内、且零硬风险」的单元。
      方案内部没有这样的单元（它们的 rank 更大，本来就在末段），
      但**候选池里有**（实测位次 20000 色弱：8,962 个零硬风险且
      rank > 33604 的候选）。
      所以：
        1. 按 rank 升序排序（定型）；
        2. 若末段有硬风险，从候选池取 rank 略大于该硬风险单元、
           零硬风险、计划数充足的单元补进末段；
        3. 硬风险单元因 rank 变小而自动前移到末段之外；
        4. 再次按 rank 升序重排 —— 这次硬风险单元**留在前面**，
           因为新补进来的单元占住了更大的 rank。
      整表仍严格 rank 升序，末段无洞，两条铁律同时成立。
    """
    n = len(plan.slots)
    if n == 0:
        return

    def flags_of(s: Slot) -> set[str]:
        return {f.split(":")[0] for f in s.risk_flags.split(";") if f}

    def by_ease(s: Slot) -> tuple:
        """末位优先级：越容易、计划越多、越无标记，越适合当最后一道网。"""
        return (-s.predicted_rank, -(s.plan_count or 0), 1 if flags_of(s) else 0)

    # 1) 先按 rank 升序定型（越难越靠前）。这是铁律，任何处理都不能破坏它。
    plan.slots.sort(key=lambda s: s.predicted_rank)

    def renumber() -> None:
        for k, s in enumerate(plan.slots, 1):
            s.slot_no = k

    # 2) 找出末段里的硬风险单元。
    hard_in_tail = [s for s in plan.slots[-tail:] if flags_of(s) & HARD_RISK]
    if not hard_in_tail:
        # 末段没洞，只需保证第 80 位尽量「零标记 + 计划数多」。
        win = plan.slots[-min(n, tail * 4):]
        if win:
            cur = win[-1]
            best = min(win, key=by_ease)
            if best is not cur and by_ease(best) < by_ease(cur):
                i, j = plan.slots.index(best), plan.slots.index(cur)
                plan.slots[i], plan.slots[j] = plan.slots[j], plan.slots[i]
        renumber()
        return

    # 3) 末段有硬风险 → 从候选池补位。
    #    补进来的单元必须：
    #      · 零硬风险（否则等于把洞换个位置）；
    #      · rank 大于被挤下去的硬风险单元（否则排序后又被送回末段）；
    #      · rank 尽量接近（梯度不被破坏）；
    #      · 计划数尽量多（末位兜底要抗大小年）。
    if pool is not None and profile is not None:
        taken = {s.program_id for s in plan.slots}
        used_school: dict[str, int] = {}
        for s in plan.slots:
            used_school[s.school_id] = used_school.get(s.school_id, 0) + 1

        # 候选池里所有零硬风险、rank 足够靠后的单元
        donors = []
        for c in pool.candidates:
            if c.program_id in taken:
                continue
            if {f.split(":")[0] for f in c.risk_flags} & HARD_RISK:
                continue
            f = _to_forecast(c)
            if not f:
                continue
            if f.pred_rank <= hard_in_tail[0].predicted_rank:
                continue
            donors.append((f.pred_rank, c.plan_count or 0, c))
        # 先按 rank 升序（梯度最接近），同 rank 再按计划数降序（抗大小年）
        donors.sort(key=lambda x: (x[0], -x[1], x[2].program_id))

        for h in hard_in_tail:
            # 找一个 rank 严格大于 h.rank 的 donor
            pick = None
            for rank_v, _pc, c in donors:
                if rank_v > h.predicted_rank:
                    pick = (rank_v, c)
                    break
            if pick is None:
                continue
            _rank_v, cand = pick
            donors = [d for d in donors if d[2].program_id != cand.program_id]
            # 院校分散上限：同一所学校不超过 5 个（与 max_per_school 的精神一致）
            if used_school.get(cand.school_id, 0) >= 5:
                continue
            used_school[cand.school_id] = used_school.get(cand.school_id, 0) + 1
            f = _to_forecast(cand)
            assert f is not None
            tier = tier_of(profile.rank_c, f) if profile.rank_c else h.tier
            # donor **替换**掉这个硬风险槽位，而不是新增一个 ——
            # 新增会让方案变成 81 个志愿（BB11 会失败）。
            # 被替换下来的硬风险单元直接从方案里移除：它排位靠后，
            # 留在末段就是洞，往前挪又会破坏「越难越靠前」的梯度。
            # 移除它意味着少一个志愿 —— 那就把 donor 的名额补上，
            # 整体仍是 80 个（末尾的补足由下面统一处理）。
            plan.slots = [s for s in plan.slots if s is not h]
            plan.slots.append(Slot(
                slot_no=0, tier=tier, program_id=cand.program_id,
                school_id=cand.school_id, school_name=cand.school_name,
                enroll_name=cand.enroll_name, enroll_level=cand.enroll_level,
                plan_count=cand.plan_count, tuition=_to_float(cand.tuition),
                predicted_rank=f.pred_rank, band_lo=f.band_lo, band_hi=f.band_hi,
                prob=_prob_of(profile.rank_c, f, cal) if profile.rank_c else 0.0,
                rank_gap=(profile.rank_c - f.pred_rank) if profile.rank_c else 0.0,
                hist_years=0, risk_flags=";".join(cand.risk_flags),
                tier_lo=f.tier_lo, tier_hi=f.tier_hi,
            ))

    # 4) 最终按 rank 升序重排并重新编号。
    #    这次硬风险单元**不会**回到末段 —— 补进来的 donor 占住了更大的 rank。
    plan.slots.sort(key=lambda s: s.predicted_rank)
    renumber()


def save_plan(con: sqlite3.Connection, plan: Plan, plan_id: str | None = None) -> str:
    """落库到 vol_plan / vol_plan_slot / vol_candidate_profile，幂等（同 plan_id 先删后插）。

    **必须同时写考生画像**，否则方案在输出视图里是空的：
      v_vol_plan_output 用 INNER JOIN 关联 vol_candidate_profile 取位次/段位/选考，
      画像缺失 → 视图返回 0 行 → 导出得到一张只有表头的空表。
      实测：save_plan 后 vol_plan_slot 有 80 行，v_vol_plan_output 却 0 行。
      这个失效姿势极其隐蔽——方案「生成成功」，导出「也是成功」，只是内容全空。

    体检条件存 JSON（conditions 列），并额外存**规范化指纹**
    （physical_profile_id 列），供输出视图按同一口径关联判定缓存。
    """
    plan_id = plan_id or f"{plan.profile.year}-{plan.profile.segment}-{plan.profile.rank_c}"
    now = datetime.now().isoformat(timespec="seconds")
    prof = plan.profile

    # --- 考生画像（幂等：先删再插）---
    con.execute("DELETE FROM vol_candidate_profile WHERE profile_id=?", (plan_id,))
    con.execute(
        """INSERT INTO vol_candidate_profile
             (profile_id, year, segment, score, rank_c, subjects, subject_mask,
              combo_index, conditions, prefer_majors, avoid_majors,
              prefer_schools, avoid_schools, levels, note, created_at,
              physical_profile_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (plan_id, prof.year, prof.segment, prof.score, prof.rank_c,
         ",".join(prof.subjects), prof.subject_mask,
         _combo_index_of_mask(prof.subject_mask),
         json.dumps(prof.physical or {}, ensure_ascii=False),
         ",".join(prof.prefer_majors), ",".join(prof.avoid_majors),
         ",".join(prof.prefer_schools), ",".join(prof.avoid_schools),
         # levels 必须落库：否则 Profile.from_row 退化成「本科」，
         # 重跑出来的方案与原来不是同一个（二段按本科筛会丢掉 91.9% 的单元）。
         ",".join(prof.levels or ("本科",)),
         None, now, _physical_profile_id(prof)))

    con.execute("DELETE FROM vol_plan_slot WHERE plan_id=?", (plan_id,))
    con.execute("DELETE FROM vol_plan WHERE plan_id=?", (plan_id,))
    con.execute(
        """INSERT INTO vol_plan (plan_id, profile_id, target_year, segment,
             pool_year, ref_year, slots, rule_json, created_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (plan_id, plan_id, plan.target_year, prof.segment,
         plan.target_year, plan.target_year - 1, len(plan.slots),
         json.dumps(plan.meta, ensure_ascii=False), now))
    con.executemany(
        """INSERT INTO vol_plan_slot (plan_id, slot_no, tier, program_id, school_id,
             school_name, enroll_name, enroll_level, plan_count, tuition,
             predicted_rank, band_lo, band_hi,
             admit_prob, rank_gap, hist_years, risk_flags, note,
             tier_lo, tier_hi)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [(plan_id, s.slot_no, s.tier, s.program_id, s.school_id, s.school_name,
          s.enroll_name, s.enroll_level, s.plan_count, s.tuition,
          s.predicted_rank, s.band_lo, s.band_hi,
          s.prob, s.rank_gap, s.hist_years, s.risk_flags, s.note,
          s.tier_lo, s.tier_hi) for s in plan.slots])
    con.commit()
    return plan_id


def _selftest(db: str = "data/gaokao.db") -> None:
    con = sqlite3.connect(db)
    p = Profile(year=2026, segment="一段", score=620, rank_c=32000,
                subjects=("物理", "化学", "生物"))
    plan = build_plan(con, p)
    print(plan.summary())
    print(f"池子 {plan.meta['pool_size']} / 排除 {plan.meta['excluded']} / "
          f"有预测 {plan.meta['with_forecast']} / 缺口 {plan.meta['short']}")
    print()
    t = plan.by_tier()
    for tier in ("冲", "稳", "保"):
        rows = t[tier]
        if not rows:
            continue
        probs = [r.prob for r in rows]
        print(f"[{tier}] {len(rows)} 个  概率 {min(probs):.1%}–{max(probs):.1%}  "
              f"预测位次 {rows[0].predicted_rank:.0f}–{rows[-1].predicted_rank:.0f}")
        for r in rows[:3]:
            print(f"   {r.slot_no:>2}. {r.school_name[:12]:<14}{r.enroll_name[:18]:<20} "
                  f"pred={r.predicted_rank:>8.0f} p={r.prob:.1%}")
        print()
    print("末位 5 个（安全网）：")
    for r in plan.slots[-5:]:
        print(f"   {r.slot_no:>2}. [{r.tier}] {r.school_name[:12]:<14}"
              f"{r.enroll_name[:18]:<20} pred={r.predicted_rank:>8.0f} "
              f"p={r.prob:.1%} risk={r.risk_flags or '-'}")


if __name__ == "__main__":
    _selftest()
