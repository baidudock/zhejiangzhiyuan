#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""近两届（2024/2025）「早期发现路径」已入库就业指标的口径审计（只读干跑）。

背景（2026-12-31）：
  `tools/employment_regate_cached.py` 对 60 份 `status=ok` 且 `gate_kept` 为空
  （txt 已落盘）的报告补过口径闸后，发现库内由早期 G-19 路径写入的 148 行中，
  只有 29 行能过现行闸门（含 18 条 kept + 同值覆盖），其余 119 行按现行口径
  判定存在问题：初次/离校快照、分项/子群、表格串列伪值、市域占比冒充留浙、
  层次错配、以及闸门误伤（原文明确是总体值却被限定语/伪值模式拦下）。

本脚本按「自动闸门结论 + 人工复核覆盖表」把 148 行分四桶：
  OK   过闸（含 10 行此前已隔离的 [QUARANTINED] 不计入 ACTIVE）
  A    建议隔离：明确口径违规（非年终/分项/伪值/市域占比/子群极值/层次错配）
  B    闸门误伤、库内值有效：保留不改
  C    需订正或补标注（层次订正 / 指标语义订正 / 方案B 带 caliber_tag 放行）
  U    未定：既不在 kept/dropped 复现、也无人工结论

只读：不写库。A 桶输出为「待拍板隔离清单」（JSON），拍板后由隔离脚本
（confidence→low + note 前缀 [QUARANTINED]，可回滚）另行执行。

用法：
  python tools/employment_regate_db_audit.py            # 干跑 + 写报告
  python tools/employment_regate_db_audit.py --md       # 同时写人读清单
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
EMP = ROOT / "data" / "employment"
DB = ROOT / "data" / "gaokao.db"
STATUS = EMP / "employment_report_status.json"
OUT = EMP / "regate_db_audit_20261231.json"
OUT_MD = EMP / "regate_db_audit_20261231.md"

