"""实测核对并生成「校方普通高校招生章程原文页」台账（只读采集，不动活库）。

运行：/c/Python314/python.exe tools/collect_school_charter_originals.py [--apply]

口径（与家长问答出处三分类一致）：
  - 只收校方 `.edu.cn` 域下的具体文章页，且标题含「学校名 + 年份 + 普通高校招生章程」；
  - 排除「三位一体 / 综合评价 / 高职提前」等非普通类章程；
  - 逐页抓取正文，必须同时含「学费 / 体检 / 录取」三要素，防止标题对正文错；
  - 只登记实测核对通过的 URL，不猜 URL、不拿 dxsbb 等第三方站顶替。
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sqlite3
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))
import parent_cite as C  # noqa: E402

OUT = ROOT / "data" / "registry" / "school_charter_originals.json"
UA = {"User-Agent": "Mozilla/5.0 (compatible; charter-audit/1.0)"}

# 栏目/首页均由人工实测确认；从页面正文的实际锚文本提取原文链接，不构造 URL。
SITES = [
    ("S4133010345", "浙江师范大学", "https://zs.zjnu.edu.cn/6885/list.htm"),
    ("S4133011482", "浙江财经大学", "https://zs.zufe.edu.cn/zsxx/zszc.htm"),
    ("S4133011646", "宁波大学", "http://zsb.nbu.edu.cn/"),
    ("S4133010343", "温州医科大学", "http://zhaosheng.wmu.edu.cn/zszc.htm"),
    ("S4133010338", "浙江理工大学", "http://zs.zstu.edu.cn/"),
    ("S4133010341", "浙江农林大学", "http://zs.zafu.edu.cn/"),
    ("S4133013637", "温州商学院", "https://zsw.wzbc.edu.cn/Col/Col388/Index.aspx"),
    ("S4133012792", "浙江越秀外国语学院", "https://zs.zyufl.edu.cn/1253/list.htm"),
    ("S4133013022", "浙大宁波理工学院", "https://zsw.nbt.edu.cn/bkzn/zszc2.htm"),
    ("S4133010340", "浙江海洋大学", "http://zs.zjou.edu.cn/"),
    ("S4133010352", "丽水学院", "https://zsw.lsu.edu.cn/"),
    ("S4133010354", "嘉兴大学", "http://zsb.zjxu.edu.cn/"),
    ("S4133010344", "浙江中医药大学", "https://zsb.zcmu.edu.cn/"),
]

# school_id 与校名由 _verify_school_ids() 对照活库 core_school 校验，防止 ID 漂移。
_EXCLUDE = ("三位一体", "综合评价", "提前招生", "高职提前", "单独考试",
            "艺术类", "退役大学生士兵", "专升本")
_BODY_KEYWORDS = ("学费", "体检", "录取")


def _fetch(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def _now() -> str:
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def _verify_school_ids() -> None:
    con = sqlite3.connect(f"file:{ROOT / 'data' / 'gaokao.db'}?mode=ro", uri=True)
    try:
        for sid, name, _page in SITES:
            row = con.execute("SELECT name FROM core_school WHERE school_id=?", (sid,)).fetchone()
            if not row or row[0] != name:
                raise RuntimeError(f"school_id/name mismatch: {sid} {name} -> {row}")
    finally:
        con.close()


def collect() -> list[dict]:
    _verify_school_ids()
    found: dict[tuple[str, int], dict] = {}
    for sid, name, page in SITES:
        try:
            body = _fetch(page)
        except Exception as exc:  # noqa: BLE001
            print(f"SKIP {name} 栏目不可达：{type(exc).__name__} {exc}")
            continue
        for href, raw_text in re.findall(r"<a[^>]+href=['\"]([^'\"]+)['\"][^>]*>(.*?)</a>",
                                         body, re.S):
            text = _clean(raw_text)
            m = re.search(r"(20\d{2})", text)
            if not m:
                continue
            year = int(m.group(1))
            if not (2021 <= year <= 2026):
                continue
            if name not in text or "招生章程" not in text:
                continue
            if any(k in text for k in _EXCLUDE):
                continue
            url = urljoin(page, href).strip()
            if not (url.startswith("http") and C.is_official_url(url)
                    and C.looks_like_article(url) and not C.is_third_party_url(url)):
                continue
            try:
                article = _fetch(url)
            except Exception as exc:  # noqa: BLE001
                print(f"SKIP {name} {year} 正文不可达：{type(exc).__name__}")
                continue
            plain = _clean(article)
            if not all(k in plain for k in _BODY_KEYWORDS):
                print(f"SKIP {name} {year} 正文缺少章程要素：{url}")
                continue
            title = f"{name}{year}年{'普通高校' if '普通高校' in text else ''}招生章程"
            found[(sid, year)] = {
                "school_id": sid, "school_name": name, "year": year,
                "url": url, "title": title,
                "source_title": text[:120], "verified_at": _now(),
            }
            print(f"OK   {name} {year} {url}")
    return [found[k] for k in sorted(found, key=lambda x: (x[0], x[1]))]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write charter originals ledger")
    args = ap.parse_args()
    records = collect()
    doc = {
        "version": 1,
        "updated_at": _now(),
        "basis": "tools/collect_school_charter_originals.py 实测核对校方本科招生网普通高校招生章程正文",
        "note": "仅收录校方 .edu.cn 具体文章页且正文含学费/体检/录取三要素；未收录院校按官网入口如实标注，不用第三方站顶替。",
        "records": records,
    }
    print(f"TOTAL {len(records)} 条经核对原文页")
    if args.apply:
        OUT.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {OUT}")
    else:
        print("dry-run; pass --apply to write")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
