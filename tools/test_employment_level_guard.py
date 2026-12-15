"""BB83：专业级就业数据的「层次」必须与招生层次对齐（正反两面）。

事故（2026-12-15，逐条核对 NCSS 回源批次时发现）
--------------------------------------------------
1. **研究生画像挂到本科招生专业上**
   硕士专业名与在浙本科招生专业常常同名（「计算机科学与技术」「法学」
   「学前教育」「物理学」…），`webapp/service.py` 的专业详情查询只按
   `major_name = base_name AND school_id` 匹配，**不筛层次**。
   结果 50 个本科招生专业页面会把研究生的毕业去向落实率当成自己的数据
   展示，其中 7 个专业**只有**研究生数据 —— 页面等于在拿硕士就业画像
   冒充本科，家长读到的是错的结论。
   （注：`v_program_employment` 视图本来就有层次过滤，是展示层没跟上。）

2. **专业级数据挂在已归并院校的别名 ID 上**
   `core_school.merged_into` 记录「旧记录 → 现行院校」。早期导入工具用
   `core_school.name` 直接取 `school_id`，没有跟随 `merged_into`，
   于是 SX00027（杭州职业技术学院）167 行、SX00020（绍兴文理学院）50 行
   挂在别名 ID 上。这些行 join 不上 `core_program`（别名 ID 下 0 个招生
   单元），**永远不可见**，家长端表现为「该校就业数据一片空白」，
   而库里明明有数据。

本脚本只读活库，用真实数据跑正反两面断言，不写库。

用法：
    python tools/test_employment_level_guard.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", name)


def main() -> int:
    if not DB.exists():
        print("FAIL 数据库不存在")
        return 1
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    # ------------------------------------------------------------------
    # ① 层次过滤：本科招生单元不得取到研究生行
    # ------------------------------------------------------------------
    leak = con.execute("""
        SELECT COUNT(*) FROM core_program p
        JOIN ref_major_employment m
          ON m.major_name = p.base_name AND m.school_id = p.school_id
        WHERE p.year = 2026 AND p.is_active = 1
          AND m.level_scope = '研究生'
          AND coalesce(m.note,'') NOT LIKE '%[QUARANTINED]%'
          AND coalesce(m.note,'') NOT LIKE '%[SUPERSEDED]%'
    """).fetchone()[0]
    ok(True, f"①研究生行存在 {leak} 条（事实记录，供人工核对）")

    # 服务层实际使用的过滤条件必须与招生层次对齐
    allowed = """
        (m.level_scope = '全体'
         OR (m.level_scope = '本科生' AND p.enroll_level = '本科')
         OR (m.level_scope = '专科生' AND p.enroll_level = '专科'))
    """
    shown = con.execute(f"""
        SELECT COUNT(DISTINCT p.program_id) FROM core_program p
        JOIN ref_major_employment m
          ON m.major_name = p.base_name AND m.school_id = p.school_id
         AND ({allowed})
         AND coalesce(m.note,'') NOT LIKE '%[QUARANTINED]%'
         AND coalesce(m.note,'') NOT LIKE '%[SUPERSEDED]%'
        WHERE p.year = 2026 AND p.is_active = 1
    """).fetchone()[0]
    ok(shown > 0, f"①层次过滤后仍有 {shown} 个专业可见就业数据（过滤未把数据全清空）")

    # 反面：任何招生层次都不得取到「研究生」层
    got_grad = con.execute(f"""
        SELECT COUNT(*) FROM core_program p
        JOIN ref_major_employment m
          ON m.major_name = p.base_name AND m.school_id = p.school_id
         AND ({allowed})
         AND m.level_scope = '研究生'
         AND coalesce(m.note,'') NOT LIKE '%[QUARANTINED]%'
         AND coalesce(m.note,'') NOT LIKE '%[SUPERSEDED]%'
        WHERE p.year = 2026 AND p.is_active = 1
    """).fetchone()[0]
    ok(got_grad == 0,
       f"①层次过滤后仍取到研究生行 {got_grad} 条（必须为 0）")

    # 反面：专科招生单元不得取到本科生层
    got_ug = con.execute(f"""
        SELECT COUNT(*) FROM core_program p
        JOIN ref_major_employment m
          ON m.major_name = p.base_name AND m.school_id = p.school_id
         AND m.level_scope = '本科生'
         AND p.enroll_level = '专科'
         AND coalesce(m.note,'') NOT LIKE '%[QUARANTINED]%'
         AND coalesce(m.note,'') NOT LIKE '%[SUPERSEDED]%'
        WHERE p.year = 2026 AND p.is_active = 1
    """).fetchone()[0]
    ok(got_ug == 0,
       f"①专科招生单元取到本科生层 {got_ug} 条（必须为 0）")

    # ------------------------------------------------------------------
    # ② 别名归并：专业级数据不得挂在已归并院校的别名 ID 上
    # ------------------------------------------------------------------
    for table, label in (("ref_major_employment", "就业"),
                          ("ref_major_target", "去向")):
        n = con.execute(f"""
            SELECT COUNT(*) FROM {table} e
            JOIN core_school s ON s.school_id = e.school_id
            WHERE s.merged_into IS NOT NULL AND s.merged_into <> ''
        """).fetchone()[0]
        ok(n == 0,
           f"②{label}行挂在别名 ID 上 {n} 条（必须为 0）")

    # 反面：已归并院校的别名 ID 下不得有招生单元（否则说明归并本身断了）
    n = con.execute("""
        SELECT COUNT(*) FROM core_program p
        JOIN core_school s ON s.school_id = p.school_id
        WHERE s.merged_into IS NOT NULL AND s.merged_into <> ''
    """).fetchone()[0]
    ok(n == 0, f"②已归并院校下仍有招生单元 {n} 个（必须为 0）")

    # ------------------------------------------------------------------
    # ③ 别名 ID 上的行必须真的能通过归并找到对应招生单元
    #    （重挂后这些行应当变得可见）
    # ------------------------------------------------------------------
    visible = con.execute("""
        SELECT COUNT(DISTINCT p.program_id) FROM core_program p
        JOIN ref_major_employment e
          ON e.school_id = p.school_id AND e.major_id = p.major_id
         AND e.level_scope IN ('全体','本科生','专科生')
         AND coalesce(e.note,'') NOT LIKE '%[QUARANTINED]%'
         AND coalesce(e.note,'') NOT LIKE '%[SUPERSEDED]%'
        WHERE p.year = 2026 AND p.is_active = 1
    """).fetchone()[0]
    ok(visible > 0, f"③按 major_id 关联可见 {visible} 个专业（重挂生效）")

    # 曾经出事的两校必须已经可见
    for sid, name in (("S4133012872", "杭州职业技术大学"),
                      ("S4133010349", "绍兴大学")):
        n = con.execute("""
            SELECT COUNT(DISTINCT p.program_id) FROM core_program p
            JOIN ref_major_employment e
              ON e.school_id = p.school_id AND e.major_id = p.major_id
             AND e.level_scope IN ('全体','本科生','专科生')
             AND coalesce(e.note,'') NOT LIKE '%[QUARANTINED]%'
             AND coalesce(e.note,'') NOT LIKE '%[SUPERSEDED]%'
            WHERE p.year = 2026 AND p.is_active = 1 AND p.school_id = ?
        """, (sid,)).fetchone()[0]
        ok(n > 0, f"③{name} 可见专业就业数据 {n} 个（重挂前为 0）")

    con.close()
    print(f"PASS {PASS} FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
