#!/usr/bin/env python3
"""回归守卫：陈旧拒收巡检工具必须复用生产定位器，不得退回 rfind/find。

背景：2026-12-21 实测踩坑——旧版用 flat.rfind(value) 定位，把
「就业现状满意度为 100.00%」误判为境内升学率，报出假阳性；
生产 apply_gate/apply_strict_gate 用 _locate()（标签/snippet 感知）仍正确拒收。
本测试锁住工具源码的定位器选择与流水线复用，防止再次漂移。

纯源码断言，不依赖活库，可在 CI 运行。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools/audit_stale_gate_rejects_20261221.py"

passed = 0
failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print("PASS", name)
    else:
        failed += 1
        print("FAIL", name, detail)


def main() -> int:
    src = TOOL.read_text(encoding="utf-8")
    code = "\n".join(line for line in src.splitlines()
                     if not line.lstrip().startswith("#"))

    check("工具文件存在", TOOL.exists())
    check("导入生产抽取模块", "import employment_discovered_extract as X" in code)
    check("复用 apply_gate", "X.apply_gate" in code)
    check("复用 apply_strict_gate", "X.apply_strict_gate" in code)
    check("上下文展示用 _locate", "X._locate" in code)

    # 关键：代码区不得出现 rfind/find 定位数值的写法
    check("无 rfind 定位", "rfind(" not in code, "发现 rfind(")
    check("无 find 定位", ".find(" not in code, "发现 .find(")

    # 用生产流水线复跑假阳性样本，确认仍被拒收
    sys.path.insert(0, str(ROOT / "etl"))
    import employment_discovered_extract as X  # noqa: E402
    gate = ROOT / "data/employment/employment_discovered_gate_log.json"
    if gate.exists():
        rows = json.loads(gate.read_text(encoding="utf-8"))
        fp = next((r for r in rows
                   if r.get("school") == "西安明德理工学院"
                   and r.get("metric_code") == "further_study_rate"
                   and float(r.get("value")) == 100.0), None)
        report = ROOT / "data/employment/reports/西安明德理工学院_2023.txt"
        if fp and report.exists():
            flat = re.sub(r"\s+", "", report.read_text(encoding="utf-8", errors="ignore"))
            k1, d1 = X.apply_gate([dict(fp)], flat)
            k2, d2 = X.apply_strict_gate(k1, flat)
            check("假阳性样本 100.0 仍被拒收", len(k2) == 0,
                  f"放行={k2} 拒收原因={(d1 + d2)[0].get('gate') if (d1+d2) else '?'}")
        else:
            print("SKIP 假阳性样本：缓存报告或 gate log 条目缺失")
    else:
        print("SKIP 假阳性样本：gate log 缺失（CI 无活数据）")

    print(f"\n{passed} PASS / {failed} FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
