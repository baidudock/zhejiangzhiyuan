"""从已抓取的微信 HTML 中批量下载图片（原图）。

用法：
    python tools/img_grab.py <html> <tag> [--range 8-36] [--orig]
"""
from __future__ import annotations

import argparse
import html as htmllib
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
      "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 "
      "Mobile/15E148 Safari/604.1")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("html")
    ap.add_argument("tag")
    ap.add_argument("--range", default=None, help="只下第 a-b 张（1 基，含端点）")
    ap.add_argument("--orig", action="store_true", help="把 /640 换成 /0 取原图")
    ap.add_argument("--out", default=str(ROOT / "data" / "police" / "web" / "img"))
    args = ap.parse_args()

    h = Path(args.html).read_text(encoding="utf-8", errors="ignore")
    m = re.search(r'id="js_content".*?(?=<script)', h, re.S)
    body = m.group(0) if m else h
    urls = [htmllib.unescape(u) for u in re.findall(r'data-src="([^"]+)"', body)]
    urls = list(dict.fromkeys(u for u in urls if u.startswith("http") and "mmbiz" in u))
    print(f"共 {len(urls)} 张")

    lo, hi = 1, len(urls)
    if args.range:
        a, b = args.range.split("-")
        lo, hi = int(a), int(b)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    ok = 0
    for i, u in enumerate(urls, 1):
        if not (lo <= i <= hi):
            continue
        if args.orig:
            u = re.sub(r"/(640|300|750)(\?|$)", r"/0\2", u)
        req = urllib.request.Request(u, headers={"User-Agent": UA, "Referer": "https://mp.weixin.qq.com/"})
        try:
            data = urllib.request.urlopen(req, timeout=40).read()
        except Exception as e:  # noqa: BLE001
            print(f"  [{i}] FAIL {e}")
            continue
        ext = ".png" if "png" in u else ".jpg"
        p = out / f"{args.tag}_{i:02d}{ext}"
        p.write_bytes(data)
        ok += 1
        print(f"  [{i}] {p.name} {len(data)//1024}KB")
    print(f"下载 {ok} 张 -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
