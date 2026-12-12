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
