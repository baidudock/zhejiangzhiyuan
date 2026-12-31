#!/usr/bin/env python3
"""就业报告「已抽文本但未过口径闸门」条目的补闸（只补台账，不写库）。

背景（2026-12-31）：
  近两届（2024/2025）大量报告 status='ok' 且 txt 已落盘，但 `gate_kept` 为空——
  说明它们走的是早期发现路径，从未经过 `employment_discovered_extract.py` 的两道
  口径闸门（apply_gate + apply_strict_gate），因此既没产出候选，也没留下拒收理由。
  本脚本对这批记录复用同一套抽取/闸门函数补做一次过闸，写回 status 与 candidates
  文件（写前备份），不触碰数据库；入库仍由 employment_metric_upsert.py 按
  「快照 → dry-run → --apply → 读回验收」另行拍板。

用法：
    python tools/employment_regate_cached.py --dry-run
    python tools/employment_regate_cached.py --apply
    python tools/employment_regate_cached.py --min-year 2024 --max-year 2025
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
EMP = ROOT / "data" / "employment"
STATUS = EMP / "employment_report_status.json"
CANDS = EMP / "employment_report_candidates.json"
REPORT = EMP / "employment_regate_cached_report.json"

# 2026-12-31 人工复核：自动闸门放行、但按口径铁律必须拒收的条目（逐条留痕，宁缺毋滥）。
# 复核依据 = 原文片段 + 报告级统计截止口径（非年终整份报告拒收）。
# 例外：further_study_rate 境内升学率按 2026-12-24 拍板的 G-19 方案 B「离校快照带标注放行」，
#       浙江财经大学 2024 25.21 / 2025 22.66 属该条款覆盖范围，不列入人工拒收（2025 22.66 另行补标注）。
MANUAL_REJECTS: list[dict] = [
    {"school": "台州职业技术学院", "grad_year": 2024, "metric_code": "region_zhejiang_share", "value": 59.09,
     "why": "人工复核：59.09% 是「省内就业毕业生中流向台州」的市域占比，不是留浙占比"},
    {"school": "浙江宇翔职业技术学院", "grad_year": 2024, "metric_code": "region_zhejiang_share", "value": 20.97,
     "why": "人工复核：20.97% 是「主要集中在杭州市」的市域占比，不是留浙占比"},
    {"school": "杭州师范大学", "grad_year": 2024, "metric_code": "graduation_rate", "value": 96.68,
     "why": "人工复核：学术型研究生分项，非研究生整体"},
    {"school": "杭州师范大学", "grad_year": 2024, "metric_code": "graduation_rate", "value": 98.16,
     "why": "人工复核：专业型研究生分项，非研究生整体"},
    {"school": "浙江师范大学行知学院", "grad_year": 2025, "metric_code": "graduation_rate", "value": 90.95,
     "why": "人工复核：普通本科分项（同报告另列三校生/专升本），非本科生整体"},
    {"school": "嘉兴南湖学院", "grad_year": 2025, "metric_code": "region_zhejiang_share", "value": 77.37,
     "why": "人工复核：报告数据统计截止 2025-08-31（初次），整份报告非年终口径"},
    {"school": "浙江万里学院", "grad_year": 2024, "metric_code": "further_study_rate", "value": 17.34,
     "why": "人工复核：报告数据统计截止 2024-08-31（初次），整份报告非年终口径"},
    {"school": "浙江万里学院", "grad_year": 2024, "metric_code": "region_zhejiang_share", "value": 80.63,
     "why": "人工复核：报告数据统计截止 2024-08-31（初次），整份报告非年终口径"},
    {"school": "浙江工商大学杭州商学院", "grad_year": 2025, "metric_code": "region_zhejiang_share", "value": 78.43,
     "why": "人工复核：报告数据统计截止 2025-08-31（初次），整份报告非年终口径"},
    {"school": "浙江艺术职业学院", "grad_year": 2024, "metric_code": "region_zhejiang_share", "value": 90.73,
     "why": "人工复核：报告数据统计截止 2024-08-31（初次），整份报告非年终口径"},
    {"school": "浙江越秀外国语学院", "grad_year": 2025, "metric_code": "further_study_rate", "value": 13.73,
     "why": "人工复核：报告数据统计截止 2025-08-31（初次），整份报告非年终口径"},
    {"school": "湖州学院", "grad_year": 2025, "metric_code": "overseas_study_rate", "value": 1.16,
     "why": "人工复核：报告数据统计截止 2025-12-01，整份报告非年终口径"},
    {"school": "湖州学院", "grad_year": 2025, "metric_code": "region_zhejiang_share", "value": 82.55,
     "why": "人工复核：报告数据统计截止 2025-12-01，整份报告非年终口径"},
    {"school": "绍兴文理学院", "grad_year": 2024, "metric_code": "region_zhejiang_share", "value": 85.74,
     "why": "人工复核：报告数据统计截止 2024-08-31（初次），整份报告非年终口径"},
    {"school": "浙大城市学院", "grad_year": 2024, "metric_code": "region_zhejiang_share", "value": 84.06,
     "why": "人工复核：报告统计截至 2024-12-06，未到年终 12-31"},
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--min-year", type=int, default=2024)
    ap.add_argument("--max-year", type=int, default=2025)
    ap.add_argument("--school", default="")
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    from employment_report_import import extract_candidates
    from employment_discovered_extract import apply_gate, apply_strict_gate

    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    cands = json.loads(CANDS.read_text(encoding="utf-8")) if CANDS.exists() else []
    only = {s.strip() for s in args.school.split(",") if s.strip()}

    targets = [s for s in statuses
               if s.get("status") == "ok" and s.get("gate_kept") is None
               and args.min_year <= int(s.get("grad_year") or 0) <= args.max_year
               and s.get("txt_path") and Path(s["txt_path"]).exists()
               and (not only or s["school"] in only)]
    print(f"待补闸 {len(targets)} 条（{args.min_year}–{args.max_year}，txt 已落盘、gate_kept 为空）")

    rows: list[dict] = []
    for i, rec in enumerate(targets, 1):
        text = Path(rec["txt_path"]).read_text(encoding="utf-8")
        src_url = rec.get("pdf_url") or rec.get("official_url") or ""
        flat = re.sub(r"\s+", "", text)
        new_raw: list[dict] = []
        extract_candidates(text, rec, rec.get("grad_year"), src_url,
                           rec.get("title") or "", new_raw)
        kept1, dropped1 = apply_gate(new_raw, flat)
        kept, dropped2 = apply_strict_gate(kept1, flat)
        dropped = dropped1 + dropped2
        # 人工复核拒收（自动闸门误放）：从 kept 剔除并记入 dropped，留痕可审计
        manual_hit = []
        still: list[dict] = []
        for k in kept:
            mr = next((m for m in MANUAL_REJECTS
                       if m["school"] == rec["school"]
                       and m["grad_year"] == rec.get("grad_year")
                       and m["metric_code"] == k["metric_code"]
                       and abs(float(m["value"]) - float(k["value"])) < 0.02), None)
            if mr:
                manual_hit.append(k)
                dropped.append({**k, "gate": mr["why"]})
            else:
                still.append(k)
        kept = still
        rows.append({"school": rec["school"], "grad_year": rec.get("grad_year"),
                     "raw": len(new_raw), "kept": len(kept), "dropped": len(dropped),
                     "manual_rejected": len(manual_hit),
                     "kept_rows": [{"metric_code": k["metric_code"], "value": k["value"],
                                    "unit": k.get("unit"), "level_scope": k.get("level_scope"),
                                    "source_url": k.get("source_url")} for k in kept],
                     "drop_why": dict(Counter(d.get("gate") or "" for d in dropped).most_common(5))})
        print(f"  [{i}/{len(targets)}] {rec['school']:<16} {rec.get('grad_year')} "
              f"候选 {len(new_raw):>3} → 过闸 {len(kept):>2}（拒 {len(dropped)}"
              f"{'，其中人工复核拒 ' + str(len(manual_hit)) if manual_hit else ''}）")
        if args.apply:
            rec.pop("error", None)
            rec["gate_kept"] = len(kept)
            rec["gate_dropped"] = len(dropped)
            rec["gate_detail"] = [
                {"metric": d["metric_code"], "value": d["value"], "why": d["gate"],
                 "snippet": (d.get("snippet") or "")[:70]} for d in dropped[:40]]
            rec["gate_rerun"] = "employment_regate_cached.py@2026-12-31"
            # 同源旧候选先清掉，再补本次过闸保留项
            cands[:] = [c for c in cands if c.get("source_url") != src_url]
            cands.extend(kept)

    tot_kept = sum(r["kept"] for r in rows)
    print(f"合计：候选 {sum(r['raw'] for r in rows)} → 过闸 {tot_kept}；"
          f"有产出的校届 {sum(1 for r in rows if r['kept'])}/{len(rows)}")

    if args.apply:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.copy2(STATUS, STATUS.with_name(f"employment_report_status.json.bak_regate_{stamp}"))
        shutil.copy2(CANDS, CANDS.with_name(f"employment_report_candidates.json.bak_regate_{stamp}"))
        STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=1), encoding="utf-8")
        CANDS.write_text(json.dumps(cands, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"已写回 status / candidates（备份后缀 bak_regate_{stamp}）")
    REPORT.write_text(json.dumps({
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "apply" if args.apply else "dry-run",
        "range": [args.min_year, args.max_year],
        "targets": len(rows), "kept_total": tot_kept,
        "rows": rows,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"报告：{REPORT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
