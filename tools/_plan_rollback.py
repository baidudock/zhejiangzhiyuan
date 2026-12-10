"""测算污染规模：库里 batch='一段' 的 (min_score,min_rank) 与书上「平行」章原文不符的有多少。

不写库。输出可回滚的清单（program_id / 正确值 / 现值）到 json。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from etl import sources                       # noqa: E402
from etl.admit_detail import (BOOKS, _load_alias_map, _load_code_map,  # noqa: E402
                              _load_school_map, _match_program, _disambiguate,
                              _resolve_school)

con = sqlite3.connect(ROOT / "data" / "gaokao.db")
con.row_factory = sqlite3.Row
cmap = _load_code_map(con)
smap = _load_school_map(con)
amap = _load_alias_map(con)

report = {}
for year, rel, _ in BOOKS:
    rows, st = sources.read_admit_detail_pdf(ROOT / rel, year)
    cache: dict = {}
    bad = []
    for r in rows:
        if r["section"] != "平行" or r["batch"] != "一段":
            continue
        sid, how = _resolve_school(r, cmap, smap, amap, con, year)
        if not sid:
            continue
        cands = _match_program(con, year, sid, r["major_name"], cache)
        if not cands:
            continue
        pid, lib = _disambiguate(con, year, cands, r)
        if not pid or not lib:
            continue
        _, lib_s, lib_r, _ = lib
        if r["s1_min"] is None or lib_s is None:
            continue
        if lib_s != r["s1_min"]:
            bad.append({"program_id": pid, "book_score": r["s1_min"],
                        "book_rank": r["s1_rank"], "db_score": lib_s, "db_rank": lib_r,
                        "school": r["school_name"], "major": r["major_name"]})
    report[year] = bad
    print(f"{year}: 平片段落与库不符 {len(bad)} 条")

json.dump(report, open(ROOT / "data" / "_rollback_plan.json", "w"),
          ensure_ascii=False, indent=2)
print("清单 ->", ROOT / "data" / "_rollback_plan.json")
