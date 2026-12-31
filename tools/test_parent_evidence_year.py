"""家长问答院校证据「按年份识别 + 校方章程原文页」回归测试。只读。

运行：python tools/test_parent_evidence_year.py
"""
from __future__ import annotations

import json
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


def main() -> int:
    # 1) 年份提取：不把分数/位次误当年份，未来年不编造
    ok(E._question_year("2023年浙江师范大学学费是多少") == 2023, "提取明确年份 2023")
    ok(E._question_year("2025年宁波大学招生章程") == 2025, "提取明确年份 2025")
    ok(E._question_year("位次 20260 能上什么学校") is None, "5 位位次不误判为年份")
    ok(E._question_year("620分大概什么位次") is None, "分数不误判为年份")
    ok(E._question_year("2030年浙江师范大学学费") is None, "未来年份不进入年份映射")

    # 2) 校方章程原文台账守卫：全为 .edu.cn 具体文章页，无第三方站
    doc = json.loads((ROOT / "data" / "registry" / "school_charter_originals.json")
                     .read_text(encoding="utf-8"))
    records = doc["records"]
    ok(len(records) >= 25 and len({r["school_id"] for r in records}) >= 12,
       f"校方章程原文台账覆盖充足（{len(records)} 条 / {len({r['school_id'] for r in records})} 所）")
    ok(2021 in {r["year"] for r in records} and {r["year"] for r in records} >= set(range(2021, 2027)),
       "台账覆盖 2021–2026 全部年份")
    ok(all(C.is_official_url(r["url"]) and C.looks_like_article(r["url"])
           and not C.is_third_party_url(r["url"]) and ".edu.cn/" in r["url"]
           for r in records), "台账全部为校方 .edu.cn 具体文章页")
    ok(all(f"{r['year']}年" in r["title"] and "招生章程" in r["title"]
           and r["school_name"] in r["title"] for r in records),
       "台账标题含学校名、年份与招生章程")
    ok(len({(r["school_id"], r["year"]) for r in records}) == len(records),
       "(school_id, year) 唯一")

    # 3) 按 (school_id, year) 精确取原文
    zjnu = "S4133010345"
    markers = {
        2022: "c6885a396203", 2023: "c6885a438121", 2024: "c6885a467849",
        2025: "c6885a518162", 2026: "c6885a554709",
    }
    for y, marker in markers.items():
        c = C.ref_school_charter_original(zjnu, y)
        ok(bool(c) and c["kind"] == "original" and marker in c["source_url"],
           f"浙江师范大学 {y} 年章程原文精确命中 {marker}")
    ok(C.ref_school_charter_original(zjnu, 2020) is None,
       "台账未收录的年份返回 None，不猜 URL")
    c21 = C.ref_school_charter_original(zjnu, 2021)
    ok(bool(c21) and c21["kind"] == "original" and "c6885a359837" in c21["source_url"],
       "2021 年招生章程原文精确命中 c6885a359837")
    ok(C.ref_school_charter_original("S4133010337", 2026) is None,
       "台账未收录的院校返回 None，不伪造原文")

    # 4) 证据层按问题年份取原文 / 如实回落，且绝不引用 dxsbb 第三方站
    cases = [
        ("2022年浙江师范大学学费是多少", "c6885a396203", "2026 年招生章程学费区间", True),
        ("2023年浙江师范大学学费是多少", "c6885a438121", "2026 年招生章程学费区间", True),
        ("2025年浙江师范大学体检要求", "c6885a518162", "招生章程条款", True),
        ("2025年宁波大学学费", "info/1012/3405.htm", "2026 年招生章程学费区间", True),
        ("2025年温州医科大学学费", "info/3159/16881.htm", "2026 年招生章程学费区间", True),
        ("2026年浙江财经大学学费", "info/1075/4746.htm", "2026 年招生章程学费区间", False),
    ]
    for question, marker, title_part, expect_fallback in cases:
        facts = E.gather(question)
        hits = [f for f in facts if title_part in f["title"]]
        ok(bool(hits) and all(marker in (f["source_url"] or "") for f in hits),
           f"「{question}」挂对应年份校方章程原文 {marker}")
        ok(all(("库内无" in f["note"]) == expect_fallback for f in hits),
           f"「{question}」{'如实说明回落并指向当年原文' if expect_fallback else '直接取当年活库数值'}")
        ok(all("dxsbb" not in (f["source_url"] or "") for f in facts),
           f"「{question}」不引用第三方 dxsbb 链接")

    # 4b) 直接索取某年招生章程原文：给出校方当年原文页，且只给链接不编造条款
    for qn, marker in [("2021年浙江师范大学招生章程", "c6885a359837"),
                       ("2025年宁波大学招生章程", "info/1012/3405.htm")]:
        facts = E.gather(qn)
        origs = [f for f in facts if f["table"] == "school_charter_original"]
        ok(len(origs) == 1 and marker in (origs[0]["source_url"] or "")
           and "请点开" in str(origs[0]["value"]),
           f"「{qn}」直接给出校方当年招生章程原文 {marker}")

    # 5) 活库确有当年数值时取当年数值；无校方原文台账时仍如实标官网入口（entry）
    facts = E.gather("2025年温州职业技术大学学费")
    fee = [f for f in facts if "学费区间" in f["title"]]
    ok(bool(fee) and fee[0]["year"] == 2025 and fee[0]["value"] == "6900–20000 元/年",
       f"活库有 2025 学费时取 2025 真实值（实际：{fee[0]['value'] if fee else None}）")
    c = C.make_citation(title=fee[0]["title"], org=fee[0]["org"], url=fee[0]["source_url"])
    ok(c["kind"] == "entry" and "dxsbb" not in (fee[0]["source_url"] or ""),
       "未收录校方章程原文的院校如实标官网入口，不用第三方顶替")

    # 6) 未来年份不编造
    fut = E.gather("2030年浙江师范大学学费")
    ok(all("2030 年" not in f["title"] for f in fut), "未来年份不编造当年数据")

    print(f"parent_evidence_year: PASS {PASS} FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
