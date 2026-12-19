"""量化「8/31 离校快照口径」这一未决问题到底卡住哪些值（只读）。

背景：
    上海电力 11 届报告全部使用离校快照截止日（8/31 或 9/1），只有 2023 届
    另有一条 2023-12-08 的研究生口径。闸门对 `graduation_rate` 有报告级截止日
    检查，对 `employment_rate` 没有（已知缺口，单独拍板）；`further_study_rate`
    在本项目里按「境内升学、报告有年终佐证」处理。

    于是「离校快照的境内升学率能不能作画像口径」这个问题，实际上卡住了
    一批值。本脚本把**这批值逐条列出来**，区分三类阻断原因：
      A. 仅因离校快照口径待拍板（拍板「认可」即可入库）
      B. 口径问题之外另有硬伤（如旧「就业率」公式含升学，与字典定义冲突）
      C. 与口径无关、不受影响（已可直接入库）

    本脚本**只读**：不改库、不改 candidates、不改 status。

用法：
    python tools/shiep_caliber_scope_20261217.py
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from employment_report_import import extract_candidates  # noqa: E402
import employment_discovered_extract as G  # noqa: E402

BASE = ROOT / "data" / "employment"
FETCH_LEDGER = BASE / "shiep_all_years_fetch_20261217.json"
OUT = BASE / "shiep_caliber_scope_20261217.json"

# 报告级截止日措辞：非 12-31 者即离校快照
CUT_RE = re.compile(r"数据(?:统计)?截止日期为\s*(\d{4})\s*年\s*(\d{1,2})\s*月")
SNAPSHOT_RE = re.compile(r"截止到\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"
                          r"|截至\s*(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")

# 旧「就业率」公式：已就业人数 ÷ 毕业生总数（含升学），与字典定义冲突。
# ★ 必须**整篇报告级**判定，不能只看值的所在句：
#   2014 届的值句只写「按照教育部公布的就业率计算公式……总体就业率为95.05%」，
#   公式定义在报告别处（「毕业生就业率=（已毕业就业人数÷毕业生总人数）×100%」），
#   只扫值句会漏判 → 2014 会被错标成「仅口径待拍板」。
LEGACY_EMPLOYMENT_FORMULA = re.compile(
    r"就业率\s*[=＝]\s*[（(]\s*(?:已毕业|已)?(?:就业|签约)[^）)]{0,30}÷\s*毕业生[^）)]{0,30}[）)]")
# 升学被列进「就业形式」明细 → 就业人数已含升学（2014 届实证：2437+127=2564）
STUDY_IN_EMPLOYMENT_FORMS = re.compile(
    r"(?:签协议|合同就业|劳动合同形式就业|其他形式就业)[^。；]{0,200}升学")


def report_cutoff(text: str) -> dict:
    flat = re.sub(r"\s+", "", text)
    m = CUT_RE.search(flat)
    if m:
        y, mo = int(m.group(1)), int(m.group(2))
        return {"declared": f"{y}-{mo:02d}", "is_year_end": (mo == 12),
                "kind": "report_declared"}
    snaps = []
    for mm in SNAPSHOT_RE.finditer(flat):
        g = [x for x in mm.groups() if x]
        snaps.append(f"{int(g[0]):04d}-{int(g[1]):02d}-{int(g[2]):02d}")
    if snaps:
        return {"declared": snaps[0], "declared_all": sorted(set(snaps)),
                "is_year_end": any(s.endswith("-12-31") for s in snaps),
                "kind": "value_sentence"}
    return {"declared": None, "is_year_end": None, "kind": "none"}


def main() -> int:
    led = json.loads(FETCH_LEDGER.read_text(encoding="utf-8"))
    rows: list[dict] = []
    year_summary: list[dict] = []

    for r in led["results"]:
        school = r.get("school") or ""
        year = r.get("grad_year")
        if r.get("status") != "fetched":
            year_summary.append({"school": school, "grad_year": year,
                                 "status": "no_attachment", "kept": 0,
                                 "blocked_A": 0, "blocked_B": 0})
            continue

        text = Path(r["txt_path"]).read_text(encoding="utf-8")
        flat = re.sub(r"\s+", "", text)
        rec = {"school": school, "title": r["title"], "grad_year": year,
               "official_url": r["url"], "source_url": r.get("attachment_url") or "",
               "pdf_sha256": r.get("pdf_sha256")}
        raw: list[dict] = []
        extract_candidates(text, rec, year, r.get("attachment_url") or "", r["title"], raw)
        kept1, dropped1 = G.apply_gate(raw, flat)
        kept, dropped2 = G.apply_strict_gate(kept1, flat)

        cut = report_cutoff(text)
        rec["report_cutoff"] = cut

        # 报告级口径判定
        legacy_formula = bool(LEGACY_EMPLOYMENT_FORMULA.search(flat))
        study_in_forms = bool(STUDY_IN_EMPLOYMENT_FORMS.search(flat))
        rec["legacy_employment_formula"] = legacy_formula
        rec["study_listed_in_employment_forms"] = study_in_forms

        n_a = n_b = 0
        for c in kept:
            snippet = c.get("snippet") or ""
            code = c["metric_code"]
            # B 类：口径之外的硬伤——旧就业率公式含升学（报告级判定）
            legacy = bool(code == "employment_rate"
                          and (legacy_formula or study_in_forms))
            # A 类：仅因离校快照口径待拍板
            snap_only = (not cut.get("is_year_end")) and not legacy
            item = {
                "school": school, "grad_year": year,
                "metric_code": code, "value": c["value"],
                "level_scope": c.get("level_scope"),
                "snippet": snippet[:150],
                "source_url": c.get("source_url") or "",
                "block_class": "B" if legacy else ("A" if snap_only else "C"),
                "block_reason": (
                    "报告级旧「就业率」公式为「已就业人数÷毕业生总人数」（含升学），"
                    "与字典定义（不含升学）冲突"
                    if legacy else
                    ("报告截止日为离校快照（%s），口径是否认可待拍板" % cut.get("declared")
                     if snap_only else "无口径阻断")),
                "legacy_formula_defined": legacy_formula,
                "study_listed_in_employment_forms": study_in_forms,
            }
            rows.append(item)
            if legacy:
                n_b += 1
            elif snap_only:
                n_a += 1

        year_summary.append({"school": school, "grad_year": year,
                             "status": "ok", "kept": len(kept),
                             "blocked_A": n_a, "blocked_B": n_b,
                             "dropped": len(dropped1) + len(dropped2),
                             "report_cutoff": cut})

    cls = {"A": [], "B": [], "C": []}
    for x in rows:
        cls[x["block_class"]].append(x)

    out = {
        "generated_at": "2026-12-17T22:05:00+08:00",
        "read_only": True,
        "question": "8/31（或 9/1）离校快照报告的境内升学率 / 就业率能否作画像口径",
        "counts": {"kept_total": len(rows),
                   "A_仅口径待拍板": len(cls["A"]),
                   "B_另有硬伤": len(cls["B"]),
                   "C_无阻断": len(cls["C"])},
        "year_summary": year_summary,
        "class_A": cls["A"], "class_B": cls["B"], "class_C": cls["C"],
        "note": ("A 类：只要拍板「认可离校快照口径」即可入库；"
                 "B 类：即使认可口径也不可入库（公式与字典定义冲突）；"
                 "C 类：与本问题无关。"),
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    print(f"总放行候选 {len(rows)}")
    print(f"  A  仅因离校快照口径待拍板  {len(cls['A'])}")
    print(f"  B  口径之外另有硬伤        {len(cls['B'])}")
    print(f"  C  与本问题无关            {len(cls['C'])}")
    print()
    for y in year_summary:
        print(f"  {y['school']} {y['grad_year']}  kept={y.get('kept')} "
              f"A={y.get('blocked_A')} B={y.get('blocked_B')} "
              f"cutoff={y.get('report_cutoff', {}).get('declared')}")
    print()
    for x in cls["A"] + cls["B"]:
        print(f"  [{x['block_class']}] {x['school']} {x['grad_year']} "
              f"{x['metric_code']}={x['value']}  {x['block_reason']}")
    print(f"\n台账已写入 {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
