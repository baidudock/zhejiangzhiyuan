"""G-19 就业质量报告索引器：从华禹教育网转载索引中发现浙江高校报告。

华禹本身不是权威源，但大量条目直接链接到学校官方 PDF / 就业网页面。
本脚本只建索引，不下载正文；后续 employment_report_import.py 负责下载与抽取。

用法：
    python etl/employment_index.py --pages 80
    python etl/employment_index.py --pages 80 --delay 0.1

输出：data/employment/employment_report_index.json
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
OUT = ROOT / "data" / "employment" / "employment_report_index.json"
BASE0 = "http://www.huaue.com/jyzl.htm"
BASE = "http://www.huaue.com/jyzl.asp?mmm={p}"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"

ITEM_RE = re.compile(r'<a href="([^"]+)" title="([^"]+)"')
DATE_RE = re.compile(r"（(\d{4}-\d{2}-\d{2})")


def zhejiang_names(con: sqlite3.Connection) -> list[str]:
    names = [r[0] for r in con.execute(
        "SELECT name FROM core_school WHERE school_id LIKE 'S4133%'")]
    rp = ROOT / "data" / "school_renames.json"
    if rp.exists():
        data = json.loads(rp.read_text(encoding="utf-8"))
        # 只纳入至少一端是浙江院校的更名对，rejected 里混有大量外省校名。
        for group in ("accepted", "stray"):
            for rec in data.get(group, []):
                if not (str(rec.get("old_id", "")).startswith("S4133")
                        or str(rec.get("new_id", "")).startswith("S4133")):
                    continue
                for key in ("old_name", "new_name"):
                    if rec.get(key):
                        names.append(rec[key])
    # 长名优先，避免「浙江大学」先命中「浙江大学城市学院」
    return sorted({n for n in names if len(n) >= 3}, key=len, reverse=True)


def fetch(url: str, attempts: int = 3) -> str:
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            return urllib.request.urlopen(req, timeout=25).read().decode("gbk", "ignore")
        except Exception:
            if i == attempts - 1:
                raise
            time.sleep(1.0 * (i + 1))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=80)
    ap.add_argument("--delay", type=float, default=0.08)
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    names = zhejiang_names(con)
    con.close()

    found: dict[str, dict] = {}
    for p in range(args.pages):
        url = BASE0 if p == 0 else BASE.format(p=p)
        try:
            html = fetch(url)
        except Exception as exc:
            print(f"page {p:3d} ERROR {exc}", flush=True)
            continue
        items = ITEM_RE.findall(html)
        hit = 0
        for href, title in items:
            if "就业质量" not in title and "毕业生去向" not in title:
                continue
            school = next((n for n in names if n in title), None)
            if not school:
                continue
            m = DATE_RE.search(html[max(0, html.find(href) - 100):html.find(href) + 500])
            found[href] = {
                "school": school,
                "title": title,
                "url": href,
                "date": m.group(1) if m else None,
                "index_source": "huaue",
            }
            hit += 1
        if p % 10 == 0 or hit:
            print(f"page {p:3d}: items={len(items):3d} zj_hits={hit:2d} total={len(found)}", flush=True)
        time.sleep(args.delay)

    OUT.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(found.values(), key=lambda r: (r["school"], r["date"] or "", r["title"]))
    OUT.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    from collections import Counter

    print("saved", OUT, len(rows))
    print(Counter(r["school"] for r in rows).most_common())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
