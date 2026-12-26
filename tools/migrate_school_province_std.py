#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""旧库升级：为 core_school 补方案 B 干净列 province_std / region_std 并落值。

口径（与线上查询界面 webapp/admit_query.py 100% 一致）
----------------------------------------------------
  · `province_std` = `geo_region.province_for(school_id, moe_code)`：
      - 普通院校按 10 位教育部代码第 3–4 位区划码映射标准省全称（如 浙江省、西藏自治区）；
      - 特殊 SX 校区按办学省显式映射（`geo_region.SPECIAL_SCHOOL_PROVINCE`）；
      - 海外办学分校存「境外」；
      - 确实无法归省的（如部分无标准代码军校）存 **NULL**，绝不写入「未标注」字符串。
  · `region_std` = `geo_region.region_for_province(province_std)`（华北/东北/华东/华中/华南/西南/西北/境外），
      省份为 NULL 时同步存 NULL。
  · 原 `core_school.province` 列**不动**（历史存城市名，保留兼容）。

受保护写库约定
--------------
  · 列定义**从 `data/schema.sql` 的 `core_school` 块推导**，脚本内不内嵌 DDL 副本（守 BB94）。
  · 默认干跑（只读连接，运行前后校验主库 SHA-256 不变）。
  · `--apply` 在单个 `BEGIN IMMEDIATE` 事务里加列 + 填值 + 全量读回比对，异常即 ROLLBACK。
  · 执行前请先用 `python tools/db_snapshot.py create <tag>` 做一致性快照；
    执行后跑 `tools/healthcheck.py --strict` 与 `tools/data_authority_audit.py --strict`。

用法
----
    python tools/migrate_school_province_std.py            # 干跑（默认）
    python tools/migrate_school_province_std.py --apply    # 加列并落值
    python tools/migrate_school_province_std.py --check    # 只读核验库内值与口径一致
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "webapp"))
try:
    import geo_region
except ImportError:  # pragma: no cover - 兼容包导入方式
    sys.path.insert(0, str(ROOT))
    from webapp import geo_region  # type: ignore

DB = ROOT / "data" / "gaokao.db"
SCHEMA = ROOT / "data" / "schema.sql"
TARGET_COLS = ("province_std", "region_std")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def source_columns() -> dict[str, str]:
    """从 `data/schema.sql` 的 `core_school` 定义切出目标列的列定义（真源唯一口径）。"""
    sql = SCHEMA.read_text(encoding="utf-8")
    m = re.search(r"CREATE TABLE IF NOT EXISTS core_school \((.*?)\n\);", sql, re.S)
    if not m:
        raise RuntimeError("schema.sql 里找不到 core_school 的 CREATE TABLE")
    out: dict[str, str] = {}
    for line in m.group(1).splitlines():
        s = line.strip()
        if not s or s.startswith("--"):
            continue
        m2 = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s+(.+)$", s)
        if m2 and m2.group(1) in TARGET_COLS:
            out[m2.group(1)] = m2.group(2).rstrip(",").strip()
    return out


def expected_values(con: sqlite3.Connection) -> dict[str, tuple[str | None, str | None]]:
    """计算每所院校应有的 (province_std, region_std)：未归省存 (None, None)。"""
    out: dict[str, tuple[str | None, str | None]] = {}
    for sid, moe_code in con.execute("SELECT school_id, moe_code FROM core_school"):
        prov = geo_region.province_for(sid, moe_code)
        if not prov or prov == geo_region.UNKNOWN_PROVINCE:
            out[sid] = (None, None)
        else:
            reg = geo_region.region_for_province(prov) or None
            out[sid] = (prov, reg)
    return out


def verify_rows(con: sqlite3.Connection, exp: dict[str, tuple[str | None, str | None]]) -> list[str]:
    bad: list[str] = []
    have = {r[1] for r in con.execute("PRAGMA table_info(core_school)")}
    for c in TARGET_COLS:
        if c not in have:
            bad.append(f"缺列 {c}")
    if bad:
        return bad
    got = {
        r[0]: (r[1], r[2])
        for r in con.execute("SELECT school_id, province_std, region_std FROM core_school")
    }
    if set(got) != set(exp):
        bad.append(f"school_id 集合不一致：库 {len(got)} vs 预期 {len(exp)}")
    mismatch = [(k, got.get(k), exp[k]) for k in exp if got.get(k) != exp[k]]
    if mismatch:
        bad.append(f"值与口径不一致 {len(mismatch)} 行，示例：{mismatch[:3]}")
    dirty = con.execute(
        "SELECT COUNT(*) FROM core_school WHERE province_std = '未标注' OR region_std = ''"
    ).fetchone()[0]
    if dirty:
        bad.append(f"存在脏值（未标注或空串）{dirty} 行")
    return bad


