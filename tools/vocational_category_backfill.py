#!/usr/bin/env python3
"""Backfill category / major_class on 专科 core_major rows from the vocational catalog.

## 这个脚本解决什么

`core_major.category` 对 2026 年 7,701 个专科招生单元里有 6,348 个是 NULL。
但答案早就在库里：`ref_major_catalog_vocational` 的 1,446 条教育部《职业教育
专业目录》（2021 版 + 2024/2025 增补）已经由 `tools/vocational_catalog_import.py`
导入，只是导入时**没有把 category/major_class 写回 `core_major`**。

实测：516 个缺分类的专科专业名里，**510 个能精确命中「高职专科」层**，
0 个与本科目录重名（无歧义），剩 6 个是 3 个专业类名（「电子商务类」
「环境保护类」「自动化类」）+ 3 个真目录外（「口腔卫生保健」「数字影像档案技术」
「数据中心运行与管理」）。这不是采集问题，是挂接问题。

## 硬约束（与本科目录回填同一套）

* 连接键是 `core_major.name` 与官方目录名的**精确**匹配。core_major 无代码列，
  不做模糊匹配、不猜代码。
* 只写当前为 NULL 的单元格。既有值不覆盖、不删行、不改名、不动 `major_id`。
* **只处理有专科招生单元引用过的 core_major 行** —— 没有任何程序引用的行
  没有证据说明它是专科专业，留 NULL。
* **与本科目录重名的跳过**：同名既可能是本科专业也可能是专科专业
  （如「电子商务」），拿职教目录去填本科行就是张冠李戴。当前实测为 0，
  但闸门要常驻 —— 以后目录更新出现重名时自动让路。
* **专业类名（以「类」结尾）跳过**：那是招生科类不是专业名，BB67 已在守
  同一个失效姿势。
* 默认 dry-run。`--apply` 先建快照，再单事务写入，并留 rollback 侧车。

Usage:
    python tools/vocational_category_backfill.py
    python tools/vocational_category_backfill.py --apply
"""
from __future__ import annotations

import argparse
import collections
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from db_snapshot import create as create_snapshot  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
UG_SIDECAR = ROOT / "data" / "registry" / "major_catalog_2026_import.json"
ROLLBACK = ROOT / "data" / "registry" / "vocational_category_backfill.json"

SNAPSHOT_LABEL = "pre_vocational_category_backfill"
SOURCE = "教育部《职业教育专业目录（2021年）》及 2024/2025 增补"
VOC_LEVEL = "高职专科"


def load_vocational(con: sqlite3.Connection) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """高职专科层专业名 -> 目录行。同名跨层只取高职专科。

    ★ 2024 增补的 2 行（玩具设计与制作 550129 / 眼镜造型设计与工艺 550130）
      只带门类、没有专业类。专业代码前 4 位即专业类，实测高职专科层
      「前缀 → 专业类」**零冲突**，因此按前缀补；前缀不唯一则留 NULL，
      不猜。缺门类的行整条跳过（门类无法从代码推出）。
    """
    rows = list(con.execute(
        "SELECT name, category, major_class, code, level"
        " FROM ref_major_catalog_vocational WHERE level=?",
        (VOC_LEVEL,),
    ))
    prefix_class: dict[str, set[str]] = collections.defaultdict(set)
    for _n, _c, cls, code, _l in rows:
        if cls and code and len(code) >= 4:
            prefix_class[code[:4]].add(cls)

    out: dict[str, dict[str, Any]] = {}
    no_category: list[str] = []
    for name, cat, cls, code, _lvl in rows:
        name = (name or "").strip()
        if not name:
            continue
        if name in out:
            raise SystemExit(f"职教目录同名重复（{VOC_LEVEL}）：{name}")
        if not cat:
            no_category.append(name)
            continue
        if not cls and code and len(code) >= 4:
            cand = prefix_class.get(code[:4]) or set()
            if len(cand) == 1:
                cls = next(iter(cand))
        out[name] = {"code": code, "category": cat, "major_class": cls}
    return out, no_category


def load_undergraduate() -> set[str]:
    rows = json.loads(UG_SIDECAR.read_text(encoding="utf-8"))["rows"]
    return {r["name"] for r in rows}


def plan(
    con: sqlite3.Connection,
    voc: dict[str, dict[str, Any]],
    ug: set[str],
) -> dict[str, Any]:
    # 有专科招生单元引用的 core_major（跨年份，维度表是全局的）
    referenced = {
        mid
        for (mid,) in con.execute(
            "SELECT DISTINCT major_id FROM core_program"
            " WHERE enroll_level='专科' AND major_id IS NOT NULL"
        )
    }
    rows = list(
        con.execute("SELECT major_id, name, category, major_class FROM core_major")
    )
    todo: list[dict[str, Any]] = []
    conflicts: list[dict[str, Any]] = []
    skipped_class_name: list[str] = []
    skipped_ug_overlap: list[str] = []
    unmapped: list[str] = []

    for major_id, name, cat, cls in rows:
        if major_id not in referenced:
            continue
        key = (name or "").strip()
        if not key:
            continue
        if cat is not None and cls is not None:
            continue  # 两列都已填，不在本次射程内
        if key.endswith("类"):
            skipped_class_name.append(key)
            continue
        if key in ug:
            skipped_ug_overlap.append(key)
            continue
        off = voc.get(key)
        if off is None:
            unmapped.append(key)
            continue
        if cat is not None and cat != off["category"]:
            conflicts.append(
                {"major_id": major_id, "name": key, "field": "category",
                 "db": cat, "official": off["category"]}
            )
        if cls is not None and cls != off["major_class"]:
            conflicts.append(
                {"major_id": major_id, "name": key, "field": "major_class",
                 "db": cls, "official": off["major_class"]}
            )
        set_cat = off["category"] if cat is None else None
        set_cls = off["major_class"] if cls is None else None
        if set_cat is None and set_cls is None:
            continue
        todo.append(
            {
                "major_id": major_id,
                "name": key,
                "code": off["code"],
                "old_category": cat,
                "old_major_class": cls,
                "category": set_cat,
                "major_class": set_cls,
            }
        )

    return {
        "referenced_rows": len(referenced),
        "todo": todo,
        "conflicts": conflicts,
        "skipped_class_name": sorted(set(skipped_class_name)),
        "skipped_ug_overlap": sorted(set(skipped_ug_overlap)),
        "unmapped": sorted(set(unmapped)),
    }


