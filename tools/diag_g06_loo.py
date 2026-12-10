"""判决性实验：留一法 + 二值掩膜 IoU 的**逐字符**重读。

要验证的命题：
  1. 整格模板是**自证循环**——模板正是从本格的 OCR 读数建的，
     所以 OCR 把 90 读成 06 时，整格匹配仍给 1.000，永远发现不了错。
  2. 逐字符 + 留一法（排除本格来源的模板）能读出正确的 90：
     「9」来自同列 band11 的 190，「0」来自 band8 的 60。
  3. 该读法对**本来正确**的格子不会造成破坏（不能为了修一个而弄坏一片）。

用法：python tools/diag_g06_loo.py <attachment.bin> <col>
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import numpy as np
from PIL import Image
import plan_digit_reader as pdr
from g06_ocr_collect import _mask_iou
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


def best_iou(mask: np.ndarray, tpls: list[np.ndarray]) -> float:
    best = 0.0
    for t in tpls:
        for dx in (-2, -1, 0, 1, 2):
            for dy in (-1, 0, 1):
                s = _mask_iou(mask, t, dx, dy)
                if s > best:
                    best = s
    return best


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
    print(f"{fname} col#{ci} x={cols[ci]}")
    print(f"  本列 OCR（严格列内）: {ocr_rows}")

    # 单字符掩膜模板池（来源带序号）
    pool: dict[str, list[np.ndarray]] = {}
    src: dict[str, list[int]] = {}
    for ri, (y0, y1) in enumerate(rows):
        hit = next((v for yc, v in ocr_rows.items() if y0 - 2 <= yc <= y1 + 2), None)
        if not hit:
            continue
        g = pdr.cell_glyph(im, (cols[ci][0], y0, cols[ci][1], y1))
        if g is None:
            continue
        mask = g < 160
        bl = blobs_of(mask)
        if len(bl) != len(hit):
            continue
        for ch, (a, b) in zip(hit, bl):
            pool.setdefault(ch, []).append(mask[:, a:b])
            src.setdefault(ch, []).append(ri)
    print(f"  字符池: {sorted(pool)}")

    tot_ocr = 0
    tot_loo = 0
    for ri, (y0, y1) in enumerate(rows):
        g = pdr.cell_glyph(im, (cols[ci][0], y0, cols[ci][1], y1))
        if g is None:
            continue
        mask = g < 160
        bl = blobs_of(mask)
        if not bl:
            continue
        ocr_val = next((v for yc, v in ocr_rows.items() if y0 - 2 <= yc <= y1 + 2), None)
        if not ocr_val:
            continue
        # 留一逐字符
        chars = []
        for a, b in bl:
            sub = mask[:, a:b]
            best, bs = None, 0.0
            for ch, tpls in pool.items():
                for t, srow in zip(tpls, src[ch]):
                    if srow == ri:
                        continue
                    for dx in (-2, -1, 0, 1, 2):
                        for dy in (-1, 0, 1):
                            sc = _mask_iou(sub, t, dx, dy)
                            if sc > bs:
                                bs, best = sc, ch
            chars.append((best, bs))
        loo = "".join(c for c, _ in chars)
        loo_s = min((s for _, s in chars), default=0.0)
        tot_ocr += int(ocr_val)
        tot_loo += int(loo) if loo.isdigit() else 0
        flag = "  ✅一致" if loo == ocr_val else "  ⚠️冲突"
        print(f"  band{ri:2d} OCR={ocr_val!r} 留一逐字={loo!r}(min IoU {loo_s:.3f})"
              f"{flag} {['%s:%.2f' % c for c in chars]}")
    print(f"  合计 OCR={tot_ocr} 留一={tot_loo}")


if __name__ == "__main__":
    main()
