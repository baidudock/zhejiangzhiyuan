"""P1 回归断言：「相对把握度」口径与展示措辞。

对应 2026-12-10 架构复审 P1-6（踩坑 #81），并在 2026-12-23 随
「档位口径改用校准边界」整体重写。

背景
----
`vol_plan_slot.admit_prob` 存的是 `volunteer_plan._prob_of()` 的输出。

★ 旧口径（2026-12-10 ~ 2026-12-22）
  「考生位次相对**预测波动带**中点的位置」过 sigmoid，带中点 50%、
  下沿 73%、上沿 27%。它是**相对把握度**，不是频率概率。
  但实测（11 个 2026 方案 / 871 个可比槽位）：
      冲档 引擎 24.3% → 真实 18.5%
      稳档 引擎 54.8% → 真实 58.7%
      保档 引擎 81.1% → 真实 99.1%    ← 差 18pp，家长会把安全网读弱
  更要命的是**分档**也用的这条带：稳档真实兑现率只有 51.4%，
  说「稳」却只有一半录得上。

★ 新口径（2026-12-23 起，etl/tier_calibration.py）
  把握度 = **校准误差分布的生存函数** P(真实投档位次 ≥ 考生位次)，
  档位边界取同一分布的 p05 / p25。于是二者自洽：
      保档 = 把握度 ≥ 95%
      稳档 = 把握度 75%–95%
      冲档 = 把握度 < 75%
  实测（12 个 2026 方案 / 957 个可比槽位）：
      冲档 引擎 74.2% → 真实 72.9%
      稳档 引擎 87.0% → 真实 82.0%
      保档 引擎 97.4% → 真实 94.5%

这里锁五件事：
  1. 新口径的锚点位置（保/稳分界 95%、稳/冲分界 75%）；
  2. 档位用的是**校准边界**，不是预测波动带（这是本次修的核心）；
  3. 未校准数据走的旧 sigmoid 路径仍然可用且单调；
  4. 对外标签里不再出现「录取概率」；
  5. MD 导出的脚注存在，且带的是**当前**实测锚点（真实锚点必须随文件一起走）。
"""
from __future__ import annotations

import csv
import io
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools"))

from volunteer_engine import Forecast, tier_of  # noqa: E402
from volunteer_plan import _prob_of  # noqa: E402
from tier_calibration import TierCalibration, load_calibration  # noqa: E402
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


def forecast(pred: float, lo: float, hi: float, q_safe: float = 0.0,
             q_steady: float = 0.0) -> Forecast:
    return Forecast(lineage_key="L", target_year=2026, pred_rank=pred,
                    band_lo=lo, band_hi=hi, adj_ranks=[], hist_years=0,
                    volatility=0.0, volatility_source="", method="test",
                    q_safe=q_safe, q_steady=q_steady)


# 取库里落库的校准工件（2026 一段），这样断言锁的是真实口径而不是造的数据。
DB = ROOT / "data" / "gaokao.db"
cal: TierCalibration | None = None
if DB.exists():
    con = sqlite3.connect(DB)
    try:
        cal = load_calibration(con, 2026, "一段")
    finally:
        con.close()

print("=== 1. 校准锚点：保/稳分界 → 95%，稳/冲分界 → 75% ===")
ok(cal is not None and bool(cal.grid), "库里存在 2026 一段的校准工件")
if cal and cal.grid:
    pred = 10000.0
    lo, hi = cal.bounds(pred)
    p_lo = _prob_of(lo, forecast(pred, 0, 0, cal.q_safe, cal.q_steady), cal)
    p_hi = _prob_of(hi, forecast(pred, 0, 0, cal.q_safe, cal.q_steady), cal)
    p_mid = _prob_of((lo + hi) / 2, forecast(pred, 0, 0, cal.q_safe, cal.q_steady), cal)
    ok(abs(p_lo - 0.95) < 5e-3, f"保/稳分界 → {p_lo:.3f}（应为 0.95）")
    ok(abs(p_hi - 0.75) < 5e-3, f"稳/冲分界 → {p_hi:.3f}（应为 0.75）")
    ok(p_lo > p_mid > p_hi, "位次越靠后把握度越低（方向正确）")
    ok(abs(cal.q_safe - 0.8419) < 5e-3,
       f"保/稳分界系数 = {cal.q_safe:.4f}（2026 一段应为 0.842）")
    ok(abs(cal.q_steady - 0.9424) < 5e-3,
       f"稳/冲分界系数 = {cal.q_steady:.4f}（2026 一段应为 0.942）")

