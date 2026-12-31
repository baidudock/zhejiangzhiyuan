#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给浙财 2025 本科生 further_study_rate=22.66（metric 223）补 G-19 方案 B 口径标注。

背景（2026-12-31）：
  2026-12-24 拍板的 G-19 方案 B「离校快照境内升学率带 caliber_tag 标注放行」，
  同构两行：metric 216（2024 25.21，2026-12-24 已补标）与 metric 223
  （2025 22.66，2026-12-17 已按原件由合计 38.59 订正为境内升学 22.66，
  但漏了口径标注）。缺标注会让展示层把 8/31 离校快照当成年终值，与方案 B
  「不与年终值混排、不冒充年终口径」相悖，故补标。

只改 note（追加口径标注），不动值/来源/置信度；不删行、不降级。
用法：
  python tools/g19_caliber_tag_zzufe_2025.py --dry-run
  python tools/g19_caliber_tag_zzufe_2025.py --apply
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
METRIC_ID = 223
EXPECT = ("S4133011482", "further_study_rate", 2025, "本科生", 22.66)
TAG = "[CALIBER_TAG:离校快照(8/31)]"
ANNOT = ("[G-19方案B 口径补注 2026-12-31] 本值 22.66 系 2026-12-17 按校方原件对"
         "深造合计率 38.59 的指标语义订正（本科国内深造 940/4149≈22.66%）；"
         "其报告本科部分基础数据取自派遣库截至 2025-08-31（离校快照），"
         "按 2026-12-24 方案 B 与浙财 2024 25.21（metric 216）一致补注离校快照标注，"
         "不降级、不删库、不冒充年终值。")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    r = con.execute(
        "SELECT metric_id, school_id, metric_code, grad_year, level_scope, value_num,"
        " confidence, note FROM ref_employment_metric WHERE metric_id=?",
        (METRIC_ID,)).fetchone()
    if not r:
        print(f"✗ metric {METRIC_ID} 不存在")
        return 1
    got = (r["school_id"], r["metric_code"], r["grad_year"], r["level_scope"],
           round(float(r["value_num"]), 2))
    if got != EXPECT:
        print(f"✗ metric {METRIC_ID} 行状态不符：{got} ≠ {EXPECT}")
        return 1
    note = r["note"] or ""
    if TAG in note:
        print("已是带标注状态，无需补标。")
        return 0
    new_note = note.rstrip() + " " + TAG + " " + ANNOT
    print(f"metric {METRIC_ID} {r['level_scope']} {r['value_num']} confidence={r['confidence']}")
    print(f"  note 追加 {len(new_note) - len(note)} 字：{TAG} + 方案B补注")
    if not args.apply:
        print("[干跑] 未写入。确认后加 --apply。")
        return 0
    try:
        con.execute("BEGIN IMMEDIATE")
        cur = con.execute(
            "UPDATE ref_employment_metric SET note=? WHERE metric_id=? AND note=?",
            (new_note, METRIC_ID, note))
        if cur.rowcount != 1:
            con.rollback()
            print("✗ 乐观锁失败（note 已被并发修改），已回滚")
            return 1
        con.commit()
    except Exception:
        con.rollback()
        raise
    back = con.execute("SELECT note FROM ref_employment_metric WHERE metric_id=?",
                       (METRIC_ID,)).fetchone()["note"]
    ok = TAG in back and back == new_note
    print(f"读回验收：{'OK' if ok else 'FAIL'}")
    con.close()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
