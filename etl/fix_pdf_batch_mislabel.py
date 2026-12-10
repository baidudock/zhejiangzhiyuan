"""G-03d 收口：清理 `official_pdf` 里被错标成「一段」的二段投档线。

问题
----
`etl/admit_detail.py` 从「投档线册」PDF 读数据。该册对**同一专业**只印一行，
一段最低分/位次与二段最低分/位次并排给出。写入逻辑把
`min_score/min_rank` 写进 `batch='一段'`，把 `min_score_s2/min_rank_s2`
追加到 `batch='二段'`。

但实测 **2023–2025 的 `official_pdf` 「一段」记录 100% 是二段数据**：

| 年份 | official_pdf 一段 | 与二段 xls 同值 | 占位（二段线） | 出现在真一段 xls |
|---|---|---|---|---|
| 2023 | 3,957 | 3,894 | 63 | **0** |
| 2024 | 4,950 | 4,759 | 191 | **0** |
| 2025 | 5,609 | 5,082 | 527 | **0** |

零例外：**每一条**都能在 `official_xls_YYYY` 的二段记录里找到同值对应，
而**没有任何一条**出现在当年的官方一段 xls 里。判据不是「像不像」，
而是「能不能在真一段表里找到」—— 0/14,516。

危害
----
1. `v_program_line` 行放大：141,462 vs `core_program` 128,727，
   多出的 12,735 行就是这批重复记录。任何不按 batch 过滤的消费方都会双计。
2. **一段预测基准线错**：`forecast_import.load_lineage_points(batch='一段')`
   会把这些二段线当成一段历史点，而难度漂移的基准线按批次取
   （`BATCH_LINE = {'一段': '一段线', '二段': '二段线'}`）。
   2025 一段线 490、二段线 268 —— 用二段线对一段线做漂移，系统偏差极大。
3. 语义失真：一个**一段没投档**、只在二段征集的program，
   被标成「一段有投档线」，家长看到的历年趋势是假的。

为什么可以安全删除（而不是改标签）
--------------------------------
分类是**闭合**的：14,516 条里
  · 13,735 条与二段记录**完全同值**（分数 + 位次都一样）→ 纯重复
  · 781 条是占位记录（`min_rank IS NULL`、`min_score` = 当年二段线）
    且**全部**已有二段对应记录
  · 0 条「占位且无二段」
  · 0 条「其它」

也就是说删除不会丢失任何信息 —— 二段记录已经承载了同样的数据。
（改标签会与既有二段记录撞 `(year, program_id, batch)`，且没有额外收益。）

用法：
    python etl/fix_pdf_batch_mislabel.py            # 试跑，只统计
    python etl/fix_pdf_batch_mislabel.py --apply    # 真删
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

# 只处理这三个年份 —— 2021/2022 没有 official_pdf 记录，
# 2026 的 official_pdf 只有 提前批（另一套逻辑，别动）。
YEARS = (2023, 2024, 2025)

# 候选：official_pdf 且 batch='一段'
_CAND = """
    SELECT r.record_id, r.year, r.program_id, r.min_score, r.min_rank
      FROM admit_record r
     WHERE r.source = 'official_pdf'
       AND r.batch  = '一段'
       AND r.year IN ({years})
"""


def classify(con: sqlite3.Connection) -> dict[str, list]:
    """把候选记录分成四类，返回各类 record_id 列表。"""
    years = ",".join(str(y) for y in YEARS)
    out: dict[str, list] = {"dup": [], "ph_with2": [], "ph_no2": [], "other": []}
    for rid, y, pid, ms, mr in con.execute(_CAND.format(years=years)):
        seg2 = con.execute(
            "SELECT min_score, min_rank FROM admit_record "
            "WHERE program_id=? AND year=? AND batch='二段'", (pid, y)).fetchall()
        if mr is None:
            (out["ph_with2"] if seg2 else out["ph_no2"]).append((rid, y, pid, ms, mr))
        elif any(s == ms and r == mr for s, r in seg2):
            out["dup"].append((rid, y, pid, ms, mr))
        else:
            out["other"].append((rid, y, pid, ms, mr))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    cls = classify(con)

    print("official_pdf / batch='一段' 分类：")
    for k, label in (("dup", "与二段完全同值（纯重复）"),
                     ("ph_with2", "占位且有二段记录"),
                     ("ph_no2", "占位且**无**二段记录（不能删）"),
                     ("other", "其它（不能删）")):
        print(f"  {label:<28} {len(cls[k]):>6}")

    removable = cls["dup"] + cls["ph_with2"]
    print(f"\n可安全删除：{len(removable)} 条")
    if cls["ph_no2"] or cls["other"]:
        print("!! 存在不可删的记录，脚本拒绝执行 —— 分类假设被打破，先人工核查")
        return 1

    before = con.execute("SELECT COUNT(*) FROM admit_record").fetchone()[0]
    print(f"admit_record 删除前 {before}")

    if not args.apply:
        print("（试跑，未写库；加 --apply 生效）")
        return 0

    ids = [r[0] for r in removable]
    con.executemany("DELETE FROM admit_record WHERE record_id=?", [(i,) for i in ids])
    con.commit()
    after = con.execute("SELECT COUNT(*) FROM admit_record").fetchone()[0]
    print(f"admit_record 删除后 {after}（-{before - after}）")

    print("\n按年剩余 official_pdf 一段 记录：")
    for y in YEARS:
        n = con.execute(
            "SELECT COUNT(*) FROM admit_record WHERE year=? AND source='official_pdf'"
            " AND batch='一段'", (y,)).fetchone()[0]
        print(f"  {y}: {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
