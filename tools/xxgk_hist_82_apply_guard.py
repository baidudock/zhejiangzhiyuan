#!/usr/bin/env python3
"""82 条历史就业指标的「快照 + 受保护 apply + 逐项读回验收 + 回滚」脚本。

模式（默认 --check，绝不写库）：
  --check       只读预检：校验前置哈希/行数/候选，创建回滚快照，产出 readiness 报告
  --verify-only 只验不写：临时副本真实 apply + 6 项 DB 读回，外部 2 项闸门读活库
  --rehearsal   在临时副本上完整走一遍 apply + 读回（不碰活库，跳过外部巡检）
  --apply       真正写库；任何一项验收不过就自动从快照回滚
  --rollback    手工回滚（需 --snapshot）

铁律：
  - 前置哈希必须与 `xxgk_hist_upsert_dryrun_final_20261219.json` 记录一致，
    否则说明期间有其他写入，拒绝 apply。
  - apply 候选每次都从最终预演报告再生，并再跑一次 ETL dry-run 确认 82/0/0/0/0。
  - 成功判据不只是行数：82 条逐条按 UNIQUE 键读回比对值/单位/来源/置信度/note，
    新增键集合必须与预期完全一致，其余表行数与 schema 指纹不变。
  - 外部闸门 healthcheck --strict 与 data_authority_audit --strict 必须 rc=0。
  - 快照用 sqlite backup API（活库是 WAL 模式，不能直接复制裸文件）。

用法：
    /c/Python314/python.exe tools/xxgk_hist_82_apply_guard.py --check
    /c/Python314/python.exe tools/xxgk_hist_82_apply_guard.py --rehearsal
    /c/Python314/python.exe tools/xxgk_hist_82_apply_guard.py --apply --snapshot <快照.db>
    /c/Python314/python.exe tools/xxgk_hist_82_apply_guard.py --rollback --snapshot <快照.db>
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "data" / "employment"
SNAP_DIR = ROOT / "data" / "snapshots"
DB = ROOT / "data" / "gaokao.db"
FINAL = BASE / "xxgk_hist_upsert_dryrun_final_20261219.json"
REAL_STATUS = BASE / "employment_report_status.json"
REAL_CANDS = BASE / "employment_report_candidates.json"
READINESS_JSON = BASE / "xxgk_hist_82_apply_readiness_20261219.json"
READINESS_MD = BASE / "xxgk_hist_82_apply_readiness_20261219.md"
APPLY_JSON = BASE / "xxgk_hist_82_apply_result_20261219.json"
APPLY_MD = BASE / "xxgk_hist_82_apply_result_20261219.md"
VERIFY_JSON = BASE / "xxgk_hist_82_apply_verify_only_20261219.json"
VERIFY_MD = BASE / "xxgk_hist_82_apply_verify_only_20261219.md"
VALUE_EPS = 0.02


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)


def snapshot_db(src: Path, dst: Path) -> str:
    """WAL 库必须用 backup API 快照；返回快照文件哈希。"""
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
    return sha(dst)


def snapshot_status(snap: Path, live_sha: str) -> dict:
    """校验回滚快照是否仍对应当前活库（供 --verify-only / --apply 前置用）。"""
    sidecar = snap.with_suffix(".json")
    out: dict[str, Any] = {"snapshot": str(snap), "sidecar": str(sidecar),
                           "live_sha": live_sha}
    if not snap.exists() or not sidecar.exists():
        return {**out, "pass": False, "reason": "快照或 sidecar 不存在"}
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
    out.update({
        "snapshot_sha": sha(snap), "meta_snapshot_sha": meta.get("snapshot_sha256"),
        "meta_source_sha": meta.get("source_sha256"), "meta_rows": meta.get("metric_rows"),
    })
    out["pass"] = (out["snapshot_sha"] == out["meta_snapshot_sha"]
                   and out["meta_source_sha"] == live_sha
                   and out["meta_rows"] == 420)
    return out


def row_count(path: Path, table: str = "ref_employment_metric") -> int:
    con = connect_ro(path)
    try:
        return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        con.close()


def all_table_counts(path: Path) -> dict[str, int]:
    con = connect_ro(path)
    try:
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        return {n: con.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0]
                for n in names}
    finally:
        con.close()


def schema_fingerprint(path: Path) -> str:
    con = connect_ro(path)
    try:
        text = "\n".join(
            f"{t}|{n}|{s or ''}" for t, n, s in con.execute(
                "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()
    finally:
        con.close()


def all_keys(path: Path) -> set[tuple]:
    con = connect_ro(path)
    try:
        return {(r[0], r[1], r[2], r[3], r[4] or "") for r in con.execute(
            "SELECT school_id,metric_code,grad_year,level_scope,source_url "
            "FROM ref_employment_metric")}
    finally:
        con.close()


def prepare_candidates(final: dict, tmpdir: Path) -> tuple[Path, list[dict]]:
    rows = list(final["upsert_report"]["to_insert"])
    if len(rows) != 82 or final["summary"]["upsert_to_insert"] != 82:
        raise SystemExit("最终预演报告的 82 条不成立，拒绝继续")
    path = tmpdir / "candidates.json"
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return path, rows


def dry_run_verify(db_path: Path, candidates: Path, upsert: Any) -> dict:
    report_path = candidates.with_name("dry_report.json")
    old_argv = sys.argv
    try:
        sys.argv = ["employment_metric_upsert.py", "--candidates", str(candidates),
                    "--report", str(report_path)]
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = upsert.main()
    finally:
        sys.argv = old_argv
    if rc != 0:
        raise SystemExit(f"ETL dry-run 返回 {rc}：{buf.getvalue()}")
    rep = json.loads(report_path.read_text(encoding="utf-8"))
    s = {k: len(rep.get(k) or []) for k in
         ("to_insert", "skipped_dup", "conflicts", "rejected", "unmatched")}
    if s != {"to_insert": 82, "skipped_dup": 0, "conflicts": 0,
             "rejected": 0, "unmatched": 0}:
        raise SystemExit(f"ETL dry-run 与预期不符：{s}")
    return {"stdout": buf.getvalue(), "counts": s}


def run_apply(db_path: Path, candidates: Path, upsert: Any) -> str:
    old_argv = sys.argv
    try:
        sys.argv = ["employment_metric_upsert.py", "--apply",
                    "--candidates", str(candidates)]
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = upsert.main()
    finally:
        sys.argv = old_argv
    if rc != 0:
        raise SystemExit(f"ETL --apply 返回 {rc}：{buf.getvalue()}")
    return buf.getvalue()


def readback(db_path: Path, expected: list[dict], before_keys: set[tuple],
             rows_before: int, tables_before: dict[str, int],
             schema_before: str, upsert: Any) -> dict:
    checks: list[dict] = []
    con = connect_ro(db_path)
    con.row_factory = sqlite3.Row
    try:
        schools = upsert.load_school_index(con)
        indicators = upsert.load_dict(con)
        rows_after = con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
        checks.append({"check": "row_count", "expected": rows_before + 82,
                       "actual": rows_after, "pass": rows_after == rows_before + 82})

        after_keys = all_keys(db_path)
        added = after_keys - before_keys
        removed = before_keys - after_keys
        want_keys = {(schools[(x["school"]).strip()], x["metric_code"],
                      int(x["grad_year"]), x["level_scope"],
                      x.get("source_url") or "") for x in expected}
        checks.append({"check": "new_key_set_exact",
                       "expected": len(want_keys), "actual": len(added),
                       "extra": len(added - want_keys), "missing": len(want_keys - added),
                       "removed": len(removed),
                       "pass": added == want_keys and not removed})

        mismatches = []
        for x in expected:
            key = (schools[(x["school"]).strip()], x["metric_code"],
                   int(x["grad_year"]), x["level_scope"], x.get("source_url") or "")
            rows = con.execute(
                """SELECT value_num,unit,source_type,source_title,source_url,confidence,note
                     FROM ref_employment_metric
                    WHERE school_id=? AND metric_code=? AND grad_year=?
                      AND level_scope=? AND source_url=?""", key).fetchall()
            ind = indicators[x["metric_code"]]
            want_note = (x.get("snippet") or "")[:180]
            if len(rows) != 1:
                mismatches.append({"key": key, "reason": f"命中 {len(rows)} 行"})
                continue
            r = rows[0]
            problems = []
            if r["value_num"] is None or abs(r["value_num"] - float(x["value"])) > VALUE_EPS:
                problems.append("value")
            if r["unit"] != ind["unit_canonical"]:
                problems.append("unit")
            if r["source_type"] != "official_school":
                problems.append("source_type")
            if r["confidence"] != "high":
                problems.append("confidence")
            if (r["source_title"] or "") != (x.get("source_title") or ""):
                problems.append("source_title")
            if (r["note"] or "") != want_note:
                problems.append("note")
            if problems:
                mismatches.append({"key": key, "fields": problems})
        checks.append({"check": "82_rows_field_by_field", "expected": 82,
                       "actual": 82 - len(mismatches), "mismatches": mismatches[:20],
                       "pass": not mismatches})

        tables_after = all_table_counts(db_path)
        changed = {k: (tables_before.get(k), v) for k, v in tables_after.items()
                   if k != "ref_employment_metric" and tables_before.get(k) != v}
        checks.append({"check": "other_tables_unchanged", "changed": changed,
                       "pass": not changed})

        schema_after = schema_fingerprint(db_path)
        checks.append({"check": "schema_unchanged", "before": schema_before[:16],
                       "after": schema_after[:16], "pass": schema_after == schema_before})
    finally:
        con.close()
    return {"checks": checks, "pass": all(c["pass"] for c in checks)}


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
    """只在受保护 apply 失败/手工要求时调用；WAL/SHM 必须一并清掉。"""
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
    rows = row_count(db_path)
    return {"snapshot": str(snapshot), "expected_sha": expected,
            "restored_sha": restored, "restored_rows": rows,
            "pass": restored == expected and rows == 420}


def write_reports(stem_json: Path, stem_md: Path, payload: dict, lines: list[str]) -> None:
    stem_json.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n",
                         encoding="utf-8")
    stem_md.write_text("\n".join(lines) + "\n", encoding="utf-8")


def preflight(db_path: Path, final: dict) -> dict:
    integ = final["integrity"]
    db_sha = sha(db_path)
    rows = row_count(db_path)
    if integ["db_sha_before"] != db_sha:
        raise SystemExit(f"活库哈希偏离最终预演：{db_sha[:16]} ≠ {integ['db_sha_before'][:16]}")
    if integ["metric_rows_before"] != rows:
        raise SystemExit(f"活库行数偏离最终预演：{rows}")
    if sha(REAL_STATUS) != integ["real_status_sha_before"]:
        raise SystemExit("status 文件已变化，拒绝继续")
    if sha(REAL_CANDS) != integ["real_candidates_sha_before"]:
        raise SystemExit("真实候选文件已变化，拒绝继续")
    return {"db_sha": db_sha, "rows": rows}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--rehearsal", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--rollback", action="store_true")
    ap.add_argument("--snapshot", default="")
    args = ap.parse_args()
    if sum((args.check, args.verify_only, args.rehearsal, args.apply,
            args.rollback)) > 1:
        raise SystemExit("模式参数互斥")
    mode = ("apply" if args.apply else "rehearsal" if args.rehearsal else
            "rollback" if args.rollback else "verify-only" if args.verify_only
            else "check")

    final = json.loads(FINAL.read_text(encoding="utf-8"))
    upsert = load_module("guard_upsert", ROOT / "etl" / "employment_metric_upsert.py")
    upsert.DB = DB

    if mode == "rollback":
        if not args.snapshot:
            raise SystemExit("rollback 必须显式 --snapshot")
        r = rollback(DB, Path(args.snapshot))
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return 0 if r["pass"] else 1

    if mode == "check":
        pre = preflight(DB, final)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        snap = SNAP_DIR / f"gaokao_{stamp}_pre_hist82_apply.db"
        snap_sha = snapshot_db(DB, snap)
        sidecar = snap.with_suffix(".json")
        sidecar.write_text(json.dumps({
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "source_db": str(DB.relative_to(ROOT)), "source_sha256": pre["db_sha"],
            "snapshot": snap.name, "snapshot_sha256": snap_sha,
            "metric_rows": pre["rows"], "purpose": "rollback point for hist82 apply",
        }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        with tempfile.TemporaryDirectory(prefix=".hist82_check_", dir=BASE) as td:
            cands, rows = prepare_candidates(final, Path(td))
            dry = dry_run_verify(DB, cands, upsert)
        payload = {
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "mode": "check", "db_written": False,
            "preflight": pre, "snapshot": str(snap), "snapshot_sha256": snap_sha,
            "dry_run": dry, "candidate_count": len(rows),
            "planned_apply_command":
                f"/c/Python314/python.exe tools/xxgk_hist_82_apply_guard.py "
                f"--apply --snapshot {snap}",
            "planned_rollback_command":
                f"/c/Python314/python.exe tools/xxgk_hist_82_apply_guard.py "
                f"--rollback --snapshot {snap}",
            "acceptance_checks": [
                {"check": "row_count", "expected": "420 -> 502"},
                {"check": "new_key_set_exact", "expected": "新增键集合 == 82 条预期键，无多余/缺失/删除"},
                {"check": "82_rows_field_by_field",
                 "expected": "逐条 value/unit/source_type/source_title/source_url/confidence/note 全匹配"},
                {"check": "other_tables_unchanged", "expected": "除 ref_employment_metric 外所有表行数不变"},
                {"check": "schema_unchanged", "expected": "sqlite_master 指纹不变"},
                {"check": "healthcheck_strict", "expected": "rc=0"},
                {"check": "authority_audit_strict", "expected": "rc=0 且 0 错 0 警"},
                {"check": "db_hash_changed", "expected": "写库后哈希 != 写库前哈希"},
            ],
            "integrity": {"db_sha_after": sha(DB), "metric_rows_after": row_count(DB)},
        }
        lines = [
            "# 82 条历史就业指标 apply 预检与回滚快照（只读，未写库）",
            "",
            f"- 活库：`{pre['db_sha'][:16]}…`，`ref_employment_metric` {pre['rows']} 行；"
            "与最终预演报告一致。",
            f"- 回滚快照：`{snap}`（SHA-256 `{snap_sha[:16]}…`）；"
            f"sidecar `{sidecar.name}`。",
            f"- 候选：从最终预演报告再生 {len(rows)} 条；ETL dry-run "
            f"{dry['counts']}，与预演一致。",
            "- 本次**没有执行 apply**，活库未被写入；快照只是只读副本。",
            "",
            "## --apply 后逐项读回验收",
            "",
        ]
        lines += [f"{i}. **{c['check']}** — {c['expected']}"
                  for i, c in enumerate(payload["acceptance_checks"], 1)]
        lines += [
            "",
            "## 操作命令",
            "",
            f"写库：`{payload['planned_apply_command']}`",
            "",
            f"回滚：`{payload['planned_rollback_command']}`",
            "",
            "任何一项验收不过，脚本自动从快照回滚并复核 420 行与快照哈希；"
            "健康巡检/权威审计失败同样触发回滚。",
        ]
        write_reports(READINESS_JSON, READINESS_MD, payload, lines)
        print(json.dumps({"snapshot": str(snap), "dry_run": dry["counts"],
                          "db_sha": pre["db_sha"][:16], "db_written": False},
                         ensure_ascii=False, indent=1))
        return 0

    if mode == "verify-only":
        # DB 相关 6 项在临时副本上真实跑一遍（不是纸面推演）；
        # 外部闸门 2 项直接读活库——正式 apply 时它们看到的正是活库。
        pre = preflight(DB, final)
        snap_path = (Path(args.snapshot) if args.snapshot else
                     Path(json.loads(READINESS_JSON.read_text(encoding="utf-8"))["snapshot"]))
        snap_ok = snapshot_status(snap_path, pre["db_sha"])
        with tempfile.TemporaryDirectory(prefix=".hist82_verify_", dir=BASE) as td:
            temp_dir = Path(td)
            temp_db = temp_dir / "gaokao.db"
            src = connect_ro(DB)
            dst = sqlite3.connect(temp_db)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            temp_sha_before = sha(temp_db)
            upsert.DB = temp_db
            tables_before = all_table_counts(temp_db)
            schema_before = schema_fingerprint(temp_db)
            keys_before = all_keys(temp_db)
            cands, rows = prepare_candidates(final, temp_dir)
            dry = dry_run_verify(temp_db, cands, upsert)
            stdout = run_apply(temp_db, cands, upsert)
            rb = readback(temp_db, rows, keys_before, pre["rows"],
                          tables_before, schema_before, upsert)
            temp_sha_after = sha(temp_db)
        db_hash_check = {"check": "db_hash_changed", "before": temp_sha_before[:16],
                         "after": temp_sha_after[:16],
                         "pass": temp_sha_after != temp_sha_before}
        gates = run_gates()
        checks = list(rb["checks"]) + [db_hash_check] + gates
        all_pass = (rb["pass"] and db_hash_check["pass"]
                    and all(g["pass"] for g in gates)
                    and snap_ok["pass"] and len(checks) == 8
                    and sha(DB) == pre["db_sha"] and row_count(DB) == 420)
        payload = {
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "mode": "verify-only", "db_written": False, "live_db_untouched": True,
            "preflight": pre, "snapshot_readiness": snap_ok,
            "dry_run": dry["counts"], "apply_stdout": stdout,
            "db_checks_run_on": "临时副本（sqlite backup，用完即删）",
            "gates_run_on": "活库（healthcheck / 权威审计只读）",
            "checks": checks, "all_pass": bool(all_pass),
            "integrity": {"live_sha_before": pre["db_sha"],
                          "live_sha_after": sha(DB),
                          "live_rows_before": pre["rows"],
                          "live_rows_after": row_count(DB)},
        }
        lines = [
            "# 82 条写库 8 项验收的只验证干跑（未写库）",
            "",
            f"- 前置：活库 `{pre['db_sha'][:16]}…` / {pre['rows']} 行；"
            f"回滚快照 readiness：{'PASS' if snap_ok['pass'] else 'FAIL'}。",
            f"- 候选 ETL dry-run：{dry['counts']}。",
            "- DB 相关 6 项在临时副本上**真实执行 apply 后**逐项读回；"
            "外部闸门 2 项直接读活库；临时副本已删除，活库未被写入。",
            f"- 总体：**{'8/8 全部通过' if all_pass else '存在失败项'}**。",
            "",
            "## 逐项结果",
            "",
        ]
        for i, c in enumerate(checks, 1):
            lines.append(f"{i}. {'PASS' if c['pass'] else 'FAIL'} **{c['check']}**："
                         f"{json.dumps(c, ensure_ascii=False)[:260]}")
        lines += ["", "正式写库命令：",
                  f"`/c/Python314/python.exe tools/xxgk_hist_82_apply_guard.py "
                  f"--apply --snapshot {snap_path}`", ""]
        write_reports(VERIFY_JSON, VERIFY_MD, payload, lines)
        print(json.dumps({"mode": "verify-only", "all_pass": bool(all_pass),
                          "snapshot_ready": snap_ok["pass"],
                          "checks": [c["pass"] for c in checks],
                          "live_sha": sha(DB)[:16], "live_rows": row_count(DB)},
                         ensure_ascii=False, indent=1))
        return 0 if all_pass else 1

    # rehearsal / apply：目标库与库哈希
    target_db = DB
    rehearsal = mode == "rehearsal"
    tmp_ctx = None
    if rehearsal:
        tmp_ctx = tempfile.TemporaryDirectory(prefix=".hist82_rehearsal_", dir=BASE)
        target_db = Path(tmp_ctx.name) / "gaokao.db"
        rsh = connect_ro(DB)
        dst = sqlite3.connect(target_db)
        try:
            rsh.backup(dst)
        finally:
            dst.close()
            rsh.close()
    else:
        if not args.snapshot:
            raise SystemExit("apply 必须显式 --snapshot")
        snap_path = Path(args.snapshot)
        if not snap_path.exists():
            raise SystemExit(f"快照不存在：{snap_path}")

    pre = preflight(DB, final) if not rehearsal else {
        "db_sha": sha(target_db), "rows": row_count(target_db)}
    upsert.DB = target_db
    tables_before = all_table_counts(target_db)
    schema_before = schema_fingerprint(target_db)
    keys_before = all_keys(target_db)
    with tempfile.TemporaryDirectory(prefix=".hist82_run_", dir=BASE) as td:
        cands, rows = prepare_candidates(final, Path(td))
        dry = dry_run_verify(target_db, cands, upsert)
        stdout = run_apply(target_db, cands, upsert)
        rb = readback(target_db, rows, keys_before, pre["rows"],
                      tables_before, schema_before, upsert)

    gates: list[dict] = []
    if not rehearsal:
        gates = run_gates()
    db_hash_after = sha(target_db)
    rows_after_observed = row_count(target_db)
    hash_ok = db_hash_after != pre["db_sha"]
    rb["checks"].append({"check": "db_hash_changed", "before": pre["db_sha"][:16],
                         "after": db_hash_after[:16], "pass": hash_ok})
    rb["pass"] = rb["pass"] and hash_ok and all(g["pass"] for g in gates)
    all_pass = rb["pass"]

    rollback_report = None
    if not all_pass and not rehearsal:
        rollback_report = rollback(DB, snap_path)
        all_pass = False

    payload = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": mode, "rehearsal": rehearsal,
        "target_db": str(target_db.relative_to(ROOT)) if not rehearsal else "临时副本",
        "live_db_written": not rehearsal,
        "snapshot": str(snap_path) if not rehearsal else None,
        "dry_run": dry["counts"], "apply_stdout": stdout,
        "rows_before": pre["rows"], "rows_after_observed_before_rollback": rows_after_observed,
        "rows_after_final": row_count(target_db),
        "db_sha_before": pre["db_sha"],
        "db_sha_after_observed_before_rollback": db_hash_after,
        "db_sha_final": sha(target_db),
        "readback": rb, "gates": gates, "rollback": rollback_report,
        "all_pass": bool(all_pass and (rehearsal or not rollback_report)),
    }
    lines = [
        f"# 82 条历史就业指标 {'副本演练' if rehearsal else '受保护写库'}结果",
        "",
        f"- 模式：`{mode}`；目标：{payload['target_db']}；"
        f"行数 {pre['rows']} → {payload['rows_after_observed_before_rollback']}"
        f"（最终 {payload['rows_after_final']}）。",
        f"- 读回验收：{'全部通过' if rb['pass'] else '有失败项'}；"
        f"外部闸门：{'副本演练跳过（仅副本，闸门读活库）' if rehearsal else ('全部通过' if all(g['pass'] for g in gates) else '有失败项')}。",
        f"- 总体：{'通过' if payload['all_pass'] else '未通过'}。"
        + ("（已自动回滚）" if rollback_report else ""),
        "",
        "## 逐项验收",
        "",
    ]
    for c in rb["checks"]:
        lines.append(f"- {'PASS' if c['pass'] else 'FAIL'} **{c['check']}**："
                     f"{json.dumps(c, ensure_ascii=False)[:260]}")
    for g in gates:
        lines.append(f"- {'PASS' if g['pass'] else 'FAIL'} **{g['check']}**："
                     f"rc={g['rc']}；{g['tail'][-1] if g['tail'] else ''}")
    if rollback_report:
        lines.append(f"- 回滚：{json.dumps(rollback_report, ensure_ascii=False)}")
    write_reports(APPLY_JSON, APPLY_MD, payload, lines)
    print(json.dumps({"mode": mode, "all_pass": payload["all_pass"],
                      "rows": [pre["rows"], payload["rows_after_observed_before_rollback"]],
                      "readback": [c["pass"] for c in rb["checks"]],
                      "gates": [g["pass"] for g in gates]}, ensure_ascii=False, indent=1))
    if tmp_ctx:
        tmp_ctx.cleanup()
    return 0 if payload["all_pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
