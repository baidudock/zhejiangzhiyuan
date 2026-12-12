#!/usr/bin/env python3
"""G-19 扩面：从已采集的 career_url（就业网）自动定位**校级**就业质量报告。

背景（2026-12-12）：
  `core_school.career_url` 已有 88 条（G-WEB 从主页导航抓取），但
  `official_urls.json` 只有 36 条靠人工/检索确认的直链，校级就业指标仅覆盖 56 校。
  就业质量报告在就业网首页**通常没有直达锚文本**，需要二跳栏目页。

★ 口径铁律（踩坑 #55 / G-19）：
  - 只收**校级**报告。标题含「XX学院/XX系」且不含「学校/全校/XX大学」的，
    是学院级去向报告（如北外各学院去向），**一律不收**。
  - 「毕业生就业去向报告」若带学院前缀 → 学院级；不带 → 校级，收。
  - 标题必须含年份（4 位数字 + 届/年），无年份的新闻/通知不收。
  - 只收校方域名（edu.cn / AUTH-SCHOOL-ALT-001 白名单）；jysd.com 等第三方不收。
  - 只发现、不下载、不写指标；输出候选清单供 employment_official_collect.py 复用。

用法：
  python etl/employment_report_discover.py --dry-run
  python etl/employment_report_discover.py --dry-run --limit 10 --deep 2
  python etl/employment_report_discover.py --apply      # 合并进 official_urls.json（只追加）
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import ssl
import sys
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
OUT = ROOT / "data" / "employment" / "employment_report_discover.json"
MANIFEST = ROOT / "data" / "employment" / "official_urls.json"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
CTX = ssl._create_unverified_context()
ALT_DOMAINS = ("wzvtc.cn", "zjyxxy.com.cn", "guangshaxy.com")

A_RE = re.compile(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
TAG_RE = re.compile(r"<[^>]+>")

# 报告标题关键词（校级）
TITLE_KW = ("就业质量报告", "就业质量年度报告", "毕业生就业质量",
            "就业质量发展报告", "毕业生就业去向")
# 需要二跳的栏目锚文本
CHANNEL_KW = ("相关下载", "资料下载", "下载中心", "就业质量", "质量报告",
              "通知公告", "就业新闻", "就业指导", "文件下载", "报告")
# 明显不是校级报告的排除词（★ 不要放「通知」：栏目名「通知公告」会被误排，
# 真实报告标题很少以「通知」开头，用 EXCLUDE_HEAD 单独判前缀）
EXCLUDE_KW = ("细则", "办法", "方案", "评选", "表彰", "先进集体", "先进个人",
              "调查", "问卷", "统计表", "填报", "须知", "指南", "解读",
              # 采购/招标/中标公示：标题里也含「就业质量报告」但那是买服务
              "采购", "招标", "中标", "公示", "比选", "询价")
EXCLUDE_HEAD = ("关于", "通知", "公告")
# 硕博/研究生口径：校级本科口径不能混（G-19 宽窄口径铁律）
EXCLUDE_SCOPE = ("硕博", "博士", "硕士", "研究生", "专科", "高职")
YEAR_RE = re.compile(r"(20\d{2})\s*[届年]")
# 学院级：出现在「报告」之前的院系名（大学本身以"学院"结尾的已被 replace 掉）
COLLEGE_RE = re.compile(r"(学院|学部|系|中心)")


def domain_ok(host: str) -> bool:
    h = (host or "").lower()
    return h.endswith(".edu.cn") or any(h == d or h.endswith("." + d) for d in ALT_DOMAINS)


def _same_site(a: str, b: str) -> bool:
    """同主域即视为同站（zsw.x.edu.cn 与 www.x.edu.cn 算同站）。"""
    def root(h: str) -> str:
        p = (h or "").lower().split(".")
        return ".".join(p[-3:]) if len(p) >= 3 else ".".join(p)
    return bool(a) and bool(b) and root(a) == root(b)


def fetch(url: str, timeout: int = 12) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        raw = r.read(400_000)
    head = raw[:3000].decode("ascii", "ignore").lower()
    m = re.search(r'charset\s*=\s*["\']?([\w-]+)', head)
    enc = m.group(1) if m else "utf-8"
    for e in (enc, "utf-8", "gb18030"):
        try:
            return raw.decode(e)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "ignore")


def is_school_level(title: str, school: str) -> tuple[bool, str]:
    """判定是否校级报告。返回 (是否校级, 原因)。"""
    t = TAG_RE.sub("", title).strip()
    if not t:
        return False, "空标题"
    if not any(k in t for k in TITLE_KW):
        return False, "标题无报告关键词"
    if t.startswith(EXCLUDE_HEAD):
        return False, "标题是通知/公告类"
    if any(k in t for k in EXCLUDE_KW):
        return False, "标题是办法/解读类"
    if any(k in t for k in EXCLUDE_SCOPE):
        return False, "标题是硕博/专科口径"
    if not YEAR_RE.search(t):
        return False, "标题无届别年份"
    # 学院级：标题里在「报告」之前出现 XX学院/XX系，且不是本校名本身
    core = re.sub(r"[（(][^）)]*[）)]", "", school)
    body = t.replace(school, "").replace(core, "")
    head = body.split("报告")[0] if "报告" in body else body
    if COLLEGE_RE.search(head) and not any(k in t for k in ("学校", "全校")):
        return False, f"疑似学院级（{head[:18]}）"
    return True, "校级报告"


def score(title: str) -> int:
    s = 0
    if "质量" in title:
        s += 2
    m = YEAR_RE.search(title)
    if m:
        s += int(m.group(1)) - 2015  # 年份越新分越高
    return s


def collect_one(school: str, career_url: str, deep: int) -> dict:
    res = {"school": school, "career_url": career_url, "candidates": [],
           "pages_fetched": 0, "error": None}
    base_host = urllib.parse.urlparse(career_url).hostname or ""
    seen_pages: set[str] = set()
    queue = [career_url]
    depth = 0
    while queue and depth <= deep:
        nxt = []
        for page in queue[:6]:  # 每层最多 6 页，避免爬散
            if page in seen_pages:
                continue
            seen_pages.add(page)
            try:
                html = fetch(page)
                res["pages_fetched"] += 1
            except Exception as e:  # noqa: BLE001
                if depth == 0:
                    res["error"] = f"{type(e).__name__}: {e}"[:120]
                continue
            for m in A_RE.finditer(html):
                href, text = m.group(1), TAG_RE.sub("", m.group(2)).strip()
                if not href or href.startswith(("#", "javascript:", "mailto:")):
                    continue
                url = urllib.parse.urljoin(page, href)
                p = urllib.parse.urlparse(url)
                if not domain_ok(p.hostname or ""):
                    continue
                is_pdf = p.path.lower().endswith(".pdf") or ".pdf" in url.lower()
                if any(k in text for k in TITLE_KW):
                    ok, why = is_school_level(text, school)
                    res["candidates"].append({
                        "title": text[:120], "url": url, "is_pdf": is_pdf,
                        "school_level": ok, "reason": why, "score": score(text)})
                elif depth < deep and not is_pdf and any(k in text for k in CHANNEL_KW) \
                        and len(text) <= 16 and not url.endswith("#") \
                        and "#" not in url:
                    # 同站栏目页才跟（跨站是联盟/兄弟院校，不是本校栏目）
                    if _same_site(p.hostname or "", base_host) \
                            and url not in seen_pages and url not in nxt:
                        nxt.append(url)
        queue = nxt
        depth += 1
    # 去重 + 校级优先 + 分数排序
    best: dict[str, dict] = {}
    for c in res["candidates"]:
        k = c["url"]
        if k not in best or c["score"] > best[k]["score"]:
            best[k] = c
    res["candidates"] = sorted(best.values(), key=lambda x: (x["school_level"], x["score"]),
                               reverse=True)[:12]
    res["school_level_count"] = sum(1 for c in res["candidates"] if c["school_level"])
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--deep", type=int, default=1, help="二跳层数，默认 1")
    ap.add_argument("--pool", type=int, default=6)
    ap.add_argument("--from-report", action="store_true")
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    if args.from_report and OUT.exists():
        rows = json.loads(OUT.read_text(encoding="utf-8"))["rows"]
        print(f"复用发现报告: {len(rows)} 校")
    else:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        targets = con.execute(
            "SELECT name,career_url FROM core_school WHERE career_url IS NOT NULL "
            "AND in_zj=1 ORDER BY name").fetchall()
        con.close()
        if args.limit:
            targets = targets[:args.limit]
        print(f"就业网入口: {len(targets)} 校，deep={args.deep}")
        rows = []
        with ThreadPoolExecutor(max_workers=args.pool) as p:
            futs = [p.submit(collect_one, n, u, args.deep) for n, u in targets]
            for i, f in enumerate(futs, 1):
                try:
                    rows.append(f.result())
                except Exception as e:  # noqa: BLE001
                    rows.append({"school": "?", "candidates": [], "error": str(e)[:120]})
                if i % 10 == 0:
                    print(f"  已处理 {i}/{len(targets)}")
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps({
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "policy": "只收校级；学院级/通知类/无年份一律不收；只收校方域名",
            "rows": rows}, ensure_ascii=False, indent=2), encoding="utf-8")

    hit = [r for r in rows if r.get("school_level_count")]
    total = sum(r.get("school_level_count", 0) for r in rows)
    print(f"有校级报告的校: {len(hit)}/{len(rows)}，候选链接 {total} 条")
    errs = [r for r in rows if r.get("error")]
    print(f"抓取失败: {len(errs)} 校")

    if args.dry_run:
        for r in hit[:15]:
            c = next(x for x in r["candidates"] if x["school_level"])
            print(f"  {r['school'][:16]:18s} {c['title'][:40]:42s} {c['url'][:60]}")
        print("dry-run：未写库。")
        return 0

    # 追加进 official_urls.json（只追加、不覆盖既有条目）
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else []
    have = {(e.get("school"), e.get("url")) for e in manifest}
    added = 0
    for r in hit:
        best = next((c for c in r["candidates"] if c["school_level"]), None)
        if not best:
            continue
        m = YEAR_RE.search(best["title"])
        entry = {"school": r["school"], "grad_year": int(m.group(1)) if m else None,
                 "url": best["url"],
                 "note": f"career-nav discover: {best['title'][:60]}"}
        if (entry["school"], entry["url"]) in have:
            continue
        manifest.append(entry)
        have.add((entry["school"], entry["url"]))
        added += 1
    MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"official_urls.json 追加 {added} 条（现 {len(manifest)} 条）")

    # 同时写入 employment_report_status.json：status='discovered'
    # 这样既能被 audit 统计，也能被既有 PDF 抽取管线（extract_candidates）复用。
    # ★ 已存在同校同年的条目不覆盖（华禹/官方已采的优先）。
    STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
    statuses = json.loads(STATUS.read_text(encoding="utf-8")) if STATUS.exists() else []
    seen_key = {(s.get("school"), s.get("grad_year")) for s in statuses}
    seen_url = {s.get("official_url") or s.get("pdf_url") for s in statuses}
    new_rows = 0
    for r in hit:
        best = next((c for c in r["candidates"] if c["school_level"]), None)
        if not best:
            continue
        m = YEAR_RE.search(best["title"])
        gy = int(m.group(1)) if m else None
        if (r["school"], gy) in seen_key or best["url"] in seen_url:
            continue
        rec = {
            "school": r["school"], "title": best["title"], "grad_year": gy,
            "status": "discovered", "source_type": "career_nav_discover",
            "official_url": best["url"],
            "pdf_url": best["url"] if best["is_pdf"] else None,
            "index_url": None,
            "found_by": "employment_report_discover.py",
            "dedup_note": "career 导航栏目页发现，待 PDF/正文抽取",
        }
        statuses.append(rec)
        seen_key.add((r["school"], gy))
        seen_url.add(best["url"])
        new_rows += 1
    STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"status 新增 discovered 条目 {new_rows}（现 {len(statuses)} 条）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
