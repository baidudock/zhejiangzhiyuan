#!/usr/bin/env python3
"""BB89：低频刷新队列与 OCR 逐页缓存的合成回归（不联网、不写库）。

钉住三个真实失效姿势：
1. 同名同年在不同发现批次各有一条（温州商学院 2024），队列必须靠 found_by/URL 精确定位；
2. 预期状态不匹配时宁可报错，也不能把别的记录改掉；
3. 90 页扫描件 OCR 中断后，已识别页必须从缓存复用，不能整份重跑。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import employment_discovered_extract as E  # noqa: E402
import employment_pdf_ocr as O  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", msg)


A = "https://xxgk.wzbc.edu.cn/Art/Art_2130/Art_2130_130658.aspx"
B = "http://www.huaue.com/jy2025/202555224212.htm"
S_XXGK = {
    "school": "温州商学院", "grad_year": 2024, "status": "pdf_error",
    "found_by": "xxgk_employment_discover.py", "official_url": A,
}
S_OTHER = {
    "school": "温州商学院", "grad_year": 2024, "status": "pdf_error",
    "found_by": "career_nav_discover", "official_url": B,
}
Q = [{
    "school": "温州商学院", "grad_year": 2024,
    "found_by": "xxgk_employment_discover.py", "official_url": A,
    "expected_status": "pdf_error", "note": "低频刷新 xxgk 原件",
}]

got = E.select_retry_queue([S_OTHER, S_XXGK], Q)
ok(len(got) == 1 and got[0] is S_XXGK, "队列须按发现器+URL精确命中唯一记录")
ok(got[0].get("refresh_note") == "低频刷新 xxgk 原件", "队列须保留刷新备注")

try:
    E.select_retry_queue(
        [S_OTHER, S_XXGK],
        [{"school": "温州商学院", "grad_year": 2024,
          "expected_status": "pdf_error"}])
    ok(False, "同名同年无二次约束时应报定位失败")
except ValueError:
    ok(True, "同名同年无二次约束时应报定位失败")

try:
    E.select_retry_queue([S_XXGK], [{**Q[0], "expected_status": "no_pdf_link"}])
    ok(False, "预期状态不符时应拒绝刷新")
except ValueError:
    ok(True, "预期状态不符时应拒绝刷新")

dup = E.select_retry_queue([S_XXGK], Q + Q)
ok(len(dup) == 1, "重复队列项不得重复刷新同一条")

idx_got = E.select_retry_queue([S_OTHER, S_XXGK], [{**Q[0], "status_index": 1}])
ok(len(idx_got) == 1 and idx_got[0] is S_XXGK, "status_index 须精确命中指定行")
try:
    E.select_retry_queue([S_OTHER, S_XXGK], [{**Q[0], "status_index": 0}])
    ok(False, "status_index 指向另一条同名记录时须报错")
except ValueError:
    ok(True, "status_index 指向另一条同名记录时须报错")

original = O.ocr_page
try:
    with tempfile.TemporaryDirectory() as td:
        cache = Path(td)
        stem = "demo"
        img0 = cache / "demo_p00.png"
        cached = cache / "demo_p00.txt"
        cached.write_text("缓存正文", encoding="utf-8")

        def boom(ocr, img):
            raise AssertionError("已有缓存页不应重跑 OCR")

        O.ocr_page = boom
        ok(O.cached_page_text(stem, 0, img0, cache, None) == "缓存正文",
           "已有缓存页须直接复用，不调用 OCR")

        calls: list[int] = []

        def fake(ocr, img):
            calls.append(1)
            return "新OCR正文"

        O.ocr_page = fake
        ok(O.cached_page_text(stem, 0, img0, cache, None, refresh=True) == "新OCR正文",
           "--refresh 时须重跑 OCR")
        ok(len(calls) == 1, "--refresh 时须实际调用一次 OCR")
        ok(cached.read_text(encoding="utf-8") == "新OCR正文", "重跑结果须写回页缓存")

        img1 = cache / "demo_p01.png"
        ok(O.cached_page_text(stem, 1, img1, cache, None) == "新OCR正文",
           "无缓存页须调用 OCR")
        ok((cache / "demo_p01.txt").exists(), "新识别页须落缓存供下次续跑")
finally:
    O.ocr_page = original

print(f"PASS {PASS} FAIL {FAIL}")
sys.exit(1 if FAIL else 0)
