#!/usr/bin/env python3
"""Import the official MoE vocational education catalog as a reference table.

Inputs (original files kept under data/raw/catalogs/):
  * 2021 base catalog, MoE notice 教职成〔2021〕2号:
    https://www.moe.gov.cn/srcsite/A07/moe_953/202103/t20210319_521135.html
  * 2024 addendum, Liaoning Education Department official republication of
    教职成司函〔2024〕28号 (MOE notice page not publicly indexed):
    https://jyt.ln.gov.cn/jyt/gk/zxtz/2024120314440858995/
  * 2025 addendum, MoE notice 教职成厅函〔2025〕27号:
    https://www.moe.gov.cn/srcsite/A07/moe_737/s3876_qt/202601/t20260105_1425685.html

The tool is dry-run by default. --apply creates the DDL through schema_guard
(snapshot + single transaction) and inserts only INSERT OR IGNORE rows.
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from schema_guard import apply_segment  # noqa: E402

from docx import Document  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
RAW = ROOT / "data" / "raw" / "catalogs"
OUT = ROOT / "data" / "registry" / "major_catalog_vocational.json"
SIDECAR = ROOT / "data" / "registry" / "major_catalog_vocational_import.json"
LEDGER = ROOT / "data" / "registry" / "major_catalog_vocational_apply.json"

BASE_DOCX = RAW / "moe_vocational_catalog_2021.docx"
ADD2024_DOC = RAW / "moe_vocational_addendum_2024_ln.doc"
ADD2024_DOCX = RAW / "moe_vocational_addendum_2024_ln_converted.docx"
ADD2025_DOC = RAW / "moe_vocational_addendum_2025.doc"
ADD2025_DOCX = RAW / "moe_vocational_addendum_2025_converted.docx"

SOURCES = {
    "base_2021": {
        "source_year": 2021,
        "source_kind": "base",
        "page": "https://www.moe.gov.cn/srcsite/A07/moe_953/202103/t20210319_521135.html",
        "file": "https://www.moe.gov.cn/srcsite/A07/moe_953/202103/W020210319595911145604.docx",
        "local": BASE_DOCX.name,
        "title": "教育部关于印发《职业教育专业目录（2021年）》的通知（教职成〔2021〕2号）",
        "expected": {"中职": 358, "高职专科": 744, "职业本科": 247},
    },
    "addendum_2024": {
        "source_year": 2024,
        "source_kind": "addendum",
        "page": "https://jyt.ln.gov.cn/jyt/gk/zxtz/2024120314440858995/",
        "file": "https://jyt.ln.gov.cn/jyt/gk/zxtz/2024120314440858995/2024120314425278677.doc",
        "local": ADD2024_DOC.name,
        "title": "辽宁省教育厅转发教职成司函〔2024〕28号并附《2024年职业教育专业目录增补清单》",
        "expected": {"中职": 3, "高职专科": 20, "职业本科": 17},
    },
    "addendum_2025": {
        "source_year": 2025,
        "source_kind": "addendum",
        "page": "https://www.moe.gov.cn/srcsite/A07/moe_737/s3876_qt/202601/t20260105_1425685.html",
        "file": "https://www.moe.gov.cn/srcsite/A07/moe_737/s3876_qt/202601/W020260106393908779349.doc",
        "local": ADD2025_DOC.name,
        "title": "教育部办公厅关于做好2026年职业教育拟招生专业设置管理工作的通知（教职成厅函〔2025〕27号，附2025增补清单）",
        "expected": {"中职": 3, "高职专科": 31, "职业本科": 23},
    },
}

CATEGORY_RE = re.compile(r"^\d{2}\s*(.+大类)$")
CLASS_RE = re.compile(r"^\d{4}\s*(.+类)$")
CODE_RE = re.compile(r"^\d{6}K?$")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def clean(text: str) -> str:
    return re.sub(r"\s+", "", text or "").strip()


def strip_prefix(text: str) -> str:
    s = clean(text)
    return re.sub(r"^\d{2,4}", "", s)


def parse_base() -> list[dict[str, Any]]:
    doc = Document(BASE_DOCX)
    if len(doc.tables) < 3:
        raise SystemExit("2021 目录表格数异常，拒绝解析")
    levels = ["中职", "高职专科", "职业本科"]
    out: list[dict[str, Any]] = []
    for table, level in zip(doc.tables[:3], levels):
        category = major_class = ""
        for row in table.rows:
            cells = [clean(c.text) for c in row.cells]
            if not cells:
                continue
            first = cells[0]
            m = CATEGORY_RE.match(first)
            if m and len(cells) > 1 and cells[1] == first:
                category = m.group(1)
                major_class = ""
                continue
            m = CLASS_RE.match(first)
            if m and len(cells) > 1 and cells[1] == first:
                major_class = m.group(1)
                continue
            if not first.isdigit() or len(cells) < 3:
                continue
            code, name = cells[1], cells[2]
            if not CODE_RE.match(code) or not name or name == "专业名称":
                continue
            out.append({
                "code": code,
                "name": name,
                "level": level,
                "category": category,
                "major_class": major_class,
            })
    return out


def parse_addendum(path: Path, year: int) -> list[dict[str, Any]]:
    doc = Document(path)
    if not doc.tables:
        raise SystemExit(f"{path.name} 无表格，拒绝解析")
    table = doc.tables[0]
    header = [clean(c.text) for c in table.rows[0].cells]
    if "专业代码" not in header and "专业/代码" not in header:
        raise SystemExit(f"{path.name} 表头异常: {header}")
    out: list[dict[str, Any]] = []
    for row in table.rows[1:]:
        cells = [clean(c.text) for c in row.cells]
        if len(cells) < 6 or not cells[0].isdigit():
            continue
        level, code, name = cells[3], cells[4], cells[5]
        if level not in ("中职", "高职专科", "职业本科"):
            continue
        if not CODE_RE.match(code) or not name:
            continue
        out.append({
            "code": code,
            "name": name,
            "level": level,
            "category": strip_prefix(cells[1]),
            "major_class": strip_prefix(cells[2]),
        })
    return out


def build() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    manifest: dict[str, Any] = {"sources": {}}
    for key, src in SOURCES.items():
        raw_local = RAW / src["local"]
        if not raw_local.exists():
            raise SystemExit(f"缺少官方原件: {raw_local}")
        parsed = parse_addendum(ADD2024_DOCX if key == "addendum_2024" else ADD2025_DOCX,
                                src["source_year"]) if key != "base_2021" else parse_base()
        counts = collections.Counter(r["level"] for r in parsed)
        if dict(counts) != src["expected"]:
            raise SystemExit(f"{key} 解析计数与官方公告不符: {dict(counts)} != {src['expected']}")
        for r in parsed:
            r.update({"source_year": src["source_year"], "source_kind": src["source_kind"],
                      "source_url": src["file"], "page_url": src["page"]})
        entries.extend(parsed)
        manifest["sources"][key] = {
            "title": src["title"],
            "page_url": src["page"],
            "file_url": src["file"],
            "local_raw": str(raw_local.relative_to(ROOT)).replace("\\", "/"),
            "raw_sha256": sha256(raw_local),
            "counts": dict(counts),
        }
    return entries, manifest


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    entries, manifest = build()
    by_key = {(e["code"], e["level"], e["source_year"]): e for e in entries}
    if len(by_key) != len(entries):
        raise SystemExit("同一代码/层次/年份出现重复，拒绝生成")

    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    major_ids = collections.defaultdict(list)
    for mid, name in con.execute("SELECT major_id, name FROM core_major"):
        major_ids[name].append(mid)
    con.close()
    for e in entries:
        e["core_major_ids"] = major_ids.get(e["name"], [])

    out = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "authority": "教育部官方目录；2024 增补清单由省级教育厅官网转发，正文注明教职成司函〔2024〕28号",
        "scope": "职业教育专业目录，不是普通本科专业目录；不得把代码或专业名写入引擎排序",
        "rule": "只作为目录外名称的解释性依据；engine 只能引用 core_major/core_program 既有口径",
        "total": len(entries),
        "manifest": manifest,
        "entries": entries,
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sidecar = {
        "generated_at": out["generated_at"],
        "source": "data/registry/major_catalog_vocational.json",
        "rule": "core_major 无专业代码列；这里只做精确同名关联，禁止模糊匹配或新建专业",
        "total": len(entries),
        "matched_exact_name": sum(1 for e in entries if e["core_major_ids"]),
        "entries": [
            {"code": e["code"], "name": e["name"], "level": e["level"],
             "source_year": e["source_year"], "major_ids": e["core_major_ids"]}
            for e in entries
        ],
    }
    SIDECAR.write_text(json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"目录 JSON 已写入: {OUT.relative_to(ROOT)}")
    print(f"共 {len(entries)} 条；同名关联 core_major {sidecar['matched_exact_name']} 条")
    for key, m in manifest["sources"].items():
        print(f"  {key}: {m['counts']} sha={m['raw_sha256'][:12]}")

    if not args.apply:
        print("干跑结束；未写库。使用 --apply 创建表并导入。")
        return 0

    snap = apply_segment(DB, "VOCAT")
    con = sqlite3.connect(DB)
    before = con.execute("SELECT COUNT(*) FROM ref_major_catalog_vocational").fetchone()[0]
    con.execute("BEGIN IMMEDIATE")
    try:
        for e in entries:
            con.execute(
                """INSERT OR IGNORE INTO ref_major_catalog_vocational
                   (code, name, level, category, major_class, source_year, source_kind, source_url)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (e["code"], e["name"], e["level"], e["category"], e["major_class"],
                 e["source_year"], e["source_kind"], e["source_url"]),
            )
        con.commit()
    except Exception:
        con.rollback()
        raise
    after, levels = con.execute(
        "SELECT COUNT(*), GROUP_CONCAT(DISTINCT level) FROM ref_major_catalog_vocational").fetchone()
    con.close()
    ledger = {
        "applied_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "snapshot": str(snap) if snap else None,
        "before": before,
        "after": after,
        "inserted": after - before,
        "levels": levels,
        "rollback": "DROP TABLE ref_major_catalog_vocational 后恢复快照；或 DELETE 本轮 source_year IN (2021,2024,2025) 的导入行。",
        "sources": manifest["sources"],
    }
    LEDGER.write_text(json.dumps(ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"入库完成: {before} → {after}；回滚清单 {LEDGER.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
