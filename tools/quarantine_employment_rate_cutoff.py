"""隔离 employment_rate 分支补齐三道日期判据后命中的 3 条 ACTIVE 值。

2026-12-18 用户拍板「全部补齐 + 隔离 3 条」：
  1. metric 95  浙大城市学院 2024 59.30 —— 原文是「单位就业率」分项
     （总体毕业去向落实率 94.06%），不是总体就业率；
  2. metric 135 浙江宇翔职业技术学院 2024 97.43 —— 原文「截至2024年12月26日」
     快照，不是年终口径；
  3. metric 369 浙江财经大学东方学院 2025 91.70 —— 原文「截至8月底初次就业率」，
     初次口径。

做法与 `tools/employment_quarantine_huaue.py` 一致：不删行，confidence→low，
note 前置 [QUARANTINED] 并保留原 confidence 便于精确回滚。
默认 dry-run；`--apply` 才写库。写库前请先 `tools/db_snapshot.py create`。
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
MARK = "[QUARANTINED]"
REASON = "非年终/非总体口径（2026-12-18 补齐 employment_rate 三道日期判据）"

# (metric_id, 期望 school_id, 期望 grad_year, 期望值, 具体原因)
TARGETS = [
    (95, "S4133013021", 2024, 59.3, "原文为「单位就业率」分项，总体落实率 94.06%"),
    (135, "S4133014703", 2024, 97.43, "原文截至 2024年12月26日，非年终口径"),
    (369, "S4133013294", 2025, 91.7, "原文截至 8 月底「初次」就业率，非年终口径"),
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    todo = []
    for mid, sid, gy, val, why in TARGETS:
        r = con.execute(
            "SELECT metric_id, school_id, grad_year, metric_code, value_num,"
            " confidence, note FROM ref_employment_metric WHERE metric_id=?",
            (mid,)).fetchone()
        if not r:
            print(f"✗ metric {mid} 不存在")
            return 1
        if (r["school_id"], r["grad_year"], r["value_num"]) != (sid, gy, val):
            print(f"✗ metric {mid} 与预期不符：{r['school_id']}/{r['grad_year']}/"
                  f"{r['value_num']}")
            return 1
        if MARK in (r["note"] or ""):
            print(f"· metric {mid} 已隔离，跳过")
            continue
        todo.append((r, why))
        print(f"待隔离 metric {mid} {r['school_id']} {r['grad_year']} "
              f"{r['value_num']} | {why}")

    print(f"待隔离 {len(todo)} 行")
    if not args.apply:
        print("[DRY-RUN] 未修改任何数据。加 --apply 执行。")
        return 0

    with con:
        for r, why in todo:
            note = r["note"] or ""
            new_note = f"{MARK} 原confidence={r['confidence']}；{REASON}：{why}。{note}"
            con.execute(
                "UPDATE ref_employment_metric SET confidence='low', note=?"
                " WHERE metric_id=?", (new_note, r["metric_id"]))
    # 读回验收
    bad = 0
    for r, _ in todo:
        back = con.execute(
            "SELECT confidence, note FROM ref_employment_metric WHERE metric_id=?",
            (r["metric_id"],)).fetchone()
        if back["confidence"] != "low" or MARK not in (back["note"] or ""):
            print(f"✗ 读回失败 metric {r['metric_id']}")
            bad += 1
    live = con.execute(
        "SELECT COUNT(*) FROM ref_employment_metric WHERE metric_code='employment_rate'"
        " AND coalesce(note,'') NOT LIKE '%[QUARANTINED]%'"
        " AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'").fetchone()[0]
    print(f"已隔离 {len(todo)} 行；读回失败 {bad}；employment_rate ACTIVE 现 {live} 条")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
