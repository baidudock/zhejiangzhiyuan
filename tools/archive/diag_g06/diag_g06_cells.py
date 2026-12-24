"""诊断：逐行带打印「计划列候选」每一格的墨迹宽度与字形匹配结果。

用途：确认 read_column_wide 到底读的是哪一列、读到了什么。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import numpy as np
from PIL import Image
import plan_digit_reader as pdr
from rapidocr_onnxruntime import RapidOCR


def main() -> None:
    path = ROOT / "data" / "g06" / "attachments" / sys.argv[1]
    ci = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    im = Image.open(path).convert("L")
    dark = np.array(im) < 160
    cols = pdr.find_columns(im, dark)
    rows = pdr.find_rows(im, dark)
    print(f"{path.name} cols={cols}")
    ocr = RapidOCR()
    boxes = ocr(str(path))[0] or []
    ocr_rows: dict[int, str] = {}
    for box, txt, _ in boxes:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cx = (min(xs) + max(xs)) / 2
        t = txt.replace(" ", "")
        if cols[ci][0] - 40 <= cx <= cols[ci][1] + 40 and t.isdigit() and len(t) <= 3:
            ocr_rows[int((min(ys) + max(ys)) / 2)] = t
    print(f"ocr_rows(col#{ci}) = {ocr_rows}")
    tpl = pdr.build_templates_from_ocr(im, cols[ci], rows, ocr_rows)
    print(f"模板: {list(tpl.tpl)} 单字符: {list(tpl.tpl_part)}")
    for i, (y0, y1) in enumerate(rows):
        g = pdr.cell_glyph(im, (cols[ci][0], y0, cols[ci][1], y1))
        if g is None:
            print(f"  band{i:2d} y=({y0},{y1})  空")
            continue
        v, s = tpl.classify(g)
        print(f"  band{i:2d} y=({y0},{y1})  墨迹 {g.shape[1]}x{g.shape[0]}  "
              f"值={v} 分数={s:.3f}")


if __name__ == "__main__":
    main()
