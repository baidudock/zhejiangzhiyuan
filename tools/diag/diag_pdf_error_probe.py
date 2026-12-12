#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""诊断：9 条 pdf_error 到底还有没有救。

只读探测，不改 status、不写指标、不落候选。

对每条失效 PDF 试几种**不改语义**的变体：
  1. 原样重放（带浏览器 UA + 索引页 Referer）；
  2. http ↔ https 互换；
  3. 去掉 query（很多校站把 `?n=<中文文件名>` 当路径的一部分，反而 404）；
  4. 去掉 `www.`；
  5. 补 `www.`。

判据：返回 200 且 Content-Type 是 PDF（或魔数 %PDF）才算可用。
只有 HTML 错误页 / 风控页一律判失败，不把「能打开」当成「拿到报告」。

用法：
    python tools/diag/diag_pdf_error_probe.py
"""
from __future__ import annotations

import json
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
CTX = ssl._create_unverified_context()


def variants(url: str, referer: str) -> list[tuple[str, str]]:
    u = urllib.parse.urlsplit(url)
    out = [("原样", url)]
    flipped = u._replace(scheme="https" if u.scheme == "http" else "http")
    out.append(("换协议", urllib.parse.urlunsplit(flipped)))
    if u.query:
        out.append(("去 query", urllib.parse.urlunsplit(u._replace(query=""))))
    host = (u.hostname or "").lower()
    if host.startswith("www."):
        out.append(("去 www", urllib.parse.urlunsplit(
            u._replace(netloc=host[4:] + (f":{u.port}" if u.port else "")))))
    else:
        out.append(("补 www", urllib.parse.urlunsplit(
            u._replace(netloc="www." + host + (f":{u.port}" if u.port else "")))))
    # 去重，保序
    seen, res = set(), []
    for label, v in out:
        if v not in seen:
            seen.add(v)
            res.append((label, v))
    return res


def probe(url: str, referer: str, timeout: int = 20) -> tuple[bool, str, int, bytes]:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Referer": referer,
        "Accept": "application/pdf,*/*",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
            head = r.read(1024)
            ctype = r.headers.get("Content-Type", "")
            return (b"%PDF" in head or "pdf" in ctype.lower(),
                    ctype, r.status, head)
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}", e.code, b""
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:70]}", 0, b""


def main() -> int:
    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    bad = [x for x in statuses if x.get("status") == "pdf_error"]
    print(f"pdf_error {len(bad)} 条\n")
    recovered = []
    for st in bad:
        url = st.get("attachment_url") or st.get("pdf_url") or ""
        ref = st.get("index_url") or st.get("official_url") or ""
        print(f"--- {st.get('school')} {st.get('grad_year')}  {st.get('error','')[:50]}")
        for label, v in variants(url, ref):
            ok, ctype, code, head = probe(v, ref)
            print(f"    {label:<6} {code:>3} {ctype[:28]:<28} {'✅ PDF' if ok else ''}")
            if ok:
                recovered.append((st, label, v))
                break
            time.sleep(0.15)
    print(f"\n可恢复 {len(recovered)}/{len(bad)}")
    for st, label, v in recovered:
        print(f"  {st['school']} {st['grad_year']} ← {label}: {v[:120]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
