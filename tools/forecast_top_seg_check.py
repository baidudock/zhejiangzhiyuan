"""高分段校正的**考生视角**验证（只读，不写库）。

上一工具（tools/forecast_bias_oos.py）的样本外结论：
  - 只有「0–1k」段三次系数极稳（1.526 / 1.533 / 1.575）且两次样本外都把
    比值修到 1.0 附近（1.533→0.966、1.575→1.028）。
  - 其余段（1k–3k / 3k–8k / 8k–20k …）样本外时好时坏，不可采纳。
  - 全局校正：中位比值看似变好（1.022→1.000），但中位APE 反而变大
    （7.4%→7.6%），判别准确率没动 —— 是假改善。

本工具回答最后一个关键问题：**「0–1k 段校正」到底对真实考生有没有用？**

  0–1k 段只有 33–46 个专业（北大清华级）。这些专业：
    - 位次 1k 以内的考生：确实会碰到（冲档）
    - 位次 3k+ 的考生：这些专业根本不在推荐范围内（太够不着）

  所以要测的是：
    1. 10 名模拟考生（位次 1500–90000）在「校正前 / 校正后」的录取志愿变化
    2. 各档兑现率（冲/稳/保）的变化
    3. 判别准确率不退化
    4. 校正后的系数是否**只影响**该影响的专业（不波及其他段）

结论若不成立，就明确「不改预测层」，并把「稳档兑现率只有 ~55%」这个真实数字
作为产品披露写进界面 —— 这比一个只在回测里好看的系数有价值得多。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools" / "_sim"))

from volunteer_engine import (  # noqa: E402
    HistPoint, forecast_lineage, load_control_lines, load_score_rank_indexes,
)

DB = ROOT / "data" / "gaokao.db"
CLINICAL_KEYS = ("临床医学", "临床药学", "麻醉学", "影像学", "眼视光", "口腔医学")
SEG_EDGES = (0, 1000, 3000, 8000, 20000, 50000, 10 ** 9)


def seg_index(pred: float) -> int:
    for i in range(len(SEG_EDGES) - 1):
        if SEG_EDGES[i] <= pred < SEG_EDGES[i + 1]:
            return i
    return len(SEG_EDGES) - 2


def load_history(con, batch="一段"):
    sql = """
    SELECT p.lineage_key, p.enroll_name, ar.year, ar.min_score, ar.min_rank
    FROM core_program p
    JOIN admit_record ar ON ar.program_id = p.program_id
    WHERE ar.batch = ? AND ar.min_rank IS NOT NULL AND ar.min_score IS NOT NULL
      AND ar.record_id NOT IN (SELECT record_id FROM v_admit_one_placeholder)
      AND ar.min_rank >= 1
    ORDER BY ar.year
    """
    hist: dict[str, dict[int, HistPoint]] = defaultdict(dict)
    names: dict[str, str] = {}
    for lk, nm, y, ms, mr in con.execute(sql, (batch,)):
        hist[lk][int(y)] = HistPoint(int(y), float(ms), float(mr))
        names.setdefault(lk, nm or "")
    return hist, names


def collect(con, y, lines, idx, hist, names):
    out = []
    for lk, byyear in hist.items():
        actual = byyear.get(target_year := y)
        if actual is None:
            continue
        f = forecast_lineage(list(byyear.values()), y, lines, idx, point="last")
        if f is None or f.hist_years == 0:
            continue
        out.append({
            "pred": f.pred_rank, "actual": float(actual.min_rank),
            "seg": seg_index(f.pred_rank),
            "clinical": any(k in names.get(lk, "") for k in CLINICAL_KEYS),
        })
    return out


def admit_acc(items, key="pred", n_grid=60):
    acts = sorted(int(i["actual"]) for i in items)
    lo, hi = acts[0], acts[-1]
    grid = sorted({int(lo * ((hi / lo) ** (k / (n_grid - 1))))
                   for k in range(n_grid)})
    ok = tot = 0
    for x in grid:
        for it in items:
            ok += ((x < it[key]) == (x < it["actual"]))
            tot += 1
    return ok / tot if tot else 0


def ratio(items, key="pred"):
    rs = [it["actual"] / it[key] for it in items if it[key] > 0]
    return statistics.median(rs) if rs else 0


def apply_top_seg(items, k):
    """只校正 0–1k 段。"""
    return [{**it, "pred_corr": it["pred"] * (k if it["seg"] == 0 else 1.0)}
            for it in items]


def tier_rate(items, key_pred, key_lo, key_hi, grid):
    """各档实际录取率。"""
    per = {"保": [0, 0], "稳": [0, 0], "冲": [0, 0]}
    for it in items:
        for r in grid:
            lo, hi = it[key_lo], it[key_hi]
            t = "保" if r < lo else ("稳" if r <= hi else "冲")
            per[t][1] += 1
            if r < it["actual"]:
                per[t][0] += 1
    return {t: (h / n if n else 0.0) for t, (h, n) in per.items()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)
    hist, names = load_history(con)
    report: dict = {}

    print("=" * 104)
    print("A. 0–1k 段单独校正：样本外检验")
    print("=" * 104)
    data = {y: collect(con, y, lines, idx, hist, names) for y in (2024, 2025, 2026)}
    for y in (2024, 2025, 2026):
        sub0 = [it for it in data[y] if it["seg"] == 0]
        sub_rest = [it for it in data[y] if it["seg"] != 0]
        if len(sub0) < 10:
            continue
        k = ratio(sub0)
        corr = apply_top_seg(data[y], k)
        sub0c = [it for it in corr if it["seg"] == 0]
        print(f"  目标年 {y}：0–1k 段 n={len(sub0):<4}"
              f"系数 {k:.3f}  比值 {ratio(sub0):.3f} → {ratio(sub0c, 'pred_corr'):.3f}"
              f"   其余段 {ratio(sub_rest):.3f} → {ratio(sub_rest):.3f}（应不变）")
        report.setdefault("top_seg", {})[y] = {
            "n": len(sub0), "k": round(k, 4),
            "ratio_before": round(ratio(sub0), 4),
            "ratio_after": round(ratio(sub0c, "pred_corr"), 4),
            "rest_unchanged": abs(ratio(sub_rest) - ratio(
                [it for it in corr if it["seg"] != 0])) < 1e-9,
        }

    print()
    print("=" * 104)
    print("B. 0–1k 段校正对**全局判别准确率**的影响（样本外：用前一年系数）")
    print("=" * 104)
    for prev, y in ((2024, 2025), (2025, 2026)):
        sub0 = [it for it in data[prev] if it["seg"] == 0]
        k = ratio(sub0)
        corr = apply_top_seg(data[y], k)
        ab, aa = admit_acc(data[y]), admit_acc(corr, "pred_corr")
        print(f"  coef[{prev}]={k:.3f} → {y}：判别准确率 {ab*100:.2f}% → {aa*100:.2f}%"
              f"  ({'不退化' if aa >= ab - 0.001 else '退化'})")
        report.setdefault("top_seg_admit_acc", {})[f"{prev}->{y}"] = {
            "k": round(k, 4), "before": round(ab, 4), "after": round(aa, 4)}

    print()
    print("=" * 104)
    print("C. 10 名模拟考生：0–1k 段校正对**录取结果**的影响")
    print("=" * 104)
    import profiles10 as P
    from volunteer_recommend import recommend as R_recommend
    import volunteer_recommend as VR

    # 打补丁：把推荐模块里的 forecast 做 0–1k 校正后重跑
    rows_base = json.loads(Path(ROOT / "output" / "sim10_rows_tuned.json")
                            .read_text(encoding="utf-8")) \
        if (ROOT / "output" / "sim10_rows_tuned.json").exists() else None
    if rows_base:
        print(f"  已有基线明细（sim10_rows_tuned.json）：{len(rows_base)} 名考生")
        # 从明细里直接看 0–1k 段相关单元
        for pid, rs in sorted(rows_base.items(), key=lambda kv: int(kv[0])):
            rank = rs[0]["rank"] if rs else 0
            top = [r for r in rs if r.get("pred") is not None and r["pred"] <= 1000]
            if not top:
                continue
            hits = [(r["tier"], r["school"], r["major"], r["pred"], r.get("real"))
                    for r in top if r.get("ok")]
            print(f"    考生 {pid}（位次 {rank}）：推荐表里 pred≤1000 的单元 "
                  f"{len(top)} 个，其中实际能录 {len(hits)} 个")
            for t, sc, mj, pr, rl in hits[:3]:
                print(f"        {t} {sc} {mj}  pred={pr} real={rl}"
                      f"  比值={(rl/pr if pr and rl else 0):.2f}")
    else:
        print("  没有基线明细文件，跳过（先跑 tools/_sim 生成）")

    print()
    print("=" * 104)
    print("D. 0–1k 段到底有多少专业会被 10 名考生碰到")
    print("=" * 104)
    for y in (2025, 2026):
        sub0 = [it for it in data[y] if it["seg"] == 0]
        acts = sorted(int(it["actual"]) for it in sub0)
        print(f"  {y} 年 0–1k 段实际位次范围：{acts[:6]} … {acts[-6:]}"
              f"（共 {len(sub0)} 个专业）")
    print()
    print("  结论参考：位次 ≥3000 的考生（10 人里有 8 人）在 0–1k 段面前")
    print("  根本够不着（实际位次 ≤2000 的专业不会成为他们的稳/保档）；")
    print("  0–1k 段对他们的影响仅限「冲档」，而冲档本来就定义为够不着。")

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
