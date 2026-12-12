"""诊断：跑单册解析，抽样核对。"""
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from etl.sources import read_admit_detail_pdf  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
year = sys.argv[1] if len(sys.argv) > 1 else "2025"
rows, stats = read_admit_detail_pdf(ROOT / "data" / "raw" / "plan" / f"rec{year}_new.pdf", int(year))
print("stats", stats)
print("batch", Counter(r["batch"] for r in rows))
print("schools", len({r["school_code"] for r in rows}))
print("n 值分布", Counter(
    sum(x is not None for x in (r["admit"], r["duration"], r["avg_score"],
                                r["s1_min"], r["s1_rank"], r["s2_min"], r["s2_rank"]))
    for r in rows))
print("样本:")
for r in rows[:4] + rows[4000:4006] + rows[-4:]:
    print("  ", {k: r[k] for k in ("page", "school_code", "school_name", "major_name",
                                   "subject_raw", "admit", "duration", "avg_score",
                                   "s1_min", "s1_rank", "s2_min", "s2_rank", "batch")})
