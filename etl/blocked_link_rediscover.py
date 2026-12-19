#!/usr/bin/env python3
"""G-19：为失败终态记录发现「新的校方原件链接」（只发现、不写库、不重抓旧死链）。

背景（2026-12-16）：
  29 条就业报告记录处于失败终态（no_pdf_link / pdf_error）。已对旧链接做过
  两轮低频刷新且全部维持终态，重复抓旧链接无意义。本工具改为「链接变更发现」：
  以校方已核验域名（core_school.website / career_url + 记录自身的校方 URL +
  既有 xxgk 发现索引里的校方报告链接）为种子，低速检索与阻断届次匹配的新报告
  页面/PDF。

铁律：
  - 绝不请求旧死链（与 old_url 归一化后相同的 URL 一律跳过）。
  - 只接受校方域名：与已核验主域同主域（root_domain 相同），或本记录自身
    出现过的校方域名主域；huaue 等第三方只作线索、不当原件。
  - 与口径闸门同源：校级判定复用 is_school_level，标题必须带届别年份且等于
    阻断记录的目标届次。
  - 尊重 WAF/验证码/403：只发普通 GET，失败如实记 fetch_blocked，不绕行。
  - 只读：不写 DB、不改 status/candidates，只输出发现索引供人工/后续过闸。
        加 --enqueue 也只新增 status='discovered' 记录并标注入队来源，不写指标。

用法：
  python etl/blocked_link_rediscover.py --dry-run
  python etl/blocked_link_rediscover.py --apply --delay 1.5
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import sqlite3
import ssl
import sys
import time
import urllib.error
import urllib.parse
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))  # noqa: E402

from employment_report_discover import (  # noqa: E402
    ALT_DOMAINS, YEAR_RE, TITLE_KW, is_school_level,
)
from xxgk_employment_discover import (  # noqa: E402
    root_domain, same_root, fetch_page, extract_links, find_report_links,
    COLUMN_KW,
)

DB = ROOT / "data" / "gaokao.db"
BASE = ROOT / "data" / "employment"
STATUS = BASE / "employment_report_status.json"
OUT = BASE / "blocked_relink_index.json"
XXGK1 = BASE / "xxgk_discovery_index.json"
XXGK2 = BASE / "xxgk_second_hop_index.json"

BLOCKED = ("no_pdf_link", "pdf_error")
MAX_SEED_PAGES = 6  # 每校最多抓取的种子栏目页，避免爬散


def norm(u: str | None) -> str:
    return (u or "").split("#")[0].strip()


def host_of(u: str | None) -> str:
    import urllib.parse
    return (urllib.parse.urlparse(u or "").hostname or "").lower()


def identity(u: str | None) -> str:
    """URL 身份：去协议/端口/片段/末尾斜杠，保留路径与查询。

    用于识别「同一封旧死链的 http→https、:443 变体」，
    避免把伪装成新链接的旧附件再次入队。
    """
    import urllib.parse
    n = norm(u)
    p = urllib.parse.urlparse(n)
    host = (p.hostname or "").lower()
    path = p.path.rstrip("/")
    query = urllib.parse.urlencode(sorted(urllib.parse.parse_qsl(p.query)))
    return f"{host}{path}?{query}"


NOTICE_KW = ("通知", "公告", "招聘会", "关于开展", "关于举办", "公示",
             "采购", "招标", "中标", "问卷", "填报", "评选", "表彰")


def looks_like_report(title: str) -> bool:
    """标题必须是真报告，不是带年份的通知/招聘会/方法论文章。"""
    t = (title or "").strip()
    if not t or not YEAR_RE.search(t):
        return False
    if not any(k in t for k in TITLE_KW):
        return False
    # 去掉开头日期串（如「09 2026-10 关于开展…」）再判通知词
    head = re.sub(r"^\s*\d{1,2}\s+20\d{2}[-/年]\s*\d{1,2}[-/月]?\s*", "", t)
    head = re.sub(r"^\s*20\d{2}[-/年]\s*\d{1,2}[-/月]?\s*\d{0,2}\s*日?\s*", "", head)
    if any(k in head[:36] for k in NOTICE_KW):
        return False
    return True


def is_school_owned(host: str, allowed_roots: set[str]) -> bool:
    """校方域名判定：与已核验主域同主域，或在已登记校方备用域清单中。"""
    if not host:
        return False
    if any(host == d or host.endswith("." + d) for d in ALT_DOMAINS):
        return True
    r = root_domain(host)
    return bool(r) and r in allowed_roots


def collect_index_hits(school: str, year: int, old_url: str,
                       idx_rows: list[dict]) -> list[dict]:
    """从既有发现索引里取同年、且 URL 与旧死链不同的校方报告链接。"""
    hits: list[dict] = []
    seen: set[str] = set()
    old, old_id = norm(old_url), identity(old_url)
    for r in idx_rows:
        if r.get("school") != school:
            continue
        for x in (r.get("reports") or []):
            if x.get("grad_year") != year:
                continue
            u = norm(x.get("url"))
            if not u or u == old or identity(u) == old_id or u in seen:
                continue
            if not looks_like_report(x.get("title") or ""):
                continue
            seen.add(u)
            hits.append({
                "title": x.get("title") or "", "url": u,
                "is_pdf": bool(x.get("is_pdf")),
                "found_via": "existing_discovery_index",
                "reason": "同年报告、URL 与旧死链不同",
            })
    return hits


def allowed_roots_for(rec: dict, website: str | None,
                      career: str | None) -> set[str]:
    """由校方已核验域名 + 记录自身出现过的校方 URL 构造允许主域集合。"""
    roots: set[str] = set()
    for u in (website, career, rec.get("official_url"),
              rec.get("pdf_url"), rec.get("xxgk_url"), rec.get("index_url")):
        h = host_of(u)
        if not h:
            continue
        alt = next((d for d in ALT_DOMAINS if h == d or h.endswith("." + d)), None)
        if alt:
            # 已登记校方备用域：主域直接取登记值，避免 root_domain 把
            # jy.wzvtc.cn 截成三段主域而漏掉同校其它子站。
            roots.add(alt)
        elif h.endswith(".edu.cn"):
            roots.add(root_domain(h))
    return roots


def seed_urls(rec: dict, website: str | None, career: str | None,
              idx_hits: list[dict]) -> list[str]:
    """校方种子页；旧死链一律跳过；第三方链接不当种子。"""
    out: list[str] = []
    seen: set[str] = set()
    old = norm(rec.get("pdf_url") or rec.get("official_url"))
    for u in (website, career, rec.get("xxgk_url"), rec.get("index_url"),
              rec.get("official_url")):
        n = norm(u)
        if not n or n == old or n in seen:
            continue
        h = host_of(n)
        if not h.endswith(".edu.cn") and not any(h.endswith("." + d) for d in ALT_DOMAINS):
            # index_url 常是 huaue 线索，不当种子
            continue
        seen.add(n)
        out.append(n)
    # 索引里的新链接也是校方种子（可下钻其页面附件）
    for x in idx_hits:
        n = norm(x["url"])
        if n and n != old and n not in seen:
            seen.add(n)
            out.append(n)
    return out


def collect_xxgk_seeds(school: str, idx_rows: list[dict]) -> list[str]:
    """从既有 xxgk 发现索引取该校的校方栏目种子（xxgk_url + columns）。"""
    out: list[str] = []
    seen: set[str] = set()
    for r in idx_rows:
        if r.get("school") != school:
            continue
        cands = [r.get("xxgk_url")]
        for c in (r.get("columns") or []):
            if isinstance(c, dict):
                cands.append(c.get("url"))
        for u in cands:
            n = norm(u)
            if not n or n in seen:
                continue
            h = host_of(n)
            if h.endswith(".edu.cn") or any(h.endswith("." + d) for d in ALT_DOMAINS):
                seen.add(n)
                out.append(n)
    return out


def www_variants(seeds: list[str], roots: set[str]) -> list[str]:
    """裸域（apex）种子后紧邻补同主域的 www 主机名。

    2026-12-17 实测：wmu.edu.cn / wzpt.edu.cn 裸域 DNS 不解析，www.<apex> 正常
    且证书 SAN 为 *.wmu.edu.cn / *.wzpt.edu.cn —— 同主域的主机名规范化，
    不是猜 URL；只在裸域（a.edu.cn / a.cn 这类两段或 edu.cn 三段）补，
    子域（jy.wzvtc.cn、job.wmu.edu.cn）与已有 www 的不动。
    """
    out: list[str] = []
    for u in seeds:
        if u not in out:
            out.append(u)
        h = host_of(u)
        if not h or h.startswith("www."):
            continue
        is_apex = (h.count(".") == 1) or (h.endswith(".edu.cn") and h.count(".") == 2)
        if not is_apex:
            continue
        w = f"www.{h}"
        if roots and not is_school_owned(w, roots):
            continue
        p = urllib.parse.urlparse(u)
        netloc = f"{w}:{p.port}" if p.port else w
        nu = urllib.parse.urlunparse(p._replace(netloc=netloc))
        if nu not in out:
            out.append(nu)
    return out


def _retryable(exc: BaseException) -> bool:
    """只对瞬时握手/超时/连接错误重试。

    确定性拒绝一律不重试：HTTP 4xx/5xx（403/404 等，不绕 WAF）与 DNS 不解析。
    """
    if isinstance(exc, urllib.error.HTTPError):
        return False
    if isinstance(exc, urllib.error.URLError):
        r = exc.reason
        if isinstance(r, socket.gaierror):
            return False  # 裸域不解析是确定性的，交给 www_variants 补主机名
        return isinstance(r, (OSError, TimeoutError))
    return isinstance(exc, (TimeoutError, ConnectionError, ssl.SSLError))


def fetch_with_retry(url: str, timeout: int = 10, attempts: int = 4,
                     backoff: float = 2.0) -> tuple[str, str]:
    """有界重试的普通 GET：只重试瞬时错误，失败如实抛出（不绕行）。"""
    last: Exception | None = None
    for i in range(max(1, attempts)):
        try:
            return fetch_page(url, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            last = e
            if i + 1 >= attempts or not _retryable(e):
                raise
            time.sleep(backoff)
    raise last  # pragma: no cover


def school_site_row(con: sqlite3.Connection, name: str) -> dict | None:
    """取校方站点字段；历史占位行（升格改名）官网为空时沿 merged_into 继承继任校。

    例：浙江机电职业技术学院（SX00022）已并入浙江机电职业技术大学（S4133012861），
    继任校官网/就业网已核验，历史行不另存 URL、也不猜 URL。

    ★ 2026-12-17：校名先经 `core_school_alias` 归一（更名旧称 → 现行院校）。
      此前只按 `WHERE name=?` 精确匹配，status 层里的旧校名（如「上海电力学院」）
      直接查不到 → 重发现链根本没启动。旧名与现行名归到同一 canonical，
      站点字段取现行记录，merged_into 继承逻辑保留。
    """
    from school_alias_index import build_school_name_index, canonical_school_id

    con.row_factory = sqlite3.Row
    idx = build_school_name_index(con)
    sid = idx.get((name or "").strip())
    if not sid:
        return None
    row = con.execute(
        "SELECT website, career_url, merged_into FROM core_school WHERE school_id=?",
        (sid,)).fetchone()
    if not row:
        return None
    out = {"website": row["website"], "career_url": row["career_url"]}
    if not out["website"] and row["merged_into"]:
        succ = con.execute(
            "SELECT website, career_url FROM core_school WHERE school_id=?",
            (row["merged_into"],)).fetchone()
        if succ:
            out["website"] = succ["website"]
            out["career_url"] = out["career_url"] or succ["career_url"]
    return out


def discover_one(rec: dict, school_row: dict | None, idx_rows: list[dict],
                 delay: float, timeout: int, known_ids: set[str] | None = None) -> dict:
    school, year = rec["school"], int(rec["grad_year"])
    website = (school_row or {}).get("website")
    career = (school_row or {}).get("career_url")
    old = norm(rec.get("pdf_url") or rec.get("official_url"))
    old_id = identity(rec.get("pdf_url") or rec.get("official_url"))
    known_ids = known_ids or set()
    roots = allowed_roots_for(rec, website, career)
    hits = collect_index_hits(school, year, old, idx_rows)
    # 索引命中也要排除「已在 status 出现过的 URL」（含另一条 blocked 记录的旧链接）
    hits = [h for h in hits if identity(h["url"]) not in known_ids]
    seeds = seed_urls(rec, website, career, hits)
    # 追加 xxgk 索引里的校方栏目页种子（图鉴类无 URL 条目靠这个找原件）
    for u in collect_xxgk_seeds(school, idx_rows):
        if u not in seeds and u != old:
            seeds.append(u)
    # 裸域种子补同主域 www 主机名（wmu.edu.cn / wzpt.edu.cn 裸域不解析）
    seeds = www_variants(seeds, roots)

    res = {
        "school": school, "grad_year": year,
        "status_index": rec.get("status_index"),
        "old_url": old, "old_status": rec.get("status"),
        "website": website, "career_url": career,
        "allowed_roots": sorted(roots),
        "index_new_links": hits,
        "new_links": list(hits),
        "pages_fetched": 0, "errors": [], "status": "no_new_link",
        "note": "",
    }
    if not roots:
        res.update(status="no_seed", note="无可核验校方主域，禁止猜 URL")
        return res

    # 索引命中即为「新校方原件线索」，即使站点抓不动也保留
    fetched_seeds: set[str] = set()
    for seed in seeds[:MAX_SEED_PAGES]:
        if delay:
            time.sleep(delay)
        try:
            html, final = fetch_with_retry(seed, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            res["errors"].append({"url": seed, "error": f"{type(e).__name__}: {e}"[:120]})
            continue
        fetched_seeds.add(seed)
        res["pages_fetched"] += 1
        if not html:
            continue  # PDF 或空正文，作为候选链接已在种子里保留
        links = extract_links(html, final or seed)
        seed_host = host_of(final or seed)
        # 校级报告链接（同年）
        for x in find_report_links(links, school, seed_host):
            if x.get("grad_year") != year:
                continue
            u = norm(x["url"])
            if u == old or identity(u) == old_id:
                continue  # ★ 绝不把旧死链（含 http→https/:443 变体）当新链接
            if not looks_like_report(x.get("title") or ""):
                continue
            if not x.get("school_level"):
                continue
            if not is_school_owned(host_of(u), roots):
                continue
            res["new_links"].append({
                "title": x["title"], "url": u, "is_pdf": x["is_pdf"],
                "found_via": "relink_crawl", "seed": seed,
                "school_level": x.get("school_level"), "reason": x.get("reason"),
            })
        # 只跟同校方栏目页再下一层
        for u, text in links:
            if not text or len(text) > 18 or not any(k in text for k in COLUMN_KW):
                continue
            n = norm(u)
            if n == old or n in fetched_seeds or n in seeds:
                continue
            if not is_school_owned(host_of(n), roots):
                continue
            if n.lower().split("?")[0].endswith(".pdf"):
                continue
            if delay:
                time.sleep(delay)
            try:
                h2, f2 = fetch_with_retry(n, timeout=timeout)
            except Exception as e:  # noqa: BLE001
                res["errors"].append({"url": n, "error": f"{type(e).__name__}: {e}"[:120]})
                continue
            fetched_seeds.add(n)
            res["pages_fetched"] += 1
            if not h2:
                continue
            for x in find_report_links(extract_links(h2, f2 or n), school, host_of(f2 or n)):
                if x.get("grad_year") != year:
                    continue
                u2 = norm(x["url"])
                if u2 == old or identity(u2) == old_id:
                    continue
                if not looks_like_report(x.get("title") or "") or not x.get("school_level"):
                    continue
                if not is_school_owned(host_of(u2), roots):
                    continue
                res["new_links"].append({
                    "title": x["title"], "url": u2, "is_pdf": x["is_pdf"],
                    "found_via": "relink_crawl", "seed": n,
                    "school_level": x.get("school_level"), "reason": x.get("reason"),
                })

    # 去重并按「校级优先 + PDF 优先」排序
    def rank(x: dict) -> tuple:
        return (bool(x.get("school_level")), bool(x.get("is_pdf")))

    best: dict[str, dict] = {}
    for x in res["new_links"]:
        u = norm(x["url"])
        if identity(u) in known_ids:
            continue
        if u not in best or rank(x) > rank(best[u]):
            best[u] = x
    res["new_links"] = sorted(best.values(), key=rank, reverse=True)
    if res["new_links"]:
        res["status"] = "new_link_found"
        res["note"] = f"发现 {len(res['new_links'])} 条同年校方新链接（未写库）"
    elif res["errors"] and not fetched_seeds:
        res["status"] = "fetch_blocked"
        res["note"] = "校方种子页全部抓取失败，不绕行"
    else:
        res["note"] = "已检索校方站点，未发现同年新原件"
    return res


def load_index_rows() -> list[dict]:
    rows: list[dict] = []
    for p in (XXGK1, XXGK2):
        if not p.exists():
            continue
        d = json.loads(p.read_text(encoding="utf-8"))
        rows.extend(d.get("rows", []) if isinstance(d, dict) else d)
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--enqueue", action="store_true",
                    help="仅把新链接作为 discovered 记录追加进 status（不写指标库）")
    ap.add_argument("--delay", type=float, default=1.5)
    ap.add_argument("--timeout", type=int, default=10)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--infographic-only", action="store_true",
                    help="只跑无 URL 的图鉴/一图了解条目（从校方站点找真原件）")
    ap.add_argument("--out", type=Path, default=None,
                    help="发现索引输出路径，默认 blocked_relink_index.json")
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    blocked = [(i, s) for i, s in enumerate(statuses)
               if s.get("status") in BLOCKED and s.get("grad_year")]
    if args.infographic_only:
        blocked = [(i, s) for i, s in blocked
                   if not (s.get("pdf_url") or s.get("official_url"))]
    if args.limit:
        blocked = blocked[:args.limit]
    idx_rows = load_index_rows()
    # status 中出现过的所有 URL 视为「已知」，不作为新链接重复入队
    known_ids: set[str] = set()
    for s in statuses:
        for k in ("official_url", "pdf_url", "index_url"):
            if s.get(k):
                known_ids.add(identity(s[k]))
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row

    rows: list[dict] = []
    for j, (i, rec) in enumerate(blocked, 1):
        r = dict(rec)
        r["status_index"] = i
        row = school_site_row(con, r["school"])
        out = discover_one(r, row, idx_rows,
                           args.delay, args.timeout, known_ids)
        rows.append(out)
        print(f"[{j:2d}/{len(blocked)}] {out['school'][:14]:16s} {out['grad_year']} "
              f"→ {out['status']:15s} 新链接 {len(out['new_links'])} 条"
              f"（抓取 {out['pages_fetched']} 页）", flush=True)
    con.close()

    summary = {
        "total": len(rows),
        "by_status": dict(Counter(r["status"] for r in rows)),
        "with_new_link": sum(1 for r in rows if r["new_links"]),
        "new_link_total": sum(len(r["new_links"]) for r in rows),
    }
    doc = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "policy": ("只发现新校方原件；不重抓旧死链；不绕WAF/验证码；"
                   "校级判定与口径闸门同源；不写DB"),
        "summary": summary, "rows": rows,
    }
    print("\n汇总:", json.dumps(summary, ensure_ascii=False))
    if args.dry_run:
        for r in rows:
            if r["new_links"]:
                top = r["new_links"][0]
                print(f"  {r['school']} {r['grad_year']}: {top['title'][:38]} "
                      f"{top['url'][:80]}")
        print("dry-run：未写任何文件。")
        return 0

    out_path = args.out or OUT
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"发现索引写入 {out_path.relative_to(ROOT)}")

    if args.enqueue:
        # 只把新校方链接追加为 discovered 记录；不覆盖任何既有行、不写指标库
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
                    "source_type": "blocked_relink", "official_url": u,
                    "pdf_url": u if x.get("is_pdf") else None,
                    "index_url": None, "found_by": "blocked_link_rediscover.py",
                    "relink_from": r["old_url"],
                    "discover_seed": x.get("seed") or x.get("found_via"),
                    "dedup_note": "链接变更发现的新校方原件，待 PDF/正文抽取与口径闸门",
                })
                seen_url.add(u)
                added += 1
        STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"status 新增 discovered 记录 {added} 条（现 {len(statuses)} 条）；未写指标库")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
