"""一次性诊断：打印指定页的字符坐标分布，用于确定列边界。"""
import sys
from pathlib import Path

import pdfplumber

ROOT = Path(__file__).resolve().parent.parent


def show(year: str, pgno: int, maxrows: int = 14):
    p = ROOT / "data" / "raw" / "plan" / f"rec{year}_new.pdf"
    with pdfplumber.open(p) as pdf:
        pg = pdf.pages[pgno - 1]
        vs = sorted({round(l["x0"], 1) for l in pg.lines if abs(l["x0"] - l["x1"]) < 1})
        hs = sorted({round(l["top"], 1) for l in pg.lines if abs(l["top"] - l["bottom"]) < 1})
        print(f"== {year} p{pgno} 竖线 {len(vs)} 条: {vs}")
        print(f"   横线 {len(hs)} 条: {hs[:12]}")
        print("   页宽", round(pg.width, 1), "页高", round(pg.height, 1))
        rows = {}
        for c in pg.chars:
            if c["size"] > 20:
                continue
            rows.setdefault(round(c["top"]), []).append(c)
        for k in sorted(rows)[:maxrows]:
            cells = "".join(x["text"] for x in sorted(rows[k], key=lambda x: x["x0"]))
            print(f"   top={k:6.1f} | {cells}")


if __name__ == "__main__":
    show(sys.argv[1], int(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) > 3 else 14)
