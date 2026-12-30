"""家长问答证据的「按年份精确原文」回归测试。只读。

运行：python tools/test_parent_evidence_citations.py

覆盖 2021–2026 分段线、平行投档、招生计划政策与一分一段原文映射，
确保 evidence 层不再用官网入口/栏目页冒充历史年份原文，也不按猜测编 URL。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))

import parent_cite as C  # noqa: E402
import parent_evidence as E  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}")


def is_original(citation: dict | None) -> bool:
    return bool(
        citation
        and citation.get("kind") == "original"
        and citation.get("source_url")
        and C.is_official_url(citation["source_url"])
        and C.looks_like_article(citation["source_url"])
        and not C.is_third_party_url(citation["source_url"])
    )


def main() -> int:
    expected_line = {
        2021: "art_45_6113", 2022: "art_45_6987", 2023: "art_45_6928",
        2024: "art_45_9746", 2025: "art_45_11370", 2026: "art_45_12449",
    }
    expected_admit = {
        2021: "art_45_7191", 2022: "art_45_7186", 2023: "art_45_2052",
        2024: "art_45_9899", 2025: "art_45_11467", 2026: "art_155_12551",
    }
    expected_plan = {
        2021: "art_45_5542", 2022: "art_45_5480", 2023: "art_45_5667",
        2024: "art_45_3194", 2025: "art_45_11110", 2026: "art_45_12293",
    }
    expected_rank = {
        2021: "art_45_7289", 2022: "art_45_6960", 2023: "art_45_6936",
        2024: "art_155_9758", 2025: "art_45_11373", 2026: "art_155_12471",
    }

    for year in range(2021, 2027):
        for label, finder, marker in (
            ("分段线", lambda y=year: C.ref_control_line(y), expected_line[year]),
            ("一段投档", lambda y=year: C.ref_admit_record(y, "一段"), expected_admit[year]),
            ("招生政策", lambda y=year: C.ref_plan_policy(y), expected_plan[year]),
            ("一分一段", lambda y=year: C.ref_score_rank(y), expected_rank[year]),
        ):
            c = finder()
            ok(is_original(c) and marker in (c or {}).get("source_url", ""),
               f"{year} 年{label}原文精确命中 {marker}（实际：{(c or {}).get('source_url')}）")

    ok(C.ref_control_line(1999) is None, "台账无该年份时不推测原文")
    ok(C.ref_admit_record(2023, "不存在批次") is None, "台账无该批次时不硬套原文")
    ok(C.ref_ledger_article_by(dataset="不存在的数据集", year=2026) is None, "未知数据集返回 None")

    # 证据层典型问题：所有出处都应是具体原文页，而不是官网入口。
    cases = [
        ("2021年一段线是多少", ["art_45_6113"]),
        ("2022年浙江普通类分数线", ["art_45_6987"]),
        ("2023年浙江工业大学一段录取位次", ["art_45_5667", "art_45_2052"]),
        ("2024年浙江工业大学计算机录取分数", ["art_45_9899"]),
        ("2025年浙江工业大学招生计划", ["art_45_11110"]),
        ("2023年位次5000能上什么学校", ["art_45_6928", "art_45_2052"]),
        ("位次 5000 能上什么学校", ["art_45_12449", "art_155_12551"]),
        ("计算机专业一段录取位次", ["art_45_12293", "art_155_12551"]),
    ]
    for question, markers in cases:
        facts = E.gather(question)
        cits = [C.make_citation(title=f["title"], org=f["org"], url=f["source_url"],
                                table=f["table"], row_id=f["row_id"]) for f in facts]
        kinds = {c["kind"] for c in cits}
        urls = [c.get("source_url") or "" for c in cits]
        ok(bool(facts) and kinds == {"original"},
           f"「{question}」证据全部为可点开原文（kinds={kinds}，urls={urls}）")
        ok(all(any(m in u for u in urls) for m in markers),
           f"「{question}」原文按年份/主题精确命中 {markers}")

    # 活库无数据的年份不得伪造对应年份的答案或原文。
    future = E.gather("2030年浙江工业大学一段录取位次")
    ftitles = " ".join(f["title"] for f in future)
    ok("2030 年" not in ftitles and "2026 年" in ftitles,
       f"未来年份不编造当年数据，回落到活库最新年（{ftitles}）")

    # _fact 的 source_url 与 parent_cite 三分类口径一致。
    con = E._conn()
    try:
        lines = E._control_line_facts(con, "2021 年一段线")
        ok(len(lines) == 1 and C.make_citation(title=lines[0]["title"], org=lines[0]["org"],
                                                url=lines[0]["source_url"])["kind"] == "original",
           "分段线事实经统一出处判定仍为 original")
    finally:
        con.close()

    print(f"parent_evidence_citations: PASS {PASS} FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
