#!/usr/bin/env python3
"""就业指标「值冲突」逐条审计（只出清单，不写库、不修改候选/数据库）。

输入：`employment_metric_upsert.py --report` 产出的 dry-run JSON（含 conflicts/rejected）。
输出：`data/employment/conflict_audit_20261216.json`，每条给出
    verdict  不可采 / 可采待订正 / 需回原件
    reason   判据（口径词、权威性、业务键错配…）
    evidence 候选原文片段 + 库内值来源/备注

判据优先级（命中即停）：
  1. 候选来自 huaue.com 第三方聚合、库内已 RELINKED 到校方官方 → 不可采
  2. 公式 100% / 子群极值 100% / 趋势下限「均处于…以上」 → 不可采
  3. 分项（性别/民族/生源地/师范生/学院/专业）误标全体或错学历层 → 不可采
  4. region_zhejiang_share 取的是省内就业者的职业/单位分布 → 不可采
  5. further_study_rate 取的是含出国的合计升学率 → 不可采
  6. 其余跨源/同源差异 → 需回原件
人工复核例外表 REVIEW 给出「可采待订正」或「需回原件」的具体条目与理由。

用法：
    python tools/employment_conflict_audit.py
    python tools/employment_conflict_audit.py --report <dryrun.json> --out <list.json>
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import urllib.parse
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
DEFAULT_REPORT = ROOT / "data" / "employment" / "xxgk_second_hop_upsert_dryrun.json"
DEFAULT_OUT = ROOT / "data" / "employment" / "conflict_audit_20261216.json"

# 候选口径错误的硬词（命中即不可采）
FORMULA_100 = re.compile(r"×\s*100(?:\.00)?\s*%|÷毕业生总人数.*×100")
EXTREMUM_100 = re.compile(r"(?:专业|学院|实现的?完全就业).{0,12}100(?:\.00)?%|达到了?100(?:\.00)?%")
TREND_FLOOR = re.compile(r"均处于.{0,10}(?:%|以上)|均超(?:过)?|近三年.{0,20}以上|整体升学率.{0,10}翻了近一番")
SUBGROUP = re.compile(r"男生|女生|男性|女性|汉族|少数民族|师范生|非师范生|生源地|省外生源|"
                      r"省外毕业生|省内毕业生|省内其他地市|各专业|专业就业率|学院|系所|"
                      r"三校生|专升本|四年制|学术型|全日制硕士|专业型研究生")
EMPLOY_STRUCTURE = re.compile(r"就业职业主要为|就业单位主要在|就业行业主要为|主要就业单位")

# 人工复核例外：(school, grad_year, metric_code, value) → (verdict, reason)
# 只收录「候选口径正确且库内值可疑」或「两值都存疑」的条目；其余走规则。
REVIEW: dict[tuple[str, int, str, float], tuple[str, str]] = {
    ("宁波大学", 2025, "graduation_rate", 95.27): (
        "可采待订正",
        "原文「毕业研究生的毕业去向落实率为95.27%」；库内94.45是全校总体值，"
        "落在研究生业务键上属层级错配。研究生层应订正为95.27，须单独走订正流程（本工具不覆盖）。"),
    ("浙江工商大学杭州商学院", 2025, "region_zhejiang_share", 78.43): (
        "可采待订正",
        "原文「学院2025届毕业生较多选择在省内就业（78.43%）」，是明确的总体省内就业占比；"
        "库内44.1标签为「省内就业」但片段指向中部/西部地区，疑似区域分项。须回校方原件确认后订正。"),
    ("浙江理工大学科技与艺术学院", 2024, "further_study_rate", 3.07): (
        "可采待订正",
        "原文「国内升学有101人，国内升学率为3.07%」；库内4.08是出国深造率，"
        "按 further_study_rate=境内升学率的字典口径，库内层级错配。须单独订正。"),
    ("浙江财经大学", 2024, "further_study_rate", 25.21): (
        "需回原件",
        "原文「本科毕业生国内深造人数1030人，国内升学率25.21%」；库内11.87片段指向"
        "『双一流院校占比31.17%』，疑似升学去向分项。候选更接近字典口径，但需回校方原件核实数值归属后订正。"),
    ("浙江财经大学", 2025, "further_study_rate", 22.66): (
        "需回原件",
        "原文「国内深造940人（深造率22.66%）」；库内38.59是深造就读总率（含出国661人）。"
        "候选更接近境内升学口径，但需回原件核实后订正。"),
    ("浙江财经大学", 2024, "graduation_rate", 94.39): (
        "需回原件",
        "库内全体值100.0来自表格合计行，明显伪值；候选94.39是汉族生源分项，同样不可直接采。"
        "须回校方原件重抽总体落实率。"),
    ("浙江财经大学", 2024, "graduation_rate", 90.95): (
        "需回原件",
        "库内全体值100.0为表格合计伪值；候选90.95是少数民族生源分项，不可直接采。须回原件重抽总体值。"),
    ("浙江财经大学", 2024, "graduation_rate", 96.45): (
        "需回原件",
        "库内全体值100.0为表格合计伪值；候选96.45是汉族研究生生源分项，不可直接采。须回原件重抽总体值。"),
    ("浙江树人学院", 2023, "graduation_rate", 92.62): (
        "需回原件",
        "候选来自 huaue 第三方转载，原文「学校2023届毕业生毕业去向落实率为92.62%」；"
        "库内91.69来自校方 zjsru.jysd.com 但值不同。第三方不得顶替官方，须以校方原件重判。"),
    ("嘉兴大学", 2023, "region_zhejiang_share", 80.06): (
        "需回原件",
        "原文「2023届毕业生主要选择在省内就业（80.06%）」为总体值；库内73.46已 [QUARANTINED]（第三方聚合）。"
        "候选同为第三方 huaue 转载，不直接采信；须回校方原件重判。"),
    ("浙江万里学院", 2023, "region_zhejiang_share", 82.0): (
        "需回原件",
        "候选82.0是「近三年均处于82%以上」的趋势下限，不可采；库内82.75已 [QUARANTINED]。"
        "须回校方原件取明确单年总体值。"),
    ("浙江宇翔职业技术学院", 2024, "employment_rate", 97.43): (
        "可采待订正",
        "原文「截至2024年12月26日，我院毕业生就业人数2772人，毕业生就业率达97.43%」为总体就业率；"
        "库内100.0是专业极值。候选来自校方域 www.zjyxxy.com.cn，须单独订正库内值。"),
}


def host(url: str) -> str:
    return (urllib.parse.urlparse(url or "").hostname or "").lower()


def decide(x: dict, db_rows: list[sqlite3.Row]) -> tuple[str, str]:
    key = (x["school"], x["grad_year"], x["metric_code"], float(x["value"]))
    if key in REVIEW:
        return REVIEW[key]
    snip = re.sub(r"\s+", "", x.get("snippet") or "")
    label = x.get("label") or ""
    val = x["value"]
    ch = host(x["source_url"])
    db_official = any((r["source_type"] or "") == "official_school" for r in db_rows)
    db_relinked = any("RELINKED" in (r["note"] or "") for r in db_rows)

    # 1) 第三方转载 vs 校方原件
    if ch == "www.huaue.com" and (db_official or db_relinked):
        return ("不可采", "候选来自 huaue.com 第三方聚合，库内值已挂校方官方原件（RELINKED/official_school）；"
                          "第三方转载不得顶替校方原件（G-19 权威源铁律）。")
    # 2) 公式/极值/趋势下限
    if val == 100.0 and FORMULA_100.search(snip):
        return ("不可采", "候选100.0出自「÷毕业生总人数×100%」的计算公式，不是实测值。")
    if val == 100.0 and EXTREMUM_100.search(snip):
        return ("不可采", "候选100.0出自专业/学院子群极值或「完全就业」表述，不是校级总体。")
    if TREND_FLOOR.search(snip):
        return ("不可采", "候选出自趋势下限（「均处于…以上」「均超过」）或跨年度对比段，不是当年校级实测值。")
    # 3) 分项误标：性别/民族/生源/三校生等是校级总体业务键里不该出现的分项。
    #    注意 scope 也可能写成「本科生」，但片段里的「男生/女生」是性别分项，
    #    不是学历层，照样拒（浙江财经 2024 实测）。
    if SUBGROUP.search(snip):
        m = SUBGROUP.search(snip)
        return ("不可采", f"候选片段含分项词「{m.group(0)}」，属性别/民族/生源/培养类型分项，"
                          f"不能落校级业务键（scope={x['level_scope']}）。")
    if x["metric_code"] == "region_zhejiang_share" and EMPLOY_STRUCTURE.search(snip):
        return ("不可采", "候选取的是「省内就业者」的职业/单位/行业分布占比，不是省内就业总体占比，字段语义不符。")
    if x["metric_code"] == "further_study_rate" and re.search(r"出国|境外|留学|深造就读总率", snip):
        return ("不可采", "候选为含出国/境外的合计深造率，further_study_rate 只收境内升学。")
    if ch == "www.huaue.com":
        return ("不可采", "候选来自 huaue.com 第三方聚合，按 G-19 不可作权威源；库内值保持。")
    # 4) 其它同源差异：片段里若出现与业务键学历层不符的词，判错配
    scope_words = {"本科生": "本科", "专科生": "专科", "研究生": "研究生", "硕士生": "硕士", "博士生": "博士"}
    if x["level_scope"] in scope_words:
        w = scope_words[x["level_scope"]]
        # 只在候选片段明显指向另一个学历层时拒
        others = [v for k, v in scope_words.items() if k != x["level_scope"]]
        near = snip[max(0, snip.find(str(val)) - 60):snip.find(str(val)) + 20]
        if any(o in near and w not in near for o in others):
            return ("不可采", "候选片段指向其它学历层，与业务键学历层错配。")
    return ("需回原件", "同源/跨源值不同，现有证据不足以判定取舍；须以校方原件重抽确认，不写库。")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", default=str(DEFAULT_REPORT))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args()

    payload = json.loads(Path(args.report).read_text(encoding="utf-8"))
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    name2id = {r["name"]: r["school_id"] for r in con.execute(
        "SELECT school_id, name FROM core_school")}

    rows: list[dict] = []
    for x in payload["conflicts"]:
        sid = name2id.get(x["school"])
        db_rows = con.execute(
            "SELECT metric_id, value_num, level_scope, source_type, confidence, note, source_url "
            "FROM ref_employment_metric WHERE school_id=? AND metric_code=? "
            "AND grad_year=? AND level_scope=?",
            (sid, x["metric_code"], x["grad_year"], x["level_scope"])).fetchall()
        verdict, reason = decide(x, db_rows)
        rows.append({
            "school": x["school"], "grad_year": x["grad_year"],
            "metric_code": x["metric_code"], "level_scope": x["level_scope"],
            "candidate_value": x["value"], "kind": x["kind"],
            "db_values": x["db_values"], "db_sources": x["db_sources"],
            "candidate_host": host(x["source_url"]),
            "db_detail": [{"metric_id": r["metric_id"], "value": r["value_num"],
                           "source_type": r["source_type"], "confidence": r["confidence"],
                           "note": r["note"], "source_url": r["source_url"]}
                          for r in db_rows],
            "verdict": verdict, "reason": reason,
            "evidence": (x.get("snippet") or "")[:300],
        })
    # 校验不过单列
    for x in payload["rejected"]:
        rows.append({
            "school": x["school"], "grad_year": x["grad_year"],
            "metric_code": x["metric_code"], "level_scope": x.get("level_scope"),
            "candidate_value": x["value"], "kind": "rejected",
            "db_values": [], "db_sources": [], "candidate_host": host(x.get("source_url")),
            "db_detail": [],
            "verdict": "不可采",
            "reason": f"值域校验拒写：{x.get('reason')}；片段指向「其他就业率」分项，非总体就业率。",
            "evidence": (x.get("snippet") or "")[:300],
        })
    con.close()

    counts = Counter(r["verdict"] for r in rows)
    by_kind = Counter((r["kind"], r["verdict"]) for r in rows)
    out = {
        "generated_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "source_report": str(Path(args.report).relative_to(ROOT)),
        "policy": "只出清单，不写库；可采待订正项须单独走订正流程，本工具绝不覆盖库内值。",
        "summary": {
            "total": len(rows), "by_verdict": dict(counts),
            "by_kind_verdict": {f"{k[0]}/{k[1]}": v for k, v in by_kind.items()},
        },
        "rows": rows,
    }
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"审计 {len(rows)} 条 → {Path(args.out).name}")
    print("  结论", dict(counts))
    for k, v in sorted(by_kind.items()):
        print(f"  {k[0]}/{k[1]}: {v}")
    for r in rows:
        if r["verdict"] != "不可采":
            print(f"  [{r['verdict']}] {r['school']} {r['grad_year']} "
                  f"{r['metric_code']} {r['candidate_value']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
