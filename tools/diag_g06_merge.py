"""诊断：表格的**合并单元格**结构。

用途：计划表常见的两种形态——
      ① 一专业一行，计划数在一列里（杭电、浙大）；
      ② 一专业一行，计划数在**地市×性别矩阵**里（浙江警察学院）。
      ② 的表头是合并单元格：城市名横跨若干子列，
      只看「列线 + OCR 框」会误判哪一列是计划列。
      本工具打印**每条竖线在哪些 y 段存在**——竖线断掉的地方就是合并处。

用法：python tools/diag_g06_merge.py <source_id> [attach_idx]
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import g06_ocr_collect as g      # noqa: E402
import g06_plan_collect as gp    # noqa: E402
import plan_ocr as po            # noqa: E402
import plan_digit_reader as pdr  # noqa: E402

DB = ROOT / "data" / "gaokao.db"


def main(sid: int, want_idx: int) -> None:
    con = sqlite3.connect(DB)
    row = con.execute("""SELECT year,school_name,charter_url,local_path
                          FROM g06_plan_source WHERE source_id=?""",
                       (sid,)).fetchone()
    con.close()
    year, name, url, local = row
    print(f"#{sid} {year} {name}")
    page = Path(local).read_bytes() if local else g.g.fetch(url)
    html = gp.decode_raw(page)
    js = "weixin.qq.com" in (url or "") or "mp.weixin" in (url or "")
    atts = g.discover_attachments(html, url or "", js)

    from rapidocr_onnxruntime import RapidOCR
    import numpy as np
    from PIL import Image
    ocr = RapidOCR()

    idx = 0
    for k, (au, kind) in enumerate(atts[:8]):
        try:
            fp, raw = g.cached_download(au, year, f"{sid}_{k}", False)
            if not g._is_plan_image(fp, raw, kind):
                continue
            paths = [fp]
            if kind == "pdf":
                if g.parse_pdf_text_plan(fp):
                    continue
                paths = po.pdf_to_images(fp, ROOT / "data" / "g06" / "attachments",
                                         f"{sid}_{k}")
            for p in paths:
                if not po.usable_image(p, min_w=420) and kind != "pdf":
                    continue
                if idx != want_idx:
                    idx += 1
                    continue
                idx += 1
                im = Image.open(p).convert("L")
                dark = np.array(im) < 160
                h, w = dark.shape
                cols = pdr.find_columns(im, dark)
                rows = pdr.find_rows(im, dark)
                print(f"\n--- {p.name} size={im.size}  行带 {rows}")
                # 竖线在哪些 y 段存在
                print("    竖线存在区间（合并单元格 = 这里断开）:")
                for x in range(0, w):
                    col = dark[:, x]
                    # 10px 窗口内 ≥90% 墨 → 该 x 在这些 y 处是线
                    present = []
                    for y0 in range(0, h - 10, 5):
                        if col[y0:y0 + 10].mean() >= 0.9:
                            present.append(y0)
                    if len(present) >= 4:
                        segs = []
                        s = p = present[0]
                        for y in present[1:]:
                            if y - p <= 8:
                                p = y
                            else:
                                segs.append((s, p + 10))
                                s = p = y
                        segs.append((s, p + 10))
                        txt = " ".join(f"{a}-{b}" for a, b in segs)
                        print(f"      x={x:4d}  {txt}")
                # OCR 框按**中心**归列
                boxes = ocr(str(p))[0] or []
                print("    OCR 框（按 y 排序，列号 = 中心所在列）:")
                items = []
                for box, txt, sc in boxes:
                    xs = [q[0] for q in box]
                    ys = [q[1] for q in box]
                    items.append((min(ys), min(xs), max(xs), max(ys), txt, sc))
                for y0, x0, x1, y1, txt, sc in sorted(items)[:26]:
                    cxc = (x0 + x1) / 2
                    ci = -1
                    for i, (cx0, cx1) in enumerate(cols):
                        if cx0 <= cxc <= cx1:
                            ci = i
                            break
                    band = -1
                    for i, (ry0, ry1) in enumerate(rows):
                        if ry0 <= y0 <= ry1:
                            band = i
                            break
                    try:
                        s = f"{float(sc):.2f}"
                    except (TypeError, ValueError):
                        s = str(sc)
                    print(f"      b{band:2d} c{ci:2d} x[{x0:4.0f},{x1:4.0f}] "
                          f"y[{y0:4.0f},{y1:4.0f}] {s} {txt!r}")
        except Exception as e:
            print(f"    att{k} ERR {type(e).__name__}: {str(e)[:70]}")


if __name__ == "__main__":
    main(int(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 0)
