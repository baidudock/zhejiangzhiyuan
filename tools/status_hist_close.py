#!/usr/bin/env python3
"""把 2019–2022 历史届次抽取队列结案（只改 status 台账，不碰指标库）。

## 背景（2026-12-24 拍板）

* 431 条 `status='discovered'` 是 2019–2022 历史届次 + 安粮 2 条的遗留队列；
  其中 82 条指标已于 2026-12-20 入库（`xxgk_hist_82_apply_result_20261219.json`），
  但 status 仍停在 discovered，台账比实际「待处理」多。
* 剩余 360 条里 141 条为站点/验证码/扫描件阻断（不绕行）、91 条正文无指标、
  128 条被口径闸门结构性拒收 —— 重抽不会有新候选，继续推进无边际价值。
* 拍板：冻结历史批量抽取，按缺口页口径结案；人工过闸（inbox）通道保留。

## 只动 status 台账

* 65 条「已有可采指标入库」→ `status='ok'`，补 `txt_path`/`text_chars`（缓存 TXT 实测）、
  `hist_metrics_applied`、`close_scope`/`closed_at`/`close_basis`/`close_note`。
* 其余 366 条 → `status='autoclosed'` + `close_reason`（封闭码表）+ `close_note` 等。
* **不写 `terminal_reason`**：gaps.py 的 `_blocked_urls()/_year_availability()` 会把带
  terminal_reason 的行当成「该校当前被阻断」，历史届次会被误读成 2026 缺口原因。
* 不写指标库；快照 → dry-run → --apply → 读回。

Usage:
    python tools/status_hist_close.py            # 预演（只读）
    python tools/status_hist_close.py --apply    # 备份 status 后写入并读回验收
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import sqlite3
import shutil
import hashlib
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "data" / "employment"
STATUS = BASE / "employment_report_status.json"
AUDIT = BASE / "xxgk_hist_93_caliber_audit_20261219.json"
LOG = BASE / ".xxgk_hist_extract_dryrun.log"
DB = ROOT / "data" / "gaokao.db"
CLOSED_AT = "2026-12-24"
APPLY_BASIS = "xxgk_hist_82_apply_result_20261219.json"
AUDIT_BASIS = "xxgk_hist_93_caliber_audit_20261219.json"
CLOSE_BASIS = ("xxgk_hist_2019_2022 抽取 dry-run 2026-12-18 + 定向复取 2026-12-19 + "
               "口径审计 2026-12-20")

# 封闭原因码表（前端/缺口页可直接引用；改码表必须同步这里与文档）
CLOSE_REASONS: dict[str, str] = {
    "captcha_gate": "校方页面/附件下载需验证码，按规则不绕过验证码，未取得正文",
    "network_error": "校方站点多次连接失败/超时，未取得正文",
    "attachment_error": "附件下载失败，未取得正文",
    "image_pdf": "原件为扫描件/图片型 PDF，OCR 后仍无可用文本",
    "short_body": "页面正文过短（仅标题/导航），无可用指标",
    "no_metric": "已取得正文，但未解析出符合口径的指标",
    "gate_rejected": "已抽取候选，但全部被口径闸门拒收（分学历未标层次/非年终/分项等）",
    "need_original": "候选与库内或邻年不一致，需回原件人工核对",
}


def _db_fp() -> tuple:
    con = sqlite3.connect(DB)
    try:
        row = con.execute(
            "SELECT COUNT(*), COALESCE(MAX(metric_id),0), "
            "COALESCE(SUM(CAST(value_num AS REAL)),0) FROM ref_employment_metric"
        ).fetchone()
    finally:
        con.close()
    h = hashlib.sha256(DB.read_bytes()).hexdigest()
    return row, h


def parse_log() -> dict[int, tuple[str, str]]:
    """日志按 1 起始序号对应 status 中 discovered 行顺序；返回 idx -> (school, tail)。"""
    out: dict[int, tuple[str, str]] = {}
    for ln in LOG.read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*\[(\d+)\]\s+(.+)$", ln)
        if not m:
            continue
        idx = int(m.group(1))
        rest = m.group(2).strip()
        parts = re.split(r"\s{2,}", rest, maxsplit=1)
        school = parts[0].strip()
        tail = parts[1].strip() if len(parts) > 1 else ""
        if len(parts) == 1:
            # 单空格行：切掉已知后缀
            for kw in (" 附件下载需验证码", " 附件取回失败", " 下载失败",
                       " 扫描件", " 正文过短"):
                if kw in rest:
                    school, tail = rest.split(kw, 1)
                    school = school.strip()
                    tail = (kw.strip() + " " + tail).strip()
                    break
        out[idx] = (school, tail)
    return out


def log_category(tail: str) -> str:
    if "验证码" in tail or "captcha" in tail:
        return "captcha_gate"
    if "扫描件" in tail:
        return "image_pdf"
    if "正文过短" in tail:
        return "short_body"
    if "下载失败" in tail:
        return "network_error"
    if "附件" in tail and ("失败" in tail or "error" in tail):
        return "attachment_error"
    m = re.search(r"候选\s*(\d+)→过闸\s*(\d+)", tail)
    if m:
        cand, kept = map(int, m.groups())
        if kept > 0:
            return "kept"
        return "gate_rejected" if cand > 0 else "no_metric"
    return "unknown"


def build_plan(statuses: list[dict], findings: list[dict],
               log: dict[int, tuple[str, str]]) -> tuple[list[dict], dict[str, Any]]:
    acc = collections.Counter()
    rej = collections.Counter()
    need = collections.Counter()
    txt_of: dict[tuple, str] = {}
    for x in findings:
        k = (x["school"], x["grad_year"])
        v = x.get("verdict") or ""
        if v.startswith("可采"):
            acc[k] += 1
        elif v == "不可采":
            rej[k] += 1
        else:
            need[k] += 1
        if x.get("txt"):
            txt_of[k] = x["txt"]

    discovered = [(i, s) for i, s in enumerate(statuses)
                  if s.get("status") == "discovered"]
    changes: list[dict] = []
    for pos, (i, s) in enumerate(discovered, 1):
        k = (s.get("school"), s.get("grad_year"))
        scope = "hist_2019_2022" if 2019 <= (s.get("grad_year") or 0) <= 2022 else "other_year"
        entry: dict[str, Any] = {"index": i, "school": k[0], "grad_year": k[1],
                                 "scope": scope}
        if acc.get(k):
            tp = Path(txt_of.get(k) or "")
            if not tp.is_absolute():
                tp = ROOT / tp
            text_chars = len(tp.read_text(encoding="utf-8")) if tp.is_file() else None
            entry.update({
                "new_status": "ok",
                "hist_metrics_applied": acc[k],
                "txt_path": str(tp) if tp.is_file() else None,
                "text_chars": text_chars,
                "close_note": (f"{s.get('grad_year')} 届历史报告已抽取并入库 "
                               f"{acc[k]} 条指标（2026-12-20 apply，{APPLY_BASIS}）"),
                "close_basis": APPLY_BASIS,
            })
        else:
            ls, tail = log.get(pos, ("", ""))
            cat = log_category(tail)
            if k in acc or k in rej or k in need:
                reason = "need_original" if need.get(k) else "gate_rejected"
            else:
                reason = cat if cat in CLOSE_REASONS else "no_metric"
            entry.update({
                "new_status": "autoclosed",
                "close_reason": reason,
                "close_note": CLOSE_REASONS[reason],
                "close_basis": CLOSE_BASIS,
            })
        changes.append(entry)

    summary = {
        "discovered_total": len(discovered),
        "to_ok": sum(1 for c in changes if c["new_status"] == "ok"),
        "to_autoclosed": sum(1 for c in changes if c["new_status"] == "autoclosed"),
        "metrics_applied_total": sum(c.get("hist_metrics_applied", 0) for c in changes),
        "by_reason": dict(collections.Counter(
            c.get("close_reason") for c in changes if c["new_status"] == "autoclosed")),
        "by_scope": dict(collections.Counter(c["scope"] for c in changes)),
        "ok_without_txt": sum(1 for c in changes
                              if c["new_status"] == "ok" and not c.get("txt_path")),
    }
    return changes, summary


def apply_changes(statuses: list[dict], changes: list[dict]) -> None:
    for c in changes:
        s = statuses[c["index"]]
        if c["new_status"] == "ok":
            s["status"] = "ok"
            if c.get("txt_path"):
                s["txt_path"] = c["txt_path"]
                s["text_chars"] = c["text_chars"]
            s["hist_metrics_applied"] = c["hist_metrics_applied"]
            s["close_scope"] = c["scope"]
            s["closed_at"] = CLOSED_AT
            s["close_basis"] = c["close_basis"]
            s["close_note"] = c["close_note"]
        else:
            s["status"] = "autoclosed"
            s["close_reason"] = c["close_reason"]
            s["close_scope"] = c["scope"]
            s["closed_at"] = CLOSED_AT
            s["close_basis"] = c["close_basis"]
            s["close_note"] = c["close_note"]


def verify(before: list[dict], after: list[dict], changes: list[dict]) -> list[str]:
    errs: list[str] = []
    if len(before) != len(after):
        errs.append(f"行数变化 {len(before)}→{len(after)}")
    idx_changed = {c["index"] for c in changes}
    for i, (b, a) in enumerate(zip(before, after)):
        if i not in idx_changed:
            if b != a:
                errs.append(f"未预期修改行 {i} {b.get('school')}")
        else:
            if a.get("status") not in ("ok", "autoclosed"):
                errs.append(f"行 {i} 状态异常 {a.get('status')}")
            for k in ("school", "grad_year", "official_url", "found_by",
                      "source_type", "xxgk_url", "xxgk_proof"):
                if b.get(k) != a.get(k):
                    errs.append(f"行 {i} 字段 {k} 被改")
    cnt = collections.Counter(s.get("status") for s in after)
    if cnt.get("discovered"):
        errs.append(f"仍有 discovered {cnt['discovered']} 条")
    if sum(int(s.get("hist_metrics_applied") or 0) for s in after) != 82:
        errs.append("hist_metrics_applied 合计 != 82")
    return errs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    raw = STATUS.read_text(encoding="utf-8")
    statuses = json.loads(raw)
    before = json.loads(raw)
    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    log = parse_log()

    # 校验日志序号与 discovered 顺序一致
    disc = [s for s in statuses if s.get("status") == "discovered"]
    mism = [i for i, s in enumerate(disc, 1)
            if log.get(i) and not (s.get("school") or "").startswith(log[i][0][:4])]
    if mism:
        print(f"[FATAL] 日志序号与 discovered 顺序不一致：{mism[:5]}")
        return 2

    changes, summary = build_plan(statuses, audit["findings"], log)
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    fp0 = _db_fp()
    if not args.apply:
        print("dry-run：未写任何文件。")
        return 0
    if not changes:
        print("无待结案行（幂等跳过）。")
        return 0

    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    bak = STATUS.with_name(f"employment_report_status.json.bak_{stamp}")
    shutil.copy2(STATUS, bak)
    apply_changes(statuses, changes)
    STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=1),
                      encoding="utf-8")

    after = json.loads(STATUS.read_text(encoding="utf-8"))
    errs = verify(before, after, changes)
    fp1 = _db_fp()
    if fp0 != fp1:
        errs.append(f"指标库发生变化：{fp0} → {fp1}")
    cnt = collections.Counter(s.get("status") for s in after)
    print("status 计数:", dict(cnt))
    print("备份:", bak.name)
    print("读回验收:", "PASS" if not errs else f"FAIL {errs[:5]}")
    return 0 if not errs else 1


if __name__ == "__main__":
    raise SystemExit(main())
