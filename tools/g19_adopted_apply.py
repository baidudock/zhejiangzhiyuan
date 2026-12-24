#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G-19 采纳值全链入库（2026-12-24，C1/C2/R1/R2 + C3 两层次值，共 6 行）。

背景：2026-12-24 逐项口径裁决 + 回原件核验前置条件全部通过（文档 57 §2/§3.5），
解除历史届次队列的入库冻结，对 6 个采纳值按数据变更铁律落地指标库：
  C1 中国石油大学(北京) 2019 employment_rate 全体 96.97（拒 96.18 五年均值）
  C2 运城学院 2019 overseas_study_rate 全体 0.36（拒 100.0 公式伪值）
  R1 山东大学 2020 overseas_study_rate 全体 6.02（原件复核 958 人/6.02% 自洽）
  R2 运城学院 2020 overseas_study_rate 全体 0.43（OCR p16/p25 双页 24 人/0.43% 一致）
  C3 山西财经大学 2021 graduation_rate 全体 74.37（全校 5868 人）
  C3 山西财经大学 2021 graduation_rate 本科生 69.38（本科生 4281 人，与全体分列）

合规路径（与 xxgk_hist_82 / g19_caliber_tag_apply 同构）：
  - 6 个 source_url 均为 A 级 *.edu.cn 校方原件，且不在 disc_urls（41 个就业网入口），
    故不触 BB62/BB63；不冒充 career_nav_discover 闸门通道，走校方原件订正通道。
  - 只写 ref_employment_metric，不动 status 采集台账（366 条 autoclosed 结案事实保留，
    避免破坏 test_data_gaps / test_school_alias_resolution 对 status 的断言）。
  - BB95 要求文档 42 行数与活库一致：应用前先同步 42 的 510→516。

铁律：
  - 快照先行（tools/db_snapshot.py create，backup API）；
  - --dry-run 只出预期 diff，不写库；
  - --apply 前置逻辑锁（行数 + 6 个业务键均不存在 + URL 不在 disc_urls），
    事务内乐观锁写入，读回验收，双守卫（healthcheck --strict + data_authority_audit --strict）
    全绿才算成功；读回成功后先落盘报告，避免守卫耗时中断丢报告；
  - 任何一步失败自动从快照回滚（含 WAL/SHM 清理），不留半写入状态。

用法：
  python tools/db_snapshot.py create g19_adopted_pre_apply
  python tools/g19_adopted_apply.py --dry-run
  python tools/g19_adopted_apply.py --apply --snapshot <上一步快照.db>
  python tools/g19_adopted_apply.py --rollback --snapshot <快照.db>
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
REPORT = ROOT / "data" / "employment" / "g19_adopted_applied_20261224.json"

EXPECTED_BEFORE_COUNT = 510
EXPECTED_AFTER_COUNT = 516

CUP = "https://www.cup.edu.cn/openinfo/xxgklm/jxzl/9313984.htm"
YCU19 = "https://www.ycu.edu.cn/upload/20211103104841266.pdf"
SDU20 = "https://www.job.sdu.edu.cn/info/1068/30658.htm"
YCU20 = "https://www.ycu.edu.cn/upload/20211101180058288.pdf"
SXUFE21 = "https://xxgk.sxufe.edu.cn/info/1027/12824.htm"

