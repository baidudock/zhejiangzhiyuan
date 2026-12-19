#!/usr/bin/env python3
"""G-19 扩面：自动发现各校信息公开网（xxgk）的就业质量报告专栏。

背景（2026-12-15）：
  NCSS 只有 2023/2024 两届本科专题，历史届次与高职院校补采要走各校
  信息公开网。人工逐校找 xxgk 专栏不可扩展，本脚本只做**发现**：

    校方官网首页 → 「信息公开 / xxgk」入口 → xxgk 栏目页
      → 就业/毕业生/教学质量栏目（一跳）→ 就业质量报告链接

  产出候选索引 `data/employment/xxgk_discovery_index.json`，**不写库、
  不下载报告、不写指标**。后续回采仍走既有 PDF/正文抽取与口径闸门。

★ 口径铁律：
  - 只认校方自有域名（与官网同主域，含 xxgk.<root> 子域）；第三方一律不收。
  - 只跟随官网首页真实存在的链接，不猜 URL；xxgk 入口必须记录
    「从首页哪个链接、什么锚文本」发现，便于复核。
  - 报告标题判定复用 employment_report_discover.is_school_level：
    学院级 / 通知类 / 无年份 / 硕博口径一律不记为校级报告。
  - 只做普通 HTTP GET，不绕验证码、不伪造 UA/Referer 证据、不重试轰炸。

用法：
  python etl/xxgk_employment_discover.py --dry-run --limit 10
  python etl/xxgk_employment_discover.py --apply --limit 100 --pool 8
  python etl/xxgk_employment_discover.py --apply --resume   # 续跑剩余学校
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
OUT = ROOT / "data" / "employment" / "xxgk_discovery_index.json"
sys.path.insert(0, str(ROOT / "etl"))

from employment_report_discover import (  # noqa: E402
    TITLE_KW, YEAR_RE, is_school_level,
)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
CTX = ssl._create_unverified_context()
A_RE = re.compile(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
TAG_RE = re.compile(r"<[^>]+>")
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
META_CHARSET_RE = re.compile(rb'charset\s*=\s*["\']?([\w-]+)', re.I)

XXGK_TEXT_KW = ("信息公开", "信息公 开", "校务公开")
COLUMN_KW = ("就业", "毕业生", "教学质量", "学生管理", "招生就业",
             "信息公开事项", "公开目录", "公开清单", "质量报告")
# 明显不是报告链接的排除词（下载/导航/旧版）
REPORT_EXCLUDE = ("申请表", "登记表", "推荐表", "协议书", "模板", "样表")


def root_domain(host: str) -> str:
    """取主域：www.a.edu.cn / xxgk.a.edu.cn → a.edu.cn；a.com.cn → a.com.cn。"""
    p = (host or "").lower().split(".")
    if len(p) >= 3:
        return ".".join(p[-3:])
    return ".".join(p)


def same_root(host_a: str, host_b: str) -> bool:
    return bool(host_a) and bool(host_b) and root_domain(host_a) == root_domain(host_b)


def clean_text(s: str) -> str:
    return re.sub(r"\s+", " ", TAG_RE.sub("", s or "")).strip()


def decode_html(raw: bytes) -> str:
    head = raw[:3000]
    m = META_CHARSET_RE.search(head)
    enc = m.group(1).decode("ascii", "ignore") if m else "utf-8"
    for e in (enc, "utf-8", "gb18030"):
        try:
            return raw.decode(e)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "ignore")


def fetch_page(url: str, timeout: int = 10) -> tuple[str, str]:
    """返回 (html, final_url)。只发普通 GET。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
    })
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        raw = r.read(400_000)
        final = r.geturl()
        ctype = (r.headers.get("Content-Type") or "").lower()
    if "application/pdf" in ctype:
        return "", final
    return decode_html(raw), final


def page_title(html: str) -> str:
    m = TITLE_RE.search(html or "")
    return clean_text(m.group(1))[:120] if m else ""


