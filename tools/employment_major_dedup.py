"""P0：专业级就业指标表内去重（不删数据，只打标）。

背景
----
`ref_major_employment` 一个 (校, 专业, 指标, 层次) 常有多行，来自两类完全不同的原因：

  1) **同一张表内的切片重复**（真冗余）
     典型：浙工大「表1-6 本科毕业生毕业去向落实情况统计（按专业）」里，
     电气工程及其自动化 同时出现 `72 人 97.22%` 和 `3 人 100.00%`；
     丽水学院「表1-5 各专业初次毕业去向落实率」里，
     学前教育 同时出现 `413 人 92.98%` 和 `54 人 92.59%`。
     这是 OCR/表格切分把学院行、实验班行、总计行拆成了多条。
     判定：**同 school + major_name + metric_code + level_scope + source_caption + grad_year**。

  2) **不同表的正当切片**（不是冗余，不能合并）
     典型：浙工大 药学 研究生 88.89% 来自「博士毕业生分专业表」，
     95.51% 来自「硕士毕业生分专业表」——这是两个层次，不是重复。
     判定：source_caption 不同。**本脚本不动这些行。**

做法
----
不删行。对被判定为冗余的行：
  - confidence 降为 'low'；
  - note 前缀 `[SUPERSEDED] 同表内更细切片，已由 {id} 覆盖（样本量 {n}>{m}）；`；
  - 原 note 原样保留，随时可按 id 还原。

为什么选「样本量最大」而不是「值最高/最低」
  - 样本量是唯一与取值方向无关的代表性度量。3 人的 100% 和 72 人的 97.22%，
    前者是噪声，后者才是这个专业的基本面。
  - 用「值最高」会把每一条都换成 100%（实测 244 组里绝大多数如此），
    等于系统性高估就业质量——这正是最不能犯的错。

用法：python tools/employment_major_dedup.py [--apply]
      默认 dry-run。
"""
from __future__ import annotations

import argparse
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
MARK = "[SUPERSEDED]"
NUM = re.compile(r"(\d+)")


def headcount(line: str | None, major: str | None = None) -> int:
    """从 source_line 取该行的样本量（毕业生人数）。

    抽取器统一把人数放在专业名之后，如 `电气工程及其自动化 72 70 97.22%`。

    ★ 2026-12-15 修正：同一行里可能**拼接了多条记录**（PDF 文本层把相邻
      两行并成一行），此时「行首第一个整数」不是本条的人数，而是上一条的
      人数、甚至是一个无关的序号：
        `房地产经营与管理 42 42 100% 环境艺术设计 88 87 98.86%`
        行首 42 是「房地产经营与管理」的人数，环境艺术设计是 88。
      旧实现取行首整数 → 42，于是「88 人 98.86%」输给「47 人 100%」，
      把 100% 当成代表值。黄淮学院软件工程同理（行首 28 是序号，实为 65 人）。
      给了 `major` 时优先取「专业名之后紧邻的整数」；取不到再退回行首整数。
    """
    if not line:
        return -1
    if major:
        m = re.search(re.escape(major) + r"\s+(\d+)", line)
        if m:
            return int(m.group(1))
    m = NUM.search(line)
    return int(m.group(1)) if m else -1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    rows = con.execute(
        "SELECT id, school_id, major_name, metric_code, level_scope, grad_year, "
        "source_caption, source_url, source_line, value_num, confidence, note "
        "FROM ref_major_employment").fetchall()

    groups: dict[tuple, list[sqlite3.Row]] = defaultdict(list)
    for r in rows:
        groups[(r["school_id"], r["major_name"], r["metric_code"],
                r["level_scope"], r["source_caption"], r["grad_year"])].append(r)

    todo: list[tuple[sqlite3.Row, sqlite3.Row]] = []   # (被覆盖行, 代表行)
    tie = 0
    for key, grp in groups.items():
        if len(grp) < 2:
            continue
        live = [r for r in grp if MARK not in (r["note"] or "")]
        if len(live) < 2:
            continue
        scored = sorted(live, key=lambda r: (headcount(r["source_line"],
                                                        r["major_name"]),
                                             -(r["value_num"] or 0)))
        best = scored[-1]
        if headcount(best["source_line"], best["major_name"]) == headcount(
                scored[-2]["source_line"], scored[-2]["major_name"]):
            # 样本量并列时不做判断，留给人看——并列往往意味着抽取器把同一行读了两遍，
            # 那是另一类缺陷，不该用「随便挑一条」掩盖。
            tie += 1
            continue
        for r in scored[:-1]:
            todo.append((r, best))

    print(f"专业级就业指标 {len(rows)} 行；分组 {len(groups)}；"
          f"同表内待覆盖 {len(todo)} 行；样本量并列跳过 {tie} 组")
    if todo:
        print("\n前 10 条样例：")
        for r, best in todo[:10]:
            print(f"  {r['school_id']} {r['major_name']} {r['metric_code']} "
                  f"{r['level_scope']} {r['grad_year']}")
            print(f"     覆盖 id={r['id']} {r['source_line']} (保留 {best['id']} {best['source_line']})")

    if not args.apply:
        print("\n[DRY-RUN] 未修改任何数据。加 --apply 执行。")
        return 0

    with con:
        for r, best in todo:
            note = r["note"] or ""
            new_note = (f"{MARK} 同表内更细切片，已由 id={best['id']} 覆盖"
                        f"（样本量 {headcount(best['source_line'], best['major_name'])}>"
                        f"{headcount(r['source_line'], r['major_name'])}）；原confidence={r['confidence']}；{note}")
            con.execute(
                "UPDATE ref_major_employment SET confidence='low', note=? WHERE id=?",
                (new_note, r["id"]))
    print(f"\n已覆盖 {len(todo)} 行（confidence→low，note 加 {MARK}）")
    print("回滚：note 含「原confidence=xxx」，按 id 精确还原。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
