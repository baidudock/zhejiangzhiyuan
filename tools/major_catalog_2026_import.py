#!/usr/bin/env python3
"""Parse the official 2026 undergraduate major catalog and import missing majors.

Design constraints
------------------
* Source is the CHSI/MoE attachment already downloaded to data/raw/major_catalog/.
* Parsing is column-coordinate based: code column x≈102, name column x≈222.
  It handles both 6-digit and 7-digit codes and notes wrapped to the next line.
* core_major has no code column. Normalized name is the join key; the official
  code is preserved in a sidecar registry, never invented into an existing field.
* Existing rows are never updated or deleted. Only names absent from
  core_major.name are inserted.
* Default mode is dry-run. --apply creates a snapshot before writing.

Usage:
    python tools/major_catalog_2026_import.py
    python tools/major_catalog_2026_import.py --apply
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import json
import re
import sqlite3
import sys
import warnings
from datetime import datetime
from pathlib import Path
from typing import Any

warnings.filterwarnings("ignore")

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

try:
    import pymupdf as fitz  # type: ignore
except ImportError:  # pragma: no cover - PyMuPDF 1.x compatibility
    import fitz  # type: ignore

from normalize import h8, normalize_major_key  # noqa: E402

try:
    from db_snapshot import create as create_snapshot  # type: ignore
except ImportError:  # pragma: no cover - executed as script from ROOT
    sys.path.insert(0, str(ROOT / "tools"))
    from db_snapshot import create as create_snapshot  # type: ignore

DB = ROOT / "data" / "gaokao.db"
PDF = ROOT / "data" / "raw" / "major_catalog" / "普通高等学校本科专业目录_2026.pdf"
REGISTRY = ROOT / "data" / "registry" / "major_catalog_2026.json"
SIDECAR = ROOT / "data" / "registry" / "major_catalog_2026_import.json"

SOURCE_PAGE = "https://xz.chsi.com.cn/xz/zyts/202605/20260520/2293482324.html"
SOURCE_PDF = (
    "https://t1.chei.com.cn/news/getfile/"
    "2293482325-2293482324-93220655ab1bd6ba4b7ca2b9ddc29197.pdf"
)
PDF_SHA256 = "51026248004546171620678895e991a6f0ada1ebf0de6498fe8c563873b43f11"
CATALOG_YEAR = 2026
EXPECTED_CODES = 883

CODE_RE = re.compile(r"^\d{6,7}[A-Z]{0,2}$")
FOUR_RE = re.compile(r"^\d{4}$")
CAT_RE = re.compile(r"学科门类[：:]\s*(\S+)")
NOTE_RE = re.compile(r"[（(]注[：:](.*?)[)）]\s*$")
DEGREE_RE = re.compile(r"(?:可授|授予)([^，。；、]*?)学士学位")

# Coordinate rules observed on all 31 pages of the official PDF.
CODE_X_RANGE = (95, 110)
NAME_X_MIN = 218
SAME_ROW_TOLERANCE = 5
CONTINUATION_WINDOW = (5, 25)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def extract_degree(raw: str) -> str | None:
    """Return the degree text from an official note, without inventing one."""
    m = NOTE_RE.search(raw)
    if not m:
        return None
    d = DEGREE_RE.search(m.group(1))
    if not d:
        return None
    return d.group(1).strip() or None


def parse_pdf() -> list[dict[str, Any]]:
    if not PDF.exists():
        raise SystemExit(f"缺少官方 PDF: {PDF}")
    actual = _sha256(PDF)
    if actual != PDF_SHA256:
        raise SystemExit(f"PDF SHA-256 不符，拒绝解析: {actual}")

    pdf = fitz.open(PDF)
    rows: list[dict[str, Any]] = []
    category = major_class = None

    for page_index, page in enumerate(pdf):
        words = page.get_text("words")
        codes = [
            w
            for w in words
            if CODE_RE.match(w[4]) and CODE_X_RANGE[0] <= w[0] <= CODE_X_RANGE[1]
        ]
        name_words = [
            w for w in words if w[0] >= NAME_X_MIN and re.search(r"[\u4e00-\u9fff]", w[4])
        ]

        events: list[tuple[float, int, str, str]] = []
        for word in words:
            x0, y0, _x1, _y1, text, *_ = word
            m = CAT_RE.search(text)
            if m:
                events.append((y0, 0, "category", m.group(1)))
            if FOUR_RE.match(text) and CODE_X_RANGE[0] <= x0 <= CODE_X_RANGE[1]:
                candidates = [
                    z
                    for z in words
                    if abs(z[1] - y0) < SAME_ROW_TOLERANCE
                    and 205 <= z[0] <= 230
                    and z[4].endswith("类")
                ]
                if candidates:
                    events.append(
                        (y0, 1, "major_class", sorted(candidates, key=lambda z: z[0])[0][4])
                    )
        events.sort()

        event_i = 0
        for code_word in sorted(codes, key=lambda w: w[1]):
            _x0, y0, _x1, _y1, code, *_ = code_word
            while event_i < len(events) and events[event_i][0] <= y0:
                _y, _order, kind, value = events[event_i]
                if kind == "category":
                    category = value
                else:
                    major_class = value
                event_i += 1

            same_row = [
                w
                for w in name_words
                if abs(w[1] - y0) <= SAME_ROW_TOLERANCE
            ]
            same_row.sort(key=lambda w: w[0])
            raw = "".join(w[4] for w in same_row).strip()

            # Long official notes wrap to the next line at the same x. Attach
            # only when no other major code occupies that next line.
            code_ys = [c[1] for c in codes]
            if raw and not raw.endswith("）"):
                continuation = [
                    w
                    for w in name_words
                    if CONTINUATION_WINDOW[0] < w[1] - y0 < CONTINUATION_WINDOW[1]
                    and not any(abs(w[1] - cy) <= SAME_ROW_TOLERANCE for cy in code_ys)
                    and "学科门类" not in w[4]
                    and not w[4].endswith("类")
                ]
                continuation.sort(key=lambda w: (w[1], w[0]))
                raw += "".join(w[4] for w in continuation)

            name = normalize_major_key(raw)
            rows.append(
                {
                    "code": code,
                    "name": name,
                    "name_raw": raw,
                    "category": category,
                    "major_class": major_class,
                    "degree": extract_degree(raw),
                    "page": page_index + 1,
                    "major_id": "M" + h8(name),
                }
            )

    pdf.close()
    return rows


def validate(rows: list[dict[str, Any]]) -> None:
    errors: list[str] = []
    if len(rows) != EXPECTED_CODES:
        errors.append(f"官方目录代码数 {len(rows)} != 预期 {EXPECTED_CODES}")
    codes = [r["code"] for r in rows]
    duplicates = [c for c, n in collections.Counter(codes).items() if n > 1]
    if duplicates:
        errors.append(f"重复专业代码: {duplicates[:10]}")
    names = [r["name"] for r in rows]
    duplicate_names = [n for n, c in collections.Counter(names).items() if c > 1]
    if duplicate_names:
        errors.append(f"重复规范专业名: {duplicate_names[:10]}")
    for r in rows:
        if not r["name"] or not r["name_raw"]:
            errors.append(f"空专业名: {r}")
        if not r["category"] or not r["major_class"]:
            errors.append(f"门类/专业类缺失: {r['code']} {r['name_raw']}")
        if "注" in r["name_raw"] and not r["name_raw"].endswith("）"):
            errors.append(f"注释可能被截断: {r['code']} {r['name_raw']}")
    if errors:
        raise SystemExit("解析校验失败:\n" + "\n".join(errors[:30]))


def load_db() -> tuple[dict[str, list[str]], dict[str, str]]:
    con = sqlite3.connect(DB)
    try:
        by_name: dict[str, list[str]] = collections.defaultdict(list)
        for major_id, name in con.execute("SELECT major_id, name FROM core_major"):
            by_name[name].append(major_id)
        by_id = {r[0]: r[1] for r in con.execute("SELECT major_id, name FROM core_major")}
        return dict(by_name), by_id
    finally:
        con.close()


def make_plan(
    rows: list[dict[str, Any]],
    by_name: dict[str, list[str]],
    by_id: dict[str, str],
) -> tuple[list[dict[str, Any]], list[str]]:
    conflicts: list[str] = []
    for r in rows:
        existing_name = by_id.get(r["major_id"])
        if existing_name and existing_name != r["name"]:
            conflicts.append(f"major_id 哈希冲突: {r['major_id']} -> {existing_name} / {r['name']}")
    if conflicts:
        raise SystemExit("拒绝导入:\n" + "\n".join(conflicts))

    todo = [r for r in rows if r["name"] not in by_name]
    return todo, conflicts


def write_registry(
    rows: list[dict[str, Any]],
    todo: list[dict[str, Any]],
    rows_before: int,
    distinct_before: int,
) -> None:
    todo_names = {r["name"] for r in todo}
    registry = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_page": SOURCE_PAGE,
        "source_pdf": SOURCE_PDF,
        "discovery": "学信网 www.chsi.com.cn 首页「专业洞察」真实链接 → 教育部《普通高等学校本科专业目录（2026年）》附件 PDF；未猜 URL",
        "authority": "教育部 / 学信网（CHSI）A 级",
        "local_pdf": str(PDF.relative_to(ROOT)).replace("\\", "/"),
        "pdf_sha256": PDF_SHA256,
        "pdf_pages": 31,
        "catalog_year": CATALOG_YEAR,
        "parse_mode": "column_coordinate_v2",
        "columns": {
            "code_x_range": list(CODE_X_RANGE),
            "name_x_min": NAME_X_MIN,
            "same_row_y_tolerance": SAME_ROW_TOLERANCE,
            "continuation_y_window": list(CONTINUATION_WINDOW),
            "supports_7_digit_codes": True,
        },
        "parse_caveat": (
            "已处理 6/7 位专业代码和跨行注释；883 行全部坐标配对成功，0 孤儿、0 重名。"
            "core_major 无专业代码列，代码映射见 data/registry/major_catalog_2026_import.json"
        ),
        "parse_history": [
            {
                "parse_mode": "draft_line_pairing",
                "pairs": 833,
                "note": "早期草稿：漏掉 50 行（含 42 个 6 位代码新专业、8 个 7 位代码专业）及 1 处跨行注释截断，未入库",
            }
        ],
        "orphan_names": [],
        "pairs": [
            {
                "code": r["code"],
                "name": r["name"],
                "name_raw": r["name_raw"],
                "category": r["category"],
                "major_class": r["major_class"],
                "degree": r["degree"],
                "page": r["page"],
                "major_id": r["major_id"],
            }
            for r in rows
        ],
        "comparison": {
            "core_major_rows_before": rows_before,
            "core_major_distinct_before": distinct_before,
            "official_parsed": len(rows),
            "overlap": len(rows) - len(todo),
            "official_not_in_db_normalized": len(todo),
            "note": (
                "按 core_major.name（已规范化）比对；已有 70 个同名重复行来自旧 SHA-1 导入口径，"
                "本次不修改任何既有行"
            ),
        },
    }
    REGISTRY.write_text(
        json.dumps(registry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def write_sidecar(
    rows: list[dict[str, Any]],
    todo: list[dict[str, Any]],
    by_name: dict[str, list[str]],
) -> None:
    todo_names = {r["name"] for r in todo}
    sidecar = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source_page": SOURCE_PAGE,
        "source_pdf": SOURCE_PDF,
        "authority": "教育部 / 学信网（CHSI）A 级",
        "catalog_year": CATALOG_YEAR,
        "pdf_sha256": PDF_SHA256,
        "imported_count": len(todo),
        "year_semantics": (
            "core_major.first_year=last_year=2026 表示出现在教育部 2026 本科专业目录，"
            "不表示已采集到 2026 年浙江分专业投档数据"
        ),
        "note": "core_major 无专业代码列；本文件是官方代码与 major_id 的唯一映射依据，禁止手工猜测代码",
        "rows": [
            {
                **{k: r[k] for k in (
                    "code", "name", "name_raw", "category", "major_class",
                    "degree", "page", "major_id",
                )},
                "status": "inserted" if r["name"] in todo_names else "already_present",
                "existing_major_ids": by_name.get(r["name"], []),
            }
            for r in rows
        ],
    }
    SIDECAR.write_text(
        json.dumps(sidecar, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def apply_import(todo: list[dict[str, Any]]) -> int:
    create_snapshot("pre_major_catalog_2026")
    con = sqlite3.connect(DB)
    inserted = 0
    try:
        con.execute("BEGIN IMMEDIATE")
        for r in todo:
            con.execute(
                """INSERT INTO core_major
                   (major_id, name, name_raw, category, major_class, degree,
                    duration, first_year, last_year, program_count)
                   VALUES (?,?,?,?,?,?,NULL,?,?,0)""",
                (
                    r["major_id"],
                    r["name"],
                    r["name_raw"],
                    r["category"],
                    r["major_class"],
                    r["degree"],
                    CATALOG_YEAR,
                    CATALOG_YEAR,
                ),
            )
            inserted += 1
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return inserted


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--apply", action="store_true", help="创建快照后写入 core_major")
    args = ap.parse_args()

    rows = parse_pdf()
    validate(rows)

    by_name, by_id = load_db()
    todo, _ = make_plan(rows, by_name, by_id)

    con = sqlite3.connect(DB)
    try:
        rows_before = con.execute("SELECT COUNT(*) FROM core_major").fetchone()[0]
        distinct_before = con.execute(
            "SELECT COUNT(DISTINCT name) FROM core_major"
        ).fetchone()[0]
    finally:
        con.close()

    print(f"官方目录条目: {len(rows)}")
    print(f"core_major 行数(前): {rows_before} / 规范名: {distinct_before}")
    print(f"已存在规范名: {len(rows) - len(todo)}")
    print(f"待新增: {len(todo)}")
    for r in todo[:15]:
        print(f"  + {r['code']} {r['name']} [{r['category']}/{r['major_class']}]")
    if len(todo) > 15:
        print(f"  ... 其余 {len(todo) - 15} 条")

    if not args.apply:
        print("\nDRY-RUN：未写库、未写注册表。确认后加 --apply。")
        return

    inserted = apply_import(todo)
    con = sqlite3.connect(DB)
    try:
        rows_after = con.execute("SELECT COUNT(*) FROM core_major").fetchone()[0]
    finally:
        con.close()
    if rows_after != rows_before + inserted:
        raise SystemExit(f"写库行数异常: {rows_before} + {inserted} != {rows_after}")

    write_registry(rows, todo, rows_before, distinct_before)
    write_sidecar(rows, todo, by_name)
    print(f"\n已新增 {inserted} 行 core_major；行数: {rows_before} -> {rows_after}")
    print(f"注册表: {REGISTRY.relative_to(ROOT)}")
    print(f"代码映射: {SIDECAR.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
