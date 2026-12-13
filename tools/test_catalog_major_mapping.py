#!/usr/bin/env python3
"""Regression tests for the official-catalog major resolver used by plan ingestion."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
import catalog_major_map as cmm  # noqa: E402
from normalize import h8, normalize_major_key  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
SIDECAR = ROOT / "data" / "registry" / "major_catalog_2026_import.json"

PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label}")


def main() -> None:
    rows = json.loads(SIDECAR.read_text(encoding="utf-8"))["rows"]
    ok(len(rows) == 883, f"官方目录 883 条（实得 {len(rows)}）")
    ok(len({r["code"] for r in rows}) == 883, "专业代码唯一")
    ok(len({r["name"] for r in rows}) == 883, "规范专业名唯一")

    inserted = [r for r in rows if r.get("status") == "inserted"]
    ok(len(inserted) == 224, f"本次新增 224 条（实得 {len(inserted)}）")

    bad = [r for r in rows if cmm.resolve(r["name"]) is None]
    ok(not bad, f"全部官方名可解析（失败 {len(bad)}）")
    hit = resolve = cmajor = None
    for r in rows[:1]:
        hit = cmm.resolve(r["name"])
    ok(hit is not None and hit["major_id"] == rows[0]["major_id"], "resolve 返回同一 major_id")
    ok(cmm.resolve("资源环境审计(师范)")["name"] == "资源环境审计",
       "尾部方向括号被剥离后仍可解析")

    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    ok(
        all(
            con.execute("SELECT 1 FROM core_major WHERE major_id=?", (r["major_id"],)).fetchone()
            for r in inserted
        ),
        "224 个目录专业的 major_id 均存在于 core_major",
    )
    ok(
        sum(
            con.execute(
                "SELECT COUNT(*) FROM core_program WHERE major_id=?", (r["major_id"],)
            ).fetchone()[0]
            for r in inserted
        )
        == 0,
        "目录新增专业当前均无招生单元（等待未来计划挂接）",
    )
    con.close()

    sample = inserted[0]
    expected = "M" + __import__("hashlib").md5(
        normalize_major_key(sample["name"]).encode("utf-8")
    ).hexdigest()[:8]
    ok(expected == sample["major_id"],
       f"major_id 仍与 build.py 同一口径（{sample['name']}）")

    scan = catalog_scan = cmm.scan_g06_items()
    ok(scan["catalog_matches"] >= 0, "G-06 只读扫描可执行")
    ok(all(f["major_exists"] for f in scan["samples"]),
       "扫描到的目录专业 major_id 全部存在")
    # ★ 不写死行数：G-06 每天都在回收失败源，写死就等于每次回收都误报回归。
    #   守的是「扫描确实覆盖全表」与「目录解析率不倒退」两件事。
    import sqlite3 as _sq
    _con = _sq.connect(f"file:{(ROOT / 'data' / 'gaokao.db').as_posix()}?mode=ro", uri=True)
    try:
        _n = _con.execute("SELECT COUNT(*) FROM g06_plan_item").fetchone()[0]
    finally:
        _con.close()
    ok(scan["g06_items"] == _n, f"扫描覆盖全部 G-06 明细（{_n} 行）")
    ok(scan["g06_items"] >= 1177, "G-06 明细不低于 1177 行基线")
    ok(scan["catalog_matches"] / max(scan["g06_items"], 1) >= 0.80,
       "G-06 明细的目录解析率不低于 80%")

    print(f"\ncatalog_major_map: PASS {PASS} FAIL {FAIL} "
          f"(catalog={len(rows)}, catalog_only={len(inserted)}, "
          f"g06_matches={scan['catalog_matches']})")
    if FAIL:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
