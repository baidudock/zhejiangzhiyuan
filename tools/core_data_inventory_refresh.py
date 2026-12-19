#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""按活库重算 `data/slim/core_data_inventory.json` 的 2026 覆盖率（可重跑）。

背景
----
`docs/架构设计/42-数据库信息清单.md` §10 的覆盖率来自
`data/slim/core_data_inventory.json`，此前**只能手工改**：ETL 扩面后没人
回写，数字就悄悄过期（2026-12-18 查出 6 处脱节，其中 3 处是覆盖率）。

本工具把「手工改 JSON」变成「按固定口径重算」：
  · 口径**直接复用 BB95 守卫**里的 `COVERAGE_SQL` / `JSON_CHECKS`，
    不另写一份 SQL（避免工具与守卫两套定义分叉）；
  · 只改数字（`2026覆盖` / `总数` / `覆盖率`），**不动 `说明` 里的散文**
    （那是人工维护的口径解释，不自动改写）；
  · `体检规则` / `院校官网` 的 `覆盖率` 是复合描述，只改其中对应片段，
    改不到就提示人工同步。

默认 dry-run；`--apply` 先快照、再写、写后读回验收，读回不符自动回滚。

用法
----
    python tools/core_data_inventory_refresh.py
    python tools/core_data_inventory_refresh.py --apply
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from test_db_inventory_doc_alignment import (  # noqa: E402
    COVERAGE_SQL,
    JSON_CHECKS,
    compute_coverage,
    pct_in,
)

DB = ROOT / "data" / "gaokao.db"
INVENTORY = ROOT / "data" / "slim" / "core_data_inventory.json"


def fmt_pct(covered: int, total: int) -> str:
    return f"{covered * 100.0 / total:.1f}%" if total else "n/a"


def plan(con: sqlite3.Connection, inv_path: Path = INVENTORY) -> list[dict[str, Any]]:
    """对每个映射维度算出「当前 JSON 值 → 活库重算值」。"""
    cov = compute_coverage(con)
    inv = json.loads(inv_path.read_text(encoding="utf-8"))
    items = {it.get("维度"): it for it in inv.get("items", [])}
    rows: list[dict[str, Any]] = []
    for dim, key in JSON_CHECKS:
        it = items.get(dim)
        if it is None:
            raise SystemExit(f"inventory JSON 缺维度「{dim}」，先人工补齐再重算")
        c, t = cov[key]
        old_c, old_t = int(it.get("2026覆盖", -1)), int(it.get("总数", -1))
        old_pct = str(it.get("覆盖率", ""))
        rows.append({
            "dim": dim,
            "key": key,
            "old_covered": old_c,
            "old_total": old_t,
            "new_covered": c,
            "new_total": t,
            "old_pct": old_pct,
            "new_pct": fmt_pct(c, t),
            "covered_changed": old_c != c,
            "total_changed": old_t != t,
            "pct_ok": pct_in(old_pct, c, t),
        })
    return rows


def needs_update(r: dict[str, Any]) -> bool:
    return r["covered_changed"] or r["total_changed"] or not r["pct_ok"]


def _rewrite_pct(dim: str, old: str, new_pct: str) -> str:
    """只改覆盖率字符串里的百分比片段，保留「（专科单元）」等后缀与散文。"""
    if dim == "体检规则":
        return re.sub(r"\d+(?:\.\d+)?%(\s*校级)", new_pct + r"\1", old, count=1)
    if dim == "院校官网":
        return re.sub(r"(URL\s*)\d+(?:\.\d+)?%", r"\g<1>" + new_pct, old, count=1)
    if re.match(r"^\d+(?:\.\d+)?%", old):
        return re.sub(r"^\d+(?:\.\d+)?%", new_pct, old, count=1)
    return old  # 认不出结构就留给人工，不瞎改


def apply(rows: list[dict[str, Any]],
          inv_path: Path = INVENTORY) -> tuple[Path, list[str]]:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    snap = inv_path.with_name(f"{inv_path.stem}.bak_{ts}.json")
    shutil.copy2(inv_path, snap)  # 快照

    inv = json.loads(inv_path.read_text(encoding="utf-8"))
    items = {it.get("维度"): it for it in inv.get("items", [])}
    notes: list[str] = []
    changed_dims: list[str] = []
    for r in rows:
        if not needs_update(r):
            continue
        it = items[r["dim"]]
        it["2026覆盖"] = r["new_covered"]
        it["总数"] = r["new_total"]
        old_pct = str(it.get("覆盖率", ""))
        new_pct = r["new_pct"]
        new_text = _rewrite_pct(r["dim"], old_pct, new_pct)
        if new_text == old_pct and old_pct != new_pct:
            notes.append(f"{r['dim']}：覆盖率文字「{old_pct}」未能自动改写，请人工同步为 {new_pct}")
        it["覆盖率"] = new_text
        changed_dims.append(r["dim"])

    if not changed_dims:
        return snap, notes

    inv["partial_refresh"] = {
        "at": datetime.now().strftime("%Y-%m-%d"),
        "reason": "按活库重算（tools/core_data_inventory_refresh.py）",
        "dims": changed_dims,
        "tool": "tools/core_data_inventory_refresh.py",
    }
    inv_path.write_text(
        json.dumps(inv, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 读回验收：重新加载后必须与活库重算结果一致，否则回滚
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        cov = compute_coverage(con)
    finally:
        con.close()
    back = json.loads(inv_path.read_text(encoding="utf-8"))
    bitems = {it.get("维度"): it for it in back.get("items", [])}
    bad = []
    for dim, key in JSON_CHECKS:
        c, t = cov[key]
        it = bitems.get(dim, {})
        if int(it.get("2026覆盖", -1)) != c or int(it.get("总数", -1)) != t \
                or not pct_in(str(it.get("覆盖率", "")), c, t):
            bad.append(f"{dim} 读回不符（活库 {c}/{t}）")
    if bad:
        shutil.copy2(snap, inv_path)  # 回滚
        raise SystemExit("读回验收失败，已回滚到快照：" + "；".join(bad))
    return snap, notes


def main() -> int:
    ap = argparse.ArgumentParser(description="按活库重算 core_data_inventory.json")
    ap.add_argument("--apply", action="store_true", help="写文件（默认只预演）")
    ap.add_argument("--inventory", default=str(INVENTORY),
                    help="inventory JSON 路径（测试用）")
    args = ap.parse_args()
    inv_path = Path(args.inventory)

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        rows = plan(con, inv_path)
    finally:
        con.close()

    todo = [r for r in rows if needs_update(r)]
    print(f"核对 {len(rows)} 个映射维度，需更新 {len(todo)} 个：")
    for r in todo:
        print(f"  {r['dim']}: {r['old_covered']:,} → {r['new_covered']:,}"
              f"  ({r['old_pct']} → {r['new_pct']})")
    if not todo:
        print("\n无需刷新，幂等退出。")
        return 0
    if not args.apply:
        print("\n[dry-run] 未写文件。确认无误后加 --apply。")
        return 0

    snap, notes = apply(rows, inv_path)
    try:
        snap_show = snap.relative_to(ROOT)
    except ValueError:  # --inventory 指向项目外（测试用）
        snap_show = snap
    print(f"\n已更新 {len(todo)} 个维度。快照：{snap_show}")
    for n in notes:
        print("  ! " + n)
    print("读回验收通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
