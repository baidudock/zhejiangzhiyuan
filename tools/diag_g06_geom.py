"""诊断：把某张计划图的**真实版面**打印出来。

用途：OCR 出来的专业名和数字格对不上时，先看版面到底长什么样
      ——列线在哪、每个 OCR 框的 x 范围是什么、表头在哪。
      不看版面就改对齐逻辑，等于瞎猜。

用法：python tools/diag_g06_geom.py <source_id>
"""
from __future__ import annotations

import re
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
ATT = ROOT / "data" / "g06" / "attachments"


def main(sid: int) -> None:
    con = sqlite3.connect(DB)
    row = con.execute("""SELECT year,school_name,charter_url,local_path
                          FROM g06_plan_source WHERE source_id=?""",
                       (sid,)).fetchone()
    con.close()
    year, name, url, local = row
    print(f"#{sid} {year} {name}\n  {url}")
    page = Path(local).read_bytes() if local else g.g.fetch(url)
    html = gp.decode_raw(page)
    js = "weixin.qq.com" in (url or "") or "mp.weixin" in (url or "")
    atts = g.discover_attachments(html, url or "", js)

    from rapidocr_onnxruntime import RapidOCR
    import numpy as np
    from PIL import Image
    ocr = RapidOCR()

    for k, (au, kind) in enumerate(atts[:8]):
        try:
            fp, raw = g.cached_download(au, year, f"{sid}_{k}", False)
            if not g._is_plan_image(fp, raw, kind):
                continue
            paths = [fp]
            if kind == "pdf":
                if g.parse_pdf_text_plan(fp):
                    continue
                paths = po.pdf_to_images(fp, ATT, f"{sid}_{k}")
            for pi, p in enumerate(paths):
                if not po.usable_image(p, min_w=420) and kind != "pdf":
                    continue
                im = Image.open(p).convert("L")
                dark = np.array(im) < 160
                cols = pdr.find_columns(im, dark)
                rows = pdr.find_rows(im, dark)
                print(f"\n--- att{k} p{pi} {p.name} size={im.size}")
                print(f"    列线: {cols}")
                print(f"    行带: {rows[:12]}{' ...' if len(rows) > 12 else ''}")
                loc = g.locate_plan_column(ocr, p)
                print(f"    plan_col: {loc}")
                boxes = ocr(str(p))[0] or []
                print(f"    OCR 框 {len(boxes)} 个（按 x 排序，前 40）:")
                items = []
                for box, txt, sc in boxes:
                    xs = [q[0] for q in box]
                    ys = [q[1] for q in box]
                    items.append((min(xs), max(xs), min(ys), max(ys), txt, sc))
                for x0, x1, y0, y1, txt, sc in sorted(items, key=lambda t: (t[0], t[2]))[:40]:
                    try:
                        s = f"{float(sc):.2f}"
                    except (TypeError, ValueError):
                        s = str(sc)
                    print(f"      x[{x0:5.0f},{x1:5.0f}] y[{y0:5.0f},{y1:5.0f}] "
                          f"{s} {txt!r}")
        except Exception as e:
            print(f"    att{k} ERR {type(e).__name__}: {str(e)[:70]}")


if __name__ == "__main__":
    for s in ([int(x) for x in sys.argv[1:]] or [79]):
        main(s)
