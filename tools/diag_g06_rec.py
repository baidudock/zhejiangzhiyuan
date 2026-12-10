"""判决性实验：两种办法能否读出被 OCR 读错的格子（浙江警察学院 2025 → 应为 90，OCR 读成 06）。

办法 A：**只用识别、不用检测**（rec-only）。
  RapidOCR 的检测器给出的框是 x[192,212]，而真实墨迹是 x[194,207]——
  框多带了边距，还会把邻近笔画带进来。
  直接把墨迹 bbox 裁出来送识别器，可能得到不同的结果。

办法 B：**留一法字形分类器**（用同表其它格的字形做模板，禁用本格自身）。
  整格模板是**自证循环**：模板正是从本格自己的 OCR 读数建的，
  所以「06」对自己的模板恒为 1.000，永远发现不了错。
  把模板来源扩到**整张表的其它格**，且逐格排除自身，
  才能得到一个真正的交叉验证。

用法：python tools/diag_g06_rec.py <attachment.bin> <col>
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


def rec_only(ocr, img: Image.Image) -> str:
    """只跑识别器（不做检测）。"""
    try:
        from rapidocr_onnxruntime import RapidOCR as _R
    except Exception:
        return "?"
    try:
        res = ocr(np.array(img), use_det=False, use_cls=False, use_rec=True)
    except TypeError:
        try:
            res = ocr(np.array(img), use_det=False)
        except Exception:
            return "?"
    except Exception:
        return "?"
    if not res:
        return "?"
    r = res[0]
    if isinstance(r, (list, tuple)) and r and isinstance(r[0], (list, tuple)):
        r = r[0]
    if isinstance(r, (list, tuple)) and len(r) >= 1:
        txt = r[0]
        if isinstance(txt, (list, tuple)):
            txt = txt[0]
        return str(txt)
    return "?"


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

    print("\n--- 办法 A：rec-only（墨迹 bbox，去网格线）")
    for ri, (y0, y1) in enumerate(rows):
        g = pdr.cell_glyph(im, (cols[ci][0], y0, cols[ci][1], y1))
        if g is None:
            continue
        whole = next((v for yc, v in ocr_rows.items() if y0 - 2 <= yc <= y1 + 2), None)
        outs = []
        for scale in (1, 2, 3, 4):
            img = Image.fromarray(g).resize((g.shape[1] * scale, g.shape[0] * scale),
                                            Image.LANCZOS)
            outs.append(f"{rec_only(ocr, img)}@{scale}")
        print(f"  band{ri:2d} 整格OCR={whole!r}  rec-only={outs}")

    print("\n--- 办法 B：留一法逐字符（模板来自**整表**所有格）")
    # 收集全表所有「纯数字 OCR 读数 + 墨迹块数 == 位数」的格
    pool: dict[str, list[tuple[np.ndarray, tuple]]] = {}
    cells = []          # (row, col, label, glyph)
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
            cells.append((ri, cj, hit, g, mask, bl))
            for ch, (a, b) in zip(hit, bl):
                pool.setdefault(ch, []).append((mask[:, a:b], (ri, cj)))
    print(f"  参与池的格数 {len(cells)}  字符池 {sorted(pool)}")

    from g06_ocr_collect import _mask_iou
    for ri, cj, hit, g, mask, bl in cells:
        if cj != ci:
            continue
        chars = []
        for a, b in bl:
            sub = mask[:, a:b]
            best, bs = None, 0.0
            for ch, tpls in pool.items():
                for t, srow in tpls:
                    if srow == (ri, cj):
                        continue
                    for dx in (-2, -1, 0, 1, 2):
                        for dy in (-1, 0, 1):
                            sc = _mask_iou(sub, t, dx, dy)
                            if sc > bs:
                                bs, best = sc, ch
            chars.append((best, bs))
        loo = "".join(c or "?" for c, _ in chars)
        loo_s = min((s for _, s in chars), default=0.0)
        flag = "  ✅" if loo == hit else "  ⚠️冲突"
        print(f"  b{ri:2d} c{cj} 整格OCR={hit!r} 留一逐字={loo!r}"
              f"(min IoU {loo_s:.3f}){flag}")


if __name__ == "__main__":
    main()
