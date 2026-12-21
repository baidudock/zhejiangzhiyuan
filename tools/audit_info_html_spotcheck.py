#!/usr/bin/env python3
"""只读抽查：P3/P3b 自包含 HTML 的嵌入数据与索引一致性。不写任何文件、不连业务库。"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def extract(path: str, sid: str):
    h = (ROOT / path).read_text(encoding="utf-8")
    m = re.search(r'<script id="' + sid + r'" type="application/json">(.*?)</script>', h, re.S)
    assert m, f"no embedded json in {path}"
    raw = m.group(1).replace("<\\/", "</")
    return h, json.loads(raw)


def main() -> int:
    # ---------- P3 ----------
    h3, d3 = extract("webapp/static/info_center.html", "info-center-data")
    print("=== P3 info_center.html ===")
    print("html_bytes", len(h3.encode("utf-8")),
          "placeholder_remains", "__INFO_CENTER_DATA__" in h3)
    print("topics", len(d3["topics"]), "generated_at", d3.get("generated_at"))
    tot = 0
    for t in d3["topics"]:
        cnt = {k: len(v["items"]) for k, v in t["tiers"].items()}
        tot += sum(cnt.values())
        print("  ", t["code"], cnt, "totals",
              {k: v["total"] for k, v in t["tiers"].items()})
        for x in t["tiers"]["B"]["items"]:
            assert x["reference_only"] is True and x["non_authoritative"] is True
        for x in t["tiers"]["C"]["items"]:
            assert x["value"] is None and x.get("unknown_reason")
    print("embedded_items", tot)
    assert len(d3["topics"]) == 5
    assert tot == 72, tot

    # ---------- P3b ----------
    h4, d4 = extract("webapp/static/info_channels.html", "info-channels-data")
    print("=== P3b info_channels.html ===")
    print("html_bytes", len(h4.encode("utf-8")),
          "placeholder_remains", "__INFO_CHANNELS_DATA__" in h4)
    print("channels", len(d4["channels"]), "blocks", len(d4["blocks"]),
          "total", d4["total"])
    tot4 = 0
    all_items = []
    for code, b in d4["blocks"].items():
        tot4 += len(b["items"])
        all_items.extend(b["items"])
        print("  ", code, "items", len(b["items"]), "total", b["total"])
        for x in b["items"]:
            if x.get("tier") == "B":
                assert x["reference_only"] is True and x["non_authoritative"] is True
    print("embedded_items", tot4)
    assert len(d4["channels"]) == 8
    assert tot4 == 90, tot4
    # 同一 note 不得既作缺口原因又作普通说明重复渲染（模板守卫）。
    tmpl4 = (ROOT / "webapp/static/info_channels.template.html").read_text(encoding="utf-8")
    assert "it.note !== it.unknown_reason" in tmpl4, "模板缺少重复 note 去重守卫"
    dup = [x for x in all_items if x.get("note") and x.get("note") == x.get("unknown_reason")]
    print("P3b note==unknown_reason 条目:", len(dup), "(由模板去重，不再重复渲染)")

    # ---------- cross-check indexes ----------
    p1 = json.loads((ROOT / "data/registry/info_cluster_index.json").read_text(encoding="utf-8"))
    p2 = json.loads((ROOT / "data/research/b_layer_index.json").read_text(encoding="utf-8"))
    c1 = Counter((e.get("topic"), e.get("source_tier")) for e in p1["entries"])
    c2 = Counter(e.get("topic") for e in p2["entries"])
    print("=== cross-check ===")
    print("P1 entries", len(p1["entries"]), "P2 entries", len(p2["entries"]))
    for t in d3["topics"]:
        code = t["code"]
        print("  ", code, "A idx", c1[(code, "A")], "page", t["tiers"]["A"]["total"],
              "| B idx", c2[code], "page", t["tiers"]["B"]["total"],
              "| C idx", c1[(code, "C")], "page", t["tiers"]["C"]["total"])
        assert t["tiers"]["A"]["total"] == c1[(code, "A")]
        assert t["tiers"]["B"]["total"] == c2[code]
        assert t["tiers"]["C"]["total"] == c1[(code, "C")]
    # P3b total should equal P1 (minus B) + P2
    p1_no_b = sum(1 for e in p1["entries"] if e.get("source_tier") != "B")
    print("P3b total check:", d4["total"]["all"], "==", p1_no_b + len(p2["entries"]))
    assert d4["total"]["all"] == p1_no_b + len(p2["entries"])
    print("ALL P3/P3b CONSISTENCY CHECKS PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
