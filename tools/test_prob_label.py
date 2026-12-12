"""P1 回归断言：「相对把握度」口径与展示措辞。

对应 2026-12-10 架构复审 P1-6（踩坑 #81）。

背景：`vol_plan_slot.admit_prob` 存的是 `volunteer_plan._prob_of()` 的输出 ——
「考生位次相对波动带中点的位置」过 sigmoid，带中点 50%、下沿 73%、上沿 27%。
它是**相对把握度**，不是频率概率。但导出表与网页一直把它印成「录取概率」，
实测（11 个 2026 方案 / 871 个可比槽位）：

    冲档 引擎 24.3% → 真实 18.5%
    稳档 引擎 54.8% → 真实 58.7%
    保档 引擎 81.1% → 真实 99.1%    ← 差 18pp，家长会把安全网读弱

这里锁三件事：
  1. `_prob_of` 的锚点位置（改尺度就等于改口径，必须显式知情）；
  2. 对外标签里不再出现「录取概率」；
  3. MD 导出的脚注存在（真实锚点必须随文件一起走）。
"""
from __future__ import annotations

import csv
import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools"))

from volunteer_engine import Forecast  # noqa: E402
from volunteer_plan import _prob_of  # noqa: E402
import plan_export  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {msg}")
    else:
        FAIL += 1
        print(f"  FAIL  {msg}")


def forecast(pred: float, lo: float, hi: float) -> Forecast:
    return Forecast(lineage_key="L", target_year=2026, pred_rank=pred,
                    band_lo=lo, band_hi=hi, adj_ranks=[], hist_years=0,
                    volatility=0.0, volatility_source="", method="test")


print("=== 1. _prob_of 锚点：带中点 50%、下沿 73%、上沿 27% ===")
f = forecast(10000, 8000, 12000)
p_lo = _prob_of(8000, f)
p_mid = _prob_of(10000, f)
p_hi = _prob_of(12000, f)
ok(abs(p_mid - 0.50) < 1e-9, f"带中点 → {p_mid:.3f}（应为 0.50）")
ok(abs(p_lo - 0.731) < 5e-3, f"带下沿（更靠前）→ {p_lo:.3f}（应为 0.73）")
ok(abs(p_hi - 0.269) < 5e-3, f"带上沿（更靠后）→ {p_hi:.3f}（应为 0.27）")
ok(p_lo > p_mid > p_hi, "位次越靠后把握度越低（方向正确）")

print("=== 2. 尺度用的是带宽，不是 pred 的固定百分比 ===")
# 带宽 ±20% 与 ±5% 的同一 pred，中点附近斜率必须不同 ——
# 若误用 pred*0.08，两者会给出同一个数（踩坑 #81 的原始姿势）。
narrow = forecast(10000, 9500, 10500)
wide = forecast(10000, 8000, 12000)
p_n = _prob_of(10250, narrow)
p_w = _prob_of(10250, wide)
ok(p_n < p_w, f"窄带同样偏移下把握度更低（{p_n:.3f} < {p_w:.3f}）→ 用的是带宽")

print("=== 3. 退化带（lo==hi）不崩 ===")
deg = forecast(10000, 10000, 10000)
p_deg = _prob_of(10000, deg)
ok(0.0 <= p_deg <= 1.0, f"退化带返回合法值 {p_deg:.3f}")

print("=== 4. 导出列名：相对把握度，且不含「录取概率」 ===")
cols = dict(plan_export.COLUMNS)
ok(cols.get("admit_prob") == "相对把握度",
   f"admit_prob 列名 = {cols.get('admit_prob')!r}")
ok("录取概率" not in cols.values(), "列名里没有「录取概率」")
ok(len(set(cols.values())) == len(cols), "列名无重复")

print("=== 4b. main 模块：导出模块不能被同名路由函数顶掉 ===")
# 踩过：`def plan_export(...)` 与 `import plan_export` 同名，
# 模块级 import 之后函数定义会把模块名覆盖成函数，
# 运行期表现为 AttributeError: 'function' object has no attribute 'fetch'。
# 旧代码把 import 写在函数体内（局部作用域）才侥幸没撞上，
# 提到模块级的那一刻就炸 —— 而且只在真正调导出接口时才炸。
sys.path.insert(0, str(ROOT / "webapp"))
import types  # noqa: E402
import main as webapp_main  # noqa: E402

ok(isinstance(getattr(webapp_main, "exporter", None), types.ModuleType),
   "main.exporter 是模块而不是函数")
ok(callable(getattr(getattr(webapp_main, "exporter", None), "fetch", None)),
   "main.exporter.fetch 可用")
ok(callable(webapp_main.plan_export), "路由函数 plan_export 仍然存在")

print("=== 5. CSV 渲染：表头落地，说明不混进数据表 ===")
head = {"plan_id": "t", "target_year": 2026, "segment": "一段",
        "actual_slots": 1, "n_schools": 1, "n_chase": 1, "n_steady": 0,
        "n_safe": 0, "pred_min": 9000, "pred_max": 9000,
        "prob_min": 0.7, "prob_max": 0.7, "rule_json": ""}
rows = [{"slot_no": 1, "tier": "冲", "school_name": "测试大学",
         "enroll_name": "测试专业", "admit_prob": 0.7, "plan_count": 5}]
csv_text = plan_export.to_csv_text(head, rows)
header = next(csv.reader(io.StringIO(csv_text)))
ok("相对把握度" in header, "CSV 表头含「相对把握度」")
ok("录取概率" not in csv_text, "CSV 里不出现「录取概率」")
ok("关于" not in csv_text, "CSV 不掺脚注（保持纯数据表，透视不炸）")

print("=== 6. MD 渲染：脚注随文件走，含实测锚点 ===")
md = plan_export.to_md_text(head, rows, {"rank_c": 20000, "subjects": "物理"})
ok("关于「相对把握度」" in md, "MD 含口径脚注标题")
ok("不是录取概率" in md, "MD 明说不是录取概率")
for anchor in ("18.5%", "58.7%", "99.1%"):
    ok(anchor in md, f"MD 含实测锚点 {anchor}")
ok("把握度" in md.split("| # |")[1].split("\n")[0], "MD 表头列名已改")

print("=== 7. 前端：不再有裸「录取概率」标签 ===")
html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
ok("录取概率" in html, "前端保留一处「录取概率」——只允许出现在否定句里")
ok(html.count("录取概率") == 1, f"「录取概率」出现 {html.count('录取概率')} 次（应为 1）")
ok("它不是录取概率" in html, "该处是否定表述")
ok("相对把握度" in html, "前端使用「相对把握度」")
for anchor in ("18.5%", "58.7%", "99.1%"):
    ok(anchor in html, f"前端展示实测锚点 {anchor}")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
