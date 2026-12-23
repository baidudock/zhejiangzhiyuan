"""按已落库的考生画像重跑全部方案（预测口径变更后必须执行）。

为什么需要这个工具
------------------
`vol_plan_slot` 存的是**生成当时的快照**，API 层绝不重算（这是刻意的：
重算会让网页上的概率与导出文件的口径漂移）。好处是稳定，代价是**口径一改，
存量方案就变成历史文件**——而且不会自己报错，看起来一切正常。

G-23a 给 `vol_rank_forecast` 加了 batch 维度后，二段方案 80 个槽位里
61 个的预测值变了、19 个的血缘在本段根本没有预测（旧方案是拿一段预测顶上的）。
这些方案必须重跑，否则家长看到的是错的口径。

做法：读 `vol_candidate_profile` 的画像 → `build_plan` → `save_plan`
（plan_id = profile_id，幂等覆盖）。只重跑 `vol_plan` 里已有的方案，
不去生成 demo 画像的新方案 —— 那会凭空多出方案。

用法：
    python etl/rebuild_plans.py            # 预演：只报告会变什么
    python etl/rebuild_plans.py --apply    # 真正重跑
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

from schema_guard import emergency_snapshot  # noqa: E402
from volunteer_pool import Profile  # noqa: E402
from volunteer_plan import build_plan, save_plan  # noqa: E402

DB = ROOT / "data" / "gaokao.db"


def snapshot_stats(con: sqlite3.Connection, plan_id: str) -> dict:
    """方案快照的关键指标，用于改动前后对比。"""
    rows = con.execute(
        "SELECT tier, predicted_rank, admit_prob FROM vol_plan_slot WHERE plan_id=?",
        (plan_id,)).fetchall()
    out = {"n": len(rows)}
    for t in ("冲", "稳", "保"):
        g = [r for r in rows if r[0] == t]
        out[t] = (len(g), round(sum(x[2] or 0 for x in g) / len(g), 3) if g else None)
    return out


def _stored_quota(con: sqlite3.Connection, plan_id: str) -> dict | None:
    """取回该方案**生成时用的**档位配额（供 --keep-quota 用）。

    ★ 为什么要这个开关
    ------------------
    引擎的默认配额是会变的（DEFAULT_QUOTA 现在是 冲8/稳34/保38，
    库里更早的一批方案生成时用的是 冲16/稳32/保32）。默认情况下本工具
    跟着引擎走（与网页建方案的路径一致），但如果你要做**同口径对照**
    ——「只改档位口径、不改配额」—— 就加 --keep-quota，照方案自己
    rule_json 里记的当时的配额重跑。

    两种用法都不是错的：
        默认        全部方案统一到当前引擎口径（推荐）
        --keep-quota  隔离变量：只让「口径」这一项发生变化
    """
    row = con.execute(
        "SELECT rule_json FROM vol_plan WHERE plan_id=?", (plan_id,)).fetchone()
    if not row or not row[0]:
        return None
    try:
        meta = json.loads(row[0])
    except (ValueError, TypeError):
        return None
    q = meta.get("quota")
    if isinstance(q, dict) and all(t in q for t in ("冲", "稳", "保")):
        return {t: int(q[t]) for t in ("冲", "稳", "保")}
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="按落库画像重跑全部方案")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--keep-quota", action="store_true",
                    help="沿用方案生成时的配额重跑（隔离变量：只让档位口径变化）")
    a = ap.parse_args(argv)

    db = Path(a.db)
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        plan_ids = [r[0] for r in con.execute(
            "SELECT plan_id FROM vol_plan ORDER BY created_at")]
        if a.apply:
            print(f"快照：{emergency_snapshot(db, 'pre_rebuild_plans')}")

        for pid in plan_ids:
            prof_row = con.execute(
                "SELECT * FROM vol_candidate_profile WHERE profile_id=?", (pid,)).fetchone()
            if prof_row is None:
                print(f"跳过 {pid}：没有画像记录，无法复现")
                continue
            before = snapshot_stats(con, pid)
            prof = Profile.from_row(prof_row)
            if not a.apply:
                print(f"预演 {pid}: 现状 冲{before['冲'][0]}/稳{before['稳'][0]}/"
                      f"保{before['保'][0]}")
                continue
            plan = build_plan(con, prof,
                                quota=(_stored_quota(con, pid) if a.keep_quota else None))
            save_plan(con, plan, plan_id=pid)
            after = snapshot_stats(con, pid)
            print(f"重跑 {pid}")
            print(f"     冲 {before['冲'][0]:>2} → {after['冲'][0]:>2}"
                  f"（均概率 {before['冲'][1]} → {after['冲'][1]}）"
                  f"  稳 {before['稳'][0]:>2} → {after['稳'][0]:>2}"
                  f"  保 {before['保'][0]:>2} → {after['保'][0]:>2}"
                  f"（均概率 {before['保'][1]} → {after['保'][1]}）")
        if not a.apply:
            print("预演结束：--apply 才写库")
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
