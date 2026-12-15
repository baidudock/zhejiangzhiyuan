"""章程学费抽取回归（G-05 学费扩面，2026-12-13）。

守四个**真实踩过的坑**，全部来自实际章程原文，不是构造样例：

  ① 人大「住宿费为每学年2200元」被当成学费
     —— 形态「每学年N元」若无语境闸门，住宿费/奖学金会一并收进来。
  ② 盐城幼师「学费标准…文科类专业4700元；工科类专业5300元」只取到 4700
     —— 用「金额前后 N 字窗口有没有学费二字」判定时，5300 的窗口里
        已经被 4700 挤出「学费」，后续 4800/6200/6800/19800 全丢。
        必须改成「向前找**最近**的标签」。
  ③ 北服「广告学、传播学、工商管理…」一格多专业共用一个学费
     —— 不拆开则整串永远匹配不到 core_program 的单专业名。
  ④ 北大方正表头「序号 | 专业代码 | 专业名称 | 学费」
     —— 只写「含专业」会把「专业代码」当专业名列，抽出来全是 510203。

跑法：python tools/test_charter_fee_extract.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "etl"))

import charter_fee_prose as fp          # noqa: E402
import charter_fee_table as cf          # noqa: E402

PASS = FAIL = 0


def ok(cond, msg):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {msg}")
    else:
        FAIL += 1
        print(f"  FAIL {msg}")


def _html(body: str) -> str:
    return f"<html><body>{body}</body></html>"


print("[1] 散文·形态 B「每学年N元」必须过最近标签闸门（人大住宿费 2200 不得入）")
renmin = _html(
    "<p>第二十五条 学费标准：外语类专业每学年6000元，艺术类专业每学年10000元，"
    "中法学院相关专业为每学年70000元，其他专业均为每学年5000元。"
    "住宿费标准：中关村校区、通州校区根据住宿条件的不同收取不同标准的住宿费用，"
    "为每学年650~1200元。苏州校区学生住宿费为每学年2200元。</p>"
)
vals = fp.extract_amounts(renmin)
ok(vals == [5000, 6000, 10000, 70000], f"人大学费 = {vals}（期望 [5000,6000,10000,70000]）")
ok(2200 not in vals, "住宿费 2200 未被当成学费")

print("\n[2] 散文·裸数字：同一句里连续多档必须全部取到（盐城幼师）")
yancheng = _html(
    "<p>第二十一条 根据江苏省物价局印发的《关于公办高等学校学费标准等有关问题的通知》"
    "按学年收取费用（币种：人民币） 文科类专业 4700元；工科类专业 5300元；"
    "体育类专业 4800元；艺术类专业 6800元；医药卫生类专业 6200元；"
    "中外合作办学专业19800元。</p>"
)
vals = fp.extract_amounts(yancheng)
ok(vals == [4700, 4800, 5300, 6200, 6800, 19800], f"盐城幼师六档 = {vals}")

print("\n[3] 散文·「每生每学年N元」逐专业列举（长春师范高专，4500 是真值）")
changchun = _html(
    "<p>第二章 收费标准 第五条 学费收取标准 专科专业："
    "1.学前教育专业：每生每学年5100元 2.学前教育（中外合作办学）专业：每生每学年18000元 "
    "5.青少年工作与管理专业：每生每学年4500元 6.农村电子商务专业：每生每学年4300元</p>"
)
vals = fp.extract_amounts(changchun)
ok(vals == [4300, 4500, 5100, 18000], f"长春师范 = {vals}")
ok(4500 in vals, "4500（青少年工作与管理）被保留")

print("\n[4] 散文·无学费语境时一律不取（宁可漏）")
no_ctx = _html("<p>学校设立奖学金 10000元，助学金 3000元，住宿费 1200元。</p>")
ok(fp.extract_amounts(no_ctx) == [], "无「学费」标签 → 空")

print("\n[5] 表格·一格多专业必须拆开（北服）")
beifu = _html(
    "<table>"
    "<tr><td>专业名称（层次：本科）</td><td>学费(元/年)</td></tr>"
    "<tr><td>广告学、传播学、工商管理</td><td>4200</td></tr>"
    "<tr><td>服装设计与工程、工业设计</td><td>4600</td></tr>"
    "<tr><td>服装与服饰设计、产品设计</td><td>10000</td></tr>"
    "</table>"
)
rows = cf.extract_fee_rows(beifu)
names = [r["major_name"] for r in rows]
ok(names == ["广告学", "传播学", "工商管理", "服装设计与工程", "工业设计",
             "服装与服饰设计", "产品设计"], f"拆分结果 = {names}")
ok(all(r["fee_lo"] == 4200 for r in rows[:3]), "前三行学费 4200")

print("\n[6] 表格·「专业代码」不得被当成专业名列（北大方正）")
fangzheng = _html(
    "<table>"
    "<tr><td>序号</td><td>专业代码</td><td>专业名称</td><td>学费（元/学年）</td></tr>"
    "<tr><td>1</td><td>510203</td><td>软件技术</td><td>19800</td></tr>"
    "<tr><td>2</td><td>510202</td><td>计算机网络技术</td><td>19800</td></tr>"
    "</table>"
)
rows = cf.extract_fee_rows(fangzheng)
ok([r["major_name"] for r in rows] == ["软件技术", "计算机网络技术"],
   f"专业名 = {[r['major_name'] for r in rows]}")

print("\n[7] 表格·一格两个价（师范/非师范）取区间")
span = _html(
    "<table>"
    "<tr><td>学院名称</td><td>招生专业</td><td>学费标准（元/年）</td></tr>"
    "<tr><td>地理学院</td><td>地理科学（师范或非师范）</td><td>4000（师范）4500（非师范）</td></tr>"
    "<tr><td>法学院</td><td>法学</td><td>5000</td></tr>"
    "</table>"
)
rows = cf.extract_fee_rows(span)
ok(len(rows) == 2 and rows[0]["fee_lo"] == 4000 and rows[0]["fee_hi"] == 4500,
   f"区间行 = {rows}")
lo, hi = cf.school_fee_range(rows)
ok((lo, hi) == (4000, 5000), f"校级区间 = {lo}-{hi}")

print("\n[8] 表格·无「学费」表头 → 整表放弃（不猜列）")
other = _html(
    "<table>"
    "<tr><td>专业名称</td><td>招生人数</td></tr>"
    "<tr><td>法学</td><td>60</td></tr>"
    "<tr><td>会计学</td><td>40</td></tr>"
    "</table>"
)
ok(cf.extract_fee_rows(other) == [], "非费用表 → 空")

print("\n[9] 金额区间过滤：<2000 / >300000 一律不取")
edge = _html("<p>学费：住宿费 1500元；学费标准 5000元；境外学习 320000元/年。</p>")
vals = fp.extract_amounts(edge)
ok(1500 not in vals, "1500 被剔除")
ok(320000 not in vals, "320000 被剔除")
ok(5000 in vals, "5000 保留")

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
