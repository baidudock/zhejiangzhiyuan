#!/usr/bin/env python3
"""BB91：深一层链接发现回归（多跳栏目/分页/GET检索/只收同年校方原件）。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools"))
import blocked_relink_deep as D  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("  FAIL", name)


# 1. 检索表单解析：GET 可构造，POST 不绕行
html_get = ('<form method="get" action="/search.jsp?wbtreeid=1001">'
            '<input name="lucenenewssearchkey"><input name="submit"></form>')
form = D.parse_search_form(html_get, "https://www.zstu.edu.cn/")
ok(form is not None and form["method"] == "get", "解析 GET 检索表单")
ok(form["kw_name"] == "lucenenewssearchkey", "取到关键词字段名")
u = D.build_search_url(form, "就业质量报告")
ok("lucenenewssearchkey=" in u and "wbtreeid=1001" in u, "GET 检索 URL 带关键词")

html_post = ('<form method="post" action="/_web/_search/api/search/new.rst?x=1">'
             '<input name="keyword"></form>')
pf = D.parse_search_form(html_post, "https://www.zjnu.edu.cn/")
ok(pf is not None and pf["method"] == "post", "解析 POST 检索表单")
ok(D.build_search_url(pf, "就业质量报告") == "", "POST 检索不构造 URL（不绕行）")

# 2. 报告链接识别：必须有年份 + 报告词
ok(D.is_report_link("浙江特殊教育职业学院2024年就业质量报告"), "同年报告链接识别")
ok(not D.is_report_link("2024年就业工作推进会"), "非报告词不识别")
ok(not D.is_report_link("就业质量报告"), "无年份不识别")

# 3. deep_discover_one：同校域名 + 同年 + 校级才收；异年只留证据
rec = {"school": "浙江特殊教育职业学院", "grad_year": 2024,
       "pdf_url": None, "official_url": None, "status": "no_pdf_link"}
PAGES = {
    "https://www.zcse.edu.cn/": (
        '<a href="/zsjy/jyfw/tzgg.htm">就业服务通知公告</a>', None),
    "https://www.zcse.edu.cn/zsjy/jyfw/tzgg.htm": (
        '<a href="/info/1306/11111.htm">浙江特殊教育职业学院2024年就业质量报告</a>'
        '<a href="/info/1306/22222.htm">浙江特殊教育职业学院2023年就业质量报告</a>'
        '<a href="https://other.edu.cn/x.htm">浙江特殊教育职业学院2024年就业质量报告</a>',
        None),
}
orig_fetch = D.fetch_page


def fake_fetch(url, timeout=10):
    if url in PAGES:
        h, _ = PAGES[url]
        return h, url
    return "", url


D.fetch_page = fake_fetch
try:
    out = D.deep_discover_one(
        rec, {"website": "https://www.zcse.edu.cn/", "career_url": None},
        [], delay=0, timeout=5)
finally:
    D.fetch_page = orig_fetch
urls = [x["url"] for x in out["new_links"]]
ok(any(u.endswith("11111.htm") for u in urls), "多跳栏目找到同年校级报告")
ok(not any(u.endswith("22222.htm") for u in urls), "异年报告不进 new_links")
ok(any("22222.htm" in e for e in out["other_year_reports"]), "异年报告留证据")
ok(not any("other.edu.cn" in u for u in urls), "他校域名被拒")

# 4. 旧死链 URL 绝不当新链接
rec2 = dict(rec, official_url="https://www.zcse.edu.cn/info/1306/11111.htm")
out2 = D.deep_discover_one(
    rec2, {"website": "https://www.zcse.edu.cn/", "career_url": None},
    [], delay=0, timeout=5)
ok(not any("11111.htm" in x["url"] for x in out2["new_links"]),
   "旧死链 URL 不入 new_links")

# 5. 目标筛选：--with-url 只收校方域名、按校同年去重、不混第三方/无 URL
S = [
    {"school": "甲", "grad_year": 2024, "status": "pdf_error",
     "pdf_url": "https://jy.a.edu.cn/x.pdf"},
    {"school": "甲", "grad_year": 2024, "status": "no_pdf_link",
     "official_url": "https://www.a.edu.cn/info/1.htm"},
    {"school": "乙", "grad_year": 2025, "status": "no_pdf_link",
     "official_url": "http://www.huaue.com/y.htm"},
    {"school": "丙", "grad_year": 2024, "status": "no_pdf_link",
     "official_url": None, "pdf_url": None},
    {"school": "丁", "grad_year": 2024, "status": "no_pdf_link",
     "pdf_url": "https://jy.wzvtc.cn/a.pdf"},
    {"school": "戊", "grad_year": 2024, "status": "ok",
     "pdf_url": "https://www.e.edu.cn/a.pdf"},
]
t_no = D.select_targets(S, with_url=False)
t_url = D.select_targets(S, with_url=True)
ok([i for i, _ in t_no] == [3], "无 URL 模式只收无 URL 的 blocked")
ok([i for i, _ in t_url] == [0, 4], "with-url 模式只收校方域名并去重（第三方/ok 排除）")
ok(D.is_school_owned_url("https://jy.wzvtc.cn/a.pdf"), "已登记备用域算校方域名")
ok(not D.is_school_owned_url("http://www.huaue.com/y.htm"), "第三方域名不算校方")

# 6. 其它年份报告入队：标题去噪、每校每年取 1 条（直链 PDF 优先）、已知 URL 去重
import other_year_report_enqueue as O  # noqa: E402
ok(O.is_employment_report_title("温州商学院2023届毕业生就业质量年度报告"), "就业质量报告标题通过")
ok(not O.is_employment_report_title("9月8日教师节表彰大会在报告厅举行"), "表彰/报告厅噪声拒收")
ok(not O.is_employment_report_title("关于做好2025年度质量报告编制工作的通知"), "通知类拒收")
ok(not O.is_employment_report_title("某校职业教育质量报告（2025年度）"), "非就业质量报告拒收")
idx_rows = [
    {"school": "甲校", "other_year_reports": [
        "2023|https://www.a.edu.cn/Art/1.aspx|甲校2023届毕业生就业质量年度报告",
        "2023|https://www.a.edu.cn/UploadFile/1.pdf|甲校2023年毕业生就业质量年度报告.pdf",
        "2022|https://www.a.edu.cn/system/download.jsp?wbfileid=1|甲校2022年毕业生就业质量报告",
        "2022|https://www.a.edu.cn/Art/2.aspx|甲校2022届毕业生就业质量年度报告",
        "2021|https://www.a.edu.cn/Art/3.aspx|甲校2021届毕业生就业质量年度报告",
    ]},
]
picked = {x["grad_year"]: x for x in O.parse_other_year_rows(idx_rows)}
ok(len(picked) == 3, "每校每年只取 1 条")
ok(picked[2023]["url"].endswith(".pdf"), "同年有直链 PDF 时优先 PDF")
ok(picked[2022]["url"].endswith("Art/2.aspx"), "页面优先于 download.jsp")
q = O.build_queue(idx_rows, [{"official_url": "https://www.a.edu.cn/Art/3.aspx"}])
ok(all(x["grad_year"] != 2021 for x in q), "已知 URL（按 identity）不重复入队")
ok(all(x["status"] == "discovered" and x["source_type"] == "other_year_report" for x in q),
   "入队只加 discovered/other_year_report 行")
osrc = (ROOT / "etl" / "other_year_report_enqueue.py").read_text(encoding="utf-8")
ok("INSERT INTO ref_employment_metric" not in osrc
   and "UPDATE ref_employment_metric" not in osrc, "其它年份入队不写指标库")

# 7. 工具源码不写指标库
src = (ROOT / "etl" / "blocked_relink_deep.py").read_text(encoding="utf-8")
ok("INSERT INTO ref_employment_metric" not in src, "深一层发现不写指标库")
ok("UPDATE ref_employment_metric" not in src, "深一层发现不改指标库")
ok("--enqueue" in src and '"discovered"' in src, "入队只加 discovered 行")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
