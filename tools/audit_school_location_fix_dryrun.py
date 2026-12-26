#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`school_location` 省份污染修复 · 只读 dry-run 清单（绝不写库）。

对应 2026-12-26 代码修复：
  1. `etl/school_fee_range.py` `_match_province()`：修掉路名（贺兰山西路→山西、
     菱湖南路→湖南、中山西路→山西等）与校名前缀（北京航空航天大学…校址浙江→北京）误抽省；
  2. `tools/school_location_backfill.py`：补校级校址时不再把 `core_school.province`
     （城市名「北京市」「杭州市」）原样写进 `school_location.province`，改用城市反查省份短名。

本工具只读活库（`mode=ro` + 运行前后 SHA-256 不变断言），输出三类互斥清单：
  A. 章程抽取行的省份修复建议（以 `core_school.province_std` 短名为交叉真值分「高置信」与「待人工复核」）；
  B. backfill 校级校址行 `province` 城市全称 → 省份短名归一（如 北京市→北京、杭州市→浙江）；
  C. 人工补丁行提示（`raw` 为说明文字而非地址时，自动抽取给不出省属正常，默认保留人工原值）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools"))

from etl.school_fee_range import extract_location, _MUNICIPALITY  # noqa: E402
from etl import city_province  # noqa: E402
from school_location_backfill import MARK  # noqa: E402

DB = ROOT / "data" / "gaokao.db"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_plan(con: sqlite3.Connection) -> dict:
    cs = {
        r[0]: {"name": r[1], "prov_std": r[2], "prov_short": city_province.to_province(r[2])}
        for r in con.execute("SELECT school_id, name, province_std FROM core_school")
    }
    rows = con.execute(
        "SELECT school_id, year, province, city, campus_name, raw FROM school_location ORDER BY school_id, year"
    ).fetchall()

    cat_a_high: list[dict] = []   # 章程抽取行：高置信修复（纠正后对齐 province_std 或清除矛盾污染省）
    cat_a_review: list[dict] = [] # 其它差异：待人工复核（含人工说明文字补丁行）
    cat_b: list[dict] = []        # backfill 行 province 短名化

    for sid, year, p, c, cam, raw in rows:
        info = cs.get(sid, {"name": "", "prov_std": None, "prov_short": None})
        truth = info["prov_short"]
        raw_s = raw or ""
        if raw_s == MARK:
            prov_short = (city_province.to_province(info.get("prov_std"))
                          or city_province.to_province(c))
            if prov_short != p:
                item = {
                    "school_id": sid, "name": info["name"], "year": year,
                    "old_province": p, "new_province": prov_short, "city": c,
                    "prov_std": info["prov_std"],
                }
                cat_b.append(item)
            continue

        np_, nc, _, _ = extract_location(raw_s)
        if (np_, nc) == (p, c):
            continue

        # 判断差异方向是否与 province_std 短名互证
        old_matches_std = (p == truth) if truth else True
        new_matches_std = (np_ == truth) if truth else True
        truth_short = truth
        item = {
            "school_id": sid, "name": info["name"], "year": year,
            "old_province": p, "new_province": np_,
            "old_city": c, "new_city": nc,
            "prov_std": info["prov_std"], "truth_short": truth_short,
            "raw": raw_s[:120],
            "note_like_raw": (p is not None and np_ is None and c is not None
                              and not any(ch in raw_s for ch in ("市", "区", "县"))),
        }
        improves_prov = False
        if np_ is not None and truth_short and np_ == truth_short and p != truth_short:
            improves_prov = True  # 错省纠为正省（如 山西→宁夏、北京→新疆、湖北→广西）
        elif p is not None and truth_short and p != truth_short and np_ is None:
            improves_prov = True  # 清除与真实省矛盾的污染省（如镇江中山西路误抽山西）
        elif p is None and np_ is not None and truth_short and np_ == truth_short:
            improves_prov = True  # 原本缺省，按地址补出正确省

        item["old_matches_std"] = old_matches_std
        item["new_matches_std"] = new_matches_std
        if improves_prov and (not item["note_like_raw"]):
            # 省份兜底（仅对已判定为 A 类高置信修复的少数行补全，不扩大 A 类范围）：
            #   ① 按新抽出的城市反查（镇江市→江苏）；② 仍无则用院校归属省 province_std 短名兜底
            #   （部分单省院校地址原文没写省名，如「河东区真理道27号」）。
            prov_fallback = ""
            if np_ is None and nc:
                cand = city_province.to_province(nc)
                if cand and (not truth or cand == truth):
                    np_, prov_fallback = cand, "city"
            if np_ is None and truth:
                np_, prov_fallback = truth, "prov_std"
            if np_ in _MUNICIPALITY and not nc:
                nc = np_  # 直辖市「市即省」，与 extract_location 既有口径一致
            base = "错省纠正为正省" if np_ is not None and p != truth_short else (
                "清除路名/矛盾污染省" if np_ is None else "补全省份")
            if prov_fallback == "city":
                base += "（按城市反查补全）"
            elif prov_fallback == "prov_std":
                base += "（按院校归属省兜底）"
            item.update({"new_province": np_, "new_city": nc,
                         "new_matches_std": (np_ == truth) if truth else True,
                         "province_fallback": prov_fallback, "reason": base})
            cat_a_high.append(item)
        else:
            item["reason"] = "人工说明类 raw 自动抽取不给省（建议保留人工原值）" if item["note_like_raw"] else "城市或边缘裸省差异，需人工复核"
            cat_a_review.append(item)

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total_rows": len(rows),
        "cat_a_high": cat_a_high,
        "cat_a_review": cat_a_review,
        "cat_b": cat_b,
        "cat_b_total_backfill_rows": con.execute(
            "SELECT COUNT(*) FROM school_location WHERE raw = ?", (MARK,)).fetchone()[0],
        "cat_b_new_eq_prov_std_short": sum(
            1 for x in cat_b if x["new_province"] == city_province.to_province(x["prov_std"])),
    }


