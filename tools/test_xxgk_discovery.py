r"""xxgk 就业报告专栏发现回归（纯合成 HTML，不联网）。

守住 2026-12-15 的两个真实坑：
  1. 官网首页的「信息公开」链接可能指向第三方域名，必须只认同主域；
  2. xxgk 栏目里的「毕业生就业质量年度报告」常常是**无年份的栏目页**
     （三峡大学实测），若当成报告就不再下钻，栏目内 2020–2024 各届
     真实报告全被漏掉。无年份锚文本必须先当栏目、再进一跳找带年份报告。

用法：
    python tools/test_xxgk_discovery.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import xxgk_employment_discover as X  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", name)


# --- 域名工具 ---------------------------------------------------------------
ok(X.root_domain("xxgk.ctgu.edu.cn") == "ctgu.edu.cn", "root_domain edu.cn")
ok(X.root_domain("www.his.edu.cn") == "his.edu.cn", "root_domain www")
ok(X.same_root("xxgk.a.edu.cn", "www.a.edu.cn"), "same_root 子域同主域")
ok(not X.same_root("www.a.edu.cn", "www.b.edu.cn"), "same_root 不同校")

# --- 链接抽取/入口识别 ------------------------------------------------------
HOME = """<html><body>
<a href="/xxgk/">信息公开</a>
<a href="https://other.edu.cn/xxgk/">信息公开</a>
<a href="/about">学校概况</a>
</body></html>"""
links = X.extract_links(HOME, "https://www.demo.edu.cn/")
hits = X.find_xxgk_links(links, "www.demo.edu.cn")
ok(len(hits) == 1, f"只认同主域 xxgk 入口（得到 {len(hits)}）")
ok(hits and hits[0]["url"] == "https://www.demo.edu.cn/xxgk/",
   f"xxgk 入口应为同主域链接（得到 {hits[0]['url'] if hits else None}）")

# --- 无年份栏目页不得被当成报告 ---------------------------------------------
XXGK_HTML = """<html><head><title>示例大学信息公开网</title></head><body>
<a href="/col.html">毕业生就业质量年度报告</a>
<a href="/other.html">学生管理服务信息</a>
</body></html>"""
xlinks = X.extract_links(XXGK_HTML, "https://xxgk.demo.edu.cn/")
reps = X.find_report_links(xlinks, "示例大学", "xxgk.demo.edu.cn")
ok(len(reps) == 0, f"无年份栏目页不得记为报告（得到 {len(reps)}）")
cols = X.find_column_links(xlinks, "xxgk.demo.edu.cn")
ok(any(c["url"].endswith("/col.html") for c in cols),
   "无年份就业质量栏目应进入 columns 供下钻")

# --- 栏目页内一跳：只收校级带年份报告 ---------------------------------------
COL_HTML = """<html><body>
<a href="/info/2024.htm">示例大学2024届毕业生就业质量年度报告</a>
<a href="/info/college.htm">计算机学院2024届毕业生就业质量报告</a>
<a href="https://third.edu.cn/2024.pdf">示例大学2023届毕业生就业质量年度报告</a>
<a href="/info/notice.htm">关于做好2025届毕业生就业工作的通知</a>
</body></html>"""
clinks = X.extract_links(COL_HTML, "https://xxgk.demo.edu.cn/col.html")
creps = X.find_report_links(clinks, "示例大学", "xxgk.demo.edu.cn")
good = [r for r in creps if r["school_level"]]
ok(len(good) == 1 and good[0]["grad_year"] == 2024,
   f"只收同主域校级带年份报告（得到 {[(r['title'], r['school_level']) for r in creps]}）")
college = [r for r in creps if "college" in r["url"]]
ok(college and not college[0]["school_level"],
   "学院级报告必须标 school_level=False（保留但不计校级）")

# --- 端到端：首页 → xxgk → 无年份栏目 → 真实报告 ---------------------------
PAGES = {
    "https://www.demo.edu.cn/": (HOME, "https://www.demo.edu.cn/"),
    "https://www.demo.edu.cn/xxgk/": (XXGK_HTML,
                                      "https://xxgk.demo.edu.cn/"),
    "https://xxgk.demo.edu.cn/col.html": (COL_HTML,
                                          "https://xxgk.demo.edu.cn/col.html"),
}
_orig_fetch = X.fetch_page


def _fake_fetch(url: str, timeout: int = 10):
    if url in PAGES:
        return PAGES[url]
    raise OSError("404")


X.fetch_page = _fake_fetch
try:
    res = X.discover_one("S0001", "示例大学", "https://www.demo.edu.cn/")
    ok(res["status"] == "report_found",
       f"端到端应 report_found（得到 {res['status']}）")
    ok(res["xxgk_url"] == "https://www.demo.edu.cn/xxgk/",
       f"xxgk_url 记录首页真实入口（得到 {res['xxgk_url']}）")
    ok(any(r["url"].endswith("/info/2024.htm") for r in res["reports"]),
       "栏目内真实报告应被下钻发现")
    ok(not any("college" in r["url"] and r["school_level"]
               for r in res["reports"]),
       "学院级报告不得被标为校级候选")
finally:
    X.fetch_page = _orig_fetch

# --- 首页抓取失败如实记录 ---------------------------------------------------
X.fetch_page = lambda url, timeout=10: (_ for _ in ()).throw(OSError("timeout"))
try:
    res = X.discover_one("S0002", "示例大学", "https://www.demo.edu.cn/")
    ok(res["status"] == "fetch_error" and res["error"],
       "抓取失败应记 fetch_error 并保留原因")
finally:
    X.fetch_page = _orig_fetch

# --- 错误行重试：只挑网络错误，口径拒收的不重试 -----------------------------
_rows = [
    {"school_id": "S1", "status": "fetch_error"},
    {"school_id": "S2", "status": "xxgk_error"},
    {"school_id": "S3", "status": "no_xxgk"},
    {"school_id": "S4", "status": "report_found"},
    {"school_id": "S5", "status": "column_found"},
]
ok(X.retry_error_ids(_rows) == {"S1", "S2"},
   f"重试集只含 fetch_error/xxgk_error（得到 {X.retry_error_ids(_rows)}）")

print(f"PASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
