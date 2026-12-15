"""BB77 / BB78 负向测试：断言必须真的能抓到「名单被清空」和「官网空值无归因」。

做法：复制生产库到临时目录，注入三类坏数据，跑 `healthcheck --strict --db`
要求退出码 1、对应 BB 出现在输出里；最后确认生产库没被改动。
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


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="bb77_bb78_"))
    try:
        db = tmp / "gaokao.db"
        shutil.copy2(SRC_DB, db)
        code0, out0 = run_healthcheck(db)
        ok(code0 == 0, f"干净副本 strict 退出码 0（实际 {code0}）")
        ok("BB77" in out0 and "BB78" in out0, "两条断言都已接入巡检")
        ok("PASS  BB77" in out0 and "PASS  BB78" in out0, "干净副本两条断言均 PASS")

        con = sqlite3.connect(db)
        try:
            # ① BB77：删掉一名普通院校 → 官方附件 2,952 的完整性被破坏
            code = con.execute(
                "SELECT moe_code FROM ref_moe_school_list "
                "WHERE category='普通' AND link_status='linked' LIMIT 1").fetchone()[0]
            con.execute("DELETE FROM ref_moe_school_list WHERE moe_code=?", (code,))
            # ② BB78-a：删掉一条决策 → 不再逐校闭环
            sid = con.execute(
                "SELECT school_id FROM ref_school_website_decision LIMIT 1").fetchone()[0]
            con.execute("DELETE FROM ref_school_website_decision WHERE school_id=?", (sid,))
            # ③ BB78-b：把一所已自证的在招院校官网清空，但决策仍写 verified → 空值无归因
            sid2 = con.execute(
                """SELECT s.school_id FROM core_school s
                     JOIN ref_school_website_decision d ON d.school_id=s.school_id
                    WHERE s.latest_year>=2026 AND s.merged_into IS NULL
                      AND d.decision='verified_homepage' LIMIT 1""").fetchone()[0]
            con.execute("UPDATE core_school SET website=NULL WHERE school_id=?", (sid2,))
            con.commit()
        finally:
            con.close()

        code, out = run_healthcheck(db)
        ok(code == 1, "注入坏数据后 strict 退出码为 1")
        ok("FAIL  BB77" in out, "BB77 被触发：名单少一所")
        ok("FAIL  BB78" in out, "BB78 被触发：决策缺行 / 空值冒充已验证")
        ok("教育部 2026" in out or "官方附件" in out, "BB77 失败说明可读")
        ok("军网内网" in out or "猜 URL" in out, "BB78 失败说明可读")

        # 生产库未被改动
        con = sqlite3.connect(f"file:{SRC_DB.as_posix()}?mode=ro", uri=True)
        try:
            moe = con.execute("SELECT COUNT(*) FROM ref_moe_school_list").fetchone()[0]
            dec = con.execute(
                "SELECT COUNT(*) FROM ref_school_website_decision").fetchone()[0]
            blank = con.execute(
                """SELECT COUNT(*) FROM core_school s
                     LEFT JOIN ref_school_website_decision d ON d.school_id=s.school_id
                    WHERE d.school_id IS NULL""").fetchone()[0]
        finally:
            con.close()
        ok(moe == 3196, f"生产库名单仍为 3,196（实际 {moe}）")
        ok(dec == 3093, f"生产库决策仍为 3,093（实际 {dec}）")
        ok(blank == 0, "生产库官网决策无漏项")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print(f"{'FAIL' if FAIL else 'PASS'} bb77_bb78_negative：{PASS} PASS / {FAIL} FAIL")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
