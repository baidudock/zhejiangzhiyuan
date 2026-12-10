"""G-23q 代理预测验收：只用「本段无历史」的 lineage 做真实命中检验。

与 pool_acceptance.py 的区别
---------------------------
pool_acceptance 验的是**有本段历史**的单元，用自身历史预测目标年。
本工具验的是 G-23q 新增的**代理单元**：它们没有本段历史，预测完全来自
同校同层次 peer。若不单独验收，代理预测即使系统性失灵，也会被有大量
自身历史的单元平均掉 —— 这正是踩坑 #55「比例全绿 ≠ 数据正确」。

口径：直接调用 `etl.forecast_proxy.proxy_rows`，与写库路径**共用同一实现**，
避免验收脚本和 ETL 各算一套导致「验收通过但线上不是那套」。
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

from forecast_proxy import (  # noqa: E402
    DEV_Q, MIN_PEERS, RECENT_YEARS, proxy_rows,
)
from volunteer_engine import tier_of  # noqa: E402


GRID = [210_000, 230_000]
YEARS = [2024, 2025, 2026]


def evaluate(con: sqlite3.Connection, target_year: int, **kwargs) -> dict:
    rows = proxy_rows(con, target_year, "二段",
                      active_only=True, require_no_local_history=True,
                      skip_existing=False, **kwargs)
    actual = {lk: int(mr) for lk, mr in con.execute(
        "SELECT lineage_key, MIN(min_rank) FROM v_program_line "
        "WHERE year=? AND batch='二段' AND lineage_key IS NOT NULL "
        "AND min_rank IS NOT NULL GROUP BY lineage_key", (target_year,))}
    report: dict[int, dict[str, tuple[int, int]]] = {
        x: {"保": [0, 0], "稳": [0, 0], "冲": [0, 0]} for x in GRID}
    for _year, _batch, lk, _ref, pred, lo, hi, *_rest in rows:
        a = actual.get(lk)
        if a is None:
            continue
        f = type("F", (), {"pred_rank": pred, "band_lo": lo, "band_hi": hi})()
        for x in GRID:
            t = tier_of(x, f)
            report[x][t][0] += 1
            if a >= x:
                report[x][t][1] += 1
    return report


def verdict(report: dict) -> bool:
    ok = True
    for x, row in report.items():
        b, w, c = row["保"][0], row["稳"][0], row["冲"][0]
        rates = {t: (h / n if n else 0.0) for t, (n, h) in row.items()}
        cond = [
            ("保≥95%", rates["保"] >= 0.95),
            ("稳35–70%", 0.35 <= rates["稳"] <= 0.70),
            ("冲≤15%", rates["冲"] <= 0.15),
            ("单调 保>稳>冲", rates["保"] > rates["稳"] > rates["冲"]),
        ]
        bad = [n for n, v in cond if not v]
        cells = "  ".join(
            f"{t} {rates[t]:6.1%}(n={row[t][0]:<4})" for t in ("保", "稳", "冲"))
        print(f"  X={x:<7} {cells}" + ("   ✗ " + ",".join(bad) if bad else "   ✓"))
        if bad:
            ok = False
    return ok


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/gaokao.db")
    ap.add_argument("--year", type=int, help="只验一个目标年；缺省验 2024/2025/2026")
    ap.add_argument("--min-peers", type=int, default=MIN_PEERS)
    ap.add_argument("--recent-years", type=int, default=RECENT_YEARS)
    ap.add_argument("--dev-q", type=float, default=DEV_Q)
    a = ap.parse_args(argv)

    con = sqlite3.connect(a.db)
    kwargs = dict(min_peers=a.min_peers, recent_years=a.recent_years, dev_q=a.dev_q)
    years = [a.year] if a.year else YEARS
    all_ok = True
    for y in years:
        print(f"G-23q 代理预测验收：目标年 {y} 二段（本段无历史 lineage）")
        print("-" * 78)
        all_ok &= verdict(evaluate(con, y, **kwargs))
        print()
    print("=" * 78)
    print("结论：" + ("代理预测分档语义可用" if all_ok else "代理预测存在失效项，不得写库"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
