#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""陈旧拒收 #4 广西大学 + #7 北京科技大学 两行受保护入库（2026-12-25，518→520）。

来源与拍板：
  - 用户 2026-12-25 选后续任务「1」拍板采纳：陈旧拒收候选研判 §6 结论 —— #4 广西大学 2024
    further_study_rate 19.22 全体（方案 B 离校快照 8/31 带标注放行）、#7 北京科技大学 2023
    graduation_rate 97.41 博士生（年终口径直接放行）。
  - 原件回读：
    #4 `data/employment/reports/广西大学_2024.txt` L304「毕业生总体升学人数2086人，升学率为20.28%。
       其中境内升学1977人，境内升学率为19.22%；境外留学109人，境外留学率为1.06%」；
       报告 L67/L84「截至2024年8月31日…本报告毕业去向落实率统计时间截至2024年8月31日」（唯一截止）；
       1977/10285=19.22%、2086/10285=20.28%、109/10285=1.06%、1977+109=2086 自洽。
    #7 `data/employment/reports/北京科技大学_2023.txt` L61「博士毕业生的毕业去向落实率为97.41%」；
       L45「无特殊时间节点说明的，均为截至2023年12月31日当天的数据」（年终）；
       层次标签紧贴数值，A 层同键无值（仅 2022 本科生 89.12，metric 483）。

合规：
  - 两条 source_url 均为校方 *.edu.cn 原件页，不在 disc_urls（41 个就业网入口），不触 BB62/BB63；
  - 只写 ref_employment_metric，不动 employment_report_status / gate log（采集台账结案事实保留）；
  - BB95：apply 前文档 42 行数须已同步 518→520。

铁律：快照先行 → --dry-run 只出 diff → --apply（前置逻辑锁 + 事务 + 读回）→ 双守卫
（healthcheck --strict + data_authority_audit --strict）；任一失败用 sqlite backup API
回滚活库并把文档 42 的 520 还原为 518（避免在线 uvicorn 连接下直接覆盖文件/删 WAL）。

用法：
  python tools/s4_s7_apply.py --dry-run
  python tools/s4_s7_apply.py --apply --snapshot data/snapshots/<snapshot>.db
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
DOC42 = ROOT / "docs" / "架构设计" / "42-数据库信息清单.md"
REPORT = ROOT / "data" / "employment" / "s4_s7_applied_20261225.json"

EXPECTED_BEFORE_COUNT = 518
EXPECTED_AFTER_COUNT = 520

GXU24 = "https://dwxwgk.gxu.edu.cn/info/1108/8590.htm"
USTB23 = ("http://xxgk.ustb.edu.cn/xinxigongkaimulu/jiaoxuezhiliang/"
          "gaoxiaobiyesheng/2024-12-11/5295.html")

ROWS = [
    {
        "key": "S4",
        "school_id": "S4145010593",
        "school_name": "广西大学",
        "metric_code": "further_study_rate",
        "grad_year": 2024,
        "level_scope": "全体",
        "value_num": 19.22,
        "unit": "%",
        "source_type": "official_school",
        "source_title": "广西大学2024届毕业生就业质量年度报告",
        "source_url": GXU24,
        "confidence": "high",
        "note": (
            "[CALIBER_TAG:离校快照(8/31)] [G-19 方案B 带标注放行 2026-12-25 · S4] "
            "原文「毕业生总体升学人数2086人，升学率为20.28%。其中境内升学1977人，境内升学率为19.22%；"
            "境外留学109人，境外留学率为1.06%」（1977/10285=19.22%、2086/10285=20.28%、"
            "109/10285=1.06%、1977+109=2086 自洽；境内升学语义正确，与合计 20.28 区分清楚）；"
            "报告唯一统计截止 2024-08-31（L67/L84），按 G-19 方案 B 以离校快照标注身份入库。"
            "同段 20.28 系升学合计（含境外）不采。"
            "原件 " + GXU24 + "；依据：陈旧拒收候选研判 #4 回原件核验结论 + 用户 2026-12-25 拍板。"
        ),
    },
    {
        "key": "S7",
        "school_id": "S4111010008",
        "school_name": "北京科技大学",
        "metric_code": "graduation_rate",
        "grad_year": 2023,
        "level_scope": "博士生",
        "value_num": 97.41,
        "unit": "%",
        "source_type": "official_school",
        "source_title": "北京科技大学2023年毕业生就业质量年度报告",
        "source_url": USTB23,
        "confidence": "high",
        "note": (
            "[G-19 裁决回原件入库 2026-12-25 · S7] "
            "原文「研究生总体毕业去向落实率为97.65%，签约率为93.43%，其中，硕士毕业生的毕业去向落实率为97.71%，"
            "博士毕业生的毕业去向落实率为97.41%」（层次标签紧贴数值）；"
            "报告 L45「无特殊时间节点说明的，均为截至2023年12月31日当天的数据」（年终口径）。"
            "A 层同键无值（仅 2022 本科生 89.12，metric 483）。"
            "原件 " + USTB23 + "；依据：陈旧拒收候选研判 #7 回原件核验结论 + 用户 2026-12-25 拍板。"
        ),
    },
]


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def db_count(db: Path) -> int:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return int(con.execute("SELECT count(*) FROM ref_employment_metric").fetchone()[0])
    finally:
        con.close()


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


