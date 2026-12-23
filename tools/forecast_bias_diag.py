"""预测偏差结构诊断（只读，不写库）。

目的：回答三个问题，决定「要不要在预测层做偏差校正」。

  Q1 偏差是结构性的吗？
     滚动回测三个目标年（2024/2025/2026），每个目标年只用它之前的年份训练。
     如果「real/pred 比值」在三个目标年上朝同一个方向、量级相近，
     那就是**系统性偏差**，可以在预测层用一个有依据的系数校正。
     如果只在 2026 出现、方向和量级都变，那是偶发，不该硬编码系数。

  Q2 偏差跟什么有关？
     按 (a) 预测位次段 (b) 专业族（临床医学 / 计算机 / …）分桶。
     如果偏差强烈依赖某两个维度，说明校正必须分维度做，不能用一个全局系数。

  Q3 校正后有没有收益？
     对每个候选校正方案，回测「校正前 vs 校正后」的
       MAE / 中位相对误差 / 录取判别准确率 / real>pred 比例
     判别准确率是最关键的指标 —— 冲稳保分档最终依赖它。

口径与 tools/volunteer_backtest.py 完全一致（point='last'，只用目标年前的年份），
避免出现「诊断工具口径 ≠ 生产口径」的伪结论。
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

from volunteer_engine import (  # noqa: E402
    HistPoint, forecast_lineage, load_control_lines, load_score_rank_indexes,
)

DB = ROOT / "data" / "gaokao.db"

# 专业族关键词（与 etl/volunteer_recommend.py 的 FAMILIES 对齐，
# 但这里用的是**专业名模糊匹配**，用于诊断分组，不参与生产逻辑）
FAMILY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("临床医学", ("临床医学", "临床药学", "麻醉学", "影像学", "眼视光", "口腔医学")),
    ("计算机", ("计算机", "软件工程", "网络空间安全", "信息安全", "物联网工程", "人工智能",
                "数据科学", "大数据")),
    ("金融", ("金融", "金融科技", "保险", "经济", "会计", "审计")),
    ("师范", ("师范", "学前教育")),
    ("工商管理", ("工商管理", "市场营销", "人力资源", "物流", "电子商务", "国际经济与贸易")),
    ("电子信息", ("电子信息", "通信工程", "微电子", "光电", "集成电路", "电子科学与技术")),
    ("机械", ("机械", "车辆工程", "航空", "材料成型", "过程装备")),
)


def family_of(name: str) -> str:
    for label, kws in FAMILY_KEYWORDS:
        for kw in kws:
            if kw in name:
                return label
    return "其他"


def load_history(con: sqlite3.Connection, batch: str = "一段"):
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


def run_backtest(hist, names, target_year, lines, idx):
    """返回 [(lineage, pred, actual, family, hist_years)]。"""
    out = []
    for lk, byyear in hist.items():
        actual = byyear.get(target_year)
        if actual is None:
            continue
        f = forecast_lineage(list(byyear.values()), target_year, lines, idx,
                              point="last")
        if f is None or f.hist_years == 0:
            continue
        out.append((lk, f.pred_rank, float(actual.min_rank),
                    family_of(names.get(lk, "")), f.hist_years))
    return out


RANK_BUCKETS = [(0, 1000), (1000, 3000), (3000, 8000), (8000, 20000),
                (20000, 50000), (50000, 120000), (120000, 10 ** 9)]


def bucket_label(lo: int, hi: int) -> str:
    return f"{lo:,}–{hi:,}" if hi < 10 ** 9 else f"{lo:,}+"


def ratio_stats(rows):
    """返回 (n, median_ratio, p_gt1, med_ape)。"""
    if not rows:
        return 0, 0.0, 0.0, 0.0
    rs = [a / p for _l, p, a, _f, _h in rows if p > 0]
    apes = [abs(p - a) / a for _l, p, a, _f, _h in rows if a > 0]
    return (len(rows), statistics.median(rs),
            sum(1 for r in rs if r > 1) / len(rs),
            statistics.median(apes))


def admit_acc(rows, n_grid=40):
    """录取判别准确率：考生位次 X < 实际位次 则能录。"""
    if not rows:
        return 0.0
    acts = [int(a) for _l, _p, a, _f, _h in rows]
    lo, hi = min(acts), max(acts)
    step = max(1, (hi - lo) // n_grid)
    grid = list(range(lo, hi + 1, step))[:n_grid]
    ok = tot = 0
    for x in grid:
        for _l, p, a, _f, _h in rows:
            ok += (1 if x < a else 0) == (1 if x < p else 0)
            tot += 1
    return ok / tot if tot else 0.0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch", default="一段")
    ap.add_argument("--years", default="2024,2025,2026")
    ap.add_argument("--out", default="")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    lines = load_control_lines(con)
    idx = load_score_rank_indexes(con)
    hist, names = load_history(con, args.batch)
    years = [int(y) for y in args.years.split(",")]

    report: dict = {"batch": args.batch, "years": years}

    print("=" * 78)
    print("Q1 总体偏差：real/pred 比值（>1 = 实际位次比预测差，模型偏乐观）")
    print("=" * 78)
    print(f"{'目标年':<8}{'样本':>8}{'中位比值':>12}{'P(比值>1)':>12}"
          f"{'中位相对误差':>14}{'判别准确率':>12}")
    print("-" * 78)
    all_rows: dict[int, list] = {}
    for y in years:
        rows = run_backtest(hist, names, y, lines, idx)
        all_rows[y] = rows
        n, med, pgt, mape = ratio_stats(rows)
        print(f"{y:<10}{n:>8}{med:>12.3f}{pgt*100:>11.1f}%{mape*100:>13.1f}%"
              f"{admit_acc(rows)*100:>11.1f}%")
        report.setdefault("overall", {})[y] = {
            "n": n, "median_ratio": round(med, 4), "p_gt_1": round(pgt, 4),
            "med_ape": round(mape, 4), "admit_acc": round(admit_acc(rows), 4),
        }

    print()
    print("=" * 78)
    print("Q2a 按「预测位次段」分桶的中位比值（看偏差是否依赖分数段）")
    print("=" * 78)
    hdr = f"{'预测位次段':<16}" + "".join(f"{y:>18}" for y in years)
    print(hdr)
    print("-" * len(hdr))
    bucket_rows: dict = {}
    for lo, hi in RANK_BUCKETS:
        line = f"{bucket_label(lo, hi):<16}"
        bucket_rows[bucket_label(lo, hi)] = {}
        for y in years:
            sub = [r for r in all_rows[y] if lo <= r[1] < hi]
            n, med, pgt, _m = ratio_stats(sub)
            line += f"{med:>10.3f}({pgt*100:>4.0f}%)" if n else f"{'—':>18}"
            if n:
                bucket_rows[bucket_label(lo, hi)][y] = {
                    "n": n, "median_ratio": round(med, 4), "p_gt_1": round(pgt, 4)}
        print(line)
    report["by_pred_bucket"] = bucket_rows

    print()
    print("=" * 78)
    print("Q2b 按「专业族」分桶的中位比值（看偏差是否依赖专业）")
    print("=" * 78)
    fams = sorted({f for y in years for _l, _p, _a, f, _h in all_rows[y]})
    hdr = f"{'专业族':<16}" + "".join(f"{y:>18}" for y in years)
    print(hdr)
    print("-" * len(hdr))
    fam_rows: dict = {}
    for fam in fams:
        line = f"{fam:<16}"
        fam_rows[fam] = {}
        for y in years:
            sub = [r for r in all_rows[y] if r[3] == fam]
            n, med, pgt, _m = ratio_stats(sub)
            line += f"{med:>10.3f}({pgt*100:>4.0f}%)" if n else f"{'—':>18}"
            if n:
                fam_rows[fam][y] = {
                    "n": n, "median_ratio": round(med, 4), "p_gt_1": round(pgt, 4)}
        print(line)
    report["by_family"] = fam_rows

    print()
    print("=" * 78)
    print("Q2c 临床医学 × 预测位次段 交叉（细分）")
    print("=" * 78)
    print(f"{'预测位次段':<16}" + "".join(f"{y:>18}" for y in years))
    print("-" * 62)
    for lo, hi in RANK_BUCKETS:
        line = f"{bucket_label(lo, hi):<16}"
        for y in years:
            sub = [r for r in all_rows[y]
                   if lo <= r[1] < hi and r[3] == "临床医学"]
            n, med, pgt, _m = ratio_stats(sub)
            line += f"{med:>10.3f}({pgt*100:>4.0f}%)" if n else f"{'—':>18}"
        print(line)

    print()
    print("=" * 78)
    print("Q3 校正方案扫描（目标年 2026；校正 = pred × 系数后与实际比较）")
    print("=" * 78)
    y = years[-1]
    rows = all_rows[y]
    print(f"{'方案':<34}{'MAE':>10}{'中位APE':>10}{'判别准确率':>12}{'P(比值>1)':>12}")
    print("-" * 78)

    def eval_scheme(tag, fn):
        adj = [(l, fn(p), a, f, h) for l, p, a, f, h in rows]
        errs = [abs(p - a) for _l, p, a, _f, _h in adj]
        _n, _med, pgt, mape = ratio_stats(adj)
        mae = statistics.mean(errs) if errs else 0
        acc = admit_acc(adj)
        print(f"{tag:<34}{mae:>10.0f}{mape*100:>9.1f}%{acc*100:>11.1f}%{pgt*100:>11.1f}%")
        return {"mae": round(mae, 1), "med_ape": round(mape, 4),
                "admit_acc": round(acc, 4), "p_gt_1": round(pgt, 4)}

    schemes: dict = {"基线（不校正）": lambda p: p}
    for k in (1.02, 1.05, 1.10, 1.15, 1.20):
        schemes[f"全局 ×{k}"] = (lambda k: (lambda p: p * k))(k)
    for k in (1.05, 1.10, 1.15, 1.20):
        schemes[f"高分段(≤3000) ×{k}"] = (
            lambda k: (lambda p: p * k if p <= 3000 else p))(k)
    for k in (1.05, 1.10, 1.15):
        schemes[f"临床医学 ×{k}"] = (
            lambda k: (lambda p, f=None: p))(k)  # 占位，下面单独算
    report["schemes"] = {}
    for tag, fn in schemes.items():
        if tag.startswith("临床医学"):
            continue
        report["schemes"][tag] = eval_scheme(tag, fn)

    # 临床医学单独校正（需要 family 信息）
    for k in (1.05, 1.10, 1.15, 1.20, 1.30):
        def fn(p, f, k=k):
            return p * k if f == "临床医学" else p
        adj = [(l, fn(p, f), a, f, h) for l, p, a, f, h in rows]
        errs = [abs(p - a) for _l, p, a, _f, _h in adj]
        _n, _med, pgt, mape = ratio_stats(adj)
        mae = statistics.mean(errs) if errs else 0
        acc = admit_acc(adj)
        tag = f"临床医学 ×{k}"
        print(f"{tag:<34}{mae:>10.0f}{mape*100:>9.1f}%{acc*100:>11.1f}%{pgt*100:>11.1f}%")
        report["schemes"][tag] = {"mae": round(mae, 1), "med_ape": round(mape, 4),
                                  "admit_acc": round(acc, 4), "p_gt_1": round(pgt, 4)}

    # 组合：高分段 + 临床医学
    for kb in (1.10, 1.15):
        for km in (1.10, 1.20):
            def fn(p, f, kb=kb, km=km):
                r = p * (kb if p <= 3000 else 1.0)
                return r * (km if f == "临床医学" else 1.0)
            adj = [(l, fn(p, f), a, f, h) for l, p, a, f, h in rows]
            errs = [abs(p - a) for _l, p, a, _f, _h in adj]
            _n, _med, pgt, mape = ratio_stats(adj)
            mae = statistics.mean(errs) if errs else 0
            acc = admit_acc(adj)
            tag = f"组合(≤3000×{kb}, 临床×{km})"
            print(f"{tag:<34}{mae:>10.0f}{mape*100:>9.1f}%{acc*100:>11.1f}%{pgt*100:>11.1f}%")
            report["schemes"][tag] = {"mae": round(mae, 1), "med_ape": round(mape, 4),
                                      "admit_acc": round(acc, 4), "p_gt_1": round(pgt, 4)}

    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
