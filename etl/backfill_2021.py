"""G-13：补齐 2021 普通类一段官方投档线（增量，不重建库）。

为什么单独写增量脚本：
    etl.build 是全量重建，会 wipe 章程 / 军警 / 就业 / 计划等所有模块表。
    2021 一段只需替换 admit_record 的一个 (year, batch) 切片。

数据源：
    浙江省教育考试院《2021年普通高校招生普通类第一段平行投档分数线表》
    官方 rar 内 xls：raw/plan/16811626661690633.xls（15,088 行，含位次）
    来源页：https://gaokao.chsi.com.cn/gkxx/zc/ss/202107/20210720/2093377071.html
    直链：https://www.zjzs.net/plug-in/ueditor/jsp/upload/20210719/16811626661690633.rar

用法：
    python etl/backfill_2021.py            # 干跑
    python etl/backfill_2021.py --apply    # 写库

2026-12-05：此前 2021 一段只有 2,114 条 legacy_db（无位次），
官方 xls 是 15,088 条完整记录，一次补齐 G-13/G-07 两个缺口。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
XLS = ROOT / "data" / "raw" / "plan" / "16811626661690633.xls"
URL = "https://www.zjzs.net/plug-in/ueditor/jsp/upload/20210719/16811626661690633.rar"
sys.path.insert(0, str(ROOT))

from etl import sources  # noqa: E402
from etl.build import Loader, SchoolResolver, register_batch  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    if not XLS.exists():
        print(f"缺少官方 xls: {XLS}")
        return 2
    rows = sources.read_zj_tdx_xls(XLS)
    bad = [r for r in rows if not (100 <= (r.get("score") or 0) <= 750)]
    with_rank = sum(1 for r in rows if r.get("rank"))
    print(f"官方 xls 解析 {len(rows)} 行（含位次 {with_rank}），越界 {len(bad)}")
    if len(rows) < 14000 or with_rank < 14000:
        print("行数或位次覆盖率异常，拒绝入库")
        return 1
    if bad:
        print("存在越界分数，拒绝入库:", bad[:3])
        return 1

    con = sqlite3.connect(DB)
    legacy = con.execute(
        "SELECT COUNT(*) FROM admit_record WHERE year=2021 AND batch='一段'"
        " AND source='legacy_db'").fetchone()[0]
    print(f"待替换的 legacy_db 一段记录: {legacy} 条")
    if args.apply:
        # 一段/二段共用 450 个 program_id，core_program 不能删，只删本批次记录与计划。
        pids = [r[0] for r in con.execute(
            "SELECT program_id FROM admit_record WHERE year=2021 AND batch='一段'"
            " AND source='legacy_db'")]
        con.executemany(
            "DELETE FROM admit_record WHERE year=2021 AND batch='一段'"
            " AND source='legacy_db' AND program_id=?", [(p,) for p in pids])
        con.executemany(
            "DELETE FROM admit_plan WHERE year=2021 AND batch='一段' AND program_id=?",
            [(p,) for p in pids])

        resolver = SchoolResolver(con)
        loader = Loader(con, resolver)
        loader.batch_id = "B01-official2021-d1"
        ok = loader.ingest(rows, 2021, "一段", "official_xls_2021", 1.0, 1)
        register_batch(con, loader.batch_id, XLS, "record", 2021,
                       len(rows), ok, len(rows) - ok, url=URL,
                       note="2021 普通类一段平行投档分数线（考试院 rar 内 xls）")
        con.executemany(
            "INSERT OR REPLACE INTO qc_quarantine"
            "(batch_id, rule_code, year, payload, reason) VALUES(?,?,?,?,?)",
            loader.quarantine)
        con.commit()
        after = con.execute(
            "SELECT COUNT(*) FROM admit_record WHERE year=2021 AND batch='一段'").fetchone()[0]
        print(f"入库 {ok} 条，2021 一段现有 {after} 条；拒绝 {len(rows)-ok}")
        print("拒绝原因:", dict((k, v) for k, v in loader.stats.items() if k.startswith("reject")))
    con.close()
    print("APPLY" if args.apply else "DRY-RUN")
    return 0


if __name__ == "__main__":
    sys.exit(main())
