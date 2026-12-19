#!/usr/bin/env python3
"""构建分渠道信息聚类看板（自包含 HTML）。

数据来自 webapp/info_channels.snapshot()：按采集渠道重新组织 P1 权威/未知索引
与 P2 独立参考层索引；只读，不写业务库。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))

import info_channels  # noqa: E402

TEMPLATE = ROOT / "webapp" / "static" / "info_channels.template.html"
OUT = ROOT / "webapp" / "static" / "info_channels.html"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=10, help="每个渠道嵌入的代表性条目数")
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args()

    snap = info_channels.snapshot(limit=args.limit)
    payload = json.dumps(snap, ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("</", "<\\/")
    html = TEMPLATE.read_text(encoding="utf-8")
    if "__INFO_CHANNELS_DATA__" not in html:
        print("模板缺少数据占位符")
        return 1
    rendered = html.replace("__INFO_CHANNELS_DATA__", payload)
    if args.check_only:
        print(json.dumps({"check_only": True,
                          "html_bytes": len(rendered.encode("utf-8"))},
                         ensure_ascii=False))
        return 0
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(rendered, encoding="utf-8")
    print(json.dumps({
        "out": str(args.out.relative_to(ROOT)),
        "channels": len(snap["channels"]),
        "embedded_items": sum(len(b["items"]) for b in snap["blocks"].values()),
        "total_entries": snap["total"]["all"],
        "html_bytes": len(rendered.encode("utf-8")),
        "generated_at": snap.get("generated_at"),
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
