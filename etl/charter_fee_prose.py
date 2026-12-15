"""章程**散文**学费金额抽取（G-05 学费扩面，2026-12-13）。

## 为什么不能只靠 `charter_extract` 的 tuition 规则

`etl/charter_extract.py` 里 tuition 的正则只有一种形态：

    (\\d{1,3}(?:[,\\s]\\d{3})+|\\d{3,6})\\s*元\\s*/\\s*(?:年|学年)

即「金额在前、单位在后」。但真实章程的主流写法是**反的**或**不带单位**：

    中国人民大学：外语类专业**每学年6000元**，艺术类专业每学年10000元
    北京交通大学：学费标准一般为**每学年5000元或5500元**
    盐城幼儿师范：文科类专业 **4700元**；工科类专业 5300元
    长春师范高专：每生每学年5100元
    北京大学：5300元**人民币**/学年

四种形态（单位前置 / 人民币插入 / 每生每学年 / 裸数字）全部匹配不到，
于是 1,259 个「有章程、有学费正文」的院校在 `school_fee_range` 里一条都没有。

## 为什么单独成模块、不写回 `charter_clause`

写回 `charter_clause` 要重跑 `etl/reextract_charters.py`，它会重算 17,000+
条**全部**类别的条款（体检/性别/语种…），回归面太大。而校级学费区间
本身就是 `school_fee_range.py` 每次**全量重建**的表，把更宽的抽取放在
消费侧即可幂等生效，且不触碰任何别的类别。

## 判据（宁可漏，不可错）

三种形态共用**同一道闸门**——「最近标签判定」，而不是「附近有没有坏词」：

    从金额位置向前最多 200 字，找**最近**出现的标签：
      学费类标签：学费 / 收费标准 / 学费标准 / 培养费 / 学杂费
      排除类标签：住宿费 / 公寓费 / 奖学金 / 助学金 / 助学贷款 / 书本费 /
                  教材费 / 押金 / 报名费 / 体检费 / 保险费 / 军训费 /
                  卧具费 / 暖气费 / 空调费 / 服装费 / 代收 / 生活费 /
                  补偿 / 代偿 / 减免 / 资助 / 补助 / 补贴
    · 学费类标签更近（或没有排除标签）→ keep
    · 排除类标签更近                      → drop
    · 两类都没出现                        → drop（宁可漏）

为什么必须逐金额判、不能用窗口法（实测三例）：

    人大  「…住宿费为每学年2200元」         → 窗口法含「学费」→ 误收 2200
    盐城  「学费标准…文科类专业4700元；工科类专业5300元」
          5300 的 60 字窗口里已经没有「学费」二字（被 4700 挤出去了）
          → 窗口法漏掉 5300/4800/6800/6200/19800，只剩 4700
    长春  「青少年工作与管理专业：每生每学年4500元」 → 真值，必须保留

「最近标签」同时解决误收与漏收：2200 最近的标签是「住宿费」→ 丢；
5300 向前最近的标签仍是「学费」→ 留。

- 金额过滤到 [2000, 300000]：公办专科最低约 2,500；中外合作境外段上限 225,000。

用法：
    from charter_fee_prose import extract_amounts
    vals = extract_amounts(html_text)      # [5000, 5500, 10000, ...]
"""
from __future__ import annotations

import html
import re

_AMT = r"(\d{1,3}(?:[,\s]\d{3})+|\d{3,6})"

# 形态 A：5000元/年、5300元人民币/学年、5000元/年·生
_P_UNIT_AFTER = re.compile(_AMT + r"\s*元(?:人民币)?\s*/\s*(?:年|学年)")

# 形态 B：每学年6000元、每生每学年5100元、每年5000元
_P_UNIT_BEFORE = re.compile(
    r"(?:每生每学年|每生每年|每人每学年|每人每年|每学年|每年)\s*(?:人民币)?\s*"
    + _AMT + r"\s*元"
)

# 形态 C：裸「金额 元」，靠同一道「最近标签」闸门判定
_P_BARE = re.compile(_AMT + r"\s*元")

# 学费类标签
_LABEL_TUITION = re.compile(r"学费|收费标准|学费标准|培养费|学杂费")
# 排除类标签
_LABEL_EXCLUDE = re.compile(
    r"住宿费|公寓费|奖学金|助学金|助学贷款|助学|书本费|教材费|书费|押金|"
    r"报名费|体检费|保险费|军训费|卧具费|暖气费|空调费|服装费|代收|生活费|"
    r"补偿|代偿|减免|资助|补助|补贴|奖励"
)

FEE_MIN, FEE_MAX = 2000, 300000
# 向前回溯的标签搜索半径。太小会漏（一个长句里有 10+ 个金额），
# 太大会把上一段的「学费」借给本段的住宿费。
_LOOKBACK = 200


def to_text(html_text: str) -> str:
    """HTML → 纯文本（去 script/style/标签，压缩空白）。"""
    t = re.sub(r"(?is)<(script|style).*?</\1>", "", html_text or "")
    t = re.sub(r"<[^>]+>", " ", t)
    return html.unescape(re.sub(r"\s+", " ", t))


def _int(s: str) -> int | None:
    try:
        return int(s.replace(",", "").replace(" ", ""))
    except ValueError:
        return None


def _verdict(txt: str, pos: int) -> bool:
    """金额 `pos` 是否属于学费（最近标签判定）。"""
    head = txt[max(0, pos - _LOOKBACK):pos]
    mt = None
    for m in _LABEL_TUITION.finditer(head):
        mt = m
    mn = None
    for m in _LABEL_EXCLUDE.finditer(head):
        mn = m
    if mt is None and mn is None:
        return False
    if mn is None:
        return True
    if mt is None:
        return False
    return mt.start() > mn.start()


def extract_amounts(html_text: str) -> list[int]:
    """返回该章程中可判为学费的金额列表（已去重、升序、区间过滤）。"""
    txt = to_text(html_text)
    out: set[int] = set()

    for rx in (_P_UNIT_AFTER, _P_UNIT_BEFORE, _P_BARE):
        for m in rx.finditer(txt):
            v = _int(m.group(1))
            if v is None or not (FEE_MIN <= v <= FEE_MAX):
                continue
            if not _verdict(txt, m.start(1)):
                continue
            out.add(v)

    return sorted(out)