# 6 行待插入（metric_id 在 apply 时按 max+1 顺序分配）
ROWS = [
    {
        "key": "C1", "school_id": "S4111011414", "school_name": "中国石油大学(北京)",
        "metric_code": "employment_rate", "grad_year": 2019, "level_scope": "全体",
        "value_num": 96.97, "unit": "%", "source_type": "official_school",
        "source_title": "中国石油大学（北京）2019年毕业生就业质量年度报告",
        "source_url": CUP, "confidence": "high",
        "note": ("[G-19 裁决回原件入库 2026-12-24 · C1] "
                 "原文「2019届全校总体就业率为96.97%，其中本科就业率为96.10%，研究生就业率为97.78%」"
                 "（1.2.1 总体就业状况，分层自洽）；同键 96.18 系「近五年平均就业率」误抽，已拒。"
                 "原件 " + CUP + "；依据文档 57 §2 与台账 g19_pending_decisions_20261224.json。"),
    },
    {
        "key": "C2", "school_id": "S4114010123", "school_name": "运城学院",
        "metric_code": "overseas_study_rate", "grad_year": 2019, "level_scope": "全体",
        "value_num": 0.36, "unit": "%", "source_type": "official_school",
        "source_title": "运城学院2019届毕业生就业质量年度报告",
        "source_url": YCU19, "confidence": "high",
        "note": ("[G-19 裁决回原件入库 2026-12-24 · C2] "
                 "原文「2019届毕业生中，共有19人选择出国（境）深造（0.36%）」（19 人自洽，"
                 "与 2020 采纳值 0.43/24 人连续）；同键 100.0 出自「÷毕业生总人数×100%」公式文本，"
                 "非实测，已拒。原件 " + YCU19 + "；依据文档 57 §2 与台账。"),
    },
    {
        "key": "R1", "school_id": "S4137010422", "school_name": "山东大学",
        "metric_code": "overseas_study_rate", "grad_year": 2020, "level_scope": "全体",
        "value_num": 6.02, "unit": "%", "source_type": "official_school",
        "source_title": "山东大学2020届毕业生就业质量报告",
        "source_url": SDU20, "confidence": "high",
        "note": ("[G-19 裁决回原件入库 2026-12-24 · R1 原件已复核] "
                 "原文「2020届毕业生出国（境）学习958人，出国（境）留学率为6.02%」，"
                 "与同段「出国（境）987人、率6.21%」（958 学习+29 工作=987）自洽；"
                 "958/6.02%≈15914 与 987/6.21%≈15894 一致。跨年突变源于邻年 2019 的 37.38 / "
                 "2021 的 81.1 异口径错抽，非本值问题。原件 " + SDU20 + "；依据文档 57 §3.5。"),
    },
    {
        "key": "R2", "school_id": "S4114010123", "school_name": "运城学院",
        "metric_code": "overseas_study_rate", "grad_year": 2020, "level_scope": "全体",
        "value_num": 0.43, "unit": "%", "source_type": "official_school",
        "source_title": "运城学院2020届毕业生就业质量年度报告",
        "source_url": YCU20, "confidence": "high",
        "note": ("[G-19 裁决回原件入库 2026-12-24 · R2 OCR 双页交叉核验] "
                 "p16 毕业去向表「出国、出境 24 0.43%」与 p25 正文「共有24人选择出国(境)深造(0.43%)」"
                 "双处一致；24/0.43%≈5581 与同表 2276/40.58%≈5609 一致；与 2019 采纳值 0.36 连续。"
                 "status 台账 need_original 前置已满足。原件 " + YCU20 + "；依据文档 57 §3.5。"),
    },
    {
        "key": "C3a", "school_id": "S4114010125", "school_name": "山西财经大学",
        "metric_code": "graduation_rate", "grad_year": 2021, "level_scope": "全体",
        "value_num": 74.37, "unit": "%", "source_type": "official_school",
        "source_title": "山西财经大学2021年度毕业生就业质量报告",
        "source_url": SXUFE21, "confidence": "high",
        "note": ("[G-19 裁决回原件入库 2026-12-24 · C3 全体] "
                 "原文「一、总体就业情况：我校2021届共有毕业生5868人（本科4281+硕士1562+博士25）…"
                 "合计就业4364人、未就业1504人，毕业去向落实率为74.37%」（4364/5868=74.37%）。"
                 "与本科生分项 69.38 层次不同、不构成同键冲突；数据截止 2021-12-31。"
                 "原件 " + SXUFE21 + "；依据文档 57 §3.5。"),
    },
    {
        "key": "C3b", "school_id": "S4114010125", "school_name": "山西财经大学",
        "metric_code": "graduation_rate", "grad_year": 2021, "level_scope": "本科生",
        "value_num": 69.38, "unit": "%", "source_type": "official_school",
        "source_title": "山西财经大学2021年度毕业生就业质量报告",
        "source_url": SXUFE21, "confidence": "high",
        "note": ("[G-19 裁决回原件入库 2026-12-24 · C3 本科生分项] "
                 "原文「在4281名本科生中…合计就业2970人、未就业1311人，毕业去向落实率为69.38%」"
                 "（2970/4281=69.38%），本科专业表「总计 4281 2970 1311 69.38」交叉印证。"
                 "按 level_scope=本科生 与全校 74.37 分列，不混为同键；数据截止 2021-12-31。"
                 "原件 " + SXUFE21 + "；依据文档 57 §3.5。"),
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
                (x["school_id"], x["metric_code"], x["grad_year"], x["level_scope"])).fetchone()[0]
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
    # BB62/BB63：6 个原件 URL 均不得落在 disc_urls
    statuses = json.loads((ROOT / "data" / "employment" / "employment_report_status.json")
                          .read_text(encoding="utf-8"))
    disc = set()
    for s in statuses:
        if s.get("source_type") == "career_nav_discover":
            for u in (s.get("official_url"), s.get("pdf_url")):
                if u:
                    disc.add(u)
    for x in ROWS:
        if x["source_url"] in disc:
            errs.append(f"{x['key']} URL 落在 disc_urls，会触 BB62/BB63：{x['source_url']}")
    # 权威主机白名单：*.edu.cn → A 级
    reg = (ROOT / "data" / "registry" / "authority_sources.csv").read_text(encoding="utf-8-sig")
    if "*.edu.cn" not in reg:
        errs.append("权威主机白名单缺 *.edu.cn")
    # BB95：文档 42 行数须已同步为 516
    doc42 = (ROOT / "docs" / "架构设计" / "42-数据库信息清单.md").read_text(encoding="utf-8")
    if "| `ref_employment_metric` | 516 |" not in doc42:
        errs.append("文档 42 的 ref_employment_metric 行数未同步为 516（BB95 会失败）")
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
        "gates": [], "readback": [], "applied": False,
    }
    print(f"前置校验：{'PASS' if not errs else 'FAIL ' + str(errs)}")
    for r in plan_rows:
        print(f"  计划新增 metric_id={r['metric_id']} [{r['key']}] {r['school_name']} "
              f"{r['grad_year']} {r['level_scope']} {r['metric_code']}={r['value_num']}")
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
                (r["metric_id"], r["school_id"], r["metric_code"], r["grad_year"],
                 r["level_scope"], r["value_num"], r["unit"], r["source_type"],
                 r["source_title"], r["source_url"], r["confidence"], r["note"]))
            if cur.rowcount != 1:
                raise RuntimeError(f"插入 {r['key']} 失败")
        con.commit()
        # 读回验收
        ids = [r["metric_id"] for r in plan_rows]
        ph = ",".join("?" for _ in ids)
        rb = con.execute(
            f"SELECT metric_id, school_id, metric_code, grad_year, level_scope, value_num, "
            f"source_url, coalesce(note,'') FROM ref_employment_metric "
            f"WHERE metric_id IN ({ph}) ORDER BY metric_id", ids).fetchall()
        after = con.execute("SELECT count(*) FROM ref_employment_metric").fetchone()[0]
        plan["readback"] = [
            {"metric_id": r[0], "school_id": r[1], "metric_code": r[2],
             "grad_year": r[3], "level_scope": r[4], "value_num": r[5],
             "source_url": r[6], "has_g19_note": "[G-19 裁决回原件入库" in r[7]}
            for r in rb]
        expect_vals = sorted((r["school_id"], r["metric_code"], r["grad_year"],
                              r["level_scope"], r["value_num"]) for r in plan_rows)
        got_vals = sorted((r["school_id"], r["metric_code"], r["grad_year"],
                           r["level_scope"], r["value_num"]) for r in plan["readback"])
        ok_readback = (after == EXPECTED_AFTER_COUNT and len(rb) == len(ROWS)
                       and all(x["has_g19_note"] for x in plan["readback"])
                       and expect_vals == got_vals)
        plan["state_after"] = {"rows": after, "readback_ok": ok_readback}
        print(f"读回：行数 {st['rows']} → {after}；{len(rb)} 行全部带 G-19 注记 = {ok_readback}")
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
