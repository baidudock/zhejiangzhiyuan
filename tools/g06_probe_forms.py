#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""G-06 剩余失败源形态探测（只读，不写库）。

12 个 `no_plan_table` 源全是「三位一体」章程。它们抽不出计划表的原因各不相同：
  - `image_body`：博达建站把正文渲染成图片（`vsb_pdf_image_data` JS 数组），
    计划表在图里，必须 OCR；
  - `pdf_attach`：正文是 PDF 附件（`/__local/...pdf` 或 href 指向 pdf）；
  - `spa_shell`：SPA 路由（`#/article?...`），静态抓取只有空壳，要打后端接口；
  - `empty_shell`：正文容器为空且无附件，页面本身没内容；
  - `no_table`：有正文但没有计划表（可能计划表在另一页）。

用法：
    python tools/g06_probe_forms.py            # 探测并输出分类
    python tools/g06_probe_forms.py --json     # 输出 JSON
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "gaokao.db"


def classify(html: str) -> tuple[str, dict]:
    """按特征给页面归类，返回 (类别, 细节)。"""
    detail: dict = {}

    # 1) 博达图片正文
    m = re.search(r'vsb_pdf_image_data\s*=\s*\[(.*?)\]', html, re.S)
    if m:
        imgs = re.findall(r'"([^"]+)"', m.group(1))
        detail["images"] = imgs
        detail["n_images"] = len(imgs)
        if imgs:
            return "image_body", detail

    # 2) PDF 附件
    pdfs = re.findall(r'(?:href|src)="([^"]*\.pdf[^"]*)"', html, re.I)
    if pdfs:
        detail["pdfs"] = pdfs
        return "pdf_attach", detail

    # 3) SPA 路由
    if re.search(r'#/article', html) or re.search(r'<div id="app"', html):
        return "spa_shell", detail

    # 4) 正文容器是否为空
    for pat in (r'<div id="vsb_content">(.*?)</div>\s*</div>',
                r'<div class="v_news_content">(.*?)</div>',
                r'<div class="content">(.*?)</div>'):
        mm = re.search(pat, html, re.S | re.I)
        if mm:
            txt = re.sub(r"<[^>]+>", " ", mm.group(1))
            txt = re.sub(r"\s+", " ", txt).strip()
            detail["body_chars"] = len(txt)
            if len(txt) < 50:
                return "empty_shell", detail
            break

    # 5) 有正文但没表
    n_tbl = len(re.findall(r"<table", html, re.I))
    detail["tables"] = n_tbl
    return "no_table", detail


def main() -> None:
    con = sqlite3.connect(DB)
    rows = list(con.execute(
        "SELECT year, school_name, charter_url, local_path "
        "FROM g06_plan_source WHERE parse_status <> 'ok' ORDER BY year, school_name"))
    con.close()

    out = []
    for year, school, url, lp in rows:
        p = ROOT / (lp or "")
        rec = {"year": year, "school": school, "url": url,
               "cached": p.exists()}
        if p.exists():
            html = p.read_text(encoding="utf-8", errors="ignore")
            kind, detail = classify(html)
            rec["kind"] = kind
            rec["detail"] = detail
        else:
            rec["kind"] = "no_cache"
            rec["detail"] = {}
        out.append(rec)

    if "--json" in sys.argv:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    by_kind: dict[str, list] = {}
    for r in out:
        by_kind.setdefault(r["kind"], []).append(r)

    print(f"共 {len(out)} 个失败源\n")
    for kind, items in sorted(by_kind.items(), key=lambda x: -len(x[1])):
        print(f"== {kind}（{len(items)}）==")
        for r in items:
            extra = ""
            d = r["detail"]
            if r["kind"] == "image_body":
                extra = f" {d.get('n_images')} 张图"
            elif r["kind"] == "pdf_attach":
                extra = f" PDF: {d.get('pdfs', [''])[0][:60]}"
            elif r["kind"] == "empty_shell":
                extra = f" 正文 {d.get('body_chars', 0)} 字"
            elif r["kind"] == "no_table":
                extra = f" 表格 {d.get('tables', 0)} 个"
            print(f"  {r['year']} {r['school']:<14}{extra}")
        print()


if __name__ == "__main__":
    main()
