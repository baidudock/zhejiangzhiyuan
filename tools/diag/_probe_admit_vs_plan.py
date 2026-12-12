"""诊断：核对书上的「录取人数」与 xls 的「计划数」。

这是 G-03 的口径核心。若两者大量不等，说明「录取人数」不是计划数的化身，
需要重新定义退档风险的算法。
"""
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from etl import sources  # noqa: E402
from etl.admit_detail import _load_school_map, _match_program, _pick_school, DB_PATH  # noqa: E402
from etl.normalize import normalize_school_key  # noqa: E402
import sqlite3  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
year = int(sys.argv[1]) if len(sys.argv) > 1 else 2025

con = sqlite3.connect(DB_PATH)
smap = _load_school_map(con)
rows, st = sources.read_admit_detail_pdf(ROOT / "data" / "raw" / "plan" / f"rec{year}_new.pdf", year)
cache: dict = {}
pairs = []      # (admit, plan)
sample = []
for r in rows:
    if r["section"] != "平行":
        continue
    sid = _pick_school(smap.get(normalize_school_key(r["school_name"]), []), year, con)
    if not sid:
        continue
    pid = _match_program(con, year, sid, r["major_name"], cache)
    if not pid:
        continue
    lib = con.execute("SELECT plan_count, min_score, min_rank FROM admit_record"
                      " WHERE year=? AND program_id=? AND batch='一段'",
                      (year, pid)).fetchone()
    if not lib or lib[0] is None or r["admit"] is None:
        continue
    pairs.append((r["admit"], lib[0]))
    if r["admit"] != lib[0] and len(sample) < 20:
        sample.append((r["school_name"], r["major_name"], r["admit"], lib[0],
                       r["s1_min"], lib[1], r["s1_rank"], lib[2]))
print("可比对", len(pairs), " 不等", sum(1 for a, b in pairs if a != b))
print("差值分布", Counter(a - b for a, b in pairs if a != b).most_common(12))
print("录取数 > 计划数", sum(1 for a, b in pairs if a > b))
print("录取数 < 计划数", sum(1 for a, b in pairs if a < b))
print("\n样例（校/专业/书录取数/库计划数/书一段分/库分/书位次/库位次）")
for s in sample:
    print("  ", s)
con.close()
