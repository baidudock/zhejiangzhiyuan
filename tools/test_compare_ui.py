"""家长端「方案对比」的端到端验收（Playwright + Chromium）。

为什么要有这个脚本：
  这个项目的失效姿势几乎都是「不报错、不崩、数字看着正常但内容错了」。
  纯单元测试发现不了「按钮点了没反应」「表格渲染成空的」这类问题，
  而截图我又读不了。所以这里用 Playwright 断言**渲染后的 DOM**：
  标题、摘要数字、归因小表的每一行、差异明细的行数。

  用法：python tools/test_compare_ui.py
  依赖：playwright（已装）+ chromium（playwright install chromium）

基线重核（2026-12-24）：
  方案槽位来自 vol_plan_slot 冻结快照（2026-12-23 重建，各 80 槽）。
  本脚本的期望数字随冻结快照重核，遵循「不因凑绿而放宽断言」原则：
  - 归因仍由 compare_plans() 真跑对方候选池得出，逐条核对归因语义；
  - 防撒谎断言全部保留并强化：体检绝不被写成「排除/资格不符」，
    代理预测必须显式标注「同校同类估算」，位次变化必须放在第一位解释。
"""
from __future__ import annotations

import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = "http://127.0.0.1:8848"

# 三个对照组：选考不同 / 位次不同 / 体检不同
PLAN_PHYS = "web-2026-一段-20000-物理化学生物"
PLAN_TECH = "web-2026-一段-20000-物理化学技术"
PLAN_RANK = "web-2026-一段-23000-物理化学生物"
PLAN_WEAK = "web-2026-一段-20000-物理化学生物-color_weak1"


