"""Official 2026 major-catalog resolver used by plan ingestion.

G-06 plan tables store professional names, not major_id. When a future plan
mentions a catalog-only major (for example 智能建造 or 资源环境审计), this
module resolves it to the exact core_major row created from the MoE catalog.
It never invents a code and never writes to the database.

Usage:
    from catalog_major_map import resolve, preflight

    hit = resolve("资源环境审计")       # -> dict with code/major_id/status
    findings = preflight(items, con)    # -> list of dict, read-only
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from normalize import normalize_major_key  # noqa: E402

SIDECAR = ROOT / "data" / "registry" / "major_catalog_2026_import.json"
_CACHE: dict[str, dict[str, dict[str, Any]]] | None = None


def canonical(name: str | None) -> str:
    """Strip all trailing parenthetical directions."""
    s = name or ""
    while True:
        nxt = normalize_major_key(s)
        if nxt == s:
            return s
        s = nxt


def _load() -> dict[str, dict[str, Any]]:
    global _CACHE
    if _CACHE is None:
        rows = json.loads(SIDECAR.read_text(encoding="utf-8"))["rows"]
        _CACHE = {row["name"]: row for row in rows}
    return _CACHE


def reload() -> None:
    """Force a re-read after the catalog registry is regenerated."""
    global _CACHE
    _CACHE = None


def resolve(name: str | None) -> dict[str, Any] | None:
    """Resolve an enrollment name to an official catalog row, or None."""
    return _load().get(canonical(name))


def major_id_for(name: str | None) -> str | None:
    hit = resolve(name)
    return hit["major_id"] if hit else None


def preflight(items: Iterable[dict[str, Any]], con: sqlite3.Connection | None = None) -> list[dict[str, Any]]:
    """Report catalog matches for plan items without changing any table.

    When ``con`` is supplied, also verifies the resolved major_id exists in
    core_major and whether it already has a core_program row.
    """
    findings: list[dict[str, Any]] = []
    for item in items:
        name = item.get("major_name") or item.get("name")
        hit = resolve(name)
        if not hit:
            continue
        row: dict[str, Any] = {
            "major_name": name,
            "canonical": canonical(name),
            "code": hit["code"],
            "major_id": hit["major_id"],
            "status_in_last_import": hit.get("status"),
            "category": hit.get("category"),
            "major_class": hit.get("major_class"),
        }
        if con is not None:
            row["major_exists"] = bool(
                con.execute("SELECT 1 FROM core_major WHERE major_id=?", (hit["major_id"],)).fetchone()
            )
            row["program_count"] = con.execute(
                "SELECT COUNT(*) FROM core_program WHERE major_id=?", (hit["major_id"],)
            ).fetchone()[0]
        findings.append(row)
    return findings


def scan_g06_items(db_path: Path | None = None) -> dict[str, Any]:
    """Read-only summary of G-06 items that match the official catalog."""
    path = db_path or (ROOT / "data" / "gaokao.db")
    uri = f"file:{path.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        items = [
            {"major_name": r[0]}
            for r in con.execute("SELECT major_name FROM g06_plan_item")
        ]
        findings = preflight(items, con)
        return {
            "g06_items": len(items),
            "catalog_matches": len(findings),
            "catalog_only_matches": sum(
                1 for f in findings if f.get("status_in_last_import") == "inserted"
            ),
            "with_existing_program": sum(1 for f in findings if f.get("program_count", 0) > 0),
            "samples": findings[:20],
        }
    finally:
        con.close()


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--scan-db", action="store_true", help="只读扫描 g06_plan_item")
    ap.add_argument("--name", help="解析单个专业名")
    args = ap.parse_args()
    if args.name:
        print(json.dumps(resolve(args.name), ensure_ascii=False, indent=2))
        return
    if args.scan_db:
        print(json.dumps(scan_g06_items(), ensure_ascii=False, indent=2))
        return
    ap.print_help()


if __name__ == "__main__":
    main()
