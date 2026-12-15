"""Regression tests for the Zhejiang exam-authority source ledger."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tools.zjzs_source_ledger import (  # noqa: E402
    OUT_CSV, OUT_JSON, build_ledger, load_batches, scan_project_urls,
)

passed = 0


def check(cond: bool, msg: str) -> None:
    global passed
    if not cond:
        raise AssertionError(msg)
    passed += 1


def main() -> int:
    ledger = build_ledger()
    records = ledger["records"]
    by_id = {r["source_id"]: r for r in records}

    check(len(records) >= 30, f"records too few: {len(records)}")
    check(len(by_id) == len(records), "duplicate source_id")
    check(ledger["counts"]["records"] == len(records), "bad counts.records")
    check(ledger["counts"]["excluded"] == 2, "bad excluded count")

    for r in records:
        for u in r["urls"]:
            check(u == "https://www.zjzs.net" or u.startswith("https://www.zjzs.net/"),
                  f"non-zjzs main URL in {r['source_id']}: {u}")
        if r["sha256"]:
            check(len(r["sha256"]) == 64, f"bad sha length: {r['source_id']}")

    observed = scan_project_urls()
    registered = {u for r in records for u in r["urls"]}
    check(not (observed - registered), f"unregistered URLs: {sorted(observed - registered)}")

    batches = load_batches()
    db_urls = {b["source_url"] for b in batches.values() if b.get("source_url") and "zjzs.net" in b["source_url"]}
    check(not (db_urls - registered), f"batch URLs missing: {sorted(db_urls - registered)}")

    key_hashes = {
        "ZJZS-REC-2026-D1": "0b51df836531ffed2b83eb824bd94a2d2febea01ccd8b8d0d0871cdcee7f45fd",
        "ZJZS-RANK-2026": "7097b4da1ecd5f9d378c1a8aad25b0e832acaa8d6a624309716277e50a9f924d",
        "ZJZS-RECALL-2025": "d4130977fb9f33d8426a1461fbef3cf016c3fa6e4d73e5791a706f6cff56204e",
    }
    for sid, digest in key_hashes.items():
        check(by_id[sid]["sha256"] == digest, f"wrong authoritative hash: {sid}")

    d1 = by_id["ZJZS-REC-2026-D1"]
    check(d1["structure"]["rows_ok"] == 18543, "2026 一段 ingested rows changed")
    check(d1["structure"]["raw_rows"] == 18546, "2026 一段 raw xls rows changed")

    rank26 = by_id["ZJZS-RANK-2026"]
    check(rank26["structure"]["pages"] == 4, "2026 rank PDF page count changed")
    check(rank26["structure"]["rows_ok"] == 428, "2026 rank rows changed")

    recall25 = by_id["ZJZS-RECALL-2025"]
    check(recall25["structure"]["pages"] == 415, "2025 recall PDF page count changed")

    d2 = by_id["ZJZS-REC-2026-D2"]
    check(d2["verification"] == "mismatch_db_local", "2026 二段 local/db mismatch no longer recorded")
    check(d2["db_sha256"] == "e427661c88e553d8d09c32b50465a3bfcf4c64eef12c0f4e5db1aa1779e456f5",
          "2026 二段 authoritative DB hash changed")

    check(OUT_JSON.is_file(), "ledger JSON missing")
    check(OUT_CSV.is_file(), "ledger CSV missing")
    print(f"{passed} PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
