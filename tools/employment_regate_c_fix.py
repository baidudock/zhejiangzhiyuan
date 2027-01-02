#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按 2026-12-31 补闸审计 C 桶清单订正/补标注就业指标（默认干跑，--apply 才写库）。

前置（受保护写库七步）：
  python tools/employment_regate_db_audit.py --md     # 产出 A/B/C 分桶清单
  python tools/db_snapshot.py create pre_emp_regate_c
  python tools/employment_regate_c_fix.py              # 干跑（只读 + SHA-256 不变）
  python tools/employment_regate_c_fix.py --apply      # 拍板后执行
  python tools/employment_regate_c_fix.py --check      # 只读核验落库结果

C 桶 18 行逐条处置（不删行、不新增行、不触碰 A 桶隔离行）：
  · 130/132  已由 docs 66 订正为 95.47/95.84，仅核验，不再写库；
  · 67/84/108/113  层次错配订正 level_scope→本科生（无唯一键冲突）；
  · 63/111  层次错配但同键「全体/本科生」已被 A 桶隔离行占用（61/110），
            且 111 原文截至 8/31 属初次口径；按保守原则隔离并留待人工合并；
  · 345/376  employment_rate 实为含升学的毕业去向落实率，订正 metric_code→graduation_rate；
  · 346      同属落实率语义，订正 metric_code→graduation_rate 且原文为「初次就业率」故隔离；
  · 69       原文表证实 23.00 为境内外升学合计，境内升学率为 19.24，按值订正；
  · 114/274/355/367/378/309  方案 B 离校快照境内升学率补 [CALIBER_TAG:...] 标注。

写库保护（--apply）：
  · 必须存在晚于审计清单生成时间的一致性快照，否则拒绝写库；
  · 逐行核对审计清单与库内原状态（含 note 指纹），拒绝陈旧清单/并发改动；
  · 单事务 BEGIN IMMEDIATE，每行 UPDATE rowcount == 1，异常整体 ROLLBACK；
  · 事务内全量读回：C 桶 18 行全部达到目标状态，其余行逐列指纹不变、总行数不变，才 COMMIT。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
AUDIT = ROOT / "data" / "employment" / "regate_db_audit_20261231.json"
SNAPSHOTS = ROOT / "data" / "snapshots"
STAMP = "2027-01-03"
QUARANTINE_REASON = "C 桶处置：层次错配/同键冲突或初次口径（2027-01-03）"

