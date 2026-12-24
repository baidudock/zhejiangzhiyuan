#!/usr/bin/env python3
"""project_slim 伴生文件清理与快照保留回归（纯 tempfile，不碰活库）。

运行：python tools/test_project_slim.py
"""
from __future__ import annotations

import tempfile
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import project_slim as S  # noqa: E402

PASS = 0
FAIL = 0


def check(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name}")


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        db = d / "gaokao_20261224_120000_test.db"
        db.write_bytes(b"main-db")
        wal = Path(str(db) + "-wal")
        shm = Path(str(db) + "-shm")
        jrn = Path(str(db) + "-journal")
        for p in (wal, shm, jrn):
            p.write_bytes(b"sidecar-bytes")
        unrelated = d / "other.db-wal"
        unrelated.write_bytes(b"other")

        # 1. 主库仍在：绝不删伴生文件
        r1 = S.unlink_db_companions(db)
        check(r1 == [] and wal.exists() and shm.exists() and jrn.exists(),
              "主 .db 存在时保留 WAL/SHM/JOURNAL")

        # 2. 主库已删：清理全部伴生文件，且不误删其它快照伴生文件
        db.unlink()
        r2 = S.unlink_db_companions(db)
        check(len(r2) == 3 and not wal.exists() and not shm.exists() and not jrn.exists(),
              "主 .db 删除后清理全部 3 类伴生文件")
        check(unrelated.exists(), "不触碰无关文件的 .db-wal")

    # 3. select_snapshots 保留最近 N 份
    items = [{"path": Path(f"/x/gaokao_{s}_pre.db"),
              "stamp": s, "size": 1, "rel": f"data/snapshots/gaokao_{s}_pre.db"}
             for s in ("20261224120000", "20261223120000", "20261222120000", "20261221120000")]
    keep, arch = S.select_snapshots(items, keep_recent=2, keep_daily=0, keep_weekly=0)
    check(len(keep) == 2 and len(arch) == 2, "keep_recent=2 时保留 2 项、其余可归档")

    # 4. 源码回归：两处 src.unlink() 后必须调用 unlink_db_companions
    src = (ROOT / "tools" / "project_slim.py").read_text(encoding="utf-8")
    body = src.split("def main(", 1)[1]
    unlink_pos = []
    start = 0
    while True:
        i = body.find("src.unlink()", start)
        if i < 0:
            break
        unlink_pos.append(i)
        start = i + 1
    ok_calls = sum(1 for i in unlink_pos if "unlink_db_companions(src)" in body[i:i + 300])
    check(len(unlink_pos) == 2 and ok_calls == 2,
          "main() 中 2 处删除主库后均调用 unlink_db_companions")

    print(f"\nproject_slim 回归: PASS {PASS} / FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
