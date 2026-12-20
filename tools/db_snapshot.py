#!/usr/bin/env python3
"""数据库快照 / 回滚工具（SQLite backup API，保证一致性）。

用法：
    python tools/db_snapshot.py create p0_frozen
    python tools/db_snapshot.py list
    python tools/db_snapshot.py restore data/snapshots/gaokao_xxx.db --yes

设计约束（2026-12-05 事故后新增）：
- 不使用 cp 直接复制正在使用的数据库；用 backup API。
- 快照同时写 manifest.json，记录巡检状态与关键表行数，便于发现"空表型"数据事故。
- restore 必须显式带 --yes，且恢复前自动生成当前库的 emergency 快照。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "gaokao.db"
SNAP_DIR = ROOT / "data" / "snapshots"

# 这些表曾在 2026-12-05 的 schema DROP 事故中被清空，且巡检因"空表无孤儿"漏报。
# 快照必须显式记录行数，任何一张为 0 都应视为事故。
WATCH_TABLES = [
    "admit_record",
    "core_program",
    "core_school",
    "core_subject_req",
    "core_program_subject",
    "school_charter",
    "charter_clause",
    "ref_employment_metric",
    "ref_major_outlook",
    "ref_occupation_salary",
    "ref_special_post",
    "ref_special_rule",
    "police_plan_quota",
    "military_plan_major",
    "school_plan_item",
    "school_plan_source",
    "ref_discipline_eval",
    "ref_school_metric",
    "ref_major_metric",
    "ref_school_reputation",
    "ref_discipline_reputation",
    "ref_first_class_major",
]
WATCH_VIEWS = ["v_program_risk", "v_charter_gate", "v_program_charter_gate",
               "v_school_profile", "v_school_employment", "v_special_gate_scope"]


def _counts(con: sqlite3.Connection) -> dict:
    out = {}
    for t in WATCH_TABLES + WATCH_VIEWS:
        try:
            out[t] = con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        except sqlite3.Error:
            out[t] = None
    out["_subject_req_by_version"] = {
        v: n for v, n in con.execute(
            "SELECT version, COUNT(*) FROM core_subject_req GROUP BY version")
    }
    return out


def create(label: str) -> None:
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = f"gaokao_{ts}_{label}"
    db_path = SNAP_DIR / f"{stem}.db"
    manifest_path = SNAP_DIR / f"{stem}.json"

    src = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    dst = sqlite3.connect(db_path)
    try:
        src.backup(dst)
        counts = _counts(dst)
    finally:
        dst.close()
        src.close()

    empty = [t for t in WATCH_TABLES if counts.get(t) == 0]
    manifest = {
        "label": label,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "db": str(db_path.relative_to(ROOT)),
        "source_db": str(DB.relative_to(ROOT)),
        "watch_empty_tables": empty,
        "counts": counts,
        "note": "2026-12-05 P0 冻结：事故前 5 张空表已从 bak_20271205_pre_xk_fix 恢复",
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                             encoding="utf-8")

    print(f"快照已创建: {db_path.relative_to(ROOT)}")
    print(f"清单已写入: {manifest_path.relative_to(ROOT)}")
    if empty:
        print(f"警告: 以下监控表行数为 0，请核实: {', '.join(empty)}", file=sys.stderr)
        sys.exit(2)
    print("监控表均非空，快照可用。")


def list_snapshots() -> None:
    if not SNAP_DIR.exists():
        print("尚无快照")
        return
    for p in sorted(SNAP_DIR.glob("gaokao_*.json")):
        m = json.loads(p.read_text(encoding="utf-8"))
        print(f"{p.stem} | {m['created_at']} | {m['db']} | empty={m['watch_empty_tables']}")


def restore(target: str, yes: bool) -> None:
    if not yes:
        print("拒绝执行：restore 必须显式带 --yes", file=sys.stderr)
        sys.exit(2)
    src_path = Path(target)
    if not src_path.exists():
        # 允许传入 manifest stem
        alt = SNAP_DIR / f"{target}.db"
        if alt.exists():
            src_path = alt
        else:
            print(f"找不到快照: {target}", file=sys.stderr)
            sys.exit(2)
    # 恢复前给当前库留一条退路
    create("emergency_before_restore")
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
    dst = sqlite3.connect(DB)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    print(f"已从 {src_path.name} 恢复到 {DB.relative_to(ROOT)}")


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("create")
    p.add_argument("label")
    sub.add_parser("list")
    p = sub.add_parser("restore")
    p.add_argument("target")
    p.add_argument("--yes", action="store_true")
    args = ap.parse_args()
    if args.cmd == "create":
        create(args.label)
    elif args.cmd == "list":
        list_snapshots()
    elif args.cmd == "restore":
        restore(args.target, args.yes)


if __name__ == "__main__":
    main()
