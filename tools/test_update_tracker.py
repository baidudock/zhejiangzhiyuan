#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""更新追踪页（/updates）只读回归：方案 A 边界、台账接口、筛选分页与 AI 辅助查询。

守的是并行会话 2026-12-28 新增的「更新追踪」线：
  · `tools/official_update_monitor.py` 只做 发现→入队→过闸→干跑→待拍板清单（db_writes 恒为 0）；
  · `webapp/update_tracker.py` 只读三份落盘台账（runs / pending / notices），不联网、不写业务库；
  · `/updates` 页 + `/api/updates/{summary,entries,ask}` 可在界面查询，AI 辅助查询与人工筛选并列并标明能力边界。
"""
from __future__ import annotations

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

# 1. 页面
r = client.get("/updates")
ok(r.status_code == 200, "GET /updates 返回 200")
html = r.text
for label in ("更新追踪", "方案 A", "待拍板", "公告", "AI"):
    ok(label in html, f"/updates 页面含：{label}")
ok("绝不自动写业务库" in html, "/updates 页面明写方案 A「绝不自动写业务库」")
ok("AI 辅助查询" in html and "人工筛选" in html, "/updates 页面人工筛选与 AI 辅助查询并列可切换")

# 2. 汇总接口
s = client.get("/api/updates/summary")
ok(s.status_code == 200, "GET /api/updates/summary 返回 200")
sj = s.json()
ok("绝不自动写业务库" in (sj.get("policy") or ""), "summary.policy 明写方案 A「绝不自动写业务库」")
ok("不替代按条件查真实数据" in (sj.get("ai_boundary") or ""),
   "summary.ai_boundary 标明不替代按条件查真实数据")
ok(sj.get("db_unchanged_all_runs") is True, "summary.db_unchanged_all_runs=True（历次巡检未写库）")
ok(sj.get("pending") == (sj.get("pending_insert", 0) + sj.get("pending_rejected", 0)),
   "待拍板 = 可新增 + 闸门拒收 分桶守恒")
ok(sj.get("notice_total") == (sj.get("notice_announcements", 0) + sj.get("notice_qa", 0)),
   "公告台账 = 年度公告 + 政策问答 分桶守恒")

# 3. 台账列表与筛选/分页
e_all = client.get("/api/updates/entries?limit=5")
ok(e_all.status_code == 200, "GET /api/updates/entries 返回 200")
ej = e_all.json()
ok(ej.get("total") == (sj.get("pending", 0) + sj.get("notice_total", 0) + sj.get("runs", 0)),
   f"entries 全量 = 待拍板 {sj.get('pending')} + 公告 {sj.get('notice_total')} + 巡检记录 {sj.get('runs')}")
rows = ej.get("rows") or []
ok(bool(rows) and all("line" in x and "state" in x for x in rows), "entries 行含 line/state 字段")
for line, expect in (("report", sj.get("pending", 0)), ("notice", sj.get("notice_total", 0)),
                     ("run", sj.get("runs", 0))):
    jl = client.get(f"/api/updates/entries?line={line}&limit=1").json()
    ok(jl.get("total") == expect, f"line={line} 过滤总数 {jl.get('total')} == {expect}")
ok(len(rows) <= 5, "limit 参数生效（单页 ≤5）")
if len(rows) >= 2:
    p1 = client.get("/api/updates/entries?limit=1&offset=0").json().get("rows") or []
    p2 = client.get("/api/updates/entries?limit=1&offset=1").json().get("rows") or []
    ok(bool(p1) and bool(p2) and p1[0] != p2[0], "offset 分页翻页结果不同")
if rows:
    token = (rows[0].get("school") or rows[0].get("title") or "")[:4]
    if token:
        jq = client.get("/api/updates/entries", params={"q": token, "limit": 20}).json()
        ok(0 < jq.get("total", 0) <= ej.get("total", 0), f"关键字 q={token!r} 命中 {jq.get('total')} 条且不扩大总数")

# 4. AI 辅助查询（确定性检索 + 能力边界）
a = client.post("/api/updates/ask", json={"question": "2025 就业 待拍板", "limit": 5})
ok(a.status_code == 200, "POST /api/updates/ask 返回 200")
aj = a.json()
ok(isinstance(aj.get("answer"), str) and bool(aj.get("answer")), "ask 返回非空解释")
ok("不联网抓站" in (aj.get("ai_boundary") or "") and "不自动写库" in (aj.get("ai_boundary") or ""),
   "ask 返回 ai_boundary（不联网抓站、不自动写库）")
ok(isinstance(aj.get("rows"), list) and len(aj.get("rows") or []) <= 5, "ask 行数不超过 limit")
if rows:
    token = (rows[0].get("school") or rows[0].get("title") or "")[:4]
    if token:
        a2 = client.post("/api/updates/ask", json={"question": token, "limit": 3}).json()
        ok(a2.get("count", 0) >= 1, f"ask 按台账条目关键字 {token!r} 可检索到（count={a2.get('count')}）")

# 5. 页面/接口只读：AI 边界字段不含「自动写库」承诺以外的写操作入口
ok(client.post("/api/updates/ask", json={"question": "x"}).status_code in (200, 422),
   "ask 短输入不会 500（校验或空检索兜底）")

print(f"\nPASS {PASS} / FAIL {FAIL}")
sys.exit(0 if FAIL == 0 else 1)
