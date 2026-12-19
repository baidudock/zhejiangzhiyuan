"""G-19b 就业指标**增量**导入器（只增不改）。

为什么需要它：
    `employment_import.py --apply` 会先 DELETE 整表再按 seed 重灌。
    当前库内 317 条里有 35 条是 seed 无法复现的合法值（历史批次），
    整表重灌会把它们静默删掉。本脚本只做「库里没有的业务键才插入」。

业务键 = (school_id, metric_code, grad_year, level_scope, source_url)
    —— 与 ref_employment_metric 的 UNIQUE 约束**完全一致**。
    ★ 约束里带 source_url，意味着同一指标允许多来源并存（这是有意的：
      不同报告口径可能不同，靠 source_type/confidence 区分）。
      所以「同键不同源」不算冲突，只有「同源重抽值不同」才是真冲突。

三种处理：
    1. 完整键不存在、且同业务键下没有更权威的同值记录 → INSERT
    2. 完整键已存在且值一致(±0.02)                    → 跳过（幂等）
    3. 同业务键下已有记录但值都不同                     → 落 conflict 报告
       子类 A「同源重抽不一致」：source_url 相同、值不同 → 必有一方错，
                                  先查清再决定，绝不覆盖。
       子类 B「异源不一致」    ：来源不同 → 允许并存，但记录以便人工复核。

值域校验（走 ref_employment_indicator 字典，不硬编码阈值）：
    value_kind='rate'  → 必须在 [valid_min, valid_max]
    unit 必须与 unit_canonical 一致（元/月 vs 元 是历史事故点）

用法：
    python etl/employment_metric_upsert.py                # 干跑，只出报告
    python etl/employment_metric_upsert.py --apply        # 写入
    python etl/employment_metric_upsert.py --report out.json
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
CANDIDATES = ROOT / "data" / "employment" / "employment_report_candidates.json"
VALUE_EPS = 0.02


def load_school_index(con: sqlite3.Connection) -> dict[str, str]:
    """校名 → canonical school_id。别名归并后落到 merged_into。

    ★ 2026-12-17：必须**同时消费 core_school_alias**（更名旧称 → 现行院校）。
      漏读别名表的实际后果：旧校名届次（上海电力学院 2014–2017）会被归入
      「校名未匹配」静默丢弃——报告已抓到手、闸门也判过了，却进不了库。
      别名不覆盖 core_school 的直接名（setdefault）：现行名永远优先，
      否则别名将把现行院校指向别的学校。
    """
    idx: dict[str, str] = {}
    merged: dict[str, str] = {}
    for sid, name, raw, short, merged_into in con.execute(
            "SELECT school_id, name, name_raw, short_name, merged_into FROM core_school"):
        merged[sid] = merged_into
        canon = merged_into or sid
        for n in (name, raw, short):
            if n and n.strip():
                idx.setdefault(n.strip(), canon)
    for alias, sid in (con.execute("SELECT alias, school_id FROM core_school_alias")
                       if con.execute("SELECT 1 FROM sqlite_master WHERE type='table'"
                                      " AND name='core_school_alias'").fetchone()
                       else []):
        a = (alias or "").strip()
        if not a or sid not in merged:
            continue  # 悬空别名不解析，避免指向不存在的院校
        idx.setdefault(a, merged[sid] or sid)
    return idx


def load_dict(con: sqlite3.Connection) -> dict[str, dict]:
    return {
        r["metric_code"]: dict(r)
        for r in con.execute("SELECT * FROM ref_employment_indicator")
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--candidates", default=str(CANDIDATES))
    ap.add_argument("--report", default="")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    schools = load_school_index(con)
    indicators = load_dict(con)

    existing: dict[tuple, list[tuple[float, str]]] = defaultdict(list)
    existing_full: set[tuple] = set()
    for r in con.execute(
            "SELECT school_id, metric_code, grad_year, level_scope, value_num, source_url"
            " FROM ref_employment_metric"):
        bk = (r["school_id"], r["metric_code"], r["grad_year"], r["level_scope"])
        existing[bk].append((r["value_num"], r["source_url"] or ""))
        existing_full.add(bk + (r["source_url"] or "",))

    cands = json.loads(Path(args.candidates).read_text(encoding="utf-8"))

    to_insert: list[dict] = []
    skipped_dup: list[dict] = []
    conflicts: list[dict] = []
    rejected: list[dict] = []
    unmatched: list[dict] = []

    for x in cands:
        school = (x.get("school") or "").strip()
        sid = schools.get(school)
        if not sid:
            unmatched.append({"school": school, "reason": "校名无法匹配 core_school"})
            continue

        code = x["metric_code"]
        ind = indicators.get(code)
        if not ind:
            rejected.append({**x, "reason": f"metric_code={code} 不在字典中"})
            continue

        val = x.get("value")
        if val is None:
            rejected.append({**x, "reason": "value 为空"})
            continue

        # 值域：用字典的 valid_min/valid_max，不自己拍阈值
        vmin, vmax = ind["valid_min"], ind["valid_max"]
        if vmin is not None and val < vmin:
            rejected.append({**x, "reason": f"低于字典下界 {vmin}"})
            continue
        if vmax is not None and val > vmax:
            rejected.append({**x, "reason": f"高于字典上界 {vmax}"})
            continue

        # 单位：字典的 unit_canonical 是唯一口径
        unit = x.get("unit") or ind["unit_canonical"]
        if unit != ind["unit_canonical"]:
            rejected.append({**x, "reason": f"单位 {unit} ≠ 字典 {ind['unit_canonical']}"})
            continue

        bk = (sid, code, x["grad_year"], x["level_scope"])
        url = x.get("source_url") or ""
        full = bk + (url,)

        if full in existing_full:
            if any(abs(v - val) < VALUE_EPS for v, u in existing[bk] if u == url):
                skipped_dup.append(x)
            else:
                conflicts.append({**x, "kind": "same_source_redraw",
                                  "db_values": [v for v, u in existing[bk] if u == url],
                                  "db_sources": [url]})
            continue

        # 完整键不存在：看同业务键下有没有同值记录（同值即视为已覆盖，不重复插）
        same_bk = existing.get(bk, [])
        if any(abs(v - val) < VALUE_EPS for v, _ in same_bk):
            skipped_dup.append(x)
        elif same_bk:
            conflicts.append({**x, "kind": "cross_source_diff",
                              "db_values": [v for v, _ in same_bk],
                              "db_sources": sorted({u for _, u in same_bk})})
        else:
            to_insert.append(x)

    print(f"候选 {len(cands)} 条")
    print(f"  新增可写入      {len(to_insert)}")
    print(f"  已存在（跳过）  {len(skipped_dup)}")
    print(f"  值冲突（拒写）  {len(conflicts)}"
          f"  同源重抽 {sum(1 for x in conflicts if x['kind'] == 'same_source_redraw')}"
          f" / 异源不同 {sum(1 for x in conflicts if x['kind'] == 'cross_source_diff')}")
    print(f"  校验不过（拒写）{len(rejected)}")
    print(f"  校名未匹配      {len(unmatched)}")
    print("  新增分布：", dict(Counter(x["metric_code"] for x in to_insert)))
    print("  新增年份：", dict(Counter(x["grad_year"] for x in to_insert)))

    if args.report:
        Path(args.report).write_text(json.dumps({
            "to_insert": to_insert,
            "skipped_dup": skipped_dup,
            "conflicts": conflicts,
            "rejected": rejected,
            "unmatched": unmatched,
        }, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"  报告已写入 {args.report}")

    if not args.apply:
        print("\n[干跑] 未写入。确认后加 --apply。")
        con.close()
        return 0

    if not to_insert:
        print("\n无新增，未写入。")
        con.close()
        return 0

    n = 0
    seen: set[tuple] = set()
    skipped_same: list[tuple] = []
    try:
        for x in to_insert:
            ind = indicators[x["metric_code"]]
            sid = schools[x["school"].strip()]
            full = (sid, x["metric_code"], x["grad_year"], x["level_scope"],
                    x.get("source_url") or "")
            # 同一份报告可能对同一业务键产出多条候选（值不同），
            # 而 UNIQUE 键含 source_url —— 只能落一条。取**第一个**并在报告里留痕。
            if full in seen:
                skipped_same.append(full)
                continue
            seen.add(full)
            con.execute(
                """INSERT INTO ref_employment_metric
                   (school_id,metric_code,grad_year,level_scope,value_num,unit,
                    source_type,source_title,source_url,confidence,note)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, x["metric_code"], x["grad_year"], x["level_scope"],
                 x["value"], ind["unit_canonical"],
                 "official_school", x.get("source_title") or "",
                 x.get("source_url") or "",
                 "high", (x.get("snippet") or "")[:180]))
            n += 1
        con.commit()
    except Exception:
        con.rollback()
        raise
    print(f"\n已写入 {n} 条。")
    if skipped_same:
        print(f"同键同源重复 {len(skipped_same)} 条已跳过：")
        for k in skipped_same:
            print("  ", k[:4])
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
