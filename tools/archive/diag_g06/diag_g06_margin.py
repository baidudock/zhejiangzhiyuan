"""测量：留一法逐字符匹配的**判别余量**（margin）。

要回答的问题：交叉验证能不能把「OCR 读错」和「OCR 读对」区分开？
判据不是「留一读数与 OCR 不同」就改，而是：
  - 留一读数的**每一位** IoU 都 ≥ 高阈值（证据强）
  - 且若强行采纳 OCR 的读法，IoU 明显更低（余量大）

对每一格打印：
  OCR 读法下每位字形的**最优** IoU（强制按 OCR 的字符去匹配）
  留一读法下每位字形的 IoU
用法：python tools/diag_g06_margin.py <attachment.bin> <col>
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


def best_iou_for(mask: np.ndarray, ch: str, tpls: list[np.ndarray],
                 skip=None) -> float:
    best = 0.0
    for t, sid in tpls:
        if skip is not None and sid == skip:
            continue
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

    # 全表所有「数字读数 + 墨迹块数一致」的格
    cells = []
    pool: dict[str, list] = {}
    for cj, (x0, x1) in enumerate(cols):
        crows = {}
        for box, txt, _ in boxes:
            xs = [p[0] for p in box]
            ys = [p[1] for p in box]
            cx = (min(xs) + max(xs)) / 2
            t = txt.replace(" ", "")
            if x0 <= cx <= x1 and t.isdigit() and len(t) <= 3:
                crows[int((min(ys) + max(ys)) / 2)] = t
        for ri, (y0, y1) in enumerate(rows):
            hit = next((v for yc, v in crows.items() if y0 - 2 <= yc <= y1 + 2), None)
            if not hit:
                continue
            g = pdr.cell_glyph(im, (x0, y0, x1, y1))
            if g is None:
                continue
            mask = g < 160
            bl = blobs_of(mask)
            if len(bl) != len(hit):
                continue
            cells.append((ri, cj, hit, mask, bl))
            for ch, (a, b) in zip(hit, bl):
                pool.setdefault(ch, []).append((mask[:, a:b], (ri, cj)))
    print(f"{fname} 池格数 {len(cells)}  字符池 {sorted(pool)}")
    print(f"{'格':>10} {'OCR':>5} {'留一':>5} {'OCR位IoU':<18} {'留一位IoU':<18} 判定")
    for ri, cj, hit, mask, bl in cells:
        if cj != ci:
            continue
        ocr_iou = []
        loo_iou = []
        loo_ch = []
        for k, (a, b) in enumerate(bl):
            sub = mask[:, a:b]
            ocr_iou.append(best_iou_for(sub, hit[k], pool.get(hit[k], []),
                                        skip=(ri, cj)))
            best, bs = None, 0.0
            for ch, tpls in pool.items():
                s = best_iou_for(sub, ch, tpls, skip=(ri, cj))
                if s > bs:
                    bs, best = s, ch
            loo_iou.append(bs)
            loo_ch.append(best)
        loo = "".join(c or "?" for c in loo_ch)
        agree = loo == hit
        verdict = "一致" if agree else ("改判(证据强)" if min(loo_iou) >= 0.85
                                       and min(ocr_iou) < 0.80 else "冲突但证据弱")
        print(f"b{ri:2d}c{cj:<2d} {hit:>5} {loo:>5} "
              f"{','.join(f'{v:.3f}' for v in ocr_iou):<18} "
              f"{','.join(f'{v:.3f}' for v in loo_iou):<18} {verdict}")


if __name__ == "__main__":
    main()
