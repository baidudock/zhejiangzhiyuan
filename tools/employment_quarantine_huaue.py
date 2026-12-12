"""P0-A：把挂 huaue.com 的就业指标转为「隔离」状态（不删除任何数据）。

做法：
  1. confidence 降为 'low'（视图排序时自动降权，不再抢到最近年份的展示位）；
  2. note 追加 [QUARANTINED] 标记 + 原因，保留原始抽取文本；
  3. 原 confidence 写入 note，便于随时精确回滚。

只改就业指标表，不删行、不动 source_url。
用法：python tools/employment_quarantine_huaue.py [--table metric|major] [--reason 文本] [--apply]
      默认 dry-run、默认 metric（保持旧行为）。

★ 专业级（major）只处理**存活**行：已 [SUPERSEDED] 的行本来就不参与展示，
  不能再盖一个隔离标记，否则会丢失「被谁覆盖」的追溯信息。
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
MARK = "[QUARANTINED]"
REASON = "来源为第三方聚合站 huaue.com，须回校方官网核验后方可启用"
LIVE = ("coalesce(note,'') NOT LIKE '%[QUARANTINED]%' "
        "AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'")

TABLES = {
    # table: (pk, extra WHERE, 原因后缀)
    "metric": ("ref_employment_metric", "metric_id", "", ""),
    "major": ("ref_major_employment", "id",
              " AND " + LIVE,
              "；已逐校检索校方官网/信息公开/就业网，原件未公开或主机网络不可达"),
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    ap.add_argument("--table", choices=TABLES, default="metric",
                    help="要处理的表（默认 metric，保持旧行为）")
    ap.add_argument("--reason", default=None, help="覆盖默认隔离原因")
    args = ap.parse_args()

    table, pk, extra, suffix = TABLES[args.table]
    reason = args.reason or (REASON + suffix)

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    rows = con.execute(
        f"SELECT {pk} AS rid, school_id, confidence, note "
        f"FROM {table} WHERE source_url LIKE '%huaue.com%'{extra}"
    ).fetchall()

    todo = [r for r in rows if MARK not in (r["note"] or "")]
    print(f"{table}: huaue 指标 {len(rows)} 行；待隔离 {len(todo)} 行；"
          f"已隔离 {len(rows) - len(todo)} 行")
    by_conf = {}
    for r in todo:
        by_conf[r["confidence"]] = by_conf.get(r["confidence"], 0) + 1
    print("原 confidence 分布:", by_conf)
    print("原因:", reason)

    if not args.apply:
        print("[DRY-RUN] 未修改任何数据。加 --apply 执行。")
        return 0

    with con:
        for r in todo:
            note = (r["note"] or "")
            new_note = f"{MARK} 原confidence={r['confidence']}；{reason}。{note}"
            con.execute(
                f"UPDATE {table} SET confidence='low', note=? WHERE {pk}=?",
                (new_note, r["rid"]))
    print(f"已隔离 {len(todo)} 行（confidence→low，note 加标记）")
    print(f"回滚方式：note 里含「原confidence=xxx」，按 {pk} 精确还原。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
