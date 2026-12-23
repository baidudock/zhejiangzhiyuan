"""一段代理预测批次口径回归（G-23r）。

守三件事：
  1. 一段必须用一段线做难度漂移，不能沿用旧的硬编码二段线；
  2. 一段点估计与带宽都必须夹到当年一段线 rank_at，不能越界到二段量级；
  3. 二段既有输出不变（同一套算法，只有批次参数不同）。

不写库；全部用 proxy_rows() 的返回值断言。
"""
from __future__ import annotations

import sqlite3
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

from forecast_proxy import (BATCH_LINE, _max_rank_of_batch, proxy_rows, apply)  # noqa: E402
from volunteer_engine import (HistPoint, adjust_rank_to_target, load_control_lines,  # noqa: E402
                              load_score_rank_indexes)

DB = ROOT / "data" / "gaokao.db"

PASS = FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  PASS  {name}" + (f"  {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def main() -> int:
    con = sqlite3.connect(DB)
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)

    print("=== 1. 批次参数映射 ===")
    check("一段→一段线", BATCH_LINE["一段"] == "一段线")
    check("二段→二段线", BATCH_LINE["二段"] == "二段线")
    cap1 = _max_rank_of_batch(con, 2026, "一段", idx)
    cap2 = _max_rank_of_batch(con, 2026, "二段", idx)
    check("一段上限取一段线 rank_at", cap1 == 184816, f"cap={cap1}")
    check("二段上限仍取一分一段表最大位次", cap2 == 292753, f"cap={cap2}")

    print("=== 2. 漂移线确实影响预测（防「改了等于没改」） ===")
    hp = HistPoint(2025, 490.0, 120000)
    r1 = adjust_rank_to_target(hp, 2026, lines, idx, "一段线")
    r2 = adjust_rank_to_target(hp, 2026, lines, idx, "二段线")
    check("同一历史点在两条线下结果不同", abs(r1 - r2) > 100,
          f"一段线={r1:.0f} 二段线={r2:.0f}")

    print("=== 3. 一段代理行口径 ===")
    rows = proxy_rows(con, 2026, "一段", skip_existing=False)
    check("一段代理行数量", len(rows) >= 3000, f"n={len(rows)}")
    check("批次全部为一段", all(r[1] == "一段" for r in rows))
    check("method 全部为 proxy_*", all(str(r[10]).startswith("proxy_") for r in rows))
    check("hist_years 全为 0", all(r[7] == 0 for r in rows))
    check("volatility_source 全为 proxy", all(r[9] == "proxy" for r in rows))
    check("ref_year < 目标年", all(int(r[3]) < 2026 for r in rows))
    check("pred_rank 不越一段上限", all(r[4] <= cap1 for r in rows),
          f"max={max(r[4] for r in rows):.0f}")
    check("band_hi 不越一段上限", all(r[6] <= cap1 for r in rows),
          f"max={max(r[6] for r in rows):.0f}")
    check("band_lo <= pred <= band_hi 不矛盾",
          all(r[5] <= r[4] <= r[6] for r in rows))

    print("=== 4. 不得碰压线单元与已有预测 ===")
    line_units = {
        r[0] for r in con.execute(
            """SELECT p.lineage_key FROM admit_record a
               JOIN core_program p ON p.program_id=a.program_id
               WHERE a.year=2026 AND a.batch='一段' AND a.min_score=494
                 AND a.min_rank IS NULL""")}
    check("压线单元不进代理", line_units.isdisjoint({r[2] for r in rows}),
          f"压线 lineage={len(line_units)}")
    existing = {r[0] for r in con.execute(
        "SELECT lineage_key FROM vol_rank_forecast WHERE target_year=2026 AND batch='一段'")}
    rows_default = proxy_rows(con, 2026, "一段")     # 默认 skip_existing=True
    check("已有本段预测不被覆盖",
          existing.isdisjoint({r[2] for r in rows_default}),
          f"默认模式 n={len(rows_default)}")
    own_hist = {r[0] for r in con.execute(
        """SELECT DISTINCT lineage_key FROM v_program_line
           WHERE batch='一段' AND year<2026 AND min_rank IS NOT NULL AND min_rank>=1""")}
    check("require_no_local_history=True 时不碰自身历史",
          own_hist.isdisjoint({r[2] for r in rows_default}),
          f"有自身历史 lineage={len(own_hist)}")
    check("默认模式只补缺口", len(rows_default) < len(rows),
          f"{len(rows_default)} < {len(rows)}")

    print("=== 5. 二段既有口径不变 ===")
    rows2 = proxy_rows(con, 2026, "二段", skip_existing=False)
    check("二段仍有代理行", len(rows2) >= 1500, f"n={len(rows2)}")
    check("二段 pred 不越自身上限", all(r[4] <= cap2 for r in rows2))

    print("=== 6. 分档真实性（对照 2026 实际录取位次） ===")
    actual = {lk: mr for lk, mr in con.execute(
        """SELECT p.lineage_key, a.min_rank FROM admit_record a
           JOIN core_program p ON p.program_id=a.program_id
           WHERE a.year=2026 AND a.batch='一段' AND a.min_rank IS NOT NULL""")}
    X = 20000
    g = {"保": [], "稳": [], "冲": []}
    for r in rows:
        act = actual.get(r[2])
        if act is None:
            continue
        lo, hi = r[5], r[6]
        t = "保" if X < lo else ("稳" if X <= hi else "冲")
        g[t].append(act >= X)
    rate = lambda t: 100 * statistics.mean(g[t]) if g[t] else 0.0
    check("保档样本足够", len(g["保"]) >= 100, f"n={len(g['保'])}")
    check(f"候选位次 {X} 保档真实录取率 >=95%", rate("保") >= 95,
          f"{rate('保'):.1f}%")
    check(f"候选位次 {X} 冲档真实录取率 <=15%", rate("冲") <= 15,
          f"{rate('冲'):.1f}%")
    check("保 > 稳 > 冲", rate("保") > rate("稳") > rate("冲"),
          f"{rate('保'):.1f}/{rate('稳'):.1f}/{rate('冲'):.1f}")

    print("=== 7. 干跑不写库 ===")
    before = con.execute("SELECT COUNT(*) FROM vol_rank_forecast").fetchone()[0]
    n = apply(con, 2026, "一段", dry_run=True, skip_existing=False)
    after = con.execute("SELECT COUNT(*) FROM vol_rank_forecast").fetchone()[0]
    check("干跑行数与代理行一致", n == len(rows), f"{n}/{len(rows)}")
    check("干跑不写库", before == after)

    print("=== 8. 表顶截断区保护（2023 试验班类塌缩成 2650 修复） ===")
    # 2022 一分一段表顶 687 分累计 301 人，前 301 名 score_of_rank 全压成 687；
    # 2022→2023 一段线 -9，使 678 落进 2023 表内 2650 位，绕过溢出保护。
    top_cum_2022 = idx[2022]._cums[-1]
    check("2022 表顶累计为 301", top_cum_2022 == 301, f"{top_cum_2022}")
    r_top = adjust_rank_to_target(HistPoint(2022, 703, 10), 2023, lines, idx)
    check("源年表顶截断区位次直接返回原位次（不塌缩 2650）",
          abs(r_top - 10) < 1e-6, f"pred={r_top}")
    # 2023 目标年真实历史全量复算，不应再出现 2650 塌缩
    hist = {}
    for lk, y, ms, mr in con.execute(
        """SELECT p.lineage_key, a.year, a.min_score, a.min_rank
             FROM core_program p JOIN admit_record a ON a.program_id=p.program_id
            WHERE a.batch='一段' AND a.min_rank IS NOT NULL AND a.min_score IS NOT NULL
              AND a.min_rank>=1 AND a.record_id NOT IN (SELECT record_id FROM v_admit_one_placeholder)
            ORDER BY a.year"""):
        hist.setdefault(lk, {})[int(y)] = HistPoint(int(y), float(ms), float(mr))
    collapse = 0
    for by in hist.values():
        if 2023 not in by:
            continue
        pts = [p for y, p in by.items() if y < 2023]
        if pts and abs(adjust_rank_to_target(pts[-1], 2023, lines, idx) - 2650) < 1:
            collapse += 1
    check("2023 目标年 pred=2650 塌缩样本数为 0", collapse == 0, f"n={collapse}")
    # 2026 生产预测不受影响（段线漂移 +4 本就触发原溢出保护）
    diff26 = 0
    for lk, pred_rank in con.execute(
        "SELECT lineage_key, pred_rank FROM vol_rank_forecast WHERE target_year=2026 AND batch='一段'"):
        by = hist.get(lk)
        if not by:
            continue
        pts = [p for y, p in by.items() if y < 2026]
        if not pts:
            continue
        if abs(adjust_rank_to_target(pts[-1], 2026, lines, idx) - pred_rank) > 1:
            diff26 += 1
    check("2026 生产预测零差异（无需重算预测表）", diff26 == 0, f"diff={diff26}")

    print(f"\nforecast_proxy_segment: PASS {PASS} FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
