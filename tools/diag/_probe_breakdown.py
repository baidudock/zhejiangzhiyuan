"""按「章节 × 失败原因」精确拆分未匹配，避免提前批噪声掩盖平行批的真实匹配率。"""
from __future__ import annotations

import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from etl import sources                                    # noqa: E402
from etl.admit_detail import (BOOKS, _load_alias_map, _load_code_map,  # noqa: E402
                              _load_school_map, _match_program, _disambiguate,
                              _resolve_school)
from etl.normalize import normalize_school_key             # noqa: E402

con = sqlite3.connect(ROOT / "data" / "gaokao.db")
cmap = _load_code_map(con)
smap = _load_school_map(con)
amap = _load_alias_map(con)

for year, rel, _ in BOOKS:
    rows, st = sources.read_admit_detail_pdf(ROOT / rel, year)
    cache: dict = {}
    tally = Counter()
    miss_major_par = Counter()
    miss_major_adv = Counter()
    for r in rows:
        tag = r["batch"]
        sid, how = _resolve_school(r, cmap, smap, amap, con, year)
        if not sid:
            tally[f"{tag}/院校未匹配"] += 1
            continue
        cands = _match_program(con, year, sid, r["major_name"], cache)
        if not cands:
            tally[f"{tag}/专业未匹配"] += 1
            (miss_major_adv if tag == "提前批" else miss_major_par)[
                f'{r["school_name"]}/{r["major_name"]}'] += 1
            continue
        pid, lib = _disambiguate(con, year, cands, r)
        if pid is None:
            tally[f"{tag}/歧义"] += 1
            continue
        if lib and lib[4] != r["batch"]:
            tally[f"{tag}/批次守卫拦截"] += 1
            continue
        tally[f"{tag}/OK"] += 1

    print(f"\n=== {year}  (行数 {len(rows)})")
    for k in sorted(tally):
        print(f"  {k:26s} {tally[k]:>6}")
    tot = sum(v for k, v in tally.items() if k.endswith("/OK"))
    par = sum(v for k, v in tally.items() if k.startswith("一段/") or k.startswith("二段/"))
    print(f"  平行批行数 {par}，成功 {tot}")
    if miss_major_par:
        print("  平行批未匹配专业 Top8:", miss_major_par.most_common(8))
    if miss_major_adv:
        print("  提前批未匹配专业 Top5:", miss_major_adv.most_common(5))
