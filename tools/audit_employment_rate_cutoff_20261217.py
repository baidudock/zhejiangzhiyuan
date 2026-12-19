"""只读审计：employment_rate 分支缺报告级口径检查，是否已污染库内 26 条 employment_rate。

背景：`apply_strict_gate` 的 graduation_rate 分支有 `_report_cutoff_reason(flat)`
（报告级 8/31 / 9/1 → 整份非年终拒收），但 employment_rate 分支**没有**这一道。
上海电力学院 2014「截止到2014年9月1日，学校2014届毕业生的总体就业率为95.05%」
因此过了闸。

本脚本：
1) 对库内每条 employment_rate，用其报告全文跑当前闸门，看是否仍过闸；
2) 对过闸的，报告其报告级口径（8/31 / 9/1 / 12-31 / 无声明）与口径措辞；
3) 统计同类：库内 graduation_rate 是否有非年终值（对照组）。

只读，不写库。
"""
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
import employment_discovered_extract as G  # noqa: E402

STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
DB = ROOT / "data" / "gaokao.db"


def flat(p: Path) -> str:
    return re.sub(r"\s+", "", p.read_text(encoding="utf-8"))


def main() -> None:
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    by_key = {}
    for s in statuses:
        if s.get("txt_path"):
            by_key.setdefault((s["school"], s.get("grad_year")), s)

    rows = con.execute(
        "select m.metric_id, s.name, m.grad_year, m.metric_code, m.level_scope,"
        " m.value_num, m.source_url, m.note"
        " from ref_employment_metric m join core_school s on s.school_id=m.school_id"
        " where m.metric_code='employment_rate' order by s.name, m.grad_year").fetchall()
    print(f"库内 employment_rate {len(rows)} 条\n")

    findings = []
    for r in rows:
        rec = by_key.get((r["name"], r["grad_year"]))
        if not rec:
            findings.append({"metric_id": r["metric_id"], "school": r["name"],
                             "grad_year": r["grad_year"], "value": r["value_num"],
                             "level_scope": r["level_scope"],
                             "state": "no_report_cached", "risk": "unknown"})
            continue
        txt = flat(Path(rec["txt_path"]))
        rc = G._report_cutoff_reason(txt)
        has_ye = bool(re.search(r"年终|12月31日|年底", txt))
        v = str(r["value_num"])
        pos = txt.find(v)
        sent_ctx = txt[max(0, pos - 120): pos + 60] if pos >= 0 else ""
        # 该值所在分句里的非年终日期
        non_ye = []
        for mm in re.finditer(re.escape(v), txt):
            ctx = G._norm_cutoff_text(txt[max(0, mm.start() - 160): mm.start()])
            ds = list(G.DATE_CTX_RE.finditer(ctx))
            if ds and not (ds[-1].group(1) == "12" and ds[-1].group(2) == "31"):
                non_ye.append(f"{ds[-1].group(1)}月{ds[-1].group(2)}日")
        risk = "high" if (rc or non_ye) and not has_ye else ("low" if has_ye else "mid")
        findings.append({
            "metric_id": r["metric_id"], "school": r["name"], "grad_year": r["grad_year"],
            "value": r["value_num"], "level_scope": r["level_scope"],
            "source_url": r["source_url"],
            "report_cutoff": rc, "has_yearend": has_ye,
            "value_ctx_non_yearend_dates": non_ye,
            "snippet": sent_ctx[:220],
            "state": "report_cached", "risk": risk,
        })

    print(f"{'学校':<22}{'届':>6}{'值':>8}  {'报告级口径':<28}{'值句日期':<12}风险")
    for f in findings:
        print(f"{f['school'][:20]:<22}{f['grad_year']:>6}{f['value']:>8}  "
              f"{(f.get('report_cutoff') or '无声明'):<28}"
              f"{','.join(f.get('value_ctx_non_yearend_dates') or []) or '-':<12}{f['risk']}")

    hi = [f for f in findings if f["risk"] == "high"]
    print(f"\n高风险（无年终佐证但口径非年终）：{len(hi)} 条")
    for f in hi:
        print(f"  metric {f['metric_id']} {f['school']} {f['grad_year']} "
              f"{f['value']} {f['level_scope']} | {f.get('report_cutoff')}")
        print(f"     {f.get('snippet', '')[:150]}")

    out = ROOT / "data" / "employment" / "employment_rate_cutoff_audit_20261217.json"
    out.write_text(json.dumps({
        "generated_at": "2026-12-17",
        "issue": "apply_strict_gate 的 employment_rate 分支缺少 graduation_rate 分支已有的"
                 " 报告级口径检查（_report_cutoff_reason），非年终快照报告的就业率可能入库。",
        "total_employment_rate_rows": len(rows),
        "high_risk": len(hi),
        "findings": findings,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n清单写入 {out}")


if __name__ == "__main__":
    main()
