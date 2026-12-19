"""把已核验的 huaue 就业指标回链到校方 / 官方 URL。

默认 dry-run；只有显式 --apply 才写库。
规则来自 data/registry/employment_source_disposition.csv 中 disposition=relink 的组：

  1. note 含 [原件无粒度] 的行不回链：官方原件只有学院图表 / 叙述下限，
     数值文本复现不等于指标粒度成立，继续隔离。
  2. verification=value_match  → source_type=official_school, confidence=high。
  3. verification=title_only   → source_type=official_school, confidence=medium，
     note 明示「仅标题核验，未逐值复核」，不得冒充高置信。
  4. 回链时移除 [QUARANTINED] 标记（否则审计仍把它当隔离行），
     但把原第三方 URL、核验方式与证据完整写进 note，保留可追溯链。
  5. 目标 URL 若已有同校同年同 URL 行则拒绝执行，防止重复入库。

回滚点：data/snapshots/gaokao_20261212_135228_pre_major_catalog_2026.db
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
DISPOSITION = ROOT / "data" / "registry" / "employment_source_disposition.csv"
MANIFEST = ROOT / "data" / "registry" / "employment_source_relink_manifest.json"
ROLLBACK = "data/snapshots/gaokao_20261212_135228_pre_major_catalog_2026.db"


def strip_quarantine(note: str | None) -> str:
    return re.sub(r"^\[QUARANTINED\]\s*", "", note or "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    groups: dict[tuple[str, int], dict] = {}
    with DISPOSITION.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if row["disposition"] == "relink":
                groups[(row["school"], int(row["grad_year"]))] = row
    if not groups:
        raise SystemExit("处置台账里没有 disposition=relink 的组")

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    actions: list[dict] = []
    skipped: list[dict] = []

    for (school, year), d in sorted(groups.items()):
        # ★ 2026-12-17：校名经 core_school_alias 归一（更名旧称 → 现行院校）。
        #   此前只按 `WHERE name=?` 精确匹配，台账里的旧校名直接报「找不到学校」。
        srow = con.execute(
            "SELECT school_id FROM core_school WHERE name=?", (school,)).fetchone()
        if not srow:
            sys.path.insert(0, str(ROOT / "etl"))
            from school_alias_index import build_school_name_index
            sid_alias = build_school_name_index(con).get(school.strip())
            if not sid_alias:
                raise SystemExit(f"找不到学校: {school}")
            sid = sid_alias
        else:
            sid = srow[0]
        old_url = d["source_url"]
        new_url = d["replacement_url"]
        dup = con.execute(
            "SELECT count(*) FROM ref_employment_metric "
            "WHERE school_id=? AND grad_year=? AND source_url=?",
            (sid, year, new_url)).fetchone()[0]
        if dup:
            raise SystemExit(f"目标 URL 已存在，拒绝回链: {school} {year} {new_url}")

        rows = list(con.execute(
            "SELECT metric_id, metric_code, value_num, confidence, note "
            "FROM ref_employment_metric "
            "WHERE school_id=? AND grad_year=? AND source_url=? ORDER BY metric_id",
            (sid, year, old_url)))
        if len(rows) != int(d["metric_count"]):
            raise SystemExit(
                f"处置台账行数不符: {school} {year} 台账={d['metric_count']} 实库={len(rows)}")

        confidence = "high" if d["verification"] == "value_match" else "medium"
        for r in rows:
            note = r["note"] or ""
            if re.search(r"\[原件无粒度", note):
                skipped.append({
                    "school": school, "grad_year": year,
                    "metric_id": r["metric_id"], "metric_code": r["metric_code"],
                    "value_num": r["value_num"], "reason": "原件无粒度，继续隔离",
                })
                continue
            head = (
                f"[RELINKED] 官方URL={new_url}；核验={d['verification']}；"
                f"证据={d['evidence']}；原第三方URL={old_url}；"
            )
            if d["verification"] == "title_only":
                head += "仅标题核验，未逐值复核；"
            actions.append({
                "school": school, "grad_year": year,
                "metric_id": r["metric_id"], "metric_code": r["metric_code"],
                "value_num": r["value_num"],
                "old_confidence": r["confidence"], "new_confidence": confidence,
                "old_url": old_url, "new_url": new_url,
                "note": head + strip_quarantine(note),
            })

    print(f"回链候选: {len(actions)} 行；粒度不足继续隔离: {len(skipped)} 行")
    by_conf: dict[str, int] = defaultdict(int)
    for a in actions:
        by_conf[a["new_confidence"]] += 1
    print(f"回链后置信度: {dict(by_conf)}")
    for a in actions[:5]:
        print(f"  例: {a['school']} {a['grad_year']} {a['metric_code']} "
              f"{a['metric_id']} -> {a['new_url'][:80]}")
    if skipped:
        print("继续隔离（原件无粒度）:")
        for x in skipped:
            print(f"  {x['school']} {x['grad_year']} {x['metric_code']} "
                  f"{x['metric_id']} value={x['value_num']}")

    if not args.apply:
        print("\n[DRY-RUN] 未写库。")
        return 0

    for a in actions:
        con.execute(
            "UPDATE ref_employment_metric SET source_url=?, source_type=?, "
            "confidence=?, note=? WHERE metric_id=?",
            (a["new_url"], "official_school", a["new_confidence"],
             a["note"], a["metric_id"]))
    con.commit()

    manifest = {
        "applied_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "rollback_snapshot": ROLLBACK,
        "source_registry": "data/registry/employment_source_disposition.csv",
        "relinked_rows": len(actions),
        "kept_quarantined_no_granularity": len(skipped),
        "relinked_by_confidence": dict(by_conf),
        "actions": actions,
        "skipped": skipped,
    }
    MANIFEST.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[APPLIED] 回链 {len(actions)} 行；清单: {MANIFEST}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
