#!/usr/bin/env python3
"""第五轮学科评估「高校自公布」导入器（试点）。

铁律（与 data/registry/discipline_eval_r5_sources.json 的 policy 一致）：
  - 只写 ref_discipline_eval 的 eval_round=5 行，source='高校自公布'；
    不触碰 eval_round=4 的教育部权威底稿，不改任何引擎/档位字段。
  - 只收台账 verified_rows（已核验校方原文「学科名+九档等级」）；
    rejected/pending_verify 不入库。
  - 学科名归一到第四轮标准名（库内 round4 name 集合 + 别名表），
    discipline_code 复用 round4 码表；无法归一的行拒收。
  - 删旧插新按校进行：DELETE eval_round=5 AND school_name_raw=? 再插入，
    幂等可重跑；写前备份台账 sha 与 DB 快照由调用方负责。

用法：
  python etl/discipline_eval_r5_import.py            # 干跑
  python etl/discipline_eval_r5_import.py --apply
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
REG = ROOT / "data" / "registry" / "discipline_eval_r5_sources.json"
SOURCE = "高校自公布"
GRADES = {"A+", "A", "A-", "B+", "B", "B-", "C+", "C", "C-"}
# 官方表述 -> 第四轮标准名
ALIAS = {
    "风景园林": "风景园林学",
    "测绘科学与技术": "测绘科学与技术",
}


def registry_sha() -> str:
    return hashlib.sha256(REG.read_bytes()).hexdigest()[:16]


def load_round4_map(con: sqlite3.Connection) -> dict[str, str]:
    m = {}
    for code, name in con.execute(
            "SELECT discipline_code,discipline_name FROM ref_discipline_eval WHERE eval_round=4"):
        m.setdefault(name, code)
    return m


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    reg = json.loads(REG.read_text(encoding="utf-8"))
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    r4 = load_round4_map(con)
    schools = {r["name"]: r["school_id"] for r in con.execute("SELECT school_id,name FROM core_school")}

    rows, problems = [], []
    for i, e in enumerate(reg["verified_rows"]):
        name = e["discipline_name"]
        std = ALIAS.get(name, name)
        if std not in r4:
            problems.append(f"[{i}] 学科名无法归一: {e['school']}/{name}")
            continue
        if e["grade"] not in GRADES:
            problems.append(f"[{i}] 非九档等级: {e['school']}/{name}/{e['grade']}")
            continue
        sid = schools.get(e["school"])
        if not sid:
            problems.append(f"[{i}] 校名未匹配: {e['school']}")
            continue
        rows.append((5, r4[std], std, sid, e["school"], e["grade"], SOURCE,
                     e.get("confidence", 0.6), e.get("source_url", ""), e.get("quote", "")[:180]))

    print(f"台账 sha={registry_sha()}  verified={len(reg['verified_rows'])} "
          f"→ 可入库 {len(rows)} 行；问题 {len(problems)}")
    for p in problems:
        print("  !", p)
    for r in rows:
        print(f"   {r[4]}  {r[2]}({r[1]})  {r[5]}  conf={r[7]}  {r[8][:60]}")

    if not args.apply:
        print("[干跑] 未写入。确认后加 --apply。")
        return 0
    if problems:
        print("存在未解决问题，拒绝写库。")
        return 1

    cur = con.cursor()
    touched = sorted({r[4] for r in rows})
    for s in touched:
        cur.execute("DELETE FROM ref_discipline_eval WHERE eval_round=5 AND school_name_raw=?", (s,))
    cur.executemany(
        "INSERT OR REPLACE INTO ref_discipline_eval "
        "(eval_round,discipline_code,discipline_name,school_id,school_name_raw,grade,source,confidence) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [r[:8] for r in rows])
    con.commit()

    n = con.execute("SELECT COUNT(*) FROM ref_discipline_eval WHERE eval_round=5").fetchone()[0]
    print(f"已写入 {len(rows)} 行（{len(touched)} 校）；eval_round=5 现共 {n} 行")
    keep = reg["verified_rows"]
    reg["applied"] = {"at": "2027-01-02", "rows": len(rows), "registry_sha": registry_sha(),
                      "schools": touched}
    REG.write_text(json.dumps(reg, ensure_ascii=False, indent=1), encoding="utf-8")
    print("台账已标记 applied。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
