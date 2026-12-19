#!/usr/bin/env python3
"""只读：批量重跑历史拒收的境内升学率候选，对照修复前旧闸门。

用途：验证 2026-12-17 的 further_study_rate 层次窄修 / 境内升学窄窗
到底新放行了哪些候选，逐条给出原文片段与已知过度放行模式命中情况。
不写 DB / status / candidates，只输出台账 JSON。

用法：
  python tools/regate_domestic_study_20261217.py
"""
from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

from employment_report_import import extract_candidates  # noqa: E402
import employment_discovered_extract as CUR  # noqa: E402

SRC = (ROOT / "etl" / "employment_discovered_extract.py").read_text(encoding="utf-8")

# ---- 构造「修复前」旧闸门：把两处 2026-12-17 窄修还原 ----
OLD_CALIBER = (
    '    if scope != "全体" and not any(k in subject for k in own):\n'
    '        return f"分学历口径标签未写明层次（{scope}）"\n'
)
NEW_CALIBER_START = "    level_in_wide = False\n"
NEW_CALIBER_END = '        return f"分学历口径标签未写明层次（{scope}）"\n'
OLD_STRICT = (
    '        if code == "further_study_rate" and re.search(\n'
    '                r"国内升学率|境内升学率", _nearest_label(flat, pos)) \\\n'
    '                and re.search(r"20\\d{2}届", flat[max(0, pos - 260):pos + 120]):\n'
    '            return None\n'
)


def build_legacy_module():
    src = SRC
    a = src.index(NEW_CALIBER_START)
    b = src.index(NEW_CALIBER_END, a) + len(NEW_CALIBER_END)
    src = src[:a] + OLD_CALIBER + src[b:]

    # strict：定位 _scope_here ... return None 整段，还原旧分支
    start = src.index('        if code == "further_study_rate" and re.search(',
                      src.index("    _scope_here = cand.get"))
    end = src.index("            return None\n", start) + len("            return None\n")
    assert "or (_scope_here" in src[start:end], "strict new branch marker missing"
    src = src[:start] + OLD_STRICT + src[end:]

    # 放在 etl/ 目录，使 __file__.parents[1] 仍指项目根，模块内路径常量不变
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".py", prefix="_legacy_gate_",
        dir=str(ROOT / "etl"), encoding="utf-8", delete=False,
    ) as tf:
        tf.write(src)
        tmp = Path(tf.name)
    try:
        spec = importlib.util.spec_from_file_location("_legacy_gate_20261217", tmp)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        tmp.unlink(missing_ok=True)
    return mod


LEG = build_legacy_module()

# ---- 已知过度放行模式（用于标注，不自动拒） ----
OVERPERMIT_PATTERNS = {
    "境内外合计": r"国[（(]?境[）)]?内外升学|境内外升学|国内外升学",
    "含出国出境": (r"含出国出境|含境外|含出国|其中国内升学[^。]{0,80}(?:出国|境外)"
                 r"|其中境内升学[^。]{0,80}(?:出国|境外|留学)"
                 r"|总体升学[^。]{0,80}(?:境外|出国|留学)"),
    "继续深造未写境内": r"继续深造",
    "第二学士学位": r"第二学士学位",
    "分项升学率": r"公费师范生|普通师范生|非师范生|男生|女生|生源地|各专业|各学院",
    "初次/离校/调研口径": r"初次|离校|调研",
}


def gate_path(mod, text: str, rec: dict, year, url, title):
    flat = re.sub(r"\s+", "", text)
    raw = []
    extract_candidates(text, rec, year, url, title, raw)
    k1, d1 = mod.apply_gate(raw, flat)
    k2, d2 = mod.apply_strict_gate(k1, flat)
    return raw, k1, k2, d1 + d2


def main():
    statuses = json.loads((ROOT / "data/employment/employment_report_status.json").read_text(encoding="utf-8"))
    db = sqlite3.connect(str(ROOT / "data/gaokao.db"))
    db_existing = {
        (r[0], r[1], r[2], r[3])
        for r in db.execute(
            "select s.name, m.grad_year, m.metric_code, m.value_num "
            "from ref_employment_metric m join core_school s on s.school_id=m.school_id"
        ).fetchall()
    }

    released = []       # 当前过闸、旧闸门拒收 -> 本次窄修新放行
    all_domestic = []   # 当前所有过闸的境内升学候选（含原本就过闸的）
    scanned = 0
    for rec in statuses:
        tp = rec.get("txt_path")
        if not tp or not Path(tp).exists():
            continue
        scanned += 1
        text = Path(tp).read_text(encoding="utf-8", errors="replace")
        url = rec.get("pdf_url") or rec.get("attachment_url") or rec.get("official_url") or ""
        try:
            _, _, cur_kept, _ = gate_path(CUR, text, rec, rec.get("grad_year"), url, rec.get("title") or "")
            _, _, leg_kept, _ = gate_path(LEG, text, rec, rec.get("grad_year"), url, rec.get("title") or "")
        except Exception as exc:
            print(f"WARN {rec.get('school')} {rec.get('grad_year')}: {exc}", file=sys.stderr)
            continue
        cur_dom = [c for c in cur_kept if c.get("metric_code") == "further_study_rate"]
        leg_dom = [c for c in leg_kept if c.get("metric_code") == "further_study_rate"]
        leg_keys = {
            (c.get("school"), c.get("grad_year"), c.get("metric_code"),
             c.get("value"), c.get("level_scope")) for c in leg_dom
        }
        for c in cur_dom:
            key = (c.get("school"), c.get("grad_year"), c.get("metric_code"),
                   c.get("value"), c.get("level_scope"))
            in_db = (c.get("school"), c.get("grad_year"), c.get("metric_code"),
                     c.get("value")) in db_existing
            hit = [k for k, pat in OVERPERMIT_PATTERNS.items()
                   if re.search(pat, c.get("snippet") or "")]
            row = {
                "school": c.get("school"), "grad_year": c.get("grad_year"),
                "value": c.get("value"), "level_scope": c.get("level_scope"),
                "label": c.get("label"), "snippet": c.get("snippet"),
                "new_by_fix": key not in leg_keys, "in_db": in_db,
                "overpermit_hits": hit, "source_url": c.get("source_url"),
            }
            all_domestic.append(row)
            if key not in leg_keys:
                released.append(row)

    out = {
        "scanned_reports": scanned,
        "all_current_domestic_kept": len(all_domestic),
        "newly_released_by_20261217_fix": len(released),
        "newly_released_not_in_db": sum(1 for r in released if not r["in_db"]),
        "newly_released_with_overpermit_hits": sum(1 for r in released if r["overpermit_hits"]),
        "released": released,
        "all_domestic": all_domestic,
    }
    p = ROOT / "data/employment/regate_domestic_study_20261217.json"
    p.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"scanned={scanned} current_domestic={len(all_domestic)} "
          f"newly_released={len(released)} not_in_db={out['newly_released_not_in_db']} "
          f"overpermit_hits={out['newly_released_with_overpermit_hits']}")
    for r in released:
        print(f"  {r['school']} {r['grad_year']} {r['value']} {r['level_scope']} "
              f"in_db={r['in_db']} hits={r['overpermit_hits']} | {(r['snippet'] or '')[:110]}")
    print(f"ledger -> {p}")


if __name__ == "__main__":
    main()
