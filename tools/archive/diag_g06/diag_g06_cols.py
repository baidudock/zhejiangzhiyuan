"""诊断：逐列体检——每列在数据行里到底是什么（数字 / 汉字 / 空）。

用途：判定「计划列」不能只看表头文字。表头可能是合并单元格
      （浙江警察学院：「地市」「人数」竖排在**专业名列**里，
      真正的计划数在它右边的「总计」列）。
      唯一可靠的判据是**这一列的数据格里装的是不是数字**。

用法：python tools/diag_g06_cols.py <attachment.bin> [first_data_band]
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
    fname = sys.argv[1]
    first = int(sys.argv[2]) if len(sys.argv) > 2 else 3
    path = ROOT / "data" / "g06" / "attachments" / fname
    im = Image.open(path).convert("L")
    dark = np.array(im) < 160
    cols = pdr.find_columns(im, dark)
    rows = pdr.find_rows(im, dark)
    ocr = RapidOCR()
    boxes = ocr(str(path))[0] or []

    # 每列的 OCR 框（严格含在列内）
    per_col: dict[int, list[tuple[int, str, int, int]]] = {}
    for box, txt, _ in boxes:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cx = (min(xs) + max(xs)) / 2
        ci = next((i for i, (a0, a1) in enumerate(cols) if a0 <= cx <= a1), -1)
        if ci < 0:
            continue
        per_col.setdefault(ci, []).append(
            (int((min(ys) + max(ys)) / 2), txt, int(min(xs)), int(max(xs))))

    print(f"{fname}  行带数 {len(rows)}  列数 {len(cols)}")
    hdr = f"{'col':>4} {'x范围':>14} {'带内墨迹宽':<28} 数字读数"
    print(hdr)
    for ci, (x0, x1) in enumerate(cols):
        widths = []
        digits = []
        for ri in range(first, len(rows)):
            y0, y1 = rows[ri]
            g = pdr.cell_glyph(im, (x0, y0, x1, y1))
            widths.append("-" if g is None else str(g.shape[1]))
            for yc, txt, bx0, bx1 in per_col.get(ci, []):
                if y0 - 2 <= yc <= y1 + 2 and txt.strip().isdigit():
                    digits.append(f"b{ri}:{txt.strip()}")
        print(f"{ci:>4} {str((x0, x1)):>14} {','.join(widths):<28} "
              f"{' '.join(digits)}")


if __name__ == "__main__":
    main()
