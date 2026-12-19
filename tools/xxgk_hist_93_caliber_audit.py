#!/usr/bin/env python3
"""93 条历史候选的只读四层口径审计（用户选 1，不改库）。

对 `xxgk_hist_2019_2022_candidates_dryrun.json` 的 candidates(75) +
recovered_candidates(18) 全量过一遍，复用 retry2 审计的四层判据：
  1. 冲突审计硬规则（子群/公式/趋势下限/出国混入/第三方转载）
  2. 指标口径词与字段名匹配
  3. 同校同指标跨年突变（DB + 93 条候选作上下文）
  4. 同校/届/指标/层次多值冲突
只读缓存文本，不写 status / candidates / DB。

输出：data/employment/xxgk_hist_93_caliber_audit_20261219.{json,md}
"""
from __future__ import annotations

import collections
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
BASE = ROOT / "data" / "employment"
CAND_JSON = BASE / "xxgk_hist_2019_2022_candidates_dryrun.json"
STATUS = BASE / "employment_report_status.json"
DB = ROOT / "data" / "gaokao.db"
OUT_JSON = BASE / "xxgk_hist_93_caliber_audit_20261219.json"
OUT_MD = BASE / "xxgk_hist_93_caliber_audit_20261219.md"


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else ""


def load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def find_text(hr: Any, c: dict) -> Path | None:
    tag = hr.safe_name(f"{c['school']}_{c['grad_year']}")
    for folder in (hr.RECOVERED, hr.REPORTS):
        p = folder / f"{tag}.txt"
        if p.exists():
            return p
    return None


def near_value(snip: str, value) -> str:
    s = str(value)
    try:
        fv = float(value)
        if fv.is_integer():
            s = str(int(fv))
    except (TypeError, ValueError):
        pass
    i = snip.find(s)
    if i < 0:
        return snip[:200]
    return snip[max(0, i - 45): i + len(s) + 25]


def school_name_false_positive(snip: str, reason: str, school: str) -> bool:
    """「学院」只是学校名的一部分时，不算子群误标。"""
    m = re.search(r"分项词「([^」]+)」", reason or "")
    if not m or m.group(1) != "学院" or not school:
        return False
    start = snip.find(school)
    if start < 0:
        return False
    end = start + len(school)
    spans = [x.span() for x in re.finditer("学院", snip)]
    return bool(spans) and all(a >= start and b <= end for a, b in spans)