def extract_links(html: str, base_url: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for m in A_RE.finditer(html or ""):
        href, text = m.group(1).strip(), clean_text(m.group(2))
        if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        url = urllib.parse.urljoin(base_url, href)
        if not url.lower().startswith(("http://", "https://")):
            continue
        out.append((url, text))
    return out


def find_xxgk_links(links: list[tuple[str, str]], school_host: str) -> list[dict]:
    """从官网首页链接里找信息公开入口；只认同主域。"""
    hits: list[dict] = []
    seen: set[str] = set()
    for url, text in links:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if not same_root(host, school_host):
            continue
        p = urllib.parse.urlparse(url)
        low = (host + p.path).lower()
        is_xxgk = "xxgk" in low or any(k in text for k in XXGK_TEXT_KW)
        if not is_xxgk:
            continue
        key = url.split("#")[0]
        if key in seen:
            continue
        seen.add(key)
        # 打分：锚文本含「信息公开」最高，其次路径/子域含 xxgk
        sc = 0
        if "信息公开" in text:
            sc += 5
        if "xxgk" in low:
            sc += 3
        if "xxgk." in host:
            sc += 2
        if len(text) <= 12:
            sc += 1
        hits.append({"url": key, "text": text[:60], "score": sc})
    hits.sort(key=lambda x: x["score"], reverse=True)
    return hits[:5]


def find_report_links(links: list[tuple[str, str]], school: str,
                      school_host: str) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for url, text in links:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if not same_root(host, school_host):
            continue
        p = urllib.parse.urlparse(url)
        is_pdf = p.path.lower().endswith(".pdf") or ".pdf" in url.lower()
        # 锚文本为空时（图片/PDF 直链）用文件名兜底
        label = text
        if not label and is_pdf:
            label = urllib.parse.unquote(p.path.rsplit("/", 1)[-1])
        if not label or any(k in label for k in REPORT_EXCLUDE):
            continue
        hit = any(k in label for k in TITLE_KW) or (
            "就业" in label and ("报告" in label or "质量" in label))
        if not hit:
            continue
        # ★ 无年份的「毕业生就业质量年度报告」是**栏目页**不是报告本身：
        #   三峡大学 xxgk 的该锚文本指向栏目列表页，若当成报告，
        #   `len(reports)==0` 的一跳条件就不成立，栏目里的真实报告永远找不到。
        #   is_school_level 同样要求标题带年份，这里先卡年份保持一致。
        if not YEAR_RE.search(label):
            continue
        key = url.split("#")[0]
        if key in seen:
            continue
        seen.add(key)
        ok, why = is_school_level(label, school)
        m = YEAR_RE.search(label)
        out.append({
            "title": label[:120], "url": key, "is_pdf": is_pdf,
            "grad_year": int(m.group(1)) if m else None,
            "school_level": ok, "reason": why,
        })
    return out


def find_column_links(links: list[tuple[str, str]], school_host: str) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for url, text in links:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if not same_root(host, school_host):
            continue
        p = urllib.parse.urlparse(url)
        if p.path.lower().endswith(".pdf") or "#" in url:
            continue
        if not text or len(text) > 18:
            continue
        if not any(k in text for k in COLUMN_KW):
            continue
        key = url.split("#")[0]
        if key in seen:
            continue
        seen.add(key)
        out.append({"url": key, "text": text[:40]})
    # 就业 > 毕业生 > 教学质量 > 其他
    def sc(c: dict) -> int:
        t = c["text"]
        return (3 if "就业" in t else 0) + (2 if "毕业生" in t else 0) + \
               (1 if "教学质量" in t else 0)
    out.sort(key=sc, reverse=True)
    return out[:8]


def enrich_row(r: dict) -> dict:
    """补齐可复核字段：发布者、证明链、校级报告覆盖届次与条数。"""
    host = urllib.parse.urlparse(r.get("xxgk_url") or "").hostname
    r["xxgk_host"] = host
    r["publisher"] = r.get("xxgk_title") or r.get("school")
    r["proof"] = (f"官网首页链接锚文本「{r.get('xxgk_anchor') or ''}」→ {r['xxgk_url']}"
                  if r.get("xxgk_url") else None)
    sl = [x for x in r.get("reports", []) if x.get("school_level")]
    r["report_count"] = len(sl)
    r["coverage_years"] = sorted({x["grad_year"] for x in sl if x.get("grad_year")})
    return r


def discover_one(school_id: str, school: str, website: str,
                 timeout: int = 10, deep: int = 1, max_columns: int = 4) -> dict:
    res = {
        "school_id": school_id, "school": school, "website": website,
        "status": "no_xxgk", "xxgk_url": None, "xxgk_anchor": None,
        "xxgk_title": None, "columns": [], "reports": [], "error": None,
    }
    home_host = (urllib.parse.urlparse(website).hostname or "").lower()
    try:
        html, final = fetch_page(website, timeout)
    except Exception as e:  # noqa: BLE001
        res["status"] = "fetch_error"
        res["error"] = f"home: {type(e).__name__}: {e}"[:160]
        return res
    home_host = (urllib.parse.urlparse(final).hostname or home_host).lower()
    links = extract_links(html, final)
    xxgks = find_xxgk_links(links, home_host)
    if not xxgks:
        return res

    best = xxgks[0]
    res["xxgk_url"] = best["url"]
    res["xxgk_anchor"] = best["text"]
    try:
        xhtml, xfinal = fetch_page(best["url"], timeout)
    except Exception as e:  # noqa: BLE001
        res["status"] = "xxgk_error"
        res["error"] = f"xxgk: {type(e).__name__}: {e}"[:160]
        return res
    xhost = (urllib.parse.urlparse(xfinal).hostname or home_host).lower()
    res["xxgk_title"] = page_title(xhtml)
    xlinks = extract_links(xhtml, xfinal)

    reports = find_report_links(xlinks, school, xhost)
    columns = find_column_links(xlinks, xhost)
    # 一跳：进就业/教学质量栏目找报告
    if deep > 0 and len(reports) == 0:
        for c in columns[:max_columns]:
            try:
                chtml, cfinal = fetch_page(c["url"], timeout)
            except Exception:  # noqa: BLE001
                continue
            chost = (urllib.parse.urlparse(cfinal).hostname or xhost).lower()
            clinks = extract_links(chtml, cfinal)
            reports.extend(find_report_links(clinks, school, chost))
            # 记录二级栏目（如「就业质量报告」专栏）
            for u, t in clinks:
                h = (urllib.parse.urlparse(u).hostname or "").lower()
                if not same_root(h, chost) or "#" in u:
                    continue
                if "就业质量" in t and len(t) <= 18:
                    columns.append({"url": u.split("#")[0], "text": t[:40]})
    # 去重
    dedup: dict[str, dict] = {}
    for r in reports:
        k = r["url"]
        if k not in dedup or (r["school_level"] and not dedup[k]["school_level"]):
            dedup[k] = r
    reports = sorted(dedup.values(),
                     key=lambda x: (x["school_level"], x["grad_year"] or 0),
                     reverse=True)[:15]
    res["columns"] = columns[:10]
    res["reports"] = reports
    if any(r["school_level"] for r in reports):
        res["status"] = "report_found"
    elif reports:
        res["status"] = "report_unverified"
    elif columns:
        res["status"] = "column_found"
    else:
        res["status"] = "xxgk_only"
    return res


def retry_error_ids(rows: list[dict]) -> set[str]:
    """既有索引里因网络/站点错误失败、值得重试的学校（事实性失败，非口径拒收）。"""
    return {r["school_id"] for r in rows
            if r.get("status") in ("fetch_error", "xxgk_error")}


def targets(con, resume_ids: set[str], offset: int = 0, limit: int = 0):
    live = """SELECT DISTINCT e.school_id FROM ref_major_employment e
              WHERE coalesce(e.note,'') NOT LIKE '%[QUARANTINED]%'
                AND coalesce(e.note,'') NOT LIKE '%[SUPERSEDED]%'"""
    rows = con.execute(
        f"""SELECT school_id, name, website FROM core_school
             WHERE in_zj=1 AND coalesce(website,'')<>''
               AND coalesce(merged_into,'')=''
               AND school_id NOT IN ({live})
             ORDER BY name""").fetchall()
    rows = [r for r in rows if r["school_id"] not in resume_ids]
    if offset:
        rows = rows[offset:]
    if limit:
        rows = rows[:limit]
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--resume", action="store_true",
                    help="读取既有索引，跳过已处理学校，结果合并写回")
    ap.add_argument("--retry-errors", action="store_true",
                    help="只重跑既有索引里 fetch_error/xxgk_error 的学校（结果合并写回）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--offset", type=int, default=0)
    ap.add_argument("--pool", type=int, default=8)
    ap.add_argument("--timeout", type=int, default=10)
    ap.add_argument("--deep", type=int, default=1)
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    out_path = Path(args.out)
    existing = []
    if (args.resume or args.retry_errors) and out_path.exists():
        existing = json.loads(out_path.read_text(encoding="utf-8")).get("rows", [])
    seen_ids = {r["school_id"] for r in existing}

    if args.retry_errors:
        # 只重跑错误行：把**本次实际重跑**的错误行从 existing 里摘出来，重跑后
        # 合并回去（--limit/--offset 时未重跑的行必须留在索引里，不能丢）。
        # 口径不变（同主域 / 首页真实链接 / is_school_level），只是再给一次
        # 机会——上次失败多是代理 502、超时等网络事实。
        retry_ids = retry_error_ids(existing)
        retry_rows = [r for r in existing if r["school_id"] in retry_ids]
        if args.offset:
            retry_rows = retry_rows[args.offset:]
        if args.limit:
            retry_rows = retry_rows[:args.limit]
        retried_ids = {r["school_id"] for r in retry_rows}
        existing = [r for r in existing if r["school_id"] not in retried_ids]
        tgt = [{"school_id": r["school_id"], "name": r.get("school"),
                "website": r.get("website")} for r in retry_rows]
        print(f"重试错误行 {len(tgt)} 所（pool={args.pool}）")
    else:
        con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        tgt = targets(con, seen_ids, args.offset, args.limit)
        con.close()
        print(f"目标学校 {len(tgt)} 所（已有索引 {len(existing)} 行，pool={args.pool}）")

    rows = list(existing)
    with ThreadPoolExecutor(max_workers=args.pool) as p:
        futs = {p.submit(discover_one, r["school_id"], r["name"], r["website"],
                         args.timeout, args.deep): r for r in tgt}
        done = 0
        for f in futs:
            done += 1
            try:
                rows.append(f.result())
            except Exception as e:  # noqa: BLE001
                r = futs[f]
                rows.append({
                    "school_id": r["school_id"], "school": r["name"],
                    "website": r["website"], "status": "fetch_error",
                    "error": f"{type(e).__name__}: {e}"[:160],
                    "xxgk_url": None, "reports": [], "columns": []})
            if done % 20 == 0:
                print(f"  进度 {done}/{len(tgt)}")

    from collections import Counter
    rows = [enrich_row(r) for r in rows]
    c = Counter(r["status"] for r in rows)
    print("状态分布:", dict(c))
    n_rep = sum(1 for r in rows if r["status"] == "report_found")
    n_col = sum(1 for r in rows if r["status"] == "column_found")
    print(f"找到校级报告 {n_rep} 校；找到 xxgk 就业栏目 {n_col} 校")

    if args.apply:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps({
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "policy": "只发现不写库；同主域；首页真实链接；报告判定复用 is_school_level",
            "summary": dict(c),
            "rows": rows,
        }, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"已写入 {out_path}（{len(rows)} 行）")
    else:
        for r in rows[-min(15, len(rows)):]:
            if r["status"] == "report_found":
                rep = next(x for x in r["reports"] if x["school_level"])
                print(f"  {r['school'][:16]:18s} {rep['title'][:38]:40s} {rep['url'][:60]}")
        print("dry-run：未写文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
