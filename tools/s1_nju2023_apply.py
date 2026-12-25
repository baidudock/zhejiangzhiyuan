#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""S1 南京大学 2023 further_study_rate 55.42 本科生 单行受保护入库（2026-12-25）。

背景：工作区《陈旧拒收候选研判_2026-12-21.md》#3「南京大学 2023 further_study_rate 55.42
本科生」已由用户打勾 ✅（建议放行）。原件回读 `data/employment/reports/南京大学_2023.txt`：
「2023 届本科毕业生深造率达 67.78%，其中境内升学率达 55.42%」——境内升学语义正确、
层次标签紧贴数值、校方 xxgk 原件（xxgk.nju.edu.cn），A 层同键无值。

口径：本值无统计截止声明（报告全文无「截止/12月31/年终」字样），按 G-19 方案 B
（文档 57 §3 / 台账 caliber_charter_revision）以「离校快照（无截止声明）」标注身份入库，
note 加 [CALIBER_TAG:离校快照(无截止声明)]，展示层见 caliber_tag 自动显著标注。

合规：
  - source_url 为校方 *.edu.cn 原件页，不在 disc_urls（41 个就业网入口），不触 BB62/BB63；
  - 只写 ref_employment_metric，不动 employment_report_status（保留采集台账结案事实）；
  - BB95 要求文档 42 行数与活库一致：apply 前先同步 516→517。

铁律：快照先行 → --dry-run 只出 diff → --apply 前置逻辑锁 + 事务写入 + 读回 + 双守卫
（healthcheck --strict + data_authority_audit --strict），任一步失败自动从快照回滚。

用法：
  python tools/db_snapshot.py create s1_nju2023_pre_apply
  python tools/s1_nju2023_apply.py --dry-run
  python tools/s1_nju2023_apply.py --apply --snapshot <快照.db>
  python tools/s1_nju2023_apply.py --rollback --snapshot <快照.db>
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
REPORT = ROOT / "data" / "employment" / "s1_nju2023_applied_20261225.json"

EXPECTED_BEFORE_COUNT = 516
EXPECTED_AFTER_COUNT = 517

NJU23 = "https://xxgk.nju.edu.cn/1c/8f/c16401a728207/page.htm"

ROWS = [
    {
        "key": "S1",
        "school_id": "S4132010284",
        "school_name": "南京大学",
        "metric_code": "further_study_rate",
        "grad_year": 2023,
        "level_scope": "本科生",
        "value_num": 55.42,
        "unit": "%",
        "source_type": "official_school",
        "source_title": "南京大学2023届毕业生就业质量报告",
        "source_url": NJU23,
        "confidence": "high",
        "note": (
            "[CALIBER_TAG:离校快照(无截止声明)] [G-19 方案B 带标注放行 2026-12-25 · S1] "
            "原文「2023届本科毕业生深造率达67.78%，其中境内升学率达55.42%，"
            "本科境内升学毕业生中“双一流”建设高校深造人数占比97.59%」（境内升学语义正确、"
            "与深造合计67.78 区分清楚）；层次标签紧贴数值（本科生）；报告全文无统计截止声明，"
            "按 G-19 方案 B 以离校快照标注身份入库。同段误抽 67.78（深造合计）不采。"
            "原件 " + NJU23 + "；依据：陈旧拒收候选研判 #3 ✅ 建议放行 + 文档 57 §3。"
        ),
    },
]


