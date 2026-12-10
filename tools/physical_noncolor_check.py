"""G-23r 非色觉校级体检规则的可判定性自检。

BB40/BB44 只能检查规则表本身（键合法、阈值不越界）；踩坑 #60 的教训是
「抓到 ≠ 用上」。本工具直接走 `physical_gate.judge()`，验证校规真的能落到
`cached_physical_gate`，且阈值边界方向正确：

  * 裸眼视力 4.7 < 4.8 → warn；4.9 ≥ 4.8 → pass
  * 男生身高 170cm 在 [170,185] 区间 → warn；190cm 超上限 → pass

「原则上不予录取」与「需满足身高要求」都只给 warn，不能做成 block。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "etl"))

from physical_gate import judge, load_school_rules  # noqa: E402

CASES = [
    ("PHYS-naked_eye_48=4.7", [("naked_eye_48", 4.7)],
     "2026-S4133013002-495e8d19", "warn", "naked_eye_48"),
    ("PHYS-naked_eye_48=4.9", [("naked_eye_48", 4.9)],
     "2026-S4133013002-495e8d19", "pass", None),
    ("PHYS-height_male=170", [("height_male", 170.0)],
     "2026-S4123010238-fd02b5d3", "warn", "height_male"),
    ("PHYS-height_male=190", [("height_male", 190.0)],
     "2026-S4123010238-fd02b5d3", "pass", None),
]


def main() -> int:
    con = sqlite3.connect(ROOT / "data" / "gaokao.db")
    ok = True

    school_rules = load_school_rules(con)
    keys = {k[2] for k in school_rules}
    need = {"height_male", "height_female", "naked_eye_48", "hepatitis_surface_antigen"}
    miss = need - keys
    print(f"校级规则 condition_key：{sorted(keys)}")
    if miss:
        print("  ✗ 缺少键：" + ",".join(sorted(miss)))
        ok = False

    for pid, conds, program, want, want_key in CASES:
        res = judge(con, pid, conds, [program])
        got = res[0]
        hit = got["decision"] == want and (
            want_key is None or any(want_key in r["rule_id"] for r in got["rules"]))
        print(f"  {'✓' if hit else '✗'} {pid}: {got['decision']} "
              f"rules={[r['rule_id'] for r in got['rules']]}")
        ok &= hit
        con.execute("DELETE FROM cached_physical_gate WHERE profile_id=?", (pid,))
        con.execute("DELETE FROM student_physical WHERE profile_id=?", (pid,))
    con.commit()
    con.close()
    print("结论：" + ("非色觉校规能判定且方向正确" if ok else "存在失效项"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