# 人工复核覆盖表：metric_id -> (桶, 结论)
# B=闸门误伤/值有效保留；C=需订正或补标注；A=未复现但明确违规（补自动结论）
OVERRIDE: dict[int, tuple[str, str]] = {
    # ---- B：原文明确为总体/对应层次的正确口径，闸门模式误伤 ----
    30: ("B", "原文「考研录取355人，专升本221人，升学率为16.49%」与2025已采14.54同构（含专升本），限定语误伤"),
    62: ("B", "原文「毕业本科生1299人境内升学，升学率30.75%」，本科生境内升学率语义正确"),
    71: ("B", "宁波大学2025 本科生 93.78%，原文明确本科毕业生落实率，无截止非年终表述"),
    74: ("B", "原文「截至12月31日…毕业去向落实率为95.92%」，年终口径，闸门缺显式标记误伤"),
    75: ("B", "原文「其中国内升学14.55%，出国出境2.76%」，总体出国率语义正确"),
    91: ("B", "原文「国内升学20.88%，境外升学0.04%」，总体境外升学率（2人），伪值模式误伤"),
    133: ("B", "原文「共有733人选择国内升学深造，升学率为20.61%」，总体境内升学率"),
    210: ("B", "原文「学校2024届毕业生毕业去向落实率为98.41%」，总体值，限定语误伤"),
    211: ("B", "原文「2024届毕业生选择在浙江省内就业的占比为91.06%」，总体留浙占比"),
    212: ("B", "原文「2025届专科毕业生…823人选择国内升学，升学率为27.00%」，专科生层次明确"),
    213: ("B", "原文「2025届本科毕业生…58人选择国内升学，升学率为4.03%」，本科生层次明确"),
    221: ("B", "原文「本科毕业生出国（境）485人，出国（境）深造率为11.87%」，本科生出国率语义正确"),
    227: ("B", "原文「本科毕业生出国（境）661人，出国（境）深造率为15.93%」，本科生出国率语义正确"),
    228: ("B", "原文「本科毕业生…浙江省内就业占比达81.26%（1709人）」，本科生留浙占比语义正确"),
    301: ("B", "湖州师范2024 专科毕业生毕业去向落实率93.10%，报告年终口径，分学历值有效"),
    303: ("B", "湖州师范2024 硕士研究生毕业去向落实率95.76%，年终口径，分学历值有效"),
    306: ("B", "原文「就业地区分布，省内就业76.04%」，总体留浙占比，伪值模式误伤"),
    316: ("B", "原文「截至2025年12月30日…95.60%」，年终快照（12/30），非初次口径"),
    317: ("B", "原文「留在浙江省内就业人数较多（78.58%）」，总体留浙占比（报告截止12/30年终）"),
    347: ("B", "原文「浙江省内就业比例最高，达57.84%」，本科生留浙占比语义正确"),
    360: ("B", "原文「我校24届毕业生6389人…总体就业去向落实率为94.79%」，总体值，限定语误伤"),
    361: ("B", "原文「学校2024届毕业生总体毕业去向落实率为95.18%」，总体值，性别标签误伤"),
    363: ("B", "原文「学校2024届主要选择在浙江省内就业（80.23%）」，总体留浙占比，伪值模式误伤"),
    375: ("B", "原文「学校2025届主要选择在浙江省内就业（85.57%）」，总体留浙占比，伪值模式误伤"),
    # ---- C：需订正或补标注 ----
    130: ("C", "错抽男生分项：原文「截止2024-12-31…总体落实率为95.47%，其中男生95.10%」；库内应为总体 95.47，建议订正（同值替换）"),
    132: ("C", "错抽男生分项：原文「截至2025-12-31…总体落实率为95.84%，其中男生94.87%」；库内应为总体 95.84，建议订正（同值替换）"),
    63: ("C", "层次错配：19.04% 是「整体境内升学率」，被标为硕士生（硕士生境内升学 174人/5.09%）；建议订正 level_scope→全体"),
    67: ("C", "层次错配：77.24% 是「毕业本科生」省内就业占比（原文 本科77.24/研究生70.59），建议订正→本科生"),
    84: ("C", "层次错配：84.95% 是「本科」省内就业占比（原文 本科84.95/专科82.21），建议订正→本科生"),
    108: ("C", "层次错配：21.20% 是「普通本科」升学率（原文 普本21.20/专升本6.38/硕士4.63），建议订正→本科生"),
    111: ("C", "层次错配：93.68% 是「普通本科」落实率（原文 普本93.68/专升本94.03/硕士95.37），建议订正→本科生"),
    113: ("C", "层次错配：75.97% 是「普通本科」省内就业（原文 普本75.97/专升本93.02/硕士72.45），建议订正→本科生"),
    69: ("C", "语义待核：23.00% 出自去向构成「单位就业62.54%+升学23.00%+自由8.43%+创业0.48%=94.45%」，疑为境内外升学合计，非境内升学率"),
    345: ("C", "语义订正：就业率90.61% 含继续升学75.15%，实为「毕业去向落实率」，employment_rate 码语义不符；建议订正 graduation_rate 或隔离"),
    346: ("C", "语义订正：原文「硕士毕业生落实毕业去向人数62人…就业率为81.58%」，实为落实率；建议订正 graduation_rate 或隔离"),
    376: ("C", "语义订正：2025 本科生 87.88% 同含升学，实为落实率；建议订正 graduation_rate 或隔离"),
    114: ("C", "境内升学率17.80%语义正确，但报告统计截止12/01；按方案B可带 caliber_tag=离校快照(12/1) 放行，现缺标注"),
    274: ("C", "境内升学率5.67%语义正确，但报告统计截止12/01；按方案B可带标注放行，现缺标注"),
    355: ("C", "境内升学率11.15%语义正确，但报告数据截止8/31；按方案B可带标注放行，现缺标注"),
    367: ("C", "境内升学率20.66%语义正确，但报告数据截止8/31；按方案B可带标注放行，现缺标注"),
    378: ("C", "境内升学率10.11%语义正确，但报告数据截止12/01；按方案B可带标注放行，现缺标注"),
    309: ("C", "专科毕业生升学59.47%语义与已采口径一致，但报告截止8/31；按方案B可带标注放行，现缺标注"),
    # ---- A：未在重抽候选中复现，但原文明确违规 ----
    31: ("A", "丽水学院2024 专科 93.47%：原文为「初次」毕业去向落实率"),
    33: ("A", "丽水学院2024 本科 93.50%：原文为「初次」毕业去向落实率"),
    37: ("A", "丽水学院2025 专科 93.51%：原文为「初次」毕业去向落实率"),
    39: ("A", "丽水学院2025 本科 92.79%：原文为「初次」毕业去向落实率"),
    64: ("A", "宁波大学2024 全体 96.54%：原文「截至2024年10月31日」，非年终"),
    65: ("A", "宁波大学2024 本科 95.95%：截至10月31日，非年终"),
    66: ("A", "宁波大学2024 研究生 97.24%：截至10月31日，非年终"),
    81: ("A", "宁波财经学院2024 专科 96.08%：原文「截至2024年11月28日」，非年终"),
    83: ("A", "宁波财经学院2024 本科 96.12%：截至11月28日，非年终"),
    110: ("A", "浙江万里学院2024 本科 100.0%：原文是「各专业落实率最高的专业…（均为100.00%）」，专业层面极值"),
    161: ("A", "浙江工商大学杭州商学院2025 全体 93.25%：原文「截至2025年08月31日」，初次"),
    163: ("A", "浙江师范大学行知学院2024 全体 100.0%：原文是「各专业去向落实率高的专业为产品设计（100.00%）」，专业层面极值"),
    193: ("A", "浙江理工大学2025 本科 96.46%：原文「截至2025年12月10日」，非年终"),
    194: ("A", "浙江理工大学2025 研究生 97.91%：截至12月10日，非年终"),
    276: ("A", "温州科技职业学院2025 就业率 99.38%：原文是「就业率最高的学院是智慧农业工程学院99.38%」，学院层面极值"),
    305: ("A", "湖州师范学院2024 硕士生留浙 100.0%：子群极值 100%"),
    312: ("A", "绍兴文理学院2024 专科 99.78%：原文为「初次」毕业去向落实率"),
    314: ("A", "绍兴文理学院2024 本科 94.57%：原文为「初次」毕业去向落实率"),
}


