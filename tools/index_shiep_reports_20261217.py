"""把上海电力大学（学院）2014–2024 届就业报告纳入 status/candidates 索引。

背景：栏目页 xxgk.shiep.edu.cn/453/list.htm 有 11 条（2014–2024 届），
本地只缓存 2023/2024 两届；2021/2022 早在 incremental_discovery 里被发现过
却从未下载抽取（发现链断点）。本脚本把全部 11 届写入 status 索引，
并用**当前闸门**刷新 gate_detail。

关键边界（防「索引即拍板」）：
  · status 收录全部 11 届 —— 这是「我们拿到了哪些原件」的客观事实。
  · candidates **只收不涉及口径拍板的值**：即既有明确年终口径佐证、
    又不与「8/31 离校快照是否可用」这个未决问题相关的值。
  · 上海电力 2024 的 further_study_rate 3.86 **不进 candidates**：
    它与已采信的浙财 25.21 同为 8/31 快照口径，是否认可该口径尚待拍板。
    若写入 candidates，后续 employment_metric_upsert.py --apply 会自动入库，
    等于替用户做了决定。
  · 旧校名「上海电力学院」（2014–2017）在 core_school 无对应校名，
    upsert 会归入「校名未匹配」而不会误写；但为避免与「上海电力大学」
    混淆，索引里保留原校名 + school_alias_note 说明。

用法：
  python tools/index_shiep_reports_20261217.py            # 干跑
  python tools/index_shiep_reports_20261217.py --apply
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from employment_report_import import extract_candidates  # noqa: E402
import employment_discovered_extract as G  # noqa: E402

BASE = ROOT / "data" / "employment"
STATUS = BASE / "employment_report_status.json"
CANDIDATES = BASE / "employment_report_candidates.json"
FETCH_LEDGER = BASE / "shiep_all_years_fetch_20261217.json"
COLUMN = "https://xxgk.shiep.edu.cn/453/list.htm"

SCHOOL_ALIAS_NOTE = (
    "2014–2017 届报告标题为旧校名「上海电力学院」，2018 年更名「上海电力大学」；"
    "校方在 xxgk 同一栏目页连续发布，视为同一法人主体。core_school 中仅有"
    "「上海电力大学」(S4131010256)，无「上海电力学院」校名行，故旧名届次"
    "在索引中保留原校名，upsert 会归入「校名未匹配」而非误写。"
)

# 不进 candidates 的值：口径待拍板
#  · 8/31 / 9/1 离校快照 vs 年终（与已采信的浙财 25.21 同构，尚未拍板）
#  · 旧「就业率」公式含升学，与字典定义（签约就业人数÷总数，不含升学）不同
PENDING_CALIBER = {
    ("上海电力大学", 2024, "further_study_rate", 3.86),
    ("上海电力大学", 2020, "employment_rate", 94.54),
    ("上海电力学院", 2014, "employment_rate", 95.05),
    ("上海电力学院", 2014, "further_study_rate", 100.0),
}


def backup(path: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = path.with_name(f"{path.name}.bak_{stamp}")
    shutil.copy2(path, bak)
    return bak


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    led = json.loads(FETCH_LEDGER.read_text(encoding="utf-8"))
    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    cands = json.loads(CANDIDATES.read_text(encoding="utf-8"))

    # 已存在的 (校名, 届) 键
    have = {(s.get("school"), s.get("grad_year")) for s in statuses}
    # 已有的候选键（含 source_url）
    cand_keys = {
        (c.get("school"), c.get("grad_year"), c.get("metric_code"),
         c.get("value"), c.get("source_url"))
        for c in cands
    }

    plan_status: list[dict] = []
    plan_cands: list[dict] = []
    skipped: list[dict] = []
    gate_log: list[dict] = []
    # 已存在的 (校名, 届) → 刷新原条目，不新增重复行
    existing_by_key: dict[tuple, dict] = {}
    for s in statuses:
        existing_by_key[(s.get("school"), s.get("grad_year"))] = s
    refreshed: list[dict] = []

    for r in led["results"]:
        school = r.get("school") or ""
        year = r.get("grad_year")
        if not school or not year:
            continue
        rec: dict = {
            "school": school,
            "title": r["title"],
            "grad_year": year,
            "status": "ok",
            "source_type": "xxgk_discover",
            "official_url": r["url"],
            "pdf_url": None,
            "index_url": COLUMN,
            "xxgk_url": "https://xxgk.shiep.edu.cn/",
            "xxgk_proof": "官网信息公开「专项工作 > 就业质量报告」栏目页 "
                          f"{COLUMN} 列出 11 条（2014–2024 届）",
            "found_by": "fetch_shiep_all_years.py（用户提供 2024 届原件页后按栏目页补齐）",
            "dedup_note": "信息公开网 xxgk 就业质量报告栏目页补齐；本地原仅缓存 2023/2024 两届",
            "attachment_kind": "page",
            "date": r.get("publish_date"),
        }
        if school == "上海电力学院":
            rec["school_alias_note"] = SCHOOL_ALIAS_NOTE
        if r.get("status") != "fetched":
            rec["status"] = "no_pdf_link"
            rec["terminal_reason"] = "详情页无 PDF/DOC 附件链接（栏目页条目存在，原件未公开）"
            rec["error"] = r.get("detail", "")
            rec["found_by"] = "fetch_shiep_all_years.py"
            # ★ 已存在同 (校名, 届) → 刷新，不新增重复行。
            #   （2026-12-17 修：此前此分支直接 append，重跑会多出 2015 重复行。）
            old = existing_by_key.get((school, year))
            if old is not None:
                for f in ("status", "official_url", "terminal_reason", "error",
                          "found_by", "index_url", "xxgk_url", "xxgk_proof",
                          "dedup_note", "attachment_kind", "school_alias_note"):
                    if rec.get(f) is not None:
                        old[f] = rec[f]
                refreshed.append({"school": school, "grad_year": year,
                                  "gate_kept": old.get("gate_kept"),
                                  "gate_dropped": old.get("gate_dropped")})
            else:
                plan_status.append(rec)
            skipped.append({"school": school, "grad_year": year,
                            "reason": "no_attachment（终态，不抽候选）"})
            continue

        rec["pdf_path"] = r["pdf_path"]
        rec["pages"] = r.get("pdf_pages")
        rec["attachment_url"] = r.get("attachment_url")
        rec["txt_path"] = r["txt_path"]
        rec["text_chars"] = r.get("text_chars")

        text = Path(r["txt_path"]).read_text(encoding="utf-8")
        flat = re.sub(r"\s+", "", text)
        raw: list[dict] = []
        extract_candidates(text, rec, year, r.get("attachment_url") or "", r["title"], raw)
        kept1, dropped1 = G.apply_gate(raw, flat)
        kept, dropped2 = G.apply_strict_gate(kept1, flat)
        dropped = dropped1 + dropped2
        rec["gate_kept"] = len(kept)
        rec["gate_dropped"] = len(dropped)
        rec["gate_detail"] = [
            {"metric": d["metric_code"], "value": d["value"],
             "why": d["gate"], "snippet": (d.get("snippet") or "")[:70]}
            for d in dropped[:40]
        ]
        gate_log.extend({"school": school, **d} for d in dropped)

        # 已存在同 (校名, 届) → 刷新原条目的闸门明细与来源信息，不新增重复行
        old = existing_by_key.get((school, year))
        if old is not None:
            for f in ("pdf_path", "pages", "attachment_url", "txt_path", "text_chars",
                      "official_url", "date", "source_type", "index_url", "xxgk_url",
                      "xxgk_proof", "found_by", "dedup_note", "attachment_kind",
                      "gate_kept", "gate_dropped", "gate_detail", "school_alias_note"):
                if f in rec and rec[f] is not None:
                    old[f] = rec[f]
            old["refresh_note"] = (
                "2026-12-17 按用户提供的 2024 届原件页核对后，用当前闸门重算 "
                "gate_detail（旧值来自早期闸门版本）")
            refreshed.append({"school": school, "grad_year": year,
                              "gate_kept": old.get("gate_kept"),
                              "gate_dropped": old.get("gate_dropped")})
            for c in kept:
                key = (c["school"], c["grad_year"], c["metric_code"], c["value"],
                       c.get("source_url"))
                if key in cand_keys:
                    continue
                pkey = (c["school"], c["grad_year"], c["metric_code"], c["value"])
                if pkey in PENDING_CALIBER:
                    skipped.append({"school": c["school"], "grad_year": c["grad_year"],
                                    "metric": c["metric_code"], "value": c["value"],
                                    "reason": "口径待拍板（8/31 离校快照）——不入 candidates，"
                                              "避免 upsert 自动入库等于替用户拍板"})
                    continue
                plan_cands.append(c)
                cand_keys.add(key)
            continue

        for c in kept:
            key = (c["school"], c["grad_year"], c["metric_code"], c["value"],
                   c.get("source_url"))
            if key in cand_keys:
                continue
            pkey = (c["school"], c["grad_year"], c["metric_code"], c["value"])
            if pkey in PENDING_CALIBER:
                skipped.append({"school": c["school"], "grad_year": c["grad_year"],
                                "metric": c["metric_code"], "value": c["value"],
                                "reason": "口径待拍板（8/31 离校快照）——不入 candidates，"
                                          "避免 upsert 自动入库等于替用户拍板"})
                continue
            plan_cands.append(c)
            cand_keys.add(key)
        plan_status.append(rec)

    print(f"status：新增 {len(plan_status)} 条 / 刷新已有 {len(refreshed)} 条"
          f"（已有 {len(statuses)} 条，写入后共 {len(statuses) + len(plan_status)} 条）")
    print(f"candidates：新增 {len(plan_cands)} 条"
          f"（已有 {len(cands)} 条）")
    print(f"不入候选（口径待拍板）：{len(skipped)} 条")
    for s in skipped:
        print(f"  - {s.get('school')} {s.get('grad_year')} "
              f"{s.get('metric', '')} {s.get('value', '')} → {s['reason']}")

    if not args.apply:
        print("\n干跑模式，未写入。加 --apply 执行。")
        return 0

    b1 = backup(STATUS)
    b2 = backup(CANDIDATES)
    print(f"备份：{b1.name} / {b2.name}")
    statuses.extend(plan_status)
    STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=1), encoding="utf-8")
    cands.extend(plan_cands)
    CANDIDATES.write_text(json.dumps(cands, ensure_ascii=False, indent=1), encoding="utf-8")
    # 拒收明细并入 gate log（追加，不覆盖历史）
    gl_path = BASE / "employment_discovered_gate_log.json"
    gl = json.loads(gl_path.read_text(encoding="utf-8"))
    existing = {(d.get("school"), d.get("grad_year"), d.get("metric_code"),
                 d.get("value"), d.get("source_url")) for d in gl}
    added = 0
    for d in gate_log:
        k = (d.get("school"), d.get("grad_year"), d.get("metric_code"),
             d.get("value"), d.get("source_url"))
        if k in existing:
            continue
        gl.append(d)
        existing.add(k)
        added += 1
    gl_path.write_text(json.dumps(gl, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"gate log：新增 {added} 条")
    print(f"写入完成：status {len(statuses)} / candidates {len(cands)} / gate log {len(gl)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
