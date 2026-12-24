"""实验：逐字符（blob）匹配能否读出被整格 OCR 读错的格子。

背景（浙江警察学院 2025「经济犯罪侦查」格）：
  图上写的是 **90**，RapidOCR 读成 **06**。
  而整格模板正是**从这个格子自己**建的 → 相关系数 1.000 → 自证循环，
  模板永远发现不了自己的错。对账闸门只能整源拒绝（缺 84 人），不能修复。

假设：
  单字符模板可以从**同一列的其它格子**学到（190 → 9、102 → 1/0/2 …），
  逐 blob 匹配时**排除本格自身的模板**，就能读出正确的 90。

本脚本验证该假设。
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
    """按墨迹列的空白间隙切块（mask: 布尔图）。"""
    h, w = mask.shape
    colink = mask.sum(axis=0)
    out = []
    i = 0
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
    im = Image.open(path).convert("L")
    dark = np.array(im) < 160
    cols = pdr.find_columns(im, dark)
    rows = pdr.find_rows(im, dark)
    ocr = RapidOCR()
    boxes = ocr(str(path))[0] or []

    # 本列的 OCR 读数（**必须严格落在列内**，不许 ±40 渗漏邻列）
    ocr_rows: dict[int, str] = {}
    for box, txt, _ in boxes:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cx = (min(xs) + max(xs)) / 2
        t = txt.replace(" ", "")
        if cols[ci][0] <= cx <= cols[ci][1] and t.isdigit() and len(t) <= 3:
            ocr_rows[int((min(ys) + max(ys)) / 2)] = t
    print(f"{fname} col#{ci} x={cols[ci]}")
    print(f"  本列 OCR 读数（严格列内）: {ocr_rows}")

    # 单字符模板池：来自本列**各格**的 OCR 读数切分（按 blob 配对）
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
            print(f"  ⚠ band{ri} blob 数 {len(bl)} ≠ OCR 位数 {len(hit)}"
                  f"（{hit}）")
            continue
        for ch, (a, b) in zip(hit, bl):
            sub = g[:, a:b]
            pool.setdefault(ch, []).append(pdr.normalize(sub))
            src.setdefault(ch, []).append(ri)
    print(f"  单字符模板池: {sorted(pool)}")

    for ri, (y0, y1) in enumerate(rows):
        g = pdr.cell_glyph(im, (cols[ci][0], y0, cols[ci][1], y1))
        if g is None:
            continue
        mask = g < 160
        bl = blobs_of(mask)
        if not bl:
            continue
        ocr_val = next((v for yc, v in ocr_rows.items() if y0 - 2 <= yc <= y1 + 2), None)
        # 逐 blob 匹配，**排除本格来源的模板**
        chars = []
        for a, b in bl:
            sub = g[:, a:b]
            q = pdr.normalize(sub)
            best, bs = None, -1e9
            for ch, tpls in pool.items():
                for t, srow in zip(tpls, src[ch]):
                    if srow == ri:
                        continue
                    sc = float((q * t).mean())
                    if sc > bs:
                        bs, best = sc, ch
            chars.append((best, bs))
        loo = "".join(c for c, _ in chars)
        loo_s = min((s for _, s in chars), default=0.0)
        flag = "  ✅" if ocr_val and loo == ocr_val else ("  ⚠️" if ocr_val else "  ")
        print(f"  band{ri:2d} 墨迹{g.shape[1]}x{g.shape[0]} blobs={len(bl)} "
              f"OCR={ocr_val!r} 留一逐字={loo!r}({loo_s:.3f}){flag} "
              f"{['%s:%.2f' % c for c in chars]}")


if __name__ == "__main__":
    main()
