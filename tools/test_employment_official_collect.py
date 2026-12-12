"""G-19 官方就业页采集回归：压缩正文、pdf.js 附件、中文 URL、jysd 官网核验。

本轮（2026-12-10）湖州学院 / 宁波职业技术大学 2025 报告暴露了四种
「抓到页 ≠ 抓到附件 / 抓到附件 ≠ 抓得到」的静默失效：
  ① jysd 正文藏在 Base64.decode(unzip("...")) 里；
  ② pdf.js 的 iframe 只有 viewer.html?file=...pdf，没有裸 .pdf 链接；
  ③ PDF 路径含中文，`urllib` 不转义会直接 UnicodeEncodeError；
  ④ jysd.com 不能按域名放行，必须由校方官网实际指向。
"""
from __future__ import annotations

import base64
import sys
import zlib
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import employment_official_collect as E  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", name)


# ---------------------------------------------------------------------------
# 1. 压缩内嵌正文：静态 HTML 看不到附件，展开后必须能看到
# ---------------------------------------------------------------------------
huzhou_body = ('<a href="/attachment/zjhzu/ueditor/file/20261029/'
               '7208_湖州学院2025届就业质量年度报告(1).pdf">报告</a>')
packed = base64.b64encode(zlib.compress(huzhou_body.encode())).decode()
page = ('<html><body><section id="content5178"></section>'
        f'<script>Base64.decode(unzip("{packed}"));</script></body></html>')

ok(huzhou_body not in page, "原始静态 HTML 确实看不到附件")
expanded = E.expand_embedded(page)
ok(huzhou_body in expanded, "压缩内嵌正文被展开")

base = "https://zjhzu.jysd.com/news/view/aid/752798/tag/tzgg"
pdfs, imgs = E.attachments(expanded, base, "zjhzu.jysd.com")
ok(len(pdfs) == 1 and pdfs[0].endswith(".pdf"),
   f"展开后的官方 PDF 被识别（实得 {pdfs}）")
ok(len(imgs) == 0, "展开后不误把正文当图片附件")

# ---------------------------------------------------------------------------
# 2. pdf.js 内嵌页：真附件写在 ?file= 里
# ---------------------------------------------------------------------------
ningbo_page = ('<iframe src="/static/js/pdfjs/web/viewer.html?file='
               '/attachment/nbpt/ueditor/file/20260109/'
               '1767923878035238.pdf"></iframe>')
nb_base = "https://nbpu.jysd.com/news/view/aid/715953/tag/xwkd"
nb_pdfs, _ = E.attachments(ningbo_page, nb_base, "nbpu.jysd.com")
ok(nb_pdfs == ["https://nbpu.jysd.com/attachment/nbpt/ueditor/file/"
               "20260109/1767923878035238.pdf"],
   f"pdf.js ?file= 解析成真 PDF（实得 {nb_pdfs}）")

# 未核验的第三方域不能被 ?file= 绕过
foreign = ('<iframe src="https://evil.example/viewer.html?file='
           '/x.pdf"></iframe>')
fp, _ = E.attachments(foreign, nb_base, "nbpu.jysd.com")
ok(fp == [], "?file= 不绕过域名白名单")

# ---------------------------------------------------------------------------
# 3. 中文 PDF 路径必须转义，否则 urllib 直接 UnicodeEncodeError
# ---------------------------------------------------------------------------
raw_url = ("https://zjhzu.jysd.com/attachment/zjhzu/ueditor/file/"
           "20261029/7208_湖州学院2025届就业质量年度报告(1).pdf")
fetch = E.fetchable(raw_url)
ok("%E6%B9%96" in fetch, "中文路径被 percent-encode")
ok("(" in fetch and ")" in fetch, "ASCII 括号不被过度转义")
ok(urlparse(fetch).hostname == "zjhzu.jysd.com", "转义不改变主机")

# ---------------------------------------------------------------------------
# 4. jysd 必须经校方官网实际指向；不靠域名「长得像」
# ---------------------------------------------------------------------------
orig_get, orig_decode = E.get, E.decode
try:
    E.get = lambda url, timeout=60: (
        '<a href="https://zjhzu.jysd.com/">就业创业</a>'
        if "zjhzu.edu.cn" in url else
        '<a href="https://other.example/"> unrelated </a>').encode("utf-8")
    E.decode = lambda raw, url: raw.decode("utf-8")
    ok(E.verify_jysd({"url": base, "verify_via": "https://www.zjhzu.edu.cn/"})
       == "zjhzu.jysd.com", "官网指向的 jysd 子域被放行")
    ok(E.verify_jysd({"url": base, "verify_via": "https://www.zjgsu.edu.cn/"})
       is None, "官网未指向的 jysd 子域被拒收")
    ok(E.verify_jysd({"url": base, "verify_via": "https://jysd.com/"})
       is None, "非校方官网的 verify_via 被拒收")
