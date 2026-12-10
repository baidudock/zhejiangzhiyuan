"""学费闸门口径的回归测试（Task #85）。

    python tools/test_tuition_gate.py

核心不变量：
  1. 章程原文串（`school_tuition`，GROUP_CONCAT）**绝不参与闸门比较** ——
     里面混着住宿费/奖助/暖气费，实测 186 校年取错。
  2. 闸门只读专业级数值 `tuition` 或清洗后的 `school_fee_range.tuition_lo`。
  3. 没有清洗值 → 学费未知（只提示），不拿脏串硬算。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from etl.volunteer_pool import _to_float, preference_check, Profile  # noqa: E402

# 真实语料（库内 charter_clause.value / school_fee_range）
CASES: list[tuple[str, object, float | None]] = [
    ("章程原文串（必须拒绝）", "500元/年; 18000元/年", None),
    ("章程原文串（多档，必须拒绝）", "6000元/年; 800元/年; 15000元/年", None),
    ("章程原文串（单档带单位，必须拒绝）", "6000元/年", None),
    ("专业级纯数字", 5460, 5460.0),
    ("清洗后校级下沿（int）", 18000, 18000.0),
    ("清洗后校级下沿（数字字符串）", "3500", 3500.0),
    ("空值", None, None),
    ("空字符串", "", None),
]


def main() -> int:
    failed = 0
    for name, raw, expect in CASES:
        got = _to_float(raw)
        if got != expect:
            failed += 1
            print(f"FAIL  {name}: _to_float({raw!r}) = {got}, 期望 {expect}")
        else:
            print(f"ok    {name}: {got}")

    # 闸门行为：脏串不能因「取到 500」而放行
    p = Profile(year=2026, segment="一段", rank_c=10000,
                subjects=("物理", "化学", "生物"), language="英语",
                tuition_cap=3000)
    ok, why, flags = preference_check(
        p, "承德护理职业学院", "护理", "本科", None)
    if not ok or why:
        failed += 1
        print(f"FAIL  未知学费不应硬拦: ok={ok} why={why}")
    else:
        print("ok    未知学费 → 放行 + TUITION_UNKNOWN 提示")
    if "TUITION_UNKNOWN" not in flags:
        failed += 1
        print(f"FAIL  未知学费缺提示: {flags}")
    else:
        print(f"ok    提示已生成: {flags}")

    ok, why, flags = preference_check(
        p, "某校", "护理", "本科", 18000.0)
    if ok or "TUITION_CAP" not in why:
        failed += 1
        print(f"FAIL  18,000 学费超 3,000 预算应拦: ok={ok} why={why}")
    else:
        print(f"ok    超限拦截: {why}")

    print()
    if failed:
        print(f"✗ {failed} 条断言未通过")
        return 1
    print(f"✓ 全部 {len(CASES) + 3} 条断言通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
