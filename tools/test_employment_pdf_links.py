"""G-19 附件发现回归：PDF 不只在 href，也可能挂在播放器属性里。

事故来源（2026-12-15，滁州学院 2024 届）：
  校方正文只有 `<div pdfsrc="/_upload/...pdf" ...>`，没有 <a href=...pdf>。
  旧 `pdf_links()` 只扫 href，把这份官方原件记成「无 PDF / 正文过短」，
  于是 NCSS 专题页给出的链接看起来仍然「取不到」。

本测试只读，不碰数据库。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

from employment_report_import import pdf_links  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", name)


BASE = "https://job.chzu.edu.cn/2025/0227/c12373a314511/page.htm"

# 真实页面同款：播放器 div 上的 pdfsrc
real = ('<div class="entry"><p><div pdfsrc="/_upload/article/files/a7/ea/'
        '3599d23c43e19a9fdce8ee2614e5/c8710a7e-14dd-4b05-b2c2-2cd573d1d9bf.pdf" '
        'swsrc="/_upload/...swf" class="wp_pdf_player"></div></p></div>')
links = pdf_links(real, BASE)
ok(len(links) == 1, "播放器 pdfsrc 能发现 PDF")
ok(links[0].startswith("https://job.chzu.edu.cn/_upload/")
   and links[0].endswith(".pdf"), "相对路径按校方页面 base 补齐")

# 其他属性写法 + 查询串 + 去重
mixed = ('<a href="/a/one.pdf">1</a><div data-pdf="/b/two.PDF?v=2"></div>'
         '<div pdfsrc="/b/two.PDF?v=2"></div>')
links2 = pdf_links(mixed, BASE)
ok(len(links2) == 2, "href/data-pdf/pdfsrc 都能发现且去重")
ok("/b/two.PDF?v=2" in links2[1], "查询串保留，不截断附件参数")

# 反向：非 PDF 不得混进来，否则会把图片页当报告下载
links3 = pdf_links('<div pdfsrc="/img/logo.png"></div><a href="/a/x.pdf">x</a>', BASE)
ok(links3 == ["https://job.chzu.edu.cn/a/x.pdf"], "非 PDF 的 pdfsrc 不入库")

# 校方 xxgk 正文页把 PDF 放在 <iframe src="viewer.html" data-src="...pdf">
# （北京石油化工学院 2023 实测）：只认 href/pdfsrc 会漏掉附件，正文壳只有 884 字。
from employment_discovered_extract import find_attachment  # noqa: E402
iframe = ('<div class="gp-article"><iframe id="iframe0" '
          'src="../pdf_view/viewer.html" '
          'data-src="../docs/2024-01/601794b8b6ec4bf89b610c4177dd70d3.pdf" '
          'width="100%"></iframe></div>')
got = find_attachment(iframe.encode("utf-8"),
                      "https://www.bipt.edu.cn/xxgkai/de2442e6.htm")
ok(got == "https://www.bipt.edu.cn/docs/2024-01/601794b8b6ec4bf89b610c4177dd70d3.pdf",
   f"iframe data-src 的 PDF 附件能被发现（得到 {got}）")

print(f"pdf_links 回归：{PASS} PASS / {FAIL} FAIL")
raise SystemExit(1 if FAIL else 0)
