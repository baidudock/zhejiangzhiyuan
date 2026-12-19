#!/usr/bin/env python3
"""P3：把信息中心原型模板与精简快照合成自包含 HTML。

数据来自 info_center.snapshot()：A/C 取 P1 契约索引，B 取 P2 独立参考层；
只嵌每个主题每层前 N 条，原型可脱离后端直接打开。不写业务库。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))

import info_center  # noqa: E402

TEMPLATE = ROOT / "webapp" / "static" / "info_center.template.html"
OUT = ROOT / "webapp" / "static" / "info_center.html"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=8)
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args()

    snap = info_center.snapshot(limit=args.limit)
    payload = json.dumps(snap, ensure_ascii=False, separators=(",", ":"))
    # 防止文档字符串提前闭合 script 标签。
    payload = payload.replace("</", "<\\/")
    html = TEMPLATE.read_text(encoding="utf-8")
    if "__INFO_CENTER_DATA__" not in html:
        print("模板缺少数据占位符")
        return 1
    rendered = html.replace("__INFO_CENTER_DATA__", payload)
    total = sum(len(t["tiers"][tier]["items"])
                for t in snap["topics"] for tier in ("A", "B", "C"))
    print(json.dumps({
        "topics": len(snap["topics"]),
        "embedded_items": total,
        "html_bytes": len(rendered.encode("utf-8")),
        "generated_at": snap.get("generated_at"),
    }, ensure_ascii=False))
    if not args.check_only:
        args.out.write_text(rendered, encoding="utf-8")
        print(f"信息中心原型写入 {args.out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