def program_impact(con: sqlite3.Connection, major_ids: list[str]) -> dict[str, int]:
    """回填会让多少招生单元拿到分类（按年份/层次分开报，避免用总数掩盖口径）。"""
    if not major_ids:
        return {}
    marks = ",".join("?" * len(major_ids))
    out: dict[str, int] = {}
    for year, level, n in con.execute(
        f"SELECT year, enroll_level, COUNT(*) FROM core_program"
        f" WHERE major_id IN ({marks}) GROUP BY 1, 2 ORDER BY 1, 2",
        major_ids,
    ):
        out[f"{year}/{level}"] = n
    return out


def summarise(p: dict[str, Any], impact: dict[str, int]) -> str:
    lines = [
        f"专科引用到的 core_major 行：{p['referenced_rows']}",
        f"待回填行：{len(p['todo'])}（distinct name {len({t['name'] for t in p['todo']})}）",
        f"既有值冲突：{len(p['conflicts'])}",
        f"跳过·专业类名：{len(p['skipped_class_name'])} {p['skipped_class_name'][:6]}",
        f"跳过·与本科目录重名：{len(p['skipped_ug_overlap'])}",
        f"目录外（保持 NULL）：{len(p['unmapped'])} {p['unmapped'][:6]}",
    ]
    if impact:
        lines.append("受影响招生单元：" + "，".join(
            f"{k}={v}" for k, v in impact.items()))
    for c in p["conflicts"][:10]:
        lines.append(
            f"  ! {c['major_id']} {c['name']} {c['field']}: "
            f"db={c['db']} 官方={c['official']}"
        )
    return "\n".join(lines)


def apply(p: dict[str, Any]) -> dict[str, Any]:
    create_snapshot(SNAPSHOT_LABEL)
    con = sqlite3.connect(DB)
    updated_cat = updated_cls = 0
    try:
        con.execute("BEGIN IMMEDIATE")
        for t in p["todo"]:
            if t["category"] is not None:
                cur = con.execute(
                    "UPDATE core_major SET category=? "
                    "WHERE major_id=? AND category IS NULL",
                    (t["category"], t["major_id"]),
                )
                updated_cat += cur.rowcount
            if t["major_class"] is not None:
                cur = con.execute(
                    "UPDATE core_major SET major_class=? "
                    "WHERE major_id=? AND major_class IS NULL",
                    (t["major_class"], t["major_id"]),
                )
                updated_cls += cur.rowcount
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    payload = {
        "applied_at": datetime.now().isoformat(timespec="seconds"),
        "snapshot_label": SNAPSHOT_LABEL,
        "source": SOURCE,
        "voc_level": VOC_LEVEL,
        "updated_rows": len(p["todo"]),
        "updated_category_cells": updated_cat,
        "updated_major_class_cells": updated_cls,
        "skipped_class_name": p["skipped_class_name"],
        "skipped_ug_overlap": p["skipped_ug_overlap"],
        "unmapped_left_null": p["unmapped"],
        "conflicts": p["conflicts"],
        "rollback": (
            "回填只写原本为 NULL 的 category/major_class。"
            "回滚：按本文件 rows[].old_* 把对应单元格改回 NULL，"
            "或直接恢复 snapshot_label 指向的快照。"
        ),
        "rows": p["todo"],
    }
    ROLLBACK.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return payload


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写库（默认只预演）")
    ap.add_argument("--db", default=str(DB), help="只给负向测试用")
    args = ap.parse_args()

    db = Path(args.db).resolve()
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        voc, no_category = load_vocational(con)
        ug = load_undergraduate()
        p = plan(con, voc, ug)
        impact = program_impact(con, [t["major_id"] for t in p["todo"]])
    finally:
        con.close()

    print(f"职教目录（{VOC_LEVEL}）：{len(voc)}"
          + (f"（缺门类跳过 {len(no_category)}：{no_category}）" if no_category else ""))
    print(f"本科目录规范名：{len(ug)}")
    print(summarise(p, impact))
    if p["conflicts"]:
        print("\n存在既有值冲突，拒绝写入。请人工核对后再执行。")
        return 2
    if not args.apply:
        print("\n预演结束。加 --apply 写库。")
        return 0
    payload = apply(p)
    print(f"\n已写入 {payload['updated_rows']} 行"
          f"（category {payload['updated_category_cells']} 格 / "
          f"major_class {payload['updated_major_class_cells']} 格）")
    print(f"回滚侧车：{ROLLBACK.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
