"""G-06 人工转录对账回归：总量模式 + 行序校验 + 清单自洽。

对应 2026-12-10 浙江工商 2026（360 人）、温州医科 2026（200 人）两张图片型计划表。
RapidOCR 数字漏读时只能 REJECT；人工转录必须由机器独立校验后才能落库。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import g06_ocr_collect as O  # noqa: E402
import g06_manual_digit_confirm as M  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {msg}")
    else:
        FAIL += 1
        print(f"  FAIL  {msg}")


print("=== 1. 官方总量模式覆盖两种句式 ===")
ok(O.official_total("学校面向浙江省计划招生360名") == 360,
   "「计划招生360名」识别（浙江工商 2026）")
ok(O.official_total("综合评价招生计划 200 人") == 200,
   "「综合评价招生计划 200 人」识别（温州医科 2026）")
ok(O.official_total("总计划数为280人") == 280, "旧句式仍识别")
ok(O.official_total("招生计划数1:1划定基准线") is None,
   "比例表述不冒充官方总量")

print("=== 2. 截断专业名仍可逐行对齐 ===")
ok(M.norm_name("临床医学科学方向）")[:4] == M.norm_name("临床医学（5+3一体化，儿科学方向）")[:4],
   "OCR 截断名与完整名主干前 4 字一致")
ok(M.norm_name("工商管理类（含市场营销+人工智能双学）")[:4]
   == M.norm_name("工商管理类（含市场营销+人工智能双学士学位项目）")[:4],
   "长类名截断仍对齐")

print("=== 3. 清单自洽：合计 == 官方总量，行内值均为正 ===")
data = json.loads((ROOT / "data" / "g06" / "manual_transcription_2026.json")
                  .read_text(encoding="utf-8"))
for e in data["entries"]:
    counts = [int(r[2]) for r in e["rows"]]
    ok(all(c > 0 for c in counts), f"{e['school']} 计划数全为正")
    ok(sum(counts) == e["official_total"],
       f"{e['school']} {len(counts)} 行合计 {sum(counts)} = 官方 {e['official_total']}")
    ok(e["charter_url"].endswith("edu.cn") or "edu.cn/" in e["charter_url"],
       f"{e['school']} 来源页是 edu.cn 官方域")
    ok(all(len(r) == 5 for r in e["rows"]),
       f"{e['school']} 每行字段数完整（组别/专业/计划/选考/学费）")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
