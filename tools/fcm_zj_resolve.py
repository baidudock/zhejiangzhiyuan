#!/usr/bin/env python3
"""浙江省属本科高校「一流本科专业建设点」名单页面定向解析（只读探测，不写库）。

在 fcm_zj_probe（粗筛）之后，对每校做「名单向」的站内定向检索（360 优先），抓取
候选页并落盘原始 HTML，输出可复核的表格预览/正文片段，供人工登记解析 spec。

用法：
    python tools/fcm_zj_resolve.py --all --delay 4
    python tools/fcm_zj_resolve.py --schools 中国计量大学,浙江工商大学
    python tools/fcm_zj_resolve.py --all --resume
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
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from fcm_school_probe import HEADERS, search  # noqa: E402

PROBE = ROOT / "data" / "registry" / "fcm_zj_probe.json"
OUT = ROOT / "data" / "registry" / "fcm_zj_resolve.json"
RAW = ROOT / "data" / "raw" / "first_class_major" / "zj"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

QUERIES = [
    "site:{dom} 一流本科专业建设点名单",
    "site:{dom} 国家级 省级 一流本科专业建设点 一览表",
]

RANK_PAT = re.compile(r"(名单|一览表|汇总|公布|获批|入选|新增|通知)")


def slug(school: str) -> str:
    return hashlib.md5(school.encode("utf-8")).hexdigest()[:8]


def fetch(url: str, timeout: int = 20) -> tuple[str | None, str]:
    try:
        r = requests.get(url, headers={"User-Agent": UA}, timeout=timeout, verify=False)
        if r.status_code != 200 or len(r.text) < 800:
            return None, f"HTTP {r.status_code} len={len(r.text)}"
        if r.encoding in (None, "ISO-8859-1"):
            r.encoding = r.apparent_encoding
        return r.text, "ok"
    except Exception as e:  # noqa: BLE001
        return None, str(e)[:100]


def analyze(html: str, url: str, major_names: set[str]) -> dict:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    atts = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        label = a.get_text(" ", strip=True)
        if re.search(r"\.(pdf|xlsx?|docx?|zip|rar)(\?|$)", href, re.I) or "download" in href.lower():
            if label or re.search(r"\.(pdf|xlsx?|docx?)", href, re.I):
                atts.append({"href": href if href.startswith("http") else url,
                             "label": label[:100]})
    tables = []
    for tbl in soup.find_all("table"):
        rows = []
        for tr in tbl.find_all("tr"):
            cells = [re.sub(r"\s+", "", c.get_text(" ", strip=True))
                     for c in tr.find_all(["td", "th"])]
            if cells:
                rows.append(cells)
        if not rows:
            continue
        header = rows[0]
        data = rows[1:]
        major_rows = [r for r in data if any(c in major_names for c in r)]
        if len(major_rows) < 3:
            continue
        tables.append({
            "header": header[:8],
            "n_rows": len(data),
            "n_major_rows": len(major_rows),
            "preview": [" | ".join(r)[:160] for r in data[:40]],
        })
    win_hits: set[str] = set()
    snippets: list[str] = []
    for m in re.finditer(r"一流本科专业(?:建设点)?", text):
        seg = text[m.end(): m.end() + 500]
        win_hits |= {n for n in major_names if n in seg}
        if len(snippets) < 3:
            snippets.append(text[max(0, m.start() - 40): m.end() + 260])
    return {
        "url": url, "title": (soup.title.get_text(strip=True) if soup.title else "")[:100],
        "text_len": len(text),
        "mentions": {y: (f"{y}年度" in text) for y in ("2019", "2020", "2021")},
        "tables": tables[:3],
        "table_major_rows": sum(t["n_major_rows"] for t in tables),
        "list_window_hits": len(win_hits),
        "attachments": atts[:8],
        "snippets": snippets,
    }


def resolve(school: dict, major_names: set[str], delay: float, fetch_n: int) -> dict:
    dom = school["domain"]
    rec = {"school": school["school"], "domain": dom, "queries": [], "candidates": [], "pages": []}
    own: list[dict] = []
    seen: set[str] = set()
    for q in QUERIES:
        qq = q.format(dom=dom)
        res, st, backend = search(qq)
        rec["queries"].append({"q": qq, "status": st, "backend": backend, "n": len(res)})
        if st == "ok":
            own += [x for x in res if urlparse(x["url"]).netloc.lower().endswith(dom)]
        time.sleep(delay)
        if own and any(RANK_PAT.search(x["title"]) for x in own):
            break
    # 去重 + 排序
    uniq: list[dict] = []
    for x in own:
        u = x["url"].split("#")[0]
        if u in seen:
            continue
        seen.add(u)
        uniq.append({"title": x["title"], "url": u})
    uniq.sort(key=lambda x: (0 if "名单" in x["title"] else 1 if "一览" in x["title"] else 2))
    rec["candidates"] = uniq[:12]

    d = RAW / "zj" / slug(school["school"])
    d.mkdir(parents=True, exist_ok=True)
    for i, c in enumerate(uniq[:fetch_n], 1):
        html, st = fetch(c["url"])
        if html is None:
            rec["pages"].append({"url": c["url"], "ok": False, "error": st})
            continue
        fp = d / f"p{i}.html"
        fp.write_text(html, encoding="utf-8")
        info = analyze(html, c["url"], major_names)
        info.update({"ok": True, "file": str(fp.relative_to(ROOT)).replace("\\", "/"),
                     "title": info["title"] or c["title"]})
        rec["pages"].append(info)
        time.sleep(1.0)
    rec["best"] = max((p for p in rec["pages"] if p.get("ok")),
                      key=lambda p: (p["table_major_rows"], p["list_window_hits"]),
                      default={}).get("url", "")
    return rec


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--schools", default="")
    ap.add_argument("--delay", type=float, default=4.0)
    ap.add_argument("--fetch-n", type=int, default=4)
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
        missing = set(want) - {t["school"] for t in targets}
        if missing:
            raise SystemExit(f"未在探测清单：{sorted(missing)}")

    out_path = Path(args.out)
    existing: dict[str, dict] = {}
    if args.resume and out_path.exists():
        old = json.loads(out_path.read_text(encoding="utf-8"))
        existing = {x["school"]: x for x in old.get("schools", [])}
        targets = [t for t in targets if t["school"] not in existing]
        print(f"resume: {len(existing)} 已有，待跑 {len(targets)}")

    for i, t in enumerate(targets, 1):
        rec = resolve(t, major_names, args.delay, args.fetch_n)
        existing[t["school"]] = rec
        best = [p for p in rec["pages"] if p.get("url") == rec.get("best")]
        b = best[0] if best else {}
        print(f"[{i}/{len(targets)}] {t['school']:<16} pages={len(rec['pages'])} "
              f"tbl={b.get('table_major_rows', 0)} list={b.get('list_window_hits', 0)} "
              f"att={len(b.get('attachments', []))} | {(b.get('title') or '')[:40]}", flush=True)
        payload = {
            "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "purpose": "浙江省属本科高校一流本科专业建设点名单页面定向解析（只读，供人工登记 spec）",
            "schools": [existing[k] for k in sorted(existing)],
        }
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
