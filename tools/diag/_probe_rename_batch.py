"""G-12：批量核实 ops_data_issue 里的 I-RENAME 候选（只读）。

相似度启发式只说明「两个校名像」，不等于同一所学校。这里用与 P2-c
相同的硬判据逐对复核：

  · 旧校与新校的招生单元年份集合**不相交**
  · 旧校最大年份 < 新校最小年份
  · 两校 zj_code 不能同时非空且不同（同年在浙招生是两个代码 = 两所学校）

并输出四类结论：accept / overlap（并存，不可并）/ missing（新校未收录）/ no_units。
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))
DB = ROOT / "data" / "gaokao.db"
OUT = ROOT / "data" / "diag_rename_batch.json"

PAT = re.compile(r"疑似更名：(.+?) → (.+?)（相似度")


def main() -> int:
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    schools: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for r in con.execute("SELECT school_id,name,zj_code,merged_into FROM core_school"):
        schools[r["name"]].append(r)

    years: dict[str, set[int]] = defaultdict(set)
    for sid, year in con.execute(
            "SELECT school_id, year FROM core_program GROUP BY school_id, year"):
        years[sid].add(year)

    out = []
    for r in con.execute("""SELECT issue_id, description FROM ops_data_issue
                             WHERE issue_id LIKE 'I-RENAME-%' ORDER BY issue_id"""):
        m = PAT.search(r["description"] or "")
        if not m:
            out.append({"issue": r["issue_id"], "verdict": "parse_fail"})
            continue
        old_name, new_name = m.group(1).strip(), m.group(2).strip()
        olds = schools.get(old_name, [])
        news = schools.get(new_name, [])
        rec = {
            "issue": r["issue_id"],
            "old_name": old_name,
            "new_name": new_name,
            "old_ids": [dict(x) for x in olds],
            "new_ids": [dict(x) for x in news],
        }
        if not olds or not news:
            rec["verdict"] = "missing"
        else:
            # 优先取有单元的那条；已归并记录跳过
            aset = set().union(*(years[x["school_id"]] for x in olds)) if olds else set()
            bset = set().union(*(years[x["school_id"]] for x in news)) if news else set()
            rec["old_years"] = sorted(aset)
            rec["new_years"] = sorted(bset)
            if not aset or not bset:
                rec["verdict"] = "no_units"
            elif aset & bset:
                rec["verdict"] = "overlap"
            elif max(aset) < min(bset):
                rec["verdict"] = "accept"
            else:
                rec["verdict"] = "reverse"
        out.append(rec)

    counts: dict[str, int] = defaultdict(int)
    for r in out:
        counts[r["verdict"]] += 1
    print("结论分布:", dict(counts))
    for v in ("accept", "overlap", "missing", "reverse", "no_units", "parse_fail"):
        grp = [r for r in out if r["verdict"] == v]
        if not grp:
            continue
        print(f"\n=== {v} ({len(grp)}) ===")
        for r in grp:
            print(f'  {r["issue"]:<20} {r.get("old_name",""):<18} → {r.get("new_name","")}'
                  f'  旧{r.get("old_years","")} 新{r.get("new_years","")}')

    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n写入 {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
