#!/usr/bin/env python3
"""2019–2022 历史届次候选的 upsert 写库预演（只读，不写库）。

输入：`data/employment/xxgk_hist_2019_2022_candidates_dryrun.json`
      中的 `candidates`(75) + `recovered_candidates`(18)。

与直接跑 `etl/employment_metric_upsert.py` 不同之处：
  1. 先做**批次内**冲突审计。同校/届/指标/层次/来源 URL 下若出现不同值，
     按铁律「冲突不采信任何一方」整组暂缓，不交给 upsert 插入。
  2. 再把剩余候选交给 upsert 的入库前校验做 dry-run：
     库内已存在 → 跳过；同源重抽/异源不一致 → 冲突；字典/值域/单位不过 → 拒收。
  3. 全程不写 `ref_employment_metric`、不改 status/candidates；
     用 DB 文件哈希 + 指标行数前后对比证明未写。

用法：
    /c/Python314/python.exe tools/xxgk_hist_upsert_dryrun.py
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "data" / "employment"
SRC = BASE / "xxgk_hist_2019_2022_candidates_dryrun.json"
REAL_STATUS = BASE / "employment_report_status.json"
REAL_CANDS = BASE / "employment_report_candidates.json"
DB = ROOT / "data" / "gaokao.db"
REPORT = BASE / "xxgk_hist_upsert_dryrun_20261219.json"
VALUE_EPS = 0.02


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def metric_rows() -> int:
    con = sqlite3.connect(f"file:{DB.resolve()}?mode=ro", uri=True)
    try:
        return con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
    finally:
        con.close()


def load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def full_key(x: dict) -> tuple:
    return (x.get("school", "").strip(), x["metric_code"], x["grad_year"],
            x["level_scope"], x.get("source_url") or "")


def biz_key(x: dict) -> tuple:
    return full_key(x)[:4]


def brief(x: dict) -> dict:
    return {k: x.get(k) for k in (
        "school", "grad_year", "metric_code", "value", "unit",
        "level_scope", "label", "source_url", "source_title")}


def main() -> int:
    src_sha_before = sha(SRC)
    db_sha_before = sha(DB)
    rows_before = metric_rows()
    status_sha_before = sha(REAL_STATUS)
    cands_sha_before = sha(REAL_CANDS)

    data = json.loads(SRC.read_text(encoding="utf-8"))
    all_cands = list(data.get("candidates") or []) + list(data.get("recovered_candidates") or [])
    declared = data.get("combined_kept")
    if declared is not None and declared != len(all_cands):
        raise SystemExit(f"清单自述 combined_kept={declared}，实际候选 {len(all_cands)}，拒绝预演")

    groups: dict[tuple, list[dict]] = defaultdict(list)
    for x in all_cands:
        groups[full_key(x)].append(x)

    eligible: list[dict] = []
    held: list[dict] = []
    dedup_same: list[dict] = []
    for key, items in groups.items():
        vals = [float(x["value"]) for x in items]
        if any(abs(v - vals[0]) > VALUE_EPS for v in vals[1:]):
            held.append({
                "reason": "same_source_value_conflict",
                "key": list(key),
                "values": sorted(set(vals)),
                "candidates": [brief(x) for x in items],
            })
            continue
        eligible.append(items[0])
        if len(items) > 1:
            dedup_same.append({"key": list(key), "values": vals,
                               "candidates": [brief(x) for x in items]})

    # 二次保险：不同来源也不允许同业务键出现互相矛盾的值而不经拍板。
    by_biz: dict[tuple, list[dict]] = defaultdict(list)
    for x in eligible:
        by_biz[biz_key(x)].append(x)
    cross_conflicts = []
    for key, items in by_biz.items():
        vals = [float(x["value"]) for x in items]
        if max(vals) - min(vals) > VALUE_EPS:
            cross_conflicts.append(key)
    if cross_conflicts:
        keyset = set(cross_conflicts)
        kept = []
        for x in eligible:
            if biz_key(x) in keyset:
                held.append({
                    "reason": "different_source_value_conflict",
                    "key": list(full_key(x)),
                    "values": [float(y["value"]) for y in by_biz[biz_key(x)]],
                    "candidates": [brief(y) for y in by_biz[biz_key(x)]],
                })
            else:
                kept.append(x)
        eligible = kept
        # 同一冲突组只留一份说明
        seen: set[tuple] = set()
        uniq = []
        for h in held:
            k = tuple(h["key"][:4])
            if k not in seen:
                seen.add(k)
                uniq.append(h)
        held = uniq

    with tempfile.TemporaryDirectory(prefix=".hist_upsert_dryrun_", dir=BASE) as tmpdir:
        tmp = Path(tmpdir)
        tmp_cands = tmp / "candidates.json"
        tmp_report = tmp / "upsert_report.json"
        tmp_cands.write_text(
            json.dumps(eligible, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

        upsert = load_module("hist_dryrun_upsert", ROOT / "etl" / "employment_metric_upsert.py")
        old_argv = sys.argv
        try:
            sys.argv = ["employment_metric_upsert.py", "--candidates", str(tmp_cands),
                        "--report", str(tmp_report)]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = upsert.main()
        finally:
            sys.argv = old_argv
        upsert_stdout = buf.getvalue()
        if rc != 0:
            print(upsert_stdout)
            raise SystemExit(f"upsert 干跑返回码 {rc}")

        rep = json.loads(tmp_report.read_text(encoding="utf-8"))

    rep.setdefault("skipped_dup", [])
    conserved = (len(eligible) + sum(len(h["candidates"]) for h in held)
                 + sum(len(d["candidates"]) - 1 for d in dedup_same))
    if conserved != len(all_cands):
        raise SystemExit(f"候选守恒校验失败：{conserved} != {len(all_cands)}")
    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": str(SRC.relative_to(ROOT)),
        "read_only": True,
        "db_written": False,
        "summary": {
            "source_candidates": len(all_cands),
            "held_intra_batch_conflict_groups": len(held),
            "held_intra_batch_conflict_candidates": sum(len(h["candidates"]) for h in held),
            "dedup_same_value": len(dedup_same),
            "eligible_for_upsert": len(eligible),
            "upsert_to_insert": len(rep["to_insert"]),
            "upsert_skipped_duplicate": len(rep["skipped_dup"]),
            "upsert_conflicts": len(rep["conflicts"]),
            "upsert_rejected": len(rep["rejected"]),
            "upsert_unmatched_school": len(rep["unmatched"]),
        },
        "held_intra_batch_conflicts": held,
        "dedup_same_value": dedup_same,
        "eligible_candidates": [brief(x) for x in eligible],
        "upsert_report": rep,
        "upsert_stdout": upsert_stdout,
        "integrity": {
            "source_sha_before": src_sha_before,
            "source_sha_after": sha(SRC),
            "db_sha_before": db_sha_before,
            "db_sha_after": sha(DB),
            "metric_rows_before": rows_before,
            "metric_rows_after": metric_rows(),
            "real_status_sha_before": status_sha_before,
            "real_status_sha_after": sha(REAL_STATUS),
            "real_candidates_sha_before": cands_sha_before,
            "real_candidates_sha_after": sha(REAL_CANDS),
        },
    }
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    s = report["summary"]
    print(upsert_stdout.rstrip())
    print(f"\n批次内同源冲突暂缓 {s['held_intra_batch_conflict_groups']} 组 / "
          f"{s['held_intra_batch_conflict_candidates']} 条，"
          f"同值去重 {s['dedup_same_value']} 条")
    for h in held:
        print(f"  暂缓 {h['key'][0]} {h['key'][1]} {h['key'][2]} {h['key'][3]} -> {h['values']}")
    print(f"报告: {REPORT.relative_to(ROOT)}")
    ok = (src_sha_before == report["integrity"]["source_sha_after"]
          and db_sha_before == report["integrity"]["db_sha_after"]
          and rows_before == report["integrity"]["metric_rows_after"]
          and status_sha_before == report["integrity"]["real_status_sha_after"]
          and cands_sha_before == report["integrity"]["real_candidates_sha_after"])
    print("只读校验:", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
