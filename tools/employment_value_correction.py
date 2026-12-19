#!/usr/bin/env python3
"""G-19 就业指标「可采待订正」订正工具（人工过闸后的值订正）。

背景（2026-12-17）：
  `tools/employment_conflict_audit.py` 审计出 4 条「可采待订正」：库内值与
  校方原件明确矛盾（层级错配 / 专业极值 / 分项错位 / 出国率当境内升学率），
  审计工具按约定不自动覆盖。本工具走独立订正流程：清单逐条带旧值/新值/原文
  依据，先校验库内仍是旧值（乐观锁），再更新 value_num 并在 note 追加订正记录。

铁律：
  - 只改清单里的 metric_id；旧值必须与库内完全一致，否则整条拒改；
  - 新值必须与同键其它行不冲突（不制造同校同年同指标同层两个不同值）；
  - 不新增行、不删行、不改 source_url/source_type/confidence；
  - --apply 前先做快照（由调用方执行 tools/db_snapshot.py）。

用法：
  python tools/employment_value_correction.py --dry-run
  python tools/employment_value_correction.py --apply --report <out.json>
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
MANIFEST = ROOT / "data" / "employment" / "value_corrections_20261217.json"


def check_item(con: sqlite3.Connection, item: dict) -> tuple[dict | None, str | None]:
    """校验单条订正：返回 (库内当前行, 拒改原因)。"""
    row = con.execute(
        "SELECT m.metric_id, m.school_id, s.name school, m.grad_year, m.metric_code, "
        "m.level_scope, m.value_num, m.unit, m.note, m.source_url "
        "FROM ref_employment_metric m JOIN core_school s ON s.school_id=m.school_id "
        "WHERE m.metric_id=?", (item["metric_id"],)).fetchone()
    if not row:
        return None, f"metric_id={item['metric_id']} 不存在"
    row = dict(row)
    if row["school"] != item["school"]:
        return row, f"校名不符（库内 {row['school']}）"
    if int(row["grad_year"]) != int(item["grad_year"]):
        return row, f"届次不符（库内 {row['grad_year']}）"
    if row["metric_code"] != item["metric_code"]:
        return row, f"指标码不符（库内 {row['metric_code']}）"
    if (row["level_scope"] or "") != (item["level_scope"] or ""):
        return row, f"层次不符（库内 {row['level_scope']}）"
    if abs(float(row["value_num"] or 0) - float(item["old_value"])) > 1e-6:
        return row, f"库内值已不是旧值（库内 {row['value_num']}，清单旧值 {item['old_value']}）"
    if (row["unit"] or "") != (item["unit"] or ""):
        return row, f"单位不符（库内 {row['unit']}）"
    dup = con.execute(
        "SELECT metric_id, value_num FROM ref_employment_metric "
        "WHERE school_id=? AND grad_year=? AND metric_code=? AND coalesce(level_scope,'')=? "
        "AND metric_id<>? AND abs(value_num-?)<1e-6",
        (row["school_id"], row["grad_year"], row["metric_code"],
         row["level_scope"] or "", row["metric_id"], item["new_value"])).fetchone()
    if dup:
        return row, f"同键已有相同新值（metric_id={dup[0]}）"
    return row, None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--manifest", type=Path, default=MANIFEST)
    ap.add_argument("--report", type=Path, default=None)
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    items = json.loads(args.manifest.read_text(encoding="utf-8"))
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    before_count = con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]

    plan, refused = [], []
    for it in items:
        row, why = check_item(con, it)
        if why:
            refused.append({"metric_id": it["metric_id"], "school": it["school"],
                            "why": why})
            continue
        plan.append({
            "metric_id": it["metric_id"], "school": it["school"],
            "grad_year": it["grad_year"], "metric_code": it["metric_code"],
            "level_scope": it["level_scope"],
            "old_value": row["value_num"], "new_value": it["new_value"],
            "unit": row["unit"], "reason": it["reason"],
            "evidence": it["evidence"], "source_url": it["source_url"],
            "note_before": row["note"] or "",
        })

    print(f"清单 {len(items)} 条：可订正 {len(plan)}，拒改 {len(refused)}")
    for p in plan:
        print(f"  [订正] metric_id={p['metric_id']} {p['school']} {p['grad_year']} "
              f"{p['metric_code']}/{p['level_scope']}: {p['old_value']} → {p['new_value']}")
    for r in refused:
        print(f"  [拒改] metric_id={r['metric_id']} {r['school']}: {r['why']}")

    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "manifest": str(args.manifest.relative_to(ROOT)).replace("\\", "/"),
        "mode": "apply" if args.apply else "dry-run",
        "db_count_before": before_count,
        "planned": [{k: v for k, v in p.items() if k != "note_before"} for p in plan],
        "refused": refused,
        "applied": [],
    }

    if args.apply and plan:
        stamp = datetime.now().strftime("%Y-%m-%d")
        for p in plan:
            add = (f" [订正 {stamp}] 原值 {p['old_value']} → {p['new_value']}；"
                   f"{p['reason']}；依据：{p['evidence']}")
            new_note = (p["note_before"] + add).strip()
            cur = con.execute(
                "UPDATE ref_employment_metric SET value_num=?, note=? "
                "WHERE metric_id=? AND abs(value_num-?)<1e-6",
                (p["new_value"], new_note, p["metric_id"], p["old_value"]))
            if cur.rowcount != 1:
                con.rollback()
                raise SystemExit(f"更新失败（乐观锁未命中）：metric_id={p['metric_id']}")
            report["applied"].append({"metric_id": p["metric_id"],
                                      "old_value": p["old_value"],
                                      "new_value": p["new_value"]})
        con.commit()
        # 读回验收
        after_count = con.execute(
            "SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
        readback = []
        for p in plan:
            v = con.execute(
                "SELECT value_num FROM ref_employment_metric WHERE metric_id=?",
                (p["metric_id"],)).fetchone()[0]
            readback.append({"metric_id": p["metric_id"], "value": v,
                             "ok": abs(float(v) - float(p["new_value"])) < 1e-6})
        report["db_count_after"] = after_count
        report["readback"] = readback
        print(f"已订正 {len(report['applied'])} 条；行数 {before_count} → {after_count}；"
              f"读回 {sum(1 for x in readback if x['ok'])}/{len(readback)}")
    else:
        print("[干跑] 未写入。确认后加 --apply。")

    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                               encoding="utf-8")
        print(f"报告已写入 {args.report}")
    con.close()
    return 0 if not refused else 0


if __name__ == "__main__":
    raise SystemExit(main())
