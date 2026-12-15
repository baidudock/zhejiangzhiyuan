"""BB71 的负向测试：按批次配对的覆盖率断言必须能真的失败。

背景：查 `vol_rank_forecast` 时不带 batch，会把「只有二段预测」的 1,117 个
一段单元误算成已覆盖，覆盖率虚高 6 个百分点。BB71 用严格按批次配对的口径
守 85% 下限；本测试在临时库删掉一段代理行，要求 strict 退出码 1 且 BB71 被触发，
同时确认生产库未被改动。
"""
from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
SRC_DB = ROOT / "data" / "gaokao.db"
PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label}")


def run_healthcheck(db: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [PY, str(ROOT / "tools" / "healthcheck.py"), "--strict", "--db", str(db)],
        capture_output=True, text=True, encoding="utf-8", errors="ignore", cwd=str(ROOT))
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def coverage(db: Path) -> int:
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try:
        return con.execute("""
            SELECT CASE WHEN (SELECT COUNT(*) FROM admit_record
                              WHERE year=2026 AND batch='一段') = 0 THEN -1
                   ELSE (SELECT COUNT(*) FROM admit_record a
                         JOIN core_program p ON p.program_id=a.program_id
                         WHERE a.year=2026 AND a.batch='一段'
                           AND EXISTS (SELECT 1 FROM vol_rank_forecast f
                                       WHERE f.lineage_key=p.lineage_key
                                         AND f.target_year=2026 AND f.batch='一段'))
                        * 100 / (SELECT COUNT(*) FROM admit_record
                                 WHERE year=2026 AND batch='一段') END
        """).fetchone()[0]
    finally:
        con.close()


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="bb70_"))
    try:
        db = tmp / "gaokao.db"
        shutil.copy2(SRC_DB, db)
        base = coverage(db)
        ok(base >= 85, f"基线副本按批次覆盖率 >=85%（实测 {base}%）")

        code0, out0 = run_healthcheck(db)
        ok(code0 == 0, "基线副本 strict 退出码为 0")

        con = sqlite3.connect(db)
        try:
            deleted = con.execute(
                "DELETE FROM vol_rank_forecast "
                "WHERE target_year=2026 AND batch='一段' AND method LIKE 'proxy_%'"
            ).rowcount
            con.commit()
        finally:
            con.close()
        ok(deleted > 0, f"注入：删掉一段代理行 {deleted} 行")

        broken = coverage(db)
        ok(broken < 85, f"注入后覆盖率跌破 85%（{broken}%）")
        code, out = run_healthcheck(db)
        ok(code == 1, "注入后 strict 退出码为 1")
        ok("BB71" in out, "BB71 被触发")
        ok("batch" in out.lower() or "批次" in out, "失败说明可读")

        # 原库不受影响
        prod = coverage(SRC_DB)
        ok(prod >= 85, f"生产库覆盖率未被改动（{prod}%）")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"{'FAIL' if FAIL else 'PASS'} bb71_negative：{PASS} PASS / {FAIL} FAIL")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
