"""家长问答助手与提交前清单回归断言。只读。

运行：python tools/test_parent_qa.py
"""
from __future__ import annotations

import json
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

    # 2) 题库里每条标准问题（none 类 5 条除外）必须真的命中，且回填 matched_id 就是它自己
    #    （防止「下拉里选了却还提示未收录」）。
    bad = []
    for c in qb["categories"]:
        for it in c["items"]:
            r = Q.answer(it["question"], use_ai=False)
            if Q._BY_ID[it["id"]]["answer_type"] == "none":
                continue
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
    u = Q.answer("学校食堂好不好吃")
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

    # 7) 2026-12-19 出处必须能点开原文（禁止只给网站首页/栏目页充数）：
    #    - 每条出处都有 kind ∈ {original, entry, db}；
    #    - original 必须是官方域的文章/原文页，且不是第三方站；
    #    - entry 只能是官网入口/栏目页（is_entry=True）；
    #    - db 没有 URL 时必须带说明（note），不允许假链接。
    import parent_cite as C  # noqa: E402

    # 规则里存的是 source 定义（dict/REF 字符串），要过一遍构造器才算真实 citation。
    resolved = []
    for rule in list(Q.RULES):
        resolved.extend(Q._citations_from_sources(list(rule[2])))
    for rule in list(Q.COMBO_RULES):
        resolved.extend(Q._citations_from_sources(list(rule[3])))

    ok(all(c.get("kind") in ("original", "entry", "db") for c in resolved),
       f"规则出处全部带三分类 kind（{len(resolved)} 条）")
    orig = [c for c in resolved if c.get("kind") == "original"]
    ok(all(c.get("source_url") and C.is_official_url(c["source_url"])
           and C.looks_like_article(c["source_url"]) for c in orig),
       "原文出处均为官方域文章页（不含首页/栏目页/第三方站）")
    ok(all(not C.is_third_party_url(c.get("source_url") or "") for c in orig),
       "原文出处处无第三方站（dxsbb/软科/公众号等）")
    ent = [c for c in resolved if c.get("kind") == "entry"]
    ok(all(c.get("is_entry") is True and c.get("source_url") and C.is_official_url(c["source_url"])
           for c in ent),
       "官网入口出处均标 is_entry 且为官方域")
    dbs = [c for c in resolved if c.get("kind") == "db"]
    ok(all((not c.get("source_url")) and (c.get("note") or "").strip() for c in dbs),
       "库内记录出处不伪造链接且带说明（note）")

    # 用户吐槽的原句场景：选考要求必须能给出可点开的原文（而不是考试院网站首页）。
    r_xk = Q.answer("选考科目要求是什么？")
    xk_orig = [c for c in r_xk["citations"] if c.get("kind") == "original"]
    ok(bool(xk_orig) and all(C.looks_like_article(c["source_url"]) for c in xk_orig),
       "选考科目要求题目附可点开的原文页")
    ok("官网入口（非原文页）" in index_html and "库内记录" in index_html and "citeKindOf" in index_html,
       "首页出处渲染区分原文/官网入口/库内记录")
    ok("官网入口（非原文页）" in admit_html and "库内记录" in admit_html and "citeKindOf" in admit_html,
       "查询页出处渲染区分原文/官网入口/库内记录")

    # 8) 规则出处必须「按主题精确对应原文」，不能拿军校指南等无关通知顶替普通类规则。
    #    每条 LEDGER:<source_id> 必须在考试院原件台账里有官方文章页。
    topic_originals = [
        ("什么是平行志愿？", "art_45_12576"),                # 热点问答：专业平行志愿/一轮投档/1:1
        ("80个志愿怎么填？", "art_156_12376"),               # 网上填报志愿通知：每段不超过80个
        ("本科线", "art_45_12449"),                          # 各类别分数线公告
        ("位次和分数哪个重要？", "art_155_12471"),           # 成绩分数段表（一分一段）
        ("620分大概什么位次", "art_155_12471"),              # 动态换算直引一分一段表原文
        ("退档后还能投到第二个志愿吗？", "art_45_12576"),    # 热点问答：不能补投
        ("服从调剂是什么意思？", "art_156_12376"),           # 网上填报志愿通知：5×6 传统志愿服从
        ("提前批没录取会影响普通类吗？", "art_156_12376"),    # 网上填报志愿通知：提前录取设置
    ]
    for question, article_marker in topic_originals:
        got = Q.answer(question)
        urls = [c.get("source_url") or "" for c in got.get("citations", [])
                if c.get("kind") == "original"]
        ok(any(article_marker in u for u in urls),
           f"「{question}」原文精确命中 {article_marker}（实际：{urls}）")

    ledger_ids = set()
    for rule in list(Q.RULES) + list(Q.COMBO_RULES):
        src = rule[2] if len(rule) == 3 else rule[3]
        for item in src:
            if isinstance(item, str) and item.startswith("LEDGER:"):
                ledger_ids.add(item[7:])
    led = json.loads((ROOT / "data" / "registry" / "zjzs_source_ledger.json").read_text(encoding="utf-8"))
    by_id = {r["source_id"]: r for r in led.get("records", [])}
    ok(bool(ledger_ids) and all(
        sid in by_id and C.is_official_url(by_id[sid].get("article_url") or "")
        and C.looks_like_article(by_id[sid].get("article_url") or "")
        for sid in ledger_ids),
       f"规则引用的 {len(ledger_ids)} 个台账原文全部登记且为官方文章页")

    # 9) 2026-12-30 全景题库蓝图（100 条基线 + 2026-12-31 周候选人工核定增补 Q115）
    want_cats = {"认识规则": 17, "选校选专业": 19, "填志愿操作": 19,
                 "算账与风险": 19, "生活与去向": 17, "平台使用": 10}
    got_cats = {c["category"]: len(c["items"]) for c in qb["categories"]}
    ok(qb["total"] == 101 and len(Q.QUESTION_BANK) == 101,
       f"题库总计 101 条（实际 {qb['total']}）")
    ok(got_cats == want_cats, f"6 类分布与蓝图一致（实际 {got_cats}）")
    ok(all(it.get("answer_type") in ("rule", "evidence", "none") for it in Q.QUESTION_BANK),
       "answer_type 仅 rule/evidence/none")
    ok(all(5 <= len(it["aliases"]) <= 10 for it in Q.QUESTION_BANK),
       "每条题目 5–10 个别问法")

    norm_keys = [(Q._norm_q(a), it["id"]) for it in Q.QUESTION_BANK for a in it["aliases"]]
    ok(len(set(k for k, _ in norm_keys)) == len(set(norm_keys)),
       "归一化后别名全局唯一（无跨题撞车）")

    allowed_auth = {"AUTH-ZJZS-001", "AUTH-ZJGOV-001", "AUTH-MOE-001", "AUTH-CHSI-001",
                    "AUTH-CHSI-CATALOG-001", "AUTH-EDU-SCHOOL-001", "AUTH-ZJEDU-001",
                    "AUTH-MOE-VOC-CATALOG-001", "AUTH-ZJZS-LINKS-001"}
    bad_sources = [s for it in Q.QUESTION_BANK for s in it["sources"]
                   if s.startswith("AUTH-") and s not in allowed_auth]
    ok(not bad_sources, f"所有 AUTH-* 出处均在权威源白名单内（异常：{bad_sources}）")

    mapped_ids = set(Q._RULE_QID.values()) | set(Q._COMBO_QID.values())
    ok(all(it["id"] in mapped_ids for it in Q.QUESTION_BANK if it["answer_type"] == "rule"),
       "全部 rule 类题目有显式规则映射")

    bad_std_alias = []
    for it in Q.QUESTION_BANK:
        want = it["answer_type"] != "none"
        for phrase in [it["question"]] + list(it["aliases"]):
            r = Q.answer(phrase, use_ai=False)
            if bool(r["matched"]) != want or (want and r.get("matched_id") != it["id"]):
                bad_std_alias.append((it["id"], phrase, r.get("matched"), r.get("matched_id")))
            if r.get("matched_by") not in ("alias", "rule", "evidence", "dynamic", "general"):
                bad_std_alias.append((it["id"], phrase, "bad matched_by", r.get("matched_by")))
    ok(not bad_std_alias, f"101 条标准问题 + 全部别问法路由正确（异常 {len(bad_std_alias)} 条：{bad_std_alias[:5]}）")

    none_ids = [it["id"] for it in Q.QUESTION_BANK if it["answer_type"] == "none"]
    ok(none_ids == ["Q80", "Q91", "Q97", "Q103", "Q105"],
       f"none 类 5 条保持未收录（实际 {none_ids}）")
    bad_none = []
    for qid in none_ids:
        r = Q.answer(Q._BY_ID[qid]["question"], use_ai=False)
        if r["matched"] or not r.get("suggestions") or not any(
                w in r["answer"] for w in ("暂未收录", "库内暂无", "没有")) or not r["citations"]:
            bad_none.append(qid)
    ok(not bad_none, f"none 类如实未收录且带权威出处与引导（异常：{bad_none}）")

    ev_ids = [it["id"] for it in Q.QUESTION_BANK if it["answer_type"] == "evidence"]
    bad_ev = [qid for qid in ev_ids
              if Q.answer(Q._BY_ID[qid]["question"], use_ai=False).get("source_kind") != "evidence"]
    ok(len(ev_ids) == 20 and not bad_ev,
       f"20 条 evidence 类全部走证据链（异常：{bad_ev}）")

    ok("常见问法" in index_html and "/api/parent/questions" in index_html,
       "首页从题库接口渲染 6 类分类并展示常见问法提示")

    # 10) 2026-W53 未收录候选人工核定闭环（问题 → 数据字段 → 来源 → 回答模板）
    import parent_telemetry as T  # noqa: E402
    import parent_ai as A  # noqa: E402
    closed = [
        ("请问宿舍有空调吗", "Q97", "none"),
        ("我家孩子宿舍有空调吗", "Q97", "none"),
        ("学校食堂好不好吃吗", "Q91", "none"),
        ("能不能保证上985", "Q115", "rule"),
    ]
    for question, qid, kind in closed:
        r = Q.answer(question, use_ai=False)
        ok(r.get("matched_id") == qid and r.get("source_kind") == kind,
           f"周候选「{question}」核定路由到 {qid}（kind={kind}）")
    r115 = Q.answer("能不能保证上985", use_ai=False)
    ok("相对把握度" in r115["answer"] and not any(w in r115["answer"] for w in A.PROHIBITED),
       "Q115 明确否认包录承诺且只用「相对把握度」")
    ok(all(c.get("kind") == "original" for c in r115["citations"]),
       "Q115 出处全部为可点开考试院/教育部原文")

    reviews = T.load_reviews()
    fake_events = [T.build_event({"question": q, "source_kind": "none", "matched": False})
                   for q, _, _ in closed]
    led = T.template_candidates(T.summarize(events=fake_events), week="2026-W53", reviews=reviews)
    by_qkey = {row["归一化问句"]: row for row in led["rows"]}
    for question, qid, _kind in closed:
        k = T.norm_key(question)
        row = by_qkey.get(k)
        ok(bool(row) and row.get("核定题号") == qid and row.get("状态") == "已核定"
           and row["数据字段"] and row["来源"] and row["回答模板"],
           f"人工核定台账回填 {qid} 的数据字段/来源/回答模板（{k}）")
    ok("核定题号" in index_html and "parent_qa_review.json" in index_html,
       "首页台账展示核定题号与状态并说明核定文件")

    print(f"parent_qa: PASS {PASS} FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
