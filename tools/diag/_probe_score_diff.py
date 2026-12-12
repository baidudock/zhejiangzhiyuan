"""诊断：书上的投档最低分与库内 min_score 不一致的记录。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sqlite3  # noqa: E402

from etl import sources  # noqa: E402
from etl.admit_detail import _load_school_map, _match_program, _pick_school, DB_PATH  # noqa: E402
from etl.normalize import normalize_school_key  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
year = int(sys.argv[1]) if len(sys.argv) > 1 else 2023

con = sqlite3.connect(DB_PATH)
smap = _load_school_map(con)
rows, _ = sources.read_admit_detail_pdf(ROOT / "data" / "raw" / "plan" / f"rec{year}_new.pdf", year)
cache: dict = {}
diff = []
dups = {}
for r in rows:
    sid = _pick_school(smap.get(normalize_school_key(r["school_name"]), []), year, con)
    if not sid:
        continue
    pid = _match_program(con, year, sid, r["major_name"], cache)
    if not pid:
        continue
    dups.setdefault(pid, []).append(r)
    lib = con.execute("SELECT min_score, min_rank FROM admit_record"
                      " WHERE year=? AND program_id=? AND batch='一段'",
                      (year, pid)).fetchone()
    if not lib or lib[0] is None or r["s1_min"] is None:
        continue
    if lib[0] != r["s1_min"]:
        diff.append((pid, r["school_name"], r["major_name"], r["admit"],
                     r["s1_min"], lib[0], r["s1_rank"], lib[1],
                     len(dups[pid])))
print(f"{year} 不一致 {len(diff)} 条")
for d in diff[:30]:
    print("  ", d)
print("\n同一 program_id 被多条书行命中的 TOP:")
multi = {k: v for k, v in dups.items() if len(v) > 1}
print("  组数", len(multi), " 涉及行", sum(len(v) for v in multi.values()))
for k, v in list(multi.items())[:8]:
    print("  ", k, [(x["school_name"], x["major_name"], x["s1_min"], x["s1_rank"]) for x in v])
con.close()
