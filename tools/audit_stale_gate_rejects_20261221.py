#!/usr/bin/env python3
"""只读巡检：gate log 记为拒收、但当前生产门禁会放行的候选（门禁漂移）。

定位与判定完全复用生产流水线 apply_gate + apply_strict_gate（内部用 _locate()：
标签/snippet 感知，优先「标签+数值」叙述句），不使用 rfind/find——后者会把
「满意度均为 100.00%」这类分项伪值误报为陈旧拒收（西安明德理工 2023 实测踩坑）。

边界：逐条过闸，不复现 apply_strict_gate 的跨候选 seen 去重（同一报告内
同指标同值只保留一条）。因此「同报告重复观测」候选仍会出现在结果中，
需结合下方 A 层同值/同键输出人工判定。

不写任何文件、不连库写操作。
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
import employment_discovered_extract as X  # noqa: E402

GATE = ROOT / "data/employment/employment_discovered_gate_log.json"
REPORTS = ROOT / "data/employment/reports"
DB = ROOT / "data/gaokao.db"


def norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


def main() -> int:
    rows = json.loads(GATE.read_text(encoding="utf-8"))
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row

    stale = []
    for r in rows:
        p = REPORTS / f"{r.get('school')}_{r.get('grad_year')}.txt"
        if not p.exists():
            continue
        flat = norm(p.read_text(encoding="utf-8", errors="ignore"))
        cand = dict(r)
        try:
            # 生产流水线：apply_gate 内部 _locate + caliber_gate，
            # apply_strict_gate 内部 _locate + strict_gate（逐条，无跨候选去重）。
            kept1, _ = X.apply_gate([cand], flat)
            kept2, _ = X.apply_strict_gate(kept1, flat)
        except Exception:
            continue
        if kept2:
            pos = X._locate(cand, flat)  # 与生产同一定位器，供上下文展示
            stale.append((r, flat, pos))

    print(f"陈旧拒收候选：{len(stale)} 条（生产定位器 + 生产两段门禁复测）\n")
    for i, (r, flat, pos) in enumerate(stale, 1):
        print(f"--- [{i}] {r['school']} {r['grad_year']} {r['metric_code']} "
              f"{r['value']} {r.get('level_scope') or '全体'} | 旧拒收：{r['gate']} ---")
        print("  值前上下文:", flat[max(0, pos - 90):pos + 30])

        # 报告级截止声明：找所有「截至/截止/统计截止」+ 年终标记
        cutoffs = re.findall(r"(?:截至|截止到|数据统计截止日期为|数据期为|统计截止)[^，。；]{0,24}", flat)
        print("  报告内截止声明(前6):", cutoffs[:6])
        print("  有年终/12月31日标记:", bool(re.search(r"12月31日|12-31|年终|年底", flat)))

        # 来源性质：URL host
        url = r.get("source_url") or ""
        host = re.sub(r"^https?://", "", url).split("/")[0]
        print("  来源 host:", host)

        # A 层同校同指标：同值 & 同届 & 同层次
        sid_row = con.execute("SELECT school_id FROM core_school WHERE name=?", (r["school"],)).fetchone()
        if sid_row:
            sid = sid_row["school_id"]
            same_val = list(con.execute(
                "SELECT grad_year,value_num,level_scope,source_type,note FROM ref_employment_metric "
                "WHERE school_id=? AND metric_code=? AND value_num=?",
                (sid, r["metric_code"], r["value"])))
            same_key = list(con.execute(
                "SELECT grad_year,value_num,level_scope,source_type,note FROM ref_employment_metric "
                "WHERE school_id=? AND metric_code=? AND grad_year=? AND level_scope=?",
                (sid, r["metric_code"], r["grad_year"], r.get("level_scope") or "全体")))
            print(f"  A层同值行: {len(same_val)}", [dict(x) for x in same_val][:1])
            print(f"  A层同键行: {len(same_key)}", [dict(x) for x in same_key][:1])
        else:
            print("  A层: 校名未匹配")
        print()
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
