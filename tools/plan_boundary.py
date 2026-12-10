"""二段分档边界的家长端提示（G-23p）。

为什么需要
----------
`pool_acceptance --all-years --both` 实测二段分档语义只在**位次 21 万–23 万**
成立，两端各有结构性原因。但方案生成时不会报错，家长看到 16/32/32
的漂亮结构，会以为「保」真的能兜底。必须把边界显式说出来。

边界数据（2026，来自 tools/pool_acceptance.py --all-years --both）
---------------------------------------------------------------
* 上边界 210,000：紧贴一段线（184,816）。冲档候选只剩 38–95 个
  （二段顶部是本科余量，计划数 1–7 人），命中率 20–36%，远超 15% 阈值。
  这段没有「冲」的语义，接近掷硬币。
* 下边界 240,000：保档**结构性为空**。保要求 rank_c < band_lo，
  而 band_lo ≈ pred × 0.883（vol 下限 0.06），二段预测位次上限 292,563，
  故 band_lo 最多约 258,000 —— 26 万位次的考生不存在「比他更靠后」的志愿。
* 本科保底上限 198,455：2026 二段 6,696 个单元里 6,154 个是专科（91.9%）；
  本科在二段的最高**投档位次**是 206,636，但「保」要求 `rank_c < band_lo`，
  347 个有预测的本科单元里 `band_lo` 最高只到 **198,455** ——
  位次超过这个值还只报本科，**客观上不可能有保档**。
  （区分两者很重要：拿投档位次当保底上限会漏判 198,455–206,636 这一段。）

这三条都是**数据事实的说明**，不是重算概率/档位/位次 ——
API 层仍然只做「调引擎 → 落库 → 读回」（见 webapp/service.py 顶部铁律）。

BB42 会守住这些常量：数据一旦漂移出测量区间就报警，防止提示变成过期信息。
"""
from __future__ import annotations

from typing import Any, Mapping

YEAR = 2026
TOP_RANK = 210_000
NO_SAFE_RANK = 240_000
SEG2_BACHELOR_SAFE_CEILING = 198_455   # 二段本科预测 band_lo 的最大值，不是投档位次上限


def has_specialist(levels: Any) -> bool:
    """画像里的 levels 是否包含专科。

    存库格式是逗号分隔的文本（如 `本科` / `本科,高职（专科）`）。
    `volunteer_pool` 的匹配是双向包含（'专科' in '高职（专科）'），这里同口径。
    """
    if not levels:
        return False
    if isinstance(levels, (list, tuple, set)):
        parts = [str(x) for x in levels]
    else:
        parts = str(levels).split(",")
    return any("专科" in x for x in parts)


def boundary_notes(profile: Mapping[str, Any]) -> list[str]:
    """返回该考生应该看到的二段边界提示。一段返回空列表。"""
    if (profile.get("segment") or "一段") != "二段":
        return []
    rank = profile.get("rank_c")
    if rank is None:
        return []
    try:
        rank = int(rank)
    except (TypeError, ValueError):
        return []

    out: list[str] = []
    if rank < TOP_RANK:
        out.append(
            f"你的位次 {rank:,} 处在二段最顶端，紧贴一段线（2026 一段线位次 184,816）。"
            "这一段「冲」档候选很少（实测 38–95 个，多为计划数 1–7 人的本科余量），"
            "命中率可达 20–36% —— 和通常意义上「大概率录不上」的冲不是一个含义。"
            "请把它们当成可争取的机会，而不是必失的志愿。")
    if rank > NO_SAFE_RANK:
        out.append(
            f"你的位次 {rank:,} 已接近全省二段末位（2026 二段线位次约 292,753）。"
            "浙江二段预测位次上限约 29.3 万，而「保」要求整条波动带都落在你之后 —— "
            "客观上几乎没有能兜底的志愿。请如实看待这 80 个志愿的风险，"
            "不要因为表里写了「保」就认为一定录得上。")
    if rank > SEG2_BACHELOR_SAFE_CEILING and not has_specialist(profile.get("levels")):
        out.append(
            f"2026 二段本科专业里，波动带下沿最高只到 {SEG2_BACHELOR_SAFE_CEILING:,}"
            "（实际投档位次最高到 206,636，但「保」要看整条波动带）。"
            f"你的位次 {rank:,} 只筛了本科，客观上无法形成保底。"
            "二段招生单元 91.9% 是专科；如果需要兜底，请在办学层次中加入专科。")
    return out
