"""schema_guard.apply_segment 原子性定向测试（临时库，不碰业务库）。

事故背景：2026-12-09 `employment_import.py` 裸调 `executescript(segment("G14"))`，
G14 块里的 4 条 DROP 先落地，后面的坏 SQL 字符串才报错。库里留下
「ref_employment_metric 等表被清空 + ref_employment_indicator 0 行」的半截状态。

修法：apply_segment 先快照、拦截非空表 DROP，并把整块 DDL 包进单个事务。
本测试专门钉住「失败必须整块回滚」，防止以后有人绕过apply_segment。
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import schema_guard as sg  # noqa: E402

OK = FAIL = 0


def check(name: str, got, want) -> None:
    global OK, FAIL
    if got == want:
        OK += 1
        print(f"  ok    {name}: {got}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}: got={got!r} want={want!r}")


def make_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE sentinel (x INTEGER)")
    con.execute("INSERT INTO sentinel VALUES (42)")
    con.commit()
    con.close()


def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        sg.SNAP_DIR = tmp / "snaps"  # 快照只写临时目录，不污染 data/snapshots
        db = tmp / "t.db"
        make_db(db)

        good = """-- [[T START]]
CREATE TABLE t_ok (x INTEGER);
INSERT INTO t_ok VALUES (7);
-- [[T END]]
"""
        sg.apply_segment(db, "T", allowed=set(), sql=good)
        con = sqlite3.connect(db)
        check("正常 DDL 写入", con.execute("SELECT x FROM t_ok").fetchone()[0], 7)
        check("快照已生成", len(list(sg.SNAP_DIR.glob("*.db"))) >= 1, True)
        con.close()

        bad = """-- [[T START]]
DROP TABLE IF EXISTS sentinel;
CREATE TABLE t_bad (x INTEGER);
THIS IS NOT SQL;
-- [[T END]]
"""
        try:
            sg.apply_segment(db, "T", allowed={"sentinel"},
                             allow_data_loss=True, sql=bad)
            err = None
        except sqlite3.Error as e:
            err = e
        check("坏 SQL 抛错", err is not None, True)

        con = sqlite3.connect(db)
        check("坏 SQL 后 sentinel 仍在",
              con.execute("SELECT x FROM sentinel").fetchone()[0], 42)
        check("坏 SQL 后 t_bad 未残留",
              con.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='t_bad'"
                          ).fetchone()[0], 0)
        con.close()

        try:
            sg.apply_segment(db, "T", allowed={"sentinel"}, sql=bad)
            guarded = False
        except RuntimeError as e:
            guarded = "非空表" in str(e)
        check("非空表 DROP 被拦", guarded, True)

        txn = """-- [[T START]]
BEGIN;
CREATE TABLE t_txn (x INTEGER);
-- [[T END]]
"""
        try:
            sg.apply_segment(db, "T", allowed=set(), sql=txn)
            rejected = False
        except RuntimeError as e:
            rejected = "事务控制" in str(e)
        check("自带 BEGIN 被拒", rejected, True)

    print("\n" + "=" * 56)
    print(f"{'✓ 全部通过' if not FAIL else f'✗ 失败 {FAIL} 项'}"
          f"（{OK + FAIL} 条断言）")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
