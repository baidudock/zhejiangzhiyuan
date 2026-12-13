#!/usr/bin/env python3
"""门类聚合 API 路由 + 前端入口的回归测试。"""
from __future__ import annotations

import pathlib
import sys

from fastapi import HTTPException

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))
import main  # noqa: E402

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
    r = main.analysis_group(dim="category", year=2025, baseline_year=2024,
                            batch="一段", level=None, min_samples=20, limit=100)
    ok(r["dim"] == "category" and r["groups"], "路由返回门类聚合结果")
    ok(r["denominator"]["classified_lineage"] > 0, "路由结果带分母")

    mc = main.analysis_group(dim="major_class", year=2025, baseline_year=2024,
                             batch="一段", level=None, min_samples=30, limit=50)
    ok(mc["dim"] == "major_class" and len(mc["groups"]) <= 50,
       "专业类维度与 limit 生效")

    base = {"dim": "category", "year": 2025, "baseline_year": 2024,
            "batch": "一段", "level": None, "min_samples": 20, "limit": 100}
    for patch, label in [({"dim": "school"}, "非法维度"),
                         ({"year": 2025, "baseline_year": 2025}, "同年比较")]:
        args = dict(base)
        args.update(patch)
        try:
            main.analysis_group(**args)
        except HTTPException as exc:
            ok(exc.status_code == 400, f"{label} 返回 400")
        else:
            ok(False, f"{label} 未返回 400")

    html = INDEX.read_text(encoding="utf-8")
    for token in ('id="gr-dim"', 'id="gr-year"', 'id="gr-base"', 'id="gr-batch"',
                  'id="gr-min"', 'id="gr-run"', 'id="gr-result"',
                  "/api/analysis/group?", "门类 / 专业类走势"):
        ok(token in html, f"前端包含 {token}")
    ok("计入任何分组" in html, "前端明确说明目录外名称不计入分组")
    ok("只在同一批次内" in html, "前端明确批次隔离口径")


if __name__ == "__main__":
    main_test()
    print(f"{'FAIL' if FAIL else 'PASS'} analysis_group_api：{PASS} PASS / {FAIL} FAIL")
    raise SystemExit(1 if FAIL else 0)
