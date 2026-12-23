#!/usr/bin/env python3
"""受保护隔离 4 条就业指标层次错配行（2026-12-21 用户拍板）。

目标来自只读预演清单：
  data/audit/employment_scope_mismatch_quarantine_proposal_20261221.json

模式：
  默认          只读预检 + 干跑，绝不写库
  --apply       建快照 → 写库 → 读回验收 → 双闸门；任一不过自动回滚
  --rollback    手工回滚（需 --snapshot）

约定（沿用 tools/quarantine_employment_rate_cutoff.py）：
  不删行；confidence→low；note 前置 [QUARANTINED] 并保留原 confidence。
活库为 WAL 模式，快照必须用 backup API；回滚须清 -wal/-shm 后覆盖裸文件。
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

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
BASE = ROOT / "data" / "audit"
PROPOSAL = BASE / "employment_scope_mismatch_quarantine_proposal_20261221.json"
RESULT_JSON = BASE / "employment_scope_mismatch_quarantine_result_20261221.json"
RESULT_MD = BASE / "employment_scope_mismatch_quarantine_result_20261221.md"
MARK = "[QUARANTINED]"
LIVE = ("coalesce(note,'') NOT LIKE '%[QUARANTINED]%' "
        "AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'")
EXPECTED_ROWS = 502
EXPECTED_LIVE_BEFORE = 372
EXPECTED_LIVE_AFTER = 368
EXPECTED_Q_BEFORE = 130
EXPECTED_Q_AFTER = 134
# 22:11 与 22:32 两次独立计算一致；用于识别 WAL 检查点造成的裸文件哈希漂移
EXPECTED_METRIC_DIGEST = "83941fdd27438459"


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)


def table_names(con: sqlite3.Connection) -> list[str]:
    return [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def table_digests(path: Path) -> dict[str, tuple[int, str]]:
    con = connect_ro(path)
    try:
        out = {}
        for t in table_names(con):
            h = hashlib.sha256()
            n = 0
            for row in con.execute(f'SELECT * FROM "{t}"'):
                n += 1
                h.update(repr(row).encode("utf-8", "replace"))
            out[t] = (n, h.hexdigest()[:16])
        return out
    finally:
        con.close()


def schema_fingerprint(path: Path) -> str:
    con = connect_ro(path)
    try:
        text = "\n".join(f"{t}|{n}|{s or ''}" for t, n, s in con.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    finally:
        con.close()


def metric_digest(path: Path) -> str:
    con = connect_ro(path)
    try:
        h = hashlib.sha256()
        for row in con.execute("SELECT * FROM ref_employment_metric ORDER BY metric_id"):
            h.update(repr(row).encode("utf-8", "replace"))
        return h.hexdigest()[:16]
    finally:
        con.close()


def counts(path: Path) -> dict[str, int]:
    con = connect_ro(path)
    try:
        total = con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
        live = con.execute("SELECT COUNT(*) FROM ref_employment_metric WHERE " + LIVE).fetchone()[0]
        quarantined = con.execute(
            "SELECT COUNT(*) FROM ref_employment_metric WHERE coalesce(note,'') LIKE '%[QUARANTINED]%'"
        ).fetchone()[0]
        return {"total": total, "live": live, "quarantined": quarantined}
    finally:
        con.close()


def row_by_id(con: sqlite3.Connection, mid: int) -> dict | None:
    cols = [r[1] for r in con.execute("PRAGMA table_info(ref_employment_metric)")]
    r = con.execute("SELECT * FROM ref_employment_metric WHERE metric_id=?", (mid,)).fetchone()
    return dict(zip(cols, r)) if r else None


def preflight() -> dict:
    proposal = json.loads(PROPOSAL.read_text(encoding="utf-8"))
    targets = proposal["targets"]
    if len(targets) != 4:
        raise SystemExit("预演清单目标不是 4 条，拒绝继续")
    live_sha = sha(DB)
    c = counts(DB)
    if c["total"] != EXPECTED_ROWS or c["live"] != EXPECTED_LIVE_BEFORE or c["quarantined"] != EXPECTED_Q_BEFORE:
        raise SystemExit(f"活库计数偏离预演：{c}")
    md = metric_digest(DB)
    if md != EXPECTED_METRIC_DIGEST:
        raise SystemExit(f"指标表逻辑摘要偏离预演：{md}")
    con = connect_ro(DB)
    try:
        prepared = []
        for t in targets:
            r = row_by_id(con, t["metric_id"])
            if r is None:
                raise SystemExit(f"metric {t['metric_id']} 不存在")
            for k in ("school_id", "grad_year", "metric_code", "level_scope", "value_num",
                      "confidence", "source_type", "source_url"):
                if r[k] != t[k]:
                    raise SystemExit(f"metric {t['metric_id']} 的 {k} 偏离预演：{r[k]!r} != {t[k]!r}")
            if MARK in (r["note"] or ""):
                raise SystemExit(f"metric {t['metric_id']} 已隔离，拒绝重复处理")
            cp = row_by_id(con, t["counterpart"]["metric_id"])
            if cp is None or MARK in (cp["note"] or "") or cp["value_num"] != t["counterpart"]["value_num"]:
                raise SystemExit(f"metric {t['metric_id']} 的正确对应行不可用")
            new_note = t["proposed_note_prefix"] + (r["note"] or "")
            prepared.append({"metric_id": t["metric_id"], "before": r, "new_note": new_note})
    finally:
        con.close()
    return {"live_sha": live_sha, "counts": c, "metric_digest": md, "prepared": prepared,
            "proposal_sha": sha(PROPOSAL)}


def snapshot_db(src: Path, dst: Path) -> dict:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        raise SystemExit(f"快照已存在，拒绝覆盖：{dst}")
    source = connect_ro(src)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    meta = {
        "label": "pre_scope_quarantine",
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_sha256": sha(src), "snapshot_sha256": sha(dst),
        "metric_rows": EXPECTED_ROWS, "metric_logical_digest": metric_digest(dst),
        "target_ids": [p["metric_id"] for p in PREPARED],
    }
    dst.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta


def apply_updates(prepared: list[dict]) -> None:
    con = sqlite3.connect(DB)
    try:
        with con:
            for p in prepared:
                r = p["before"]
                cur = con.execute(
                    "UPDATE ref_employment_metric SET confidence='low', note=? "
                    "WHERE metric_id=? AND note=? AND confidence=?",
                    (p["new_note"], p["metric_id"], r["note"] or "", r["confidence"]))
                if cur.rowcount != 1:
                    raise SystemExit(f"metric {p['metric_id']} 更新命中 {cur.rowcount} 行，中止")
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        con.close()


def readback(prepared: list[dict], snap_digests: dict, schema_before: str) -> dict:
    checks = []
    con = connect_ro(DB)
    try:
        for p in prepared:
            r = row_by_id(con, p["metric_id"])
            b = p["before"]
            bad = []
            if r is None:
                bad.append("row missing")
            else:
                for k, v in b.items():
                    if k in ("confidence", "note"):
                        continue
                    if r[k] != v:
                        bad.append(f"{k}: {v!r} -> {r[k]!r}")
                if r["confidence"] != "low":
                    bad.append(f"confidence: {r['confidence']!r}")
                if r["note"] != p["new_note"]:
                    bad.append("note mismatch")
            checks.append({"check": f"metric_{p['metric_id']}_field_by_field",
                           "pass": not bad, "mismatches": bad})
    finally:
        con.close()
    c = counts(DB)
    checks.append({"check": "counts", "expected": {"total": EXPECTED_ROWS, "live": EXPECTED_LIVE_AFTER,
                                                    "quarantined": EXPECTED_Q_AFTER},
                   "actual": c, "pass": c == {"total": EXPECTED_ROWS, "live": EXPECTED_LIVE_AFTER,
                                              "quarantined": EXPECTED_Q_AFTER}})
    now_digests = table_digests(DB)
    changed_tables = {t for t in snap_digests if snap_digests[t] != now_digests.get(t)}
    checks.append({"check": "only_metric_table_changed", "changed": sorted(changed_tables),
                   "pass": changed_tables == {"ref_employment_metric"}})
    schema_after = schema_fingerprint(DB)
    checks.append({"check": "schema_unchanged", "pass": schema_after == schema_before,
                   "before": schema_before[:16], "after": schema_after[:16]})
    checks.append({"check": "db_hash_changed", "pass": sha(DB) != PREFLIGHT["live_sha"],
                   "before": PREFLIGHT["live_sha"][:16], "after": sha(DB)[:16]})
    return {"checks": checks, "pass": all(x["pass"] for x in checks)}


def run_gates() -> list[dict]:
    out = []
    for name, tool in (("healthcheck_strict", "healthcheck.py"),
                       ("authority_audit_strict", "data_authority_audit.py")):
        proc = subprocess.run([sys.executable, str(ROOT / "tools" / tool), "--strict"],
                              cwd=str(ROOT), capture_output=True, text=True, timeout=900)
        tail = (proc.stdout or proc.stderr or "").strip().splitlines()[-6:]
        out.append({"check": name, "rc": proc.returncode, "pass": proc.returncode == 0,
                    "tail": tail})
    return out


def rollback(db_path: Path, snapshot: Path) -> dict:
    for suffix in ("-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    expected = sha(snapshot)
    db_path.write_bytes(snapshot.read_bytes())
    for suffix in ("-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            p.unlink()
    restored = sha(db_path)
    c = counts(db_path)
    return {"snapshot": str(snapshot), "expected_sha": expected, "restored_sha": restored,
            "restored_counts": c, "pass": restored == expected and c["total"] == EXPECTED_ROWS}


def write_reports(payload: dict) -> None:
    lines = [
        "# 层次错配 4 条隔离 — 受保护写库结果",
        "",
        "- 模式：" + payload["mode"],
        "- 生成时间：" + payload["generated_at"],
        "- 总体：" + ("通过" if payload["all_pass"] else "失败（已回滚或拒绝）"),
        "- 快照：`" + payload.get("snapshot", "-") + "`",
        "- 行数/存活/隔离：" + str(payload.get("counts_before")) + " → " + str(payload.get("counts_after")),
        "",
        "## 逐项验收",
        "",
    ]
    for c in payload.get("readback", {}).get("checks", []):
        lines.append("- " + ("PASS" if c["pass"] else "FAIL") + " **" + c["check"] + "**：" +
                     json.dumps(c, ensure_ascii=False))
    for g in payload.get("gates", []):
        lines.append("- " + ("PASS" if g["pass"] else "FAIL") + " **" + g["check"] +
                     "**：rc=" + str(g["rc"]))
    if payload.get("rollback_report"):
        lines += ["", "## 回滚", "", json.dumps(payload["rollback_report"], ensure_ascii=False)]
    RESULT_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    RESULT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")


PREPARED: list[dict] = []
PREFLIGHT: dict = {}


def main() -> int:
    global PREPARED, PREFLIGHT
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--rollback", action="store_true")
    ap.add_argument("--snapshot")
    args = ap.parse_args()
    if args.rollback and not args.snapshot:
        raise SystemExit("rollback 必须显式 --snapshot")
    if args.rollback:
        r = rollback(DB, Path(args.snapshot))
        print(json.dumps(r, ensure_ascii=False))
        return 0 if r["pass"] else 1

    PREFLIGHT = preflight()
    PREPARED = PREFLIGHT["prepared"]
    print("预检通过：sha=" + PREFLIGHT["live_sha"][:16] +
          " 计数=" + json.dumps(PREFLIGHT["counts"], ensure_ascii=False) +
          " 逻辑摘要=" + PREFLIGHT["metric_digest"])
    for p in PREPARED:
        print("待隔离 metric", p["metric_id"], p["before"]["school_id"],
              p["before"]["grad_year"], p["before"]["level_scope"], p["before"]["value_num"])
    if not args.apply:
        print("[DRY-RUN] 未修改任何数据。加 --apply 执行。")
        return 0

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    snap = ROOT / "data" / "snapshots" / f"gaokao_{ts}_pre_scope_quarantine.db"
    meta = snapshot_db(DB, snap)
    print("快照：" + snap.name + " sha=" + meta["snapshot_sha256"][:16])
    snap_digests = table_digests(snap)
    schema_before = schema_fingerprint(snap)
    counts_before = counts(DB)

    rb = {"checks": [], "pass": False}
    gates: list[dict] = []
    rollback_report = None
    all_pass = False
    try:
        apply_updates(PREPARED)
        rb = readback(PREPARED, snap_digests, schema_before)
        gates = run_gates()
        all_pass = rb["pass"] and all(g["pass"] for g in gates)
    except Exception as e:
        print("写库或读回异常：" + repr(e), file=sys.stderr)
    if not all_pass:
        rollback_report = rollback(DB, snap)
        print("验收失败，已回滚：" + json.dumps(rollback_report, ensure_ascii=False), file=sys.stderr)

    payload = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "apply", "live_db_written": True,
        "proposal": str(PROPOSAL.relative_to(ROOT)),
        "proposal_sha256": PREFLIGHT["proposal_sha"],
        "target_ids": [p["metric_id"] for p in PREPARED],
        "snapshot": str(snap),
        "snapshot_meta": meta,
        "db_sha_before": PREFLIGHT["live_sha"],
        "db_sha_after": sha(DB),
        "counts_before": counts_before,
        "counts_after": counts(DB),
        "readback": rb, "gates": gates,
        "rollback": rollback_report, "all_pass": bool(all_pass and not rollback_report),
    }
    write_reports(payload)
    print("总体：" + ("PASS" if payload["all_pass"] else "FAIL") +
          " 报告：" + str(RESULT_MD.relative_to(ROOT)))
    return 0 if payload["all_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
