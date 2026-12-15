"""体检判定缓存的重建与清理（G-23 输出层修复）。

问题（2026-12-07 自检发现）：
  `cached_physical_gate` 按 profile_id 分区，但历史上积累了大量**测试残留**：
    · 16 个 profile_id，其中 902,339 / 1,029,294 行是 TEST-500 / STAT-* / T500 /
      T900 / DEMO-色弱 / demo-* 这类一次性测试分区
    · `DEFAULT` 分区只剩 1 行，而且是 **block** —— 一条 2023 年的脏数据
      写在了「无体检异常考生」的共享分区里

  DEFAULT 是**所有无体检条件考生共用**的分区，结论本应全是 pass。
  那一行 block 会给完全正常的考生造出假阳性，且因为它只覆盖 1 个
  program_id，绝大多数情况根本不会命中 —— 失效姿势极其隐蔽。

本脚本做三件事：
  1. 清理：删掉所有**非指纹形态**的 profile_id 分区（测试残留）
  2. 补齐：DEFAULT 分区必须覆盖全部招生单元且全为 pass
  3. 重建：为库里真实存在的画像指纹重算判定

指纹口径见 etl/physical_fingerprint.py —— 与引擎侧共用同一实现。

用法：
    python etl/physical_cache_build.py --dry-run     # 只看会改什么
    python etl/physical_cache_build.py --apply       # 真正写入
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools"))

from physical_fingerprint import physical_profile_id  # noqa: E402


def is_fingerprint(pid: str) -> bool:
    """指纹形态：DEFAULT 或 PHYS-<cond>=<val>[_<cond>=<val>...]"""
    return pid == "DEFAULT" or pid.startswith("PHYS-")


def main() -> int:
    ap = argparse.ArgumentParser(description="体检判定缓存重建与清理")
    ap.add_argument("--apply", action="store_true", help="真正写入（默认只报告）")
    ap.add_argument("--dry-run", action="store_true", help="只报告（与默认行为相同）")
    ap.add_argument(
        "--force", action="store_true",
        help="★ 规则/判定器变了之后必须加：先删掉该指纹分区旧缓存再重建。"
             "默认看到分区 >1000 行就跳过 —— 那条判据原本是防止重复跑，"
             "但它会让 school_physical_rule 的改动**永远不生效**（缓存还是旧结论）。")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    total = con.execute("SELECT COUNT(*) FROM cached_physical_gate").fetchone()[0]
    print(f"缓存总行数：{total:,}")

    # --- 1. 清理测试残留 ---
    junk = con.execute(
        """SELECT profile_id, COUNT(*) n FROM cached_physical_gate
           WHERE profile_id <> 'DEFAULT' AND profile_id NOT LIKE 'PHYS-%'
           GROUP BY profile_id ORDER BY n DESC""").fetchall()
    junk_rows = sum(r["n"] for r in junk)
    print(f"\n[清理] 非指纹分区 {len(junk)} 个 / {junk_rows:,} 行：")
    for r in junk:
        print(f"    {r['profile_id']:24} {r['n']:>8,}")

    # --- 2. 找出库里真实需要的指纹 ---
    need: dict[str, dict] = {}
    for r in con.execute("SELECT profile_id, conditions FROM vol_candidate_profile"):
        raw = (r["conditions"] or "").strip()
        cond: dict = {}
        if raw.startswith("{"):
            import json
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    cond = parsed
            except ValueError:
                cond = {}
        pid = physical_profile_id(cond)
        need[pid] = cond

    print(f"\n[重建] 库里画像需要的指纹分区 {len(need)} 个：")
    for pid, cond in sorted(need.items()):
        have = con.execute(
            "SELECT COUNT(*) FROM cached_physical_gate WHERE profile_id=?", (pid,)).fetchone()[0]
        print(f"    {pid:24} 条件={cond or '无'}  现有 {have:>8,} 行")

    if not args.apply:
        print("\n（预演模式，未写入。加 --apply 执行）")
        con.close()
        return 0

    # --- 执行清理 ---
    if junk:
        con.execute(
            """DELETE FROM cached_physical_gate
               WHERE profile_id <> 'DEFAULT' AND profile_id NOT LIKE 'PHYS-%'""")
        con.commit()
        print(f"\n[清理] 已删除 {junk_rows:,} 行测试残留")

    # --- 执行重建 ---
    from physical_gate import judge
    for pid, cond in sorted(need.items()):
        rows = con.execute(
            "SELECT COUNT(*) FROM cached_physical_gate WHERE profile_id=?", (pid,)).fetchone()[0]
        if args.force and args.apply and rows:
            con.execute("DELETE FROM cached_physical_gate WHERE profile_id=?", (pid,))
            con.commit()
            print(f"[强制重建] {pid}: 已删除旧缓存 {rows:,} 行")
        elif rows > 1000:
            print(f"[跳过] {pid} 已有 {rows:,} 行"
                  f"（若规则刚变更，请加 --force 重建）")
            continue
        conds = [(k, v) for k, v in sorted(cond.items())]
        res = judge(con, pid, conds)
        stat: dict[str, int] = {}
        for x in res:
            stat[x["decision"]] = stat.get(x["decision"], 0) + 1
        print(f"[重建] {pid}: {len(res):,} 个单元 → {stat}")

    # --- 校验：DEFAULT 必须是全 pass ---
    bad = con.execute(
        """SELECT COUNT(*) FROM cached_physical_gate
           WHERE profile_id='DEFAULT' AND decision <> 'pass'""").fetchone()[0]
    dn = con.execute(
        "SELECT COUNT(*) FROM cached_physical_gate WHERE profile_id='DEFAULT'").fetchone()[0]
    print(f"\n[校验] DEFAULT 分区 {dn:,} 行，非 pass {bad} 行")
    if bad:
        print("  ✗ DEFAULT 存在非 pass 结论 —— 无体检条件考生会被误判")
        con.close()
        return 1

    after = con.execute("SELECT COUNT(*) FROM cached_physical_gate").fetchone()[0]
    print(f"[完成] 缓存行数 {total:,} → {after:,}")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
