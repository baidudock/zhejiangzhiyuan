"""体检：对每个源检查「模板标签是否来自本列」。

★ 这是**自证循环**的检测器：
  `digit_column_read` 用 ±40px 窗口收集 OCR 数字标签，
  而模板像素取自本列。若标签其实来自**邻列**，
  模板就是「用邻列的数字标注本列的墨迹」→ 匹配恒为 1.000，
  模板匹配**没有任何验证能力**。

用法：python tools/diag_g06_leakall.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import g06_ocr_collect as gc      # noqa: E402
import g06_plan_collect as gp     # noqa: E402
import plan_ocr as po             # noqa: E402
import plan_digit_reader as pdr  # noqa: E402

import numpy as np
from PIL import Image
from rapidocr_onnxruntime import RapidOCR

DB = ROOT / "data" / "gaokao.db"


def main() -> None:
    con = sqlite3.connect(DB)
    rows = list(con.execute("""SELECT source_id,year,school_name,charter_url,local_path
                                 FROM g06_plan_source
                                WHERE parse_status='no_plan_table'
                                ORDER BY year,school_name"""))
    con.close()
    ocr = RapidOCR()
    for sid, year, name, url, local in rows:
        try:
            page = Path(local).read_bytes() if local else gp.fetch(url)
            page_html = gp.decode_raw(page)
            js = "weixin.qq.com" in url or "mp.weixin" in url
            attachments = gc.discover_attachments(page_html, url, js)
            pages = []
            for k, (au, kind) in enumerate(attachments[:8]):
                try:
                    fp, raw = gc.cached_download(au, year, f"{sid}_{k}", False)
                    if not gc._is_plan_image(fp, raw, kind):
                        continue
                    paths = [fp]
                    if kind == "pdf":
                        if gc.parse_pdf_text_plan(fp):
                            continue
                        paths = po.pdf_to_images(fp, gc.ATT, f"{sid}_{k}")
                    for p in paths:
                        if not po.usable_image(p, min_w=420) and kind != "pdf":
                            continue
                        pages.append((p, au))
                except Exception:
                    pass
            if not pages:
                continue
            loc = gc.locate_plan_column(ocr, pages[0][0])
            if not loc:
                continue
            pcol, cidx = loc[0], loc[1]
            im = Image.open(pages[0][0]).convert("L")
            dark = np.array(im) < 160
            cols = pdr.find_columns(im, dark)
            rws = pdr.find_rows(im, dark)
            boxes = ocr(str(pages[0][0]))[0] or []
            x0, x1 = pcol
            leak = strict = 0
            for box, txt, _ in boxes:
                xs = [q[0] for q in box]
                ys = [q[1] for q in box]
                cx = (min(xs) + max(xs)) / 2
                t = txt.replace(" ", "")
                if not (t.isdigit() and len(t) <= 3):
                    continue
                if not (x0 - 40 <= cx <= x1 + 40):
                    continue
                if x0 <= cx <= x1:
                    strict += 1
                else:
                    leak += 1
                    print(f"  ★ 泄漏 sid={sid} {year} {name} 标签 {t!r} 框x"
                          f"[{int(min(xs))},{int(max(xs))}] 列=({x0},{x1})")
            print(f"#{sid} {year} {name} plan_col=({x0},{x1}) "
                  f"列内标签 {strict} / 邻列泄漏 {leak}")
        except Exception as e:
            print(f"#{sid} {year} {name} ERR {type(e).__name__}: {str(e)[:60]}")


if __name__ == "__main__":
    main()