def to_markdown(plan: dict, db_hash: str, note: str = "") -> str:
    a_high = plan["cat_a_high"]
    a_rev = plan["cat_a_review"]
    b = plan["cat_b"]
    reasons = Counter(x["reason"] for x in a_high)
    b_nonshort = sum(1 for x in b if x["old_province"] and x["old_province"].endswith("市"))
    b_lines = []
    for x in b[:40]:
        b_lines.append(f"| {x['school_id']} | {x['name']} | {x['year']} | {x['old_province']} | {x['new_province']} | {x['city'] or '—'} |")
    a_lines = []
    for x in a_high:
        a_lines.append(
            f"| {x['school_id']} | {x['name']} | {x['year']} | {x['old_province'] or '—'} → {x['new_province'] or 'NULL'} "
            f"| {x['old_city'] or '—'} → {x['new_city'] or 'NULL'} | {x['prov_std'] or '—'} | {x['reason']} | {x['raw'][:48]} |")

    out = [
        "# `school_location` 省份污染修复 · 只读 dry-run 清单",
        "",
        f"- 生成时间：{plan['generated_at']}",
        f"- 主库 SHA-256（运行前后不变）：`{db_hash}`",
        f"- `school_location` 总行数：**{plan['total_rows']:,}**；**本清单为只读生成，未直接写库**。",
        *([f"- 落地状态：{note}"] if note else []),
        "",
        "## 结论摘要",
        "",
        f"1. **A 类：章程抽取行高置信省份修复 `{len(a_high)}` 行**（自动抽取结果与 `core_school.province_std` 交叉互证）：",
        "   - " + "；".join(f"{k} {v} 行" for k, v in reasons.most_common()),
        f"2. **B 类：backfill 校级校址行 `province` 短名归一 `{len(b)}` 行**（原把 `core_school.province` 城市名如「北京市/杭州市」写进省份列；其中城市全称形态 {b_nonshort} 行，其余为城市短名等），`school_location_backfill.py` 代码已修好，未来增量不再产生。",
        f"3. **C 类：其它待人工复核/建议保留人工原值 `{len(a_rev)}` 行**（多为 `fill_school_province` 写入的人工核定说明行或县级市/新区裸省自动抽取保守留空，**默认不覆盖人工值**）。",
        "",
        "## A 类：章程抽取行高置信修复明细（建议未来受保护写库仅应用此类 + B 类）",
        "",
        "| school_id | 院校 | 年 | province 前→后 | city 前→后 | province_std 真值 | 理由 | raw 摘要 |",
        "|---|---|---:|---|---|---|---|---|",
        *a_lines,
        "",
        f"## B 类：backfill 行 province 城市名 → 省份短名（共 {len(b)} 行，前 40 条预览）",
        "",
        "| school_id | 院校 | 年 | 原 province | 建议 province | city |",
        "|---|---|---:|---|---|---|",
        *(b_lines or ["| — | — | — | — | — | — |"]),
        "",
        "## 使用建议与边界",
        "",
        "- 本脚本纯只读。若后续拍板落库，建议走受保护写库 7 步（快照 → dry-run → `--check` → 事务 apply + 读回 → `healthcheck --strict` / `data_authority_audit.py`）。",
        "- **切勿直接跑 `python etl/school_fee_range.py --apply` 来修这几行**：该入口会 `DELETE FROM school_location` 全量重建，抹掉 backfill 423 行与 `fill_school_province` 人工核定行，并连带重写学费表。应写定向 `UPDATE school_location SET province=?, city=? WHERE school_id=? AND year=?` 的专用受保护脚本。",
        "- C 类中人工核定说明行（如 `SX00010` 秦皇岛、`SX00049` 克拉玛依）自动抽取本就不该覆盖，保持现状。",
    ]
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="school_location 省份污染修复只读 dry-run 清单")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--out-dir", default=None, help="报告输出目录（不给则只打印摘要）")
    ap.add_argument("--note", default="", help="报告头部的落地状态说明（可选）")
    args = ap.parse_args()

    db_path = Path(args.db).resolve()
    before = sha256(db_path)
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        plan = build_plan(con)
    finally:
        con.close()
    after = sha256(db_path)
    assert before == after, "只读审计期间主库文件哈希变化！"

    plan["db_sha256"] = before
    md = to_markdown(plan, before, args.note)
    print(f"A 类高置信修复: {len(plan['cat_a_high'])} 行；"
          f"B 类 backfill 省份短名化: {len(plan['cat_b'])} 行；"
          f"C 类复核/保留人工值: {len(plan['cat_a_review'])} 行；DB sha256 未变={before == after}")

    if args.out_dir:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        md_path = out_dir / "school_location省份修复_dryrun清单_2026-12-26.md"
        js_path = out_dir / "school_location省份修复_dryrun清单_2026-12-26.json"
        md_path.write_text(md, encoding="utf-8")
        js_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"报告已写入：{md_path}\n{js_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
