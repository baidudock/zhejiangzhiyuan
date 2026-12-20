#!/usr/bin/env python3
"""按 93 条四层口径审计结论过滤后的最终 upsert 写库预演（只读，不写库）。

输入：
  - `data/employment/xxgk_hist_2019_2022_candidates_dryrun.json` 的 93 条候选
  - `data/employment/xxgk_hist_93_caliber_audit_20261219.json` 的逐条结论

过滤规则（不采信、不修补，只做剔除）：
  - 结论「可采候选（仅报告，未写库）」→ 进入 upsert 校验；
  - 结论「不可采」→ 剔除（含 3 组同源冲突 6 条 + 4 条口径错误）；
  - 结论「需回原件」→ 剔除（仅邻年突变，待人工回原件）。

校验：
  - 候选与审计结论必须**逐条**对得上（多重集相等），否则拒绝预演；
  - 守恒：可采 + 不可采 + 需回原件 == 93；
  - 可采内部不得再有同键多值 / 同键异源冲突（出现即拒绝，说明上游审计漏网）。

全程不写 `ref_employment_metric`、不改 status / candidates / 审计报告；
用 DB 文件哈希 + 指标行数前后对比证明未写。

用法：
    /c/Python314/python.exe tools/xxgk_hist_upsert_dryrun_final.py
"""
from __future__ import annotations

import collections
import contextlib
import hashlib
import importlib.util
import io
import json
import sqlite3
import sys
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "data" / "employment"
SRC = BASE / "xxgk_hist_2019_2022_candidates_dryrun.json"
AUDIT = BASE / "xxgk_hist_93_caliber_audit_20261219.json"
REAL_STATUS = BASE / "employment_report_status.json"
REAL_CANDS = BASE / "employment_report_candidates.json"
DB = ROOT / "data" / "gaokao.db"
REPORT = BASE / "xxgk_hist_upsert_dryrun_final_20261219.json"
VALUE_EPS = 0.02
CLEAN = "可采候选（仅报告，未写库）"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def metric_rows() -> int:
    con = sqlite3.connect(f"file:{DB.resolve()}?mode=ro", uri=True)
    try:
        return con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
    finally:
        con.close()


def load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def match_key(x: dict) -> tuple:
    """候选与审计结论的逐条配对键（审计 findings 不含 label/title，但值完全一致）。"""
    return (str(x.get("school", "")).strip(), x["metric_code"], int(x["grad_year"]),
            x["level_scope"], x.get("source_url") or "", round(float(x["value"]), 4))


def biz_key(x: dict) -> tuple:
    return (str(x.get("school", "")).strip(), x["metric_code"], int(x["grad_year"]),
            x["level_scope"])


def brief(x: dict) -> dict:
    return {k: x.get(k) for k in (
        "school", "grad_year", "metric_code", "value", "unit",
        "level_scope", "label", "source_url", "source_title")}


