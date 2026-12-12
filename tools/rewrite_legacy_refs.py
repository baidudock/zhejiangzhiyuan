#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把 legacy 路径引用改写到 data/ 下（C 阶段第二步）。

背景：`tools/data_migrate_legacy.py` 已把 raw/、2025/、out/、pdf_images/、
gaokao_system/ 以及根目录名单类 xlsx 复制到 data/ 并逐文件核过 SHA-256，
但代码引用按计划留到迁移回归通过后再改（DATA_LAYOUT.md 铁律 1：
「任何数据文件移动都必须同时更新代码引用与 asset_manifest」）。

本工具只做「字符串替换 + 逐条断言」，不做任何文件移动/删除。
默认 dry-run，`--apply` 才写。

用法：
    python tools/rewrite_legacy_refs.py            # 只报告
    python tools/rewrite_legacy_refs.py --apply    # 落盘
    python tools/rewrite_legacy_refs.py --verify   # 落盘后复查残留
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 每项：(相对路径, 原文, 新文, 期望出现次数)
# 期望次数用于防止「同名文件被多处顺带改掉」，次数不符直接中止。
EDITS: list[tuple[str, str, str, int]] = [
    # ---- etl/admit_detail.py：BOOKS 三册 PDF ----
    ("etl/admit_detail.py", '(2023, "raw/plan/rec2023_new.pdf"',
     '(2023, "data/raw/plan/rec2023_new.pdf"', 1),
    ("etl/admit_detail.py", '(2024, "raw/plan/rec2024_new.pdf"',
     '(2024, "data/raw/plan/rec2024_new.pdf"', 1),
    ("etl/admit_detail.py", '(2025, "raw/plan/rec2025_new.pdf"',
     '(2025, "data/raw/plan/rec2025_new.pdf"', 1),

    # ---- etl/backfill_rank.py：2021–2025 一分一段 ----
    ("etl/backfill_rank.py", '(2021, "raw/plan/rank2021.pdf"',
     '(2021, "data/raw/plan/rank2021.pdf"', 1),
    ("etl/backfill_rank.py", '(2022, "raw/plan/rank2022.txt"',
     '(2022, "data/raw/plan/rank2022.txt"', 1),
    ("etl/backfill_rank.py", '(2023, "raw/plan/rank2023.pdf"',
     '(2023, "data/raw/plan/rank2023.pdf"', 1),
    ("etl/backfill_rank.py", '(2024, "raw/plan/rank2024.pdf"',
     '(2024, "data/raw/plan/rank2024.pdf"', 1),
    ("etl/backfill_rank.py", '(2025, "raw/plan/rank2025.pdf"',
     '(2025, "data/raw/plan/rank2025.pdf"', 1),

    # ---- etl/backfill_2021.py ----
    ("etl/backfill_2021.py", 'XLS = ROOT / "raw" / "plan" / "16811626661690633.xls"',
     'XLS = ROOT / "data" / "raw" / "plan" / "16811626661690633.xls"', 1),

    # ---- etl/subject_req.py ----
    ("etl/subject_req.py", 'XK_DIR = ROOT / "raw" / "xk"',
     'XK_DIR = ROOT / "data" / "raw" / "xk"', 1),

    # ---- etl/civil_servant_rules.py ----
    ("etl/civil_servant_rules.py", 'GENERAL_TXT = ROOT / "raw" / "civil" / "general_2016.txt"',
     'GENERAL_TXT = ROOT / "data" / "raw" / "civil" / "general_2016.txt"', 1),
    ("etl/civil_servant_rules.py", 'SPECIAL_TXT = ROOT / "raw" / "civil" / "special_2010.txt"',
     'SPECIAL_TXT = ROOT / "data" / "raw" / "civil" / "special_2010.txt"', 1),

    # ---- etl/build.py：根目录名单、2025 合并版、2026 原件 ----
    ("etl/build.py", 'moe_path = ROOT / "全国普通高等学校名单.xls"',
     'moe_path = ROOT / "data" / "raw" / "school_lists" / "全国普通高等学校名单.xls"', 1),
    ("etl/build.py", 'tier_path = ROOT / "高校层次名单.xlsx"',
     'tier_path = ROOT / "data" / "raw" / "school_lists" / "高校层次名单.xlsx"', 1),
    ("etl/build.py",
     'p2025 = ROOT / "2025" / "浙江省2025年普通高校招生普通类第一段平行投档分数线表（合并版）.xlsx"',
     'p2025 = ROOT / "data" / "raw" / "2025" / "浙江省2025年普通高校招生普通类第一段平行投档分数线表（合并版）.xlsx"', 1),
    ("etl/build.py",
     'p2026 = ROOT / "raw" / "2026" / "浙江省2026年普通高校招生普通类第一段平行投档分数线表.xls"',
     'p2026 = ROOT / "data" / "raw" / "2026" / "浙江省2026年普通高校招生普通类第一段平行投档分数线表.xls"', 1),
    ("etl/build.py",
     'prank = ROOT / "raw" / "2026" / "浙江省2026年普通高校招生成绩分数段表(总分).pdf"',
     'prank = ROOT / "data" / "raw" / "2026" / "浙江省2026年普通高校招生成绩分数段表(总分).pdf"', 1),

    # ---- etl/rank.py：报告里的 SHA 溯源路径 ----
    ("etl/rank.py",
     "_sha(ROOT/'raw/2026/浙江省2026年普通高校招生成绩分数段表(总分).pdf')",
     "_sha(ROOT/'data/raw/2026/浙江省2026年普通高校招生成绩分数段表(总分).pdf')", 1),

    # ---- tools/plan_export.py ----
    ("tools/plan_export.py", 'else ROOT / "out" / f"{args.plan}.{args.format}"',
     'else ROOT / "data" / "exports" / f"{args.plan}.{args.format}"', 1),
]

