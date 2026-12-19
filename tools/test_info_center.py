#!/usr/bin/env python3
"""P3 自检：信息中心页三层隔离、五主题覆盖与自包含原型。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))
sys.path.insert(0, str(ROOT / "tools"))

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("  FAIL", name)


client = TestClient(main.app)

r = client.get("/info")
ok(r.status_code == 200, "GET /info 返回 200")
html = r.text
ok("信息中心" in html, "页面标题含信息中心")
ok("__INFO_CENTER_DATA__" not in html, "数据占位符已被替换")
ok("录取概率" not in html and "把握度" not in html, "页面不出现禁用概率话术")
for label in ("院校认知", "专业热度", "就业与薪资", "适配与门槛", "其它高考信息"):
    ok(label in html, f"页面含主题：{label}")
for label in ("权威层", "参考层", "未知层"):
    ok(label in html, f"页面含层次栏：{label}")
ok("不可与权威值比较" in html, "B 层明写不可与权威值比较")
ok("我们不知道" in html, "C 层明写我们不知道")

r = client.get("/api/info/topics")
ok(r.status_code == 200, "GET /api/info/topics 返回 200")
doc = r.json()
ok(len(doc["topics"]) == 5, "五个主题齐全")
ok(all(set(t["counts"]) == {"A", "B", "C"} for t in doc["topics"]),
   "每主题都有 A/B/C 计数")
ok(sum(t["counts"]["A"] for t in doc["topics"]) > 30000, "A 层计数来自 P1 大索引")
ok(sum(t["counts"]["B"] for t in doc["topics"]) > 4000, "B 层计数来自 P2 独立索引")
ok(sum(t["counts"]["C"] for t in doc["topics"]) > 0, "C 层缺口非空")

for tier in ("A", "B", "C"):
    r = client.get("/api/info/entries", params={"topic": "school", "tier": tier, "limit": 10})
    ok(r.status_code == 200, f"school/{tier} 列表返回 200")
    if r.status_code != 200:
        continue
    block = r.json()
    ok(block["tier"] == tier and block["topic"] == "school", f"school/{tier} 元数据正确")
    ok(len(block["items"]) <= 10, f"school/{tier} 遵守 limit")
    ok(all(x.get("source_type") for x in block["items"]), f"school/{tier} 每条有来源性质")
    ok(all(x.get("sample_note") for x in block["items"]), f"school/{tier} 每条有样本量说明")
    ok(all(x.get("verified_at") or tier == "C" for x in block["items"]),
       f"school/{tier} 每条有核验/接入时间")

r = client.get("/api/info/entries", params={"topic": "school", "tier": "B", "limit": 20})
b_items = r.json()["items"]
ok(bool(b_items), "B 层有条目")
ok(all(x["reference_only"] is True for x in b_items), "B 层全部 reference_only=true")
ok(all(x["non_authoritative"] is True for x in b_items), "B 层全部 non_authoritative=true")
ok(all(x["comparable_to_authoritative"] is False for x in b_items),
   "B 层全部不可与权威值比较")
ok(all(x["engine_eligible"] is False for x in b_items), "B 层全部不进引擎")
trend = [x for x in b_items if x.get("display_policy") == "trend_only_no_cross_school"]
ok(bool(trend), "存在同校趋势型 D 级榜单条目")
ok(all(x.get("value") is None for x in trend), "趋势型榜单不暴露绝对数值")

r = client.get("/api/info/entries", params={"topic": "school", "tier": "C", "limit": 10})
c_items = r.json()["items"]
ok(bool(c_items), "C 层有条目")
ok(all(bool(x.get("unknown_reason")) for x in c_items), "C 层每条有缺口原因")
ok(all(x.get("value") is None for x in c_items), "C 层不展示数值")

ok(client.get("/api/info/entries", params={"topic": "bad", "tier": "A"}).status_code == 400,
   "非法 topic 返回 400")
ok(client.get("/api/info/entries", params={"topic": "school", "tier": "Z"}).status_code == 400,
   "非法 tier 返回 400")

src = (ROOT / "webapp" / "info_center.py").read_text(encoding="utf-8")
ok("sqlite3.connect" not in src, "信息中心数据层不连业务库")
ok("write_text" not in src and "INSERT INTO" not in src, "信息中心数据层只读")
tmpl = (ROOT / "webapp" / "static" / "info_center.template.html").read_text(encoding="utf-8")
ok("__INFO_CENTER_DATA__" in tmpl, "模板保留数据占位符")
ok("<script src=" not in tmpl, "原型无外部脚本依赖")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
