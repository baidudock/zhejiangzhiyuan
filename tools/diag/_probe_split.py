"""字符间隙切分实验：确定 split_cells 在两种表格上的最优 gap。"""
import sys
from pathlib import Path

import pdfplumber

ROOT = Path(__file__).resolve().parent.parent


def split_cells(cs, gap=4.0, start=None, end=None):
    if start is not None:
        cs = [c for c in cs if c["x0"] >= start]
    if end is not None:
        cs = [c for c in cs if c["x1"] <= end]
    out, cur, prev = [], [], None
    for c in sorted(cs, key=lambda c: c["x0"]):
        if prev is not None and c["x0"] - prev > gap:
            out.append("".join(x["text"] for x in cur).strip())
            cur = []
        cur.append(c)
        prev = c["x1"]
    if cur:
        out.append("".join(x["text"] for x in cur).strip())
    return [x for x in out if x]


def probe(year, pgno, gap, start=None, end=None, limit=20):
    p = ROOT / "data" / "raw" / "plan" / f"rec{year}_new.pdf"
    with pdfplumber.open(p) as pdf:
        pg = pdf.pages[pgno - 1]
        rows = {}
        for c in pg.chars:
            if c["size"] > 20:
                continue
            rows.setdefault(round(c["top"]), []).append(c)
        for k in sorted(rows)[limit[0]:limit[1]]:
            print(f"  {k:6.1f} {split_cells(rows[k], gap, start, end)}")


if __name__ == "__main__":
    y, pg = sys.argv[1], int(sys.argv[2])
    g = float(sys.argv[3])
    s = float(sys.argv[4]) if len(sys.argv) > 4 and sys.argv[4] != "-" else None
    e = float(sys.argv[5]) if len(sys.argv) > 5 and sys.argv[5] != "-" else None
    lo = int(sys.argv[6]) if len(sys.argv) > 6 else 0
    hi = int(sys.argv[7]) if len(sys.argv) > 7 else 20
    probe(y, pg, g, s, e, (lo, hi))
