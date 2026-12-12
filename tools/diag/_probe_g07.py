"""G-07 诊断：把 2021–2024 官方二段 xls 与库内 legacy_db 二段记录逐条比对。

只读，不写业务库。输出 data/diag_g07.json。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from etl.sources import read_zj_tdx_xls  # noqa: E402
from etl.normalize import normalize_school_key, to_halfwidth  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
OUT = ROOT / "data" / "diag_g07.json"
YEARS = [2021, 2022, 2023, 2024]
SOURCES = {
    2021: "https://www.zjzs.net/art/2021/7/30/art_45_7190.html",
    2022: "https://www.zjzs.net/art/2022/7/28/art_155_7372.html",
    2023: "https://www.zjzs.net/art/2023/7/28/art_45_2335.html",
    2024: "https://www.zjzs.net/art/2024/7/30/art_45_10143.html",
}


def main() -> None:
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    merged = {a: b for a, b in con.execute(
        "SELECT school_id,merged_into FROM core_school"
        " WHERE merged_into IS NOT NULL AND merged_into<>''")}

    name_map = defaultdict(list)
    for sid, name in con.execute("SELECT school_id,name FROM core_school"):
        if sid in merged:
            continue
        name_map[normalize_school_key(name)].append(sid)
    alias_map = defaultdict(list)
    for alias, sid in con.execute(
            "SELECT alias,school_id FROM core_school_alias WHERE alias IS NOT NULL"):
        target = merged.get(sid, sid)
        alias_map[normalize_school_key(alias)].append(target)

    summary = []
    for y in YEARS:
        rows = read_zj_tdx_xls(ROOT / "data" / "raw" / "plan" / f"zj{y}_d2.xls")
        ok = diff = miss = ambig = 0
        examples = []
        for r in rows:
            key = normalize_school_key(r["school_name"])
            sids = list(dict.fromkeys(name_map.get(key, []) + alias_map.get(key, [])))
            if not sids:
                miss += 1
                if len(examples) < 5:
                    examples.append(["school_miss", r["school_name"], r["major_name"]])
                continue
            ph = ",".join("?" * len(sids))
            pids = [x[0] for x in con.execute(
                f"SELECT program_id FROM core_program WHERE year=? AND school_id IN ({ph})",
                (y, *sids))]
            norm = to_halfwidth(r["major_name"]).replace(" ", "")
            exact = []
            for pid in pids:
                nm = con.execute(
                    "SELECT enroll_name FROM core_program WHERE program_id=?", (pid,)
                ).fetchone()[0]
                if to_halfwidth(nm or "").replace(" ", "") == norm:
                    exact.append(pid)
            if not exact:
                miss += 1
                continue
            recs = [x[0] for x in con.execute(
                "SELECT min_score FROM admit_record WHERE year=? AND batch='二段'"
                " AND program_id IN (%s)" % ",".join("?" * len(exact)),
                (y, *exact))]
            if not recs:
                miss += 1
                continue
            hits = []
            for pid in exact:
                rec = con.execute(
                    "SELECT min_score,min_rank FROM admit_record"
                    " WHERE year=? AND batch='二段' AND program_id=?", (y, pid)
                ).fetchone()
                if rec and rec[0] == r["score"] and rec[1] == r["rank"]:
                    hits.append(pid)
            if hits:
                ok += 1
            else:
                diff += 1
                if len(examples) < 5:
                    rec = con.execute(
                        "SELECT min_score,min_rank FROM admit_record"
                        " WHERE year=? AND batch='二段' AND program_id=?", (y, exact[0])
                    ).fetchone()
                    examples.append([
                        "score_diff", r["school_name"], r["major_name"],
                        r["score"], r["rank"], rec[0] if rec else None,
                        rec[1] if rec else None,
                    ])
        total = len(rows)
        summary.append({
            "year": y, "source": SOURCES[y], "xls_rows": total,
            "exact_match": ok, "score_diff": diff, "unmatched": miss,
            "exact_rate_of_matched": round(ok / max(ok + diff, 1) * 100, 3),
            "examples": examples,
        })
        print(y, "xls", total, "exact", ok, "diff", diff, "miss", miss,
              "rate", summary[-1]["exact_rate_of_matched"])
    OUT.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    print("saved", OUT)
    con.close()


if __name__ == "__main__":
    main()