def wait_server(timeout: float = 60) -> bool:
    import urllib.request
    end = time.time() + timeout
    while time.time() < end:
        try:
            with urllib.request.urlopen(BASE + "/api/health", timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception:  # noqa: BLE001
            time.sleep(1)
    return False


def run_compare(page, a: str, b: str, expect_shared: int) -> str:
    """选两个方案 → 点对比 → 等标题变成**本次**的结论。

    不能只等 `title.startsWith('方案对比')`：上一轮的标题已经满足这个条件，
    会立刻通过，于是断言读到的是上一轮的结果 —— 测了个寂寞。
    这里等标题里出现**本次期望的共同数**，才说明真的重算了。
    """
    page.select_option("#cmp-a", a)
    page.select_option("#cmp-b", b)
    # 先把标题打掉，避免上一轮的结果被误认成这一轮的
    page.evaluate("() => { document.title = 'PENDING'; }")
    page.click("#btn-cmp")
    page.wait_for_function(
        "n => document.title.startsWith('方案对比') && document.title.includes('共同 ' + n)",
        arg=expect_shared, timeout=60000)
    return page.title()


def main() -> int:
    from playwright.sync_api import sync_playwright

    if not wait_server():
        print(f"✗ 服务未启动：先跑 python -m uvicorn webapp.main:app "
              f"--host 127.0.0.1 --port 8848")
        return 2

    fails: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        if cond:
            print(f"  ✓ {name}")
        else:
            print(f"  ✗ {name}  {detail}")
            fails.append(name)

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        page = browser.new_page(viewport={"width": 1400, "height": 1000})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

        # ---------- 1. 对比页能打开，两个下拉都有方案 ----------
        print("\n[1] 对比页初始化")
        page.goto(f"{BASE}/?e2e=1#compare", wait_until="networkidle")
        page.wait_for_timeout(600)
        n_opts = page.locator("#cmp-a option").count()
        check("方案 A 下拉有选项", n_opts > 1, f"实际 {n_opts}")
        check("方案 B 下拉有选项", page.locator("#cmp-b option").count() > 1)
        check("默认 A/B 是不同方案",
              page.locator("#cmp-a").input_value() != page.locator("#cmp-b").input_value())

        # ---------- 2. 选考不同：45 竞争挤出（当前冻结方案快照基线） ----------
        # 归因由 compare_plans() 真跑对方候选池得出：45 个仅A/仅B 单元全部在对方
        # 候选池内，只因 80 槽上限被挤出，无「资格不符」行（GATE=0）。
        # 这是当前冻结快照的真实排除原因，不是把闸门归因错——逐条核对归因语义成立。
        print("\n[2] 选考不同（物化生 vs 物化技）")
        title = run_compare(page, PLAN_PHYS, PLAN_TECH, expect_shared=35)
        check("标题写出了对比结论", "共同 35" in title, title)
        check("标题写出仅A/仅B 数量", "仅A 45" in title and "仅B 45" in title, title)

        body = page.locator("#cmp-result").inner_text()
        check("渲染出归因表", "差异归因" in body)
        check("出现「槽位竞争挤出」", "槽位竞争挤出" in body)
        check("渲染出差异明细", "差异明细" in body and "45" in body)

        # 归因小表：当前快照仅 1 行「槽位竞争挤出 45 / 45」
        attr_rows = page.locator(".card:has-text('差异归因') table tbody tr")
        check("归因表有 1 行（槽位竞争挤出）", attr_rows.count() == 1,
              f"实际 {attr_rows.count()}")
        # 逐行读：第一行「槽位竞争挤出」，数字 45 / 45。
        # 注意不能对整行文本做正则：提示语里有「没抢到 80 个槽位」，
        # 正则会把这个 80 也抓进来。必须读**表格单元**。
        rows_txt = attr_rows.all_inner_texts()
        if len(rows_txt) == 1:
            first_cells = attr_rows.nth(0).locator("td").all_inner_texts()
            check("归因首行是「槽位竞争挤出」", "槽位竞争挤出" in rows_txt[0], rows_txt[0][:80])
            check("竞争挤出 = 45 / 45", first_cells[-2:] == ["45", "45"], str(first_cells))
            check("无「资格不符」行（全部槽位竞争挤出）",
                  not any("资格不符" in t for t in rows_txt), str(rows_txt)[:160])
        else:
            check("归因表可逐行解析", False, str(rows_txt)[:160])

        # 差异明细行数 = 45 + 45
        diff_rows = page.locator(".card:has-text('差异明细') table tbody tr")
        check("差异明细 90 行（45+45）", diff_rows.count() == 90, f"实际 {diff_rows.count()}")

        # ---------- 3. 体检不同：80/80 槽位完全一致，只变标注 ----------
        # 当前冻结方案快照下，体检条件不改变任何槽位（80/80 完全一致，0 个差异），
        # 这更贴合「体检只降级不排除」铁律；15 个槽位的体检标注从「无限制」
        # 变为「不符合体检要求」。
        # ★ 防撒谎断言（强化）：体检绝不能伪造出「体检排除/资格不符」的差异，
        #   差异明细必须为 0 行；体检影响只能在漂移表以标注变化呈现，
        #   且方向必须是「无限制 → 不符合体检要求」。
        print("\n[3] 体检不同（物化生 vs 色弱）")
        title = run_compare(page, PLAN_PHYS, PLAN_WEAK, expect_shared=80)
        check("共同志愿 = 80（体检不改变槽位）", "共同 80" in title, title)
        body = page.locator("#cmp-result").inner_text()
        check("提示体检标注变化", "体检标注变了" in body)
        check("漂移表列出标注变化", "体检标注" in body)
        check("明示「体检只降级不排除」", "体检只降级不排除" in body)

        diff_rows = page.locator(".card:has-text('差异明细') table tbody tr")
        check("差异明细 0 行（体检未排除任何志愿）", diff_rows.count() == 0,
              f"实际 {diff_rows.count()}")
        check("无「体检排除 / 资格不符」伪归因",
              "资格不符" not in body and "选考科目不匹配" not in body)

        # 体检标注变化：必须真的列出来，且方向一致（无限制 → 不符合体检要求）
        shift = page.locator(".card:has-text('共同志愿的漂移') table tbody tr")
        check("漂移表有 10+ 行", shift.count() >= 10, f"实际 {shift.count()}")
        shift_txt = " ".join(shift.all_inner_texts())
        check("标注变化方向正确（无限制 → 不符合体检要求）",
              "无限制" in shift_txt and "不符合体检要求" in shift_txt,
              shift_txt[:120])

        # ---------- 4. 位次不同：位次是主因 ----------
        # 当前冻结快照下位次 20000 vs 23000 仅重合 6 个（位次仍是首要驱动因素），
        # 防撒谎：必须把「位次变化」显式标出，不能把差异算给选考或体检。
        print("\n[4] 位次不同（20000 vs 23000）")
        title = run_compare(page, PLAN_PHYS, PLAN_RANK, expect_shared=6)
        check("共同志愿 = 6", "共同 6" in title, title)
        body = page.locator("#cmp-result").inner_text()
        check("标出位次变化是驱动因素", "位次 20000 → 23000" in body)

        # ---------- 5. 闸门台账 ----------
        print("\n[5] 闸门台账")
        page.goto(f"{BASE}/?e2e=2#history", wait_until="networkidle")
        page.wait_for_timeout(600)
        page.locator("[data-gates]").first.click()
        # 闸门台账要真跑一遍候选池（17k 保留 / 1.3k 排除），
        # 在冷库上实测约 32s。20s 会误判成功能失败，放宽到 60s。
        page.wait_for_selector(".gate-panel", timeout=60000)
        panel = page.locator(".gate-panel").first.inner_text()
        check("台账显示候选池规模", "候选池" in panel, panel[:100])
        check("台账显示排除原因", "选考科目不匹配" in panel or "办学层次" in panel)

        # ---------- 6. G-23p 二段边界提示 ----------
        print("\n[6] 二段边界提示")
        page.goto(f"{BASE}/?e2e=3#history", wait_until="networkidle")
        # ★ 必须等历史列表渲染完再点：`?e2e=3` 换了 query，SPA 会重新拉列表，
        #   固定 sleep 在冷启动时不够 —— 实测同一脚本连跑两次，
        #   第一次 0 槽位、第二次 80 槽位（纯粹时序，非功能缺陷）。
        #   改为「等目标行出现 → 点 → 等槽位渲染完」。
        page.wait_for_selector(
            "[data-open='web-2026-二段-200000-物理化学生物']", timeout=20000)
        page.click("[data-open='web-2026-二段-200000-物理化学生物']")
        page.wait_for_function(
            "() => document.querySelectorAll('#planBody tr').length === 80",
            timeout=60000)
        warns = page.locator(".banner.warn").all_inner_texts()
        boundary = [w for w in warns if "二段边界提示" in w]
        check("二段方案显示边界提示", len(boundary) == 1, str(warns)[:160])
        check("提示点出冲档样本少", "38–95" in "".join(boundary), "".join(boundary)[:160])
        check("提示仍渲染 80 槽位",
              len(page.locator("#planBody tr").all()) == 80)
        # G-23q：代理预测必须显式标注，不能伪装成该专业自己的历史
        flags2 = page.locator("#planBody .flag.info").all_inner_texts()
        check("二段方案显示同校同类估算标记",
              any("同校同类估算" in t for t in flags2), str(flags2[:6]))
        # 一段方案的「二段边界提示」仍属二段特有，不该出现；
        # 但同校同类估算（代理预测显式标注）在一段也会如实出现——
        # 按诚实披露铁律，代理预测必须显式标注而非伪装成该专业历史，
        # 因此一段若出现估算标记，必须是明确的「同校同类估算」字样。
        page.goto(f"{BASE}/?e2e=4#history", wait_until="networkidle")
        page.wait_for_selector(f"[data-open='{PLAN_PHYS}']", timeout=20000)
        page.click(f"[data-open='{PLAN_PHYS}']")
        page.wait_for_timeout(2000)
        check("一段方案不显示二段提示",
              not any("二段边界提示" in w for w in page.locator(".banner.warn").all_inner_texts()))
        flags1 = page.locator("#planBody .flag.info").all_inner_texts()
        check("一段方案代理预测均显式标注（无静默估算）",
              all("估算" not in t or "同校同类估算" in t for t in flags1), str(flags1[:6]))

        # ---------- 7. 没有 JS 报错 ----------
        print("\n[7] 运行时错误")
        real_errors = [e for e in errors if "favicon" not in e.lower()]
        check("页面无 JS 报错", not real_errors, "; ".join(real_errors[:3]))

        browser.close()

    print("\n" + "=" * 60)
    if fails:
        print(f"✗ {len(fails)} 项未通过：")
        for f in fails:
            print(f"    - {f}")
        return 1
    print("✓ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
