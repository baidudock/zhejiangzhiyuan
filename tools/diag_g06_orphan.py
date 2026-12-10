"""诊断：专业名列里的**折行第二行**是不是被 OCR 检测器漏掉了。

背景（坑 #72 补充）：
  杭电 2026 的「计算机科学与技」在图上是**两行**：
    第一行 y=49..63  → 「计算机科学与技」（7 字）
    第二行 y=70..83  → x=59..72 处还有一小块墨迹（13px 宽，与一个字等宽）
  OCR 的**检测**环节漏掉了第二行（和漏掉孤立小数字是同一个盲区），
  于是专业名少一个字。
  「认出表 ≠ 认全行」的又一种姿势：**认全了第一行，没认全第二行**。

用法：python tools/diag_g06_orphan.py <image.bin> <name_col_x0> <name_col_x1>
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import plan_digit_reader as pdr  # noqa: E402


def ink_lines(dark: np.ndarray, x0: int, x1: int) -> list[tuple[int, int]]:
    """把一条列带里的墨迹按**文字行**（连续 y 段）切出来。"""
    band = dark[:, x0:x1]
    prof = band.sum(axis=1)
    lines: list[tuple[int, int]] = []
    i = 0
    while i < len(prof):
        if prof[i] > 0:
            j = i
            while j < len(prof) and prof[j] > 0:
                j += 1
            lines.append((i, j - 1))
            i = j
        else:
            i += 1
    return lines


def x_blobs(dark: np.ndarray, y0: int, y1: int, x0: int, x1: int):
    b = dark[y0:y1 + 1, x0:x1]
    prof = b.sum(axis=0)
    out = []
    i = 0
    while i < len(prof):
        if prof[i] > 0:
            j = i
            while j < len(prof) and prof[j] > 0:
                j += 1
            out.append((i + x0, j - 1 + x0))
            i = j
        else:
            i += 1
    return out


def main(path: str, x0: int, x1: int) -> None:
    im = Image.open(path).convert("L")
    dark = np.array(im) < 160
    rows = pdr.find_rows(im, dark)
    print(f"{path}  size={im.size}  名列 x=({x0},{x1})  行带 {len(rows)}")
    for i, (ry0, ry1) in enumerate(rows):
        # 带内的文字行（去掉横线本身：横线贯通整行）
        seg = dark[ry0:ry1 + 1, x0:x1]
        prof = seg.sum(axis=1)
        lines = []
        k = 0
        while k < len(prof):
            if prof[k] > 0:
                j = k
                while j < len(prof) and prof[j] > 0:
                    j += 1
                if (j - k) < (ry1 - ry0) * 0.9:      # 贯通整行的是横线
                    lines.append((ry0 + k, ry0 + j - 1))
                k = j
            else:
                k += 1
        if not lines:
            print(f"  band{i:2} y[{ry0},{ry1}]  （无文字行）")
            continue
        desc = []
        for (ly0, ly1) in lines:
            bl = x_blobs(dark, ly0, ly1, x0, x1)
            desc.append(f"行y[{ly0},{ly1}] blob{len(bl)} "
                        f"x[{bl[0][0] if bl else '?'},{bl[-1][1] if bl else '?'}]")
        print(f"  band{i:2} y[{ry0},{ry1}]  {len(lines)} 个文字行: " + " | ".join(desc))


if __name__ == "__main__":
    p = sys.argv[1]
    a = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    b = int(sys.argv[3]) if len(sys.argv) > 3 else 133
    main(p, a, b)
