"""诊断：把候选更名对按「年份不重叠且旧校早于新校」过滤成确认清单。

判据（数据驱动，不靠人工记忆校名）：
  1. 旧校与新年份集合**完全不相交**
  2. 旧校最晚年份 < 新校最早年份（更名只会往后）
  3. 两校当年都有招生单元

反例说明为什么必须有这两条：
  · 广州航海学院[2022,2023,2025,2026] vs 天津海运职业学院[2021..2026] 年份重叠 → 两所不同学校
  · 淮安大学[2026] vs 长春大学[2021..2026] 年份重叠 → 误配
  · 外交学院[] 无任何单元 → 提前批院校，不属于普通类更名

只读，输出 data/school_renames.json。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))


def main() -> None:
    con = sqlite3.connect(ROOT / "data" / "gaokao.db")
    con.row_factory = sqlite3.Row
    pairs = json.loads((ROOT / "data" / "diag_g03e_pairs.json").read_text(encoding="utf-8"))
    sid2name = {r["school_id"]: r["name"] for r in
                con.execute("SELECT school_id,name FROM core_school")}

    years: dict[str, list[int]] = {}
    counts: dict[str, int] = {}

    def info(sid: str) -> tuple[list[int], int]:
        if sid not in years:
            years[sid] = [r[0] for r in con.execute(
                "SELECT DISTINCT year FROM core_program WHERE school_id=? ORDER BY year", (sid,))]
            counts[sid] = con.execute(
                "SELECT COUNT(*) FROM core_program WHERE school_id=?", (sid,)).fetchone()[0]
        return years[sid], counts[sid]

    agg: dict[tuple[str, str], set[int]] = defaultdict(set)
    for p in pairs:
        agg[(p["new_id"], p["old_id"])].add(p["year"])

    accepted: list[dict] = []
    rejected: list[dict] = []
    for (nid, oid), miss_years in sorted(agg.items()):
        ny, nc = info(nid)
        oy, oc = info(oid)
        rec = {
            "old_id": oid, "old_name": sid2name.get(oid),
            "new_id": nid, "new_name": sid2name.get(nid),
            "old_years": oy, "new_years": ny,
            "old_programs": oc, "new_programs": nc,
            "miss_years": sorted(miss_years),
        }
        if not ny or not oy:
            rec["reject"] = "有一方无招生单元"
            rejected.append(rec)
            continue
        if set(ny) & set(oy):
            rec["reject"] = f"年份重叠 {sorted(set(ny) & set(oy))}"
            rejected.append(rec)
            continue
        if max(oy) >= min(ny):
            rec["reject"] = f"旧校不早于新校（旧max {max(oy)} / 新min {min(ny)}）"
            rejected.append(rec)
            continue
        rec["confidence"] = "high"
        accepted.append(rec)

    # 去重：同一 old_id 只能对应一个 new_id，反之亦然
    by_old: dict[str, list[dict]] = defaultdict(list)
    by_new: dict[str, list[dict]] = defaultdict(list)
    for a in accepted:
        by_old[a["old_id"]].append(a)
        by_new[a["new_id"]].append(a)
    final: list[dict] = []
    for a in accepted:
        if len(by_old[a["old_id"]]) > 1:
            a["reject"] = "同一旧校指向多个新校"
            rejected.append(a)
            continue
        if len(by_new[a["new_id"]]) > 1:
            a["reject"] = "同一新校来自多个旧校"
            rejected.append(a)
            continue
        final.append(a)

    print(f"确认更名对 {len(final)} 个（涉及 "
          f"{sum(a['old_programs'] for a in final)} 个历史招生单元）\n")
    print(f"{'旧名（历史）':<26}{'新名（现行）':<26}{'旧年份':<14}{'新年份':<14}{'单元':>6}")
    print("-" * 92)
    for a in sorted(final, key=lambda x: -x["old_programs"]):
        print(f"{str(a['old_name'])[:24]:<26}{str(a['new_name'])[:24]:<26}"
              f"{str(a['old_years'])[:12]:<14}{str(a['new_years'])[:12]:<14}"
              f"{a['old_programs']:>6}")

    print(f"\n被拒 {len(rejected)} 个：")
    for r in rejected:
        print(f"  {str(r['old_name'])[:22]:<24} → {str(r['new_name'])[:22]:<24} {r['reject']}")

    out = ROOT / "data" / "school_renames.json"
    out.write_text(json.dumps({
        "note": "更名/转设院校映射：old_id 的历史招生单元应归并到 new_id。"
                "判据为年份集合不相交且旧校早于新校，见 tools/diag/_probe_g03e_accept.py。",
        "accepted": final,
        "rejected": rejected,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n已写入 {out}")


if __name__ == "__main__":
    main()
