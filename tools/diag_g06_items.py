"""诊断：打印某个源最终产出的 items（专业名 + 计划数）。

用法：python tools/diag_g06_items.py <source_id>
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

DB = ROOT / "data" / "gaokao.db"


def main(sid: int) -> None:
    con = sqlite3.connect(DB)
    row = con.execute("""SELECT year,school_name,charter_url,local_path
                          FROM g06_plan_source WHERE source_id=?""",
                       (sid,)).fetchone()
    con.close()
    year, name, url, local = row
    page = Path(local).read_bytes() if local else gp.fetch(url)
    page_html = gp.decode_raw(page)
    js_escaped = "weixin.qq.com" in url or "mp.weixin" in url
    import re
    total = gc.official_total(re.sub(r"<[^>]+>", " ", page_html))
    print(f"#{sid} {year} {name}  官方总量={total}")

    from rapidocr_onnxruntime import RapidOCR
    ocr = RapidOCR()
    attachments = gc.discover_attachments(page_html, url, js_escaped)
    print(f"附件 {len(attachments)} 个")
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
        except Exception as e:
            print(f"  att{k} skip {type(e).__name__}: {str(e)[:50]}")

    plan_col = plan_col_idx = None
    hdr_y = None
    hdr_page = -1
    for pi, (p, _au) in enumerate(pages):
        loc = gc.locate_plan_column(ocr, p)
        if loc:
            plan_col, plan_col_idx = loc[0], loc[1]
            if loc[2] >= 0:
                hdr_y = (loc[2], loc[3])
                hdr_page = pi
            print(f"  plan_col 页{pi}: {loc}")
            break

    multipage = len(pages) > 1
    page_reads, page_widths, page_items = [], [], []
    for pi, (p, au) in enumerate(pages):
        items = gc.ocr_one(ocr, p, True)
        raw, ws = [], []
        items = gc.column_repair(ocr, p, items, total, plan_col, plan_col_idx,
                                  use_total=not multipage,
                                  hdr_y=(hdr_y if pi == hdr_page else None),
                                  raw_out=raw, widths_out=ws)
        print(f"  页{pi} items={len(items)}")
        for it in items:
            print(f"      {it.get('major_name')!r} = {it.get('plan_count')!r}")
        page_items.append(items)
        page_reads.append(raw[0] if raw else [])
        page_widths.append(ws)

    got = []
    if multipage:
        got = gc._resolve_multipage(page_reads, page_widths, page_items,
                                    total, pages, url)
    else:
        for (p, au), items in zip(pages, page_items):
            got += gc.clean_items(items, url, au, "ocr")
    print(f"\n最终 {len(got)} 行，合计 {sum(x['plan_count'] for x in got)}")
    for x in got:
        print(f"  {x['major_name']!r} = {x['plan_count']}  remark={x.get('remark')!r}")
    ok, why = gc.reconcile(got, total)
    print(f"对账: {ok} {why}")


if __name__ == "__main__":
    main(int(sys.argv[1]))
