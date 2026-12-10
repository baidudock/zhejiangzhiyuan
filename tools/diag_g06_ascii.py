"""诊断：把附件图的某个矩形区域打成 ASCII 字符画。

用途：判定「某一格里到底有什么」——是数字、汉字、还是残留的网格线。
      光看 OCR 文本不够，必须看像素。

用法：python tools/diag_g06_ascii.py <attachment.bin> X0 X1 Y0 Y1 [scale]
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
from PIL import Image


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    path = root / "data" / "g06" / "attachments" / sys.argv[1]
    x0, x1, y0, y1 = (int(v) for v in sys.argv[2:6])
    sx = int(sys.argv[6]) if len(sys.argv) > 6 else 1
    im = Image.open(path).convert("L").crop((x0, y0, x1, y1))
    a = np.array(im)
    h, w = a.shape
    print(f"{path.name} x[{x0},{x1}) y[{y0},{y1}) -> {w}x{h}  scale {sx}")
    for y in range(0, h, sx):
        line = []
        for x in range(0, w, sx):
            blk = a[y:y + sx, x:x + sx]
            m = int(blk.min())
            line.append("#" if m < 160 else ("+" if m < 210 else ("." if m < 245 else " ")))
        print("|" + "".join(line))


if __name__ == "__main__":
    main()
