#!/usr/bin/env python3
"""Regression tests for the non-catalog major registry and its audit integration."""
from __future__ import annotations

import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "data" / "registry" / "non_catalog_major_registry.json"
AUDIT = ROOT / "data" / "audit" / "major_catalog_2026_name_audit.json"

PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label}")


def main() -> None:
    reg = json.loads(REGISTRY.read_text(encoding="utf-8"))
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    names = reg["names"]

    ok(reg["total"] == 827, f"注册表 827 项（实得 {reg['total']}）")
    ok(len({r["name"] for r in names}) == len(names), "注册表名称唯一")
    ok(reg["classification_counts"].get("typo_candidate", 0) == 0, "无未归类疑似错字")
    ok(reg["rule"].startswith("只用于解释"), "注册表明确禁止据此造数")

    manual = [r for r in names if r["classification_source"] == "manual_override"]
    ok(len(manual) == 25, f"人工复核覆写 25 项（实得 {len(manual)}）")
    ok(
        {r["classification"] for r in manual}
        == {"parse_artifact", "non_major_unit", "military_special", "vocational_naming"},
        "覆写覆盖解析噪声/院系/军队/职业本科四类",
    )

    audit_names = {r["name"] for r in audit["non_official_all"]}
    ok({r["name"] for r in names} == audit_names, "注册表与审计台账名称集合一致")
    by_name = {r["name"]: r["classification"] for r in names}
    ok(
        all(
            r["classification"] == by_name[r["name"]]
            for r in audit["non_official_all"]
        ),
        "审计分类与注册表一致",
    )
    ok(audit["summary"]["registry_overrides"] == 827, "审计全额消费注册表分类")
    ok(audit["summary"]["typo_candidates"] == 0, "审计不再产出假阳性错字")
    ok(
        by_name.get("密码工程") == "military_special"
        and by_name.get("机械设计制造及自动化") == "vocational_naming"
        and by_name.get("理工学院") == "non_major_unit",
        "典型样例分类正确",
    )

    print(f"\nnon_catalog_registry: PASS {PASS} FAIL {FAIL}")
    if FAIL:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