def main() -> int:
    before = {"status": sha(STATUS), "candidates": sha(CAND_JSON), "db": sha(DB)}
    hr = load_module("audit93_recover", ROOT / "tools" / "xxgk_hist_targeted_recover.py")
    ca = load_module("audit93_conflict", ROOT / "tools" / "employment_conflict_audit.py")
    upsert = load_module("audit93_upsert", ROOT / "etl" / "employment_metric_upsert.py")
    r2audit = load_module("audit93_rules",
                          ROOT / "tools" / "xxgk_hist_net_retry2_caliber_audit.py")
    CALIBER = dict(r2audit.CALIBER)
    CALIBER["region_zhejiang_share"] = (r"省内就业|省内", r"就业单位主要|职业主要|行业主要")

    doc = json.loads(CAND_JSON.read_text(encoding="utf-8"))
    cands = list(doc.get("candidates") or []) + list(doc.get("recovered_candidates") or [])
    print(f"审计候选 {len(cands)} 条（{len(doc.get('candidates') or [])} + "
          f"{len(doc.get('recovered_candidates') or [])}）", flush=True)

    con = sqlite3.connect(f"file:{DB.resolve()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    schools = upsert.load_school_index(con)
    ctx: dict[tuple, list[dict]] = collections.defaultdict(list)
    for sid, code, year, val in con.execute(
            "SELECT school_id,metric_code,grad_year,value_num FROM ref_employment_metric"
            " WHERE grad_year BETWEEN 2017 AND 2025"):
        ctx[(sid, code)].append({"year": year, "value": val, "via": "db"})
    con.close()
    for c in cands:
        sid = schools.get((c.get("school") or "").strip())
        if sid:
            ctx[(sid, c["metric_code"])].append(
                {"year": c.get("grad_year"), "value": c.get("value"), "via": "recovered"})

    by_key: dict[tuple, list[float]] = collections.defaultdict(list)
    for c in cands:
        by_key[(c["school"], c["grad_year"], c["metric_code"], c["level_scope"])].append(
            float(c["value"]))

    findings: list[dict] = []
    text_found = 0
    text_missing = 0
    for n, c in enumerate(cands, 1):
        p = find_text(hr, c)
        snip = re.sub(r"\s+", "", c.get("snippet") or "")
        reasons: list[tuple[str, str]] = []

        if p is None:
            text_missing += 1
            reasons.append(("原文缺失", "reports/ 与 xxgk_recovered/ 均无对应缓存文本，无法做邻文复核"))
        else:
            text_found += 1

        # 1) 硬规则；整数值归一，避免 5911.0 在原文只写 5911 时 find 假阳性
        probe = dict(c)
        try:
            fv = float(c["value"])
            if fv.is_integer():
                probe["value"] = int(fv)
        except (TypeError, ValueError):
            pass
        hv, detail = ca.decide(probe, [])
        if (hv == "不可采"
                and not school_name_false_positive(snip, detail, c.get("school", ""))
                and not r2audit.hard_rule_false_positive(snip, c["value"], detail)):
            reasons.append(("冲突审计硬规则", detail))

        # 2) 口径词
        expect, forbid = CALIBER.get(c["metric_code"], (None, None))
        near = near_value(snip, c["value"])
        if expect and not re.search(expect, near):
            reasons.append(("口径词缺失", f"价值邻近未出现 {expect} 对应的口径词"))
        i = r2audit.value_index(snip, c["value"])
        forbid_ctx = snip[max(0, i - 25):i] if i >= 0 else ""
        if forbid and re.search(forbid, forbid_ctx):
            reasons.append(("口径词冲突", f"价值前文出现 {forbid} 对应的异口径词"))

        # 3) 跨年突变
        sid = schools.get((c.get("school") or "").strip())
        hist = ctx.get((sid, c["metric_code"]), []) if sid else []
        others = [h for h in hist if h["year"] and h["year"] != c["grad_year"]
                  and h["value"] is not None]
        near = sorted(others, key=lambda h: abs(int(h["year"]) - int(c["grad_year"])))[:3]
        trend = "无邻年上下文"
        if near:
            base = near[0]["value"]
            diff = abs(float(c["value"]) - float(base))
            limit = max(1200, 0.3 * abs(float(base))) if c["metric_code"] == "avg_monthly_salary" else 20
            trend = f"邻年 {near[0]['year']} {base}（{near[0]['via']}），差 {diff:.2f}，阈值 {limit:.2f}"
            if diff > limit:
                reasons.append(("跨年突变", trend))
        else:
            trend = "无邻年上下文"

        # 4) 同键多值
        vals = by_key[(c["school"], c["grad_year"], c["metric_code"], c["level_scope"])]
        if len(set(vals)) > 1:
            reasons.append(("同键多值", f"同键候选值 {sorted(set(vals))}"))

        verdict = ("不可采" if any(r[0] in ("冲突审计硬规则", "口径词冲突", "同键多值")
                                   for r in reasons)
                   else "需回原件" if reasons else "可采候选（仅报告，未写库）")
        findings.append({
            "school": c["school"], "grad_year": c["grad_year"],
            "metric_code": c["metric_code"], "level_scope": c["level_scope"],
            "value": c["value"], "unit": c.get("unit"),
            "source_url": c.get("source_url"),
            "recovery": c.get("recovery", "first_pass"),
            "txt": str(p.relative_to(ROOT)) if p else "",
            "verdict": verdict,
            "reasons": [{"rule": r, "detail": d} for r, d in reasons],
            "trend_context": trend,
            "snippet": snip[:280],
        })
        if n % 20 == 0:
            print(f"  已审 {n}/{len(cands)}", flush=True)

    counts = collections.Counter(f["verdict"] for f in findings)
    rules = collections.Counter(r["rule"] for f in findings for r in f["reasons"])
    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": "93 条历史候选只读四层口径审计（不写库、不并入清单）",
        "read_only": True, "db_written": False,
        "summary": {
            "candidates": len(cands), "text_found": text_found,
            "text_missing": text_missing, "by_verdict": dict(counts),
            "by_rule": dict(rules.most_common()),
        },
        "findings": findings,
        "integrity": {
            **{f"{k}_before": v for k, v in before.items()},
            **{f"{k}_after": sha(p) for k, p in {
                "status": STATUS, "candidates": CAND_JSON, "db": DB}.items()},
        },
    }
    ok = all(report["integrity"][f"{k}_before"] == report["integrity"][f"{k}_after"]
             for k in before)
    report["integrity_ok"] = ok
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    md = [
        "# 93 条历史候选只读四层口径审计（2026-12-19）",
        "",
        f"- 候选 {len(cands)}；找到缓存文本 {text_found} / 缺失 {text_missing}",
        f"- 结论：{dict(counts)}",
        f"- 红旗规则：{dict(rules.most_common())}",
        "- 只读证明：" + str(ok),
        "",
        "## 红旗明细（可采候选不逐条列出，见 JSON）",
        "",
    ]
    for f in findings:
        if f["verdict"] == "可采候选（仅报告，未写库）":
            continue
        md.append(f"### {f['school']} {f['grad_year']} {f['metric_code']} "
                  f"{f['value']}{f['unit'] or ''} — {f['verdict']}")
        md.append("")
        md.append(f"- 层次：{f['level_scope']}；来源：{f['recovery']}；跨年：{f['trend_context']}")
        for r in f["reasons"]:
            md.append(f"- 红旗[{r['rule']}]：{r['detail']}")
        md.append(f"- 证据：{f['snippet']}")
        md.append("")
    md.append(f"机器可读：`{OUT_JSON.relative_to(ROOT)}`")
    OUT_MD.write_text("\n".join(md) + "\n", encoding="utf-8")

    print("\n== 汇总 ==")
    print("结论", dict(counts))
    print("红旗", dict(rules.most_common()))
    print("只读校验:", "通过" if ok else "失败")
    print("报告:", OUT_MD.relative_to(ROOT), OUT_JSON.relative_to(ROOT))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
