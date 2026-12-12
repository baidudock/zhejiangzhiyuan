#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""探测候选校方页面里到底有没有可用附件（只读）。

复用 etl/employment_official_collect.py 的解析函数，避免两套口径。
输出每个候选页的 PDF / 图片附件和正文长度，用来决定下一步补链。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "etl"))

import employment_official_collect as oc  # noqa: E402

CANDIDATES = [
    ("中国美术学院", 2024, "https://jiuye.caa.edu.cn/js.htm"),
    ("宁波大学科学技术学院", 2024, "https://www.ndky.edu.cn/detail/93305"),
    ("浙江传媒学院", 2023, "http://xxgk.cuz.edu.cn/info/1011/1599.htm"),
    ("浙江大学", 2024, "https://www.zju.edu.cn/xxgk/17975/list.htm"),
    ("浙江师范大学", 2023, "https://xxgk.zjnu.edu.cn/p3492c3361/list.htm"),
    ("浙江水利水电学院", 2024, "https://jiuye.zjweu.edu.cn/"),
    ("浙江越秀外国语学院", 2024, "https://www.zyufl.edu.cn/_upload/article/files/ca/d3/9e9ce75b4b13906d336a5ac07aff/031fffae-a666-4bab-952d-423e2cc0cda8.pdf"),
    ("温州商学院", 2024, "https://xxgk.wzbc.edu.cn/Art/Art_2130/Art_2130_130658.aspx"),
    ("温州职业技术学院", 2025, "https://jy.wzvtc.cn/news/view/aid/67931/tag/tzgg"),
]


def main() -> int:
    for school, year, url in CANDIDATES:
        print(f"\n=== {school} {year}  {url[:100]}")
        if url.lower().split("?")[0].endswith(".pdf"):
            print("   直接 PDF（跳过页面解析）")
            continue
        try:
            html = oc.decode(oc.get(url), url)
            exp = oc.expand_embedded(html)
            pdfs, imgs = oc.attachments(exp, url, "")
            body = oc.page_text(exp)
            n = len(re.sub(r"\s+", "", body))
            print(f"   页面 {len(html)} 字节 / 正文 {n} 字 / PDF {len(pdfs)} / 图 {len(imgs)}")
            for u in pdfs[:8]:
                print("     PDF", u[:140])
            for u in imgs[:5]:
                print("     IMG", u[:140])
            # 列出所有锚文本里带「就业质量报告」的链接，供二次定位
            for m in re.finditer(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
                                 exp, re.I | re.S):
                txt = re.sub(r"<[^>]+>", "", m.group(2))
                txt = re.sub(r"\s+", "", txt)
                if "就业" in txt and ("报告" in txt or "质量" in txt):
                    print("     链接", txt[:50], "→", m.group(1)[:130])
        except Exception as e:
            print(f"   × {type(e).__name__}: {str(e)[:120]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
