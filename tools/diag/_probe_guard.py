"""看「批次守卫拦截」的具体样本：书上标一段，但库里同 program 只有二段记录。"""
from __future__ import annotations

import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from etl import sources                                    # noqa: E402
from etl.admit_detail import (BOOKS, _load_alias_map, _load_code_map,  # noqa: E402
                              _load_school_map, _match_program, _disambiguate,
                              _resolve_school)

con = sqlite3.connect(ROOT / "data" / "gaokao.db")
cmap, smap, amap = _load_code_map(con), _load_school_map(con), _load_alias_map(con)

year, rel, _ = BOOKS[2]
rows, _ = sources.read_admit_detail_pdf(ROOT / rel, year)
cache: dict = {}
samples = []
cnt = Counter()
for r in rows:
    sid, _ = _resolve_school(r, cmap, smap, amap, con, year)
    if not sid:
        continue
    cands = _match_program(con, year, sid, r["major_name"], cache)
    if not cands:
        continue
    pid, lib = _disambiguate(con, year, cands, r)
    if not pid or not lib or lib[4] == r["batch"]:
        continue
    key = f'{r["batch"]}行 -> {lib[4]}记录'
    cnt[key] += 1
    if len(samples) < 12:
        samples.append((r["school_name"], r["major_name"], r["batch"],
                        r["s1_min"], r["s1_rank"], r["s2_min"], r["s2_rank"],
                        lib[4], lib[1], lib[2]))

print("拦截类型:", dict(cnt))
print(f"\n{'学校':16s} {'专业':22s} {'书上批次':6s} {'书s1':>6s} {'书位次':>8s} {'书s2':>6s}"
      f" {'库批次':5s} {'库分':>5s} {'库位次':>7s}")
for s in samples:
    print(f"{s[0][:16]:16s} {s[1][:22]:22s} {s[2]:8s} {str(s[3]):>6s} {str(s[4]):>8s}"
          f" {str(s[5]):>6s} {s[7]:7s} {str(s[8]):>5s} {str(s[9]):>7s}")
