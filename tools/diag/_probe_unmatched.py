"""诊断：未匹配的院校名分布在哪些地方，分三类归因。

不写库，只统计。
"""
from __future__ import annotations

import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from etl import sources                       # noqa: E402
from etl.normalize import normalize_school_key  # noqa: E402
from etl.admit_detail import BOOKS           # noqa: E402

con = sqlite3.connect(ROOT / "data" / "gaokao.db")

names = {r[0]: r[1] for r in con.execute("SELECT school_id, name FROM core_school")}
smap: dict[str, list[str]] = defaultdict(list)
for sid, nm in names.items():
    smap[normalize_school_key(nm)].append(sid)

alias = {r[0]: r[1] for r in con.execute("SELECT alias, school_id FROM core_school_alias")}
alias_norm = {normalize_school_key(k): v for k, v in alias.items()}

for year, rel, _ in BOOKS:
    rows, st = sources.read_admit_detail_pdf(ROOT / rel, year)
    miss = Counter()
    place = defaultdict(Counter)
    for r in rows:
        k = normalize_school_key(r["school_name"])
        if smap.get(k):
            continue
        miss[r["school_name"]] += 1
        place[r["school_name"]][r["school_place"]] += 1

    print(f"\n=== {year}  未匹配院校 {len(miss)} 所 / {sum(miss.values())} 行")
    in_alias = [n for n in miss if normalize_school_key(n) in alias_norm]
    print(f"  已在 alias 表内(可直接修): {len(in_alias)} 所 / {sum(miss[n] for n in in_alias)} 行")
    for n in in_alias[:15]:
        print(f"    {n:32s} {miss[n]:>4} 行 -> {names.get(alias_norm[normalize_school_key(n)])}")

    print(f"  Top30 未匹配：")
    for n, c in miss.most_common(30):
        pl = "/".join(f"{p}:{k}" for p, k in place[n].most_common(3))
        print(f"    {n:34s} {c:>4} 行   地点[{pl}]")
