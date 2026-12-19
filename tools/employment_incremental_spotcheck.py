#!/usr/bin/env python3
"""P1b 后续：候选抽检（只读 GET，不写库、不入队、不过闸）。

从 incremental_discovery 台账里优先取 2025/2026 候选，按学校去重抽样，
对每条原件发普通 GET：核对 HTTP 状态、标题是否含校名、标题/正文是否含届次。
失败如实记录，不绕 WAF/403/验证码。

输出：data/employment/incremental_spotcheck_20261217.json
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / "data" / "employment" / "incremental_discovery_20261217.json"
OUT = ROOT / "data" / "employment" / "incremental_spotcheck_20261217.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
CTX = ssl._create_unverified_context()
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def title_of(html: str) -> str:
    m = TITLE_RE.search(html or "")
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(1))).strip()[:140] if m else ""


def simple_get(url: str, timeout: int = 12) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        raw = r.read(300_000)
        return {"status": r.status, "final_url": r.geturl(),
                "content_type": (r.headers.get("Content-Type") or "").lower(),
                "html": raw.decode("utf-8", "ignore") if b"<html" in raw[:4000].lower()
                        or b"<!doctype" in raw[:4000].lower() else "",
                "bytes": len(raw)}


def fetch_bounded(url: str, attempts: int = 3, backoff: float = 2.0) -> dict[str, Any]:
    last: str = ""
    for i in range(attempts):
        try:
            return simple_get(url)
        except urllib.error.HTTPError as e:
            return {"status": e.code, "final_url": url, "content_type": "",
                    "html": "", "bytes": 0, "error": f"HTTP {e.code}（不绕行）"}
        except urllib.error.URLError as e:
            r = e.reason
            last = f"URLError: {r}"
            if isinstance(r, socket.gaierror):
                break
            if i + 1 < attempts:
                time.sleep(backoff)
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
            break
    return {"status": None, "final_url": url, "content_type": "",
            "html": "", "bytes": 0, "error": last[:140]}


def sample(cands: list[dict[str, Any]], per_year: int = 6) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen_schools: set[str] = set()
    for y in (2026, 2025, 2024):
        picked = 0
        for c in cands:
            if c["grad_year"] != y or c["school"] in seen_schools:
                continue
            out.append(c)
            seen_schools.add(c["school"])
            picked += 1
            if picked >= per_year:
                break
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--delay", type=float, default=2.0)
    ap.add_argument("--per-year", type=int, default=6)
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args()

    doc = json.loads(LEDGER.read_text(encoding="utf-8"))
    cands = doc["candidates"]
    picked = sample(cands, args.per_year)
    rows: list[dict[str, Any]] = []
    for i, c in enumerate(picked, 1):
        r = fetch_bounded(c["url"])
        page_title = title_of(r.get("html") or "")
        blob = f"{c['title']} {page_title}"
        school = (c["school"] or "").strip()
        core = re.sub(r"(学院|大学|学校|职业技术|职业)$", "", school)
        title_ok = bool(core and core in blob) or bool(page_title and school in page_title)
        year_ok = str(c["grad_year"]) in blob or str(c["grad_year"] + 1) in blob
        is_pdf = "application/pdf" in (r.get("content_type") or "") or \
                 c["url"].lower().split("?")[0].endswith(".pdf")
        if r.get("status") == 200 and title_ok and year_ok:
            verdict = "pass_html" if not is_pdf else "pass_pdf"
        elif r.get("status") == 200:
            verdict = "review_title_or_year"
        elif r.get("status"):
            verdict = "blocked"
        else:
            verdict = "fetch_error"
        rows.append({**c, "http_status": r.get("status"),
                     "content_type": r.get("content_type", ""),
                     "final_url": r.get("final_url", c["url"]),
                     "page_title": page_title, "title_ok": title_ok,
                     "year_ok": year_ok, "verdict": verdict,
                     "error": r.get("error", "")})
        print(f"[{i:2d}/{len(picked)}] {c['grad_year']} {c['school'][:14]:16s} "
              f"{verdict:22s} {c['url'][:88]}", flush=True)
        if not args.check_only:
            time.sleep(args.delay)

    summary = {
        "sampled": len(rows),
        "by_verdict": dict(Counter(r["verdict"] for r in rows)),
        "by_year": dict(Counter(r["grad_year"] for r in rows)),
        "policy": ("只读抽检：普通 GET、失败如实记录；不绕验证码/WAF/403；"
                   "不写 status/candidates/指标库；过闸需人工拍板"),
    }
    print(json.dumps(summary, ensure_ascii=False))
    if not args.check_only:
        OUT.write_text(json.dumps({
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "summary": summary, "rows": rows}, ensure_ascii=False, indent=1) + "\n",
            encoding="utf-8")
        print(f"抽检报告写入 {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
