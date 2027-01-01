# -*- coding: utf-8 -*-
"""A 桶隔离脚本受保护写库回归（临时副本，零触碰活库）。

跑法：python tools/test_employment_quarantine_regate_a.py
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import employment_quarantine_regate_a as Q  # noqa: E402

PASS = 0
FAIL = 0


def ok(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {extra}")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(*args) -> tuple[int, str]:
    p = subprocess.run([sys.executable, str(ROOT / "tools" / "employment_quarantine_regate_a.py"), *args],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def main() -> int:
    global PASS, FAIL
    # 从 schema.sql 切出 ref_employment_metric 建表语句（BB94：不内嵌 DDL 副本）
    schema = (ROOT / "data" / "schema.sql").read_text(encoding="utf-8")
    live = sqlite3.connect(f"file:{(ROOT / 'data' / 'gaokao.db').as_posix()}?mode=ro", uri=True)
    cols = [r[1] for r in live.execute("PRAGMA table_info(ref_employment_metric)")]
    live.close()
    ok("ref_employment_metric" in schema and "metric_id" in cols, "schema.sql 含目标表且列可取")

    tmp = Path(tempfile.mkdtemp(prefix="emp_quarantine_a_", dir=str(ROOT / ".tmp")))
    db = tmp / "gaokao_test.db"
    audit = tmp / "audit.json"
    snaps = tmp / "snapshots"
    snaps.mkdir()
    con = sqlite3.connect(db)
    try:
        con.execute("CREATE TABLE ref_employment_metric ("
                    + ", ".join(f'"{c}" TEXT' if c in ("confidence", "note", "metric_code",
                                                      "level_scope", "school_id", "unit",
                                                      "source_type", "source_title", "source_url")
                                else f'"{c}" NUMERIC' for c in cols) + ")")
        base_row = {c: None for c in cols}
        def mk(mid, school, year, scope, val, conf, note):
            return {**base_row, "metric_id": mid, "school_id": school, "metric_code": "graduation_rate",
                    "grad_year": year, "level_scope": scope, "value_num": val,
                    "unit": "%", "confidence": conf, "note": note}
        rows = [
            mk(1, "S1", 2024, "全体", 93.49, "high", "初次口径"),
            mk(2, "S2", 2025, "本科生", 96.46, "high", "截至12月10日"),
            mk(3, "S3", 2025, "全体", 95.0, "high", "年终口径"),
            mk(4, "S4", 2024, "全体", 90.0, "low", "[QUARANTINED] 历史"),
        ]
        con.executemany("INSERT INTO ref_employment_metric ("
                        + ",".join(f'"{c}"' for c in cols) + ") VALUES ("
                        + ",".join("?" * len(cols)) + ")",
                        [[r[c] for c in cols] for r in rows])
        con.commit()
    finally:
        con.close()

    def write_audit(a_rows, generated_at=None):
        audit.write_text(json.dumps({
            "generated_at": generated_at or datetime.now().astimezone().isoformat(timespec="seconds"),
            "buckets": {"A": a_rows},
        }, ensure_ascii=False), encoding="utf-8")

    a_rows = [
        {"metric_id": 1, "metric_code": "graduation_rate", "grad_year": 2024,
         "level_scope": "全体", "value": 93.49, "verdict": "闸门拒收：非年终口径"},
        {"metric_id": 2, "metric_code": "graduation_rate", "grad_year": 2025,
         "level_scope": "本科生", "value": 96.46, "verdict": "截至2025年12月10日，非年终"},
    ]
    base = ("--db", str(db), "--audit", str(audit), "--snapshots", str(snaps))
    write_audit(a_rows)
    h0 = sha(db)

    print("== 干跑 / --check 前置 ==")
    rc, out = run(*base)
    ok(rc == 0 and "待隔离 2 行" in out and "[干跑] 未写入" in out and "SHA-256 前后一致" in out,
       "干跑只读且 SHA-256 不变", out[-200:])
    ok(sha(db) == h0, "干跑后副本字节不变")
    rc, out = run(*base, "--check")
    ok(rc == 1 and "FAIL --check：A 桶仍有 2 行未隔离" in out, "写前 --check 如实失败")

    print("== 快照守卫 / 陈旧清单守卫 ==")
    rc, out = run(*base, "--apply")
    ok(rc == 1 and "缺少晚于审计清单的一致性快照" in out, "无快照拒绝 --apply", out[-200:])
    ok(sha(db) == h0, "拒绝写库后副本字节不变")
    snap = snaps / "gaokao_test_pre.db"
    snap.write_bytes(b"snapshot")
    write_audit(a_rows, generated_at="2099-01-01T00:00:00+08:00")
    rc, out = run(*base, "--apply")
    ok(rc == 1 and "缺少晚于审计清单的一致性快照" in out, "快照早于审计清单也拒绝写库")
    write_audit(a_rows)
    stale = [dict(a_rows[0], value=99.99), a_rows[1]]
    write_audit(stale)
    rc, out = run(*base, "--apply")
    ok(rc == 1 and "FAIL metric 1 行状态与审计清单不符" in out, "审计清单与库内值不符拒绝写库")
    ok(sha(db) == h0, "陈旧清单拒绝后副本字节不变")
    write_audit(a_rows)

    print("== 受保护 --apply ==")
    rc, out = run(*base, "--apply")
    ok(rc == 0 and "已隔离 2 行；读回失败 0" in out and "其余行指纹不变=True" in out,
       "单事务隔离成功且其余行指纹不变", out[-300:])
    rc, out = run(*base, "--check")
    ok(rc == 0 and "PASS --check：A 桶 2 行均已隔离" in out, "写后 --check 通过")
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    back = {r[0]: (r[1], r[2]) for r in con.execute("SELECT metric_id, confidence, note FROM ref_employment_metric")}
    con.close()
    ok(back[1][0] == "low" and back[1][1].startswith(Q.MARK)
       and back[2][0] == "low" and back[2][1].startswith(Q.MARK),
       "A 桶 2 行 confidence=low 且 note 前缀 [QUARANTINED]")
    ok(back[3] == ("high", "年终口径") and back[4] == ("low", "[QUARANTINED] 历史"),
       "其余行（含历史已隔离行）逐列未动")

    print(f"\nPASS {PASS} / FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
