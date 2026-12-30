#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""口语化简称校名识别回归（纯逻辑 + 活库可选增强）——P0 守门脚本。

断言覆盖：
  1. 别名只映射活库规范校名，目标校名不存在则丢弃（绝不造校）；
  2. 长名优先、互不重叠、同校去重（「东南大学」里的「南大」不误判南京大学）；
  3. 多义简称刻意不收（海大/交大/南航/山大/湖大/中南/江南/东南）；
  4. 活库实测：浙工大/杭电/浙师大/中量大/宁诺 与多校对比证据链；
  5. 题库 100 标准问题 + 别问法不被短简称误伤。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "webapp"))
import school_aliases as A  # noqa: E402

PASS = 0
FAIL = 0


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", msg)


def main() -> int:
    synth = {
        "浙江大学": "S1", "浙江工业大学": "S2", "杭州电子科技大学": "S3",
        "浙江师范大学": "S4", "南京大学": "S5", "东南大学": "S6",
        "中国计量大学": "S7", "宁波诺丁汉大学": "S8", "东华理工大学": "S9",
        "东华大学": "S10", "浙江大学城市学院": "S11",
    }
    canon = {v: k for k, v in synth.items()}
    aliases = A.build_alias_index(synth, skip_existing=False)
    ok(aliases.get("浙工大") == "S2" and aliases.get("杭电") == "S3"
       and aliases.get("浙师大") == "S4",
       "核心浙江简称映射到正确规范校名")
    ok(aliases.get("南大") == "S5" and aliases.get("中量大") == "S7"
       and aliases.get("宁诺") == "S8",
       "全国高频与中外合作简称映射正确")
    ok(" nonexistent " not in aliases and not any(
        A.CURATED[a] not in synth for a in aliases),
       "目标校名不存在于索引时别名被丢弃")
    small = A.build_alias_index({"浙江大学": "S1"})
    ok(small == {"浙大": "S1"}, "不存在的目标校名不进入别名索引")
    ok(not ({"海大", "交大", "南航", "山大", "湖大", "中南", "江南", "东南"} & set(A.CURATED)),
       "多义简称刻意不收，避免错配")
    ok("上大" in A.AMBIGUOUS and "交大" in A.AMBIGUOUS, "多义简称留档可查")

    def resolve(q: str) -> list[tuple[str, str]]:
        return [(h["matched"], h["canonical"])
                for h in A.resolve_in_question(q, synth, canon)]

    ok(resolve("浙工大和杭电哪个好") == [("浙工大", "浙江工业大学"), ("杭电", "杭州电子科技大学")],
       "多校简称按出现顺序全部识别")
    ok(resolve("东南大学和南大哪个好") == [("东南大学", "东南大学"), ("南大", "南京大学")],
       "长名优先消费，「东南大学」里的「南大」不误判")
    ok(resolve("浙江大学和浙大") == [("浙江大学", "浙江大学")],
       "同校全称与简称去重")
    ok(resolve("浙江大学城市学院和浙大") == [("浙江大学城市学院", "浙江大学城市学院"),
                                            ("浙大", "浙江大学")],
       "更长校名优先于简称，不同学校保留两条")
    ok(resolve("东华理工大学和东华") == [("东华理工大学", "东华理工大学"), ("东华", "东华大学")],
       "「东华」全称优先消费，不误覆盖东华理工大学")
    skip = dict(synth)
    skip["上大"] = "S99"  # 假如库内真有名为「上大」的院校
    ok("上大" not in A.build_alias_index(skip), "库内同名规范校名优先于简称")

    # 题库不被短简称误伤（纯逻辑：逐条扫草案全量问法）
    draft = ROOT / "docs" / "家长问答-题库草案.json"
    if draft.exists():
        d = json.loads(draft.read_text(encoding="utf-8"))
        import info_ai
        names, _ = info_ai.school_index()
        c = info_ai.school_canonicals()
        # Q43 标准题本身问「浙江工业大学是 211 吗」，其别问法用「浙工大」属正确识别
        allowed = {("Q43", "浙工大是 211 吗", "浙工大"),
                   ("Q43", "浙工大什么层次", "浙工大")}
        bad = []
        for it in d["items"]:
            for a in [it["question"]] + list(it["aliases"]):
                for h in A.resolve_in_question(a, names, c):
                    if h["is_alias"] and (it["id"], a, h["matched"]) not in allowed:
                        bad.append((it["id"], a, h["matched"]))
        ok(not bad, f"题库 100 标准题 + 别问法不被简称误伤（异常：{bad[:5]}）")
        ok(A.resolve_in_question("省内上大学好处", names, c) == [],
           "「上大学」不误判为「上大」")

    # 活库实测（CI 无 data/ 时自动跳过，不误报）
    db = ROOT / "data" / "gaokao.db"
    if db.exists():
        import info_ai
        import parent_evidence as E
        import parent_qa as Q
        names, _ = info_ai.school_index()
        c = info_ai.school_canonicals()
        for alias, want in [("浙工大", "浙江工业大学"), ("杭电", "杭州电子科技大学"),
                            ("浙师大", "浙江师范大学"), ("中量大", "中国计量大学"),
                            ("宁诺", "宁波诺丁汉大学"), ("南大", "南京大学")]:
            ok(c.get(names.get(alias, "")) == want, f"活库简称 {alias} → {want}")
        ok(E.find_school("浙工大怎么样")[1] == "浙江工业大学", "单校简称进入 find_school")
        pair = E.find_schools("浙工大和杭电哪个好")
        ok([n for _, n in pair] == ["浙江工业大学", "杭州电子科技大学"],
           "口语多校对比识别到两所真实院校")
        ok(info_ai.detect_intent("浙工大就业率多少")["school"] == "浙江工业大学",
           "信息中心意图识别也支持简称")
        r = Q.answer("浙工大和杭电哪个好", use_ai=False)
        ok(r.get("source_kind") == "evidence"
           and "浙江工业大学" in (r.get("answer") or "")
           and "杭州电子科技大学" in (r.get("answer") or ""),
           "口语多校对比进入证据链且两校信息都出现")
        r2 = Q.answer("浙师大就业率多少", use_ai=False)
        ok(r2.get("source_kind") == "evidence" and "浙江师范大学" in (r2.get("answer") or ""),
           "简称 + 具体主题优先走库内证据，不被通用规则抢答")

    print(f"school_aliases: PASS {PASS} FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
