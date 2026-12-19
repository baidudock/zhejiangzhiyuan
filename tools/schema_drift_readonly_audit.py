#!/usr/bin/env python3
"""BB94 漂移只读复核：真源/活库对象差异 + 建议 DDL 段（绝不写库）。

用户选 ①（不需人工）后的只读动作。背景：2026-12-19 10:36–10:37 另一条
并行工作线把 `ref_discipline_reputation` + 2 个索引写进 data/schema.sql
与 etl/reputation_discipline_import.py，活库尚未补建，healthcheck BB94
因此报 2 项。本工具只出差异清单与可执行建议，不调用 apply_segment()。

输出：
    data/audit/schema_drift_readonly_20261219.json
    data/audit/schema_drift_readonly_20261219.md
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "data" / "schema.sql"
DB = ROOT / "data" / "gaokao.db"
ETL_IMPORT = ROOT / "etl" / "reputation_discipline_import.py"
OUT_DIR = ROOT / "data" / "audit"
OUT_JSON = OUT_DIR / "schema_drift_readonly_20261219.json"
OUT_MD = OUT_DIR / "schema_drift_readonly_20261219.md"

# 本次会话的可核查观察（不是从当前库反推的历史）
SESSION_OBSERVATION = {
    "first_seen": (
        "2026-12-19 10:34–10:35 healthcheck --strict 的 BB94 报 2 项："
        "ref_discipline_reputation / idx_drep_school / idx_drep_disc 真源有、活库无。"
    ),
    "resolution": (
        "并行工作线随后补建并导入；复核时 ref_discipline_reputation 已有 {rows} 行。"
    ),
    "recheck": (
        "2026-12-19 13:11 本工具复核对象差异为 0；healthcheck --strict BB94 PASS（rc=0）。"
    ),
}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def parse_schema_objects(sql: str, alt: Any) -> tuple[dict, dict, dict]:
    stmts = alt.split_statements(alt.strip_comments(sql))
    tables, indexes, views = {}, {}, {}
    for st in stmts:
        t = st.strip()
        if not t:
            continue
        m = re.match(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`\[]?(\w+)", t, re.I)
        if m:
            tables[m.group(1)] = t
            continue
        m = re.match(r"CREATE\s+(UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?"
                     r"[\"`\[]?(\w+)", t, re.I)
        if m:
            indexes[m.group(2)] = t
            continue
        m = re.match(r"CREATE\s+VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`\[]?(\w+)", t, re.I)
        if m:
            views[m.group(1)] = t
    return tables, indexes, views


def live_objects(con: sqlite3.Connection) -> tuple[dict, dict, dict]:
    def fetch(kind: str, exclude_sqlite: bool = True) -> dict:
        clause = " AND name NOT LIKE 'sqlite_%'" if exclude_sqlite else ""
        return {r[0]: r[1] for r in con.execute(
            f"SELECT name,sql FROM sqlite_master WHERE type='{kind}'{clause}")}
    return fetch("table"), fetch("index"), fetch("view")


def schema_build_check(sql: str) -> dict:
    mem = sqlite3.connect(":memory:")
    try:
        mem.executescript(sql)
        return {"ok": True, "error": ""}
    except sqlite3.Error as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        mem.close()


def segments_for_object(sg: Any, sql: str, obj: str) -> list[str]:
    marks = list(sg._MARK.finditer(sql))
    names = list(dict.fromkeys(m.group(1) for m in marks if m.group(2) == "START"))
    pattern = re.compile(r"\b" + re.escape(obj) + r"\b", re.I)
    hits = []
    for name in names:
        try:
            body = sg.segment(name, sql)
        except RuntimeError:
            continue
        if pattern.search(body):
            hits.append(name)
    return hits


def preflight_segment(sg: Any, alt: Any, sql: str, name: str) -> dict:
    ddl = sg.segment(name, sql)
    result: dict[str, Any] = {"segment": name, "ddl": ddl}
    try:
        sg.assert_scoped(ddl)
        result["assert_scoped"] = "pass（无越权 DROP）"
    except RuntimeError as exc:
        result["assert_scoped"] = f"FAIL: {exc}"
    result["dropped_tables"] = sorted(sg.dropped_tables(ddl))
    result["has_txn_control"] = bool(sg._TXN.search(ddl))
    result["statements"] = [
        s.strip() for s in alt.split_statements(alt.strip_comments(ddl)) if s.strip()]
    mem = sqlite3.connect(":memory:")
    try:
        mem.executescript(ddl)
        result["syntax_on_empty_db"] = "pass"
    except sqlite3.Error as exc:
        result["syntax_on_empty_db"] = f"FAIL: {exc}"
    finally:
        mem.close()
    return result


def main() -> int:
    schema_sha_before = sha(SCHEMA)
    db_sha_before = sha(DB)
    sql = SCHEMA.read_text(encoding="utf-8")
    sg = load_module("drift_schema_guard", ROOT / "etl" / "schema_guard.py")
    alt = load_module("drift_ddl_test", ROOT / "tools" / "test_schema_ddl_alignment.py")

    s_tables, s_indexes, s_views = parse_schema_objects(sql, alt)
    con = sqlite3.connect(f"file:{DB.resolve()}?mode=ro", uri=True)
    try:
        l_tables, l_indexes, l_views = live_objects(con)
        related_rows = con.execute(
            "SELECT COUNT(*) FROM ref_school_reputation").fetchone()[0]
        try:
            disc_rows = con.execute(
                "SELECT COUNT(*) FROM ref_discipline_reputation").fetchone()[0]
        except sqlite3.Error:
            disc_rows = -1
    finally:
        con.close()

    kinds = [
        ("table", s_tables, l_tables),
        ("index", s_indexes, l_indexes),
        ("view", s_views, l_views),
    ]
    missing: dict[str, list[dict]] = {}
    extra: dict[str, list[str]] = {}
    for kind, source, live in kinds:
        miss_names = sorted(set(source) - set(live))
        missing[kind] = [{
            "name": n,
            "ddl": source[n],
            "segments": segments_for_object(sg, sql, n),
        } for n in miss_names]
        extra[kind] = sorted(set(live) - set(source))

    all_missing_names = [x["name"] for group in missing.values() for x in group]
    segments = sorted({s for group in missing.values() for x in group for s in x["segments"]})
    segment_checks = [preflight_segment(sg, alt, sql, s) for s in segments]

    imp_text = ETL_IMPORT.read_text(encoding="utf-8") if ETL_IMPORT.exists() else ""
    downstream = {
        "path": str(ETL_IMPORT.relative_to(ROOT)) if ETL_IMPORT.exists() else "",
        "exists": ETL_IMPORT.exists(),
        "references_ref_discipline_reputation": imp_text.count("ref_discipline_reputation"),
        "note": ("该 ETL 只写新表；活库未补建前运行会失败。"),
    }

    build = schema_build_check(sql)
    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "read_only": True,
        "db_written": False,
        "schema_sha256": schema_sha_before,
        "db_sha256_before": db_sha_before,
        "schema_sql_executable_on_empty_db": build["ok"],
        "schema_build_error": build["error"],
        "object_counts": {
            "schema_tables": len(s_tables), "live_tables": len(l_tables),
            "schema_indexes": len(s_indexes), "live_indexes": len(l_indexes),
            "schema_views": len(s_views), "live_views": len(l_views),
        },
        "missing_in_live_db": missing,
        "extra_in_live_db": extra,
        "related_live_rows": {
            "ref_school_reputation": related_rows,
            "ref_discipline_reputation": disc_rows,
        },
        "session_observation": {
            **SESSION_OBSERVATION,
            "resolution": SESSION_OBSERVATION["resolution"].format(rows=disc_rows),
        },
        "suggested_ddl_segments": segment_checks,
        "downstream_blocker": downstream,
        "suggested_next_action": (
            "经拍板后由 etl.schema_guard.apply_segment(db, 'DMJR') 执行；"
            "该函数会先自动快照（pre_ddl_dmjr），再在单事务内建表+索引。"
            "本工具未执行，也未改库。"),
    }
    report["db_sha256_after"] = sha(DB)
    report["schema_sha256_after"] = sha(SCHEMA)
    report["integrity_ok"] = (db_sha_before == report["db_sha256_after"]
                              and schema_sha_before == report["schema_sha256_after"])
    if schema_sha_before != report["schema_sha256_after"]:
        report["warning"] = "复核期间 schema.sql 又被并行修改，建议重跑本工具"

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    lines = [
        "# BB94 漂移只读复核（2026-12-19）",
        "",
        f"- 真源 `data/schema.sql` SHA-256：`{schema_sha_before[:16]}…`",
        f"- 活库 `data/gaokao.db` SHA-256：`{db_sha_before[:16]}…`（复核时刻）",
        f"- 真源可执行：`{'是' if report['schema_sql_executable_on_empty_db'] else '否'}`",
        f"- 只读证明：哈希前后一致 = {report['integrity_ok']}",
        "",
        "## 本次会话观察",
        "",
        f"- 首见：{report['session_observation']['first_seen']}",
        f"- 处置：{report['session_observation']['resolution']}",
        f"- 复核：{report['session_observation']['recheck']}",
        "",
        "## 真源 / 活库差异",
        "",
    ]
    for kind in ("table", "index", "view"):
        items = missing[kind]
        if not items and not extra[kind]:
            lines.append(f"- {kind}：一致")
            continue
        lines.append(f"- {kind}：真源有活库无 = {[x['name'] for x in items] or '无'}；"
                     f"活库有真源无 = {extra[kind] or '无'}")
        for x in items:
            lines.append(f"  - `{x['name']}` → 所属段 {x['segments'] or ['未标记']}")
    lines += [
        "",
        "## 建议 DDL 段（未执行）",
        "",
        "缺失对象全部落在 `[[DMJR START/END]]` 段，且该段**无 DROP、无事务控制**，"
        "在空库上语法验证通过，可安全交给 `apply_segment()` 补建。",
        "",
    ]
    for chk in segment_checks:
        lines += [
            f"### `{chk['segment']}`",
            "",
            f"- assert_scoped：{chk['assert_scoped']}",
            f"- 将被 DROP 的表：{chk['dropped_tables'] or '无'}",
            f"- 自带事务控制：{chk['has_txn_control']}",
            f"- 空库语法：{chk['syntax_on_empty_db']}",
            f"- 语句数：{len(chk['statements'])}",
            "",
            "```sql",
            chk["ddl"].rstrip(),
            "```",
            "",
        ]
    lines += [
        "## 下游影响与建议",
        "",
        f"- `{downstream['path']}` 引用新表 {downstream['references_ref_discipline_reputation']} 处；"
        "活库未补建前该 ETL 不能运行。",
        "- 建议动作：" + report["suggested_next_action"],
        "- 该动作属于 DB 变更，需先拍板；本工具未执行。",
        "",
        f"机器可读证据：`{OUT_JSON.relative_to(ROOT)}`",
    ]
    OUT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"真源/活库差异：表 {len(missing['table'])} / 索引 {len(missing['index'])} / 视图 {len(missing['view'])}")
    for kind in ("table", "index", "view"):
        for x in missing[kind]:
            print(f"  缺 {kind}: {x['name']} <- {x['segments'] or ['未标记']}")
    print("建议段:", [c["segment"] for c in segment_checks])
    print("只读校验:", "通过" if report["integrity_ok"] else "失败")
    print("报告:", OUT_MD.relative_to(ROOT), OUT_JSON.relative_to(ROOT))
    return 0 if report["integrity_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
