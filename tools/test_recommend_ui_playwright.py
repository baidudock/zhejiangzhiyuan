# -*- coding: utf-8 -*-
"""Playwright：首页能点到「AI 辅助推荐」入口，且推荐页的直选控件真的生效。

跑法：python tools/test_recommend_ui_playwright.py
"""
from __future__ import annotations

import os
import sys

from playwright.sync_api import sync_playwright

BASE = os.environ.get("RECOMMEND_UI_BASE", "http://127.0.0.1:8766")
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
    errors: list[str] = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1500, "height": 1000})
        page.on("pageerror", lambda e: errors.append(str(e)))

        print("== 首页入口 ==")
        page.goto(BASE + "/", wait_until="domcontentloaded")
        page.wait_for_timeout(800)
        hrefs = page.eval_on_selector_all(
            "header a", "els=>els.map(e=>e.getAttribute('href'))")
        ok("/recommend" in hrefs, "首页有「AI 辅助推荐」入口", str(hrefs))
        ok("/admit" in hrefs, "首页有「历年录取数据查询」入口", str(hrefs))

        print("== 推荐页直选控件 ==")
        page.goto(BASE + "/recommend", wait_until="networkidle")
        page.wait_for_selector("#provList .msrow", state="attached", timeout=15000)

        def set_search(sel, val):
            page.evaluate(
                "([s,v])=>{const e=document.querySelector(s);e.value=v;"
                "e.dispatchEvent(new Event('input',{bubbles:true}));}", [sel, val])

        def click_js(sel):
            page.evaluate("(s)=>document.querySelector(s).click()", sel)

        # 按省选择
        page.evaluate("document.getElementById('btnProv').click()")
        page.wait_for_selector("#provList .msrow", state="visible", timeout=15000)
        set_search("#provSearch", "江苏")
        page.wait_for_timeout(250)
        click_js('#provList .msrow[data-prov="江苏"]')
        page.wait_for_timeout(250)
        ok("江苏" in page.inner_text("#regionEcho"), "按省选择生效", page.inner_text("#regionEcho"))

        # 按市选择（省内收窄）
        page.evaluate("document.getElementById('btnCity').click()")
        page.wait_for_selector("#cityList .msrow", state="visible", timeout=15000)
        set_search("#citySearch", "南京")
        page.wait_for_timeout(250)
        click_js('#cityList .msrow[data-city="南京"]')
        page.wait_for_timeout(250)
        ok("仅 南京" in page.inner_text("#regionEcho"), "省内城市收窄生效",
           page.inner_text("#regionEcho"))

        # 条件直选
        click_js('#subjBox .chk[data-subj="物理"]')
        click_js('#subjBox .chk[data-subj="化学"]')
        click_js('#subjBox .chk[data-subj="技术"]')
        page.fill("#rank", "5800")
        page.dispatch_event("#rank", "change")
        page.select_option("#gender", "女")
        click_js('#intBox .chk[data-int="计算机"]')
        click_js('#intBox .chk[data-int="大数据"]')
        click_js('#intBox .chk[data-int="人工智能"]')
        page.wait_for_timeout(250)
        ok(page.eval_on_selector_all("#subjBox .chk.on", "els=>els.length") == 3,
           "选考 3 门直选生效")
        ok(page.eval_on_selector_all("#intBox .chk.on", "els=>els.length") == 3,
           "兴趣 3 个直选生效")
        ok(page.eval_on_selector_all("#prioBox .prio", "els=>els.length") == 3,
           "优先级排序区显示 3 项")

        # 档位配额
        page.fill("#qChase", "16")
        page.dispatch_event("#qChase", "input")
        page.fill("#qStable", "32")
        page.dispatch_event("#qStable", "input")
        page.fill("#qSafe", "32")
        page.dispatch_event("#qSafe", "input")
        page.wait_for_timeout(250)
        ok("80" in page.inner_text("#quotaEcho"), "档位配额合计显示 80",
           page.inner_text("#quotaEcho"))

        # 生成
        click_js("#btnGen")
        page.wait_for_function(
            "()=>document.querySelectorAll('#tbody tr').length>0", timeout=90000)
        page.wait_for_timeout(600)
        cities = set()
        for r in page.query_selector_all("#tbody tr"):
            if "sep" in (r.get_attribute("class") or ""):
                continue
            tds = r.query_selector_all("td")
            if len(tds) >= 6:
                cities.add(tds[5].inner_text().strip())
        ok(cities <= {"南京"}, "结果城市全部为南京（收窄生效）", str(sorted(cities)))
        ok(page.is_visible("#btnCsv"), "导出按钮可见")

        # 候选不足提示
        click_js("#btnRegionReset")
        page.fill("#rank", "8000")
        page.dispatch_event("#rank", "change")
        click_js('#subjBox .chk[data-subj="技术"]')
        click_js('#subjBox .chk[data-subj="地理"]')
        click_js('#intBox .chk[data-int="计算机"]')
        page.evaluate("document.getElementById('btnProv').click()")
        page.wait_for_selector("#provList .msrow", state="visible", timeout=15000)
        set_search("#provSearch", "浙江")
        page.wait_for_timeout(250)
        click_js('#provList .msrow[data-prov="浙江"]')
        page.wait_for_timeout(250)
        click_js("#btnGen")
        page.wait_for_function(
            "()=>document.querySelectorAll('#tbody tr').length>0", timeout=90000)
        page.wait_for_timeout(500)
        ok(page.is_visible("#shortBox"), "候选不足时显示提示条")
        if page.is_visible("#shortBox"):
            ok("只生成了" in page.inner_text("#shortBox"), "提示条说清条数",
               page.inner_text("#shortBox")[:100])

        ok(not errors, "无 JS 报错", str(errors[:3]))
        page.screenshot(path="output/recommend_ui_picker.png", full_page=False)
        browser.close()
    print(f"\nPASS {PASS} / FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
