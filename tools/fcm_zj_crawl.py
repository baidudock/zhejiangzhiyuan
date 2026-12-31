#!/usr/bin/env python3
"""浙江省属本科高校「一流本科专业建设点」名单页面站内爬取（只读探测，不写库）。

检索入口（360/头条）限流严重时，改为不依赖搜索引擎的站内爬取：从教务处/招生网/
主站首页出发，沿「专业建设 / 一流专业 / 本科专业 / 教学建设」类栏目链接下钻一层，
抓取含「一流本科专业建设点」且带表格或名单枚举的页面，落盘 HTML 供人工登记 spec。

用法：
    python tools/fcm_zj_crawl.py --all --resume
    python tools/fcm_zj_crawl.py --schools 浙江工业大学,浙江师范大学
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from fcm_zj_resolve import analyze  # noqa: E402

PROBE = ROOT / "data" / "registry" / "fcm_zj_probe.json"
OUT = ROOT / "data" / "registry" / "fcm_zj_crawl.json"
RAW = ROOT / "data" / "raw" / "first_class_major" / "zj" / "crawl"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}

# 入口子域：教务处 / 教务部 / 本科招生 / 信息公开 / 主站
ROOT_HOSTS = ["jwc", "jwb", "jww", "jwk", "jw", "bkzs", "zs", "zsb", "xxgk", "www"]
KEY_RE = re.compile(r"(专业建设|一流本科专业|一流专业|本科专业|专业设置|专业一览|专业介绍|"
                    r"教学建设|质量工程|本科教学工程|专业建设成果|教学成果)")


def fetch(url: str, timeout: int = 12) -> str | None:
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout, verify=False)
        if r.status_code != 200 or len(r.text) < 500:
            return None
        if r.encoding in (None, "ISO-8859-1"):
            r.encoding = r.apparent_encoding
        return r.text
    except Exception:  # noqa: BLE001
        return None


def links_of(html: str, base: str, dom: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("javascript:", "#", "mailto:")):
            continue
        u = urljoin(base, href).split("#")[0]
        host = urlparse(u).netloc.lower()
        if not host.endswith(dom) or u in seen:
            continue
        seen.add(u)
        out.append({"url": u, "text": a.get_text(" ", strip=True)[:60]})
    return out


def crawl(school: dict, major_names: set[str]) -> dict:
    dom = school["domain"]
    rec = {"school": school["school"], "domain": dom, "roots": [], "pages": []}
    roots: list[tuple[str, str]] = []
    for h in ROOT_HOSTS:
        roots.append((f"https://{h}.{dom}/", h))
    # 主站首页兜底用探测时记录的 website 域名
    found: list[dict] = []
    for url, tag in roots:
        html = fetch(url)
        if not html:
            continue
        rec["roots"].append({"url": url, "ok": True})
        ls = links_of(html, url, dom)
        cand = [x for x in ls if KEY_RE.search(x["text"]) or KEY_RE.search(x["url"])]
        for c in cand[:10]:
            found.append({"url": c["url"], "text": c["text"], "from": url})
        if len(rec["roots"]) >= 2 and cand:
            break
        if len(rec["roots"]) >= 3:
            break
    # 去重
    uniq, seen = [], set()
    for c in found:
        if c["url"] in seen:
            continue
        seen.add(c["url"])
        uniq.append(c)

    d = RAW / hashlib.md5(school["school"].encode("utf-8")).hexdigest()[:8]
    d.mkdir(parents=True, exist_ok=True)
    n = 0
    queue = uniq[:8]
    extra: list[dict] = []
    for c in queue:
        n += 1
        html = fetch(c["url"])
        if not html:
            rec["pages"].append({"url": c["url"], "ok": False})
            continue
        fp = d / f"p{n}.html"
        fp.write_text(html, encoding="utf-8")
        info = analyze(html, c["url"], major_names)
        info.update({"ok": True, "file": str(fp.relative_to(ROOT)).replace("\\", "/")})
        rec["pages"].append(info)
        # 栏目页再下钻一层（只跟标题含「一流」的条目）
        if info["table_major_rows"] < 3:
            for l2 in links_of(html, c["url"], dom):
                if "一流" in l2["text"] and l2["url"] not in seen and len(extra) < 5:
                    seen.add(l2["url"])
                    extra.append({"url": l2["url"], "text": l2["text"]})
        time.sleep(0.3)
    for c in extra:
        n += 1
        html = fetch(c["url"])
        if not html:
            continue
        fp = d / f"p{n}.html"
        fp.write_text(html, encoding="utf-8")
        info = analyze(html, c["url"], major_names)
        info.update({"ok": True, "file": str(fp.relative_to(ROOT)).replace("\\", "/")})
        rec["pages"].append(info)
        time.sleep(0.3)

    pages = [p for p in rec["pages"] if p.get("ok")]
    rec["best"] = max(pages, key=lambda p: (p["table_major_rows"], p["list_window_hits"]),
                      default={}).get("url", "")
    return rec


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--schools", default="")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()

    import sqlite3
    con = sqlite3.connect(f"file:{ROOT / 'data' / 'gaokao.db'}?mode=ro", uri=True)
    major_names = {r[0] for r in con.execute(
        "SELECT DISTINCT name FROM core_major WHERE name IS NOT NULL AND length(name)>=2")}
    con.close()

    probe = json.loads(PROBE.read_text(encoding="utf-8"))["schools"]
    targets = probe
    if args.schools:
        want = [s.strip() for s in args.schools.split(",") if s.strip()]
        targets = [t for t in probe if t["school"] in want]
    out_path = Path(args.out)
    existing: dict[str, dict] = {}
    if args.resume and out_path.exists():
        old = json.loads(out_path.read_text(encoding="utf-8"))
        existing = {x["school"]: x for x in old.get("schools", [])}
        targets = [t for t in targets if t["school"] not in existing]
        print(f"resume: {len(existing)} 已有，待跑 {len(targets)}")

    for i, t in enumerate(targets, 1):
        rec = crawl(t, major_names)
        existing[t["school"]] = rec
        pages = [p for p in rec["pages"] if p.get("ok")]
        b = next((p for p in pages if p["url"] == rec.get("best")), {})
        print(f"[{i}/{len(targets)}] {t['school']:<16} roots={len(rec['roots'])} "
              f"pages={len(pages)} tbl={b.get('table_major_rows', 0)} "
              f"list={b.get('list_window_hits', 0)} | {(b.get('title') or '')[:36]}", flush=True)
        out_path.write_text(json.dumps({
            "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "purpose": "浙江省属本科高校一流本科专业建设点名单页面站内爬取（只读）",
            "schools": [existing[k] for k in sorted(existing)],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