def sha(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def logical_state(db: Path) -> dict:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT count(*) FROM ref_employment_metric").fetchone()[0]
        maxid = con.execute("SELECT max(metric_id) FROM ref_employment_metric").fetchone()[0]
        existing = []
        for x in ROWS:
            n = con.execute(
                "SELECT count(*) FROM ref_employment_metric WHERE school_id=? "
                "AND metric_code=? AND grad_year=? AND coalesce(level_scope,'')=?",
                (x["school_id"], x["metric_code"], x["grad_year"], x["level_scope"]),
            ).fetchone()[0]
            existing.append({"key": x["key"], "dup": n})
        return {"rows": rows, "max_metric_id": maxid, "existing": existing}
    finally:
        con.close()


def preflight(db: Path) -> list[str]:
    errs = []
    st = logical_state(db)
    if st["rows"] != EXPECTED_BEFORE_COUNT:
        errs.append(f"行数非预期 {EXPECTED_BEFORE_COUNT}（实得 {st['rows']}），可能有并行写入")
    for e in st["existing"]:
        if e["dup"] != 0:
            errs.append(f"业务键 {e['key']} 已存在（dup={e['dup']}），拒绝重复插入")
    # BB62/BB63：source_url 不得落在 disc_urls
    statuses = json.loads(
        (ROOT / "data" / "employment" / "employment_report_status.json").read_text(encoding="utf-8")
    )
    disc = set()
    for s in statuses:
        if s.get("source_type") == "career_nav_discover":
            for u in (s.get("official_url"), s.get("pdf_url")):
                if u:
                    disc.add(u)
    for x in ROWS:
        if x["source_url"] in disc:
            errs.append(f"{x['key']} URL 落在 disc_urls，会触 BB62/BB63：{x['source_url']}")
    # 权威主机白名单
    reg = (ROOT / "data" / "registry" / "authority_sources.csv").read_text(encoding="utf-8-sig")
    if "*.edu.cn" not in reg:
        errs.append("权威主机白名单缺 *.edu.cn")
    # BB95：文档 42 行数须已同步为 517
    doc42 = (ROOT / "docs" / "架构设计" / "42-数据库信息清单.md").read_text(encoding="utf-8")
    if "| `ref_employment_metric` | 517 |" not in doc42:
        errs.append("文档 42 的 ref_employment_metric 行数未同步为 517（BB95 会失败）")
    return errs


def run_gates() -> list[dict]:
    out = []
    for name, tool in (
        ("healthcheck_strict", "healthcheck.py"),
        ("authority_audit_strict", "data_authority_audit.py"),
    ):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / tool), "--strict"],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=900,
        )
        tail = (proc.stdout or proc.stderr or "").strip().splitlines()[-6:]
        out.append(
            {"check": name, "rc": proc.returncode, "pass": proc.returncode == 0, "tail": tail}
        )
    return out