# etl/build.py 的 PLAN_SOURCES / RANK_SOURCES / RANK_RESIDUAL 用的是相对路径字符串
# （形如 "raw/plan/zj2024_d1.xls"），后面统一由 `ROOT / rel` 拼。这里按「行首为
# 空白 + 括号 + 年份 + 逗号 + 批次 + 逗号 + "raw/plan/」的形态精确改写，
# 只动这几个元组字面量，不动注释和报告文本。
_BUILD_TUPLE_RE = re.compile(
    r'(\(\s*\d{4},\s*(?:(?:"一段"|"二段"),\s*)?"raw/plan/)')

# 只对这些文件做「元组字面量」批量改写
_TUPLE_FILES = ("etl/build.py",)

# 这些文件整体把 ROOT/"raw"/"plan" 改成 data/raw/plan（诊断脚本，纯探针）
_DIAG_FILES = (
    "tools/diag/_scan_heads.py",
    "tools/diag/_probe_split.py",
    "tools/diag/_probe_score_diff.py",
    "tools/diag/_probe_page.py",
    "tools/diag/_probe_g07.py",
    "tools/diag/_probe_bad2.py",
    "tools/diag/_probe_bad.py",
    "tools/diag/_probe_admit_vs_plan.py",
    "tools/diag/_probe_admit.py",
)

_DIAG_FROM = 'ROOT / "raw" / "plan"'
_DIAG_TO = 'ROOT / "data" / "raw" / "plan"'


def apply_edits(apply: bool) -> int:
    changed: list[tuple[str, int]] = []
    problems: list[str] = []

    for rel, old, new, expect in EDITS:
        fp = ROOT / rel
        text = fp.read_text(encoding="utf-8")
        got = text.count(old)
        if got != expect:
            problems.append(f"{rel}: 期望 {expect} 处，实得 {got} 处 —— {old[:48]}")
            continue
        if got:
            text = text.replace(old, new)
            if apply:
                fp.write_text(text, encoding="utf-8")
            changed.append((f"{rel} :: {old[:40]}", got))

    # 元组字面量批量改写
    for rel in _TUPLE_FILES:
        fp = ROOT / rel
        text = fp.read_text(encoding="utf-8")
        new_text, n = _BUILD_TUPLE_RE.subn(r'\1data/raw/plan/', text)
        if n:
            if apply:
                fp.write_text(new_text, encoding="utf-8")
            changed.append((f"{rel} :: PLAN/RANK_SOURCES 元组", n))

    # 诊断探针：整文件替换
    for rel in _DIAG_FILES:
        fp = ROOT / rel
        text = fp.read_text(encoding="utf-8")
        n = text.count(_DIAG_FROM)
        if n:
            if apply:
                fp.write_text(text.replace(_DIAG_FROM, _DIAG_TO), encoding="utf-8")
            changed.append((f"{rel} :: ROOT/raw/plan", n))

    for name, n in changed:
        print(f"  {'WROTE' if apply else 'WOULD'} {n:>3}  {name}")
    print(f"\n共 {len(changed)} 个文件片段 / {sum(n for _, n in changed)} 处替换")
    if problems:
        print("\n中止项：")
        for p in problems:
            print("  ! " + p)
        return 1
    return 0


def verify() -> int:
    """落盘后复查：项目内（排除 data/legacy、gaokao_system/）不应再有 legacy 引用。"""
    pat = re.compile(r'(ROOT\s*/\s*"raw"|ROOT\s*/\s*"2025"|ROOT\s*/\s*"out"'
                     r'|"raw/plan/|ROOT\s*/\s*"全国普通高等学校名单|ROOT\s*/\s*"高校层次名单)')
    skip = ("data/legacy/", "gaokao_system/", "tools/data_migrate_legacy.py",
            "tools/rewrite_legacy_refs.py", "tools/test_data_governance.py")
    hits = []
    for fp in sorted(ROOT.rglob("*.py")):
        rel = fp.relative_to(ROOT).as_posix()
        if any(rel.startswith(s) for s in skip):
            continue
        for i, line in enumerate(fp.read_text(encoding="utf-8").splitlines(), 1):
            if pat.search(line):
                hits.append(f"{rel}:{i}: {line.strip()[:110]}")
    if hits:
        print(f"残留 {len(hits)} 处：")
        for h in hits:
            print("  " + h)
        return 1
    print("残留 0 处 —— 所有业务代码已指向 data/")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写入（默认 dry-run）")
    ap.add_argument("--verify", action="store_true", help="只做残留复查")
    args = ap.parse_args()

    if args.verify:
        raise SystemExit(verify())
    rc = apply_edits(args.apply)
    if rc:
        raise SystemExit(rc)
    if args.apply:
        print()
        raise SystemExit(verify())


if __name__ == "__main__":
    main()
