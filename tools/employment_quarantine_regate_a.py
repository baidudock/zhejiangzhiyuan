#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按 2026-12-31 补闸审计 A 桶清单隔离就业指标（默认干跑，--apply 才写库）。

前置：
  python tools/employment_regate_db_audit.py --md     # 产出 A/B/C 分桶清单
  python tools/db_snapshot.py create pre_emp_quarantine_a
  python tools/employment_quarantine_regate_a.py              # 干跑
  python tools/employment_quarantine_regate_a.py --apply      # 拍板后执行

做法与 tools/quarantine_employment_rate_cutoff.py 一致：不删行，confidence→low，
note 前置 [QUARANTINED] 并保留原 confidence，便于按快照/逐行精确回滚。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
AUDIT = ROOT / "data" / "employment" / "regate_db_audit_20261231.json"
MARK = "[QUARANTINED]"
REASON = "非年终/分项/口径违规（2026-12-31 补闸审计 A 桶）"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    a_rows = audit["buckets"]["A"]
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    todo: list[tuple[sqlite3.Row, str]] = []
    for x in a_rows:
        r = con.execute(
            "SELECT metric_id, school_id, metric_code, grad_year, level_scope, value_num,"
            " confidence, note FROM ref_employment_metric WHERE metric_id=?",
            (x["metric_id"],)).fetchone()
        if not r:
            print(f"✗ metric {x['metric_id']} 不存在")
            return 1
        if (r["metric_code"], r["grad_year"], r["level_scope"], round(float(r["value_num"]), 2)) != (
                x["metric_code"], x["grad_year"], x["level_scope"], round(float(x["value"]), 2)):
            print(f"✗ metric {x['metric_id']} 行状态与审计清单不符")
            return 1
        if MARK in (r["note"] or "") or r["confidence"] == "low":
            print(f"· metric {x['metric_id']} 已隔离，跳过")
            continue
        todo.append((r, x["verdict"]))

    print(f"A 桶 {len(a_rows)} 行，待隔离 {len(todo)} 行")
    for r, why in todo:
        print(f"  #{r['metric_id']:>3} {r['metric_code']:<22}{r['grad_year']} {r['level_scope']:<4}"
              f"{r['value_num']:>7} | {why[:60]}")

    if not args.apply:
        print("[干跑] 未写入。拍板后加 --apply。")
        return 0

    try:
        con.execute("BEGIN IMMEDIATE")
        for r, why in todo:
            note = r["note"] or ""
            new_note = f"{MARK} 原confidence={r['confidence']}；{REASON}：{why}。{note}"
            con.execute("UPDATE ref_employment_metric SET confidence='low', note=?"
                        " WHERE metric_id=?", (new_note, r["metric_id"]))
        con.commit()
    except Exception:
        con.rollback()
        raise

    bad = 0
    for r, _ in todo:
        back = con.execute("SELECT confidence, note FROM ref_employment_metric WHERE metric_id=?",
                           (r["metric_id"],)).fetchone()
        if back["confidence"] != "low" or not (back["note"] or "").startswith(MARK):
            bad += 1
    active = con.execute(
        "SELECT COUNT(*) FROM ref_employment_metric WHERE confidence<>'low'").fetchone()[0]
    print(f"已隔离 {len(todo)} 行；读回失败 {bad}；ACTIVE 行 {active}")
    con.close()
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