finally:
    E.get, E.decode = orig_get, orig_decode

# ---------------------------------------------------------------------------
# 5. 图片型 PDF 回退：文本层读不出时逐页 OCR，且每页字数留证
# ---------------------------------------------------------------------------
import employment_pdf_ocr as EPOCR  # noqa: E402

orig_render, orig_page = EPOCR.render_pages, EPOCR.ocr_page
try:
    EPOCR.render_pages = lambda pdf, outdir, stem, zoom=2.0: [
        Path("p00.png"), Path("p01.png")]
    EPOCR.ocr_page = lambda ocr, img: f"第{img.stem}页报告正文"
    t, n, counts = E.ocr_pdf_text(b"%PDF-fake", object(), "unit_test")
    ok(n == 2 and counts == [9, 9], f"逐页 OCR 字数留证（实得 {counts}）")
    ok("第p00页" in t and "第p01页" in t, "OCR 文本按页顺序拼接")
finally:
    EPOCR.render_pages, EPOCR.ocr_page = orig_render, orig_page

# ---------------------------------------------------------------------------
# 6. 正文页回退：去脚本/标签但绝不改数字
# ---------------------------------------------------------------------------
body_html = ('<html><head><script>var x=94.79;</script></head>'
             '<body><div>总体就业去向落实率为94.79%。</div></body></html>')
body = E.page_text(body_html)
ok("var x" not in body and "<div>" not in body, "脚本与标签被剥离")
ok("94.79%" in body, "正文数字原样保留")

# ---------------------------------------------------------------------------
# 7. status 定位：同校同年多条索引时不能静默覆盖
# ---------------------------------------------------------------------------
dup_status = [
    {"school": "甲校", "grad_year": 2024, "index_url": "u1", "title": "校级报告"},
    {"school": "甲校", "grad_year": 2024, "index_url": "u2", "title": "学院报告"},
    {"school": "乙校", "grad_year": 2025, "index_url": "u3", "title": "唯一报告"},
]
ok(E.pick_status({"school": "甲校", "grad_year": 2024, "index_url": "u1"},
                 dup_status)["title"] == "校级报告",
   "index_url 精确命中校级报告")
ok(E.pick_status({"school": "甲校", "grad_year": 2024, "index_url": "u2"},
                 dup_status)["title"] == "学院报告",
   "index_url 精确命中学院报告")
ok(E.pick_status({"school": "甲校", "grad_year": 2024}, dup_status) is None,
   "同校同年二义时拒收，不再按字典最后值覆盖")
ok(E.pick_status({"school": "乙校", "grad_year": 2025}, dup_status)["title"]
   == "唯一报告", "唯一索引仍允许省略 index_url")


# ---------------------------------------------------------------------------
# 8. --replace-huaue 换源：必须留回退痕迹，且新证据确实来自官方域
# ---------------------------------------------------------------------------
import json as _json
from urllib.parse import urlparse as _up
_st = _json.loads((E.ROOT / "data" / "employment" / "employment_report_status.json")
                  .read_text(encoding="utf-8"))
_replaced = [x for x in _st if x.get("replaced_from_huaue")]
_reclaimed = [x for x in _st if x.get("previous_pdf_error")]
ok(len(_replaced) > 0, "huaue 换源条目保留了原 PDF 痕迹")
ok(len(_reclaimed) > 0, "域名迁移导致的 pdf_error 重采保留了旧错误痕迹")
for _x in _replaced + _reclaimed:
    _u = _x.get("attachment_url") or ""
    _h = (_up(_u).hostname or "").lower()
    # ★ 校方自有非 edu.cn 域也算官方：温州职业技术大学 jy.wzvtc.cn
    #   （该校根本没有 edu.cn 域，www.wzvtc.edu.cn 不解析）。
    #   放行条件是 collector 的 verify_school_alt 已核验「校方官网链出该主机」，
    #   台账 AUTH-SCHOOL-ALT-001。不做 `.cn` 通配 —— 那是公共后缀。
    ok(_h.endswith(".edu.cn") or _h.endswith(".jysd.com")
       or E.is_school_alt(_h),
       f"换源后附件在官方域：{_x['school']} {_x.get('grad_year')}")
    ok((E.ROOT / (_x.get("txt_path") or "")).exists(),
       f"换源后正文文件在场：{_x['school']} {_x.get('grad_year')}")
    ok(int(_x.get("text_chars") or 0) >= 200,
       f"换源后正文达到最低字数：{_x['school']} {_x.get('grad_year')}")
for _x in _replaced:
    ok("huaue" in ((_x.get("replaced_from_huaue") or {}).get("pdf_url") or "").lower(),
       f"原 PDF 确实来自 huaue 且 URL 留痕：{_x['school']} {_x.get('grad_year')}")

print(f"PASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
