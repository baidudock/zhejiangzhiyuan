"""G-19 P0：把「重复回采」冗余行从 [QUARANTINED] 改为 [SUPERSEDED]。

不删行、不改数值、不改来源；只改 note 标记。覆盖 id 必须存在且未被隔离。
用法：python tools/employment_supersede_duplicates.py [--apply]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
ROLLBACK = ROOT / "data" / "employment" / "duplicate_supersede_rollback.json"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        """SELECT id, note FROM ref_major_employment
           WHERE note LIKE '%[QUARANTINED]%' AND note LIKE '%重复回采%' ORDER BY id"""
    ).fetchall()

    plan: list[dict] = []
    rejected: list[dict] = []
    for r in rows:
        note = r["note"] or ""
        m = re.search(r"id=(\d+)", note)
        cover_id = int(m.group(1)) if m else None
        cover = con.execute("SELECT id, note FROM ref_major_employment WHERE id=?", (cover_id,)).fetchone() if cover_id else None
        if not cover or "[QUARANTINED]" in (cover["note"] or ""):
            rejected.append({"id": r["id"], "reason": "cover_missing_or_quarantined", "cover_id": cover_id})
            continue
        base = note.replace("[QUARANTINED]", "").strip(" ；;")
        new_note = (base + f"；[SUPERSEDED] 重复回采冗余，已由 id={cover_id} 覆盖").strip(" ；;")
        plan.append({"id": r["id"], "cover_id": cover_id, "before": note, "after": new_note})

    print(f"重复回采隔离行 {len(rows)}；可改标记 {len(plan)}；拒收 {len(rejected)}")
    for x in rejected[:10]:
        print("  拒收", x)
    if rejected:
        raise SystemExit("存在拒收行，不写库")
    if not args.apply:
        print("dry-run：未写库。")
        return

    log = {
        "stamp": dt.datetime.now().strftime("%Y%m%d_%H%M%S"),
        "snapshot_label": "pre_employment_duplicate_supersede",
        "changes": plan,
    }
    try:
        con.execute("BEGIN")
        con.executemany("UPDATE ref_major_employment SET note=? WHERE id=?", [(p["after"], p["id"]) for p in plan])
        con.commit()
    except Exception:
        con.rollback()
        raise
    ROLLBACK.write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已改标记 {len(plan)} 行；回滚清单：{ROLLBACK.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
