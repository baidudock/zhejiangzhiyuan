"""口语化简称校名识别（浙工大 / 杭电 / 浙师大 …），只映射库内真实院校。

口径
----
1. 所有别名都在运行时校验：目标规范校名必须已存在于 `info_ai.school_index()`
   （即活库 `core_school` / `core_school_alias` 中的真实院校），否则丢弃；
   绝不凭空造校、绝不把简称指到不存在的学校。
2. 按「长名优先、互不重叠」的区间匹配：出现在「东南大学」里的「南大」会被
   「东南大学」先消费，不会误判成南京大学；「浙江大学」里的「浙大」同理。
3. 只收录无歧义的常见简称；「海大 / 交大 / 南航 / 山大 / 湖大 / 中南」等
   多校共用或易与地名混淆的简称**刻意不收**，避免错配。

供 `info_ai.school_index()` / `detect_intent()` 与 `parent_evidence.find_school(s)()`
共用，使家长问答、信息中心、多校对比都能识别口语简称。
"""
from __future__ import annotations

from typing import Any

# 别名 → 活库规范校名（运行时逐条校验；未收录的简称见模块说明）
CURATED: dict[str, str] = {
    # --- 浙江高校 ---
    "浙大": "浙江大学",
    "浙工大": "浙江工业大学",
    "杭电": "杭州电子科技大学",
    "浙师大": "浙江师范大学",
    "浙理工": "浙江理工大学",
    "浙财大": "浙江财经大学",
    "浙工商": "浙江工商大学",
    "浙农林": "浙江农林大学",
    "浙海大": "浙江海洋大学",
    "浙中医大": "浙江中医药大学",
    "杭师大": "杭州师范大学",
    "杭医": "杭州医学院",
    "温医大": "温州医科大学",
    "温大": "温州大学",
    "宁大": "宁波大学",
    "宁工": "宁波工程学院",
    "浙科大": "浙江科技大学",
    "浙外": "浙江外国语学院",
    "浙传": "浙江传媒学院",
    "中量大": "中国计量大学",
    "计量大学": "中国计量大学",
    "浙警院": "浙江警察学院",
    "宁诺": "宁波诺丁汉大学",
    "温肯": "温州肯恩大学",
    "浙建院": "浙江建设职业技术学院",
    "浙经院": "浙江经济职业技术学院",
    "浙金院": "浙江金融职业学院",
    "宁职院": "宁波职业技术学院",
    "温职院": "温州职业技术学院",
    # --- 全国高频高校 ---
    "国科大": "中国科学院大学",
    "中科大": "中国科学技术大学",
    "上交": "上海交通大学",
    "上交大": "上海交通大学",
    "西交": "西安交通大学",
    "西交大": "西安交通大学",
    "北交": "北京交通大学",
    "北交大": "北京交通大学",
    "复旦": "复旦大学",
    "同济": "同济大学",
    "华师大": "华东师范大学",
    "上财": "上海财经大学",
    "南大": "南京大学",
    "武大": "武汉大学",
    "华科": "华中科技大学",
    "中大": "中山大学",
    "哈工大": "哈尔滨工业大学",
    "北航": "北京航空航天大学",
    "北理": "北京理工大学",
    "西工大": "西北工业大学",
    "电子科大": "电子科技大学",
    "成电": "电子科技大学",
    "重大": "重庆大学",
    "川大": "四川大学",
    "天大": "天津大学",
    "南开": "南开大学",
    "厦大": "厦门大学",
    "吉大": "吉林大学",
    "大工": "大连理工大学",
    "兰大": "兰州大学",
    "郑大": "郑州大学",
    "合工大": "合肥工业大学",
    "安大": "安徽大学",
    "福大": "福州大学",
    "南理工": "南京理工大学",
    "河海": "河海大学",
    "苏大": "苏州大学",
    "南师大": "南京师范大学",
    "南财": "南京财经大学",
    "南审": "南京审计大学",
    "南医大": "南京医科大学",
    "华理": "华东理工大学",
    "上理": "上海理工大学",
    "东华": "东华大学",
}

# 刻意不收的多义简称（留档说明，避免后续会话重复加入）
AMBIGUOUS = ("海大", "交大", "南航", "山大", "湖大", "中南", "江南",
             "东南", "浙农大", "计量", "工大", "师大", "财大", "理工", "上大")


def build_alias_index(names: dict[str, str], *, skip_existing: bool = True) -> dict[str, str]:
    """返回 `简称 → school_id`：只保留目标校名在活库索引中存在且不冲突的条目。

    `skip_existing=True` 供 `school_index()` 并入索引（库内同名规范校名优先）；
    `resolve_in_question()` 用 `False` 读出别名映射，再由长名优先消歧。
    """
    out: dict[str, str] = {}
    for alias, canonical in CURATED.items():
        sid = names.get(canonical)
        if not sid:
            continue
        # 已有同名规范校名/旧称时以库内为准，不覆盖
        if skip_existing and alias in names:
            continue
        prev = out.get(alias)
        if prev and prev != sid:
            continue
        out[alias] = sid
    return out


def _canonicals_of(names: dict[str, str], canonical: dict[str, str] | None) -> dict[str, str]:
    if canonical:
        return canonical
    # 回退：优先取 CURATED 的目标规范名
    rev: dict[str, str] = {}
    for target in CURATED.values():
        sid = names.get(target)
        if sid:
            rev.setdefault(sid, target)
    return rev


def resolve_in_question(
    question: str,
    names: dict[str, str],
    canonical: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """在问句中按「长名优先、互不重叠」识别院校（含简称与更名旧称）。

    返回按出现顺序排列的 `[{start, end, matched, canonical, school_id, is_alias}]`。
    """
    q = question or ""
    if not q:
        return []
    canon = _canonicals_of(names, canonical)
    alias_map = build_alias_index(names, skip_existing=False)
    keys: dict[str, tuple[str, str, bool]] = {}
    for nm, sid in names.items():
        nm = (nm or "").strip()
        if len(nm) >= 4:
            keys[nm] = (sid, canon.get(sid, nm), False)
    for alias, sid in alias_map.items():
        keys[alias] = (sid, canon.get(sid, alias), True)
    consumed: list[tuple[int, int]] = []
    hits: list[tuple[int, int, str, tuple[str, str, bool]]] = []
    for key in sorted(keys, key=len, reverse=True):
        sid, cname, is_alias = keys[key]
        start = 0
        while True:
            i = q.find(key, start)
            if i < 0:
                break
            j = i + len(key)
            # 短简称后紧接「学」往往是「上大学」这类普通词，不是校名
            if is_alias and len(key) <= 3 and key.endswith("大") and q[j:j + 1] == "学":
                start = i + 1
                continue
            if not any(not (j <= a or i >= b) for a, b in consumed):
                consumed.append((i, j))
                hits.append((i, j, key, (sid, cname, is_alias)))
            start = j
    hits.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, j, key, (sid, cname, is_alias) in hits:
        if sid in seen:
            continue
        seen.add(sid)
        out.append({"start": i, "end": j, "matched": key,
                    "canonical": cname, "school_id": sid, "is_alias": is_alias})
    return out
