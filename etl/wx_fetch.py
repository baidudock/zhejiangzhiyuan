"""微信文章抓取器（G-20 / G-15 共用）。

桌面 UA 会被微信风控打回 18KB 空壳（「环境异常」），移动 UA 可以拿到完整
3–4MB 页面。正文在 <div id="js_content">，图片在 data-src。

用法：
    python etl/wx_fetch.py <url> [--out 目录] [--text]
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


def fetch(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept": "text/html,application/xhtml+xml",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def body(html: str) -> str:
    m = re.search(r'id="js_content"[^>]*>(.*?)<div\s+class="rich_media_tool"', html, re.S)
    if not m:
        m = re.search(r'id="js_content"[^>]*>(.*?)</div>\s*</div>\s*</div>', html, re.S)
    return m.group(1) if m else ""


def to_text(fragment: str) -> str:
    t = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", fragment, flags=re.S)
    # 表格行结束补换行，单元格用 | 分隔，保留表结构
    t = re.sub(r"</t[dh]>\s*", " | ", t, flags=re.I)
    t = re.sub(r"</tr>\s*", "\n", t, flags=re.I)
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.I)
    t = re.sub(r"</p>|</section>|</div>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", "", t)
    t = htmllib.unescape(t)
    t = re.sub(r"[ \t\u00a0\u3000]+", " ", t)
    t = re.sub(r"\n{2,}", "\n", t)
    return t.strip()


def images(html: str) -> list[str]:
    out = []
    for u in re.findall(r'data-src="([^"]+)"', html):
        if u.startswith("http") and "mmbiz" in u:
            out.append(htmllib.unescape(u))
    return list(dict.fromkeys(out))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--out", default=str(ROOT / "data" / "police" / "web"))
    ap.add_argument("--tag", default="wx")
    ap.add_argument("--text", action="store_true")
    ap.add_argument("--grep", default=None, help="只打印含该关键词的行")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    html = fetch(args.url)
    if "环境异常" in html and "js_content" not in html:
        print(f"FAIL 风控拦截（{len(html)} 字节）", file=sys.stderr)
        return 2
    (out / f"{args.tag}.html").write_text(html, encoding="utf-8")
    text = to_text(body(html))
    (out / f"{args.tag}.txt").write_text(text, encoding="utf-8")
    imgs = images(html)
    print(f"OK {args.tag}: html {len(html):,} 字节，正文 {len(text):,} 字，图片 {len(imgs)} 张")
    if args.grep:
        for line in text.splitlines():
            if args.grep in line:
                print("  >", line.strip()[:200])
    elif args.text:
        print(text)
    for i, u in enumerate(imgs[:8], 1):
        print(f"  img{i}: {u}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