def preflight(db: Path, mode: str) -> list[str]:
    errs: list[str] = []
    st = logical_state(db)
    if st["rows"] != EXPECTED_BEFORE_COUNT:
        errs.append(f"行数非预期 {EXPECTED_BEFORE_COUNT}（实得 {st['rows']}），可能有并行写入")
    for e in st["existing"]:
        if e["dup"] != 0:
            errs.append(f"业务键 {e['key']} 已存在（dup={e['dup']}），拒绝重复插入")
    base = ROOT / "data" / "employment"
    statuses = json.loads((base / "employment_report_status.json").read_text(encoding="utf-8"))
    disc_urls = set()
    for s in statuses:
        if s.get("source_type") == "career_nav_discover":
            for u in (s.get("official_url"), s.get("pdf_url")):
                if u:
                    disc_urls.add(u)
    for x in ROWS:
        if x["source_url"] in disc_urls:
            errs.append(f"{x['key']} source_url 落在 disc_urls，会触 BB62/63：{x['source_url']}")
    reg = (ROOT / "data" / "registry" / "authority_sources.csv").read_text(encoding="utf-8-sig")
    if "*.edu.cn" not in reg:
        errs.append("权威主机白名单缺 *.edu.cn")
    doc42 = DOC42.read_text(encoding="utf-8")
    if mode == "apply":
        if f"| `ref_employment_metric` | {EXPECTED_AFTER_COUNT} |" not in doc42:
            errs.append(f"apply 前文档 42 的 ref_employment_metric 行数未同步为 {EXPECTED_AFTER_COUNT}")
    elif (f"| `ref_employment_metric` | {EXPECTED_BEFORE_COUNT} |" not in doc42
          and f"| `ref_employment_metric` | {EXPECTED_AFTER_COUNT} |" not in doc42):
        errs.append("dry-run 时文档 42 行数标记既非 before 也非 after")
    return errs


def run_gates() -> list[dict]:
    out = []
    for name, tool in (("healthcheck_strict", "healthcheck.py"),
                       ("authority_audit_strict", "data_authority_audit.py")):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / tool), "--strict"],
            cwd=str(ROOT), capture_output=True, text=True, timeout=900,
        )
        tail = ((proc.stdout or "") + (proc.stderr or "")).strip().splitlines()[-8:]
        out.append({"check": name, "rc": proc.returncode, "pass": proc.returncode == 0, "tail": tail})
    return out


