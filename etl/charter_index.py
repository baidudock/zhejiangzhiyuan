"""G-11 第一步：抓取大学生必备网的全国招生章程索引。

输出 data/charter/charter_index.json：
  [{school_name, year, url, dxsbb_id, listed_date}]

只抓索引，不抓正文。可重复运行，按 dxsbb_id 去重。
礼貌抓取：0.2s 间隔 + 失败重试。
"""
from __future__ import annotations

import argparse
import json
import re
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "charter" / "charter_index.json"
BASE = "https://www.dxsbb.com/news/list_456{p}.html"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"

ITEM_RE = re.compile(
    r"<li><a href='(/news/(\d+)\.html)'[^>]*>.*?<h3>(.*?)</h3>.*?<p class='time'>(.*?)</p>",
    re.S,
)


def fetch(url: str, attempts: int = 3) -> str:
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            return urllib.request.urlopen(req, timeout=30).read().decode("utf-8", "ignore")
        except Exception:
            if i == attempts - 1:
                raise
            time.sleep(1.0 * (i + 1))


def parse_year(s: str) -> int | None:
    m = re.search(r"(20\d{2})", s)
    return int(m.group(1)) if m else None


# 标题里的年份前缀有两种写法：「2025年X大学」与「2025X大学」。
# 早期版本只剥 `^\d{4}年`，导致后者（如「2025长沙科技学院」）带着年份进索引，
# 后续与主数据匹配必然失败 —— 章程抓到了、条款也抽了，却关联不上任何院校，
# 条款等于白抽（踩坑 #60）。
#
# 剥年份后必须回到**主数据里的真实校名**，否则「2025年」这个前缀会污染
# school_name 字段，让索引丧失检索价值。
_YEAR_PREFIX_RE = re.compile(r"^\d{4}\s*年?\s*")
# 文书后缀：「招生章程」「招生简章」「招生章程（无军籍）」等。
_DOC_SUFFIX_RE = re.compile(r"(招生章程|招生简章|招生政策|招生说明)(（[^）]*）)?$")


def clean_title(title: str) -> str:
    """把索引标题还原成院校名。

    「2025年长沙科技学院招生章程」→「长沙科技学院」
    「国防科技大学招生章程（无军籍）」→「国防科技大学」
    """
    s = re.sub(r"\s+", "", title).strip()
    s = _YEAR_PREFIX_RE.sub("", s)
    s = _DOC_SUFFIX_RE.sub("", s)
    return s.strip()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=57)
    ap.add_argument("--delay", type=float, default=0.2)
    args = ap.parse_args()

    items: dict[int, dict] = {}
    for p in range(1, args.pages + 1):
        url = BASE.format(p="" if p == 1 else f"_{p}")
        h = fetch(url)
        got = ITEM_RE.findall(h)
        for href, ident, title, date in got:
            title = re.sub(r"\s+", "", title).strip()
            year = parse_year(title)
            name = clean_title(title)
            items[int(ident)] = {
                "school_name": name,
                "year": year,
                "url": "https://www.dxsbb.com" + href,
                "dxsbb_id": int(ident),
                "listed_date": date.strip(),
            }
        print(f"page {p:2d}: {len(got):2d} items, total {len(items)}", flush=True)
        time.sleep(args.delay)

    # 清洗自检：名称里不该再残留年份前缀或文书后缀（踩坑 #60 的回归防线）
    bad = [x for x in items.values() if _YEAR_PREFIX_RE.match(x["school_name"])
           or _DOC_SUFFIX_RE.search(x["school_name"])]
    if bad:
        print(f"!! 警告：{len(bad)} 条名称仍带年份前缀或文书后缀，示例：")
        for x in bad[:5]:
            print(f"     {x['dxsbb_id']}  {x['school_name']}")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    data = sorted(items.values(), key=lambda x: (x["year"] or 0, x["school_name"]))
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print("saved", OUT, len(data))


if __name__ == "__main__":
    main()
