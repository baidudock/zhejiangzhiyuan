#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""国家统一体检限制（基线层）回归：只读。

守四件事：
  1. 规则完整：20 条规则、token 零未解析（BB75 同口径）；
  2. 别名正确：1998 版类目按目录去向展开，门类不被压成一个专业；
  3. 判定正确：色弱/色盲/视力/方向命中真实专业，无关专业不误伤；
  4. 展示诚实：家长报告分两层展示，且基线块不可用时不给「无限制」暗示。

用法：
    python tools/test_physical_baseline.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "webapp"))
sys.path.insert(0, str(ROOT))

from etl.physical_baseline import coverage, load_rules, match, resolve_token  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
PASS = 0
FAIL = 0
FAILS: list[str] = []


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(msg)
        print(f"  FAIL  {msg}")


def main() -> int:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        rules, unresolved = load_rules(con)
        ok(len(rules) == 20, f"规则应为 20 条，实际 {len(rules)}")
        ok(not unresolved, f"token 未解析：{unresolved}")
        parts: dict[int, int] = {}
        for r in rules:
            parts[r["part"]] = parts.get(r["part"], 0) + 1
        ok(parts.get(1) == 6, f"part1 全校通用应 6 条，实际 {parts.get(1)}")
        ok(parts.get(2) == 5, f"part2 专业限制应 5 条，实际 {parts.get(2)}")
        ok(parts.get(3) == 9, f"part3 建议应 9 条，实际 {parts.get(3)}")
        ok(all(r["source"] == "教学〔2003〕3号" for r in rules), "来源字段不统一")

        vocab = {
            "category": {r[0] for r in con.execute(
                "SELECT DISTINCT category FROM core_major WHERE category IS NOT NULL")},
            "major_class": {r[0] for r in con.execute(
                "SELECT DISTINCT major_class FROM core_major WHERE major_class IS NOT NULL")},
            "major_name": {r[0] for r in con.execute("SELECT DISTINCT name FROM core_major")}
                          | {r[0] for r in con.execute(
                              "SELECT DISTINCT name FROM ref_major_catalog_vocational")},
        }
        # 门类优先：原文「医学类各专业」= 医学门类，不是某个 030101 专业
        ok(resolve_token("医学类", vocab) == [("category", "医学")], "医学类须解析为门类")
        ok(resolve_token("法学", vocab) == [("category", "法学")], "法学须解析为门类")
        ok(("major_class", "建筑类") in (resolve_token("土建类", vocab) or []),
           "土建类须展开出建筑类")
        ok(resolve_token("民航空中交通管制", vocab) == [("direction", "空中交通管制")],
           "已撤销专业须落到方向匹配")
        ok(resolve_token("某不存在专业XXXX", vocab) is None, "未知 token 必须返回 None")

        def ids(name: str, cat: str, cls: str, enroll: str | None = None) -> set[str]:
            return {h["rule_id"] for h in match(rules, name, cat, cls, enroll or name)
                    if h["part"] == 2}

        ok(ids("化学", "理学", "化学类") >= {"II-1", "II-2", "II-3"},
           "化学（色弱/色盲/辨色）三条均应命中")
        ok(ids("临床医学", "医学", "临床医学类") >= {"II-1", "II-2", "II-3"},
           "医学门类应命中色觉限制")
        ok("II-4" in ids("飞行技术", "工学", "交通运输类"), "飞行技术应命中视力限制")
        ok("II-4" in ids("民航运输服务", "工学", "交通运输类", "空中交通管制方向"),
           "方向词应命中 II-4")
        ok("II-3" in ids("会计学", "管理学", "工商管理类"), "工商管理类应命中辨色限制")
        ok(not ids("汉语言文学", "文学", "中国语言文学类"), "中文专业不应命中任何 part2")
        ok(len([h for h in match(rules, "汉语言文学", "文学", "中国语言文学类",
                                 "汉语言文学") if h["part"] == 1]) == 6,
           "part1 对每个专业都成立，只展示一次")
        # 门类解析的正确性在 part3 验证：原实现把「法学」压成 030101 一个专业，
        # 而 III-6/III-7 指的是**法学门类各专业**，会整类漏报。
        p3law = {h["rule_id"] for h in match(rules, "法学", "法学", "法学类", "法学")
                 if h["part"] == 3}
        ok({"III-6", "III-7"} <= p3law, f"法学门类应整体命中 III-6/III-7，实际 {p3law}")
        ok(not ids("法学", "法学", "法学类"), "法学不在色觉硬限制之列，part2 须为空")

        st = coverage(con)
        ok(st["total"] == con.execute(
            "SELECT COUNT(*) FROM core_program WHERE year=2026").fetchone()[0],
            "覆盖率分母须等于 2026 招生单元总数")
        ok(st["part2_hit"] > 0 and st["part3_hit"] > st["part2_hit"],
            "part2/part3 命中数不合法")
        ok(set(st["by_level"]) == {"本科", "专科"}, "覆盖率须按层次分列")
        ok(not st["unresolved"], "覆盖率扫描出现未解析 token")
    finally:
        con.close()

    # 家长端：分两层；无基线时要显式说明，不能暗示「无限制」
    import parent_report  # noqa: E402
    src = Path(parent_report.__file__).read_text(encoding="utf-8")
    ok("\"physical_baseline\": phys_base" in src, "报告 payload 未挂基线块")
    ok("PHYS_BASELINE_SOURCE" in src and "教学〔2003〕3号" in src, "报告未标国家来源")
    ok("**" not in src.split("PHYS_BASELINE_SOURCE")[1].split("def risk_cards")[0],
       "基线块文案含 Markdown 标记，前端会原样显示")
    html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    ok("pbBlock" in html and "${pbBlock}" in html, "前端未渲染基线块")
    ok("t20030303_79883.html" in html, "前端教育部原件链接须指向具体文件")
    ok("不替代该标准" in html, "基线不可用时须明说不能替代标准")

    print(f"\n{PASS} PASS / {FAIL} FAIL")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
