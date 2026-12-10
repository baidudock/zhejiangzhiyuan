"""诊断：模板标签与模板像素是否来自**同一列**。

★ 发现的严重缺陷（疑）：
  `digit_column_read` 收集 OCR 数字时用的是
      `hb[0]-40 <= cx <= hb[1]+40`   ← **±40px 容差**
  这一窗口会伸进**邻列**。于是：
    ① 标签（'165'）可能来自邻列的格子；
    ② 而模板像素却取自**本列**的格子（build_templates_from_ocr）。
  两者错配 → 模板是「用邻列的数字标注本列的汉字」→ 匹配必然 1.000。
  这是**自证循环**：模板永远匹配自己，模板匹配没有任何验证能力。

  浙江警察学院 2025：plan_col=(35,181) 是**专业名列**，
  ±40 窗口伸到 x≤221，正好够到真正的计划列 (181,222) 的数字。
  于是「数字读数」其实读的是邻列的标签，模板像素却是专业名。

本脚本打印每个模板的 (标签, 标签框是否在本列内, 像素宽)。

用法：python tools/diag_g06_leak.py <attachment.bin> <col>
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
    ci = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    path = ROOT / "data" / "g06" / "attachments" / fname
    im = Image.open(path).convert("L")
    dark = np.array(im) < 160
    cols = pdr.find_columns(im, dark)
    rows = pdr.find_rows(im, dark)
    ocr = RapidOCR()
    boxes = ocr(str(path))[0] or []
    x0, x1 = cols[ci]
    print(f"{fname} col#{ci} x=({x0},{x1})  ±40 窗口 = [{x0-40},{x1+40}]")

    loose: dict[int, tuple[str, int, int]] = {}   # y → (标签, 框左, 框右)
    strict: dict[int, tuple[str, int, int]] = {}
    for box, txt, _ in boxes:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cx = (min(xs) + max(xs)) / 2
        t = txt.replace(" ", "")
        if not (t.isdigit() and len(t) <= 3):
            continue
        yc = int((min(ys) + max(ys)) / 2)
        if x0 - 40 <= cx <= x1 + 40:
            loose[yc] = (t, int(min(xs)), int(max(xs)))
        if x0 <= cx <= x1:
            strict[yc] = (t, int(min(xs)), int(max(xs)))

    print(f"\n{'带':>4} {'±40 标签':>10} {'框':>14} {'严格标签':>10} "
          f"{'框':>14} {'像素宽':>7}  判定")
    for ri, (ry0, ry1) in enumerate(rows):
        hit = next(((v, b0, b1) for yc, (v, b0, b1) in loose.items()
                    if ry0 - 2 <= yc <= ry1 + 2), None)
        if not hit:
            continue
        lbl, lb0, lb1 = hit
        s = next(((v, b0, b1) for yc, (v, b0, b1) in strict.items()
                  if ry0 - 2 <= yc <= ry1 + 2), None)
        g = pdr.cell_glyph(im, (x0, ry0, x1, ry1))
        w = 0 if g is None else int(g.shape[1])
        inside = "列内" if s and s[0] == lbl else "★来自邻列"
        stxt = f"{s[0]}@[{s[1]},{s[2]}]" if s else "—"
        print(f"{ri:>4} {lbl:>10} [{lb0},{lb1}] {stxt:>16} {w:>7}  {inside}")


if __name__ == "__main__":
    main()
