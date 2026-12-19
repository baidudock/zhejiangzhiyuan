#!/usr/bin/env python3
"""20 份 retry_net2 新文本的只读二次口径审计（用户选 1，不改库）。

复用同一套 extract + 两道闸门，再叠四层复核：
  1. 冲突审计硬规则（子群/公式/趋势下限/第三方/出国混入等）；
  2. 指标口径词与字段名是否匹配（毕业去向落实率 vs 就业率 vs 升学率）；
  3. 同校同指标跨年趋势突变（DB + 已恢复候选作上下文）；
  4. 同校/届/指标/层次多值冲突。

只读：不写 status / candidates / DB；新文本已在缓存里，本工具只读取。
输出：data/employment/xxgk_hist_net_retry2_caliber_audit_20261219.{json,md}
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
RETRY_REPORT = BASE / "xxgk_hist_net_retry2_20261219.json"
CAND_JSON = BASE / "xxgk_hist_2019_2022_candidates_dryrun.json"
STATUS = BASE / "employment_report_status.json"
DB = ROOT / "data" / "gaokao.db"
OUT_JSON = BASE / "xxgk_hist_net_retry2_caliber_audit_20261219.json"
OUT_MD = BASE / "xxgk_hist_net_retry2_caliber_audit_20261219.md"

# 指标 → (应出现的口径词, 不应出现的口径词)
CALIBER = {
    "graduation_rate": (r"毕业去向落实率|毕业率", r"初次就业率|就业率达"),
    "employment_rate": (r"就业率", r"毕业去向落实率"),
    "further_study_rate": (r"升学率|专转本|国内升学", r"出国|留学|境外"),
    "overseas_study_rate": (
        r"出国|留学|境外",
        r"国内升学|专转本|境内升学和出国（境）的比例|占全校出国（境）留学深造人数"),
    "avg_monthly_salary": (r"月均收入|平均月收入|月收入|平均薪酬|月薪|税前月均|月均工资",
                           r"年薪|年收入"),
}


WHOLE_NEAR = re.compile(r"全校|全体|总体|本校|我校|学校|毕业生|毕业生总体")


def value_index(snip: str, value) -> int:
    s = str(value)
    try:
        fv = float(value)
        if fv.is_integer():
            s = str(int(fv))
    except (TypeError, ValueError):
        pass
    return snip.find(s)


def hard_rule_false_positive(snip: str, value, reason: str) -> bool:
    """闸门硬规则扫整段片段，常把「总体值后的分性别/院系说明」误判成分项。"""
    i = value_index(snip, value)
    if i < 0:
        return False
    pre = snip[max(0, i - 45):i]
    post = snip[i + len(str(value)): i + len(str(value)) + 45]
    m = re.search(r"分项词「([^」]+)」", reason or "")
    if m:
        word = m.group(1)
        if word == "学院":
            # 「升学院校 / 留学院校」里的「学院」不是院系子群，排除这类复合词。
            hits = [x.start() for x in re.finditer("学院", snip)
                    if not re.search(r"(升学|留学)学院", snip[max(0, x.start() - 2):x.end() + 2])]
            in_pre = any(i - 45 <= h < i for h in hits)
            in_post = any(i <= h < i + len(str(value)) + 45 for h in hits)
            if in_pre:
                return False       # 分项词在价值之前，真红旗（如「会计金融学院…升学率为41.38%」）
            if in_post and WHOLE_NEAR.search(pre):
                return True        # 价值是全校/总体，院系只是后文说明
            if not in_pre and not in_post:
                return True
        else:
            if word in pre:
                return False
            if word in post and WHOLE_NEAR.search(pre):
                return True
            if word not in pre and word not in post:
                return True
    if "含出国/境外的合计深造率" in (reason or ""):
        tight = snip[max(0, i - 25):i]
        if not re.search(r"出国|留学|境外", tight):
            return True            # 出国是后文另一指标，不是本值口径
    return False


def near_value(snip: str, value) -> str:
    """口径词只在价值邻近判断；整段片段常同时列国内/国外两个率，整段匹配会假阳性。"""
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


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else ""


def load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def main() -> int:
    hashes_before = {k: sha(p) for k, p in {
        "status": STATUS, "candidates": CAND_JSON, "db": DB,
        "retry_report": RETRY_REPORT}.items()}

    hr = load_module("audit_hist_recover", ROOT / "tools" / "xxgk_hist_targeted_recover.py")
    ca = load_module("audit_conflict_rules", ROOT / "tools" / "employment_conflict_audit.py")
    upsert = load_module("audit_upsert_index", ROOT / "etl" / "employment_metric_upsert.py")

    rep = json.loads(RETRY_REPORT.read_text(encoding="utf-8"))
    cand_doc = json.loads(CAND_JSON.read_text(encoding="utf-8"))
    prior_cands = (cand_doc.get("candidates") or []) + (cand_doc.get("recovered_candidates") or [])
    retry_cands = rep.get("new_candidates_not_merged") or []

    ok_rows = [r for r in rep["rows"] if r.get("new_state") == "ok"]
    con = sqlite3.connect(f"file:{DB.resolve()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    schools = upsert.load_school_index(con)

    # 跨年上下文：DB + 已恢复候选 + 本次新候选
    ctx: dict[tuple, list[dict]] = collections.defaultdict(list)
    for sid, code, year, val in con.execute(
            "SELECT school_id,metric_code,grad_year,value_num FROM ref_employment_metric"
            " WHERE grad_year BETWEEN 2017 AND 2025"):
        ctx[(sid, code)].append({"year": year, "value": val, "via": "db"})
    for c in prior_cands + retry_cands:
        sid = schools.get((c.get("school") or "").strip())
        if sid:
            ctx[(sid, c["metric_code"])].append(
                {"year": c.get("grad_year"), "value": c.get("value"), "via": "recovered"})
    con.close()

    findings: list[dict] = []
    audited: list[dict] = []
    all_new: list[dict] = []
    for row in ok_rows:
        tag = hr.safe_name(f"{row['school']}_{row['grad_year']}")
        tp = hr.RECOVERED / f"{tag}.txt"
        if not tp.exists():
            continue
        text = tp.read_text(encoding="utf-8")
        status_rec = {"school": row["school"], "grad_year": row["grad_year"],
                      "title": "", "pdf_url": row.get("url", "")}
        cands, dropped = hr.gate_text(text, status_rec, row.get("url", ""))
        audited.append({"school": row["school"], "grad_year": row["grad_year"],
                        "domain": row.get("domain"), "chars": row.get("text_chars"),
                        "gate_kept": len(cands), "gate_dropped": dropped, "txt": str(tp.relative_to(ROOT))})
        for c in cands:
            x = hr.norm_c(c, status_rec, "retry_net2_caliber_audit")
            all_new.append(x)
            snip = re.sub(r"\s+", "", x.get("snippet") or "")
            verdicts, reasons = [], []

            # 1) 冲突审计硬规则（db_rows 为空时只吃硬规则，不用「需回原件」兜底）
            #    注意 decide 用 str(value) 在片段里定位邻文；5911.0 在原文只写 5911，
            #    不归一会让 find() 返回 -1、误取片段开头造成学历层错配假阳性。
            probe = dict(x)
            try:
                fv = float(x["value"])
                if fv.is_integer():
                    probe["value"] = int(fv)
            except (TypeError, ValueError):
                pass
            hv, hr_reason = ca.decide(probe, [])
            if hv == "不可采" and not hard_rule_false_positive(snip, x["value"], hr_reason):
                verdicts.append("不可采")
                reasons.append(("冲突审计硬规则", hr_reason))

            # 2) 指标口径词
            expect, forbid = CALIBER.get(x["metric_code"], (None, None))
            near = near_value(snip, x["value"])
            if expect and not re.search(expect, near):
                verdicts.append("需回原件")
                reasons.append(("口径词缺失", f"价值邻近未出现 {expect} 对应的口径词"))
            i = value_index(snip, x["value"])
            forbid_ctx = snip[max(0, i - 25):i] if i >= 0 else ""
            if forbid and re.search(forbid, forbid_ctx):
                verdicts.append("需回原件")
                reasons.append(("口径词冲突", f"价值前文出现 {forbid} 对应的异口径词"))

            # 3) 跨年趋势突变
            sid = schools.get(x["school"].strip())
            hist = ctx.get((sid, x["metric_code"]), []) if sid else []
            others = [h for h in hist if h["year"] and h["year"] != x["grad_year"]
                      and h["value"] is not None]
            near = sorted(others, key=lambda h: abs(int(h["year"]) - int(x["grad_year"])))[:3]
            trend_note = ""
            if near:
                base = near[0]["value"]
                diff = abs(float(x["value"]) - float(base))
                limit = max(1200, 0.3 * abs(float(base))) if x["metric_code"] == "avg_monthly_salary" else 20
                trend_note = f"邻年 {near[0]['year']} {base}（{near[0]['via']}），差 {diff:.2f}，阈值 {limit:.2f}"
                if diff > limit:
                    verdicts.append("需回原件")
                    reasons.append(("跨年突变", trend_note))
            else:
                trend_note = "无邻年上下文"

            # 4) 同校/届/指标/层次多值冲突
            k = (x["school"], x["grad_year"], x["metric_code"], x["level_scope"])
            siblings = [y for y in prior_cands + retry_cands
                        if (y.get("school"), y.get("grad_year"), y.get("metric_code"),
                            y.get("level_scope")) == k]
            if len({float(y["value"]) for y in siblings}) > 1:
                verdicts.append("需回原件")
                reasons.append(("同键多值", f"候选值 {sorted({float(y['value']) for y in siblings})}"))

            verdict = "不可采" if "不可采" in verdicts else (
                "需回原件" if verdicts else "可采候选（仅报告，未写库）")
            findings.append({
                "school": x["school"], "grad_year": x["grad_year"],
                "metric_code": x["metric_code"], "level_scope": x["level_scope"],
                "value": x["value"], "unit": x.get("unit"),
                "source_url": x.get("source_url"), "verdict": verdict,
                "reasons": [{"rule": r, "detail": d} for r, d in reasons],
                "trend_context": trend_note, "snippet": snip[:300],
            })

    counts = collections.Counter(f["verdict"] for f in findings)
    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": "retry_net2 新文本只读二次口径审计（不写库、不并入清单）",
        "read_only": True, "db_written": False,
        "policy": "闸门只是第一道；本审计再查子群误标/口径词/跨年突变/同键多值。红旗项一律暂不采信。",
        "summary": {
            "texts_audited": len(audited),
            "gate_kept": len(all_new),
            "findings": len(findings),
            "by_verdict": dict(counts),
        },
        "audited_texts": audited,
        "findings": findings,
        "integrity": {
            **{f"{k}_before": v for k, v in hashes_before.items()},
            **{f"{k}_after": sha(p) for k, p in {
                "status": STATUS, "candidates": CAND_JSON, "db": DB,
                "retry_report": RETRY_REPORT}.items()},
        },
    }
    ok = all(report["integrity"][f"{k}_before"] == report["integrity"][f"{k}_after"]
             for k in hashes_before)
    report["integrity_ok"] = ok
    OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    md = [
        "# retry_net2 新文本只读二次口径审计（2026-12-19）",
        "",
        f"- 审计文本 {len(audited)} 份；闸门通过 {len(all_new)} 条；"
        f"结论：{dict(counts)}",
        "- 只读证明：status / candidates / DB / retry 报告哈希前后一致 = " + str(ok),
        "",
        "## 逐条结论",
        "",
    ]
    for f in findings:
        md.append(f"### {f['school']} {f['grad_year']} {f['metric_code']} "
                  f"{f['value']}{f['unit'] or ''} — {f['verdict']}")
        md.append("")
        md.append(f"- 层次：{f['level_scope']}；跨年：{f['trend_context']}")
        if f["reasons"]:
            for r in f["reasons"]:
                md.append(f"- 红旗[{r['rule']}]：{r['detail']}")
        else:
            md.append("- 无红旗；仍仅作候选，未并入清单、未写库。")
        md.append(f"- 证据：{f['snippet']}")
        md.append("")
    md.append(f"机器可读：`{OUT_JSON.relative_to(ROOT)}`")
    OUT_MD.write_text("\n".join(md) + "\n", encoding="utf-8")

    print("审计文本", len(audited), "闸门通过", len(all_new), "结论", dict(counts))
    for f in findings:
        print(f"  [{f['verdict']}] {f['school']} {f['grad_year']} "
              f"{f['metric_code']} {f['value']}")
        for r in f["reasons"]:
            print(f"      {r['rule']}: {r['detail']}")
    print("只读校验:", "通过" if ok else "失败")
    print("报告:", OUT_MD.relative_to(ROOT), OUT_JSON.relative_to(ROOT))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
