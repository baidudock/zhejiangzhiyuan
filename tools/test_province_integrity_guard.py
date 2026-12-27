#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BB98 负向测试：省份/大区完整性常驻守卫必须能抓坏数据、不能只过。

覆盖：
  1. 干净活库只读调用 `healthcheck._province_integrity_checks()` → 0 异常、四项全 PASS；
  2. 旧库/未迁移副本缺 `province_std/region_std` 列时 → 跳过（说明行），不 ERROR；
  3. 复制活库到临时目录注入坏数据（城市名省、NULL 省、非法大区、大区错配、
     school_location 省份非短名），跑 `healthcheck --strict --db` 要求：
     退出码 1、`FAIL  BB98a/b/c/d` 全部出现、其它检查不误伤；
  4. 生产库未被改动。

用法：python tools/test_province_integrity_guard.py
"""
from __future__ import annotations

import contextlib
import io
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable
SRC_DB = ROOT / "data" / "gaokao.db"
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT))
import healthcheck as H  # noqa: E402
from webapp import geo_region as G  # noqa: E402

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


def live_counts() -> tuple[int, int]:
    """只读统计生产库违规行数：(core_school 脏值, school_location 非短名)。"""
    con = sqlite3.connect(f"file:{SRC_DB.as_posix()}?mode=ro", uri=True)
    try:
        bad_cs = con.execute(
            "SELECT COUNT(*) FROM core_school WHERE province_std IS NULL "
            "OR province_std NOT IN (%s) OR region_std IS NULL OR region_std NOT IN (%s)"
            % (",".join("?" * len(G.ALL_PROVINCE_SET)), ",".join("?" * len(G.REGIONS))),
            (*sorted(G.ALL_PROVINCE_SET), *G.REGIONS)).fetchone()[0]
        short = sorted(G.SHORT_PROVINCES)
        bad_loc = con.execute(
            "SELECT COUNT(*) FROM school_location WHERE province IS NOT NULL "
            "AND province NOT IN (%s)" % ",".join("?" * len(short)), short).fetchone()[0]
    finally:
        con.close()
    return bad_cs, bad_loc


def main() -> int:
    print("=== 1. 干净活库只读调用 ===")
    con = sqlite3.connect(f"file:{SRC_DB.as_posix()}?mode=ro", uri=True)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            n0 = H._province_integrity_checks(con.cursor())
    finally:
        con.close()
    out0 = buf.getvalue()
    ok(n0 == 0, f"干净活库 BB98 返回 0 异常（实际 {n0}）")
    ok(all(f"PASS  BB98{x}" in out0 for x in "abcd"),
       "四项断言 BB98a/b/c/d 均 PASS")

    print("=== 2. 缺列旧库跳过不报错 ===")
    mem = sqlite3.connect(":memory:")
    mem.executescript(
        "CREATE TABLE core_school (school_id TEXT PRIMARY KEY, moe_code TEXT);"
        "CREATE TABLE school_location (school_id TEXT, year INTEGER, province TEXT);")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        n_old = H._province_integrity_checks(mem.cursor())
    mem.close()
    ok(n_old == 0 and "说明  BB98a-c" in buf.getvalue() and "ERROR" not in buf.getvalue(),
       "缺 province_std/region_std 列的旧库跳过且不 ERROR")

    print("=== 3. 临时副本注入坏数据（--db 负向） ===")
    before = live_counts()
    tmp = Path(tempfile.mkdtemp(prefix="bb98_"))
    try:
        db = tmp / "gaokao.db"
        src = sqlite3.connect(f"file:{SRC_DB.as_posix()}?mode=ro", uri=True)
        dst = sqlite3.connect(str(db))
        try:
            src.backup(dst)
        finally:
            src.close()
            dst.close()

        con = sqlite3.connect(db)
        try:
            ids = [r[0] for r in con.execute(
                "SELECT school_id FROM core_school "
                "WHERE merged_into IS NULL OR merged_into='' ORDER BY school_id LIMIT 4")]
            ok(len(ids) == 4, f"副本可选出 4 所注入院校（实际 {len(ids)}）")
            a, b, c, d = ids
            # ① 城市名当省（BB98a）+ 与 province_for 口径漂移（BB98c）
            con.execute("UPDATE core_school SET province_std='杭州市', region_std='华东' "
                        "WHERE school_id=?", (a,))
            # ② 省为 NULL（BB98a + BB98c）
            con.execute("UPDATE core_school SET province_std=NULL WHERE school_id=?", (b,))
            # ③ 非法大区（BB98b）
            con.execute("UPDATE core_school SET region_std='火星' WHERE school_id=?", (c,))
            # ④ 大区与省份错配（BB98b：浙江→华东，不是华北）
            con.execute("UPDATE core_school SET province_std='浙江省', region_std='华北' "
                        "WHERE school_id=?", (d,))
            # ⑤ school_location 省份非短名：城市名 + 省全称（BB98d）
            loc_rows = [r[0] for r in con.execute(
                "SELECT rowid FROM school_location WHERE province IS NOT NULL "
                "ORDER BY rowid LIMIT 2")]
            con.execute("UPDATE school_location SET province='杭州市' WHERE rowid=?",
                        (loc_rows[0],))
            con.execute("UPDATE school_location SET province='山西省' WHERE rowid=?",
                        (loc_rows[1],))
            con.commit()
        finally:
            con.close()

        code, out = run_healthcheck(db)
        ok(code == 1, f"注入坏数据后 strict 退出码为 1（实际 {code}）")
        for x in "abcd":
            ok(f"FAIL  BB98{x}" in out, f"BB98{x} 被触发")
        ok("方案 B 口径" in out and "省份短名" in out, "失败说明可读（含口径/白名单提示）")
        fail_lines = [ln.strip() for ln in out.splitlines()
                      if ln.strip().startswith("FAIL  ")]
        ok(bool(fail_lines) and all("BB98" in ln for ln in fail_lines),
           f"注入只触发 BB98，未误伤其它检查（FAIL 行 {len(fail_lines)} 条）")
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)

    print("=== 4. 生产库未被改动 ===")
    after = live_counts()
    ok(after == (0, 0), f"生产库省份/大区仍全部合规（脏值 {after}）")
    ok(after == before, "生产库违规计数与测试前一致")

    print(f"\nPASS {PASS} / FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
