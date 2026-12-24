#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G-19 方案 B「带标注放行」受保护写库（2026-12-24）。

背景：消除 8/31 口径双标——用户勾选《陈旧拒收候选研判_2026-12-21.md》#2
「✅ 建议放行 3.86」，裁决采纳文档 57 §3 方案 B：年终优先铁律不变，新增
「离校快照境内升学率带 caliber_tag 标注放行」例外条款，对同构值一致放行。

本脚本只做两件事（均为口径裁决后的数据落地）：
  1. 新增 3.86：上海电力大学 2024 研究生 further_study_rate=3.86，
     source_url 取校方原件 PDF（A 级 *.edu.cn，不在 disc_urls，不触 BB62/BB63）。
  2. 给浙财 25.21（metric 216）note 追加 caliber_tag 标注，不改值/来源/置信度。

铁律（与 xxgk_hist_82_apply_guard.py 同构）：
  - 快照先行（tools/db_snapshot.py create，backup API）；
  - --dry-run 只出预期 diff，不写库；
  - --apply 前置逻辑锁（行数 + 目标行状态），事务内乐观锁写入，读回验收，
    双守卫（healthcheck --strict + data_authority_audit --strict）全绿才算成功；
  - 任何一步失败自动从快照回滚（含 WAL/SHM 清理），不留半写入状态。

用法：
  python tools/db_snapshot.py create g19_caliber_tag_pre_apply
  python tools/g19_caliber_tag_apply.py --dry-run
  python tools/g19_caliber_tag_apply.py --apply --snapshot <上一步快照.db>
  python tools/g19_caliber_tag_apply.py --rollback --snapshot <快照.db>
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
REPORT = ROOT / "data" / "employment" / "g19_caliber_tag_applied_20261224.json"
CALIBER_TAG = "[CALIBER_TAG:离校快照(8/31)]"
SHIEP_PDF = ("https://xxgk.shiep.edu.cn/_upload/article/files/"
             "75/4a/24684898472c8756be555c5dd39f/"
             "2fe91318-b673-4997-9d2c-8835b8f81953.pdf")
SHIEP_PAGE = "https://xxgk.shiep.edu.cn/02/0e/c453a262670/page.htm"

# 新增 3.86 行（metric_id 取当前 max+1，apply 时再核）
NEW_ROW = {
    "school_id": "S4131010256",
    "school_name": "上海电力大学",
    "metric_code": "further_study_rate",
    "grad_year": 2024,
    "level_scope": "研究生",
    "value_num": 3.86,
    "unit": "%",
    "source_type": "official_school",
    "source_title": "上海电力大学2024届毕业生就业质量年度报告",
    "source_url": SHIEP_PDF,
    "confidence": "high",
}
NEW_NOTE = (
    f"{CALIBER_TAG} [G-19方案B 带标注放行 2026-12-24] "
    "原文「学校2024届毕业研究生中，共有50人选择境内升学深造，升学率为3.86%」"
    "（50/1295=3.861% 自洽）；校方原件页 " + SHIEP_PAGE + " 附件 PDF；"
    "报告唯一截止日 2024-08-31，无年终佐证，属离校快照口径，非年终值、不与年终口径混排。"
    "依据：用户勾选《陈旧拒收候选研判_2026-12-21.md》#2 ✅ 建议放行 3.86，"
    "文档 57 §3 方案 B / 台账 caliber_charter_revision 四准入条件齐备。"
)
# 25.21 补标注（只追加 note，不改其它列）
ANNOTATE_METRIC_ID = 216
ANNOTATE_APPEND = (
    f" {CALIBER_TAG} [G-19方案B 口径补注 2026-12-24] "
    "本值 25.21 系 2026-12-17 按校方原件对出国率错抽 11.87 的指标语义订正；"
    "其报告同为 8/31 离校快照口径，补注离校快照标注，与上海电力 3.86 一致放行，"
    "不降级、不删库、不冒充年终值。"
)

EXPECTED_BEFORE_COUNT = 509
EXPECTED_AFTER_COUNT = 510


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
        r216 = con.execute(
            "SELECT value_num, coalesce(note,'') FROM ref_employment_metric WHERE metric_id=?",
            (ANNOTATE_METRIC_ID,)).fetchone()
        dup = con.execute(
            "SELECT count(*) FROM ref_employment_metric WHERE school_id=? AND grad_year=? "
            "AND metric_code=? AND coalesce(level_scope,'')=?",
            (NEW_ROW["school_id"], NEW_ROW["grad_year"],
             NEW_ROW["metric_code"], NEW_ROW["level_scope"])).fetchone()[0]
        maxid = con.execute("SELECT max(metric_id) FROM ref_employment_metric").fetchone()[0]
        return {"rows": rows, "metric216_value": r216[0] if r216 else None,
                "metric216_has_tag": CALIBER_TAG in (r216[1] if r216 else ""),
                "new_row_dup": dup, "max_metric_id": maxid}
    finally:
        con.close()


