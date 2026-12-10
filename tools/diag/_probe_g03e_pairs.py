"""诊断：为「当年零单元」的未匹配组，反查真实对应的旧校记录。

思路：同一年份里，未匹配记录的「专业名 + 投档分」如果在另一所学校下
能精确命中同一个招生单元，且命中数远高于随机水平，则两校是同校更名。

只读，输出候选对供人工确认。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))


def main() -> None:
    con = sqlite3.connect(ROOT / "data" / "gaokao.db")
    con.row_factory = sqlite3.Row
    diag = json.loads((ROOT / "data" / "diag_g03e.json").read_text(encoding="utf-8"))
    mm = [x for x in diag["miss"] if x["_reason"] == "miss_major"]

    sid2name = {r["school_id"]: r["name"] for r in
                con.execute("SELECT school_id,name FROM core_school")}

    # 按 (school_id, year) 分组，只留当年零单元的
    groups: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for x in mm:
        sid, y = x["_school_id"], x["_year"]
        n = con.execute("SELECT COUNT(*) FROM core_program WHERE school_id=? AND year=?",
                        (sid, y)).fetchone()[0]
        if not n:
            groups[(sid, y)].append(x)

    print(f"零单元组 {len(groups)} 个，涉及 "
          f"{len({k[0] for k in groups})} 所院校\n")

    # 建立 (year, enroll_name) -> [(school_id, program_id, min_score)] 反查索引
    print("构建同年级专业名索引 ...")
    idx: dict[tuple[int, str], list[tuple[str, str, int | None]]] = defaultdict(list)
    for r in con.execute("""
            SELECT p.year, p.school_id, p.program_id, p.enroll_name,
                   (SELECT a.min_score FROM admit_record a
                     WHERE a.program_id=p.program_id AND a.min_score IS NOT NULL
                     LIMIT 1) sc
              FROM core_program p
             WHERE p.year IN (2023,2024,2025)"""):
        if r["enroll_name"]:
            idx[(r["year"], r["enroll_name"])].append(
                (r["school_id"], r["program_id"], r["sc"]))
    print(f"  索引 {len(idx)} 个 (年,专业名) 键\n")

    pairs: list[dict] = []
    for (sid, y), rows in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        votes: Counter = Counter()
        for x in rows:
            for cand_sid, _pid, cand_sc in idx.get((y, x["major_name"]), []):
                if cand_sid == sid:
                    continue
                # 分数一致加两票，仅同名加一票
                votes[cand_sid] += 2 if (cand_sc is not None
                                        and cand_sc == x.get("s1_min")) else 1
        if not votes:
            continue
        best, v = votes.most_common(1)[0]
        pairs.append({
            "year": y,
            "new_id": sid, "new_name": sid2name.get(sid),
            "old_id": best, "old_name": sid2name.get(best),
            "rows": len(rows), "votes": v,
            "runner_up": votes.most_common(2)[1] if len(votes) > 1 else None,
        })

    pairs.sort(key=lambda p: -p["rows"])
    print(f"发现候选更名对 {len(pairs)} 个：\n")
    print(f"{'年份':<6}{'新名（2026）':<26}{'旧名（历史）':<26}{'条数':>5}{'票数':>6}")
    print("-" * 78)
    for p in pairs:
        print(f"{p['year']:<6}{str(p['new_name'])[:24]:<26}"
              f"{str(p['old_name'])[:24]:<26}{p['rows']:>5}{p['votes']:>6}")

    # 按「新 id」聚合，看是否稳定指向同一个旧 id
    by_new: dict[str, Counter] = defaultdict(Counter)
    for p in pairs:
        by_new[p["new_id"]][p["old_id"]] += 1
    print(f"\n按新校聚合（{len(by_new)} 所），跨年一致指向同一旧校的：")
    ok = 0
    for nid, c in sorted(by_new.items(), key=lambda kv: -sum(kv[1].values())):
        if len(c) == 1:
            ok += 1
            oid = next(iter(c))
            print(f"  {sid2name.get(nid,'?')[:24]:<26} → {sid2name.get(oid,'?')[:26]:<28}"
                  f"（{sum(c.values())} 年一致）")
        else:
            print(f"  {sid2name.get(nid,'?')[:24]:<26} → 不一致："
                  f"{[(sid2name.get(k,'?'), v) for k, v in c.items()]}")
    print(f"\n一致 {ok} / {len(by_new)}")

    out = ROOT / "data" / "diag_g03e_pairs.json"
    out.write_text(json.dumps(pairs, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"候选对已写入 {out}")


if __name__ == "__main__":
    main()
