#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按 2026-12-31 补闸审计 A 桶清单隔离就业指标（默认干跑，--apply 才写库）。

前置（受保护写库七步）：
  python tools/employment_regate_db_audit.py --md     # 产出 A/B/C 分桶清单
  python tools/db_snapshot.py create pre_emp_quarantine_a
  python tools/employment_quarantine_regate_a.py              # 干跑（只读 + SHA-256 不变）
  python tools/employment_quarantine_regate_a.py --apply      # 拍板后执行
  python tools/employment_quarantine_regate_a.py --check      # 只读核验落库结果

做法与 tools/quarantine_employment_rate_cutoff.py 一致：不删行，confidence→low，
note 前置 [QUARANTINED] 并保留原 confidence，便于按快照/逐行精确回滚。

写库保护（--apply）：
  · 必须存在晚于审计清单生成时间的一致性快照，否则拒绝写库；
  · 逐行核对 metric_code/grad_year/level_scope/value_num 与审计清单一致；
  · 单事务 BEGIN IMMEDIATE，每行 UPDATE rowcount == 1，异常整体 ROLLBACK；
  · 全量读回：待隔离行 confidence='low' 且 note 以 [QUARANTINED] 开头；
    其余行内容指纹不变、总行数不变，才 COMMIT。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
AUDIT = ROOT / "data" / "employment" / "regate_db_audit_20261231.json"
SNAPSHOTS = ROOT / "data" / "snapshots"
MARK = "[QUARANTINED]"
REASON = "非年终/分项/口径违规（2026-12-31 补闸审计 A 桶）"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def connect(db: Path, readonly: bool) -> sqlite3.Connection:
    if readonly:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    else:
        con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    return con


def fingerprint_untouched(con: sqlite3.Connection, todo_ids: set[int]) -> tuple[str, int]:
    """A 桶待隔离行之外全部行的逐列内容指纹 + 总行数（抗 WAL 检查点漂移）。"""
    cols = [r[1] for r in con.execute("PRAGMA table_info(ref_employment_metric)")]
    sel = ", ".join(f"coalesce(CAST(\"{c}\" AS TEXT), '')" for c in cols)
    h = hashlib.sha256()
    total = 0
    for row in con.execute(f"SELECT metric_id, {sel} FROM ref_employment_metric ORDER BY metric_id"):
        total += 1
        if row["metric_id"] in todo_ids:
            continue
        h.update(("\x1f".join(str(x) for x in row) + "\n").encode("utf-8"))
    return h.hexdigest(), total


def plan_todo(con: sqlite3.Connection, a_rows: list[dict]) -> list[tuple[sqlite3.Row, str]]:
    todo: list[tuple[sqlite3.Row, str]] = []
    for x in a_rows:
        r = con.execute(
            "SELECT metric_id, school_id, metric_code, grad_year, level_scope, value_num,"
            " confidence, note FROM ref_employment_metric WHERE metric_id=?",
            (x["metric_id"],)).fetchone()
        if not r:
            raise ValueError(f"metric {x['metric_id']} 不存在")
        if (r["metric_code"], r["grad_year"], r["level_scope"], round(float(r["value_num"]), 2)) != (
                x["metric_code"], x["grad_year"], x["level_scope"], round(float(x["value"]), 2)):
            raise ValueError(f"metric {x['metric_id']} 行状态与审计清单不符")
        if MARK in (r["note"] or "") or r["confidence"] == "low":
            print(f"· metric {x['metric_id']} 已隔离，跳过")
            continue
        todo.append((r, x["verdict"]))
    return todo


def snapshot_ok(generated_at: str, snapshots: Path) -> Path | None:
    """要求存在晚于审计清单生成时间的一致性快照（mtime 容差 5 秒）。"""
    try:
        t0 = datetime.fromisoformat(generated_at).timestamp() - 5
    except ValueError:
        return None
    cands = [p for p in snapshots.glob("*.db") if p.is_file() and p.stat().st_mtime >= t0]
    return max(cands, key=lambda p: p.stat().st_mtime) if cands else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--check", action="store_true", help="只读核验 A 桶已全部隔离")
    ap.add_argument("--db", type=Path, default=DB, help="数据库路径（默认活库）")
    ap.add_argument("--audit", type=Path, default=AUDIT, help="审计清单 JSON 路径")
    ap.add_argument("--snapshots", type=Path, default=SNAPSHOTS, help="快照目录")
    args = ap.parse_args()

    audit = json.loads(args.audit.read_text(encoding="utf-8"))
    a_rows = audit["buckets"]["A"]
    con = connect(args.db, readonly=not args.apply)
    try:
        try:
            todo = plan_todo(con, a_rows)
        except ValueError as e:
            print(f"FAIL {e}")
            return 1
        print(f"A 桶 {len(a_rows)} 行，待隔离 {len(todo)} 行")
        if not args.apply:
            before = sha256_file(args.db)
            for r, why in todo:
                print(f"  #{r['metric_id']:>3} {r['metric_code']:<22}{r['grad_year']} {r['level_scope']:<4}"
                      f"{r['value_num']:>7} | {why[:60]}")
            if args.check:
                if todo:
                    print(f"FAIL --check：A 桶仍有 {len(todo)} 行未隔离")
                    return 1
                print(f"PASS --check：A 桶 {len(a_rows)} 行均已隔离（confidence=low + {MARK}）")
                return 0
            after = sha256_file(args.db)
            ok_sha = before == after
            print(f"[干跑] 未写入；主库 SHA-256 前后{'一致' if ok_sha else '不一致'}：{before[:16]}")
            return 0 if ok_sha else 1

        snap = snapshot_ok(audit.get("generated_at", ""), args.snapshots)
        if not snap:
            print("FAIL 缺少晚于审计清单的一致性快照，拒绝写库；"
                  "先执行 python tools/db_snapshot.py create pre_emp_quarantine_a")
            return 1
        print(f"写前快照：{snap.name}")

        todo_ids = {r["metric_id"] for r, _ in todo}
        fp_before, total_before = fingerprint_untouched(con, todo_ids)
        try:
            con.execute("BEGIN IMMEDIATE")
            for r, why in todo:
                note = r["note"] or ""
                new_note = f"{MARK} 原confidence={r['confidence']}；{REASON}：{why}。{note}"
                cur = con.execute("UPDATE ref_employment_metric SET confidence='low', note=?"
                                  " WHERE metric_id=?", (new_note, r["metric_id"]))
                if cur.rowcount != 1:
                    raise RuntimeError(f"metric {r['metric_id']} 更新 rowcount={cur.rowcount}")
            fp_after, total_after = fingerprint_untouched(con, todo_ids)
            if fp_after != fp_before or total_after != total_before:
                raise RuntimeError("其余行指纹或总行数发生变化")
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
        total = con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
        fp_post, total_post = fingerprint_untouched(con, todo_ids)
        ok_all = bad == 0 and total == total_before and fp_post == fp_before
        print(f"已隔离 {len(todo)} 行；读回失败 {bad}；总行数 {total}（不变={total == total_before}）；"
              f"其余行指纹不变={fp_post == fp_before}；ACTIVE 行 {active}")
        return 0 if ok_all else 1
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