def rollback_db(db: Path, snapshot: Path) -> dict:
    """用 sqlite backup API 把快照内容写回活库连接（不清在线连接正在用的 -wal/-shm）。"""
    src = sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True)
    dst = sqlite3.connect(db, timeout=60)
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()
    # 文档 42 行数从 520 还原回 518
    t = DOC42.read_text(encoding="utf-8")
    t = t.replace(f"| `ref_employment_metric` | {EXPECTED_AFTER_COUNT} |",
                  f"| `ref_employment_metric` | {EXPECTED_BEFORE_COUNT} |")
    DOC42.write_text(t, encoding="utf-8")
    after_cnt = db_count(db)
    return {"snapshot": str(snapshot), "rows_after_rollback": after_cnt,
            "pass": after_cnt == EXPECTED_BEFORE_COUNT, "doc42_restored": True}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--snapshot", default="")
    args = ap.parse_args()
    if args.dry_run == args.apply:
        ap.error("必须二选一指定 --dry-run 或 --apply")

    mode = "apply" if args.apply else "dry-run"
    errs = preflight(DB, mode)
    st = logical_state(DB)
    base_id = st["max_metric_id"] or 0
    plan_rows = [{**x, "metric_id": base_id + 1 + i} for i, x in enumerate(ROWS)]
    plan = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": mode, "state_before": st, "preflight_errors": errs,
        "insert": plan_rows, "expected_rows_before": EXPECTED_BEFORE_COUNT,
        "expected_rows_after": EXPECTED_AFTER_COUNT,
        "gates": [], "readback": [], "applied": False,
    }
    print(f"前置校验：{'PASS' if not errs else 'FAIL ' + str(errs)}")
    for r in plan_rows:
        print(f"  计划新增 metric_id={r['metric_id']} [{r['key']}] {r['school_name']} "
              f"{r['grad_year']} {r['level_scope']} {r['metric_code']}={r['value_num']}")
    if errs:
        return 1
    if args.dry_run:
        print(f"[干跑] 未写入。apply 前请先同步文档 42 行数为 {EXPECTED_AFTER_COUNT}。")
        return 0

    if not args.snapshot:
        ap.error("--apply 需 --snapshot 指定写库前快照")
    snap = Path(args.snapshot).resolve()
    if not snap.is_file():
        print(f"快照不存在：{snap}", file=sys.stderr)
        return 2
    if db_count(snap) != EXPECTED_BEFORE_COUNT:
        print(f"快照行数 {db_count(snap)} != 预期 {EXPECTED_BEFORE_COUNT}，拒绝使用过期快照", file=sys.stderr)
        return 2

    con = sqlite3.connect(DB, timeout=60)
    try:
        for r in plan_rows:
            cur = con.execute(
                "INSERT INTO ref_employment_metric "
                "(metric_id, school_id, metric_code, grad_year, level_scope, value_num, "
                " unit, source_type, source_title, source_url, confidence, note) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (r["metric_id"], r["school_id"], r["metric_code"], r["grad_year"],
                 r["level_scope"], r["value_num"], r["unit"], r["source_type"],
                 r["source_title"], r["source_url"], r["confidence"], r["note"]),
            )
            if cur.rowcount != 1:
                raise RuntimeError(f"插入 {r['key']} 失败")
        con.commit()
        ids = [r["metric_id"] for r in plan_rows]
        ph = ",".join("?" for _ in ids)
        rb = con.execute(
            f"SELECT metric_id, school_id, metric_code, grad_year, level_scope, value_num, "
            f"source_url, coalesce(note,'') FROM ref_employment_metric "
            f"WHERE metric_id IN ({ph}) ORDER BY metric_id", ids,
        ).fetchall()
        after = con.execute("SELECT count(*) FROM ref_employment_metric").fetchone()[0]
        old_cnt = con.execute(
            "SELECT count(*) FROM ref_employment_metric WHERE metric_id<=?", (base_id,)
        ).fetchone()[0]
        plan["readback"] = [
            {"metric_id": r[0], "school_id": r[1], "metric_code": r[2], "grad_year": r[3],
             "level_scope": r[4], "value_num": r[5], "source_url": r[6],
             "has_tag": ("[CALIBER_TAG:离校快照(8/31)]" in r[7]) or ("[G-19 裁决回原件入库" in r[7])}
            for r in rb
        ]
        expect = sorted((r["school_id"], r["metric_code"], r["grad_year"],
                         r["level_scope"], r["value_num"]) for r in plan_rows)
        got = sorted((r["school_id"], r["metric_code"], r["grad_year"],
                      r["level_scope"], r["value_num"]) for r in plan["readback"])
        ok_readback = (after == EXPECTED_AFTER_COUNT and old_cnt == EXPECTED_BEFORE_COUNT
                       and len(rb) == len(ROWS)
                       and all(x["has_tag"] for x in plan["readback"])
                       and expect == got)
        plan["state_after"] = {"rows": after, "old_rows_unchanged_count": old_cnt,
                               "readback_ok": ok_readback}
        print(f"读回：行数 {st['rows']} → {after}，旧行保留 {old_cnt}，注记核验 = {ok_readback}")
    except Exception as exc:  # noqa: BLE001
        con.rollback()
        con.close()
        rb_res = rollback_db(DB, snap)
        plan["rollback"] = rb_res
        REPORT.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"写入异常已回滚：{exc} -> {rb_res}", file=sys.stderr)
        return 1
    con.close()

    if not plan["state_after"]["readback_ok"]:
        plan["rollback"] = rollback_db(DB, snap)
        REPORT.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
        print("读回不一致，已回滚", file=sys.stderr)
        return 1

    gates = run_gates()
    plan["gates"] = gates
    all_green = all(g["pass"] for g in gates)
    for g in gates:
        print(f"守卫 {g['check']}: {'PASS' if g['pass'] else 'FAIL'} (rc={g['rc']})")
        if not g["pass"]:
            print("\n".join(g["tail"]))
    if not all_green:
        plan["rollback"] = rollback_db(DB, snap)
        REPORT.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
        print("双守卫未通过，已从快照回滚并还原文档 42", file=sys.stderr)
        return 1

    plan["applied"] = True
    plan["snapshot"] = str(snap)
    plan["snapshot_sha256"] = sha(snap)
    REPORT.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"写库成功，报告已写入 {REPORT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
