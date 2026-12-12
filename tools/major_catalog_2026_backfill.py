#!/usr/bin/env python3
"""Backfill category / major_class on existing core_major rows from the 2026 catalog.

Design constraints
------------------
* Join key is the exact ``core_major.name`` matching an official catalog name.
  core_major has no code column, so no fuzzy matching and no code invention.
* Only rows where the target column is currently NULL are touched. Existing
  values are never overwritten, rows are never deleted or renamed, and
  ``major_id`` is never changed (downstream refs depend on it).
* Names that are not in the official undergraduate catalog (vocational
  ``…技术`` names, ``…类`` enrollment categories, 试验班) are left NULL and
  counted explicitly. The catalog only covers 本科专业, so filling them from it
  would be fabrication.
* Default mode is dry-run. ``--apply`` creates a snapshot before writing.
* Every write is recorded in a rollback sidecar so the change is reversible.

Usage:
    python tools/major_catalog_2026_backfill.py
    python tools/major_catalog_2026_backfill.py --apply
"""
from __future__ import annotations

import argparse
import collections
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from db_snapshot import create as create_snapshot  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
SIDECAR = ROOT / "data" / "registry" / "major_catalog_2026_import.json"
ROLLBACK = ROOT / "data" / "registry" / "major_catalog_2026_backfill.json"

SNAPSHOT_LABEL = "pre_major_catalog_backfill"
SOURCE = "教育部《普通高等学校本科专业目录(2026)》"


def load_official() -> dict[str, dict[str, Any]]:
    rows = json.loads(SIDECAR.read_text(encoding="utf-8"))["rows"]
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        name = r["name"]
        if name in out:
            raise SystemExit(f"官方目录规范名重复：{name}")
        if not r.get("category") or not r.get("major_class"):
            raise SystemExit(f"官方目录行缺门类/专业类：{name}")
        out[name] = r
    return out


def plan(con: sqlite3.Connection, official: dict[str, dict[str, Any]]) -> dict[str, Any]:
    rows = list(
        con.execute(
            "SELECT major_id, name, category, major_class FROM core_major"
        )
    )
    todo: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    unmapped = collections.Counter()
    for major_id, name, cat, cls in rows:
        off = official.get(name)
        if off is None:
            unmapped[name] += 1
            continue
        if cat is not None and cat != off["category"]:
            conflicts.append(
                {"major_id": major_id, "name": name, "field": "category",
                 "db": cat, "official": off["category"]}
            )
        if cls is not None and cls != off["major_class"]:
            conflicts.append(
                {"major_id": major_id, "name": name, "field": "major_class",
                 "db": cls, "official": off["major_class"]}
            )
        set_cat = off["category"] if cat is None else None
        set_cls = off["major_class"] if cls is None else None
        if set_cat is None and set_cls is None:
            continue
        todo.append(
            {
                "major_id": major_id,
                "name": name,
                "code": off["code"],
                "old_category": cat,
                "old_major_class": cls,
                "category": set_cat,
                "major_class": set_cls,
            }
        )
    return {
        "rows_total": len(rows),
        "todo": todo,
        "conflicts": conflicts,
        "unmapped_rows": sum(unmapped.values()),
        "unmapped_names": len(unmapped),
    }


def summarise(p: dict[str, Any]) -> str:
    lines = [
        f"core_major 行数：{p['rows_total']}",
        f"待回填行：{len(p['todo'])}（distinct name {len({t['name'] for t in p['todo']})}）",
        f"既有值冲突：{len(p['conflicts'])}",
        f"目录外名称：{p['unmapped_names']} 个 / {p['unmapped_rows']} 行（保持 NULL）",
    ]
    if p["conflicts"]:
        for c in p["conflicts"][:10]:
            lines.append(
                f"  ! {c['major_id']} {c['name']} {c['field']}: "
                f"db={c['db']} 官方={c['official']}"
            )
    return "\n".join(lines)


def apply(p: dict[str, Any]) -> dict[str, Any]:
    create_snapshot(SNAPSHOT_LABEL)
    con = sqlite3.connect(DB)
    updated_cat = updated_cls = 0
    try:
        con.execute("BEGIN IMMEDIATE")
        for t in p["todo"]:
            if t["category"] is not None:
                cur = con.execute(
                    "UPDATE core_major SET category=? "
                    "WHERE major_id=? AND category IS NULL",
                    (t["category"], t["major_id"]),
                )
                updated_cat += cur.rowcount
            if t["major_class"] is not None:
                cur = con.execute(
                    "UPDATE core_major SET major_class=? "
                    "WHERE major_id=? AND major_class IS NULL",
                    (t["major_class"], t["major_id"]),
                )
                updated_cls += cur.rowcount
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    leftover = list(
        sqlite3.connect(f"file:{DB}?mode=ro", uri=True).execute(
            "SELECT COUNT(*) FROM core_major WHERE category IS NULL "
            "OR major_class IS NULL"
        )
    )[0][0]

    payload = {
        "applied_at": datetime.now().isoformat(timespec="seconds"),
        "snapshot_label": SNAPSHOT_LABEL,
        "source": SOURCE,
        "sidecar": str(SIDECAR.relative_to(ROOT)).replace("\\", "/"),
        "updated_rows": len(p["todo"]),
        "updated_category_cells": updated_cat,
        "updated_major_class_cells": updated_cls,
        "unmapped_rows_left_null": p["unmapped_rows"],
        "unmapped_names_left_null": p["unmapped_names"],
        "null_after": leftover,
        "conflicts": p["conflicts"],
        "rollback": (
            "回填只写原本为 NULL 的 category/major_class。"
            "回滚：按本文件 rows[].old_* 把对应单元格改回 NULL，"
            "或直接恢复 snapshot_label 指向的快照。"
        ),
        "rows": p["todo"],
    }
    ROLLBACK.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return payload


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写库（默认只预演）")
    args = ap.parse_args()

    official = load_official()
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        p = plan(con, official)
    finally:
        con.close()

    print(f"官方目录规范名：{len(official)}")
    print(summarise(p))
    if p["conflicts"]:
        print("\n存在既有值冲突，拒绝写入。请人工核对后再执行。")
        return 2

    if not args.apply:
        print("\n[dry-run] 未写库。确认无误后加 --apply。")
        for t in p["todo"][:5]:
            print(f"  例 {t['major_id']} {t['name']} -> {t['category']} / {t['major_class']}")
        return 0

    if not p["todo"]:
        print("\n无待回填行，幂等退出。")
        return 0

    payload = apply(p)
    print(
        f"\n已回填 {payload['updated_rows']} 行："
        f"category {payload['updated_category_cells']} 格 / "
        f"major_class {payload['updated_major_class_cells']} 格"
    )
    print(f"回滚清单：{ROLLBACK.relative_to(ROOT)}")
    print(f"剩余 NULL 行（目录外名称）：{payload['null_after']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
