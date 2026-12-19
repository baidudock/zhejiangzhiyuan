"""校名 → canonical school_id 的统一解析（含 core_school_alias 更名旧称）。

为什么要有这个模块：
    校名解析散落在十几个脚本里，各写各的，于是出现「只有就业 upsert 读别名表、
    其余全不读」这种割裂。漏读的直接后果是：旧校名届次的证据（就业报告 /
    章程 / 招生计划 / 体检规则）已经抓到本地，却在匹配这一步被**静默丢弃** ——
    数据在库里，但任何按现行校名查的入口都取不到。

    典型症状：`employment_report_status.json` 里存着「上海电力学院 2014 届报告」，
    而 `core_school` 只有「上海电力大学」(S4131010256)；不读别名表就永远匹配不上。

口径（与 `etl/employment_metric_upsert.py`、`etl/charter_extract.py` 等既有实现对齐）：
    · core_school 的 `name / name_raw / short_name` **优先**（现行名绝不被别名劫持）。
    · `core_school_alias` 提供「更名旧称 → 现行院校」。
    · 别名目标若本身是已归并记录（`merged_into` 非空），跟随归一到 canonical。
    · 悬空别名（目标院校不存在）直接跳过，不解析。
    · 归一只跟随一次 `merged_into`，不递归（避免环）。
    · 本模块**只读**，不写库。

用法：
    from school_alias_index import build_school_name_index, resolve_school_id
    idx = build_school_name_index(con)
    sid, how = resolve_school_id(con, "上海电力学院")   # -> ("S4131010256", "alias")
"""
from __future__ import annotations

import sqlite3


def _core_rows(con: sqlite3.Connection) -> list[tuple]:
    """(school_id, name, name_raw, short_name, merged_into) 全量。

    自适应列：最小化测试库可能只有 `school_id, name`（没有 name_raw /
    short_name / merged_into），缺列按 None 处理，不直接报错。
    """
    cols = {r[1] for r in con.execute("PRAGMA table_info(core_school)")}
    if not cols:
        return []
    want = ["school_id", "name", "name_raw", "short_name", "merged_into"]
    sel = ", ".join(c if c in cols else "NULL" for c in want)
    return con.execute("SELECT %s FROM core_school" % sel).fetchall()


def canonical_school_id(con: sqlite3.Connection, sid: str,
                        merged: dict[str, str] | None = None) -> str:
    """把 school_id 归一到 canonical（跟随一次 merged_into）。"""
    if not sid:
        return ""
    if merged is None:
        merged = {r[0]: r[4] for r in _core_rows(con)
                  if r[4] and str(r[4]).strip()}
    return merged.get(sid) or sid


def _has_alias_table(con: sqlite3.Connection) -> bool:
    """别名表是否存在（最小化测试库可能只有 core_school）。"""
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='core_school_alias'"
    ).fetchone() is not None


def build_school_name_index(con: sqlite3.Connection) -> dict[str, str]:
    """校名/别名 → canonical school_id。

    现行名优先：core_school 先写入，别名用 setdefault 后写入，
    因此同名时现行名一定赢（别名不会把现行院校指向别的学校）。

    `core_school_alias` 不存在时（最小化测试库）优雅降级为只读 core_school。
    """
    rows = _core_rows(con)
    merged = {r[0]: r[4] for r in rows if r[4] and str(r[4]).strip()}
    exists = {r[0] for r in rows}
    idx: dict[str, str] = {}
    for sid, name, raw, short, _m in rows:
        canon = merged.get(sid) or sid
        for n in (name, raw, short):
            if n and n.strip():
                idx.setdefault(n.strip(), canon)
    if not _has_alias_table(con):
        return idx
    for alias, sid in con.execute("SELECT alias, school_id FROM core_school_alias"):
        a = (alias or "").strip()
        if not a or sid not in exists:
            continue  # 悬空别名不解析
        idx.setdefault(a, merged.get(sid) or sid)
    return idx


def direct_name_set(con: sqlite3.Connection) -> set[str]:
    """core_school 的现行名集合（不含别名）——用于区分 exact / alias 命中。"""
    out: set[str] = set()
    for _sid, name, raw, short, _m in _core_rows(con):
        for n in (name, raw, short):
            if n and n.strip():
                out.add(n.strip())
    return out


def resolve_school_id(con: sqlite3.Connection, name: str,
                      idx: dict[str, str] | None = None) -> tuple[str, str]:
    """校名 → (canonical_school_id, 命中方式)。找不到返回 ("", "not_found")。

    命中方式：`exact`（现行名直命中）/ `alias`（经 core_school_alias 更名旧称）
    / `not_found` / `empty`。
    """
    n = (name or "").strip()
    if not n:
        return "", "empty"
    if idx is None:
        idx = build_school_name_index(con)
    sid = idx.get(n)
    if not sid:
        return "", "not_found"
    if n in direct_name_set(con):
        return sid, "exact"
    return sid, "alias"