print("=== 2. 分档用校准边界，不是预测波动带 ===")
# 同一个 pred，给一条「很宽的波动带」和一条「窄的波动带」：
# 若分档还看 band，档位会随波动带宽漂；看校准边界则必须完全一致。
f = forecast(10000, 6000, 14000, cal.q_safe if cal else 0.842,
             cal.q_steady if cal else 0.942)
f_narrow = forecast(10000, 9800, 10200, cal.q_safe if cal else 0.842,
                    cal.q_steady if cal else 0.942)
ok(tier_of(8000, f) == "保" and tier_of(8000, f_narrow) == "保",
   "位次 8000（< 保/稳分界）→ 两种宽度不同都判保")
ok(tier_of(9000, f) == tier_of(9000, f_narrow) == "稳",
   "位次 9000（稳档区间）→ 两种宽度都判稳")
ok(tier_of(9600, f) == tier_of(9600, f_narrow) == "冲",
   "位次 9600（> 稳/冲分界）→ 两种宽度都判冲")
ok(tier_of(9000, forecast(10000, 6000, 14000)) == "稳",
   "未校准的 Forecast 退回旧 band 口径（8000<保<12000 判稳）")

print("=== 3. 未校准数据的旧 sigmoid 路径仍然可用 ===")
f_old = forecast(10000, 8000, 12000)
p_lo = _prob_of(8000, f_old)
p_mid = _prob_of(10000, f_old)
p_hi = _prob_of(12000, f_old)
ok(abs(p_mid - 0.50) < 1e-9, f"带中点 → {p_mid:.3f}（应为 0.50）")
ok(abs(p_lo - 0.731) < 5e-3, f"带下沿（更靠前）→ {p_lo:.3f}（应为 0.73）")
ok(abs(p_hi - 0.269) < 5e-3, f"带上沿（更靠后）→ {p_hi:.3f}（应为 0.27）")
ok(p_lo > p_mid > p_hi, "方向正确")
narrow = forecast(10000, 9500, 10500)
wide = forecast(10000, 8000, 12000)
ok(_prob_of(10250, narrow) < _prob_of(10250, wide),
   "窄带同样偏移下把握度更低 → 旧尺度用的是带宽")
deg = forecast(10000, 10000, 10000)
ok(0.0 <= _prob_of(10000, deg) <= 1.0, f"退化带返回合法值 {_prob_of(10000, deg):.3f}")

print("=== 4. 导出列名：相对把握度，且不含「录取概率」 ===")
cols = dict(plan_export.COLUMNS)
ok(cols.get("admit_prob") == "相对把握度",
   f"admit_prob 列名 = {cols.get('admit_prob')!r}")
ok("录取概率" not in cols.values(), "列名里没有「录取概率」")
ok(len(set(cols.values())) == len(cols), "列名无重复")
ok(cols.get("tier_lo") == "档位边界下沿" and cols.get("tier_hi") == "档位边界上沿",
   f"档位边界列已就位：{cols.get('tier_lo')!r} / {cols.get('tier_hi')!r}")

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
         "enroll_name": "测试专业", "admit_prob": 0.7, "plan_count": 5,
         "tier_lo": 8000, "tier_hi": 9000}]
csv_text = plan_export.to_csv_text(head, rows)
header = next(csv.reader(io.StringIO(csv_text)))
ok("相对把握度" in header, "CSV 表头含「相对把握度」")
ok("录取概率" not in csv_text, "CSV 里不出现「录取概率」")
ok("关于" not in csv_text, "CSV 不掺脚注（保持纯数据表，透视不炸）")

print("=== 6. MD 渲染：脚注随文件走，含实测锚点 ===")
md = plan_export.to_md_text(head, rows, {"rank_c": 20000, "subjects": "物理"})
ok("关于「相对把握度」" in md, "MD 含口径脚注标题")
ok("不是录取概率" in md, "MD 明说不是录取概率")
ok("保档 = 把握度 ≥ 95%" in md, "MD 写明档位与把握度是同一套口径")
for anchor in ("72.9%", "82.0%", "94.5%"):
    ok(anchor in md, f"MD 含实测锚点 {anchor}")
ok("把握度" in md.split("| # |")[1].split("\n")[0], "MD 表头列名已改")

print("=== 7. 前端：不再有裸「录取概率」标签 ===")
html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
ok("录取概率" in html, "前端保留一处「录取概率」——只允许出现在否定句里")
ok(html.count("录取概率") == 1, f"「录取概率」出现 {html.count('录取概率')} 次（应为 1）")
ok("它不是录取概率" in html, "该处是否定表述")
ok("相对把握度" in html, "前端使用「相对把握度」")
ok("档位边界" in html, "前端展示档位边界")
for anchor in ("72.9%", "82.0%", "94.5%"):
    ok(anchor in html, f"前端展示实测锚点 {anchor}")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
