#!/usr/bin/env python3
"""BB90：链接变更发现器回归（只发现新校方原件、不重抓旧死链、不写库）。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools"))
import blocked_link_rediscover as B  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("  FAIL", name)


# 1. norm / host / root
ok(B.norm("https://x.edu.cn/a.pdf#p=1") == "https://x.edu.cn/a.pdf", "norm 去片段")
ok(B.host_of("http://job.hdu.edu.cn/x") == "job.hdu.edu.cn", "host_of")
ok(B.root_domain("job.hdu.edu.cn") == "hdu.edu.cn", "root_domain 主域")

# 2. 校方域名判定：同主域收、跨主域拒、第三方拒
roots = {"hdu.edu.cn", "wzvtc.cn"}
ok(B.is_school_owned("www.hdu.edu.cn", roots), "同主域 www 收")
ok(B.is_school_owned("job.hdu.edu.cn", roots), "同主域子站收")
ok(B.is_school_owned("jy.wzvtc.cn", roots), "已登记备用域收")
ok(not B.is_school_owned("www.huaue.com", roots), "第三方域拒")
ok(not B.is_school_owned("www.zju.edu.cn", roots), "他校同后缀但异主域拒")

# 3. 索引命中：同年 + URL 与旧死链不同才算新
idx = [{"school": "厦门工学院", "reports": [
    {"title": "厦门工学院2023届毕业生就业质量年度报告", "grad_year": 2023,
     "url": "https://www.xit.edu.cn/xxgk/2022/1223/c1844a37419/page.htm"},
    {"title": "厦门工学院2023届毕业生就业质量年度报告(新)", "grad_year": 2023,
     "url": "https://www.xit.edu.cn/xxgk/2023/1223/c1844a99999/page.htm"},
    {"title": "厦门工学院2024届毕业生就业质量年度报告", "grad_year": 2024,
     "url": "https://www.xit.edu.cn/xxgk/2023/1228/c1844a37425/page.htm"},
]}]
old = "https://www.xit.edu.cn/xxgk/2022/1223/c1844a37419/page.htm"
hits = B.collect_index_hits("厦门工学院", 2023, old, idx)
ok(len(hits) == 1, "旧死链与异年不命中，只留同年新链接")
ok(hits[0]["url"].endswith("c1844a99999/page.htm"), "命中的是真正的新 URL")

# 4. seed 排除旧死链与第三方线索
rec = {"school": "厦门工学院", "grad_year": 2023,
       "pdf_url": old, "index_url": "http://www.huaue.com/jy2024/x.htm"}
seeds = B.seed_urls(rec, "https://www.xit.edu.cn/", None, hits)
ok(all(s != old for s in seeds), "seed 不含旧死链")
ok(all("huaue.com" not in s for s in seeds), "seed 不含第三方")
ok("https://www.xit.edu.cn/xxgk/2023/1223/c1844a99999/page.htm" in seeds,
   "索引新链接可作种子")

# 5. 记录自身出现过的校方域进入 allowed_roots（温职院 wzvtc.cn 案例）
rec2 = {"pdf_url": "https://jy.wzvtc.cn/news/view/aid/67931/x.pdf"}
roots2 = B.allowed_roots_for(rec2, "https://wzpt.edu.cn/", None)
ok("wzvtc.cn" in roots2, "记录自身校方备用域纳入允许主域")
ok(B.is_school_owned("jy.wzvtc.cn", roots2), "该校备用域子站被接受")

# 6. discover_one：伪站点返回同年新报告 + 旧死链同页，必须只留新链接
CALLS = []

def fake_fetch(url, timeout=10):
    CALLS.append(url)
    if url == "https://www.xit.edu.cn/":
        html = ('<a href="/xxgk/2022/1223/c1844a37419/page.htm">厦门工学院2023届毕业生就业质量年度报告</a>'
                '<a href="/xxgk/2023/1223/c1844a99999/page.htm">厦门工学院2023届毕业生就业质量年度报告（新）</a>')
        return html, url
    return "", url

orig_fetch = B.fetch_page
B.fetch_page = fake_fetch
try:
    out = B.discover_one(rec, {"website": "https://www.xit.edu.cn/", "career_url": None},
                         idx, delay=0, timeout=5)
finally:
    B.fetch_page = orig_fetch
urls = [x["url"] for x in out["new_links"]]
ok(old not in urls, "抓取结果不含旧死链")
ok(out["status"] == "new_link_found", "有同年新链接时状态为 new_link_found")
ok(any(u.endswith("c1844a99999/page.htm") for u in urls), "新链接被收录")

# 7. identity：同一死链的 http→https / :443 / 末尾斜杠变体必须视为同一条
old_att = "http://zyfzzd.syu.edu.cn/system/_content/download.jsp?urltype=news.DownloadAttachUrl&owner=2083669279&wbfileid=2775235"
var = "https://zyfzzd.syu.edu.cn:443/system/_content/download.jsp?urltype=news.DownloadAttachUrl&owner=2083669279&wbfileid=2775235"
ok(B.identity(old_att) == B.identity(var), "http→https/:443 变体 identity 相同")
ok(B.identity(old_att) != B.identity(
    "https://www.syu.edu.cn/system/_content/download.jsp?urltype=news.DownloadAttachUrl&owner=1780043217&wbfileid=2775236"),
   "不同 wbfileid 才算新附件")

# 8. looks_like_report：日期前缀的通知/招聘会不是报告
ok(not B.looks_like_report("09 2026-10 关于开展2026届毕业生就业质量评价&用人单位的通知"),
   "日期前缀的通知被拒")
ok(not B.looks_like_report("12 2026-11 学校举办2026年专场招聘会 助力毕业生高质量就业"),
   "招聘会文章被拒")
ok(B.looks_like_report("沈阳大学2025届本科毕业生就业质量报告"),
   "真报告标题通过")
ok(B.looks_like_report("温州商学院2024年毕业生就业质量年度报告"),
   "年度报告标题通过")

# 9. 抓取准入：school_level=False 不收录；旧附件变体不收录
def fake_fetch2(url, timeout=10):
    if url == "https://www.xit.edu.cn/":
        return (
            '<a href="/xxgk/2023/1223/c1844a77777/page.htm">厦门工学院2023届毕业生就业质量年度报告</a>'
            '<a href="/xxgk/2023/1223/c1844a88888/page.htm">学校举办2023年就业工作推进会</a>'
        ), url
    return "", url

B.fetch_page = fake_fetch2
try:
    out2 = B.discover_one(rec, {"website": "https://www.xit.edu.cn/", "career_url": None},
                          idx, delay=0, timeout=5)
finally:
    B.fetch_page = orig_fetch
ok(any(u.endswith("c1844a77777/page.htm") for u in [x["url"] for x in out2["new_links"]]),
   "校级真报告被收录")
ok(not any(u.endswith("c1844a88888/page.htm") for u in [x["url"] for x in out2["new_links"]]),
   "非报告推进会文章不被收录")

# 10. known_ids：已在 status 出现的 URL 不再作为新链接
out3 = B.discover_one(rec, {"website": "https://www.xit.edu.cn/", "career_url": None},
                      idx, delay=0, timeout=5, known_ids={B.identity(
                          "https://www.xit.edu.cn/xxgk/2023/1223/c1844a99999/page.htm")})
ok(not any("c1844a99999" in x["url"] for x in out3["new_links"]),
   "已知 URL 被排除")

# 10b. xxgk 索引里的校方栏目页可作为种子（图鉴无 URL 条目靠这个找原件）
xxgk_idx = [{"school": "杭州医学院", "xxgk_url": "https://www.hmc.edu.cn/xxgg/xxgk/",
             "columns": [{"url": "https://www.hmc.edu.cn/jyzd/", "text": "就业指导"},
                         {"url": "http://www.huaue.com/x.htm", "text": "第三方"}]}]
seeds_x = B.collect_xxgk_seeds("杭州医学院", xxgk_idx)
ok("https://www.hmc.edu.cn/xxgg/xxgk/" in seeds_x, "xxgk_url 入种子")
ok("https://www.hmc.edu.cn/jyzd/" in seeds_x, "校方栏目页入种子")
ok(all("huaue.com" not in s for s in seeds_x), "第三方栏目不入种子")

# 11. 工具源码不得写 DB / 指标表
src = (ROOT / "etl" / "blocked_link_rediscover.py").read_text(encoding="utf-8")
ok("INSERT INTO ref_employment_metric" not in src, "发现器不写指标库")
ok("UPDATE ref_employment_metric" not in src, "发现器不改指标库")
ok("INSERT INTO ref_employment_metric" not in src and "executescript" not in src,
   "发现器不执行批量写")
ok("--enqueue" in src and "status\": \"discovered\"" in src, "入队只加 discovered 行")

# 12. 裸域→www 主机名规范化（wmu.edu.cn / wzpt.edu.cn 裸域不解析）
wv = B.www_variants(["https://wmu.edu.cn/", "https://job.wmu.edu.cn/",
                     "https://www.hmc.edu.cn/", "https://jy.wzvtc.cn/a.htm"],
                    {"wmu.edu.cn", "hmc.edu.cn", "wzvtc.cn"})
ok(wv[0] == "https://wmu.edu.cn/" and wv[1] == "https://www.wmu.edu.cn/",
   "裸域后紧邻补同主域 www 主机名")
ok("https://www.job.wmu.edu.cn/" not in wv and "https://job.wmu.edu.cn/" in wv,
   "子域不补 www")
ok(sum(1 for u in wv if u.startswith("https://www.hmc.edu.cn")) == 1,
   "已有 www 不重复补")
ok("https://www.jy.wzvtc.cn/a.htm" not in wv, "非 edu.cn 子域不当裸域")

# 13. 有界重试：只重试瞬时握手/超时，不重试 403/404 与 DNS 失败
import ssl as _ssl
import urllib.error as _ue
import socket as _sk


class _Boom(Exception):
    pass


def _mk_err(exc):
    return exc


ok(B._retryable(_ue.URLError(TimeoutError("handshake timed out"))), "握手超时可重试")
ok(B._retryable(_ue.URLError(_ssl.SSLError("UNEXPECTED_EOF_WHILE_READING"))),
   "SSL EOF 可重试")
ok(not B._retryable(_ue.HTTPError("https://x.edu.cn/", 403, "Forbidden", {}, None)),
   "HTTP 403 不重试")
ok(not B._retryable(_ue.HTTPError("https://x.edu.cn/", 404, "Not Found", {}, None)),
   "HTTP 404 不重试")
ok(not B._retryable(_ue.URLError(_sk.gaierror("getaddrinfo failed"))),
   "DNS 不解析不重试")

_attempts = {"n": 0}


def flaky_fetch(url, timeout=10):
    _attempts["n"] += 1
    if _attempts["n"] < 3:
        raise _ue.URLError(TimeoutError("handshake timed out"))
    return "<html>ok</html>", url


B.fetch_page = flaky_fetch
try:
    html_r, _ = B.fetch_with_retry("https://www.wmu.edu.cn/", timeout=1, backoff=0)
finally:
    B.fetch_page = orig_fetch
ok(html_r == "<html>ok</html>" and _attempts["n"] == 3, "瞬时失败第 3 次成功")

_attempts2 = {"n": 0}


def forbidden_fetch(url, timeout=10):
    _attempts2["n"] += 1
    raise _ue.HTTPError(url, 403, "Forbidden", {}, None)


B.fetch_page = forbidden_fetch
try:
    try:
        B.fetch_with_retry("https://www.xit.edu.cn/", timeout=1, backoff=0)
        _raised = False
    except _ue.HTTPError:
        _raised = True
finally:
    B.fetch_page = orig_fetch
ok(_raised and _attempts2["n"] == 1, "403 只请求一次不绕行")

# 14. 历史占位行官网为空时沿 merged_into 继承继任校（浙江机电职院案例）
import sqlite3 as _sq

_mem = _sq.connect(":memory:")
_mem.execute("CREATE TABLE core_school (school_id TEXT, name TEXT, website TEXT,"
             " career_url TEXT, merged_into TEXT)")
_mem.execute("INSERT INTO core_school VALUES ('SX00022','浙江机电职业技术学院',NULL,NULL,'S4133012861')")
_mem.execute("INSERT INTO core_school VALUES ('S4133012861','浙江机电职业技术大学',"
             "'https://www.zime.edu.cn/','https://jy.zime.edu.cn/',NULL)")
_srow = B.school_site_row(_mem, "浙江机电职业技术学院")
ok(_srow and _srow["website"] == "https://www.zime.edu.cn/", "沿 merged_into 继承继任校官网")
ok(_srow and _srow["career_url"] == "https://jy.zime.edu.cn/", "继承继任校就业网")
_mem.execute("INSERT INTO core_school VALUES ('SX00099','无官网校',NULL,NULL,NULL)")
ok(B.school_site_row(_mem, "无官网校")["website"] is None, "无继任校仍留空，不猜 URL")
ok(B.school_site_row(_mem, "不存在的学校") is None, "查无此校返回 None")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
