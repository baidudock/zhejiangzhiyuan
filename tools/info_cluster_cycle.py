#!/usr/bin/env python3
"""信息聚类低频周期任务：digest（每日摘要）/ rebuild（每周快照重建）。

铁律：
  - 不写业务库；所有数据库访问均为 mode=ro。
  - digest 只做离线增量发现 + 差异摘要，不联网抓站、不入队、不过闸、不写指标库。
  - rebuild 只重建 P1/P2/P3 的只读快照文件，并跑 P0–P4 自检。
  - 外部推送渠道未配置；结果以 JSON/Markdown 交付，由自动化概览汇总。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
DATA = ROOT / "data"
RESEARCH = DATA / "research"
DB = DATA / "gaokao.db"
STATUS = DATA / "employment" / "employment_report_status.json"
CANDS = DATA / "employment" / "employment_report_candidates.json"
GATE_LOG = DATA / "employment" / "employment_discovered_gate_log.json"
DIGEST_JSON = RESEARCH / "info_cluster_digest_latest.json"
DIGEST_MD = RESEARCH / "info_cluster_digest_latest.md"
REBUILD_JSON = RESEARCH / "info_cluster_rebuild_latest.json"


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def run(cmd: list[str]) -> tuple[int, str]:
    p = subprocess.run(cmd, cwd=ROOT, text=True, capture_output=True)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def db_hash() -> str:
    h = hashlib.sha256()
    with DB.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def db_counts() -> dict[str, int]:
    con = sqlite3.connect(f"file:{DB.resolve()}?mode=ro", uri=True)
    try:
        return {
            "ref_employment_metric": con.execute(
                "SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0],
            "max_metric_id": con.execute(
                "SELECT COALESCE(MAX(metric_id),0) FROM ref_employment_metric").fetchone()[0],
            "core_school": con.execute("SELECT COUNT(*) FROM core_school").fetchone()[0],
            "core_program": con.execute("SELECT COUNT(*) FROM core_program").fetchone()[0],
        }
    finally:
        con.close()


def _counter(statuses: list[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for s in statuses:
        k = str(s.get("status") or "")
        out[k] = out.get(k, 0) + 1
    return out


def digest() -> int:
    rc, out = run([PY, str(ROOT / "tools" / "employment_incremental_discover.py"), "--check-only"])
    if rc != 0:
        print("离线增量发现失败：\n" + out[-2000:])
        return 1
    lines = [x.strip() for x in out.splitlines() if x.strip().startswith("{")]
    if not lines:
        print("离线增量发现未返回 JSON 汇总")
        return 1
    disc = json.loads(lines[-1])

    statuses = read_json(STATUS, [])
    cands = read_json(CANDS, [])
    gate = read_json(GATE_LOG, [])
    prev = read_json(DIGEST_JSON, {})
    prev_snap = (prev.get("snapshot") or {}) if isinstance(prev, dict) else {}

    snap = {
        "status_rows": len(statuses) if isinstance(statuses, list) else 0,
        "status_by_state": _counter(statuses if isinstance(statuses, list) else []),
        "candidate_rows": len(cands) if isinstance(cands, list) else 0,
        "gate_rows": len(gate) if isinstance(gate, list) else 0,
        **db_counts(),
        **disc,
    }
    deltas: dict[str, int] = {}
    for k, v in snap.items():
        if isinstance(v, int) and isinstance(prev_snap.get(k), int):
            deltas[k] = v - prev_snap[k]
    changes = [f"{k} {v:+d}" for k, v in deltas.items() if v != 0]
    if not changes:
        changes = ["无变化（离线发现与库内计数均与上次摘要一致）"]

    doc = {
        "generated_at": now(),
        "kind": "daily_digest",
        "policy": ("只读离线摘要：不联网抓站、不入队、不过闸、不写业务库；"
                   "发现链接需人工复核并按快照→干跑→拍板→apply→读回处理。"),
        "discovery": disc,
        "snapshot": snap,
        "deltas_from_previous": deltas,
        "changes": changes,
        "db_sha256": db_hash(),
    }
    DIGEST_JSON.parent.mkdir(parents=True, exist_ok=True)
    DIGEST_JSON.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    md = [
        "# 信息聚类每日摘要",
        "",
        f"- 生成时间：{doc['generated_at']}",
        f"- 变化：{'; '.join(changes)}",
        f"- 就业报告状态：{snap['status_rows']} 条；候选 {snap['candidate_rows']} 条；闸门拒收 {snap['gate_rows']} 条",
        f"- 离线新候选：{disc.get('new_candidates', 0)} 条 / {disc.get('candidate_schools', 0)} 校",
        f"- 指标库：{snap['ref_employment_metric']} 行（max metric_id {snap['max_metric_id']}）",
        "",
        "说明：本摘要不写业务库、不自动入库；新增链接仍需人工复核。",
    ]
    DIGEST_MD.write_text("\n".join(md) + "\n", encoding="utf-8")
    print(json.dumps({
        "digest": str(DIGEST_JSON.relative_to(ROOT)),
        "changes": changes,
        "discovery_new_candidates": disc.get("new_candidates", 0),
        "metric_rows": snap["ref_employment_metric"],
    }, ensure_ascii=False))
    return 0


def rebuild() -> int:
    before = db_hash()
    cmds = [
        [PY, str(ROOT / "tools" / "info_cluster_contract.py")],
        [PY, str(ROOT / "tools" / "info_cluster_build.py")],
        [PY, str(ROOT / "tools" / "reference_layer_build.py")],
        [PY, str(ROOT / "tools" / "info_center_build.py")],
        [PY, str(ROOT / "tools" / "info_channels_build.py")],
        [PY, str(ROOT / "tools" / "test_info_cluster.py")],
        [PY, str(ROOT / "tools" / "test_info_cluster_build.py")],
        [PY, str(ROOT / "tools" / "test_reference_layer.py")],
        [PY, str(ROOT / "tools" / "test_info_center.py")],
        [PY, str(ROOT / "tools" / "test_info_channels.py")],
        [PY, str(ROOT / "tools" / "test_info_ai.py")],
    ]
    steps: list[dict[str, Any]] = []
    rc_all = 0
    for cmd in cmds:
        rc, out = run(cmd)
        if rc != 0:
            rc_all = rc
        steps.append({"cmd": " ".join(Path(c).name for c in cmd), "rc": rc,
                      "tail": out.strip().splitlines()[-3:]})
        print(f"[{rc}] {steps[-1]['cmd']}")
    after = db_hash()
    doc = {
        "generated_at": now(),
        "kind": "weekly_rebuild",
        "policy": "只读重建 P1/P2/P3 快照并跑 P0–P4 自检；不写业务库。",
        "db_sha256_before": before,
        "db_sha256_after": after,
        "db_unchanged": before == after,
        "all_checks_passed": rc_all == 0 and before == after,
        "steps": steps,
    }
    REBUILD_JSON.parent.mkdir(parents=True, exist_ok=True)
    REBUILD_JSON.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({
        "rebuild": str(REBUILD_JSON.relative_to(ROOT)),
        "db_unchanged": doc["db_unchanged"],
        "all_checks_passed": doc["all_checks_passed"],
        "failed_steps": [s["cmd"] for s in steps if s["rc"] != 0],
    }, ensure_ascii=False))
    return 0 if doc["all_checks_passed"] else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=("digest", "rebuild"))
    args = ap.parse_args()
    return digest() if args.mode == "digest" else rebuild()


if __name__ == "__main__":
    raise SystemExit(main())
