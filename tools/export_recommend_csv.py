# -*- coding: utf-8 -*-
"""生成 80 志愿推荐表 CSV（与 /recommend 界面同一套代码路径与口径）。

用法：python tools/export_recommend_csv.py [--out output/xxx.csv]
默认条件 = 界面上手填的那位考生：2026 物理化学生物、位次 5800、女、
计算机/大数据/人工智能/互联网金融/临床医学（按兴趣排序）、长三角 + 京西蓉穗。
"""
from __future__ import annotations

import argparse
import csv
import os
import sqlite3
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "etl"))

import volunteer_recommend as R  # noqa: E402

HEAD = ["序号", "档位", "院校", "层次", "专业", "城市", "2025位次", "2024位次", "2023位次",
        "2026预测位次", "预测波动带下限", "预测波动带上限",
        "档位边界下限", "档位边界上限", "相对把握度%", "计划数", "学费", "兴趣",
        "兴趣优先级", "综合分", "兴趣分", "学校档次分", "专业前景分", "学科评估",
        "一流本科专业", "长学制", "前景依据", "预测口径"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/gaokao.db")
    ap.add_argument("--out", default="output/AI推荐80志愿_2026_5800_女_物化技.csv")
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    res = R.recommend(
        con, rank=5800, subjects=("物理", "化学", "技术"), gender="女",
        interests=["计算机", "大数据", "人工智能", "互联网金融", "临床医学"],
        provinces=R.NEAR_PROVINCES, cities=R.FAR_CITIES)
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    with open(args.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(HEAD)
        for x in res["rows"]:
            w.writerow([
                x["no"], x["tier"], x["school"], x["school_tier"], x["major"], x["city"],
                x["rank25"] or "", x["rank24"] or "", x["rank23"] or "",
                x["pred"], x["band_lo"], x["band_hi"],
                x.get("tier_lo"), x.get("tier_hi"), x["prob_pct"],
                x["plan"] if x["plan"] is not None else "",
                round(x["tuition"]) if x["tuition"] is not None else "",
                x["family"], x["interest_rank"], x["score_total"],
                x["score_interest"], x["score_school"], x["score_prospect"],
                x.get("disc_grade") or "", x.get("first_class") or "",
                "是" if x.get("long_track") else "",
                x.get("prospect_basis") or "", x.get("forecast_src") or "",
            ])
    con.close()
    print(f"写出 {args.out}（{res['total']} 条）")
    print("档位分布：", res["summary"]["by_tier"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
