"""抓取微信文章并列出图文顺序（G-20 辅助）。

用法：
    python tools/wx_outline.py <url> [--tag 名称] [--img-range 4-32]
"""
from __future__ import annotations

import argparse
import html as H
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
    ap.add_argument("url")
    ap.add_argument("--tag", default="wxout")
    ap.add_argument("--max-text", type=int, default=160)
    args = ap.parse_args()

    req = urllib.request.Request(args.url, headers={
        "User-Agent": UA,
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": "https://mp.weixin.qq.com/",
    })
    h = urllib.request.urlopen(req, timeout=45).read().decode("utf-8", "ignore")
    if "js_content" not in h:
        print(f"FAIL 风控（{len(h)} 字节）", file=sys.stderr)
        return 2
    out = ROOT / "data" / "police" / "web"
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{args.tag}.html").write_text(h, encoding="utf-8")

    m = re.search(r'id="js_content".*?(?=<script)', h, re.S)
    body = m.group(0)
    parts = re.split(r'(<img[^>]*>)', body)
    i = 0
    for p in parts:
        if p.startswith("<img"):
            s = re.search(r'data-src="([^"]+)"', p)
            i += 1
            print(f"[IMG {i}] {(s.group(1) if s else '')[:70]}")
        else:
            t = re.sub(r"<[^>]+>", " ", p)
            t = H.unescape(t)
            t = re.sub(r"\s+", " ", t).strip()
            if t:
                print("  TXT:", t[: args.max_text])
    print(f"# 共 {i} 张图，已存 data/police/web/{args.tag}.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
