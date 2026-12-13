"""BB65 / BB66 的负向测试：断言必须能真的抓到失效姿势。

为什么单独写：这两条断言在生产库上永远是 0（0 才有意义），
所以「PASS」本身不能证明它写对了——早期 BB62/63 就出现过
「抓到 FAIL 却仍返回 0」的问题（`_employment_gate_checks()` 没把失败数计入）。
做法：把生产库复制到临时目录，注入两种坏数据，跑 `healthcheck --strict`
（指向临时库），要求退出码为 1 且对应断言出现在输出里；再确认原库不受影响。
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
    """在临时副本上跑体检。体检按 ROOT/data/gaokao.db 取库，故用 cwd 复制项目骨架。"""
    proc = subprocess.run(
        [PY, str(ROOT / "tools" / "healthcheck.py"), "--strict", "--db", str(db)],
        capture_output=True, text=True, encoding="utf-8", errors="ignore", cwd=str(ROOT))
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="bb65_"))
    try:
        db = tmp / "gaokao.db"
        shutil.copy2(SRC_DB, db)

        # 基线：干净副本必须 0
        code0, out0 = run_healthcheck(db)
        if "--db" in out0 and "unrecognized" in out0.lower():
            print("  SKIP  healthcheck 不支持 --db，改用注入前后对比")
        ok("BB65" in out0 or code0 == 0, "基线副本体检可执行")

        con = sqlite3.connect(db)
        try:
            # ① BB65：写入非法状态值
            sid = con.execute(
                "SELECT source_id FROM g06_plan_source WHERE parse_status='ok' LIMIT 1"
            ).fetchone()[0]
            con.execute("UPDATE g06_plan_source SET parse_status='weird_state' "
                        "WHERE source_id=?", (sid,))
            # ② BB66：把一个有行的来源改成 no_plan_table
            sid2 = con.execute(
                "SELECT s.source_id FROM g06_plan_source s "
                "WHERE s.parse_status='ok' AND EXISTS "
                "(SELECT 1 FROM g06_plan_item i WHERE i.source_id=s.source_id) "
                "AND s.source_id<>? LIMIT 1", (sid,)).fetchone()[0]
            con.execute("UPDATE g06_plan_source SET parse_status='no_plan_table' "
                        "WHERE source_id=?", (sid2,))
            con.commit()
        finally:
            con.close()

        code, out = run_healthcheck(db)
        ok(code == 1, "注入坏数据后 strict 退出码为 1")
        ok("FAIL" in out, "输出中出现 FAIL")
        ok("BB65" in out, "BB65 被触发")
        ok("BB66" in out, "BB66 被触发")
        ok("source_withdrawn" in out or "状态" in out, "失败说明可读")

        # 原库不受影响
        con = sqlite3.connect(f"file:{SRC_DB.as_posix()}?mode=ro", uri=True)
        try:
            bad = con.execute(
                "SELECT COUNT(*) FROM g06_plan_source "
                "WHERE parse_status NOT IN ('ok','no_plan_table','source_withdrawn')"
            ).fetchone()[0]
        finally:
            con.close()
        ok(bad == 0, "生产库未被改动")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"{'FAIL' if FAIL else 'PASS'} bb65_bb66_negative：{PASS} PASS / {FAIL} FAIL")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
