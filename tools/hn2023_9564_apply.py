#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""河南科技学院 2023 graduation_rate 95.64（全体）单行受保护入库（2026-12-25）。

来源与拍板：
  - 用户在 2026-12-25 对后续任务选项「1」拍板采纳：河南科技学院 2023 年终毕业去向落实率 95.64%。
  - 原件为本地已落地扫描件 `data/employment/reports/inbox/河南科技学院_2023.pdf`
    （148 页纯扫描，SHA-256 a6c71f32...30d1216，12-15 NCSS 发现后从校方常规请求下载）。
  - 只读 OCR 核验 PDF 第 27–28 页：正文「二，毕业生年终去向落实率 截止2023年年终，
    河南科技学院2023届的5943名毕业生，毕业去向已落实的有5684人，占比为95.64%。」，
    表 2-2 合计行「合计 5943 5684 95.64%」交叉印证（5684/5943=95.6428%）。
    同章 8/31 初次落实率 81.01% 属非年终口径，已拒收不采。
  - 自动闸门对 95.64 报「无校级/年终显式标记」（主语写校名全称「河南科技学院2023届」
    而非「全校/我校」且合计表跨页），本脚本**不放宽闸门、不改 status/candidates 台账**，
    仅按已拍板的人工回原件核验通道单插 `ref_employment_metric`。

铁律：快照 → dry-run → --apply（前置逻辑锁 + 事务 + 读回）→ 双守卫；任一失败用快照经
sqlite backup API 回滚活库并同步还原文档 42（避免在线 uvicorn 连接下直接覆盖文件/删 WAL）。

用法：
  python tools/hn2023_9564_apply.py --dry-run
  python tools/hn2023_9564_apply.py --apply --snapshot data/snapshots/<snapshot>.db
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
REPORT = ROOT / "data" / "employment" / "hn2023_9564_applied_20261225.json"

EXPECTED_BEFORE_COUNT = 517
EXPECTED_AFTER_COUNT = 518

SRC_URL = "https://xsgzb.hist.edu.cn/info/1107/8967.htm"
PDF_URL = ("https://xsgzb.hist.edu.cn/__local/3/57/EA/"
           "73A539B3C24E12C0F8644B0D0EB_9A2E34A2_69A42A.pdf")
NOTE_TAG = "[G-19 人工原件核验入库 2026-12-25 · HN2023]"

