"""验证：rec-only（只用识别、不用检测）在墨迹 bbox 上的准确率。

发现（浙江警察学院 2025 争议格）：
  整图 OCR（检测+识别）读成 **06**，图上其实是 **90**。
  原因：检测器给的框 x[192,212] 多带了边距，把邻近笔画一起送进识别器。
  改用**去网格线后的墨迹 bbox** 直接喂识别器（rec-only）→ 读出 **90** ✓

本脚本测：
  ① rec-only 在多个尺度上的投票准确率；
  ② 对**已知正确**的格子会不会造成破坏（误报率必须够低）。

用法：python tools/diag_g06_reconly.py <attachment.bin> <col>
"""
from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import numpy as np
from PIL import Image
import plan_digit_reader as pdr
from rapidocr_onnxruntime import RapidOCR

SCALES = (1, 2, 3)


def rec_only(ocr, img: Image.Image) -> str | None:
    """只用识别器（不做检测），返回识别文本。

    ★ RapidOCR 的 rec-only 返回结构是
        res = ([[box, text, score]], [det_a, det_b, det_c])
      文本在 **inner[1]**，不是 inner[0]（inner[0] 是四点框）。
      早先取 inner[0] 拿到的是框坐标，才会出现 '[0, 0]' 这种假读数。
    """
    try:
        res = ocr(np.array(img), use_det=False, use_cls=False, use_rec=True)
    except Exception:
        return None
    if not res:
        return None
    r = res[0]
    if isinstance(r, (list, tuple)) and r and isinstance(r[0], (list, tuple)):
        r = r[0]
    if isinstance(r, (list, tuple)) and len(r) >= 2:
        txt = r[1]
        if isinstance(txt, (list, tuple)):
            txt = txt[0]
        txt = str(txt).strip()
        return txt or None
    return None


def main() -> None:
    fname = sys.argv[1]
    ci = int(sys.argv[2]) if len(sys.argv) > 2 else 2
    path = ROOT / "data" / "g06" / "attachments" / fname
    im = Image.open(path).convert("L")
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
    print(f"{fname} col#{ci}  整图OCR={ocr_rows}")

    agree = disagree = 0
    for ri, (y0, y1) in enumerate(rows):
        g = pdr.cell_glyph(im, (cols[ci][0], y0, cols[ci][1], y1))
        if g is None:
            continue
        whole = next((v for yc, v in ocr_rows.items() if y0 - 2 <= yc <= y1 + 2), None)
        votes = []
        for scale in SCALES:
            img = Image.fromarray(g).resize((g.shape[1] * scale, g.shape[0] * scale),
                                            Image.LANCZOS)
            t = rec_only(ocr, img)
            if t:
                votes.append(t)
        cnt = Counter(votes)
        best = cnt.most_common(1)[0] if cnt else None
        agree_n = cnt.get(best, 0) if best else 0
        flag = ""
        if whole:
            if best == whole:
                agree += 1
                flag = "  ✅"
            elif agree_n >= 2:
                disagree += 1
                flag = "  ⚠️改判(多数票)"
            else:
                disagree += 1
                flag = "  ⚠️冲突(票数不足)"
        print(f"  band{ri:2d} 整图OCR={whole!r} rec-only={votes} "
              f"→{best!r}{flag}")
    print(f"  一致 {agree} / 冲突 {disagree}")


if __name__ == "__main__":
    main()
