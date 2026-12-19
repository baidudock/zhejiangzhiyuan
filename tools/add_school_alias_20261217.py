"""补「更名旧称 → 现行院校」别名映射（清单驱动）。

为什么需要它：
    `etl/employment_metric_upsert.py: load_school_index()` 原先只读 core_school，
    不读 core_school_alias。旧校名届次（如「上海电力学院」2014–2017 届）的就业
    报告**已经抓到本地、闸门也判过了**，却在校名匹配这一步被归入
    「校名未匹配」而静默丢弃 —— 证据在库外，看板上永远查不到。

    本脚本只往 core_school_alias 插行，不改 core_school、不动任何业务表。
    写入后 upsert 侧已同步改为消费别名表（2026-12-17）。

边界（防「别名即拍板」）：
    · 只增行、只改映射，**不删**任何既有别名（删别名会重演 G-03e 分裂）。
    · 目标 school_id 必须在 core_school 存在，且归一后必须指向**现行**院校。
    · 别名若与某现行校名同名但解析到不同 canonical → 直接报错，不写。
    · 别名绝不覆盖 core_school 的直接名（现行名优先，见 upsert 的 setdefault）。

用法：
    python tools/add_school_alias_20261217.py            # 干跑
    python tools/add_school_alias_20261217.py --apply    # 写入
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
MANIFEST = ROOT / "data" / "employment" / "school_alias_manifest_20261217.json"


def build(con: sqlite3.Connection) -> tuple[list[dict], list[dict], list[str]]:
    """返回 (可写入, 跳过, 错误)。只读，不改库。"""
    schools: dict[str, dict] = {}
    direct: dict[str, str] = {}
    for sid, name, raw, short, merged in con.execute(
            "SELECT school_id, name, name_raw, short_name, merged_into FROM core_school"):
        canon = merged or sid
        schools[sid] = {"name": name, "merged_into": merged, "canon": canon}
        for n in (name, raw, short):
            if n and n.strip():
                direct.setdefault(n.strip(), canon)

    existing = {r[0]: r[1] for r in con.execute(
        "SELECT alias, school_id FROM core_school_alias")}

    man = json.loads(MANIFEST.read_text(encoding="utf-8"))
    to_write: list[dict] = []
    skipped: list[dict] = []
    errors: list[str] = []

    for e in man.get("entries", []):
        alias = (e.get("alias") or "").strip()
        sid = (e.get("school_id") or "").strip()
        if not alias or not sid:
            errors.append(f"清单条目缺 alias 或 school_id：{e}")
            continue
        if sid not in schools:
            errors.append(f"{alias}: 目标院校 {sid} 不在 core_school")
            continue
        canon = schools[sid]["canon"]
        if schools[sid]["merged_into"]:
            errors.append(f"{alias}: 目标 {sid} 是已归并记录，应直接指向现行院校 {canon}")
            continue
        hit = direct.get(alias)
        if hit is not None and hit != canon:
            errors.append(
                f"{alias}: 与现行校名冲突（现行同名解析到 {hit}，别名指向 {canon}）——不写")
            continue
        if alias in existing:
            if existing[alias] == canon:
                skipped.append({**e, "school_id": canon,
                                "reason": "已存在且指向同一 canonical，幂等跳过"})
            else:
                errors.append(
                    f"{alias}: 已存在但指向 {existing[alias]}，与清单 {canon} 不一致——不覆盖")
            continue
        to_write.append({**e, "school_id": canon})
    return to_write, skipped, errors


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    to_write, skipped, errors = build(con)

    print(f"清单条目 → 可写入 {len(to_write)} / 跳过 {len(skipped)} / 错误 {len(errors)}")
    for e in errors:
        print(f"  [错误] {e}")
    for s in skipped:
        print(f"  [跳过] {s['alias']} → {s['school_id']}：{s['reason']}")
    for w in to_write:
        print(f"  [写入] {w['alias']} → {w['school_id']}"
              f"（{w.get('alias_type')} / {w.get('source')}）"
              f" 影响届次 {w.get('affects_grad_years')}")

    if errors:
        print("\n存在错误，未写入任何行。")
        con.close()
        return 1

    if not args.apply:
        print("\n干跑模式，未写入。加 --apply 执行。")
        con.close()
        return 0

    if not to_write:
        print("\n无可写入条目。")
        con.close()
        return 0

    try:
        for w in to_write:
            con.execute(
                "INSERT INTO core_school_alias(alias, school_id, alias_type, source)"
                " VALUES (?,?,?,?)",
                (w["alias"], w["school_id"], w.get("alias_type") or "rename",
                 w.get("source") or ""))
        con.commit()
    except Exception:
        con.rollback()
        raise

    # 读回验收
    print("\n读回验收：")
    ok = True
    for w in to_write:
        row = con.execute(
            "SELECT alias, school_id, alias_type, source FROM core_school_alias"
            " WHERE alias=?", (w["alias"],)).fetchone()
        if row is None:
            print(f"  [失败] {w['alias']}：读回不存在")
            ok = False
            continue
        got = dict(row)
        good = (got["school_id"] == w["school_id"]
                and got["alias_type"] == (w.get("alias_type") or "rename"))
        print(f"  [{'通过' if good else '失败'}] {got}")
        ok = ok and good
    total = con.execute("SELECT COUNT(*) FROM core_school_alias").fetchone()[0]
    print(f"core_school_alias 共 {total} 条")
    con.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
