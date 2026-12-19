"""家长问答助手与提交前清单回归断言。只读。

运行：python tools/test_parent_qa.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))

import parent_qa as Q  # noqa: E402
import service  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}")


def main() -> int:
    r = Q.answer("退档后还能投到第二个志愿吗？")
    ok(r["matched"] and "不会再补投" in r["answer"], "退档规则命中标准答案")
    ok(bool(r["sources"]), "标准答案带来源")

    r2 = Q.answer("620分大概什么位次")
    ok(r2["matched"] and "位次约" in r2["answer"], "分数换算走一分一段表")

    r3 = Q.answer("你们能保证录取吗")
    ok(not r3["matched"] and "暂未收录" in r3["answer"], "未收录问题不编造")

    r4 = Q.answer("就业率和毕业去向落实率是不是一回事？")
    ok("不是一回事" in r4["answer"], "两种就业口径明确区分")

    # 2026-12-19 意图纠偏：门槛词 + 退档词同句出现时，落点应是门槛本身，
    # 不能被泛化的退档规则抢答成「投档机制」。
    r5 = Q.answer("我家孩子色弱，会被退档吗？")
    ok(r5["matched"] and "招生章程的硬条件" in r5["answer"],
       "色弱+退档命中体检组合规则（答硬条件而非补投机制）")
    ok("不会再补投" not in r5["answer"],
       "组合答案不含原退档规则的标志句（确认未被误命中）")

    r6 = Q.answer("退档后还能投到第二个志愿吗？")
    ok(r6["matched"] and "不会再补投" in r6["answer"],
       "纯退档问题仍命中原退档规则（组合规则未误伤）")
    ok("体检" not in r6["answer"], "纯退档答案不混入体检内容")

    # 2026-12-19 意图泛化回归：门槛词 × 退档词，落点应是门槛本身。
    # 每组两条断言：命中门槛答案 + 未被泛化退档规则抢答。
    gate_cases = [
        ("选考科目不符合会被退档吗？", "投档前的资格门槛"),
        ("我家孩子选科不匹配会被退档吗？", "投档前的资格门槛"),
        ("单科成绩不够退档吗？", "单科成绩"),
        ("外语语种不符会被退档吗？", "外语语种"),
        ("学费没交会被退档吗？", "学费与办学性质"),
        ("民办大学学费太贵会被退档吗？", "学费与办学性质"),
    ]
    for question, needle in gate_cases:
        g = Q.answer(question)
        ok(g["matched"] and needle in g["answer"],
           f"{question} 命中对应门槛答案")
        ok("不会再补投" not in g["answer"],
           f"{question} 未被泛化退档规则抢答")

    # 反向：纯门槛问题（不带结果词）仍走原 RULES，不被 COMBO_RULES 误伤。
    for question, needle in [
        ("选考科目要求是什么？", "以当年招生章程"),
        ("这个学校学费多少？", "办学性质、学费和校区"),
    ]:
        p = Q.answer(question)
        ok(p["matched"] and needle in p["answer"],
           f"纯门槛问题仍走原规则：{question}")

    con = service.connect()
    try:
        pid = con.execute("SELECT plan_id FROM vol_plan LIMIT 1").fetchone()[0]
    finally:
        con.close()
    c = Q.final_checklist(pid)
    ok(c["plan_id"] == pid and len(c["checks"]) == 6, "清单逐项齐全")
    ok(any(x["status"] == "attention" for x in c["checks"]),
       "清单如实报出需复核项（不一律通过）")
    ok(all(x["detail"] for x in c["checks"]), "每项都有可核对说明")

    print(f"parent_qa: PASS {PASS} FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
