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

    # 2026-12-29：已收录问题清单（界面分类下拉 + 关键词引导）。
    # 1) 题库结构完整、id 唯一、分类非空。
    qb = Q.questions()
    ok(qb["total"] == len(Q.QUESTION_BANK) and qb["total"] >= 20,
       f"题库总数与清单一致（{qb['total']} 条）")
    ok(len(qb["categories"]) >= 4, f"题库按分类组织（{len(qb['categories'])} 类）")
    ids = [it["id"] for c in qb["categories"] for it in c["items"]]
    ok(len(ids) == len(set(ids)), "问题 id 唯一")
    ok(all(c["category"] and c["items"] for c in qb["categories"]), "每个分类都有问题")
    ok(all(it["question"] and it["hints"] for c in qb["categories"] for it in c["items"]),
       "每条问题都有题干与关键词提示")

    # 2) 题库里每条标准问题都必须真的命中，且回填 matched_id 就是它自己
    #    （防止「下拉里选了却还提示未收录」）。
    bad = []
    for c in qb["categories"]:
        for it in c["items"]:
            r = Q.answer(it["question"])
            if not (r["matched"] and r.get("matched_id") == it["id"] and r["sources"]):
                bad.append((it["id"], r.get("matched_id"), r["matched"]))
    ok(not bad, f"题库全部命中且回填正确（未命中：{bad}）")

    # 3) 每条 RULES / COMBO_RULES 都有显式标准问题映射（防规则新增后界面回填丢失）。
    ok(set(Q._RULE_QID) == {r[0] for r in Q.RULES}, "RULES 全部有标准问题映射")
    ok(set(Q._COMBO_QID) == {r[0] for r in Q.COMBO_RULES}, "COMBO_RULES 全部有标准问题映射")
    ok(all(qid in Q._BY_ID for qid in list(Q._RULE_QID.values()) + list(Q._COMBO_QID.values())),
       "映射指向的问题 id 都存在")

    # 4) 新增的高频规则：平行志愿 / 80 志愿 / 滑档 / 位次→分数
    for question, needle in [
        ("什么是平行志愿？", "1 校 1 专业"),
        ("80个志愿怎么填？", "最多可填 80 个"),
        ("什么情况下会滑档？", "滑档"),
        ("位次 5800 名大概多少分？", "分数约"),
    ]:
        g = Q.answer(question)
        ok(g["matched"] and needle in g["answer"], f"新增高频规则命中：{question}")

    # 5) 未收录时不编造，但给出相近标准问题（关键词引导），且建议项点进去必须能命中。
    u = Q.answer("学校在哪个城市")
    ok(not u["matched"] and "暂未收录" in u["answer"], "未收录仍如实说明不猜测")
    ok(isinstance(u.get("suggestions"), list) and len(u["suggestions"]) > 0,
       "未收录时给出相近标准问题建议")
    ok(all("question" in s and "id" in s and "category" in s for s in u["suggestions"]),
       "建议项字段完整")
    ok(all(Q.answer(s["question"])["matched"] for s in u["suggestions"]),
       "建议项点进去全部能命中")

    # 6) 界面入口（产品铁律：分类下拉 + 建议按钮必须在界面里可操作）。
    index_html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    ok('id="qa-cat"' in index_html and 'id="qa-qsel"' in index_html,
       "首页家长问答有分类/问题下拉")
    ok("/api/parent/questions" in index_html, "首页调用标准问题清单接口")
    ok("qa-sug" in index_html, "首页未收录时渲染可点击建议")
    admit_html = (ROOT / "webapp" / "static" / "admit_history.html").read_text(encoding="utf-8")
    ok("sugq" in admit_html and "/api/parent/qa" in admit_html,
       "查询页 AI 辅助回答同样有建议引导")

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
