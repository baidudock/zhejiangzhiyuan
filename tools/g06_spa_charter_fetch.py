"""G-06 Vue SPA 章程页：用真实浏览器执行 JS，把接口返回的正文写进缓存。

为什么需要它：
  宁波工程学院 2025 章程页是 Vue SPA（`/information/detail?formDataId=...`），
  HTTP 客户端只能拿到空壳 HTML，章程正文在 `form/formData/query` 接口返回的
  `data.zxxq` 字段里（标准 HTML 表格，含官方总量与计划表）。
  抓到后写入 g06_plan_collect.CACHE 对应文件，后续 `--year` 通道即可用
  `parse_plan` 正常解析，无需在通用采集器里写死任何校方接口。

铁律：
  1. 只取校方自有域名（zs.nbut.edu.cn）的接口响应，不碰第三方转载；
  2. 按 formDataId 精确匹配，避免把导航/友情链接内容误当章程；
  3. 抓到的正文必须能被 g06_plan_collect.parse_plan 解出计划表且合计对上
     官方总量，否则拒绝写缓存（空结果绝不写）。

用法：
  python tools/g06_spa_charter_fetch.py            # 抓取并校验，写缓存
  python tools/g06_spa_charter_fetch.py --dry-run  # 只校验不写
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import g06_plan_collect as g  # noqa: E402

# 每条：year / charter_url / 目标 formDataId / 官方总量
TARGETS = [
    {
        "year": 2025,
        "school": "宁波工程学院",
        "url": ("https://zs.nbut.edu.cn/information/detail"
                "?formDataId=2503011420598042016"
                "&formId=2402211009526173688&lmid=2402211132123007029"),
        "form_data_id": "2503011420598042016",
        "total": 30,
    },
]


def fetch_rendered_bodies(url: str) -> list[tuple[str, str]]:
    """返回 [(formDataId, zxxq_html)]，按接口响应顺序。"""
    from playwright.sync_api import sync_playwright
    caps: list[tuple[str, str]] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            executable_path=r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        )
        page = browser.new_context().new_page()

        def on_response(resp):
            if "form/formData/query" not in resp.url:
                return
            try:
                data = resp.json().get("data") or {}
            except Exception:
                return
            fid = str(data.get("formDataId") or "")
            body = data.get("zxxq") or ""
            if fid and body:
                caps.append((fid, body))

        page.on("response", on_response)
        page.goto(url, wait_until="networkidle", timeout=45000)
        page.wait_for_timeout(2000)
        browser.close()
    return caps


def cache_path(url: str, year: int) -> Path:
    h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    return g.CACHE / f"{year}_{h}.html"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    ok = 0
    for t in TARGETS:
        caps = fetch_rendered_bodies(t["url"])
        body = next((b for fid, b in caps if fid == t["form_data_id"]), "")
        if not body:
            print(f"FAIL {t['school']} {t['year']}: 未捕获 formDataId="
                  f"{t['form_data_id']} 的正文（捕获 {[f for f, _ in caps]}）")
            continue
        items, header, status = g.parse_plan(body)
        total = sum(x["plan_count"] or 0 for x in items)
        plain = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body))
        declared = g.official_total(plain)
        checks = [
            (status == "ok" and bool(items), f"解析 {len(items)} 行 / {total} 人"),
            (declared == t["total"], f"官方总量 {declared} = {t['total']}"),
            (total == t["total"], f"合计 {total} = 官方 {t['total']}"),
        ]
        passed = all(c[0] for c in checks)
        print(f"{'OK' if passed else 'FAIL'} {t['school']} {t['year']}: "
              + "; ".join(c[1] for c in checks))
        if not passed:
            continue
        fp = cache_path(t["url"], t["year"])
        if not args.dry_run:
            fp.write_bytes(body.encode("utf-8"))
            print(f"  写入缓存 {fp} ({len(body)} 字符)")
        ok += 1
    print(f"STAT {ok}/{len(TARGETS)} {'DRY-RUN' if args.dry_run else 'APPLY'}")
    return 0 if ok == len(TARGETS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
