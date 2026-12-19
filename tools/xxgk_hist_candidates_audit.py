"""只读审计：对 2019–2022 历史届次已入队的 429 条，用缓存的报告文本重跑
「抽取 + 两道闸门」，产出候选清单（不写库、不改 status、不改 candidates）。

dry-run 抽取（2026-12-18）已经把 278 份报告文本缓存在 data/employment/reports/，
本脚本只读这些 .txt，复用同一套 extract_candidates / apply_gate /
apply_strict_gate，结果写入：
  data/employment/xxgk_hist_2019_2022_candidates_dryrun.json
"""
from __future__ import annotations

import collections
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from employment_report_import import extract_candidates  # noqa: E402
from employment_discovered_extract import (  # noqa: E402
    apply_gate, apply_strict_gate, safe_name)

STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
REPORTS = ROOT / "data" / "employment" / "reports"
OUT = ROOT / "data" / "employment" / "xxgk_hist_2019_2022_candidates_dryrun.json"
YEARS = (2019, 2020, 2021, 2022)


def main() -> int:
    st = json.loads(STATUS.read_text(encoding="utf-8"))
    todo = [s for s in st if s.get("status") == "discovered"
            and s.get("grad_year") in YEARS]
    kept_all: list[dict] = []
    dropped_reasons: collections.Counter = collections.Counter()
    per_year = {y: {"targets": 0, "txt": 0, "kept": 0, "dropped": 0}
                for y in YEARS}
    for s in todo:
        y = s["grad_year"]
        per_year[y]["targets"] += 1
        tag = safe_name(f"{s['school']}_{y}")
        p = REPORTS / f"{tag}.txt"
        if not p.exists():
            continue
        per_year[y]["txt"] += 1
        text = p.read_text(encoding="utf-8")
        flat = re.sub(r"\s+", "", text)
        cands: list[dict] = []
        extract_candidates(text, s, y, s.get("pdf_url") or s.get("official_url") or "",
                           s.get("title") or "", cands)
        k1, d1 = apply_gate(cands, flat)
        k2, d2 = apply_strict_gate(k1, flat)
        per_year[y]["kept"] += len(k2)
        per_year[y]["dropped"] += len(d1) + len(d2)
        for d in d1 + d2:
            dropped_reasons[d.get("gate") or "?"] += 1
        for c in k2:
            kept_all.append({
                "school": c.get("school") or s["school"],
                "grad_year": y,
                "metric_code": c.get("metric_code"),
                "value": c.get("value"),
                "unit": c.get("unit"),
                "level_scope": c.get("level_scope"),
                "label": c.get("label"),
                "source_url": c.get("source_url"),
                "source_title": c.get("source_title"),
                "snippet": (c.get("snippet") or "")[:120],
            })

    out = {
        "generated_at": "2026-12-18",
        "scope": "2019–2022 历史届次（已入队 429 条）抽取+闸门 dry-run 候选",
        "read_only": True,
        "db_written": False,
        "targets": len(todo),
        "cached_txt": sum(v["txt"] for v in per_year.values()),
        "kept": len(kept_all),
        "per_year": per_year,
        "by_metric": dict(collections.Counter(c["metric_code"] for c in kept_all)),
        "top_gate_reasons": dropped_reasons.most_common(15),
        "candidates": kept_all,
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"targets {len(todo)} cached_txt {out['cached_txt']} kept {len(kept_all)}")
    for y in YEARS:
        print(y, per_year[y])
    print("by_metric", out["by_metric"])
    print("top gate reasons", dropped_reasons.most_common(8))
    print("->", OUT.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