def preflight(db: Path) -> list[str]:
    errs = []
    st = logical_state(db)
    if st["rows"] != EXPECTED_BEFORE_COUNT:
        errs.append(f"行数非预期 {EXPECTED_BEFORE_COUNT}（实得 {st['rows']}），可能有并行写入")
    if st["metric216_value"] != 25.21:
        errs.append(f"metric 216 值非 25.21（实得 {st['metric216_value']}）")
    if st["metric216_has_tag"]:
        errs.append("metric 216 已带 caliber_tag，疑似重复执行")
    if st["new_row_dup"] != 0:
        errs.append("上海电力 2024 研究生 further_study_rate 已存在，拒绝重复插入")
    # BB62/BB63：原件 PDF 不得在 disc_urls（就业网入口来源）
    statuses = json.loads((ROOT / "data" / "employment" / "employment_report_status.json")
                          .read_text(encoding="utf-8"))
    disc = set()
    for s in statuses:
        if s.get("source_type") == "career_nav_discover":
            for u in (s.get("official_url"), s.get("pdf_url")):
                if u:
                    disc.add(u)
    if SHIEP_PDF in disc:
        errs.append("SHIEP_PDF 落在 disc_urls，会触发 BB62/BB63")
    # data_authority_audit：host 须在白名单（*.edu.cn → A 级）
    reg = (ROOT / "data" / "registry" / "authority_sources.csv").read_text(encoding="utf-8-sig")
    if "*.edu.cn" not in reg:
        errs.append("权威主机白名单缺 *.edu.cn")
    return errs


def run_gates() -> list[dict]:
    out = []
    for name, tool in (("healthcheck_strict", "healthcheck.py"),
                       ("authority_audit_strict", "data_authority_audit.py")):
        proc = subprocess.run([sys.executable, str(ROOT / "tools" / tool), "--strict"],
                              cwd=str(ROOT), capture_output=True, text=True, timeout=900)
        tail = (proc.stdout or proc.stderr or "").strip().splitlines()[-6:]
        out.append({"check": name, "rc": proc.returncode, "pass": proc.returncode == 0,
                    "tail": tail})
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
    return {"snapshot": str(snapshot), "expected_sha": expected,
            "restored_sha": restored, "pass": restored == expected}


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
    plan = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "mode": "apply" if args.apply else "dry-run",
        "caliber_tag": CALIBER_TAG,
        "state_before": st,
        "preflight_errors": errs,
        "insert": {**NEW_ROW, "metric_id": (st["max_metric_id"] or 0) + 1,
                   "note": NEW_NOTE},
        "annotate": {"metric_id": ANNOTATE_METRIC_ID, "append": ANNOTATE_APPEND},
        "expected_rows_before": EXPECTED_BEFORE_COUNT,
        "expected_rows_after": EXPECTED_AFTER_COUNT,
        "gates": [], "readback": [], "applied": False,
    }
    print(f"前置校验：{'PASS' if not errs else 'FAIL ' + str(errs)}")
    print(f"计划新增：metric_id={plan['insert']['metric_id']} "
          f"{NEW_ROW['school_name']} {NEW_ROW['grad_year']} "
          f"{NEW_ROW['level_scope']} {NEW_ROW['metric_code']}={NEW_ROW['value_num']}"
          f"（{CALIBER_TAG}）")
    print(f"计划补注：metric_id={ANNOTATE_METRIC_ID} 25.21 note 追加 {CALIBER_TAG}")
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
        # 事务内乐观锁写入
        cur = con.execute(
            "INSERT INTO ref_employment_metric "
            "(metric_id, school_id, metric_code, grad_year, level_scope, value_num, "
            " unit, source_type, source_title, source_url, confidence, note) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (plan["insert"]["metric_id"], NEW_ROW["school_id"], NEW_ROW["metric_code"],
             NEW_ROW["grad_year"], NEW_ROW["level_scope"], NEW_ROW["value_num"],
             NEW_ROW["unit"], NEW_ROW["source_type"], NEW_ROW["source_title"],
             NEW_ROW["source_url"], NEW_ROW["confidence"], NEW_NOTE))
        if cur.rowcount != 1:
            raise RuntimeError("插入 3.86 失败")
        cur2 = con.execute(
            "UPDATE ref_employment_metric SET note = note || ? "
            "WHERE metric_id=? AND abs(value_num-25.21)<1e-6 "
            "AND coalesce(note,'') NOT LIKE ?",
            (ANNOTATE_APPEND, ANNOTATE_METRIC_ID, f"%{CALIBER_TAG}%"))
        if cur2.rowcount != 1:
            raise RuntimeError("补注 25.21 失败（乐观锁未命中）")
        con.commit()
        # 读回验收
        rb = con.execute(
            "SELECT metric_id, school_id, metric_code, grad_year, level_scope, value_num, "
            "source_url, coalesce(note,'') FROM ref_employment_metric "
            "WHERE metric_id IN (?,?) ORDER BY metric_id",
            (ANNOTATE_METRIC_ID, plan["insert"]["metric_id"])).fetchall()
        after = con.execute("SELECT count(*) FROM ref_employment_metric").fetchone()[0]
        plan["readback"] = [
            {"metric_id": r[0], "school_id": r[1], "metric_code": r[2],
             "grad_year": r[3], "level_scope": r[4], "value_num": r[5],
             "source_url": r[6], "has_tag": CALIBER_TAG in r[7]}
            for r in rb]
        ok_readback = (after == EXPECTED_AFTER_COUNT and len(rb) == 2
                       and all(x["has_tag"] for x in plan["readback"])
                       and plan["readback"][0]["value_num"] == 25.21
                       and plan["readback"][1]["value_num"] == 3.86)
        plan["state_after"] = {"rows": after, "readback_ok": ok_readback}
        print(f"读回：行数 {st['rows']} → {after}；两条均带 {CALIBER_TAG} = {ok_readback}")
        # 先落盘一次，避免双守卫耗时中断时丢失已成功写入的事实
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

    # 双守卫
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
