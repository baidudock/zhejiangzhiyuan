"""判决性测试：争议格的第一个字形到底是「9」还是「6」？

拿同列其它格子里**已知**的数字字形做 IoU 比对：
  '9'  ← band11 的 '190'
  '6'  ← band8  的 '60'
  '0'  ← band8  的 '60' 的第二位
若争议字形与 '9' 的 IoU 远高于与 '6'，则 OCR 的 '06' 是**误读**，
图上写的是 90 —— 且 76(男)+14(女)=90、总计 966+84=1050，两条独立算术都对得上。

用法：python tools/diag_g06_iou.py <attachment.bin> <col> <band> <ref_band>
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import numpy as np
from PIL import Image
import plan_digit_reader as pdr


def blobs_of(mask: np.ndarray) -> list[tuple[int, int]]:
    colink = mask.sum(axis=0)
    out = []
    i = 0
    while i < w_of(mask):
        if colink[i] == 0:
            i += 1
            continue
        j = i
        while j < len(colink) and colink[j] > 0:
            j += 1
        out.append((i, j))
        i = j
    return out


def w_of(mask: np.ndarray) -> int:
    return mask.shape[1]


def iou(a: np.ndarray, b: np.ndarray) -> float:
    """对齐左上角后的 IoU（先按 bbox 裁到同样大小不缩放）。"""
    h = max(a.shape[0], b.shape[0])
    w = max(a.shape[1], b.shape[1])
    A = np.zeros((h, w), dtype=bool)
    B = np.zeros((h, w), dtype=bool)
    A[:a.shape[0], :a.shape[1]] = a
    B[:b.shape[0], :b.shape[1]] = b
    u = (A | B).sum()
    return float((A & B).sum()) / u if u else 0.0


def main() -> None:
    fname, ci_s, band_s, ref_band_s = sys.argv[1:5]
    ci, band, ref_band = int(ci_s), int(band_s), int(ref_band_s)
    path = ROOT / "data" / "g06" / "attachments" / fname
    im = Image.open(path).convert("L")
    dark = np.array(im) < 160
    cols = pdr.find_columns(im, dark)
    rows = pdr.find_rows(im, dark)

    def glyphs_of(b: int) -> list[np.ndarray]:
        y0, y1 = rows[b]
        g = pdr.cell_glyph(im, (cols[ci][0], y0, cols[ci][1], y1))
        if g is None:
            return []
        mask = g < 160
        out = []
        for a, bb in blobs_of(mask):
            out.append(mask[:, a:bb])
        return out

    tgt = glyphs_of(band)
    ref = glyphs_of(ref_band)
    print(f"争议 band{band} 字形数 {len(tgt)}  参考 band{ref_band} 字形数 {len(ref)}")
    print(f"  争议: {[g.shape for g in tgt]}")
    print(f"  参考: {[g.shape for g in ref]}")
    for ti, tg in enumerate(tgt):
        print(f"  争议字形#{ti}:")
        for ri, rg in enumerate(ref):
            print(f"    vs 参考#{ri} {rg.shape} → IoU {iou(tg, rg):.4f}")


if __name__ == "__main__":
    main()
