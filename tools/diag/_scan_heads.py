"""一次性诊断脚本：按页面顶部字符判断章节归属，比 extract_text 快一个量级。"""
import json
from collections import Counter
from pathlib import Path

import pdfplumber

ROOT = Path(__file__).resolve().parent.parent


def top_text(pg, lo=30, hi=52):
    """页眉区（含页码）的字符，按 top 拼接。"""
    cs = [c for c in pg.chars if lo <= c["top"] <= hi and c["size"] <= 20]
    return "".join(c["text"] for c in sorted(cs, key=lambda c: (round(c["top"]), c["x0"])))


out = {}
for y in ("2023", "2024", "2025"):
    p = ROOT / "data" / "raw" / "plan" / f"rec{y}_new.pdf"
    with pdfplumber.open(p) as pdf:
        recs = []
        for i, pg in enumerate(pdf.pages):
            recs.append({"pg": i + 1, "head": top_text(pg)})
        out[y] = {"pages": len(pdf.pages), "recs": recs}
    print("fin", y, len(pdf.pages), flush=True)
json.dump(out, open(ROOT / "data" / "raw" / "plan" / "_heads.json", "w"), ensure_ascii=False)
print("done")