# 逐条处置定义。expect 中的字段为写库前必须匹配的库内当前状态。
FIX_PLAN: dict[int, dict] = {
    # ---- 已由 docs 66 订正完成，仅核验 ----
    130: {"kind": "done", "expect": {"metric_code": "graduation_rate", "level_scope": "全体",
                                     "value": 95.47, "confidence": "high"},
          "need": "[RELEASE-20270102]",
          "note": "docs 66 已订正 95.10→95.47（总体落实率），无需再写库"},
    132: {"kind": "done", "expect": {"metric_code": "graduation_rate", "level_scope": "全体",
                                     "value": 95.84, "confidence": "high"},
          "need": "[RELEASE-20270102]",
          "note": "docs 66 已订正 94.87→95.84（总体落实率），无需再写库"},
    # ---- 层次订正：level_scope → 本科生（无唯一键冲突） ----
    67: {"kind": "level", "expect": {"metric_code": "region_zhejiang_share", "level_scope": "研究生",
                                     "value": 77.24, "confidence": "high"},
         "target_scope": "本科生", "mark": "[LEVEL_CORRECTED]",
         "why": "原文「毕业本科生、毕业研究生选择省内就业的占比分别为77.24%、70.59%」，77.24 属本科生"},
    84: {"kind": "level", "expect": {"metric_code": "region_zhejiang_share", "level_scope": "专科生",
                                     "value": 84.95, "confidence": "high"},
         "target_scope": "本科生", "mark": "[LEVEL_CORRECTED]",
         "why": "原文「毕业本科生、毕业专科生选择省内就业的占比分别为84.95%、82.21%」，84.95 属本科生"},
    108: {"kind": "level", "expect": {"metric_code": "further_study_rate", "level_scope": "硕士生",
                                      "value": 21.20, "confidence": "high"},
          "target_scope": "本科生", "mark": "[LEVEL_CORRECTED]",
          "why": "原文「普通本科、专升本、硕士毕业生的升学率分别为21.20%、6.38%、4.63%」，21.20 属普通本科"},
    113: {"kind": "level", "expect": {"metric_code": "region_zhejiang_share", "level_scope": "硕士生",
                                      "value": 75.97, "confidence": "high"},
          "target_scope": "本科生", "mark": "[LEVEL_CORRECTED]",
          "why": "原文「普通本科、专升本、硕士毕业生省内就业的比例分别为75.97%、93.02%、72.45%」，75.97 属普通本科"},
    # ---- 层次错配 + 唯一键冲突 / 初次口径：保守隔离 ----
    63: {"kind": "quarantine", "expect": {"metric_code": "further_study_rate", "level_scope": "硕士生",
                                          "value": 19.04, "confidence": "high"},
         "why": "层次错配：19.04 系宁波大学2024全体境内升学率（1473人），误标硕士生；"
                "同键「全体」已被隔离行 metric 61（22.98 继续深造口径）占用，"
                "按不删行/不动 A 桶隔离行原则先隔离，正确值 19.04 待人工合并"},
    111: {"kind": "quarantine", "expect": {"metric_code": "graduation_rate", "level_scope": "硕士生",
                                           "value": 93.68, "confidence": "high"},
          "why": "层次错配＋非年终：93.68 系普通本科落实率（误标硕士生），原文「截至2024年8月31日」属初次口径；"
                 "同键「本科生」已被隔离行 metric 110（专业极值100.0）占用"},
    # ---- 指标语义订正 ----
    345: {"kind": "code", "expect": {"metric_code": "employment_rate", "level_scope": "本科生",
                                     "value": 90.61, "confidence": "high"},
          "target_code": "graduation_rate", "mark": "[CODE_CORRECTED]",
          "why": "原文「截止到2024年12月31日…就业率达90.61%…继续升学人数占总人数的75.15%」含升学，"
                 "实为毕业去向落实率（graduation_rate）"},
    346: {"kind": "quarantine", "expect": {"metric_code": "employment_rate", "level_scope": "硕士生",
                                           "value": 81.58, "confidence": "high"},
          "target_code": "graduation_rate",
          "why": "语义订正＋初次口径：原文「总体硕博初次就业率…硕士毕业生落实毕业去向人数62人…就业率为81.58%」"
                 "实为落实率（graduation_rate），但属初次口径且含表格串列污染，订正代码后隔离"},
    376: {"kind": "code", "expect": {"metric_code": "employment_rate", "level_scope": "本科生",
                                     "value": 87.88, "confidence": "high"},
          "target_code": "graduation_rate", "mark": "[CODE_CORRECTED]",
          "why": "原文「截止2025年12月31日…就业率达87.88%…继续升学人数占总人数的75.25%」含升学，"
                 "实为毕业去向落实率（graduation_rate）"},
    # ---- 语义待核 → 原文证实为境内外合计，订正为境内升学率 ----
    69: {"kind": "value", "expect": {"metric_code": "further_study_rate", "level_scope": "全体",
                                     "value": 23.00, "confidence": "high"},
         "target_value": 19.24, "mark": "[VALUE_CORRECTED]",
         "why": "原文毕业去向表证实 23.00% 为境内外升学合计（1946人/8462），"
                "其中境内升学 1628 人＝19.24%、境外留学 318 人＝3.76%；"
                "further_study_rate 对应境内升学率，故订正 23.00→19.24（同浙财 metric 223 先例）"},
    # ---- 方案 B：补 [CALIBER_TAG] 离校快照标注 ----
    114: {"kind": "caliber", "expect": {"metric_code": "further_study_rate", "level_scope": "全体",
                                        "value": 17.80, "confidence": "high"},
          "tag": "[CALIBER_TAG:离校快照(9/30)]",
          "why": "境内升学率 17.80% 语义正确（671人），报告数据截至 2024-09-30，按方案 B 补离校快照标注"},
    274: {"kind": "caliber", "expect": {"metric_code": "further_study_rate", "level_scope": "全体",
                                        "value": 5.67, "confidence": "high"},
          "tag": "[CALIBER_TAG:离校快照(12/1)]",
          "why": "境内升学率 5.67% 语义正确（168人），报告数据截至 2024-12-01，按方案 B 补离校快照标注"},
    355: {"kind": "caliber", "expect": {"metric_code": "further_study_rate", "level_scope": "全体",
                                        "value": 11.15, "confidence": "high"},
          "tag": "[CALIBER_TAG:离校快照(8/31)]",
          "why": "境内升学率 11.15% 语义正确（250人），报告数据截至 2025-08-31，按方案 B 补离校快照标注"},
    367: {"kind": "caliber", "expect": {"metric_code": "further_study_rate", "level_scope": "全体",
                                        "value": 20.66, "confidence": "high"},
          "tag": "[CALIBER_TAG:离校快照(8/31)]",
          "why": "国内升学率 20.66% 语义正确（362人），报告数据截至 2025-08-31，按方案 B 补离校快照标注"},
    378: {"kind": "caliber", "expect": {"metric_code": "further_study_rate", "level_scope": "全体",
                                        "value": 10.11, "confidence": "high"},
          "tag": "[CALIBER_TAG:离校快照(12/1)]",
          "why": "国内升学率 10.11% 语义正确（226人），报告数据截至 2025-12-01，按方案 B 补离校快照标注"},
    309: {"kind": "caliber", "expect": {"metric_code": "further_study_rate", "level_scope": "专科生",
                                        "value": 59.47, "confidence": "high"},
          "tag": "[CALIBER_TAG:离校快照(8/31)]",
          "why": "专科生升学率 59.47% 语义与已采口径一致（267人），报告数据截至 2024-08-31，按方案 B 补离校快照标注"},
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def connect(db: Path, readonly: bool) -> sqlite3.Connection:
    if readonly:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    else:
        con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    return con


def fingerprint_untouched(con: sqlite3.Connection, skip_ids: set[int]) -> tuple[str, int]:
    """C 桶待处置行之外全部行的逐列内容指纹 + 总行数（抗 WAL 检查点漂移）。"""
    cols = [r[1] for r in con.execute("PRAGMA table_info(ref_employment_metric)")]
    sel = ", ".join(f'coalesce(CAST("{c}" AS TEXT), \'\')' for c in cols)
    h = hashlib.sha256()
    total = 0
    for row in con.execute(f"SELECT metric_id, {sel} FROM ref_employment_metric ORDER BY metric_id"):
        total += 1
        if row["metric_id"] in skip_ids:
            continue
        h.update(("\x1f".join(str(x) for x in row) + "\n").encode("utf-8"))
    return h.hexdigest(), total


def matches_expect(r: sqlite3.Row, item: dict) -> str | None:
    """核验写库前原状态；对已处置行（含 docs 66 已订正行）直接放行以支持幂等/--check。"""
    e = item["expect"]
    note = r["note"] or ""
    if item["kind"] == "done":
        if (r["metric_code"], r["level_scope"], r["confidence"]) != (
                e["metric_code"], e["level_scope"], e["confidence"]):
            return f"metric {r['metric_id']} 代码/层次/置信度与已订正状态不符"
        if abs(float(r["value_num"]) - float(e["value"])) > 0.005:
            return f"metric {r['metric_id']} 值与已订正状态不符（{r['value_num']} ≠ {e['value']}）"
        if item["need"] not in note:
            return f"metric {r['metric_id']} 缺少 {item['need']} 订正标记"
        return None
    if is_target(r, item):
        return None
    if (r["metric_code"], r["level_scope"], r["confidence"]) != (
            e["metric_code"], e["level_scope"], e["confidence"]):
        return f"metric {r['metric_id']} 代码/层次/置信度与处置计划不符"
    if abs(float(r["value_num"]) - float(e["value"])) > 0.005:
        return f"metric {r['metric_id']} 值与处置计划不符（{r['value_num']} ≠ {e['value']}）"
    if item["kind"] == "quarantine" and note.startswith("[QUARANTINED]"):
        return f"metric {r['metric_id']} 已隔离但其它字段不符"
    return None


def target_of(r: sqlite3.Row, item: dict) -> dict:
    """计算单行的目标字段（只改允许改的列）。"""
    note = (r["note"] or "").rstrip()
    kind = item["kind"]
    if kind == "done":
        return {}
    out: dict = {}
    if kind == "quarantine":
        out["confidence"] = "low"
        if "target_code" in item:
            out["metric_code"] = item["target_code"]
        prefix = f"[QUARANTINED] {QUARANTINE_REASON}（{STAMP}）：{item['why']} "
        out["note"] = prefix + note
        return out
    if kind == "level":
        out["level_scope"] = item["target_scope"]
    elif kind == "code":
        out["metric_code"] = item["target_code"]
    elif kind == "value":
        out["value_num"] = item["target_value"]
    elif kind == "caliber":
        pass
    else:
        raise ValueError(f"未知处置类型 {kind}")
    prefix = (item.get("tag") + " " if item["kind"] == "caliber" else "")
    if item.get("mark"):
        prefix += f"[{item['mark']} {STAMP}] "
    prefix += item["why"] + " "
    if item["kind"] == "caliber":
        prefix += "按 2026-12-24 G-19 方案 B 带标注放行，不降级、不删库、不冒充年终值。 "
    out["note"] = prefix + note
    return out


def is_target(r: sqlite3.Row, item: dict) -> bool:
    kind = item["kind"]
    note = r["note"] or ""
    if kind == "done":
        return True  # 已由 matches_expect 校验
    if kind == "quarantine":
        return (r["confidence"] == "low" and note.startswith("[QUARANTINED]")
                and r["metric_code"] == item.get("target_code", r["metric_code"]))
    if kind == "level":
        return r["level_scope"] == item["target_scope"] and item["mark"] in note
    if kind == "code":
        return r["metric_code"] == item["target_code"] and item["mark"] in note
    if kind == "value":
        return abs(float(r["value_num"]) - float(item["target_value"])) < 0.005 and item["mark"] in note
    if kind == "caliber":
        return note.startswith(item["tag"]) and "[CALIBER_TAG:" in note
    return False


def snapshot_ok(generated_at: str, snapshots: Path) -> Path | None:
    try:
        t0 = datetime.fromisoformat(generated_at).timestamp() - 5
    except ValueError:
        return None
    cands = [p for p in snapshots.glob("*.db") if p.is_file() and p.stat().st_mtime >= t0]
    return max(cands, key=lambda p: p.stat().st_mtime) if cands else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--check", action="store_true", help="只读核验 C 桶已全部处置")
    ap.add_argument("--db", type=Path, default=DB)
    ap.add_argument("--audit", type=Path, default=AUDIT)
    ap.add_argument("--snapshots", type=Path, default=SNAPSHOTS)
    args = ap.parse_args()

    audit = json.loads(args.audit.read_text(encoding="utf-8"))
    c_rows = audit["buckets"]["C"]
    c_ids = {x["metric_id"] for x in c_rows}
    if c_ids != set(FIX_PLAN):
        print(f"FAIL 审计清单 C 桶 ({sorted(c_ids)}) 与处置计划 ({sorted(FIX_PLAN)}) 不一致")
        return 1

    con = connect(args.db, readonly=not args.apply)
    try:
        todo: list[tuple[sqlite3.Row, dict, dict]] = []
        for x in sorted(c_rows, key=lambda y: y["metric_id"]):
            mid = x["metric_id"]
            item = FIX_PLAN[mid]
            r = con.execute("SELECT * FROM ref_employment_metric WHERE metric_id=?", (mid,)).fetchone()
            if not r:
                print(f"FAIL metric {mid} 不存在")
                return 1
            e = item["expect"]
            # 审计清单记录原始 148 行；已处置行（含 docs 66 订正的 130/132）按目标态核验，跳过清单比对
            if not is_target(r, item) and (
                    r["metric_code"], r["grad_year"], r["level_scope"], round(float(r["value_num"]), 2)) != (
                    x["metric_code"], x["grad_year"], x["level_scope"], round(float(x["value"]), 2)):
                print(f"FAIL metric {mid} 行状态与审计清单不符")
                return 1
            err = matches_expect(r, item)
            if err:
                print(f"FAIL {err}")
                return 1
            if is_target(r, item):
                continue
            todo.append((r, item, target_of(r, item)))
        done_cnt = sum(1 for mid in FIX_PLAN if FIX_PLAN[mid]["kind"] == "done")
        print(f"C 桶 {len(c_rows)} 行（含已订正 {done_cnt} 行），待处置 {len(todo)} 行")
        for r, item, _ in todo:
            print(f"  #{r['metric_id']:>3} {item['kind']:<10} {r['metric_code']:<22}{r['grad_year']}"
                  f" {r['level_scope']:<4}{r['value_num']:>7} | {item['why'][:52]}")

        if not args.apply:
            before = sha256_file(args.db)
            if args.check:
                if todo:
                    print(f"FAIL --check：C 桶仍有 {len(todo)} 行未处置")
                    return 1
                print(f"PASS --check：C 桶 {len(c_rows)} 行均已处置完成")
                return 0
            after = sha256_file(args.db)
            ok_sha = before == after
            print(f"[干跑] 未写入；主库 SHA-256 前后{'一致' if ok_sha else '不一致'}：{before[:16]}")
            return 0 if ok_sha else 1

        snap = snapshot_ok(audit.get("generated_at", ""), args.snapshots)
        if not snap:
            print("FAIL 缺少晚于审计清单的一致性快照，拒绝写库；"
                  "先执行 python tools/db_snapshot.py create pre_emp_regate_c")
            return 1
        print(f"写前快照：{snap.name}")

        fp_before, total_before = fingerprint_untouched(con, c_ids)
        try:
            con.execute("BEGIN IMMEDIATE")
            for r, item, upd in todo:
                sets = ", ".join(f'"{k}"=?' for k in upd)
                params = list(upd.values()) + [r["metric_id"], r["note"] or ""]
                cur = con.execute(f"UPDATE ref_employment_metric SET {sets} WHERE metric_id=? AND coalesce(note,'')=?",
                                  params)
                if cur.rowcount != 1:
                    raise RuntimeError(f"metric {r['metric_id']} 乐观锁失败 rowcount={cur.rowcount}")
            bad = []
            for mid, item in FIX_PLAN.items():
                back = con.execute("SELECT * FROM ref_employment_metric WHERE metric_id=?", (mid,)).fetchone()
                if not back or not is_target(back, item):
                    bad.append(mid)
            fp_after, total_after = fingerprint_untouched(con, c_ids)
            if bad or fp_after != fp_before or total_after != total_before:
                raise RuntimeError(f"事务内读回失败 {bad} 或其余行指纹/总行数变化")
            con.commit()
        except Exception:
            con.rollback()
            raise

        total = con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
        active = con.execute(
            "SELECT COUNT(*) FROM ref_employment_metric WHERE confidence<>'low'").fetchone()[0]
        fp_post, total_post = fingerprint_untouched(con, c_ids)
        ok_all = not bad and total == total_before and fp_post == fp_before
        print(f"已处置 {len(todo)} 行；读回失败 {len(bad)} {bad}；总行数 {total}（不变={total == total_before}）；"
              f"其余行指纹不变={fp_post == fp_before}；ACTIVE 行 {active}")
        return 0 if ok_all else 1
    finally:
        con.close()


if __name__ == "__main__":
    raise SystemExit(main())
