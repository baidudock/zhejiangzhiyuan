#!/usr/bin/env python3
"""Playwright：AI 推荐页「比例预设 + 准入红黄灯 + S0–S3 补充稳保包采纳/撤销」回归。

跑法（需先有服务在跑）：
  RECOMMEND_UI_BASE=http://127.0.0.1:8877 python tools/test_recommend_ui_supplement.py
"""
from __future__ import annotations

import os
import sys

from playwright.sync_api import sync_playwright

BASE = os.environ.get("RECOMMEND_UI_BASE", "http://127.0.0.1:8766")
PASS = FAIL = 0


def ok(cond: bool, name: str, extra: str = "") -> None:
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
        page = browser.new_page(viewport={"width": 1500, "height": 1000}, accept_downloads=True)
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE + "/recommend", wait_until="networkidle")
        page.wait_for_selector("#quotaPreset option", state="attached", timeout=15000)

        print("== 比例预设切换 ==")
        page.select_option("#quotaPreset", "ratio_3_5_2")
        page.wait_for_timeout(200)
        ok(page.input_value("#qChase") == "24" and page.input_value("#qStable") == "40"
           and page.input_value("#qSafe") == "16", "选 3:5:2 预设 → 配额自动填 24/40/16")
        ok("80" in page.inner_text("#quotaEcho"), "预设后配额合计显示 80")
        page.select_option("#quotaPreset", "steady")
        page.wait_for_timeout(150)
        ok(page.input_value("#qChase") == "8" and page.input_value("#qSafe") == "38",
           "切回稳为主 → 配额恢复 8/34/38")

        print("== 默认示例生成与补充包采纳 ==")
        page.fill("#desc", "2026年考生，物理化学技术，全省位次5800左右，女生，对计算机、大数据、人工智能、"
                          "互联网金融、临床医学感兴趣（已经按兴趣排序），不想离家太远，北京西安成都广州可以考虑。")
        page.click("#btnParse")
        page.wait_for_timeout(600)
        page.click("#btnGen")
        page.wait_for_function("()=>Array.isArray(CUR_ROWS)&&CUR_ROWS.length>0", timeout=120000)
        page.wait_for_timeout(400)
        ok(page.is_visible("#suppPanel") and page.is_visible("#admBox"), "补充稳保面板与准入灯可见")
        orig_n = page.evaluate("()=>CUR_ROWS.length")
        supp_n = page.evaluate("()=>(LAST.supplement||[]).length")
        ok(supp_n > 0 and page.query_selector_all("#suppBody tr").__len__() > 0,
           f"补充包列表渲染出候选（共 {supp_n} 条）")

        # A：只填空位
        page.click("#btnAdoptA")
        page.wait_for_timeout(300)
        n_after_a = page.evaluate("()=>CUR_ROWS.length")
        n_adopt_a = page.evaluate("()=>CUR_ROWS.filter(x=>x.adopted).length")
        ok(n_after_a <= 80 and n_after_a >= orig_n and n_adopt_a == n_after_a - orig_n,
           f"只填空位采纳：{orig_n} → {n_after_a}（主表原 {orig_n} 行不动）")

        # 撤销
        page.click("#btnUndoAdopt")
        page.wait_for_timeout(200)
        ok(page.evaluate("()=>CUR_ROWS.length") == orig_n
           and page.evaluate("()=>CUR_ROWS.filter(x=>x.adopted).length") == 0,
           "撤销恢复原方案（条数与采纳标记还原）")

        # 挑一个非冲不足的方案测 B：先切到只选浙江 + 人工智能/计算机 + 位次 170000
        page.fill("#rank", "170000")
        page.dispatch_event("#rank", "change")
        # 清空兴趣只留计算机、人工智能
        page.evaluate("""()=>{S.interests=['计算机','人工智能'];S.provinces=new Set(['浙江']);S.cities=new Set();S.regions=new Set();renderChips();}""")
        page.click("#btnGen")
        page.wait_for_function("()=>LAST.rank===170000 && !document.getElementById('btnGen').disabled", timeout=120000)
        page.wait_for_timeout(400)
        nc0 = page.evaluate("()=>CUR_ROWS.filter(x=>x.tier!=='冲').length")
        lvl = page.evaluate("()=>LAST.admission.level")
        cls = page.get_attribute("#admBox", "class") or ""
        ok("red" in cls if lvl == "red" else "warnbox" in cls, f"准入诊断灯级别一致（level={lvl}, class={cls}）")
        if lvl != "ok":
            ok("红灯" in page.inner_text("#admBox") or "黄灯" in page.inner_text("#admBox"),
               "准入提示条明确写出红灯/黄灯")
        page.fill("#ncTarget", "40")
        page.click("#btnAdoptB")
        page.wait_for_timeout(300)
        nc1 = page.evaluate("()=>CUR_ROWS.filter(x=>x.tier!=='冲').length")
        total_b = page.evaluate("()=>CUR_ROWS.length")
        order_ok = page.evaluate("""()=>{let seen=false;for(const r of CUR_ROWS){if(r.adopted)seen=true;else if(seen)return false;}return true;}""")
        ok(nc1 >= nc0 and total_b <= 80 and order_ok and nc1 > nc0,
           f"非冲补齐到 40：非冲 {nc0} → {nc1}，总条数 {total_b} ≤80，补充行全排在主表之后")
        # 单条移除已采纳补充行
        rm_pid = page.evaluate("()=>{const r=CUR_ROWS.find(x=>x.adopted);return r?r.program_id:null;}")
        if rm_pid:
            page.evaluate(f"""()=>{{document.querySelector('#tbody [data-rm="{rm_pid}"]').click();}}""")
            page.wait_for_timeout(200)
            ok(page.evaluate(f"()=>CUR_ROWS.some(x=>x.program_id==='{rm_pid}'&&x.adopted)") is False,
               "主表内点击 × 可手动移除单条补充志愿")

        # 满 80 的默认方案测 B 腾位逻辑 + CSV 导出
        page.fill("#desc", "2026年考生，物理化学技术，全省位次5800左右，女生，对计算机、大数据、人工智能、"
                          "互联网金融、临床医学感兴趣（已经按兴趣排序），不想离家太远，北京西安成都广州可以考虑。")
        page.click("#btnParse")
        page.wait_for_timeout(500)
        page.click("#btnGen")
        page.wait_for_function("()=>LAST.rank===5800 && !document.getElementById('btnGen').disabled", timeout=120000)
        page.wait_for_timeout(300)
        # 切 3:5:2 比例生成（冲配额大，看标称 vs 实际）
        page.select_option("#quotaPreset", "ratio_3_5_2")
        page.click("#btnGen")
        page.wait_for_function("()=>LAST.quota['冲']===24 && !document.getElementById('btnGen').disabled", timeout=120000)
        page.wait_for_timeout(300)
        txt_stats = page.inner_text("#stats")
        ok("标称配额 冲24/稳40/保16" in txt_stats and "实际执行" in txt_stats,
           "总览显示标称配额与实际执行结构对比", txt_stats[:120])
        page.fill("#ncTarget", "40")
        page.click("#btnAdoptB")
        page.wait_for_timeout(300)
        ok(page.evaluate("()=>CUR_ROWS.length<=80"), "采纳 B 后不超过 80 条")
        with page.expect_download(timeout=15000) as dl:
            page.click("#btnCsv")
        path = dl.value.path()
        content = open(path, "rb").read().decode("utf-8-sig")
        ok("来源" in content.splitlines()[0] and "补充" in content or "档位调整说明" in content,
           "CSV 导出含来源列与最终采纳后的列表")

        page.screenshot(path="output/recommend_patch_ui.png", full_page=False)
        ok(not errors, "全程无 JS 页面报错", str(errors[:3]))
        browser.close()
    print(f"\nPASS {PASS} / FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