ROWS = [
    {
        "key": "HN2023",
        "school_id": "S4141010467",
        "school_name": "河南科技学院",
        "metric_code": "graduation_rate",
        "grad_year": 2023,
        "level_scope": "全体",
        "value_num": 95.64,
        "unit": "%",
        "source_type": "official_school",
        "source_title": "河南科技学院2023届毕业生就业质量年度报告",
        "source_url": SRC_URL,
        "confidence": "high",
        "note": (
            NOTE_TAG + " "
            "原文（扫描件 PDF p27 正文）「二、毕业生年终去向落实率：截止2023年年终，河南科技学院2023届的"
            "5943名毕业生，毕业去向已落实的有5684人，占比为95.64%」；PDF p28 表2-2「各学院毕业生年终去向落实率」"
            "合计行「5943 / 5684 / 95.64%」交叉印证（5684/5943=95.6428%），明确为年终口径、全体层次；"
            "同章 2023-08-31 初次去向落实率 81.01% 属非年终快照已拒收不采。"
            "自动闸门仅因主语用校名全称「河南科技学院2023届」非「全校/我校」且合计表跨页报「无校级/年终显式标记」，"
            "经人工回原件逐字核验合规，闸门规则本身未改。"
            f"校方原件页 {SRC_URL}（PDF {PDF_URL}，A 级 edu.cn，12-15 常规请求下载未绕行，SHA-256 "
            "a6c71f3206a9bdc3ac5eb2efd9375377cc6caa0c1a765f4d643bc8c9709d1216）。"
            "依据：用户 2026-12-25 拍板后续任务 1 采纳 + 台账 manual_backlog_review_20261225.json + 文档 40 §56。"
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
    dropped = json.loads((base / "employment_discovered_gate_log.json").read_text(encoding="utf-8"))
    drop_keys = {(d.get("school") or "", d.get("metric_code") or "", d.get("grad_year"),
                  round(float(d.get("value") or 0), 4), d.get("source_url") or "")
                 for d in dropped}
    for x in ROWS:
        if x["source_url"] in disc_urls:
            errs.append(f"{x['key']} source_url 落在 disc_urls，会触 BB62/63：{x['source_url']}")
        dk = (x["school_name"], x["metric_code"], x["grad_year"],
              round(float(x["value_num"]), 4), x["source_url"])
        if dk in drop_keys and x["source_url"] in disc_urls:
            errs.append(f"{x['key']} 在闸门拒收日志 drop_keys 中，会触 BB62")

    reg = (ROOT / "data" / "registry" / "authority_sources.csv").read_text(encoding="utf-8-sig")
    if "*.edu.cn" not in reg:
        errs.append("权威主机白名单缺 *.edu.cn")

    doc42 = DOC42.read_text(encoding="utf-8")
    if mode == "apply":
        if f"| `ref_employment_metric` | {EXPECTED_AFTER_COUNT} |" not in doc42:
            errs.append(f"apply 前文档 42 的 ref_employment_metric 行数未同步为 {EXPECTED_AFTER_COUNT}")
    elif f"| `ref_employment_metric` | {EXPECTED_BEFORE_COUNT} |" not in doc42:
        errs.append("dry-run 时文档 42 当前行数标记异常")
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


def rollback_db(db: Path, snapshot: Path, doc42_orig: str) -> dict:
    """用 sqlite backup API 把快照内容写回活库连接（不清在线连接正在用的 -wal/-shm）。"""
    src = sqlite3.connect(f"file:{snapshot}?mode=ro", uri=True)
    dst = sqlite3.connect(db, timeout=60)
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()
    DOC42.write_text(doc42_orig, encoding="utf-8")
    after_cnt = db_count(db)
    return {"snapshot": str(snapshot), "rows_after_rollback": after_cnt,
            "pass": after_cnt == EXPECTED_BEFORE_COUNT,
            "doc42_restored": True}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--snapshot", default="")
    args = ap.parse_args()
    if args.dry_run == args.apply:
        ap.error("必须二选一指定 --dry-run 或 --apply")

    doc42_orig = DOC42.read_text(encoding="utf-8")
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
        print("[干跑] 未写入。apply 前请先同步文档 42 行数为 518。")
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
        rb = con.execute(
            "SELECT metric_id, school_id, metric_code, grad_year, level_scope, value_num, "
            "source_url, coalesce(note,'') FROM ref_employment_metric WHERE metric_id=?",
            (plan_rows[0]["metric_id"],),
        ).fetchall()
        after = con.execute("SELECT count(*) FROM ref_employment_metric").fetchone()[0]
        # 确认 0 旧行改动：总数 = 旧 517 + 新 1，且旧 max_metric_id 行数不变
        old_cnt = con.execute(
            "SELECT count(*) FROM ref_employment_metric WHERE metric_id<=?", (base_id,)
        ).fetchone()[0]
        plan["readback"] = [
            {"metric_id": r[0], "school_id": r[1], "metric_code": r[2], "grad_year": r[3],
             "level_scope": r[4], "value_num": r[5], "source_url": r[6],
             "has_hn_note": NOTE_TAG in r[7]} for r in rb
        ]
        ok_readback = (after == EXPECTED_AFTER_COUNT and old_cnt == EXPECTED_BEFORE_COUNT
                       and len(rb) == 1 and plan["readback"][0]["has_hn_note"]
                       and abs(plan["readback"][0]["value_num"] - 95.64) < 1e-9)
        plan["state_after"] = {"rows": after, "old_rows_unchanged_count": old_cnt,
                               "readback_ok": ok_readback}
        print(f"读回：行数 {st['rows']} → {after}，旧行保留 {old_cnt}，注记核验 = {ok_readback}")
    except Exception as exc:  # noqa: BLE001
        con.rollback()
        con.close()
        rb_res = rollback_db(DB, snap, doc42_orig)
        plan["rollback"] = rb_res
        REPORT.write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"写入异常已回滚：{exc} -> {rb_res}", file=sys.stderr)
        return 1
    con.close()

    if not plan["state_after"]["readback_ok"]:
        plan["rollback"] = rollback_db(DB, snap, doc42_orig)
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
        plan["rollback"] = rollback_db(DB, snap, doc42_orig)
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
