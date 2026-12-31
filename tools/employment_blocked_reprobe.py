# -*- coding: utf-8 -*-
"""受阻就业年报批量重探：对 status in (no_pdf_link, pdf_error) 且近届的报告重抓 URL，
提取页内 PDF/附件链接，落盘 HTML 供人工/后续解析。只读网络与落盘，不写库。"""
import json, re, ssl, sys, time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data/employment/reprobe_20251231"
OUT.mkdir(parents=True, exist_ok=True)
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
      "Accept": "text/html,application/xhtml+xml,application/pdf,*/*",
      "Accept-Language": "zh-CN,zh;q=0.9"}
CTX = ssl._create_unverified_context()
PDF_RE = re.compile(r'(?:href|src|data)["\']?\s*[=:]\s*["\']([^"\']+\.(?:pdf|PDF|docx?|xlsx?|zip|rar))["\']', re.I)

def fetch(url, timeout=18):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        data = r.read()
    head = data[:512].lstrip()
    return data, ("pdf" if head.startswith(b"%PDF") else "html")

def absu(base, u):
    if u.startswith("http"): return u
    if u.startswith("//"): return "https:" + u
    from urllib.parse import urljoin
    return urljoin(base, u)

def main():
    st = json.load(open(ROOT / "data/employment/employment_report_status.json", encoding="utf-8"))
    near = [s for s in st if s.get("status") in ("no_pdf_link", "pdf_error")
            and (s.get("grad_year") or 0) >= 2024]
    results = []
    for s in near:
        url = s.get("official_url") or s.get("source_url") or s.get("pdf_url") or ""
        rec = {"school": s["school"], "grad_year": s.get("grad_year"), "status": s["status"], "url": url}
        if not url:
            rec["verdict"] = "no_url"
            results.append(rec); print(f"[no_url] {s['school']} {s.get('grad_year')}"); continue
        try:
            data, kind = fetch(url)
        except Exception as e:
            rec["verdict"] = f"fetch_fail:{type(e).__name__}"
            results.append(rec); print(f"[FAIL] {s['school']} {s.get('grad_year')} {type(e).__name__} {url[:80]}"); continue
        if kind == "pdf":
            fn = OUT / f"{s['school']}_{s.get('grad_year')}.pdf".replace("/", "_")
            fn.write_bytes(data)
            rec["verdict"] = "direct_pdf"; rec["saved"] = fn.name
            rec["bytes"] = len(data)
            results.append(rec); print(f"[PDF!] {s['school']} {s.get('grad_year')} {len(data)}B -> {fn.name}"); continue
        try:
            html = data.decode("utf-8", "ignore")
        except Exception:
            html = ""
        links = sorted({absu(url, u) for u in PDF_RE.findall(html)})
        fn = OUT / f"{s['school']}_{s.get('grad_year')}.html".replace("/", "_")
        fn.write_text(html, encoding="utf-8")
        rec["verdict"] = "page_ok"; rec["bytes"] = len(data)
        rec["pdf_links"] = links[:12]
        rec["saved"] = fn.name
        results.append(rec)
        tag = "LINK" if links else "none"
        print(f"[page:{tag}] {s['school']} {s.get('grad_year')} {len(links)} links {url[:60]}")
        for l in links[:5]: print("    ", l[:120])
        time.sleep(0.4)
    (OUT / "reprobe_result.json").write_text(json.dumps(
        {"generated_at": "2026-12-31", "rows": results}, ensure_ascii=False, indent=1), encoding="utf-8")
    from collections import Counter
    print("\n==", Counter(r["verdict"].split(":")[0] for r in results))

if __name__ == "__main__":
    main()
