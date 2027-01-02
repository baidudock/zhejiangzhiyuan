# -*- coding: utf-8 -*-
"""C 桶订正/补标注脚本受保护写库回归（临时副本，零触碰活库）。

跑法：python tools/test_employment_regate_c_fix.py
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import employment_regate_c_fix as C  # noqa: E402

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
    p = subprocess.run([sys.executable, str(ROOT / "tools" / "employment_regate_c_fix.py"), *args],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def main() -> int:
    global PASS, FAIL
    # BB94：从 schema.sql 取唯一 DDL 真源，不在测试内手写副本
    schema = (ROOT / "data" / "schema.sql").read_text(encoding="utf-8")
    m = re.search(r"CREATE TABLE ref_employment_metric \(.*?\n\);", schema, re.S)
    ok(bool(m), "schema.sql 含 ref_employment_metric DDL 真源")
    if not m:
        return 1

    tmp_root = ROOT / ".tmp"
    tmp_root.mkdir(exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="emp_regate_c_", dir=str(tmp_root)))
    db = tmp / "gaokao_test.db"
    audit = tmp / "audit.json"
    snaps = tmp / "snapshots"
    snaps.mkdir()

    con = sqlite3.connect(db)
    try:
        con.execute(m.group(0))
        c_rows = []
        for i, (mid, item) in enumerate(sorted(C.FIX_PLAN.items()), 1):
            e = item["expect"]
            con.execute(
                "INSERT INTO ref_employment_metric (metric_id, school_id, metric_code, grad_year,"
                " level_scope, value_num, unit, source_type, source_title, source_url, confidence, note)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (mid, f"S{i:02d}", e["metric_code"], 2024, e["level_scope"], e["value"], "%",
                 "official_school", "测试报告", f"https://example.invalid/{mid}.pdf",
                 e["confidence"], "[RELEASE-20270102] 订正说明" if item["kind"] == "done"
                 else "[G-19] 原文标签「测试」：原始口径文本"))
            c_rows.append({"metric_id": mid, "metric_code": e["metric_code"], "grad_year": 2024,
                           "level_scope": e["level_scope"], "value": e["value"], "verdict": "C 桶测试"})
        # 无关行（含历史已隔离行），用于验证其余行指纹不变
        con.execute(
            "INSERT INTO ref_employment_metric (metric_id, school_id, metric_code, grad_year,"
            " level_scope, value_num, unit, source_type, source_title, source_url, confidence, note)"
            " VALUES (9999,'S99','graduation_rate',2024,'全体',95.0,'%','official_school',"
            "'无关报告','https://example.invalid/9999.pdf','low','[QUARANTINED] 历史隔离')")
        con.commit()
    finally:
        con.close()

    def write_audit(rows, generated_at=None):
        audit.write_text(json.dumps({
            "generated_at": generated_at or datetime.now().astimezone().isoformat(timespec="seconds"),
            "buckets": {"C": rows},
        }, ensure_ascii=False), encoding="utf-8")

    base = ("--db", str(db), "--audit", str(audit), "--snapshots", str(snaps))
    write_audit(c_rows)
    h0 = sha(db)

    print("== 干跑 / --check 前置 ==")
    rc, out = run(*base)
    ok(rc == 0 and f"待处置 {len(C.FIX_PLAN) - 2} 行" in out and "[干跑] 未写入" in out
       and "SHA-256 前后一致" in out, "干跑只读且 SHA-256 不变", out[-300:])
    ok(sha(db) == h0, "干跑后副本字节不变")
    rc, out = run(*base, "--check")
    ok(rc == 1 and "FAIL --check" in out, "写前 --check 如实失败")

    print("== 快照守卫 / 陈旧清单守卫 ==")
    rc, out = run(*base, "--apply")
    ok(rc == 1 and "缺少晚于审计清单的一致性快照" in out, "无快照拒绝 --apply")
    ok(sha(db) == h0, "拒绝写库后副本字节不变")
    snap = snaps / "gaokao_test_pre.db"
    snap.write_bytes(b"snapshot")
    write_audit(c_rows, generated_at="2099-01-01T00:00:00+08:00")
    rc, out = run(*base, "--apply")
    ok(rc == 1 and "缺少晚于审计清单的一致性快照" in out, "快照早于审计清单也拒绝写库")
    write_audit([dict(c_rows[0], value=99.99)] + c_rows[1:])
    rc, out = run(*base, "--apply")
    ok(rc == 1 and "FAIL" in out, "审计清单与库内值不符拒绝写库")
    ok(sha(db) == h0, "陈旧清单拒绝后副本字节不变")
    write_audit(c_rows)

    print("== 受保护 --apply ==")
    rc, out = run(*base, "--apply")
    ok(rc == 0 and f"已处置 {len(C.FIX_PLAN) - 2} 行；读回失败 0" in out
       and "其余行指纹不变=True" in out, "单事务处置成功且其余行指纹不变", out[-350:])
    rc, out = run(*base, "--check")
    ok(rc == 0 and "PASS --check" in out, "写后 --check 通过")

    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    for mid, item in C.FIX_PLAN.items():
        r = con.execute("SELECT * FROM ref_employment_metric WHERE metric_id=?", (mid,)).fetchone()
        ok(C.is_target(r, item), f"metric {mid} 达到 {item['kind']} 目标状态")
    other = con.execute("SELECT * FROM ref_employment_metric WHERE metric_id=9999").fetchone()
    con.close()
    ok(other["confidence"] == "low" and other["note"] == "[QUARANTINED] 历史隔离",
       "无关行（含历史隔离行）逐列未动")

    print("== 幂等复跑 ==")
    h1 = sha(db)
    rc, out = run(*base, "--apply")
    ok(rc == 0 and "待处置 0 行" in out and sha(db) == h1, "再次 --apply 幂等且字节不变", out[-200:])
    rc, out = run(*base, "--check")
    ok(rc == 0, "再次 --check 通过")

    print(f"\nPASS {PASS} / FAIL {FAIL}  (临时副本：{tmp})")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
