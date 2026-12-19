#!/usr/bin/env python3
"""G-19 深一层发现：为无 URL 的图鉴/「一图了解」条目或校方死链条目，
用校方栏目/站内检索找原件。

背景（2026-12-16/17）：
  12 条无 URL 的 blocked 记录来自 huaue 图鉴（只有图片、无校方外链），
  第一轮链接变更发现只做了首页 + 一跳栏目，0 命中。本工具做深一层：
  - 以校方官网 / 就业网 / xxgk 栏目页为种子，BFS 多跳（默认 2 层）；
  - 跟随栏目链接与分页链接（下一页/尾页/数字页），不跨校方域名；
  - 若首页有 GET 站内检索表单，用关键词「就业质量报告」检索一次；
    POST 检索（如 /_web/_search 返回 403）不绕行，只记录 search_skipped；
  - 只收校方域名、校级、标题带年份的报告链接；
  - 记录找到的「其他年份」报告作为证据（证明栏目存在但目标年份缺失）；
  - 只发现、不写 DB；--enqueue 只追加 discovered 行。
  - --with-url：对象改为「自身 URL 是校方域名」的 blocked 条目（死链/验证码/
    不公开/正文过短），按 (school, grad_year) 去重后深一层找同年新原件。

用法：
  python etl/blocked_relink_deep.py --dry-run
  python etl/blocked_relink_deep.py --with-url --apply
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
import ssl
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))  # noqa: E402

from employment_report_discover import ALT_DOMAINS, YEAR_RE, is_school_level  # noqa: E402
from xxgk_employment_discover import (  # noqa: E402
    root_domain, fetch_page, extract_links, COLUMN_KW, decode_html,
)
from blocked_link_rediscover import (  # noqa: E402
    identity, looks_like_report, is_school_owned, host_of, norm,
    collect_xxgk_seeds, allowed_roots_for,
)

DB = ROOT / "data" / "gaokao.db"
BASE = ROOT / "data" / "employment"
STATUS = BASE / "employment_report_status.json"
OUT = BASE / "blocked_relink_deep_index.json"
OUT_WITH_URL = BASE / "blocked_relink_deep_with_url_index.json"
XXGK1 = BASE / "xxgk_discovery_index.json"
XXGK2 = BASE / "xxgk_second_hop_index.json"
BLOCKED = ("no_pdf_link", "pdf_error")


def is_school_owned_url(u: str | None) -> bool:
    """记录自身 URL 是否落在校方已核验域名（.edu.cn 或已登记备用域）。"""
    h = host_of(u)
    if not h:
        return False
    return h.endswith(".edu.cn") or any(
        h == d or h.endswith("." + d) for d in ALT_DOMAINS)


def select_targets(statuses: list[dict], with_url: bool = False) -> list[tuple[int, dict]]:
    """筛选深一层发现对象。

    - with_url=False：无 URL 的 blocked 图鉴条目（原模式）；
    - with_url=True：自身 URL 是校方域名的 blocked 条目（死链/验证码/不公开等），
      按 (school, grad_year) 去重，仅保留首个 status_index，避免同一校同年重复抓。
    """
    out: list[tuple[int, dict]] = []
    seen_key: set[tuple[str, int]] = set()
    for i, s in enumerate(statuses):
        if s.get("status") not in BLOCKED or not s.get("grad_year"):
            continue
        u = s.get("pdf_url") or s.get("official_url")
        if with_url:
            if not is_school_owned_url(u):
                continue
            key = (s.get("school") or "", int(s["grad_year"]))
            if key in seen_key:
                continue
            seen_key.add(key)
        else:
            if u:
                continue
        out.append((i, s))
    return out

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
CTX = ssl._create_unverified_context()

# 更宽的栏目跟随词（深一层发现需要覆盖信息公开/教学/学生等目录页）
DEEP_COL_KW = COLUMN_KW + ("信息公开", "教学", "学生", "下载", "通知", "公告",
                           "新闻", "招生", "培养", "质量", "评估")
PAGE_KW = ("下一页", "下页", "尾页", "末页")
MAX_PAGES_PER_SCHOOL = 45
MAX_DEPTH = 2


def load_idx() -> list[dict]:
    rows: list[dict] = []
    for p in (XXGK1, XXGK2):
        if not p.exists():
            continue
        d = json.loads(p.read_text(encoding="utf-8"))
        rows.extend(d.get("rows", []) if isinstance(d, dict) else d)
    return rows


def parse_search_form(html: str, base: str) -> dict | None:
    """解析首页的站内检索表单：只支持 GET（POST 403 不绕行）。"""
    for m in re.finditer(r"<form[^>]*>.*?</form>", html or "", re.I | re.S):
        f = m.group(0)
        if not re.search(r"search|搜索|检索", f, re.I):
            continue
        am = re.search(r'action\s*=\s*["\']([^"\']+)["\']', f, re.I)
        if not am:
            continue
        method = (re.search(r'method\s*=\s*["\']?(\w+)', f, re.I) or [None, "get"])[1]
        names = re.findall(r'<input[^>]*name\s*=\s*["\']([^"\']+)["\']', f, re.I)
        kw = next((n for n in names if n.lower() in
                   ("keyword", "keywords", "key", "q", "searchword",
                    "lucenenewssearchkey", "wbtreeid")), None)
        if kw is None:
            continue
        return {"action": urllib.parse.urljoin(base, am.group(1)),
                "method": (method or "get").lower(), "kw_name": kw,
                "fields": names}
    return None


def build_search_url(form: dict, keyword: str) -> str:
    """构造 GET 检索 URL；POST 表单返回空串（不绕行）。"""
    if form.get("method") != "get":
        return ""
    p = urllib.parse.urlparse(form["action"])
    q = dict(urllib.parse.parse_qsl(p.query))
    q[form["kw_name"]] = keyword
    return urllib.parse.urlunparse(p._replace(query=urllib.parse.urlencode(q)))


def is_report_link(text: str) -> bool:
    t = text or ""
    if not YEAR_RE.search(t):
        return False
    return ("就业质量" in t or ("就业" in t and "报告" in t)
            or "质量报告" in t or "就业质量报告" in t)


def deep_discover_one(rec: dict, school_row: dict | None, idx_rows: list[dict],
                      delay: float, timeout: int,
                      known_ids: set[str] | None = None) -> dict:
    school, year = rec["school"], int(rec["grad_year"])
    website = (school_row or {}).get("website")
    career = (school_row or {}).get("career_url")
    old = norm(rec.get("pdf_url") or rec.get("official_url"))
    old_id = identity(rec.get("pdf_url") or rec.get("official_url"))
    known_ids = known_ids or set()
    roots = allowed_roots_for(rec, website, career)
    res = {
        "school": school, "grad_year": year, "old_url": old,
        "website": website, "career_url": career,
        "allowed_roots": sorted(roots),
        "pages_fetched": 0, "errors": [], "new_links": [],
        "other_year_reports": [], "search_attempted": None,
        "status": "no_new_link", "note": "",
    }
    if not roots:
        res.update(status="no_seed", note="无可核验校方主域，禁止猜 URL")
        return res

    # 种子：官网 / 就业网 / xxgk 栏目 + 索引里的校方栏目页
    seeds: list[str] = []
    seen_seed: set[str] = set()
    for u in [website, career] + collect_xxgk_seeds(school, idx_rows):
        n = norm(u)
        if n and n != old and n not in seen_seed and host_of(n):
            h = host_of(n)
            if h.endswith(".edu.cn") or any(h.endswith("." + d) for d in ALT_DOMAINS):
                seen_seed.add(n)
                seeds.append(n)

    seen: set[str] = set()
    queue: list[tuple[str, int]] = [(u, 0) for u in seeds[:6]]
    other_years: set[str] = set()
    fetched_any = False

    while queue and len(seen) < MAX_PAGES_PER_SCHOOL:
        url, depth = queue.pop(0)
        if url in seen or url == old:
            continue
        seen.add(url)
        if delay:
            time.sleep(delay)
        try:
            html, final = fetch_page(url, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            res["errors"].append({"url": url,
                                  "error": f"{type(e).__name__}: {e}"[:110]})
            continue
        fetched_any = True
        res["pages_fetched"] += 1
        if not html:
            continue
        base_u = final or url
        # 首页有 GET 检索表单 → 检索一次「就业质量报告」
        if res["search_attempted"] is None and depth == 0:
            form = parse_search_form(html, base_u)
            if form:
                if form["method"] != "get":
                    res["search_attempted"] = "skipped_post"
                else:
                    surl = build_search_url(form, "就业质量报告")
                    res["search_attempted"] = surl
                    if surl and surl not in seen:
                        seen.add(surl)
                        if delay:
                            time.sleep(delay)
                        try:
                            sh, sf = fetch_page(surl, timeout=timeout)
                            res["pages_fetched"] += 1
                            fetched_any = True
                            if sh:
                                for u2, t2 in extract_links(sh, sf or surl):
                                    if is_report_link(t2) and is_school_owned(
                                            host_of(u2), roots):
                                        uu = norm(u2)
                                        if uu == old or identity(uu) == old_id:
                                            continue
                                        m = YEAR_RE.search(t2)
                                        gy = int(m.group(1)) if m else None
                                        if gy == year and looks_like_report(t2) \
                                                and is_school_level(t2, school)[0]:
                                            res["new_links"].append({
                                                "title": t2[:120], "url": uu,
                                                "is_pdf": uu.lower().split("?")[0].endswith(".pdf"),
                                                "found_via": "site_search", "seed": surl,
                                                "reason": "站内检索命中同年校级报告"})
                                        elif gy and gy != year:
                                            other_years.add(f"{gy}|{uu}|{t2[:60]}")
                        except Exception as e:  # noqa: BLE001
                            res["errors"].append({"url": surl,
                                                  "error": f"{type(e).__name__}: {e}"[:110]})

        links = extract_links(html, base_u)
        for u2, t2 in links:
            uu = norm(u2)
            if not uu or uu == old or not is_school_owned(host_of(uu), roots):
                continue
            # 1) 报告链接（任意年份）：同年入 new_links，异年留证据
            if is_report_link(t2):
                m = YEAR_RE.search(t2)
                gy = int(m.group(1)) if m else None
                if gy == year:
                    if looks_like_report(t2) and is_school_level(t2, school)[0] \
                            and identity(uu) != old_id:
                        res["new_links"].append({
                            "title": t2[:120], "url": uu,
                            "is_pdf": uu.lower().split("?")[0].endswith(".pdf"),
                            "found_via": "deep_bfs", "seed": url,
                            "reason": "深一层栏目发现同年校级报告"})
                elif gy:
                    other_years.add(f"{gy}|{uu}|{t2[:60]}")
            # 2) 栏目 / 分页链接：继续下钻
            if depth < MAX_DEPTH and uu not in seen:
                is_page = any(k in t2 for k in PAGE_KW) or re.fullmatch(r"\d{1,3}", t2 or "")
                is_col = (t2 and len(t2) <= 22 and any(k in t2 for k in DEEP_COL_KW))
                if (is_col or is_page) and not uu.lower().split("?")[0].endswith(".pdf"):
                    if len(queue) < 120:
                        queue.append((uu, depth + 1))

    # 去重、按校级+PDF 排序，并排除已知 URL
    best: dict[str, dict] = {}
    for x in res["new_links"]:
        u = norm(x["url"])
        if identity(u) in known_ids:
            continue
        if u not in best:
            best[u] = x
    res["new_links"] = sorted(best.values(),
                              key=lambda x: bool(x.get("is_pdf")), reverse=True)
    res["other_year_reports"] = sorted(other_years)[:20]
    if res["new_links"]:
        res["status"] = "new_link_found"
        res["note"] = f"深一层发现 {len(res['new_links'])} 条同年校方原件（未写库）"
    elif res["errors"] and not fetched_any:
        res["status"] = "fetch_blocked"
        res["note"] = "种子页全部抓取失败，不绕行"
    else:
        res["note"] = "已深一层检索校方栏目/站内检索，未发现同年新原件"
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--enqueue", action="store_true")
    ap.add_argument("--with-url", action="store_true",
                    help="对象改为「自身 URL 为校方域名的 blocked 条目」")
    ap.add_argument("--delay", type=float, default=1.2)
    ap.add_argument("--timeout", type=int, default=10)
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    targets = select_targets(statuses, with_url=args.with_url)
    if args.limit:
        targets = targets[:args.limit]
    idx_rows = load_idx()
    known_ids: set[str] = set()
    for s in statuses:
        for k in ("official_url", "pdf_url", "index_url"):
            if s.get(k):
                known_ids.add(identity(s[k]))
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row

    rows: list[dict] = []
    # ★ 2026-12-17：校名先经 core_school_alias 归一（更名旧称 → 现行院校）。
    #   此前只按 `WHERE name=?` 精确匹配，status 层里的旧校名查不到 →
    #   深度发现根本没启动（连官网都没拿到）。
    from school_alias_index import build_school_name_index
    name_idx = build_school_name_index(con)
    for j, (i, rec) in enumerate(targets, 1):
        r = dict(rec)
        r["status_index"] = i
        sid = name_idx.get((r["school"] or "").strip())
        row = con.execute("SELECT website,career_url FROM core_school WHERE school_id=?",
                          (sid,)).fetchone() if sid else None
        out = deep_discover_one(r, dict(row) if row else None, idx_rows,
                                args.delay, args.timeout, known_ids)
        rows.append(out)
        print(f"[{j:2d}/{len(targets)}] {out['school'][:16]:18s} {out['grad_year']} "
              f"→ {out['status']:14s} 新链接 {len(out['new_links'])} 条"
              f" 异年证据 {len(out['other_year_reports'])} 条"
              f" 抓取 {out['pages_fetched']} 页", flush=True)
    con.close()

    summary = {
        "total": len(rows),
        "by_status": dict(Counter(r["status"] for r in rows)),
        "with_new_link": sum(1 for r in rows if r["new_links"]),
        "new_link_total": sum(len(r["new_links"]) for r in rows),
        "with_other_year_evidence": sum(1 for r in rows if r["other_year_reports"]),
    }
    doc = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "policy": ("深一层：校方栏目多跳 + 分页 + GET 站内检索；只收校方域名、"
                   "校级、同年报告；POST 检索 403 不绕行；只发现不写库"),
        "summary": summary, "rows": rows,
    }
    print("\n汇总:", json.dumps(summary, ensure_ascii=False))
    if args.dry_run:
        for r in rows:
            if r["new_links"]:
                top = r["new_links"][0]
                print(f"  {r['school']} {r['grad_year']}: {top['title'][:40]} {top['url'][:80]}")
        print("dry-run：未写任何文件。")
        return 0

    out_path = OUT_WITH_URL if args.with_url else OUT
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"发现索引写入 {out_path.relative_to(ROOT)}")

    if args.enqueue:
        seen_url = {norm(s.get("official_url") or s.get("pdf_url")) for s in statuses}
        added = 0
        for r in rows:
            for x in r["new_links"]:
                u = norm(x["url"])
                if u in seen_url or u == norm(r["old_url"]):
                    continue
                statuses.append({
                    "school": r["school"], "title": x["title"],
                    "grad_year": r["grad_year"], "status": "discovered",
                    "source_type": "blocked_relink_deep",
                    "official_url": u,
                    "pdf_url": u if x.get("is_pdf") else None,
                    "index_url": None, "found_by": "blocked_relink_deep.py",
                    "relink_from": r["old_url"],
                    "discover_seed": x.get("seed"),
                    "dedup_note": "深一层发现的新校方原件，待抽取与口径闸门",
                })
                seen_url.add(u)
                added += 1
        STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=2),
                          encoding="utf-8")
        print(f"status 新增 discovered 记录 {added} 条（现 {len(statuses)} 条）；未写指标库")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
