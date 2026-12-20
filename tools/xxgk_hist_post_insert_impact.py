#!/usr/bin/env python3
"""82 条历史就业候选「入库后」家长报告 / 缺口页影响预演（只读，不改活库）。

做法：把活库**复制到临时目录**，在副本上按 `employment_metric_upsert.py --apply`
完全相同的 SQL 插入 82 条，再把 webapp 的 `service.DB` 指到副本，调用生产函数：

  - `analysis.school_level_employment()`   家长报告 4e 校级就业证据块
  - `parent_report._school_employment_years_block()`  家长报告届次可用性块
  - `gaps.summary()` / `gaps.by_school()`  缺口页总览 + 单校缺口块

分别采集「写库前 / 写库后」结果，按学校×届次列出新增指标块、届次可用性变化、
缺口原因变化，并标注哪些 (校, 指标, 层次) 仍只有单届数据（不得称趋势）。

活库全程只读：DB 文件哈希 / 行数 / status / 候选文件 / 预演报告哈希前后相同；
临时副本用完删除。

用法：
    /c/Python314/python.exe tools/xxgk_hist_post_insert_impact.py
"""
from __future__ import annotations

import collections
import hashlib
import importlib.util
import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "data" / "employment"
DB = ROOT / "data" / "gaokao.db"
SRC_REPORT = BASE / "xxgk_hist_upsert_dryrun_final_20261219.json"
REAL_STATUS = BASE / "employment_report_status.json"
REAL_CANDS = BASE / "employment_report_candidates.json"
OUT_JSON = BASE / "xxgk_hist_post_insert_impact_20261219.json"
OUT_MD = BASE / "xxgk_hist_post_insert_impact_20261219.md"

METRIC_CN = {
    "graduation_rate": "毕业去向落实率",
    "employment_rate": "就业率",
    "further_study_rate": "境内升学率",
    "overseas_study_rate": "出国出境率",
    "avg_monthly_salary": "平均月收入",
    "region_zhejiang_share": "省内就业占比",
}
LIVE = ("coalesce(note,'') NOT LIKE '%[QUARANTINED]%' "
        "AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def metric_rows(path: Path) -> int:
    con = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    try:
        return con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
    finally:
        con.close()


def live_year_map(path: Path) -> tuple[dict[tuple, set[int]], dict[str, set[int]]]:
    """(校, 指标, 层次) -> 存活届次集合；校 -> 全部存活届次集合。"""
    con = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT school_id, metric_code, level_scope, grad_year "
            f"FROM ref_employment_metric WHERE {LIVE} AND grad_year IS NOT NULL"
        ).fetchall()
    finally:
        con.close()
    by_key: dict[tuple, set[int]] = collections.defaultdict(set)
    by_school: dict[str, set[int]] = collections.defaultdict(set)
    for sid, code, lv, year in rows:
        by_key[(sid, code, lv or "全体")].add(int(year))
        by_school[sid].add(int(year))
    return dict(by_key), dict(by_school)


def short_gaps_summary(summary: dict) -> dict:
    e = summary.get("employment", {})
    return {
        "school_total": e.get("school_total"),
        "school_live": e.get("school_live"),
        "school_gap": e.get("school_gap"),
        "major_total": e.get("major_total"),
        "major_live": e.get("major_live"),
        "pending_verification_total": (summary.get("pending_verification") or {}).get("total"),
        "total_items": summary.get("total_items"),
    }


def school_gap_brief(payload: dict, sid: str) -> dict:
    school = next((x for x in payload.get("employment", []) if x.get("scope") == "校级"), {})
    return {
        "school_id": sid,
        "school_name": payload.get("school_name"),
        "school_live_rows": school.get("live_rows"),
        "school_quarantined_rows": school.get("quarantined_rows"),
        "school_reason_code": school.get("reason_code"),
        "school_reason_label": school.get("reason_label"),
        "major_coverage_reason": (payload.get("major_coverage") or {}).get("reason_code"),
        "major_coverage_label": (payload.get("major_coverage") or {}).get("reason_label"),
        "grad_years": payload.get("grad_years", []),
    }


