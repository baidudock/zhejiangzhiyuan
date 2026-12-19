"""把挂在**已归并旧院校记录**上的数据行迁到 canonical 院校。

问题：
    `core_school` 里有 79 条 `merged_into` 非空的旧记录（SX00xxx）。
    视图与应用层一律按 canonical school_id 取数（`JOIN core_school s ON
    s.school_id = x.school_id`），于是**挂在这些旧记录上的数据行永远取不到**。
    实测有 70 行落在 10 张表上：

        school_charter          12   2025 章程正文（canonical 侧只有 2026）
        charter_scoped_clause    7   章程专业级子句（如性别限制）
        school_location         10   办学地点
        school_fee_range         9   学费
        school_physical_rule     4   校级体检限制
        ref_school_metric        9   校级指标
        ref_major_metric         6   专业级指标
        ref_discipline_eval      6   学科评估
        g06_plan_source          2   G-06 计划来源
        g06_plan_item            5   G-06 分专业计划

    例：郑州铁路职业技术大学的「只招男生专业」限制（charter_scoped_clause 7 行）
    全部挂在旧记录上 → 该校的性别限制条款对家长完全不可见。

做法：
    只改 `school_id`（SX00xxx → canonical），**不动任何业务字段**：
    · `school_name` 保留**历史原名**——canonical 学校上已有的 2025 章程行
      本来就保留旧名（山东科技职业大学 / 2025 行 school_name=山东科技职业学院），
      保持一致。
    · `school_physical_rule.rule_id` 内嵌 school_id（`S-{sid}-{cond}-{clause_id}`），
      必须同步重生成。
    · 已归并的 core_school 记录**保留**（AW03 要求它们有别名；官网决策台账按记录存）。

冲突处理：
    迁移前逐行比对 canonical 侧同业务键：
      · canonical 无同键行 → 迁移
      · 有同键行且各字段完全相同 → **跳过**（不删、不覆盖），记入报告
      · 有同键行但字段不同 → **跳过**并单独列出（需人工判断，不自动决定）
    本脚本**不删除任何行**。

用法：
    python tools/migrate_merged_school_rows_20261217.py            # 干跑
    python tools/migrate_merged_school_rows_20261217.py --apply    # 写入
    python tools/migrate_merged_school_rows_20261217.py --report <path>
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
DEFAULT_REPORT = ROOT / "data" / "audit" / "merged_school_rows_migration_20261217.json"

# 表 → (业务键列, 比对列)
SPEC: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "school_charter": (
        ("source", "source_id"),
        ("year", "school_name", "match_type", "source_url", "content_sha1",
         "text_len", "clause_count", "parse_status", "local_path"),
    ),
    "charter_scoped_clause": (
        ("charter_id", "category", "subject", "operator", "value", "scope"),
        ("raw_text", "school_id"),
    ),
    "school_location": (
        ("year",),
        ("province", "city", "campus_name", "raw"),
    ),
    "school_fee_range": (
        ("year",),
        ("tuition_lo", "tuition_hi", "n_amounts", "n_dropped", "source"),
    ),
    "school_physical_rule": (
        ("charter_year", "condition_key"),
        ("severity", "major_list", "clause_id", "raw_text", "source",
         "threshold_min", "threshold_max"),
    ),
    "ref_school_metric": (
        ("metric_key", "year"),
        ("metric_name", "value_num", "value_text", "unit", "source", "confidence"),
    ),
    "ref_major_metric": (
        ("metric_key", "year", "major_id"),
        ("metric_name", "value_num", "value_text", "unit", "source", "confidence"),
    ),
    "ref_discipline_eval": (
        ("eval_round", "discipline_name", "school_name_raw"),
        ("discipline_code", "grade", "source", "confidence"),
    ),
    "g06_plan_source": (
        ("year", "charter_url"),
        ("school_name", "topic_url", "plan_type", "local_path", "sha256",
         "header", "item_count", "parse_status", "fetched_at"),
    ),
    "g06_plan_item": (
        ("source_id", "major_name", "category", "plan_type"),
        ("year", "batch", "plan_count", "duration", "tuition", "subject_req",
         "remark", "raw_snippet", "school_name"),
    ),
}

# rule_id 内嵌 school_id，需同步重生成
RULE_ID_TABLES = {"school_physical_rule"}


def merged_map(con: sqlite3.Connection) -> dict[str, str]:
    return {r[0]: r[1] for r in con.execute(
        "SELECT school_id, merged_into FROM core_school"
        " WHERE merged_into IS NOT NULL AND merged_into <> ''")}


def _same(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, float) or isinstance(b, float):
        try:
            return abs(float(a) - float(b)) < 1e-9
        except (TypeError, ValueError):
            return str(a) == str(b)
    return str(a) == str(b)


def plan_table(con: sqlite3.Connection, table: str, merged: dict[str, str]) -> dict:
    """逐行给出迁移决策（只读）。"""
    keycols, valcols = SPEC[table]
    ph = ",".join("?" * len(merged))
    rows = con.execute(
        "SELECT * FROM %s WHERE school_id IN (%s)" % (table, ph), list(merged)).fetchall()
    decisions: list[dict] = []
    for r in rows:
        old = r["school_id"]
        can = merged[old]
        where = " AND ".join('"%s"=?' % c for c in keycols)
        cand = con.execute(
            "SELECT * FROM %s WHERE school_id=? AND %s" % (table, where),
            [can] + [r[c] for c in keycols]).fetchall()
        item = {"table": table, "from_school_id": old, "to_school_id": can,
                "key": {c: r[c] for c in keycols}}
        if not cand:
            item["decision"] = "move"
        else:
            c0 = cand[0]
            diffs = [f"{c}: 旧={r[c]!r} 新={c0[c]!r}" for c in valcols
                     if not _same(r[c], c0[c])]
            item["diff"] = diffs
            item["decision"] = "skip_identical" if not diffs else "skip_conflict"
        if table in RULE_ID_TABLES:
            item["new_rule_id"] = "S-%s-%s-%s" % (can, r["condition_key"], r["clause_id"])
            item["old_rule_id"] = r["rule_id"]
        decisions.append(item)
    counts = {}
    for d in decisions:
        counts[d["decision"]] = counts.get(d["decision"], 0) + 1
    return {"table": table, "total": len(decisions), "counts": counts,
            "decisions": decisions}


def apply_table(con: sqlite3.Connection, table: str, decisions: list[dict]) -> int:
    n = 0
    for d in decisions:
        if d["decision"] != "move":
            continue
        if table in RULE_ID_TABLES:
            # 必须按**旧 rule_id** 定位单行：同一旧院校有多条规则时，
            # 用 `WHERE school_id=?` 会一次命中多行并写成同一个 rule_id → UNIQUE 冲突。
            con.execute("UPDATE %s SET school_id=?, rule_id=? WHERE rule_id=?"
                        % table,
                        (d["to_school_id"], d["new_rule_id"], d["old_rule_id"]))
        else:
            con.execute("UPDATE %s SET school_id=? WHERE school_id=?" % table,
                        (d["to_school_id"], d["from_school_id"]))
        n += 1
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--report", default=str(DEFAULT_REPORT))
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    merged = merged_map(con)

    plans = [plan_table(con, t, merged) for t in SPEC]
    total_move = sum(p["counts"].get("move", 0) for p in plans)
    total_skip_same = sum(p["counts"].get("skip_identical", 0) for p in plans)
    total_conflict = sum(p["counts"].get("skip_conflict", 0) for p in plans)

    print(f"已归并旧记录 {len(merged)} 条")
    for p in plans:
        c = p["counts"]
        print("  %-24s 共 %3d 行 → 迁移 %3d / 跳过(相同) %d / 跳过(冲突) %d"
              % (p["table"], p["total"], c.get("move", 0),
                 c.get("skip_identical", 0), c.get("skip_conflict", 0)))
    print(f"\n合计：待迁移 {total_move} / 跳过(相同) {total_skip_same} / 跳过(冲突) {total_conflict}")

    if total_conflict:
        print("\n⚠ 存在冲突行，已全部排除在迁移之外（需人工判断）：")
        for p in plans:
            for d in p["decisions"]:
                if d["decision"] == "skip_conflict":
                    print("   ", p["table"], d["from_school_id"], "→", d["to_school_id"],
                          d["key"], d["diff"])

    if not args.apply:
        print("\n[干跑] 未写入。加 --apply 执行。")
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps({
            "generated_at": "2026-12-17", "mode": "dry_run",
            "merged_records": len(merged), "plans": plans}, ensure_ascii=False, indent=1),
            encoding="utf-8")
        print("报告已写入", args.report)
        con.close()
        return 0

    try:
        con.execute("BEGIN")
        moved = {p["table"]: apply_table(con, p["table"], p["decisions"]) for p in plans}
        con.commit()
    except Exception:
        con.rollback()
        raise

    # 读回验收
    print("\n读回验收（各表残留旧记录行数应为 0）：")
    ok = True
    for t in SPEC:
        n = con.execute("SELECT COUNT(*) FROM %s WHERE school_id IN (%s)"
                        % (t, ",".join("?" * len(merged))), list(merged)).fetchone()[0]
        flag = "通过" if n == 0 else "失败"
        if n:
            ok = False
        print("   [%s] %-24s 残留 %d 行（迁移 %d 行）"
              % (flag, t, n, moved.get(t, 0)))

    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    Path(args.report).write_text(json.dumps({
        "generated_at": "2026-12-17", "mode": "applied",
        "merged_records": len(merged), "moved": moved,
        "plans": plans}, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\n报告已写入", args.report)
    con.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
