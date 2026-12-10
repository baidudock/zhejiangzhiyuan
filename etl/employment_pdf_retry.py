"""G-19 就业报告：`pdf_error` 的重试与改道下载。

`pdf_error` 是**下载**失败（404/502/403/超时），不是解析失败。
旧日志把它记成「解析失败」，导致排查方向错——解析器换多少次都没用，
因为文件根本没下来。

本脚本按三类失败分别处理：
  ① 瞬时失败（502 / 超时 / tunnel 错误）→ 原样重试，加 Referer 与更长超时。
  ② 403（反爬）→ 补 Referer / Origin / Accept，并试 http 与 https 两个版本。
  ③ 404（链接已死，多数是 huaue 自己的 /doc2024/ 与 _upload 镜像）
     → 不改猜链接；只做**同页二次发现**：回到索引文章页，重新扫 href，
       看有没有换过地址的 PDF。找不到就明确留 404，不编造。

★ 铁律：本脚本只负责把文件拿下来。**拿不到就是拿不到**，
  绝不因为「应该有这份报告」而去第三方站点抓一份同名的顶替——
  那是把转载当官方。

用法：
    python etl/employment_pdf_retry.py --dry-run
    python etl/employment_pdf_retry.py            # 真下载并更新 status
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urljoin

ROOT = Path(__file__).resolve().parents[1]
OUTDIR = ROOT / "data" / "employment" / "reports"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
MAX_PDF = 60 * 1024 * 1024
SSL_CTX = ssl._create_unverified_context()
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
HREF_RE = re.compile(r"""href\s*=\s*(?:['"]([^'"]+)['"]|([^'">\s]+))""", re.I)


def safe_name(s: str) -> str:
    return re.sub(r"[\\/:*?\"<>|（）()\s]+", "_", s).strip("_")


def get(url: str, referer: str = "", timeout: int = 40) -> tuple[bytes, str]:
    hdr = {"User-Agent": UA,
           "Accept": "application/pdf,text/html,application/xhtml+xml,*/*;q=0.8",
           "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
           "Accept-Encoding": "identity",
           "Connection": "close"}
    if referer:
        hdr["Referer"] = referer
        try:
            hdr["Origin"] = "/".join(referer.split("/")[:3])
        except Exception:
            pass
    req = urllib.request.Request(url, headers=hdr)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
        data = r.read(MAX_PDF + 1)
        return data, r.geturl()


def variants(url: str) -> list[str]:
    """同一资源的几种写法：http/https 互换、去掉 query。"""
    out = [url]
    if url.startswith("https://"):
        out.append("http://" + url[8:])
    elif url.startswith("http://"):
        out.append("https://" + url[7:])
    base = url.split("?")[0]
    if base != url:
        out.append(base)
    return list(dict.fromkeys(out))


def rediscover(page_url: str) -> list[str]:
    """回到索引文章页重新扫 href，找指向 .pdf 的链接（同页二次发现）。"""
    try:
        raw, _ = get(page_url, timeout=30)
    except Exception:
        return []
    html = raw.decode("gbk", "ignore")
    out = []
    for m in HREF_RE.finditer(html):
        href = m.group(1) or m.group(2) or ""
        if not href:
            continue
        u = urljoin(page_url, href)
        if u.lower().split("?")[0].endswith(".pdf"):
            out.append(quote(u, safe=":/?&=#%()+,;@~._-"))
    return list(dict.fromkeys(out))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--school", default="")
    args = ap.parse_args()

    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    only = {s.strip() for s in args.school.split(",") if s.strip()}
    todo = [s for s in statuses if s.get("status") == "pdf_error"
            and (not only or s["school"] in only)]
    if not todo:
        print("没有 pdf_error 记录")
        return 0
    OUTDIR.mkdir(parents=True, exist_ok=True)

    fixed = 0
    for s in todo:
        url = s.get("pdf_url") or ""
        page = s.get("index_url") or ""
        cands = variants(url) if url else []
        print(f"== {s['school']} {s['grad_year']}: {s.get('error')}", flush=True)
        got = None
        for u in cands:
            # ★ 同一个地址要试多次：实测 10 个 pdf_error 里至少 2 个
            #   （宁波诺丁汉 timeout、温州商学院 403）隔几分钟再取就是 200。
            #   只试一次会把**瞬时故障**记成「链接已死」，
            #   于是明明能拿到的报告被永久留在欠账里。
            for attempt in range(3):
                try:
                    data, final = get(u, referer=page, timeout=60)
                    if data[:4] == b"%PDF":
                        got = (data, final)
                        print(f"   ✓ 直连成功（第 {attempt + 1} 次）{u[:80]}",
                              flush=True)
                        break
                    print(f"   × 不是 PDF（{len(data)}B）{u[:70]}", flush=True)
                    break
                except Exception as e:
                    if attempt == 2:
                        print(f"   × {type(e).__name__}: {str(e)[:60]}", flush=True)
                    time.sleep(1.0 * (attempt + 1))
            if got:
                break
        if got is None and page:
            # ③ 同页二次发现：只在原文章页里找，不去第三方
            links = rediscover(page)
            for u in links:
                if u == url:
                    continue
                try:
                    data, final = get(u, referer=page)
                    if data[:4] == b"%PDF":
                        got = (data, final)
                        print(f"   ✓ 同页发现新地址 {u[:80]}", flush=True)
                        break
                except Exception as e:
                    print(f"   × 二次发现失败 {type(e).__name__}", flush=True)
        if got is None:
            s["retry_note"] = "重试仍失败，链接已死或站点持续拒绝"
            print("   → 仍未拿到，保持 pdf_error", flush=True)
            continue
        data, final = got
        digest = hashlib.md5(data).hexdigest()[:8]
        stem = f"{safe_name(s['school'])}_{s['grad_year']}_{digest}"
        pdf = OUTDIR / f"{stem}.pdf"
        if not args.dry_run:
            pdf.write_bytes(data)
        print(f"   → {len(data)} 字节，落 {pdf.name}", flush=True)
        if not args.dry_run:
            s.update({"status": "pending_parse", "pdf_url": final,
                      "pdf_path": str(pdf), "error": None})
            s.pop("retry_note", None)
        fixed += 1
        time.sleep(0.3)

    if not args.dry_run:
        STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=1),
                          encoding="utf-8")
    print(f"重试成功 {fixed}/{len(todo)}"
          + ("（dry-run，未写盘）" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
