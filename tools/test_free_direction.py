"""language/free 与 gender/free 抽取回归测试（Task #88，2026-12-08）。

守的是什么
----------
中文章程里「不限」的语序有两种：
  · 主语在前：`外语语种不限` / `男女比例不限`
  · **否定词在前**：`不限考生外语语种` / `无男女生比例限制` / `不设性别比例限制`
旧正则只认第一种，实测 742 篇章程的语种「不限」、842 篇的性别「不限」没入库
（含北航、中华女子学院、中央财经等大校）。

为什么这个缺陷「不危险但必须修」
----------------------------
free 方向漏抽不会误杀（漏了等于无约束），但会：
  ① 让 `charter_gate.py` 的「本校有无章程条款」判断失真；
  ② 压低覆盖率统计，掩盖真正的 restrict 缺口；
  ③ 详情页看不到「本校明确不限」这条正面信息。

真正的风险在**反向**：`英语专业不限外语语种` 是专业级放宽，
若写成 scope='all' 就会取消同校其它地方的校级 restrict → **误杀**。
所以本测试的重点不是「多抽到了几条」，而是这两条：
  · 否定词前置语序要抽到（正例）
  · 专业级 free 不许升成校级、restrict 句不许被 free 命中（反例）

运行
----
    python tools/test_free_direction.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "etl"))

from charter_extract import extract_clauses  # noqa: E402

FAILED: list[str] = []
PASSED = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASSED
    if cond:
        PASSED += 1
        print(f"ok    {name}")
    else:
        FAILED.append(name)
        print(f"FAIL  {name}  {detail}")


def free_of(sent: str, category: str) -> list[dict]:
    return [c for c in extract_clauses(sent)
            if c["category"] == category and c["operator"] == "free"]


# ---------------------------------------------------------------- 正例
# 否定词前置 —— 旧正则全部 0 命中，这是本次修复的主目标。
LANG_POSITIVE = [
    "各专业招生均不限考生外语语种",
    "学校各专业不限制外语语种",
    "学校专业不限制考生应试的外语语种",
    "其他专业不限语种",
    "各专业录取无外语语种限制",
    "外语语种无限制",
    "语种要求：不限",
    "语种要求: 不限",
    "学校各专业原则上不限考生应试外语语种",
    "不限制外语语种",
    "其余招生专业不限应试语种",
    "除英语专业外，其他专业不限语种",
    # ---- 2026-12-08 第二轮补的正例（实测真实章程原文）----
    # 语序：「专业」作量词出现在否定词**之前**
    "各类专业不限制外语语种",
    "学校录取专业不限制考生应试的外语语种",
    "所有普通高职（专科）专业外语语种不限",
    "所有专业外语语种不限",
    "所有专业不限语种",
    "专业语种不限",
    "招生专业不限外语语种",
    "本校各专业不限语种",
    # 「除 X 之外(的)专业…」句式（天津职业技术师范大学原文）
    "除英语之外的专业不限考生的应试外语语种",
    # 名词形式：「不设限制」
    "学院对报考语种不设限制",
    "对报考语种不设限制",
]
GEN_POSITIVE = [
    "各专业无男女生比例限制",
    "录取时无男女比例限制",
    "所有专业均不设男女生比例限制",
    "不设性别比例限制",
    "各专业不限制男女比例",
    "男女比例不限",
    "男女比例：不限",
    "学校各专业均不限男女生比例",
    "学校招生专业无男女生比例限制，无外语语种限制",
    "学校各专业招收不设定男女比例，应届生和往届生同等对待",
    # ---- 2026-12-08 第二轮补的正例 ----
    # 「均不作…限定」四字否定词（河北科技学院原文）
    "所有专业均不作男女比例限定",
    "所有专业均不作男女比例要求",
    "所有专业不作男女比例限制",
    # 名词形式「无要求」（南京工业大学/常州大学/南京邮电大学原文）
    "学校对录取新生的男女比例无要求",
    "男女比例无要求",
    # 顿号形式（吉林工程技术师范学院原文）
    "各专业男、女不限",
    "各专业男女不限",
    "全校各专业不限男女比例",
]

# ---------------------------------------------------------------- 反例
# ① 专业级 free：不许升成校级（否则会取消别处的校级 restrict → 误杀）
PROGRAM_LEVEL_FREE = [
    "英语专业不限外语语种",
    "翻译专业不限制考生语种",
    "商务英语专业不限考生外语语种",
    "护理学专业不限外语语种",
    "小学教育专业不限外语语种",
    "计算机科学与技术专业不限外语语种",
]
# ② restrict 句：free 一条都不许出（方向反了）
RESTRICT_SENTENCES = [
    "只招收外语语种为英语的考生",
    "外语语种限英语",
    "各招生专业只招外语语种为英语的考生",
    "助产专业只招女生",
    "其余各专业只招收女生",
    "学前教育专业只招女生",
    "学前教育专业限招女生",
    "只招收男生",
    "仅限男生报考",
    "护理学专业男女生不限",     # ★ 专业级 free，不许升校级
]
# ③ 教学语种：既不是 free 也不是 restrict
TEACHING_SENTENCES = [
    "公共外语课只开设英语、俄语、日语",
    "进校后外语学习语种为英语",
    "学生入学后学院外语教学只开设英语课程",
    # ★ 关键陷阱：「不限」与「教学」同句 —— 必须抽到 free（录取不限），
    #   但绝不能被 scope_gate 读成 restrict。这里只校验 free 侧。
]


def main() -> int:
    print("== 语种 free 正例（否定词前置）==")
    for s in LANG_POSITIVE:
        hits = free_of(s, "language")
        check(f"语种 free: {s}", len(hits) >= 1, f"got {len(hits)}")
        if hits:
            check(f"  → scope=all: {s}", all(h["scope"] == "all" for h in hits),
                  str([h["scope"] for h in hits]))
            check(f"  → value=不限: {s}", all(h["value"] == "不限" for h in hits),
                  str([h["value"] for h in hits]))

    print("\n== 性别 free 正例 ==")
    for s in GEN_POSITIVE:
        hits = free_of(s, "gender")
        check(f"性别 free: {s}", len(hits) >= 1, f"got {len(hits)}")

    print("\n== 反例：专业级 free 不许升校级 ==")
    for s in PROGRAM_LEVEL_FREE:
        hits = free_of(s, "language") + free_of(s, "gender")
        check(f"专业级 free 已拦截: {s}", not hits,
              f"误抽 {len(hits)} 条 → {[h['raw_text'][:30] for h in hits]}")

    print("\n== 反例：restrict 句不许被 free 命中 ==")
    for s in RESTRICT_SENTENCES:
        hits = free_of(s, "language") + free_of(s, "gender")
        check(f"restrict 句无 free: {s}", not hits, f"误抽 {len(hits)} 条")

    print("\n== 反例：教学语种不许被 free 命中 ==")
    for s in TEACHING_SENTENCES:
        hits = free_of(s, "language")
        check(f"教学语种无 free: {s}", not hits, f"误抽 {len(hits)} 条")

    print("\n== 全校量词必须放行 ==")
    # ★ 这些是**校级** free 的标准写法，守卫绝不能把它们当专业名拦掉。
    #   `学校录取专业` / `所有普通高职（专科）专业` 这两条是实测漏抽点。
    for q in ("其他专业", "其余专业", "各专业", "所有专业", "招生专业",
              "学校专业", "我校专业", "学院专业", "各类专业",
              "学校录取专业", "所有普通高职（专科）专业", "全校各专业"):
        s = f"{q}不限外语语种"
        hits = free_of(s, "language")
        check(f"量词放行: {q}", len(hits) >= 1, f"got {len(hits)}")

    print("\n== 守卫单测：专业名 vs 量词 ==")
    # 守卫的核心难点是「专业」二字的双重身份。这里直接对 _school_level_free 下断言，
    # 因为它一旦判错，方向就反了（专业级放宽升校级 → 误杀）。
    import re as _re

    from charter_extract import RULES, _school_level_free

    def _guard(sent: str, category: str) -> bool | None:
        rx = [r for r in RULES if r[0] == category and r[2] == "free"][0][1]
        m = rx.search(sent)
        return None if m is None else _school_level_free(sent, m)

    GUARD_CASES = [
        # (句子, 类别, 期望是不是校级)
        ("英语专业不限外语语种", "language", False),
        ("商务英语专业不限考生外语语种", "language", False),
        ("学校专业不限制考生应试的外语语种", "language", True),
        ("学校录取专业不限制考生应试的外语语种", "language", True),
        ("所有普通高职（专科）专业外语语种不限", "language", True),
        ("除英语专业外，其他专业不限语种", "language", True),
        ("除英语之外的专业不限考生的应试外语语种", "language", True),
        ("护理学专业男女生不限", "gender", False),
        ("所有专业均不作男女比例限定", "gender", True),
        ("各专业男、女不限", "gender", True),
    ]
    for sent, cat, expect in GUARD_CASES:
        got = _guard(sent, cat)
        check(f"守卫 {'校级' if expect else '专业级'}: {sent}", got is expect,
              f"got {got}")

    total = PASSED + len(FAILED)
    print(f"\n{'=' * 60}")
    if FAILED:
        print(f"✗ {len(FAILED)} / {total} 条断言失败")
        for f in FAILED:
            print(f"   - {f}")
        return 1
    print(f"✓ 全部 {total} 条断言通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
