#!/usr/bin/env python3
"""Regression checks for the official vocational-major catalog import."""
from __future__ import annotations

import collections
import csv
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CAT = ROOT / "data" / "registry" / "major_catalog_vocational.json"
SIDECAR = ROOT / "data" / "registry" / "major_catalog_vocational_import.json"
LEDGER = ROOT / "data" / "registry" / "major_catalog_vocational_apply.json"
AUTH = ROOT / "data" / "registry" / "authority_sources.csv"
DB = ROOT / "data" / "gaokao.db"

PASS = 0
FAIL = 0


def check(ok: bool, msg: str) -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", msg)


def main() -> int:
    cat = json.loads(CAT.read_text(encoding="utf-8"))
    side = json.loads(SIDECAR.read_text(encoding="utf-8"))
    ledger = json.loads(LEDGER.read_text(encoding="utf-8"))
    entries = cat["entries"]

    check(cat["total"] == len(entries) == 1446, "目录总数 1446")
    check(side["total"] == len(entries), "sidecar 总数一致")
    check(len({(e["code"], e["level"], e["source_year"]) for e in entries}) == len(entries),
          "代码+层次+年份唯一")
    base_counts = collections.Counter(e["level"] for e in entries if e["source_year"] == 2021)
    check(dict(base_counts) == {"中职": 358, "高职专科": 744, "职业本科": 247},
          "2021 基线数量与教育部通知一致")
    for year, expected in ((2024, 40), (2025, 57)):
        check(sum(1 for e in entries if e["source_year"] == year) == expected,
              f"{year} 增补数量与官方清单一致")
    check(any(e["name"] == "智能遥感技术" and e["level"] == "职业本科" and e["source_year"] == 2025
              for e in entries), "2025 增补可解析")
    check(any(e["name"] == "电子信息材料应用技术" and e["level"] == "高职专科" and e["source_year"] == 2024
              for e in entries), "2024 增补可解析")
    check(all(len(m["raw_sha256"]) == 64 for m in cat["manifest"]["sources"].values()),
          "三份原件均有 SHA-256")

    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    db_n = con.execute("SELECT COUNT(*) FROM ref_major_catalog_vocational").fetchone()[0]
    check(db_n == len(entries), "入库行数与 JSON 一致")
    check(con.execute("SELECT COUNT(*) FROM ref_major_catalog_vocational WHERE level NOT IN ('中职','高职专科','职业本科')").fetchone()[0] == 0,
          "层次受 CHECK 约束")
    check(con.execute("SELECT COUNT(*) FROM ref_major_catalog_vocational WHERE code NOT GLOB '[0-9]*'").fetchone()[0] == 0,
          "代码均为官方数字码")
    name_to_ids = dict(con.execute("SELECT name, GROUP_CONCAT(major_id) FROM core_major GROUP BY name"))
    con.close()
    for e in side["entries"]:
        expected = name_to_ids.get(e["name"], "")
        check(",".join(e["major_ids"]) == expected, f"sidecar 同名映射无猜测: {e['name']}")
    check(ledger["after"] - ledger["before"] == 1446, "回滚清单记录本轮 1446 行")
    check(ledger["snapshot"] is not None, "DDL 前有快照")

    with AUTH.open(encoding="utf-8-sig", newline="") as fh:
        sources = list(csv.DictReader(fh))
    row = next((r for r in sources if r["source_id"] == "AUTH-MOE-VOC-CATALOG-001"), None)
    check(row is not None and row["authority_level"] == "A", "职教目录来源已登记为 A 级")
    check(row is not None and "moe.gov.cn" in row["host_or_url_pattern"], "教育部主机在白名单内")
    print(f"PASS {PASS} FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
