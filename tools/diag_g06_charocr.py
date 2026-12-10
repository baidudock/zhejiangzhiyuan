"""实验：单字符 OCR 能否可靠读出被整格 OCR 读错的格子。

判决性事实（浙江警察学院 2025「经济犯罪侦查」格）：
  ASCII 像素渲染证明图上是 **90**；
  RapidOCR 整格读成 **06**；
  同行的男女分列 76 + 14 = 90（独立算术印证）；
  1050 − 966 = 84 = 90 − 6（缺口精确对上）。

而整格模板匹配**发现不了这个错**——模板正是从这一格自己的 OCR 读数建的，
自比对恒为 1.000（自证循环）。

本实验测两件事：
  ① 单字符 OCR 对**已知**格的准确率（误报率必须够低，否则不能用来仲裁）；
  ② 单字符 OCR 对**争议**格读出什么。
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


def blobs_of(mask: np.ndarray) -> list[tuple[int, int]]:
    colink = mask.sum(axis=0)
    out = []
    i = 0
    w = mask.shape[1]
    while i < w:
        if colink[i] == 0:
            i += 1
            continue
        j = i
        while j < w and colink[j] > 0:
            j += 1
        out.append((i, j))
        i = j
    return out


def main() -> None:
    fname = sys.argv[1]
    ci = int(sys.argv[2]) if len(sys.argv) > 2 else 2
    path = ROOT / "data" / "g06" / "attachments" / fname
    gray = Image.open(path).convert("L")
    im = gray
    dark = np.array(im) < 160
    cols = pdr.find_columns(im, dark)
    rows = pdr.find_rows(im, dark)
    ocr = RapidOCR()
    boxes = ocr(str(path))[0] or []

    ocr_rows: dict[int, str] = {}
    for box, txt, _ in boxes:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cx = (min(xs) + max(xs)) / 2
        t = txt.replace(" ", "")
        if cols[ci][0] <= cx <= cols[ci][1] and t.isdigit() and len(t) <= 3:
            ocr_rows[int((min(ys) + max(ys)) / 2)] = t
    print(f"{fname} col#{ci} x={cols[ci]}  整格OCR={ocr_rows}")

    agree = 0
    disagree = 0
    for ri, (y0, y1) in enumerate(rows):
        g = pdr.cell_glyph(im, (cols[ci][0], y0, cols[ci][1], y1))
        if g is None:
            continue
        mask = g < 160
        bl = blobs_of(mask)
        if not bl:
            continue
        whole = next((v for yc, v in ocr_rows.items() if y0 - 2 <= yc <= y1 + 2), None)
        # 在**原图坐标**里定位墨迹
        strip = np.array(gray.crop((cols[ci][0], y0, cols[ci][1], y1)))
        ink = pdr._strip_grid(strip < 160)
        ys, xs = np.where(ink)
        if len(xs) == 0:
            continue
        x0o = cols[ci][0] + int(xs.min())
        y0o = y0 + int(ys.min())
        y1o = y0 + int(ys.max())
        chars = []
        for (a, b) in bl:
            sub = gray.crop((x0o + a - 3, y0o - 3, x0o + b + 3, y1o + 4))
            got = None
            for scale in (1, 2, 3):
                c2 = sub.resize((sub.width * scale, sub.height * scale),
                                Image.LANCZOS)
                r = ocr(np.array(c2))
                txts = [t.strip() for _b, t, _s in (r[0] or [])]
                txts = [t for t in txts if t]
                if txts:
                    got = txts[0]
                    break
            chars.append(got if got else "?")
        pc = "".join(chars)
        if whole:
            if pc == whole:
                agree += 1
                flag = "  ✅"
            else:
                disagree += 1
                flag = "  ⚠️冲突"
        else:
            flag = ""
        print(f"  band{ri:2d} 整格OCR={whole!r} 单字符OCR={pc!r} "
              f"blobs={len(bl)}{flag}")
    print(f"  一致 {agree} / 冲突 {disagree}")


if __name__ == "__main__":
    main()
