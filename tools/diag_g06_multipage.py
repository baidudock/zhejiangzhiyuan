"""诊断：跨页表格里「读数与专业行对不上」时到底丢掉了什么。

背景（G-06 OCR 回退）：
  杭电 2026（29 行 / 410 人）走通了，但浙江警察学院 2024 报「12 行 / 1050 人」，
  浙江海洋大学 2024 报「8 行 / 110 人」——这两校**没有官方总量**，
  对账闸门只能验「非空」，验不了「完整」。
  所以必须逐页看清楚：哪几页读到了数、哪几页读到了专业名、
  两者对不上时丢的是什么。

用法：python tools/diag_g06_multipage.py <source_id> [<source_id> ...]
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import g06_ocr_collect as g          # noqa: E402
import g06_plan_collect as gp        # noqa: E402
import plan_ocr as po                # noqa: E402

DB = ROOT / "data" / "gaokao.db"
ATT = ROOT / "data" / "g06" / "attachments"


def diag(sid: int) -> None:
    con = sqlite3.connect(DB)
    row = con.execute("""SELECT source_id,year,school_name,charter_url,local_path
                          FROM g06_plan_source WHERE source_id=?""",
                       (sid,)).fetchone()
    con.close()
    if not row:
        print(f"#{sid} 不存在")
        return
    _, year, name, url, local = row
    print(f"\n{'=' * 70}\n#{sid} {year} {name}\n  url={url}")
    page = Path(local).read_bytes() if local else g.g.fetch(url)
    html = gp.decode_raw(page)
    js = "weixin.qq.com" in (url or "") or "mp.weixin" in (url or "")
    total = g.official_total(re.sub(r"<[^>]+>", " ", html))
    print(f"  官方总量 = {total}")
    atts = g.discover_attachments(html, url or "", js)
    print(f"  附件 {len(atts)} 个")

    from rapidocr_onnxruntime import RapidOCR
    ocr = RapidOCR()

    pages: list[tuple[Path, str]] = []
    for k, (au, kind) in enumerate(atts[:8]):
        try:
            fp, raw = g.cached_download(au, year, f"{sid}_{k}", False)
            if not g._is_plan_image(fp, raw, kind):
                continue
            paths = [fp]
            if kind == "pdf":
                if g.parse_pdf_text_plan(fp):
                    print(f"    att{k} PDF 有文本层（已由正文分支处理）")
                    continue
                paths = po.pdf_to_images(fp, ATT, f"{sid}_{k}")
            for p in paths:
                if not po.usable_image(p, min_w=420) and kind != "pdf":
                    continue
                pages.append((p, au))
        except Exception as e:
            print(f"    att{k} skip {type(e).__name__}: {str(e)[:60]}")

    print(f"  计划图页 {len(pages)} 页")
    plan_col = plan_col_idx = hdr_y = None
    hdr_page = -1
    for pi, (p, _au) in enumerate(pages):
        loc = g.locate_plan_column(ocr, p)
        if loc:
            plan_col, plan_col_idx = loc[0], loc[1]
            if loc[2] >= 0:
                hdr_y, hdr_page = (loc[2], loc[3]), pi
            print(f"    p{pi}: 表头 → 列#{loc[1]} x={loc[0]} hdr_y={loc[2]}..{loc[3]}")
            break

    multipage = len(pages) > 1
    tot_items = tot_digits = 0
    for pi, (p, au) in enumerate(pages):
        try:
            items = g.ocr_one(ocr, p, True)
            raw: list = []
            ws: list = []
            items = g.column_repair(ocr, p, items, total, plan_col, plan_col_idx,
                                    use_total=not multipage,
                                    hdr_y=(hdr_y if pi == hdr_page else None),
                                    raw_out=raw, widths_out=ws)
            ndig = len(raw[0]) if raw else 0
            vals = [v for (_i, v, _s) in (raw[0] if raw else [])]
            print(f"    p{pi}: 专业行 {len(items)} / 数字格 {ndig} "
                  f"/ 值 {[v for v in vals if v]} "
                  f"/ None 数 {sum(1 for v in vals if v is None)}")
            tot_items += len(items)
            tot_digits += ndig
            for it in items:
                print(f"        {it.get('major_name')!r} = {it.get('plan_count')}")
        except Exception as e:
            print(f"    p{pi}: ERR {type(e).__name__}: {str(e)[:70]}")
    print(f"  合计：专业行 {tot_items} / 数字格 {tot_digits}")


if __name__ == "__main__":
    ids = [int(x) for x in sys.argv[1:]] or [20]
    for s in ids:
        diag(s)
