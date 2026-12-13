"""G-19 口径错值回采：只新增正确行 + 给旧行打 [SUPERSEDED]，不改旧值、不删原件。

用法：
  python tools/employment_recover_caliber.py            # dry-run，只报告
  python tools/employment_recover_caliber.py --apply    # 写库并写回滚清单

依据：docs/架构设计/37-隔离就业指标回采路线图.md P1。
四份官方正文均已缓存于 data/employment/reports/，本脚本不联网。
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import sqlite3
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
REPORTS = ROOT / "data" / "employment" / "reports"
ROLLBACK = ROOT / "data" / "employment" / "caliber_recovery_rollback.json"

PCT_RE = re.compile(r"^\d+(?:\.\d+)?%$")
STOP = {
    "院系", "专业", "人数", "占比", "毕业去向落实率", "单位", "就业", "自主",
    "创业", "升学", "待就业", "暂不", "协议和合同", "灵活", "相关度", "小计",
    "毕业人数", "就业人数",
}

# school_id -> 配置。行号是缓存 txt 的 0-based 切片边界，取自表题所在行。
CONFIG = {
    "S4133013291": {
        "school": "嘉兴南湖学院",
        "txt": "嘉兴南湖学院_2025_cb579912.txt",
        "direct": (715, 816),       # 表1-4 毕业去向落实率
        "derived": (816, 1096),     # 表1-5 毕业去向分布（5 列）
        "ncols": 5,
        "derived_caption": "表1- 5  2025 届毕业生各院系/专业毕业去向分布",
        "grad_year": 2025,
    },
    "SX00027": {
        "school": "杭州职业技术学院",
        "txt": "杭州职业技术学院_2023_c0652300.txt",
        "direct": (799, 974),       # 表1-6 各专业毕业去向落实率
        "derived": (974, 1427),     # 表1-7 各专业毕业去向分布（6 列）
        "ncols": 6,
        "derived_caption": "表1- 7  2023 届各专业毕业去向分布",
        "grad_year": 2023,
    },
    "S4133010353": {
        "school": "浙江工商大学",
        "txt": "浙江工商大学_2024_0d9a0c75.txt",
        "direct": (337, 430),       # 表1-4 毕业研究生专业毕业去向落实率（部分）
        "derived": None,
        "ncols": 1,
        "grad_year": 2024,
        "expect": {"metric_code": "graduation_rate", "level_scope": "研究生"},
    },
    "S4133010351": {
        "school": "温州大学",
        "txt": "温州大学_2023_e6af6fc9.txt",
        "direct": (4755, 4839),     # 表3-2 各专业本科毕业生专业相关度分布
        "derived": None,
        "ncols": 1,
        "grad_year": 2023,
        "expect": {"metric_code": "major_relatedness", "level_scope": "本科生"},
    },
}


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    return re.sub(r"\s+", "", s)


def parse_table(lines: list[str], start: int, end: int, names: list[str], ncols: int) -> dict:
    """按「专业名 → NCOLS 个百分数」的顺序读纵排 PDF 文本。

    专业名可能跨行、前面可能带学院名；按最长目标名后缀匹配，避免
    「电子商务」抢先命中「跨境电子商务」。每列必须齐全，否则拒收。
    """
    ordered = sorted({norm(n) for n in names}, key=len, reverse=True)
    out: dict[str, dict] = {}
    parts: list[str] = []
    for i in range(start, min(end, len(lines))):
        raw = lines[i].strip()
        cell = norm(raw)
        if not cell or cell.isdigit() or cell in STOP or cell.startswith("表1-") or cell.startswith("数据来源"):
            continue
        if PCT_RE.match(cell):
            candidate = "".join(parts)
            parts = []
            hit = next((n for n in ordered if candidate.endswith(n)), None)
            if not hit:
                continue
            vals: list[float] = []
            for j in range(i, min(i + ncols, end, len(lines))):
                v = norm(lines[j].strip())
                if not PCT_RE.match(v):
                    break
                vals.append(float(v[:-1]))
            if len(vals) == ncols:
                out[hit] = {
                    "values": vals,
                    "idx": i,
                    "line": " ".join(lines[j].strip() for j in range(i - 1, i + ncols) if lines[j].strip()),
                }
            continue
        parts.append(cell)
        if len(parts) > 6:
            parts = parts[-6:]
    return out


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="实际写库（默认只 dry-run）")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        """SELECT * FROM ref_major_employment
           WHERE note LIKE '%[QUARANTINED]%'
             AND (note LIKE '%口径修正%' OR note LIKE '%不再被报告支持%')
           ORDER BY id"""
    ).fetchall()
    by_school: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        if r["school_id"] not in CONFIG:
            raise SystemExit(f"未配置的口径错值行 id={r['id']} school={r['school_id']}")
        by_school.setdefault(r["school_id"], []).append(r)

    plan: list[dict] = []
    rejected: list[dict] = []
    text_hashes: dict[str, str] = {}

    for sid, cfg in CONFIG.items():
        targets = by_school.get(sid, [])
        if not targets:
            continue
        path = REPORTS / cfg["txt"]
        if not path.exists():
            raise SystemExit(f"缓存正文缺失：{path}")
        text_hashes[cfg["txt"]] = sha256(path)
        lines = path.read_text(encoding="utf-8").splitlines()
        a, b = cfg["direct"]
        direct = parse_table(lines, a, b, [r["major_name"] for r in targets], 1)
        derived = None
        if cfg["derived"]:
            a2, b2 = cfg["derived"]
            derived = parse_table(lines, a2, b2, [r["major_name"] for r in targets], cfg["ncols"])

        for r in targets:
            key = norm(r["major_name"])
            d = direct.get(key)
            if not d:
                rejected.append({"id": r["id"], "reason": "direct_table_missing", "school": sid})
                continue
            direct_value = d["values"][-1]
            expect = cfg.get("expect", {})
            for field, wanted in expect.items():
                if r[field] != wanted:
                    rejected.append({"id": r["id"], "reason": f"expect_{field}_mismatch", "got": r[field]})
                    break
            else:
                if derived is None:
                    # 两条特例：原行数值、指标码、层次本身正确，是隔离脚本误伤。
                    if abs(direct_value - r["value_num"]) > 0.011:
                        rejected.append({
                            "id": r["id"], "reason": "special_value_mismatch",
                            "report": direct_value, "db": r["value_num"],
                        })
                        continue
                    plan.append({
                        "action": "restore_in_place", "row": dict(r), "value": float(r["value_num"]),
                        "caption": ("表1-4 毕业研究生专业毕业去向落实率（部分）" if sid == "S4133010353"
                                    else "表3- 2  2023 届各专业本科毕业生专业相关度分布"),
                        "line": d["line"], "text": cfg["txt"],
                    })
                else:
                    dv = derived.get(key)
                    if not dv:
                        rejected.append({"id": r["id"], "reason": "derived_table_missing"})
                        continue
                    cols = dv["values"]
                    if abs(sum(cols) - 100) > 0.5:
                        rejected.append({"id": r["id"], "reason": "column_sum_not_100", "cols": cols})
                        continue
                    derived_value = round(100 - cols[-1] - cols[-2], 2)
                    # 报告自带「落实率」表是权威列；构成表反算只作交叉校验。
                    # 例：高分子材料与工程构成表反算 94.54，落实率表为 94.55（逐列四舍五入误差）。
                    recovered = direct_value
                    if abs(derived_value - direct_value) > 0.5:
                        rejected.append({
                            "id": r["id"], "reason": "direct_vs_derived_mismatch",
                            "direct": direct_value, "derived": derived_value,
                        })
                        continue
                    if abs(recovered - r["value_num"]) < 0.011:
                        rejected.append({"id": r["id"], "reason": "recovered_equals_old"})
                        continue
                    plan.append({
                        "action": "supersede", "row": dict(r), "value": recovered,
                        "caption": cfg["derived_caption"], "line": dv["line"], "text": cfg["txt"],
                        "cols": cols, "direct_value": direct_value,
                        "derived_value": derived_value,
                    })

    print(f"目标 {len(rows)} 行；可执行 {len(plan)} 行（口径覆盖 "
          f"{sum(p['action']=='supersede' for p in plan)} / 原地恢复 "
          f"{sum(p['action']=='restore_in_place' for p in plan)}）；拒收 {len(rejected)} 行")
    for x in rejected:
        print("  拒收", x)
    for p in plan:
        r = p["row"]
        print(f"  {r['id']:>5} {r['school_id']} {r['major_name'][:22]:<22} "
              f"{r['value_num']:>7} -> {p['value']:>7} ({p['action']})")

    if rejected:
        raise SystemExit("存在拒收行，不写库")
    if not args.apply:
        print("dry-run：未写库。确认无误后加 --apply。")
        return

    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    log = {
        "stamp": stamp, "snapshot_label": "pre_employment_caliber_recovery",
        "source_text_sha256": text_hashes, "changes": [],
    }
    try:
        con.execute("BEGIN")
        for p in plan:
            r = p["row"]
            note_base = (r["note"] or "").replace("[QUARANTINED]", "").strip(" ；;")
            if p["action"] == "restore_in_place":
                new_note = (
                    f"{note_base}；[RECOVERED_CALIBER] 复核缓存官方正文，原隔离属误判；"
                    f"表={p['caption']}；原文={p['line']}"
                ).strip(" ；;")
                con.execute(
                    "UPDATE ref_major_employment SET note=?, confidence='medium' WHERE id=?",
                    (new_note, r["id"]),
                )
                log["changes"].append({
                    "id": r["id"], "action": "restore_in_place",
                    "note_before": r["note"], "note_after": new_note,
                })
                continue

            # 官方回采阶段通常已经有同校同专业同值的正确行；优先复用，避免造重复。
            cover = con.execute(
                """SELECT id FROM ref_major_employment
                   WHERE school_id=? AND major_name=? AND metric_code=? AND level_scope=?
                     AND grad_year=? AND value_num=? AND id<>?
                     AND coalesce(note,'') NOT LIKE '%[QUARANTINED]%'
                     AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'
                   ORDER BY id LIMIT 1""",
                (r["school_id"], r["major_name"], r["metric_code"], r["level_scope"],
                 r["grad_year"], p["value"], r["id"]),
            ).fetchone()
            inserted = False
            if cover:
                new_id = cover["id"]
            else:
                new_note = (
                    "[RECOVERED_CALIBER] 按官方报告口径重解析："
                    f"落实率表={p['direct_value']:.2f}%，构成表反算={p['derived_value']:.2f}%；"
                    f"原值={r['value_num']} 系第一列，已由新行覆盖；表={p['caption']}；原文={p['line']}"
                )
                cols = (
                    r["school_id"], r["major_id"], r["major_name"], r["metric_code"],
                    p["value"], r["unit"], r["level_scope"], r["grad_count"],
                    r["employed_count"], r["college"], r["grad_year"], r["source_type"],
                    r["source_title"], r["source_url"], p["caption"], p["line"],
                    "medium", new_note,
                )
                cur = con.execute(
                    """INSERT INTO ref_major_employment
                       (school_id, major_id, major_name, metric_code, value_num, unit,
                        level_scope, grad_count, employed_count, college, grad_year,
                        source_type, source_title, source_url, source_caption, source_line,
                        confidence, note)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    cols,
                )
                new_id = cur.lastrowid
                inserted = True
            old_note = (note_base + f"；[SUPERSEDED] 口径错值，已由 id={new_id} 覆盖").strip(" ；;")
            con.execute("UPDATE ref_major_employment SET note=? WHERE id=?", (old_note, r["id"]))
            log["changes"].append({
                "old_id": r["id"], "cover_id": new_id, "inserted_new_row": inserted,
                "action": "supersede", "old_note_before": r["note"], "old_note_after": old_note,
                "value_before": r["value_num"], "value_after": p["value"],
            })
        con.commit()
    except Exception:
        con.rollback()
        raise
    ROLLBACK.write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已写库 {len(log['changes'])} 行；回滚清单：{ROLLBACK.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
