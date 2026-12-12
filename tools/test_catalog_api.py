#!/usr/bin/env python3
"""Regression tests for the official-catalog search API and frontend tab."""
from __future__ import annotations

import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))
import catalog  # noqa: E402
import main  # noqa: E402

SIDECAR = ROOT / "data" / "registry" / "major_catalog_2026_import.json"
INDEX = ROOT / "webapp" / "static" / "index.html"

PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label}")


def main_test() -> None:
    empty = catalog.search("")
    ok(empty["total"] == 0 and "hint" in empty, "空关键词返回提示而不是全表")
    ok(empty["catalog_total"] == 883, "目录总数 883")

    by_name = catalog.search("资源环境审计")
    ok(by_name["total"] == 1, "按专业名精确命中")
    ok(by_name["results"][0]["code"] == "020111T", "返回官方代码")
    ok(by_name["results"][0]["program_count"] == 0, "目录新增专业尚未挂接招生单元")

    by_code = catalog.search("020111T")
    ok(by_code["total"] == 1 and by_code["results"][0]["name"] == "资源环境审计",
       "按专业代码命中")

    by_class = catalog.search("外国语言文学类")
    ok(by_class["total"] > 20, "按专业类批量命中")

    by_cat = catalog.search("经济学", 100)
    ok(
        by_cat["total"] > 0
        and all(
            "经济学" in " ".join(
                str(r.get(k) or "") for k in ("name", "category", "major_class")
            )
            for r in by_cat["results"]
        ),
        "按门类/名称混合命中且每条确有关键词",
    )

    route = main.catalog_search("资源环境审计", 10)
    ok(route["total"] == 1, "FastAPI 路由返回检索结果")
    ok(route["source"].startswith("https://xz.chsi.com.cn/"), "结果带 A 级来源链接")

    html = INDEX.read_text(encoding="utf-8")
    ok('data-view="catalog"' in html, "前端新增「专业目录」标签")
    ok('id="view-catalog"' in html, "前端新增目录视图")
    ok("runCatalogSearch" in html, "前端绑定检索函数")
    ok("/api/catalog/search" in html, "前端调用新 API")
    ok(html.count("录取概率") == 1, "措辞约束：全文仅 1 处否定句")

    rows = json.loads(SIDECAR.read_text(encoding="utf-8"))["rows"]
    ok(len(rows) == 883, "口径注册表仍为 883 条")

    print(f"\ncatalog_api: PASS {PASS} FAIL {FAIL}")
    if FAIL:
        raise SystemExit(1)


if __name__ == "__main__":
    main_test()
