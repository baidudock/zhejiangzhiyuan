"""诊断：复现投档线表 → 招生单元的未匹配记录，并归因分类。

只读，不写库。输出：
  1. 按年/按原因的统计
  2. 未匹配明细（院校名、专业名、批次、分数），落 data/diag_g03e.json
"""
from __future__ import annotations

import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

from etl import sources                                    # noqa: E402
from etl.admit_detail import (BOOKS, _load_alias_map,      # noqa: E402
                              _load_code_map, _load_school_map,
                              _match_program, _resolve_school)
from etl.normalize import normalize_school_key              # noqa: E402


def build_smap(con: sqlite3.Connection) -> dict[str, list[str]]:
    """复用生产实现，保证诊断口径与 ETL 一致。"""
    return _load_school_map(con)


def main() -> None:
    con = sqlite3.connect(ROOT / "data" / "gaokao.db")
    cmap = _load_code_map(con)
    amap = _load_alias_map(con)
    smap = build_smap(con)

    # 在库院校名（用于判断「是否只是名称异写」）
    lib_names = {r[0] for r in con.execute("SELECT name FROM core_school")}
    lib_keys = {normalize_school_key(n) for n in lib_names}

    all_miss: list[dict] = []
    stat: dict[int, Counter] = {}

    for year, rel, _url in BOOKS:
        rows, st = sources.read_admit_detail_pdf(ROOT / rel, year)
        c = Counter()
        prog_cache: dict = {}
        miss_rows: list[dict] = []
        for r in rows:
            sid, how = _resolve_school(r, cmap, smap, amap, con, year)
            if sid is None:
                c["miss_school"] += 1
                miss_rows.append({**r, "_reason": "miss_school", "_year": year})
                continue
            cands = _match_program(con, year, sid, r["major_name"], prog_cache)
            if not cands:
                c["miss_major"] += 1
                miss_rows.append({**r, "_reason": "miss_major",
                                  "_school_id": sid, "_year": year})
                continue
            c["matched"] += 1
        stat[year] = c
        all_miss += miss_rows
        print(f"\n=== {year}  解析 {st}  匹配 {c['matched']} / "
              f"缺院校 {c['miss_school']} / 缺专业 {c['miss_major']}")

    print("\n" + "=" * 70)
    print("汇总")
    tot_s = sum(c["miss_school"] for c in stat.values())
    tot_m = sum(c["miss_major"] for c in stat.values())
    tot_ok = sum(c["matched"] for c in stat.values())
    print(f"  匹配 {tot_ok}  缺院校 {tot_s}  缺专业 {tot_m}  未匹配合计 {tot_s + tot_m}")
    for y in sorted(stat):
        c = stat[y]
        n = c["matched"] + c["miss_school"] + c["miss_major"]
        print(f"  {y}: 未匹配 {c['miss_school'] + c['miss_major']:>4} / {n:>6} "
              f"= {100 * (c['miss_school'] + c['miss_major']) / n:.2f}%")

    # ---- 缺院校归因 ----
    ms = [x for x in all_miss if x["_reason"] == "miss_school"]
    print(f"\n缺院校 {len(ms)} 条，涉及 {len({x['school_name'] for x in ms})} 个校名")
    print("  Top 20 校名：")
    for nm, k in Counter(x["school_name"] for x in ms).most_common(20):
        near = "库内有同名键" if normalize_school_key(nm) in lib_keys else "库内无此键"
        print(f"    {k:>4}  {nm[:34]:<36} {near}")

    # ---- 缺专业归因 ----
    mm = [x for x in all_miss if x["_reason"] == "miss_major"]
    print(f"\n缺专业 {len(mm)} 条，涉及 {len({(x['_school_id'], x['major_name']) for x in mm})} 组")
    print("  Top 20 专业名：")
    for nm, k in Counter(x["major_name"] for x in mm).most_common(20):
        print(f"    {k:>4}  {nm[:50]}")
    print("  Top 15 院校（缺专业数）：")
    sid2name = {r[0]: r[1] for r in con.execute("SELECT school_id, name FROM core_school")}
    for sid, k in Counter(x["_school_id"] for x in mm).most_common(15):
        print(f"    {k:>4}  {sid2name.get(sid, sid)}")

    out = ROOT / "data" / "diag_g03e.json"
    out.write_text(json.dumps({
        "summary": {str(y): dict(c) for y, c in stat.items()},
        "miss": all_miss,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n明细已写入 {out}")


if __name__ == "__main__":
    main()