def rollback(db: Path, snapshot: Path) -> dict:
    for suffix in ("-wal", "-shm"):
        p = Path(str(db) + suffix)
        if p.exists():
            p.unlink()
    expected = sha(snapshot)
    db.write_bytes(snapshot.read_bytes())
    for suffix in ("-wal", "-shm"):
        p = Path(str(db) + suffix)
        if p.exists():
            p.unlink()
    restored = sha(db)
    return {
        "snapshot": str(snapshot),
        "expected_sha": expected,
        "restored_sha": restored,
        "pass": restored == expected,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--rollback", action="store_true")
    ap.add_argument("--snapshot", default="")
    args = ap.parse_args()
    if sum((args.dry_run, args.apply, args.rollback)) != 1:
        ap.error("必须显式指定 --dry-run / --apply / --rollback 之一")

    if args.rollback:
        if not args.snapshot:
            ap.error("--rollback 需 --snapshot")
        rb = rollback(DB, Path(args.snapshot))
        print("已回滚：", json.dumps(rb, ensure_ascii=False))
        return 0 if rb["pass"] else 1

    errs = preflight(DB)
    st = logical_state(DB)
    base_id = st["max_metric_id"] or 0
    plan_rows = [{**x, "metric_id": base_id + 1 + i} for i, x in enumerate(ROWS)]
    plan = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "apply" if args.apply else "dry-run",
        "state_before": st,
        "preflight_errors": errs,
        "insert": plan_rows,
        "expected_rows_before": EXPECTED_BEFORE_COUNT,
        "expected_rows_after": EXPECTED_AFTER_COUNT,
        "gates": [],
        "readback": [],
        "applied": False,
    }
    print(f"前置校验：{'PASS' if not errs else 'FAIL ' + str(errs)}")
    for r in plan_rows:
        print(
            f"  计划新增 metric_id={r['metric_id']} [{r['key']}] {r['school_name']} "
            f"{r['grad_year']} {r['level_scope']} {r['metric_code']}={r['value_num']}"
        )
    if errs:
        return 1
    if not args.apply:
        print("[干跑] 未写入。确认后先做快照，再加 --apply --snapshot <快照.db>。")
        return 0

    snap = Path(args.snapshot)
    if not snap.exists():
        print(f"快照不存在：{snap}", file=sys.stderr)
        return 2
    snap_sha = sha(snap)
    con = sqlite3.connect(DB)
    try:
        for r in plan_rows:
            cur = con.execute(
                "INSERT INTO ref_employment_metric "
                "(metric_id, school_id, metric_code, grad_year, level_scope, value_num, "
                " unit, source_type, source_title, source_url, confidence, note) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    r["metric_id"],
                    r["school_id"],
                    r["metric_code"],
                    r["grad_year"],
                    r["level_scope"],
                    r["value_num"],
                    r["unit"],
                    r["source_type"],
                    r["source_title"],
                    r["source_url"],
                    r["confidence"],
                    r["note"],
                ),
            )
            if cur.rowcount != 1:
                raise RuntimeError(f"插入 {r['key']} 失败")
        con.commit()
        ids = [r["metric_id"] for r in plan_rows]
        ph = ",".join("?" for _ in ids)
        rb = con.execute(
            f"SELECT metric_id, school_id, metric_code, grad_year, level_scope, value_num, "
            f"source_url, coalesce(note,'') FROM ref_employment_metric "
            f"WHERE metric_id IN ({ph}) ORDER BY metric_id",
            ids,
        ).fetchall()
        after = con.execute("SELECT count(*) FROM ref_employment_metric").fetchone()[0]
        plan["readback"] = [
            {
                "metric_id": r[0],
                "school_id": r[1],
                "metric_code": r[2],
                "grad_year": r[3],
                "level_scope": r[4],
                "value_num": r[5],
                "source_url": r[6],
                "has_g19_note": "[G-19 方案B 带标注放行" in r[7],
            }
            for r in rb
        ]
        expect_vals = sorted(
            (r["school_id"], r["metric_code"], r["grad_year"], r["level_scope"], r["value_num"])
            for r in plan_rows
        )
        got_vals = sorted(
            (r["school_id"], r["metric_code"], r["grad_year"], r["level_scope"], r["value_num"])
            for r in plan["readback"]
        )
        ok_readback = (
            after == EXPECTED_AFTER_COUNT
            and len(rb) == len(ROWS)
            and all(x["has_g19_note"] for x in plan["readback"])
            and expect_vals == got_vals
        )
        plan["state_after"] = {"rows": after, "readback_ok": ok_readback}
        print(f"读回：行数 {st['rows']} → {after}；{len(rb)} 行全部带方案B注记 = {ok_readback}")
        plan["applied"] = True
        plan["snapshot"] = str(snap)
        plan["snapshot_sha256"] = sha(snap)
        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        con.close()
        print(f"写入失败：{exc}，从快照回滚…", file=sys.stderr)
        rb = rollback(DB, snap)
        plan["rollback"] = rb
        REPORT.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
        return 1
    con.close()

    gates = run_gates()
    plan["gates"] = gates
    all_green = all(g["pass"] for g in gates)
    for g in gates:
        print(f"守卫 {g['check']}: {'PASS' if g['pass'] else 'FAIL'} (rc={g['rc']})")
    if not (plan["state_after"]["readback_ok"] and all_green):
        print("读回或双守卫未通过，从快照回滚…", file=sys.stderr)
        rb = rollback(DB, snap)
        plan["rollback"] = rb
        REPORT.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
        return 1

    plan["applied"] = True
    plan["snapshot"] = str(snap)
    plan["snapshot_sha256"] = snap_sha
    REPORT.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"写库成功，报告已写入 {REPORT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
