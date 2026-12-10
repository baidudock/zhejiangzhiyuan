"""军校分省分专业计划表（xlsx/xls）→ data/police/military/<school>_2026_zj.json

用途：陆军工程大学等校官方招生网直接提供「各省招生计划（含近 3 年录取分数）」表格，
     一表一省。本脚本把某一省页转成 military_plan_import.py 认识的 JSON。

表格约定（陆军工程大学 2026 版，其他校若同构可直接复用）：
    第 1 行  标题，含「共计 N 人，女生 M 人」
    第 2 行  表头：专业名称 | 培养目标 | 首选科目 | (空) | 选考科目 | 体检标准 | 性别 | 招生人数
    第 3 行起 数据行；专业名称为空表示与上一行同专业（多培养目标拆分）

用法：
    python etl/military_xls_to_json.py data/police/attach/aeu_2026_plan.xlsx \
        --sheet 浙江 --school 陆军工程大学 --out data/police/military/aeu_2026_zj.json

    # 只打印不写文件
    python etl/military_xls_to_json.py ... --dry
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

import openpyxl

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCHOOLS = ROOT / "data" / "police" / "military_school_2026.json"
OUT_DIR = ROOT / "data" / "police" / "military"

# 表头列名 → 字段。允许若干别名。
COLMAP = {
    "专业名称": "major",
    "招生专业": "major",
    "专业": "major",
    "培养目标": "target",
    "选考科目": "subject",
    "选考科目要求": "subject",
    "体检标准": "physical_std",
    "体格检查标准": "physical_std",
    "性别": "gender",
    "招生人数": "plan",
    "计划数": "plan",
    "计划": "plan",
}

STOP_PREFIX = ("近三年", "近 3 年", "年份")


def cell(v) -> str:
    return "" if v is None else str(v).strip()


def find_header(rows: list[list[str]]) -> int:
    for i, r in enumerate(rows):
        joined = "".join(r)
        if "专业" in joined and ("人数" in joined or "计划" in joined):
            return i
    raise SystemExit("未找到表头行")


def parse(path: pathlib.Path, sheet: str) -> tuple[list[dict], dict]:
    wb = openpyxl.load_workbook(path, data_only=True)
    ws = wb[sheet]
    rows = [[cell(c) for c in r] for r in ws.iter_rows(values_only=True)]
    hdr_i = find_header(rows)
    header = rows[hdr_i]

    col: dict[str, int] = {}
    for idx, name in enumerate(header):
        key = COLMAP.get(name)
        if key and key not in col:
            col[key] = idx
    for need in ("major", "gender", "plan"):
        if need not in col:
            raise SystemExit(f"表头缺列：{need}（实际表头 {header}）")

    title = rows[0][0] if rows else ""
    total = male = female = None
    m = re.search(r"共计\s*(\d+)\s*人", title)
    if m:
        total = int(m.group(1))
    mf = re.search(r"女生\s*(\d+)\s*人", title)
    if mf:
        female = int(mf.group(1))
        if total is not None:
            male = total - female

    out: list[dict] = []
    last_major = ""
    last_target = ""
    for r in rows[hdr_i + 1:]:
        major = r[col["major"]] if col["major"] < len(r) else ""
        joined = "".join(r)
        if joined.startswith(STOP_PREFIX) or "近三年" in joined:
            break
        gender = r[col["gender"]] if col["gender"] < len(r) else ""
        plan_s = r[col["plan"]] if col["plan"] < len(r) else ""
        if not gender or not plan_s:
            continue
        try:
            plan = int(float(plan_s))
        except ValueError:
            continue
        # 专业名为空 → 沿用上一行（多培养目标拆分）
        if major:
            last_major = major
        else:
            major = last_major
        # 培养目标是合并单元格：同一专业男生行写了、女生行留空时，沿用上一行
        target = r[col["target"]] if "target" in col and col["target"] < len(r) else ""
        if not target and major == last_major:
            target = last_target
        elif target:
            last_target = target
        out.append({
            "major": major,
            "target": target,
            "gender": gender,
            "subject": r[col["subject"]] if "subject" in col and col["subject"] < len(r) else "",
            "physical_std": r[col["physical_std"]] if "physical_std" in col and col["physical_std"] < len(r) else "",
            "plan": plan,
        })

    s_total = sum(x["plan"] for x in out)
    s_male = sum(x["plan"] for x in out if x["gender"] == "男")
    s_female = sum(x["plan"] for x in out if x["gender"] == "女")
    meta = {
        "year": 2026,
        "province": sheet,
        "total": total if total is not None else s_total,
        "male": male if male is not None else s_male,
        "female": female if female is not None else s_female,
        "parsed_total": s_total,
        "parsed_male": s_male,
        "parsed_female": s_female,
    }
    return out, meta


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("xlsx")
    ap.add_argument("--sheet", required=True, help="省份工作表名，如 浙江")
    ap.add_argument("--school", required=True)
    ap.add_argument("--out", help="输出 JSON 路径，默认 data/police/military/<简称>_2026_zj.json")
    ap.add_argument("--source-url", default="")
    ap.add_argument("--dry", action="store_true")
    args = ap.parse_args()

    path = pathlib.Path(args.xlsx)
    majors, meta = parse(path, args.sheet)

    office = {x["school"]: x for x in json.loads(SCHOOLS.read_text(encoding="utf-8"))["schools"]}
    if args.school not in office:
        print(f"⚠ {args.school} 不在 military_school_2026.json，跳过院校层级对平")
    else:
        o = office[args.school]
        same = (o["total"], o["male"], o["female"]) == (meta["total"], meta["male"], meta["female"])
        print(f"院校层级（省军区口径）：{o['total']}/{o['male']}/{o['female']}"
              f"  表格标题：{meta['total']}/{meta['male']}/{meta['female']}  "
              f"{'✓ 一致' if same else '✗ 不一致'}")

    print(f"解析：{len(majors)} 行，合计 {meta['parsed_total']}（男 {meta['parsed_male']} / 女 {meta['parsed_female']}）")
    for m in majors:
        print(f"  {m['major']:<16}{m['gender']} {m['plan']:>2}  {m['physical_std']:<12}{m['target'][:28]}")

    if meta["parsed_total"] != meta["total"] or meta["parsed_male"] != meta["male"] \
            or meta["parsed_female"] != meta["female"]:
        print("✗ 解析小计与标题不符，拒绝写出")
        return 1

    if args.dry:
        return 0

    pinyin = {
        "陆军工程大学": "aeu",
        "国防科技大学": "nudt",
    }
    out = pathlib.Path(args.out) if args.out else OUT_DIR / f"{pinyin.get(args.school, 'misc')}_2026_zj.json"
    doc = {
        "meta": {
            "year": 2026,
            "school": args.school,
            "title": f"{args.school}2026年在{args.sheet}招生计划",
            "source_url": args.source_url or str(path),
            "province": args.sheet,
            "total": meta["total"],
            "male": meta["male"],
            "female": meta["female"],
            "note": "由官方招生网 xlsx（各省招生计划，含近 3 年录取分）直接解析，未经人工转录。",
        },
        "majors": majors,
    }
    out.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"写出 {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