# 待拍板放行清单：原文显式年终/总体值、但被闸门模式误伤（未入库或库内为错抽分项）
PENDING_RELEASE: list[dict] = [
    {"school": "浙江农林大学暨阳学院", "grad_year": 2024, "metric_code": "graduation_rate",
     "level_scope": "全体", "value": 95.47, "action": "订正替换 metric 130（库内 95.10 系男生分项）",
     "evidence": "截止2024年12月31日，2024届毕业生落实率为95.47%，其中男生95.10%"},
    {"school": "浙江农林大学暨阳学院", "grad_year": 2025, "metric_code": "graduation_rate",
     "level_scope": "全体", "value": 95.84, "action": "订正替换 metric 132（库内 94.87 系男生分项）",
     "evidence": "截至2025年12月31日，2025届毕业生落实率为95.84%，其中男生94.87%"},
    {"school": "苏州工业职业技术学院", "grad_year": 2025, "metric_code": "graduation_rate",
     "level_scope": "全体", "value": 96.34, "action": "新增（闸门「表格串列伪值」误伤）",
     "evidence": "2025届毕业生的年终毕业去向落实率为96.34%（同报告初次 92.49% 已拒收）"},
    {"school": "江苏大学", "grad_year": 2025, "metric_code": "graduation_rate",
     "level_scope": "全体", "value": 93.82, "action": "新增（原文显式「年终」，日期12-15，候选未抽到）",
     "evidence": "2.年终毕业去向落实率 截至2025年12月15日，2025届毕业生年终总毕业去向落实率为93.82%"},
    {"school": "上海工艺美术职业学院", "grad_year": 2025, "metric_code": "graduation_rate",
     "level_scope": "全体", "value": 95.41, "action": "新增（闸门「表格串列伪值」误伤）",
     "evidence": "2025届毕业生总体毕业去向落实率为95.41%（无截止非年终表述）"},
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--md", action="store_true")
    args = ap.parse_args()

    from employment_report_import import extract_candidates
    from employment_discovered_extract import apply_gate, apply_strict_gate

    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    targets = [s for s in statuses if s.get("gate_rerun") == "employment_regate_cached.py@2026-12-31"]
    print(f"补闸目标报告 {len(targets)} 份")

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    name_of = {r["school_id"]: r["name"] for r in con.execute("SELECT school_id, name FROM core_school")}

    buckets: dict[str, list[dict]] = {"OK": [], "A": [], "B": [], "C": [], "U": []}
    for rec in targets:
        text = Path(rec["txt_path"]).read_text(encoding="utf-8")
        flat = re.sub(r"\s+", "", text)
        src = rec.get("pdf_url") or rec.get("official_url") or ""
        raw: list[dict] = []
        extract_candidates(text, rec, rec.get("grad_year"), src, rec.get("title") or "", raw)
        k1, d1 = apply_gate(raw, flat)
        kept, d2 = apply_strict_gate(k1, flat)
        dropped = d1 + d2
        for r in con.execute("SELECT * FROM ref_employment_metric WHERE source_url=?", (src,)).fetchall():
            note = r["note"] or ""
            item = {"metric_id": r["metric_id"], "school": rec["school"], "grad_year": r["grad_year"],
                    "metric_code": r["metric_code"], "level_scope": r["level_scope"],
                    "value": r["value_num"], "confidence": r["confidence"],
                    "note_head": note[:90]}
            if note.startswith("[QUARANTINED]") or r["confidence"] == "low":
                buckets["OK"].append({**item, "verdict": "已隔离（历史）"})
                continue
            ov = OVERRIDE.get(r["metric_id"])
            if ov:
                buckets[ov[0]].append({**item, "verdict": ov[1]})
                continue

            def hit(lst: list[dict]) -> dict | None:
                return next((x for x in lst if x["metric_code"] == r["metric_code"]
                             and x.get("level_scope") == r["level_scope"]
                             and abs(float(x["value"]) - float(r["value_num"])) < 0.02), None)

            if hit(kept):
                buckets["OK"].append({**item, "verdict": "过闸"})
            elif hit(dropped):
                buckets["A"].append({**item, "verdict": "闸门拒收：" + (hit(dropped).get("gate") or "")})
            else:
                buckets["U"].append({**item, "verdict": "未复现且无人工结论"})

    tot = sum(len(v) for v in buckets.values())
    print(f"审计行 {tot}：" + " / ".join(f"{k}={len(v)}" for k, v in buckets.items()))
    by_reason = Counter(x["verdict"].split("：")[0] for x in buckets["A"])
    for k, v in by_reason.most_common():
        print(f"  A {v:>3}  {k}")

    OUT.write_text(json.dumps({
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_reports": len(targets),
        "total_rows": tot,
        "counts": {k: len(v) for k, v in buckets.items()},
        "buckets": buckets,
        "pending_release": PENDING_RELEASE,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"报告：{OUT.relative_to(ROOT)}")

    if args.md:
        lines = ["# 近两届就业指标库内口径审计（2026-12-31）", "",
                 f"来源：{len(targets)} 份 2024/2025 届就业年报（早期发现路径，gate_kept 原为空）已入库行 {tot} 条。", "",
                 "| 桶 | 行数 | 含义 |", "|---|---|---|",
                 f"| OK | {len(buckets['OK'])} | 过闸或历史已隔离 |",
                 f"| A | {len(buckets['A'])} | 建议隔离（口径违规，待拍板） |",
                 f"| B | {len(buckets['B'])} | 闸门误伤、值有效，保留 |",
                 f"| C | {len(buckets['C'])} | 需订正/补标注 |",
                 f"| U | {len(buckets['U'])} | 未定 |", ""]
        for key, title in (("A", "A 桶：建议隔离（待拍板）"), ("C", "C 桶：需订正/补标注"), ("B", "B 桶：保留（闸门误伤）")):
            lines += [f"## {title}", "", "| metric_id | 学校 | 届 | 指标 | 层次 | 值 | 结论 |", "|---|---|---|---|---|---|---|"]
            for x in sorted(buckets[key], key=lambda y: y["metric_id"]):
                lines.append(f"| {x['metric_id']} | {x['school']} | {x['grad_year']} | {x['metric_code']} | "
                             f"{x['level_scope']} | {x['value']} | {x['verdict']} |")
            lines.append("")
        OUT_MD.write_text("\n".join(lines), encoding="utf-8")
        print(f"人读清单：{OUT_MD.relative_to(ROOT)}")
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