def main() -> int:
    db_sha_before = sha(DB)
    report_sha_before = sha(SRC_REPORT)
    status_sha_before = sha(REAL_STATUS)
    cands_sha_before = sha(REAL_CANDS)
    rows_before = metric_rows(DB)

    final = json.loads(SRC_REPORT.read_text(encoding="utf-8"))
    if final.get("read_only") is not True or final.get("db_written") is not False:
        raise SystemExit("最终预演报告不是只读报告，拒绝继续")
    to_insert = list(final["upsert_report"]["to_insert"])
    if len(to_insert) != 82 or final["summary"]["upsert_to_insert"] != 82:
        raise SystemExit(f"预期的 82 条可新增不成立：实际 {len(to_insert)}")
    if final["integrity"]["db_sha_before"] != db_sha_before:
        raise SystemExit("活库哈希已偏离最终预演报告，拒绝继续")

    with tempfile.TemporaryDirectory(prefix=".post_insert_impact_", dir=BASE) as tmpdir:
        tmp_db = Path(tmpdir) / "gaokao.db"
        shutil.copy2(DB, tmp_db)
        if sha(tmp_db) != db_sha_before:
            raise SystemExit("临时副本哈希与活库不一致，拒绝继续")

        # 按 ETL --apply 的同一段 SQL 插入到副本
        upsert = load_module("impact_upsert", ROOT / "etl" / "employment_metric_upsert.py")
        con = sqlite3.connect(tmp_db)
        con.row_factory = sqlite3.Row
        schools_idx = upsert.load_school_index(con)
        indicators = upsert.load_dict(con)
        inserted: list[dict] = []
        for x in to_insert:
            sid = schools_idx.get((x.get("school") or "").strip())
            ind = indicators.get(x["metric_code"])
            if not sid or not ind:
                raise SystemExit(f"副本插入前映射失败：{x.get('school')} {x['metric_code']}")
            con.execute(
                """INSERT INTO ref_employment_metric
                   (school_id,metric_code,grad_year,level_scope,value_num,unit,
                    source_type,source_title,source_url,confidence,note)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, x["metric_code"], x["grad_year"], x["level_scope"],
                 x["value"], ind["unit_canonical"], "official_school",
                 x.get("source_title") or "", x.get("source_url") or "",
                 "high", (x.get("snippet") or "")[:180]))
            inserted.append({**x, "school_id": sid})
        con.commit()
        rows_after = con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
        con.close()
        if rows_after != rows_before + 82:
            raise SystemExit(f"副本行数异常：{rows_before} -> {rows_after}")

        # 生产函数统一走 service.DB；切到副本前后各采集一次
        # service 必须以原名进 sys.modules：analysis / parent_report / gaps 都
        # `import service`，换名加载会产生第二个模块对象，导致 service.DB 不生效。
        sys.path.insert(0, str(ROOT / "webapp"))
        service = load_module("service", ROOT / "webapp" / "service.py")
        analysis = load_module("impact_analysis", ROOT / "webapp" / "analysis.py")
        parent_report = load_module("impact_parent_report", ROOT / "webapp" / "parent_report.py")
        gaps = load_module("impact_gaps", ROOT / "webapp" / "gaps.py")

        sids = sorted({x["school_id"] for x in inserted})
        slots = [{"school_id": sid} for sid in sids]
        real_db = service.DB

        def capture(path: Path) -> dict:
            service.DB = path
            return {
                "school_employment": analysis.school_level_employment(sids),
                "years_block": parent_report._school_employment_years_block(slots),
                "gaps_summary": short_gaps_summary(gaps.summary()),
                "gaps_by_school": {
                    sid: school_gap_brief(gaps.by_school(sid), sid) for sid in sids},
            }

        before = capture(real_db)
        after = capture(tmp_db)
        service.DB = real_db

        keys_before, school_years_before = live_year_map(DB)
        keys_after, school_years_after = live_year_map(tmp_db)

        # 按学校×届次汇总新增块
        by_pair: dict[tuple, list[dict]] = collections.defaultdict(list)
        for x in inserted:
            by_pair[(x["school_id"], int(x["grad_year"]))].append({
                "metric_code": x["metric_code"],
                "metric_name": METRIC_CN.get(x["metric_code"], x["metric_code"]),
                "value": x["value"], "unit": x["unit"], "level_scope": x["level_scope"],
                "source_title": x.get("source_title"), "source_url": x.get("source_url"),
            })

        name_by_sid = {sid: next(
            (x["school_name"] for x in after["school_employment"]["schools"]
             if x["school_id"] == sid), "") for sid in sids}
        years_before_map = {x["school_id"]: x.get("years", [])
                            for x in before["years_block"]["schools"]}
        years_after_map = {x["school_id"]: x.get("years", [])
                           for x in after["years_block"]["schools"]}
        evidence_before = {x["school_id"]: len(x["metrics"])
                           for x in before["school_employment"]["schools"]}
        evidence_after = {x["school_id"]: len(x["metrics"])
                          for x in after["school_employment"]["schools"]}

        schools_out = []
        for sid in sids:
            pair_metrics = []
            for (s, year), metrics in sorted(by_pair.items(), key=lambda kv: (kv[0][0], -kv[0][1])):
                if s != sid:
                    continue
                single = []
                for m in metrics:
                    years = sorted(keys_after.get((sid, m["metric_code"], m["level_scope"]), set()))
                    prior = sorted(keys_before.get((sid, m["metric_code"], m["level_scope"]), set()))
                    if len(years) <= 1:
                        single.append({
                            "metric_code": m["metric_code"],
                            "level_scope": m["level_scope"],
                            "years_after": years, "years_before": prior,
                            "note": "仅单届，不得称年度趋势；只能按届次逐条展示",
                        })
                    elif max(years) - min(years) + 1 > len(years):
                        single.append({
                            "metric_code": m["metric_code"],
                            "level_scope": m["level_scope"],
                            "years_after": years, "years_before": prior,
                            "note": "届次不连续，只能写「相邻已核届次」，不得称连续趋势",
                        })
                pair_metrics.append({
                    "grad_year": year,
                    "new_metrics": sorted(metrics, key=lambda m: m["metric_code"]),
                    "no_trend_flags": single,
                })
            gb = before["gaps_by_school"][sid]
            ga = after["gaps_by_school"][sid]
            schools_out.append({
                "school_id": sid, "school_name": name_by_sid.get(sid, ""),
                "new_metric_count": sum(len(p["new_metrics"]) for p in pair_metrics),
                "parent_evidence_metrics_before": evidence_before.get(sid, 0),
                "parent_evidence_metrics_after": evidence_after.get(sid, 0),
                "parent_years_before": years_before_map.get(sid, []),
                "parent_years_after": years_after_map.get(sid, []),
                "gaps_before": gb, "gaps_after": ga,
                "changed_fields": [k for k in (
                    "school_live_rows", "school_reason_code", "school_reason_label",
                    "major_coverage_reason", "major_coverage_label", "grad_years")
                    if gb.get(k) != ga.get(k)],
                "by_grad_year": pair_metrics,
                "school_all_years_before": sorted(school_years_before.get(sid, set())),
                "school_all_years_after": sorted(school_years_after.get(sid, set())),
            })

        n_single = sum(len(p["no_trend_flags"])
                       for s in schools_out for p in s["by_grad_year"])
        report = {
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "scope": "82 条可新增历史就业指标写库后的家长报告/缺口页影响（只读副本）",
            "read_only": True, "db_written": False,
            "source_report": str(SRC_REPORT.relative_to(ROOT)),
            "summary": {
                "schools_affected": len(sids),
                "new_rows": len(inserted),
                "new_school_year_pairs": len(by_pair),
                "no_trend_flags": n_single,
                "gaps_summary_before": before["gaps_summary"],
                "gaps_summary_after": after["gaps_summary"],
                "reasons_unchanged": before["gaps_summary"].get("total_items")
                    == after["gaps_summary"].get("total_items"),
                "major_coverage_reason_changes": collections.Counter(
                    (s["gaps_before"]["major_coverage_reason"],
                     s["gaps_after"]["major_coverage_reason"]) for s in schools_out),
            },
            "schools": schools_out,
            "integrity": {
                "db_sha_before": db_sha_before,
                "db_sha_after": sha(DB),
                "metric_rows_before": rows_before,
                "metric_rows_after_live_db": metric_rows(DB),
                "metric_rows_after_copy": rows_after,
                "source_report_sha_before": report_sha_before,
                "source_report_sha_after": sha(SRC_REPORT),
                "status_sha_before": status_sha_before,
                "status_sha_after": sha(REAL_STATUS),
                "candidates_sha_before": cands_sha_before,
                "candidates_sha_after": sha(REAL_CANDS),
            },
        }
        report["summary"]["major_coverage_reason_changes"] = {
            f"{a} -> {b}": n for (a, b), n in
            report["summary"]["major_coverage_reason_changes"].items()}

        # 人类可读 Markdown
        lines = [
            "# 82 条历史就业指标入库后影响预演（2026-12-19，只读）",
            "",
            f"- 受影响学校 **{len(sids)}** 所 / 校届组合 **{len(by_pair)}** 个 / 新增指标 **82** 条",
            f"- 无趋势标记 **{n_single}** 项（单届或届次不连续）",
            "- 缺口页总览：校级就业行 "
            f"{before['gaps_summary']['school_total']} → {after['gaps_summary']['school_total']}；"
            f"存活 {before['gaps_summary']['school_live']} → {after['gaps_summary']['school_live']}",
            "- 家长报告校级证据块：只做同校逐届展示，**校级数据不代表具体专业**；"
            "专业级仍按 (school_id, major_id) 精确匹配，不被校级顶替。",
            "",
            "## 按学校 / 届次的新增块",
            "",
        ]
        for s in schools_out:
            lines.append(f"### {s['school_name']}（{s['school_id']}）")
            lines.append(
                f"- 家长报告校级证据条数：{s['parent_evidence_metrics_before']} → "
                f"{s['parent_evidence_metrics_after']}；"
                f"届次可用性：{[y['grad_year'] for y in s['parent_years_before']]} → "
                f"{[y['grad_year'] for y in s['parent_years_after']]}")
            lines.append(
                f"- 缺口页变更字段：{', '.join(s['changed_fields']) or '无'}；"
                f"校级存活行 {s['gaps_before']['school_live_rows']} → "
                f"{s['gaps_after']['school_live_rows']}；"
                f"专业级缺口原因 {s['gaps_before']['major_coverage_reason']} → "
                f"{s['gaps_after']['major_coverage_reason']}")
            for p in s["by_grad_year"]:
                ms = "、".join(
                    f"{m['metric_name']} {m['value']}{m['unit']}（{m['level_scope']}）"
                    for m in p["new_metrics"])
                lines.append(f"- {p['grad_year']} 届新增：{ms}")
                for f in p["no_trend_flags"]:
                    lines.append(
                        f"  - ⚠ {METRIC_CN.get(f['metric_code'], f['metric_code'])}"
                        f"／{f['level_scope']}：{f['note']}（{f['years_after']}）")
            lines.append("")
        lines += [
            "## 只读证明",
            "",
            "- 活库哈希前后一致，行数不变；status / 候选 / 预演报告哈希不变；"
            "临时副本用完即删。",
            "- 机器可读证据：同目录 `.json`。",
        ]
        OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n",
                            encoding="utf-8")
        OUT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")

    ok = (db_sha_before == report["integrity"]["db_sha_after"]
          and rows_before == report["integrity"]["metric_rows_after_live_db"]
          and report_sha_before == report["integrity"]["source_report_sha_after"]
          and status_sha_before == report["integrity"]["status_sha_after"]
          and cands_sha_before == report["integrity"]["candidates_sha_after"])
    print(json.dumps(report["summary"], ensure_ascii=False, indent=1))
    print(f"报告: {OUT_JSON.relative_to(ROOT)} / {OUT_MD.relative_to(ROOT)}")
    print("只读校验:", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