def main() -> int:
    ap = argparse.ArgumentParser(description="core_school province_std / region_std 迁移与填值")
    ap.add_argument("--db", default=str(DB), help="数据库路径")
    ap.add_argument("--apply", action="store_true", help="真加列并落值（默认干跑）")
    ap.add_argument("--check", action="store_true", help="只读核验列存在且全量值一致")
    args = ap.parse_args()

    db_path = Path(args.db).resolve()
    cols = source_columns()
    missing_def = [c for c in TARGET_COLS if c not in cols]
    if missing_def:
        print(f"schema.sql 缺少目标列定义：{missing_def}", file=sys.stderr)
        return 1

    if args.check:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            exp = expected_values(con)
            bad = verify_rows(con, exp)
        finally:
            con.close()
        if bad:
            for b in bad:
                print(f"FAIL {b}")
            return 1
        print(f"PASS --check：{len(exp)} 行 province_std / region_std 与 geo_region 口径完全一致")
        return 0

    if args.apply:
        con = sqlite3.connect(str(db_path), timeout=60)
        try:
            con.execute("PRAGMA busy_timeout = 60000")
            have = {r[1] for r in con.execute("PRAGMA table_info(core_school)")}
            need = [c for c in TARGET_COLS if c not in have]
            con.execute("BEGIN IMMEDIATE")
            for c in need:
                con.execute(f"ALTER TABLE core_school ADD COLUMN {c} {cols[c]}")
            exp = expected_values(con)
            con.executemany(
                "UPDATE core_school SET province_std = ?, region_std = ? WHERE school_id = ?",
                [(v[0], v[1], sid) for sid, v in exp.items()],
            )
            bad = verify_rows(con, exp)
            if bad:
                con.rollback()
                for b in bad:
                    print(f"ROLLBACK 读回失败：{b}", file=sys.stderr)
                return 1
            con.commit()
            n_null = sum(1 for v in exp.values() if v[0] is None)
            print(f"APPLY 成功：新增列 {need or '无（已存在）'}，回填 {len(exp)} 行；"
                  f"非空 {len(exp) - n_null} 行，未归省 NULL {n_null} 行")
        except Exception as exc:
            con.rollback()
            print(f"ROLLBACK 异常：{exc}", file=sys.stderr)
            con.close()
            return 1
        con.close()
        return 0

    # 默认干跑：只读 + SHA-256 不变断言
    before = sha256(db_path)
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        have = {r[1] for r in con.execute("PRAGMA table_info(core_school)")}
        need = [c for c in TARGET_COLS if c not in have]
        exp = expected_values(con)
    finally:
        con.close()
    after = sha256(db_path)
    assert before == after, "干跑期间数据库文件发生变化！"

    null_n = sum(1 for v in exp.values() if v[0] is None)
    print(f"[dry-run] 已有 {len(have)} 列，需新增 {len(need)} 列：{need}（db sha256={before[:16]}… 未变）")
    for c in need:
        print(f"  + ALTER TABLE core_school ADD COLUMN {c} {cols[c]}")
    print(f"[dry-run] 总行数 {len(exp)}：可落标准省份 {len(exp) - null_n} 行，存 NULL（未归省）{null_n} 行")
    reg_dist = Counter(v[1] or "(NULL)" for v in exp.values())
    print("[dry-run] 大区分布：" + "，".join(f"{k}={v}" for k, v in sorted(reg_dist.items())))
    prov_top = Counter(v[0] or "(NULL)" for v in exp.values()).most_common(8)
    print("[dry-run] 省份 Top8：" + "，".join(f"{k}={v}" for k, v in prov_top))
    print("\n[干跑] 未写库。确认快照已建后加 --apply 执行。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