def main() -> int:
    src_sha_before = sha(SRC)
    audit_sha_before = sha(AUDIT)
    db_sha_before = sha(DB)
    rows_before = metric_rows()
    status_sha_before = sha(REAL_STATUS)
    cands_sha_before = sha(REAL_CANDS)

    data = json.loads(SRC.read_text(encoding="utf-8"))
    all_cands = list(data.get("candidates") or []) + list(data.get("recovered_candidates") or [])
    declared = data.get("combined_kept")
    if declared is not None and declared != len(all_cands):
        raise SystemExit(f"清单自述 combined_kept={declared}，实际候选 {len(all_cands)}，拒绝预演")

    audit = json.loads(AUDIT.read_text(encoding="utf-8"))
    findings = list(audit.get("findings") or [])
    if audit.get("db_written") is not False or audit.get("read_only") is not True:
        raise SystemExit("审计报告不是只读报告，拒绝预演")
    # 审计报告自身的只读完整性必须成立，否则结论不可用
    integ = audit.get("integrity") or {}
    if not audit.get("integrity_ok"):
        raise SystemExit("审计报告 integrity_ok 不为真，拒绝预演")
    if integ.get("db_before") != db_sha_before:
        raise SystemExit("审计报告记录的 db_before 与当前活库哈希不一致（期间有写入），"
                         "审计结论可能已过期，拒绝预演")

    # 1) 逐条配对：候选多重集 == 审计结论多重集
    s_cnt = collections.Counter(match_key(x) for x in all_cands)
    a_cnt = collections.Counter(match_key(f) for f in findings)
    if s_cnt != a_cnt:
        diff_s = list((s_cnt - a_cnt).items())[:5]
        diff_a = list((a_cnt - s_cnt).items())[:5]
        raise SystemExit(f"候选与审计结论不能逐条配对：仅源有 {diff_s} / 仅审计有 {diff_a}")

    # 2) 按结论分桶
    verdict_by_key: dict[tuple, dict] = {}
    for f in findings:
        k = match_key(f)
        if k in verdict_by_key:
            raise SystemExit(f"审计结论存在重复配对键：{k}")
        verdict_by_key[k] = f

    clean: list[dict] = []
    excluded: list[dict] = []
    for x in all_cands:
        f = verdict_by_key[match_key(x)]
        v = f["verdict"]
        if v == CLEAN:
            clean.append(x)
        elif v in ("不可采", "需回原件"):
            excluded.append({
                "verdict": v,
                "reasons": [f"{r['rule']}：{r['detail']}" for r in (f.get("reasons") or [])],
                "candidate": brief(x),
                "recovery": f.get("recovery"),
                "trend_context": f.get("trend_context"),
            })
        else:
            raise SystemExit(f"未知审计结论 {v!r}：{k}")

    n_clean = len(clean)
    n_bad = sum(1 for e in excluded if e["verdict"] == "不可采")
    n_orig = sum(1 for e in excluded if e["verdict"] == "需回原件")
    if n_clean + n_bad + n_orig != len(all_cands):
        raise SystemExit("守恒校验失败：可采 + 不可采 + 需回原件 != 源候选")
    if n_clean != 82 or n_bad != 9 or n_orig != 2:
        raise SystemExit(f"分桶数量与审计汇总不符：{n_clean}/{n_bad}/{n_orig}（期望 82/9/2）")

    # 3) 可采内部不允许同键多值 / 异源冲突（上游审计漏网即拒绝）
    by_biz: dict[tuple, list[dict]] = defaultdict(list)
    for x in clean:
        by_biz[biz_key(x)].append(x)
    residual = []
    for k, items in by_biz.items():
        vals = [float(x["value"]) for x in items]
        if len(items) > 1 and max(vals) - min(vals) > VALUE_EPS:
            residual.append({"key": list(k), "values": vals})
    if residual:
        raise SystemExit(f"可采集合内部仍有同键多值冲突，拒绝预演：{residual}")
    dup_same = sum(len(v) - 1 for v in by_biz.values() if len(v) > 1)

    with tempfile.TemporaryDirectory(prefix=".hist_upsert_final_", dir=BASE) as tmpdir:
        tmp = Path(tmpdir)
        tmp_cands = tmp / "candidates.json"
        tmp_report = tmp / "upsert_report.json"
        tmp_cands.write_text(
            json.dumps(clean, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

        upsert = load_module("hist_final_upsert", ROOT / "etl" / "employment_metric_upsert.py")
        old_argv = sys.argv
        try:
            sys.argv = ["employment_metric_upsert.py", "--candidates", str(tmp_cands),
                        "--report", str(tmp_report)]
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = upsert.main()
        finally:
            sys.argv = old_argv
        upsert_stdout = buf.getvalue()
        if rc != 0:
            print(upsert_stdout)
            raise SystemExit(f"upsert 干跑返回码 {rc}")
        rep = json.loads(tmp_report.read_text(encoding="utf-8"))

    rep.setdefault("skipped_dup", [])
    # upsert 侧守恒：提交给 upsert 的每条都必须落在某一类结果里
    upsert_buckets = (len(rep["to_insert"]) + len(rep["skipped_dup"]) + len(rep["conflicts"])
                      + len(rep["rejected"]) + len(rep["unmatched"]))
    if upsert_buckets != n_clean:
        raise SystemExit(f"upsert 侧守恒失败：{upsert_buckets} != {n_clean}")

    def dist(items: list[dict], field: str) -> dict:
        c = collections.Counter(str(x.get(field)) for x in items)
        return dict(sorted(c.items(), key=lambda kv: (-kv[1], kv[0])))

    to_insert = list(rep["to_insert"])
    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": str(SRC.relative_to(ROOT)),
        "audit_source": str(AUDIT.relative_to(ROOT)),
        "read_only": True,
        "db_written": False,
        "summary": {
            "source_candidates": len(all_cands),
            "clean_for_upsert": n_clean,
            "excluded_not_adoptable": n_bad,
            "excluded_need_original": n_orig,
            "dedup_same_value": dup_same,
            "upsert_to_insert": len(to_insert),
            "upsert_skipped_duplicate": len(rep["skipped_dup"]),
            "upsert_conflicts": len(rep["conflicts"]),
            "upsert_rejected": len(rep["rejected"]),
            "upsert_unmatched_school": len(rep["unmatched"]),
        },
        "insert_distribution": {
            "by_year": dist(to_insert, "grad_year"),
            "by_metric": dist(to_insert, "metric_code"),
            "by_level": dist(to_insert, "level_scope"),
        },
        "excluded": excluded,
        "clean_candidates": [brief(x) for x in clean],
        "upsert_report": rep,
        "upsert_stdout": upsert_stdout,
        "integrity": {
            "source_sha_before": src_sha_before,
            "source_sha_after": sha(SRC),
            "audit_sha_before": audit_sha_before,
            "audit_sha_after": sha(AUDIT),
            "db_sha_before": db_sha_before,
            "db_sha_after": sha(DB),
            "metric_rows_before": rows_before,
            "metric_rows_after": metric_rows(),
            "real_status_sha_before": status_sha_before,
            "real_status_sha_after": sha(REAL_STATUS),
            "real_candidates_sha_before": cands_sha_before,
            "real_candidates_sha_after": sha(REAL_CANDS),
        },
    }
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    s = report["summary"]
    print(upsert_stdout.rstrip())
    print(f"\n源候选 {s['source_candidates']} → 可采 {s['clean_for_upsert']} / "
          f"不可采 {s['excluded_not_adoptable']} / 需回原件 {s['excluded_need_original']}")
    print(f"可采同值去重 {s['dedup_same_value']}；进入 upsert {s['clean_for_upsert']} → "
          f"可新增 {s['upsert_to_insert']} / 已存在跳过 {s['upsert_skipped_duplicate']} / "
          f"冲突 {s['upsert_conflicts']} / 拒收 {s['upsert_rejected']} / "
          f"校名未匹配 {s['upsert_unmatched_school']}")
    for e in excluded:
        c = e["candidate"]
        print(f"  剔除[{e['verdict']}] {c['school']} {c['grad_year']} {c['metric_code']} "
              f"{c['value']}{c['unit']} <- {'；'.join(e['reasons'])[:90]}")
    print(f"报告: {REPORT.relative_to(ROOT)}")
    ok = (src_sha_before == report["integrity"]["source_sha_after"]
          and audit_sha_before == report["integrity"]["audit_sha_after"]
          and db_sha_before == report["integrity"]["db_sha_after"]
          and rows_before == report["integrity"]["metric_rows_after"]
          and status_sha_before == report["integrity"]["real_status_sha_after"]
          and cands_sha_before == report["integrity"]["real_candidates_sha_after"])
    print("只读校验:", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
