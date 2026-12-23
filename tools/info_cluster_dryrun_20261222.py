#!/usr/bin/env python3
"""本次抽检通过候选的隔离 dry-run（2026-12-22）。

复用已验证的 employment_discovered_extract 抽取/闸门 + employment_metric_upsert 入库前校验，
只在临时目录里跑；不写真实 status/candidates/gate_log/指标库，不绕验证码/WAF/403。
输出报告到 data/research，供人工拍板。

用法：
    python tools/info_cluster_dryrun_20261222.py
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import socket
import sqlite3
import ssl
import sys
import tempfile
import time
import urllib.error
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "data" / "employment"
RESEARCH = ROOT / "data" / "research"
SPOT = RESEARCH / "info_cluster_spotcheck_clean_20261222.json"
REAL_STATUS = BASE / "employment_report_status.json"
REAL_CANDS = BASE / "employment_report_candidates.json"
DB = ROOT / "data" / "gaokao.db"
REPORT = RESEARCH / "info_cluster_dryrun_20261222.json"
PASS_VERDICTS = ("pass_html", "pass_pdf", "pass_after_retry")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def db_metric_rows() -> int:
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


def main() -> int:
    spot = json.loads(SPOT.read_text(encoding="utf-8"))
    rows = [r for r in spot["rows"] if r.get("verdict") in PASS_VERDICTS]
    # 双页组：同一 (school, grad_year) 多条时先全部保留，报告里标注，由人工择优
    dup_note = [f"{r['school']}|{r['grad_year']}" for r in rows if r.get("dup_group")]
    status_before = json.loads(REAL_STATUS.read_text(encoding="utf-8"))
    cands_before = json.loads(REAL_CANDS.read_text(encoding="utf-8")) if REAL_CANDS.exists() else []
    real_gate_log = BASE / "employment_discovered_gate_log.json"
    hash_status_before = sha(REAL_STATUS)
    hash_cands_before = sha(REAL_CANDS)
    hash_gate_before = sha(real_gate_log)
    db_before = db_metric_rows()

    status_urls = {(s.get("pdf_url") or s.get("official_url") or s.get("index_url") or "")
                   for s in status_before}
    cand_urls = {c.get("source_url") or "" for c in cands_before}
    dup_status = [r["school"] for r in rows if r["url"] in status_urls]
    dup_cands = [r["school"] for r in rows if r["url"] in cand_urls]
    print(f"抽检通过 {len(rows)} 条（verdict ∈ {PASS_VERDICTS}）；"
          f"已在 status {len(dup_status)}；已在 candidates {len(dup_cands)}")
    print(f"其中双页组记录 {len(dup_note)} 条（需人工择优，勿重复入库）")
    if dup_status or dup_cands:
        print("  重复(status):", dup_status, "重复(candidates):", dup_cands)

    tmp = Path(tempfile.mkdtemp(prefix=".dryrun_ic_20261222_", dir=BASE))
    tmp_status = tmp / "status.json"
    tmp_cands = tmp / "candidates.json"
    tmp_reports = tmp / "reports"
    tmp_reports.mkdir(parents=True, exist_ok=True)
    tmp_status.write_text(json.dumps([{
        "school": r["school"], "grad_year": r["grad_year"], "title": r["title"],
        "pdf_url": r["url"], "official_url": r["url"], "index_url": r["url"],
        "source_type": r.get("via") or "xxgk_discovery",
        "status": "discovered", "school_level": True,
    } for r in rows], ensure_ascii=False, indent=1), encoding="utf-8")
    tmp_cands.write_text("[]", encoding="utf-8")

    ext = load_module("dryrun_extract_ic", ROOT / "etl" / "employment_discovered_extract.py")
    import employment_report_import as eri

    for module in (ext, eri):
        module.STATUS = tmp_status
        module.CANDIDATES = tmp_cands
        module.OUTDIR = tmp_reports

    original_fetch = ext.fetch_bytes

    def bounded_fetch(url: str, timeout: int = 30) -> bytes:
        for attempt in range(3):
            try:
                return original_fetch(url, timeout)
            except urllib.error.HTTPError:
                raise  # 403/404 不重试、不绕行
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, socket.gaierror):
                    raise
                if attempt < 2:
                    time.sleep(2)
                    continue
                raise
            except (TimeoutError, ConnectionError, ssl.SSLError):
                if attempt < 2:
                    time.sleep(2)
                    continue
                raise
        raise RuntimeError("unreachable")

    ext.fetch_bytes = bounded_fetch

    print(f"临时工作目录：{tmp.relative_to(ROOT)}")
    print("抽取（只写临时 status/candidates，真实文件与指标库不动）：")
    sys.argv = ["employment_discovered_extract.py", "--apply", "--delay", "0.8"]
    ext_rc = ext.main()
    print("抽取返回码", ext_rc)

    extract_rows = json.loads(tmp_status.read_text(encoding="utf-8"))
    kept_cands = json.loads(tmp_cands.read_text(encoding="utf-8"))
    gate_log_path = tmp / "employment_discovered_gate_log.json"
    gate_log = json.loads(gate_log_path.read_text(encoding="utf-8")) if gate_log_path.exists() else []

    upsert = load_module("dryrun_upsert_ic", ROOT / "etl" / "employment_metric_upsert.py")
    sys.argv = ["employment_metric_upsert.py", "--candidates", str(tmp_cands),
                "--report", str(REPORT)]
    upsert_rc = upsert.main()
    print("upsert 干跑返回码", upsert_rc)

    report = json.loads(REPORT.read_text(encoding="utf-8"))
    report.update({
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_spotcheck": str(SPOT.relative_to(ROOT)),
        "selected_n": len(rows),
        "pass_verdicts": list(PASS_VERDICTS),
        "dup_group_records": dup_note,
        "temp_dir": str(tmp.relative_to(ROOT)),
        "extracted_candidates": kept_cands,
        "extract_summary": {
            "ok": sum(1 for x in extract_rows if x.get("status") == "ok"),
            "failed": sum(1 for x in extract_rows if x.get("status") != "ok"),
            "gate_kept": sum(x.get("gate_kept") or 0 for x in extract_rows),
            "gate_dropped": sum(x.get("gate_dropped") or 0 for x in extract_rows),
            "candidates": len(kept_cands),
        },
        "extract_rows": [{
            "school": x.get("school"), "grad_year": x.get("grad_year"),
            "status": x.get("status"), "text_chars": x.get("text_chars"),
            "gate_kept": x.get("gate_kept"), "gate_dropped": x.get("gate_dropped"),
            "error": x.get("error", ""), "attachment_url": x.get("attachment_url", ""),
            "source_url": x.get("pdf_url") or x.get("official_url") or x.get("index_url"),
        } for x in extract_rows],
        "gate_log": gate_log,
        "integrity": {
            "real_status_sha_before": hash_status_before,
            "real_status_sha_after": sha(REAL_STATUS),
            "real_candidates_sha_before": hash_cands_before,
            "real_candidates_sha_after": sha(REAL_CANDS),
            "real_gate_log_sha_before": hash_gate_before,
            "real_gate_log_sha_after": sha(real_gate_log),
            "db_metric_rows_before": db_before,
            "db_metric_rows_after": db_metric_rows(),
        },
    })
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    print("\n可写入候选（school / grad_year / metric / value / source_url）：")
    for x in report.get("to_insert", []):
        print(f"  {x['school']} | {x['grad_year']} | {x['metric_code']} | "
              f"{x['value']}{x.get('unit', '')} | {x.get('source_url')}")
    print("报告:", REPORT.relative_to(ROOT))
    print("真实文件未变:", sha(REAL_STATUS) == hash_status_before,
          sha(REAL_CANDS) == hash_cands_before,
          sha(real_gate_log) == hash_gate_before,
          "DB 行数", db_before, "->", db_metric_rows())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
