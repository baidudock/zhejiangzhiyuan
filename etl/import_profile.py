"""G-08~G-10 第一批：把本地权威/reference 数据导入画像域。

数据源 universities.db：
  - discipline_evaluations  教育部第四轮学科评估（5,160 条，461 校，95 学科）
  - school_tiers            985 / 一流学科排名与分数（134 条）

落库：
  - ref_discipline_eval     学科评估明细（学校名匹配到 core_school）
  - ref_school_metric       A/B 类学科数、最强等级、档次排名
  - ref_major_metric        学科等级 → 专业（仅名称精确匹配的 45 个学科，保守）

用法：
    python etl/import_profile.py --apply
    python etl/import_profile.py             # 干跑，只报告匹配率
"""
from __future__ import annotations

import argparse
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parents[1]
GDB = ROOT / "data" / "gaokao.db"
# 2026-12-28 归档：旧原型库移出项目主目录，保留项目外回退路径以免历史导入脚本断链
UDB = ROOT / "universities.db"
if not UDB.exists():
    UDB = ROOT.parent / "zhejiangzhiyuan_archive" / "legacy_assets" / "2026-12-28" / "universities.db"

sys.path.insert(0, str(ROOT / "etl"))
from charter_extract import build_matcher  # noqa: E402  复用校名匹配（括号不可删）

A_GRADES = {"A+", "A", "A-"}
B_GRADES = {"B+", "B", "B-"}
GRADE_RANK = {"A+": 0, "A": 1, "A-": 2, "B+": 3, "B": 4, "B-": 5,
              "C+": 6, "C": 7, "C-": 8}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    g = sqlite3.connect(GDB)
    u = sqlite3.connect(UDB)
    matcher = build_matcher(g)

    # ---------- 1. 学科评估明细 ----------
    evals = list(u.execute(
        "SELECT discipline_code,discipline_name,rating,school_code,school_name "
        "FROM discipline_evaluations"))
    matched = unmatched = 0
    rows = []
    for code, dname, rating, scode, sname in evals:
        sid, _ = matcher(sname)
        if sid:
            matched += 1
        else:
            unmatched += 1
        rows.append((4, code, dname, sid, sname, rating,
                     "教育部第四轮学科评估（universities.db）", 0.95 if sid else 0.6))
    print(f"学科评估 {len(evals):,} 条：匹配 {matched:,}，未匹配 {unmatched:,}")

    # ---------- 2. 院校指标 ----------
    by_school: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        if row[3]:
            by_school[row[3]].append(row[5])

    metrics = []
    for sid, grades in by_school.items():
        a_cnt = sum(1 for x in grades if x in A_GRADES)
        b_cnt = sum(1 for x in grades if x in B_GRADES)
        best = min(grades, key=lambda x: GRADE_RANK.get(x, 99))
        metrics.extend([
            # year 必须给具体值：SQLite UNIQUE 对 NULL 不生效，留 NULL 会让重跑翻倍
            (sid, "discipline_a_cnt", "A类学科数", a_cnt, None, "个", 2016,
             "教育部第四轮学科评估", 0.95),
            (sid, "discipline_b_cnt", "B类学科数", b_cnt, None, "个", 2016,
             "教育部第四轮学科评估", 0.95),
            (sid, "discipline_top", "最强学科等级", None, best, None, 2016,
             "教育部第四轮学科评估", 0.95),
        ])

    for rank, name, province, score, tier in u.execute(
            "SELECT rank,school_name,province,score,tier FROM school_tiers"):
        sid, _ = matcher(name)
        if not sid:
            continue
        metrics.extend([
            (sid, "tier", "办学档次", None, tier, None, 2026, "school_tiers", 0.8),
            (sid, "tier_rank", "综合排名", rank, None, "名", 2026, "school_tiers", 0.7),
            (sid, "tier_score", "综合得分", score, None, "分", 2026, "school_tiers", 0.7),
        ])
    print(f"院校指标 {len(metrics):,} 条，覆盖 {len({m[0] for m in metrics}):,} 所")

    # ---------- 3. 专业指标（保守映射） ----------
    major_ids = {name: mid for name, mid in g.execute("SELECT name,major_id FROM core_major")}
    pmetrics = []
    for code, dname, rating, scode, sname in evals:
        mid = major_ids.get(dname)
        sid, _ = matcher(sname)
        if mid and sid:
            pmetrics.append((mid, sid, "discipline_grade", "学科评估等级",
                             None, rating, None, 2016,
                             "教育部第四轮学科评估", 0.9))
    print(f"专业画像 {len(pmetrics):,} 条（学科名与专业名精确匹配）")

    if not args.apply:
        print("DRY-RUN，未写库")
        g.close(); u.close()
        return

    g.execute("DELETE FROM ref_discipline_eval WHERE eval_round=4")
    g.executemany(
        "INSERT OR REPLACE INTO ref_discipline_eval "
        "(eval_round,discipline_code,discipline_name,school_id,school_name_raw,grade,source,confidence) "
        "VALUES (?,?,?,?,?,?,?,?)", rows)

    g.executemany(
        "INSERT OR REPLACE INTO ref_school_metric "
        "(school_id,metric_key,metric_name,value_num,value_text,unit,year,source,confidence) "
        "VALUES (?,?,?,?,?,?,?,?,?)", metrics)

    g.execute("DELETE FROM ref_major_metric WHERE metric_key='discipline_grade'")
    g.executemany(
        "INSERT INTO ref_major_metric "
        "(major_id,school_id,metric_key,metric_name,value_num,value_text,unit,year,source,confidence) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)", pmetrics)
    g.commit()

    # 视图定义统一放 schema.sql，脚本不自带 SQL 副本
    from schema_guard import assert_scoped, segment

    seg = segment("PROFILE")
    assert_scoped(seg, {"v_school_profile"})
    g.executescript(seg)
    g.commit()
    print("APPLY done")
    g.close(); u.close()


if __name__ == "__main__":
    main()
