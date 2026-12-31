# -*- coding: utf-8 -*-
"""Playwright 端到端验收：/updates 更新追踪的人工筛选、翻页与 AI 辅助查询切换。

跑法：python tools/test_update_tracker_ui_playwright.py
默认连 http://127.0.0.1:8877（可用 UPDATES_UI_BASE 覆盖）；服务未起时返回 2 并打印
SKIP_ENV 便于门禁归为环境跳过。只读验收：不写库、不点任何写操作。
"""
from __future__ import annotations

import os
import sys

from playwright.sync_api import sync_playwright

BASE = os.environ.get("UPDATES_UI_BASE", "http://127.0.0.1:8877").rstrip("/")
PASS = 0
FAIL = 0


def ok(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {extra}")


def main() -> int:
    global PASS, FAIL
    try:
        import urllib.request
        urllib.request.urlopen(BASE + "/updates", timeout=2).close()
    except Exception as e:
        print(f"SKIP_ENV 依赖外部服务未启动（{BASE} 不可达：{e}）")
        return 2

    page_errors: list[str] = []
    console_errors: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)

        print("== 页面加载与能力边界 ==")
        resp = page.goto(BASE + "/updates", wait_until="networkidle", timeout=30000)
        ok(resp is not None and resp.status == 200, "/updates 返回 200")
        ok("更新追踪" in page.title(), "页面标题正确", page.title())
        stats = page.inner_text("#stats")
        for key in ("巡检次数", "待拍板", "公告台账", "业务库未改动"):
            ok(key in stats, f"汇总统计含「{key}」")
        ok("绝不自动写业务库" in page.inner_text("#policy"), "首页策略条明示不自动写业务库")
        boundary = page.inner_text("#aiBoundary")
        for kw in ("不联网抓站", "不自动写库", "不推断未核验的数值"):
            ok(kw in boundary, f"AI 能力边界含「{kw}」")
        foot = page.inner_text("section.foot")
        for kw in ("绝不自动写业务库", "快照 → dry-run → --apply", "不绕验证码/WAF/403"):
            ok(kw in foot, f"页脚边界含「{kw}」")
        navs = page.eval_on_selector_all("header .nav a", "els=>els.map(e=>e.getAttribute('href'))")
        ok(all(x in navs for x in ("/", "/channels", "/verify")), "导航入口齐全", str(navs))

        print("== 人工筛选（真实台账条件） ==")
        page.wait_for_function("document.getElementById('resultHint').textContent.indexOf('共 ')>=0", timeout=15000)
        initial_hint = page.inner_text("#resultHint")
        ok("共 " in initial_hint, "默认加载全部台账", initial_hint)
        years = page.eval_on_selector_all("#fYear option", "els=>els.map(e=>e.value)")
        ok("2025" in years and "2026" in years, "适用年度下拉已填充", str(years))

        def filter_and_check(params: dict, label: str):
            q = dict(params)
            q.setdefault("line", "all")
            q.setdefault("state", "all")
            q.setdefault("limit", 20)
            q.setdefault("offset", 0)
            api_url = BASE + "/api/updates/entries?" + "&".join(f"{k}={v}" for k, v in q.items())
            expected = page.request.get(api_url).json()
            for sel, val in (("#fLine", q["line"]), ("#fState", q["state"]),
                             ("#fYear", q.get("year", "")), ("#fQ", q.get("q", ""))):
                if sel == "#fQ":
                    page.fill(sel, val)
                else:
                    page.select_option(sel, val)
            page.wait_for_timeout(350)
            exp_total = expected.get("total", 0)
            hint = page.inner_text("#resultHint")
            ok(f"共 {exp_total} 条记录" in hint, f"{label}：提示总数与 API 一致（{exp_total}）", hint)
            row_cnt = page.locator("#rows tr").count()
            ok(row_cnt == min(20, exp_total), f"{label}：表格行数 == min(20,{exp_total})", str(row_cnt))
            first = (expected.get("rows") or [None])[0]
            if first:
                token = first.get("school") or first.get("title") or ""
                if token:
                    ok(token[:16] in page.inner_text("#rows"), f"{label}：首行内容与 API 一致", token[:30])
            links = page.locator("#rows a.src")
            safe = page.locator("#rows a.src[target='_blank'][rel='noopener']").count()
            ok(safe == links.count(), f"{label}：原件链接均带安全属性（{safe}/{links.count()}）")
            return exp_total

        total = filter_and_check({"q": ""}, "全部来源线")
        ok(total > 20, "台账总量足够触发翻页", str(total))
        filter_and_check({"line": "report"}, "来源线=新一届就业报告")
        filter_and_check({"line": "notice"}, "来源线=年度公告/问答")
        filter_and_check({"line": "run"}, "来源线=巡检运行记录")
        filter_and_check({"state": "待拍板·闸门拒收"}, "状态=待拍板·闸门拒收")
        filter_and_check({"year": "2025"}, "适用年度=2025")
        kw_total = filter_and_check({"q": "苏州工业职业技术学院"}, "关键字=苏州工业职业技术学院")
        ok(kw_total > 0, "人工关键字筛选命中真实台账", str(kw_total))

        print("== 分页 ==")
        filter_and_check({"q": ""}, "分页前复位")
        first_page_text = page.inner_text("#rows")
        ok(page.locator("#prevBtn").is_disabled(), "首页「上一页」禁用")
        ok(not page.locator("#nextBtn").is_disabled(), "首页「下一页」可用")
        ok(page.inner_text("#pageTxt") == "1–20 / " + str(total), "首页页码文本正确", page.inner_text("#pageTxt"))
        page.click("#nextBtn")
        page.wait_for_timeout(350)
        ok(page.inner_text("#pageTxt") == "21–40 / " + str(total), "翻到第 2 页页码正确", page.inner_text("#pageTxt"))
        ok(page.inner_text("#rows") != first_page_text, "第 2 页内容与第 1 页不同")
        ok(not page.locator("#prevBtn").is_disabled(), "第 2 页「上一页」可用")
        page.click("#prevBtn")
        page.wait_for_timeout(350)
        ok(page.inner_text("#pageTxt") == "1–20 / " + str(total), "返回第 1 页页码正确", page.inner_text("#pageTxt"))
        ok(page.inner_text("#rows") == first_page_text, "返回第 1 页内容一致")

        print("== AI 辅助查询模式切换 ==")
        page.click('#modeSeg button[data-mode="ai"]')
        ok(not page.locator("#manualBox").is_visible(), "AI 模式隐藏人工筛选控件")
        ok(page.locator("#aiBox").is_visible(), "AI 模式显示 AI 查询框")
        ok("不联网抓站" in page.inner_text("#aiBoundary"), "AI 模式显示能力边界")
        page.fill("#aiQ", "苏州工业职业技术学院")
        page.click("#aiBtn")
        page.wait_for_function("document.getElementById('resultHint').textContent.indexOf('AI 辅助查询')>=0", timeout=10000)
        ai_hint = page.inner_text("#resultHint")
        ok("AI 辅助查询结果" in ai_hint, "AI 检索结果提示正确", ai_hint)
        ok(page.locator("#aiAnswer").is_visible(), "AI 回答区已显示")
        ok("苏州工业职业技术学院" in page.inner_text("#rows"), "AI 结果行命中检索词")
        ok(page.locator("#prevBtn").is_disabled() and page.locator("#nextBtn").is_disabled(),
           "AI 模式禁用分页按钮")
        page.click('#modeSeg button[data-mode="manual"]')
        ok(page.locator("#manualBox").is_visible(), "切回人工模式显示筛选控件")
        ok(not page.locator("#aiBox").is_visible(), "切回人工模式隐藏 AI 查询框")
        page.wait_for_function("document.getElementById('resultHint').textContent.indexOf('共 ')>=0", timeout=10000)
        ok("共 " in page.inner_text("#resultHint"), "切回人工模式恢复台账列表与总数", page.inner_text("#resultHint"))
        ok(page.inner_text("#pageTxt") == "1–20 / " + str(total), "切回人工模式恢复分页状态", page.inner_text("#pageTxt"))

        print("== 运行时错误 ==")
        ok(not page_errors, "无 JS 页面异常", "; ".join(page_errors))
        ok(not console_errors, "无 console error", "; ".join(console_errors))
        browser.close()

    print(f"\nPASS {PASS} / FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
