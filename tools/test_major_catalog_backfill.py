#!/usr/bin/env python3
"""Regression tests for the 2026 catalog classification backfill."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
SIDECAR = ROOT / "data" / "registry" / "major_catalog_2026_import.json"
ROLLBACK = ROOT / "data" / "registry" / "major_catalog_2026_backfill.json"

PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label}")


def main() -> int:
    official = {r["name"]: r for r in json.loads(SIDECAR.read_text(encoding="utf-8"))["rows"]}
    # 职教/专科专业的分类来自另一份官方目录台账（non_catalog_major_classification.json），
    # 不是本科目录 sidecar。2026-12-20 修正：断言必须同时认两份权威目录，
    # 否则 565 个已按职教官方目录合法回填的行会被误判为「臆造分类」。
    ledger = {r["name"]: r for r in json.loads(
        (ROOT / "data" / "registry" / "non_catalog_major_classification.json").read_text(
            encoding="utf-8"))["names"]}
    authoritative = {
        name for name, r in ledger.items() if r["classification"].endswith("_official")
    }
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    rows = list(con.execute("SELECT major_id, name, category, major_class FROM core_major"))
    con.close()

    # 1. 每条已填分类的行必须可回溯到任一权威目录（本科 sidecar 或职教 official）
    mismatch = [
        (mid, name, cat, cls)
        for mid, name, cat, cls in rows
        if cat is not None and name not in official and name not in authoritative
    ]
    ok(not mismatch,
       f"已填分类全部可回溯权威目录（本科+职教；异常 {len(mismatch)}）")
    # 本科目录内的分类值必须与目录逐字段一致（此口径不变）
    bk_mismatch = [
        (mid, name, cat, cls)
        for mid, name, cat, cls in rows
        if name in official and (cat is not None or cls is not None)
        and (cat, cls) != (official[name]["category"], official[name]["major_class"])
    ]
    ok(not bk_mismatch,
       f"本科目录内分类与目录一致（异常 {len(bk_mismatch)}）")

    # 2. 目录内专业必须已全部填好
    unfilled = [
        (mid, name)
        for mid, name, cat, cls in rows
        if name in official and (cat is None or cls is None)
    ]
    ok(not unfilled, f"目录内专业无遗漏（未填 {len(unfilled)}）")

    # 3. 两份目录外的名称不得被臆造分类
    outside = [(mid, name) for mid, name, cat, cls in rows
               if cat is not None and name not in official and name not in authoritative]
    ok(not outside,
       f"两份目录外名称未被臆造分类（异常 {len(outside)}）")

    # 4. major_id 与行数不得被回填改动
    ok(len(rows) == 1781, f"core_major 行数仍为 1781（实际 {len(rows)}）")
    ok(len({r[0] for r in rows}) == len(rows), "major_id 唯一，未被改写")

    # 5. 回滚清单存在且覆盖本次回填涉及的全部行
    ok(ROLLBACK.exists(), "回滚清单存在")
    if ROLLBACK.exists():
        payload = json.loads(ROLLBACK.read_text(encoding="utf-8"))
        recorded = {r["major_id"] for r in payload["rows"]}
        # 224 行由目录导入脚本写入并自带分类，不属于本次回填范围
        inserted_by_import = {
            r["major_id"] for r in json.loads(SIDECAR.read_text(encoding="utf-8"))["rows"]
            if r.get("status") == "inserted"
        }
        backfilled = {
            mid for mid, name, cat, cls in rows
            if name in official and cat is not None and mid not in inserted_by_import
        }
        ok(recorded == backfilled,
           f"回滚清单恰好覆盖本次回填行（{len(recorded)}/{len(backfilled)}）")
        ok(len(recorded) == 726, f"回填行数 726（实际 {len(recorded)}）")
        ok(payload["snapshot_label"] == "pre_major_catalog_backfill", "快照标签正确")
        ok(all(r["old_category"] is None and r["old_major_class"] is None
               for r in payload["rows"]), "回滚清单只记录原本为 NULL 的行")

    print(f"\nmajor_catalog_backfill: PASS {PASS} FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
