"""预测校正方案扫描（只读，不写库）。

在 tools/forecast_bias_diag.py 与 tools/forecast_tier_calibration.py 基础上，
把「校正什么」和「怎么评」两件事都定死。

★ 上一版评估指标的缺陷（已修正）
  forecast_tier_calibration.py 里那个「档位判别准确率」是循环的：
  pred×k 会同时改 pred 和 band_lo/band_hi，而真值档位又用同一对
  band 去量实际位次 —— 于是指标被自己改了。本脚本不用它。

本脚本用三个互相独立的指标：

  M1 录取判别准确率 admit_acc
     对每个专业 + 每个候选位次 R：预测「能录」= R < pred，
     实际「能录」= R < actual，两者一致的比例。
     这是**独立**指标：只依赖 pred 与 actual，不依赖 band。
     与 tools/volunteer_backtest.py 的 admit_acc 同口径。

  M2 三档实际录取率（产品体感）
     被引擎标为「保/稳/冲」的 (专业, 考生位次) 对，实际能录的比例。
     保档是安全承诺（应≈100%）；稳档是「大概率能录」的承诺（应明显>50%）；
     冲档低是正常的（够不着）。

  M3 各档体量占比
     校正不能靠「把所有东西都塞进稳档」来提高稳档录取率 ——
     那只是把问题换个地方。稳档占比变化要一并看。

★ 校正方案的选择依据
  诊断结论：偏差是**局部**的，不是全局的。
    - 预测位次段 ≤8000：real/pred 中位比值 1.17–1.58（三年都>1）
    - 临床医学族：1.13–1.38（三年都>1）
    - 其余：1.00–1.08（基本无偏）
  所以全局乘系数（pred×1.1）会把本来准的低分段弄偏 —— 实测稳档
  录取率 55.3% → 38.7%，是负收益。方案只做分段/分族。

用法：python tools/forecast_correction_scan.py [--out output/xxx.json]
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

CLINICAL_KEYS = ("临床医学", "临床药学", "麻醉学", "影像学", "眼视光", "口腔医学")


def is_clinical(name: str) -> bool:
    return any(k in name for k in CLINICAL_KEYS)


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


def collect(con, target_year, lines, idx, hist, names):
    out = []
    for lk, byyear in hist.items():
        actual = byyear.get(target_year)
        if actual is None:
            continue
        f = forecast_lineage(list(byyear.values()), target_year, lines, idx,
                              point="last")
        if f is None or f.hist_years == 0:
            continue
        out.append({
            "pred": f.pred_rank, "lo": f.band_lo, "hi": f.band_hi,
            "actual": float(actual.min_rank),
            "clinical": is_clinical(names.get(lk, "")),
        })
    return out


def make_grid(items, n=60):
    acts = sorted(int(i["actual"]) for i in items)
    lo, hi = acts[0], acts[-1]
    out = []
    for k in range(n):
        t = k / (n - 1)
        out.append(int(lo * ((hi / lo) ** t)))
    return sorted(set(out))


def tier_of(rank: float, lo: float, hi: float) -> str:
    if rank < lo:
        return "保"
    if rank <= hi:
        return "稳"
    return "冲"


def evaluate(items, grid):
    """返回 (M1 admit_acc, M2 各档实际录取率, M3 各档体量占比)。"""
    ok = tot = 0
    per = {"保": [0, 0], "稳": [0, 0], "冲": [0, 0]}
    for it in items:
        pred, actual = it["pred"], it["actual"]
        lo, hi = it["lo"], it["hi"]
        for r in grid:
            ok += ((r < pred) == (r < actual))
            tot += 1
            t = tier_of(r, lo, hi)
            per[t][1] += 1
            if r < actual:
                per[t][0] += 1
    m2 = {t: (h / n if n else 0.0) for t, (h, n) in per.items()}
    m3 = {t: (n / tot if tot else 0.0) for t, (_h, n) in per.items()}
    return (ok / tot if tot else 0.0), m2, m3


def apply_corr(items, seg_t=None, seg_k=1.0, med_k=1.0, band_lo_k=1.0,
               band_hi_k=1.0):
    """分段/分族校正。

    seg_t  : 预测位次 ≤ seg_t 的单元按 seg_k 放大（高分段系统性偏乐观）
    med_k  : 临床医学族按 med_k 放大
    band_lo_k / band_hi_k : 带宽两端系数（band_lo↑ → 保档收紧；band_hi↑ → 冲档收紧）

    pred 放大时 band 同步按**相对宽度**保持（band_lo/band_hi 也乘同一 k），
    否则放大 pred 只会平移整个带，档位分布会漂。
    """
    out = []
    for it in items:
        p, lo, hi = it["pred"], it["lo"], it["hi"]
        k = 1.0
        if seg_t is not None and p <= seg_t:
            k *= seg_k
        if it["clinical"]:
            k *= med_k
        if k != 1.0:
            p, lo, hi = p * k, lo * k, hi * k
        lo, hi = lo * band_lo_k, hi * band_hi_k
        out.append({**it, "pred": p, "lo": lo, "hi": hi})
    return out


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

    # 方案定义：函数 (items) -> items
    schemes: list[tuple[str, object]] = [("基线", lambda it: it)]
    for t in (3000, 8000, 20000):
        for k in (1.05, 1.10, 1.15, 1.20):
            schemes.append((f"高分段(≤{t})×{k}",
                            (lambda t, k: (lambda it: apply_corr(it, seg_t=t, seg_k=k)))(t, k)))
    for k in (1.05, 1.10, 1.15, 1.20, 1.30):
        schemes.append((f"临床医学×{k}",
                        (lambda k: (lambda it: apply_corr(it, med_k=k)))(k)))
    for t, ks in ((8000, 1.10), (8000, 1.15), (3000, 1.15)):
        for km in (1.10, 1.15, 1.20):
            schemes.append((f"组合(≤{t}×{ks}, 临床×{km})",
                            (lambda t, ks, km: (lambda it: apply_corr(
                                it, seg_t=t, seg_k=ks, med_k=km)))(t, ks, km)))
    for bl, bh in ((1.0, 1.1), (1.0, 1.2), (0.95, 1.15), (0.9, 1.2)):
        schemes.append((f"band(lo×{bl},hi×{bh})",
                        (lambda bl, bh: (lambda it: apply_corr(
                            it, band_lo_k=bl, band_hi_k=bh)))(bl, bh)))
    for t, ks in ((8000, 1.15), (3000, 1.15)):
        for bl, bh in ((1.0, 1.1), (0.95, 1.15)):
            schemes.append((f"组合(≤{t}×{ks}) + band(lo×{bl},hi×{bh})",
                            (lambda t, ks, bl, bh: (lambda it: apply_corr(
                                it, seg_t=t, seg_k=ks,
                                band_lo_k=bl, band_hi_k=bh)))(t, ks, bl, bh)))

    per_year: dict = {}
    for y in years:
        items = collect(con, y, lines, idx, hist, names)
        grid = make_grid(items)
        print("=" * 104)
        print(f"目标年 {y}：{len(items)} 个专业，候选位次网格 {len(grid)} 个")
        print("=" * 104)
        print(f"{'方案':<40}{'M1判别':>9}{'M2保':>9}{'M2稳':>9}{'M2冲':>9}"
              f"{'M3稳占比':>10}")
        print("-" * 104)
        yr_res = {}
        for tag, fn in schemes:
            acc, m2, m3 = evaluate(fn(items), grid)
            print(f"{tag:<40}{acc*100:>8.2f}%{m2['保']*100:>8.1f}%{m2['稳']*100:>8.1f}%"
                  f"{m2['冲']*100:>8.1f}%{m3['稳']*100:>9.1f}%")
            yr_res[tag] = {
                "admit_acc": round(acc, 4),
                "m2": {t: round(v, 4) for t, v in m2.items()},
                "m3": {t: round(v, 4) for t, v in m3.items()},
            }
        per_year[str(y)] = yr_res
        print()

    print("=" * 104)
    print("三年汇总")
    print("=" * 104)
    print(f"{'方案':<40}" + "".join(f"{y:>10}" for y in years)
          + f"{'M1均值':>10}{'M2稳均值':>10}{'M2保均值':>10}")
    print("-" * 104)
    summary = {}
    for tag, _fn in schemes:
        accs = [per_year[str(y)][tag]["admit_acc"] for y in years]
        st = [per_year[str(y)][tag]["m2"]["稳"] for y in years]
        ba = [per_year[str(y)][tag]["m2"]["保"] for y in years]
        print(f"{tag:<40}" + "".join(f"{v*100:>9.2f}%" for v in accs)
              + f"{statistics.mean(accs)*100:>9.2f}%{statistics.mean(st)*100:>9.1f}%"
              + f"{statistics.mean(ba)*100:>9.1f}%")
        summary[tag] = {
            "admit_acc_by_year": {str(y): per_year[str(y)][tag]["admit_acc"] for y in years},
            "admit_acc_mean": round(statistics.mean(accs), 4),
            "stable_mean": round(statistics.mean(st), 4),
            "safe_mean": round(statistics.mean(ba), 4),
        }
    per_year["summary"] = summary

    if args.out:
        Path(args.out).write_text(
            json.dumps(per_year, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
