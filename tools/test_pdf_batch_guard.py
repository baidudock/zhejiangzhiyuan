"""G-03f 写入侧批次守卫的定向测试（纯内存，不碰业务库）。

背景：2023–2025《投档及专业录取情况》册里 14,516 条记录被标成
`source='official_pdf', batch='一段'`，实测全部是二段数据；数据侧已清，
但写入侧 `etl/sources.py` / `etl/admit_detail.py` 若不修，重跑就会灌回。

两道守卫：
  1. sources.demote_seg1_below_line —— 段线守卫（14,447/14,516）
  2. admit_detail.twin_seg2_exists  —— 同值二段行守卫（69/14,516）
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "etl"))

from etl import sources, admit_detail  # noqa: E402

OK = FAIL = 0


def check(name: str, got, want) -> None:
    global OK, FAIL
    if got == want:
        OK += 1
        print(f"  ok    {name}: {got}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}: got={got!r} want={want!r}")


def main() -> int:
    print("[1] 段线守卫 sources.demote_seg1_below_line")
    # 只招二段的专科：书上只印一列 466 分，2023 一段线 488
    r = {"s1_min": 466, "s1_rank": 196406, "s2_min": None, "s2_rank": None}
    check("低于一段线 → 降级", sources.demote_seg1_below_line(r, 488), True)
    check("  值移到 s2", (r["s1_min"], r["s2_min"], r["s2_rank"]),
          (None, 466, 196406))
    check("  再跑一次幂等", sources.demote_seg1_below_line(r, 488), False)

    # 真一段+二段并列（温州医科大学 临床药学 2025）
    r2 = {"s1_min": 596, "s1_rank": 55972, "s2_min": 580, "s2_rank": 75732}
    check("一段高于线且有 s2 → 不动",
          sources.demote_seg1_below_line(r2, 490), False)
    check("  一段值保留", r2["s1_min"], 596)

    # 高于一段线但只印一列：段线守卫管不了，交给同值守卫
    r3 = {"s1_min": 512, "s1_rank": 90000, "s2_min": None, "s2_rank": None}
    check("高于一段线 → 不降级", sources.demote_seg1_below_line(r3, 490), False)

    r4 = {"s1_min": 466, "s1_rank": 196406, "s2_min": None, "s2_rank": None}
    check("无段线常量 → 不动", sources.demote_seg1_below_line(r4, None), False)

    print("\n[2] 同值守卫 admit_detail.twin_seg2_exists")
    con = sqlite3.connect(":memory:")
    con.execute("""CREATE TABLE admit_record (
        record_id INTEGER PRIMARY KEY, year INTEGER, program_id TEXT,
        batch TEXT, min_score INTEGER, min_rank INTEGER)""")
    con.executemany(
        "INSERT INTO admit_record(year,program_id,batch,min_score,min_rank)"
        " VALUES(?,?,?,?,?)",
        [(2023, "P1", "二段", 466, 196406),
         (2025, "P2", "二段", 512, None),
         (2023, "P3", "一段", 466, 196406)])

    check("同校同年同专业同分同位 → 拦",
          admit_detail.twin_seg2_exists(con, 2023, "P1", 466, 196406), True)
    check("位次不同 → 放行",
          admit_detail.twin_seg2_exists(con, 2023, "P1", 466, 99999), False)
    check("NULL 位次安全比较 → 拦",
          admit_detail.twin_seg2_exists(con, 2025, "P2", 512, None), True)
    check("只有一段行 → 放行",
          admit_detail.twin_seg2_exists(con, 2023, "P3", 466, 196406), False)
    check("不同年份 → 放行",
          admit_detail.twin_seg2_exists(con, 2024, "P1", 466, 196406), False)

    print("\n[3] 段线常量与 build.CONTROL_LINES 一致")
    from etl import build
    for yr, val in sorted(sources.SEG1_LINE.items()):
        check(f"{yr} 一段线", build.CONTROL_LINES[yr]["一段线"], val)

    print("\n" + "=" * 56)
    print(f"{'✓ 全部通过' if not FAIL else f'✗ 失败 {FAIL} 项'}"
          f"（{OK + FAIL} 条断言）")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
