#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""家长问答未收录问题频次埋点回归（纯逻辑，不依赖活库）——P3-8 守门脚本。

断言覆盖：
  1. 只埋 `none/general`，已收录题不计数，空问句不计数；
  2. 清洗与归一化（礼貌前缀、全半角、标点、控制符、限长）；
  3. 落盘事件字段完整且不含 IP/session/个人隐私字段，追加式 JSONL；
  4. 损坏行容错、按天数/ISO 周过滤、按归一化问句聚簇排序；
  5. 候选台账「数据字段/来源/回答模板」留空待人工核定，不推测不编造；
  6. 写盘失败不影响问答主链路（fail-safe）；
  7. main.py 接口与首页入口接线一致。
"""
from __future__ import annotations

import sys
import tempfile
from datetime import datetime, time, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "webapp"))
import parent_telemetry as T  # noqa: E402

PASS = 0
FAIL = 0


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", msg)


def fake_result(q: str, *, kind: str = "none", matched: bool = False,
                sugs: list[dict] | None = None, **kw) -> dict:
    d = {"question": q, "answer": "暂时没有可核验记录", "matched": matched,
         "source_kind": kind, "matched_by": "general", "citations": [],
         "suggestions": sugs or []}
    d.update(kw)
    return d


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        log = td_path / "nested" / "unmatched.jsonl"
        now = T._local_now()
        wk = T._iso_week(now.date())
        ws = T._week_start(now.date())
        prev_week_day = ws - timedelta(days=1)

        # 1) 埋点范围
        ok(T.should_track(fake_result("学校食堂好不好吃")), "none 类应埋点")
        ok(T.should_track(fake_result("能不能保证上985", kind="general")), "general 类应埋点")
        ok(not T.should_track(fake_result("什么是平行志愿？", kind="rule", matched=True)),
           "已收录规则题不埋点")
        ok(not T.should_track(fake_result("浙江工业大学学费多少？", kind="evidence", matched=True)),
           "已收录证据题不埋点")
        ok(not T.should_track(fake_result("   ")), "空问句不埋点")

        # 2) 清洗与归一化
        ok(T.clean_question("请问\u200b您好\n  宿舍有空调吗？\t") == "请问您好 宿舍有空调吗?",
           "清洗控制符与空白（全角标点归一半角）")
        ok(len(T.clean_question("测" * 500)) == T.MAX_QUESTION, "超长问句限长")
        ok(T.norm_key("请问一下，宿舍有空调吗？") == T.norm_key("我家孩子宿舍有空调吗"),
           "礼貌前缀与标点归一化一致")
        ok(T.norm_key("ＡＢＣ 宿舍") == T.norm_key("abc宿舍"), "全半角归一化一致")

        # 3) 追加落盘与字段完备
        sugs = [{"id": "Q80", "question": "住宿费、生活费预算要准备多少？"}]
        e1 = T.record(fake_result("请问一下，宿舍有空调吗？", suggestions=sugs),
                      path=log, ts=now - timedelta(minutes=10), strict=True)
        e2 = T.record(fake_result("我家孩子宿舍有空调吗", suggestions=sugs),
                      path=log, ts=now - timedelta(minutes=7), strict=True)
        e3 = T.record(fake_result("学校食堂好不好吃", kind="general"),
                      path=log,
                      ts=datetime.combine(prev_week_day, time(12, 0), tzinfo=now.tzinfo),
                      strict=True)
        T.record(fake_result("什么是平行志愿？", kind="rule", matched=True), path=log, strict=True)
        ok(bool(e1 and e2 and e3), "三次未收录提问成功落盘")
        ok(e1["week"] == wk and e1["week_start"] == ws.isoformat(), "ISO 周与周起始日正确")
        ok(e1["qkey"] == e2["qkey"] and e1["qkey"] == T.norm_key("宿舍有空调吗"),
           "同义问法归一化键一致")
        ok(e1["suggestions"] == ["Q80"] and e1["n_citations"] == 0,
           "记录相近建议与出处条数")
        ok(not ({"ip", "session", "user_id", "user_agent", "device"} & set(e1.keys())),
           "埋点不含 IP/session/用户标识")
        ok(len(log.read_text(encoding="utf-8").strip().splitlines()) == 3,
           "已收录题未写入，仅 3 条追加式记录")

        # 4) 损坏行容错 + 过滤
        with log.open("a", encoding="utf-8") as f:
            f.write("{not a json\n")
            f.write("[]\n")
            f.write("\n")
        evs = T.load(log)
        ok(len(evs) == 3, "损坏行/非对象行/空行被安全跳过")
        ok(len(T.load(log, week=wk)) == 2, "按 ISO 周过滤正确")
        ok(len(T.load(log, days=1)) == 2, "按天数过滤正确")
        ok(len(T.load(log, since=now.date().isoformat())) == 2, "按起始日期过滤正确")

        # 5) 聚簇统计 + 候选台账
        s = T.summarize(events=evs, limit=20)
        ok(s["total_events"] == 3 and s["unique_questions"] == 2, "总数与去重问法数正确")
        ok(s["top"][0]["count"] == 2 and s["top"][0]["qkey"] == T.norm_key("宿舍有空调吗"),
           "高频问法按归一化键聚簇并排首位")
        ok(s["by_kind"].get("none") == 2 and s["by_kind"].get("general") == 1,
           "按命中类型计数正确")
        ok(any(x["source_kind"] == "general" for x in s["recent"]), "recent 含最近原始记录")
        led = T.template_candidates(s, week=wk)
        r0 = led["rows"][0]
        ok(led["week"] == wk and len(led["rows"]) == 2, "候选台账周次与行数正确")
        ok(r0["数据字段"] == "" and r0["来源"] == "" and r0["回答模板"] == ""
           and r0["状态"] == "待人工核定", "台账后三列留空待人工核定，不推测不编造")
        ok(r0["相近已收录题号"] == "Q80", "台账保留相近已收录题号供人工参考")

        # 6) 周报落盘（仅统计，不含完整库）+ fail-safe
        rep = T.write_weekly_report(week=wk, path=log, out_path=td_path / "weekly.json")
        ok(set(rep.keys()) == {"week", "summary", "candidate_ledger"}, "周报仅含统计与候选台账")
        ok((td_path / "weekly.json").exists(), "周报文件落盘成功")
        ok(T.record(fake_result("测试失败不影响主链路"), path=td_path) is None,
           "不可写路径下 fail-safe 返回 None 且不抛异常")
        try:
            T.record(fake_result("测试严格模式"), path=td_path, strict=True)
            ok(False, "严格模式应抛异常")
        except OSError:
            ok(True, "严格模式可暴露写盘异常")

    # 7) 接口与界面接线
    main_src = (ROOT / "webapp" / "main.py").read_text(encoding="utf-8")
    idx = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    ok('parent_telemetry.record(out)' in main_src, "问答接口接入埋点")
    ok('/api/parent/unmatched-stats' in main_src and '/api/parent/unmatched-ledger' in main_src
       and 'write_weekly_report' in main_src,
       "统计与候选台账接口已注册且支持按周沉淀")
    ok('id="qa-stat-refresh"' in idx and 'loadQaStats' in idx
       and "unmatched-ledger?save=1" in idx,
       "首页可查询统计并点击生成/沉淀候选台账")
    ok('未收录问题频次' in idx and '数据字段' in idx,
       "首页展示频次入口与台账字段口径")

    print(f"parent_qa_telemetry: PASS {PASS} FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
