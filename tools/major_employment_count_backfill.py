"""把抽取候选里的人数列（grad_count / employed_count）回填到既有专业级就业行。

背景：`ref_major_employment` 的 grad_count / employed_count 只在导入时从
候选 JSON 带入。若抽取器后来修了表头词表（例如补上「已就业人数」），
重跑抽取只会更新候选文件，既有库行仍是 NULL。整表重灌会 INSERT OR REPLACE
冲掉 note（[OFFICIAL_RECOVERED] 等）和 id，因此这里只做**列级回填**：

  - 只动 grad_count / employed_count 为 NULL 的存活行；
  - 键与唯一索引同口径：(school_id, major_name, metric_code,
    level_scope, grad_year, value_num, source_url)；
  - 只回填候选里同时有 grad_count 与 employed_count 的行；
  - 不删行、不改值、不动 note / id / source_line。

用法：
    python tools/major_employment_count_backfill.py            # 试跑
    python tools/major_employment_count_backfill.py --apply    # 写库
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
CAND = ROOT / "data" / "major_employment_candidates.json"


def canon_school_map(con) -> tuple[dict[str, str], dict[str, str]]:
    """返回 (name -> canonical_id, id -> canonical_id)。"""
    rows = con.execute(
        "SELECT school_id, name, merged_into FROM core_school").fetchall()
    parent = {r["school_id"]: (r["merged_into"] or None) for r in rows}

    def canon(sid: str) -> str:
        seen = set()
        while sid in parent and parent[sid] and sid not in seen:
            seen.add(sid)
            sid = parent[sid]
        return sid

    id_canon = {r["school_id"]: canon(r["school_id"]) for r in rows}
    name_canon = {r["name"]: id_canon[r["school_id"]] for r in rows}
    return name_canon, id_canon


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--candidates", default=str(CAND))
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    name_canon, id_canon = canon_school_map(con)

    cands = json.loads(Path(args.candidates).read_text(encoding="utf-8"))
    lookup: dict[tuple, tuple[int, int]] = {}
    for r in cands:
        gc, ec = r.get("grad_count"), r.get("employed_count")
        if gc is None or ec is None:
            continue
        sid = name_canon.get(r.get("school") or "")
        if not sid:
            continue
        key = (sid, r.get("major"), r.get("metric"),
               r.get("level_scope") or "全体", r.get("grad_year"),
               r.get("value"), r.get("source_url"))
        lookup[key] = (int(gc), int(ec))

    rows = con.execute(
        """SELECT id, school_id, major_name, metric_code, level_scope,
                  grad_year, value_num, source_url, grad_count, employed_count
             FROM ref_major_employment
            WHERE grad_count IS NULL OR employed_count IS NULL
              AND coalesce(note,'') NOT LIKE '%[QUARANTINED]%'
              AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'"""
    ).fetchall()

    hits: list[tuple[int, int, int]] = []
    for r in rows:
        sid = id_canon.get(r["school_id"], r["school_id"])
        key = (sid, r["major_name"], r["metric_code"], r["level_scope"],
               r["grad_year"], r["value_num"], r["source_url"])
        got = lookup.get(key)
        if not got:
            continue
        gc, ec = got
        if r["grad_count"] is not None and r["grad_count"] != gc:
            continue
        if r["employed_count"] is not None and r["employed_count"] != ec:
            continue
        hits.append((r["id"], gc, ec))

    print(f"候选可回填键 {len(lookup)}；待查行 {len(rows)}；命中 {len(hits)}")
    for rid, gc, ec in hits[:20]:
        print(f"  id={rid} grad_count={gc} employed_count={ec}")

    if args.apply and hits:
        con.executemany(
            "UPDATE ref_major_employment SET grad_count=?, employed_count=? "
            "WHERE id=? AND grad_count IS NULL AND employed_count IS NULL",
            [(gc, ec, rid) for rid, gc, ec in hits])
        con.commit()
        print("已写入", len(hits), "行")

    # 读回
    ids = [h[0] for h in hits]
    if ids:
        q = ",".join("?" * len(ids))
        back = con.execute(
            f"SELECT grad_count, employed_count FROM ref_major_employment "
            f"WHERE id IN ({q})", ids).fetchall()
        filled = sum(1 for r in back if r[0] is not None and r[1] is not None)
        print("读回已带人数列：", filled, "/", len(ids))
        print("人数列覆盖分布：", dict(Counter(
            "both" if (r[0] is not None and r[1] is not None) else "none"
            for r in back)))
    con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
