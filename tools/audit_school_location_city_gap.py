#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""`school_location` C 类保留行中仍缺 `city` 的院校 · 只读清单（绝不写库）。

背景
----
12-26/27 定向修复后，`audit_school_location_fix_dryrun.build_plan()` 的 C 类待复核
（`cat_a_review`）还剩 71 行；其中 16 行 `city` 为空。逐条核对后分三桶（2026-12-28 拍板）：

  · **可补 city（fillable）**：`province` 已与 `core_school.province_std` 短名一致，
    `city` 为空；`core_school.city`（教育部名单校级城市，地级市/地区）非空、满足 BB37
    （≤6 字且不含「省/治区/自治/示范/位于」）且与 raw 地址里的区县/新区/大学城归属一致
    → 建议 `city = core_school.city`（11 行，已受保护落库）。
  · **人工留空（keep_empty）**：raw 为人工说明「校名含某省…城市未确证，留空」且
    `core_school.city` 为空（4 行 SX），或 `core_school.city` 是地级自治州名触发 BB37
    （1 行 `S4165013094` 巴音郭楞蒙古自治州：9 字含「自治」）→ 保留 NULL，不猜。

本工具只读（`mode=ro` + 运行前后主库 SHA-256 不变断言），只出清单、不写库。
若后续拍板落库，须另写受保护定向 UPDATE 脚本走七步：快照 → dry-run → `--check`
→ 单事务 `--apply`（旧值乐观并发 + 读回 + 其余行指纹不变）→ 同步文档 → 终检。

用法
----
    python tools/audit_school_location_city_gap.py                       # 只打印摘要
    python tools/audit_school_location_city_gap.py --out-dir <目录>      # 另写 md/json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "tools"))

from audit_school_location_fix_dryrun import build_plan  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
DEFAULT_STEM = "school_location_C类缺city_只读清单_2026-12-28"

# raw 地址里的区县/新区/大学城/校区关键字 → 地级归属（仅用于清单里的「判断依据」说明，
# 建议 city 一律取自 core_school.city，不由此表推导）。
RAW_PLACE_HINTS: tuple[tuple[str, str], ...] = (
    ("燕郊", "燕郊属廊坊市三河市"),
    ("校本部", "校本部在哈尔滨市，另设佳木斯校区"),
    ("安吉", "安吉县属湖州市"),
    ("福州", "地址直书福州市（福州地区大学新校区）"),
    ("西海岸新区", "青岛西海岸新区属青岛市"),
    ("泰安", "地址直书泰安市（泰安高新区）"),
    ("龙子湖", "龙子湖高校园区属郑州市"),
    ("郑东新区", "郑东新区属郑州市"),
    ("长沙县", "长沙县属长沙市"),
    ("湘江新区", "湘江新区属长沙市"),
    ("清镇", "清镇市为贵阳市代管县级市"),
    ("若羌", "若羌县属巴音郭楞蒙古自治州"),
)
CITY_SUFFIXES = ("市", "地区", "自治州", "盟")
KEEP_EMPTY_MARKS = ("城市未确证", "留空")
# 与 tools/healthcheck.py BB37 同口径：city 不得含这些词且长度 ≤ 6（自治州全名会触发，宁可留空不写错）
BB37_FORBIDDEN = ("省", "治区", "自治", "示范", "位于")


def _bb37_ok(city: str | None) -> bool:
    return bool(city) and len(city) <= 6 and not any(t in city for t in BB37_FORBIDDEN)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _city_stem(city: str) -> str:
    for suf in ("自治州", "地区", "市", "盟"):
        if city.endswith(suf):
            return city[: -len(suf)]
    return city


def _basis(raw: str, core_city: str) -> str:
    for key, note in RAW_PLACE_HINTS:
        if key in raw:
            return f"core_school.city={core_city}；{note}"
    stem = _city_stem(core_city)
    if stem and stem in raw:
        return f"core_school.city={core_city}；raw 含市名「{stem}」"
    return f"core_school.city={core_city}（raw 未直书地级市名，以教育部名单校级城市为交叉真值）"


def build_report(con: sqlite3.Connection) -> dict:
    plan = build_plan(con)
    review = plan["cat_a_review"]
    missing = [x for x in review if not (x.get("old_city") or "").strip()]

    fillable: list[dict] = []
    keep_empty: list[dict] = []
    manual: list[dict] = []

    for x in missing:
        sid = x["school_id"]
        cs = con.execute(
            "SELECT name, city, province_std FROM core_school WHERE school_id=?", (sid,)
        ).fetchone() or (x["name"], None, x["prov_std"])
        core_city = (cs[1] or "").strip() or None
        raw = x.get("raw") or ""
        base = {
            "school_id": sid, "name": x["name"], "year": x["year"],
            "province": x["old_province"], "truth_short": x["truth_short"],
            "core_city": core_city, "raw": raw,
        }
        if any(m in raw for m in KEEP_EMPTY_MARKS) and not core_city:
            keep_empty.append({**base, "decision": "保留 NULL",
                               "reason": "raw 为人工说明「城市未确证，留空」，core_school.city 亦为空，不猜"})
            continue
        prov_ok = bool(core_city and x["old_province"] and x["old_province"] == x["truth_short"])
        city_ok = bool(core_city and core_city.endswith(CITY_SUFFIXES))
        if prov_ok and city_ok and not _bb37_ok(core_city):
            keep_empty.append({**base, "decision": "保留 NULL",
                               "reason": f"core_school.city「{core_city}」为地级自治州名（{len(core_city)} 字、含「自治」），"
                                         "触发 BB37（city 不得含省/治区/自治/示范/位于且 ≤6 字），按「宁可留空不写错」保留 NULL"})
            continue
        if prov_ok and city_ok:
            fillable.append({**base, "proposed_city": core_city, "decision": "建议补 city",
                             "reason": _basis(raw, core_city)})
        else:
            manual.append({**base, "decision": "待人工确认",
                           "reason": "core_school.city 缺失/非地级市名或省份不一致，需人工确认"})

    return {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "total_rows": plan["total_rows"],
        "cat_a_review_total": len(review),
        "missing_city_total": len(missing),
        "counts": {"fillable": len(fillable), "keep_empty": len(keep_empty), "manual": len(manual)},
        "fillable": fillable,
        "keep_empty": keep_empty,
        "manual": manual,
    }


def to_markdown(rep: dict, db_hash: str, note: str = "") -> str:
    def esc(s: object) -> str:
        return str(s if s is not None else "—").replace("|", "\\|").replace("\n", " ")

    lines = [
        "# `school_location` C 类保留行缺 `city` 只读清单（2026-12-28）",
        "",
        f"- 生成时间：{rep['generated_at']}",
        f"- 主库 SHA-256（运行前后不变）：`{db_hash}`",
        *([f"- 落地状态：{note}"] if note else []),
        f"- `school_location` 总行数：**{rep['total_rows']:,}**；C 类待复核（`cat_a_review`）**{rep['cat_a_review_total']}** 行，"
        f"其中 `city` 为空 **{rep['missing_city_total']}** 行。",
        "- **本清单只读生成，未写库**；`province` 已与 `core_school.province_std` 短名一致，仅 `city` 为 NULL。",
        "",
        "## 结论摘要",
        "",
        f"1. **可补 `city` `{rep['counts']['fillable']}` 行**：`core_school.city` 非空且为地级市/地区、满足 BB37（≤6 字且不含省/治区/自治/示范/位于），"
        "与 raw 地址区县归属一致 → 建议 `city = core_school.city`；",
        f"2. **保留留空 `{rep['counts']['keep_empty']}` 行**：raw 为人工说明「城市未确证，留空」且 `core_school.city` 为空（4 行 SX），"
        "或 `core_school.city` 为地级自治州名触发 BB37（1 行，自治州全名 >6 字含「自治」）→ 保留 NULL，不猜；",
        f"3. **待人工确认 `{rep['counts']['manual']}` 行**。",
        "",
        f"## 一、可补 `city`（{rep['counts']['fillable']} 行，建议 `city = core_school.city`）",
        "",
        "| school_id | 院校 | 年 | province | 现 city | 建议 city | raw 摘要 | 判断依据 |",
        "|---|---|---:|---|---|---|---|---|",
    ]
    for x in rep["fillable"]:
        lines.append(
            f"| {x['school_id']} | {esc(x['name'])} | {x['year']} | {esc(x['province'])} | — | "
            f"**{esc(x['proposed_city'])}** | {esc(x['raw'][:52])} | {esc(x['reason'])} |"
        )
    if not rep["fillable"]:
        lines.append("| — | — | — | — | — | — | — | — |")
    lines += [
        "",
        f"## 二、保留留空（{rep['counts']['keep_empty']} 行，不补）",
        "",
        "| school_id | 院校 | 年 | province | core_school.city | raw | 处置 |",
        "|---|---|---:|---|---|---|---|",
    ]
    for x in rep["keep_empty"]:
        lines.append(
            f"| {x['school_id']} | {esc(x['name'])} | {x['year']} | {esc(x['province'])} | — | "
            f"{esc(x['raw'][:64])} | {esc(x['reason'])} |"
        )
    if not rep["keep_empty"]:
        lines.append("| — | — | — | — | — | — | — |")
    if rep["manual"]:
        lines += [
            "",
            f"## 三、待人工确认（{rep['counts']['manual']} 行）",
            "",
            "| school_id | 院校 | 年 | province | core_school.city | raw | 原因 |",
            "|---|---|---:|---|---|---|---|",
        ]
        for x in rep["manual"]:
            lines.append(
                f"| {x['school_id']} | {esc(x['name'])} | {x['year']} | {esc(x['province'])} | "
                f"{esc(x['core_city'])} | {esc(x['raw'][:52])} | {esc(x['reason'])} |"
            )
    lines += [
        "",
        "## 边界与下一步",
        "",
        "- 本脚本纯只读（`mode=ro` + SHA-256 不变断言），未写库、未改 `school_location` / `core_school`。",
        "- 若拍板补全可补行：另写受保护定向脚本（只 `UPDATE school_location SET city=? WHERE school_id=? AND year=? AND city IS NULL`），"
        "走七步：`db_snapshot.py create` → dry-run → `--check` → 单事务 `--apply`（逐行 rowcount=1 + 全量读回 + 其余行指纹不变）→ "
        "同步文档 40/42 与 `schema.sql` → `healthcheck --strict` / `data_authority_audit --strict` 终检。",
        "- 保留留空行（SX 人工说明行 + 自治州名触发 BB37 的 1 行）不在此次补全范围；若后续放宽 BB37 口径须另行评审。",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description="school_location C 类缺 city 只读清单")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--out-dir", default=None, help="输出目录（不给则只打印摘要）")
    ap.add_argument("--stem", default=DEFAULT_STEM, help="输出文件名前缀（不含扩展名）")
    ap.add_argument("--note", default="", help="报告头部的落地状态说明（可选）")
    args = ap.parse_args()

    db = Path(args.db)
    before = sha256(db)
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rep = build_report(con)
    finally:
        con.close()
    after = sha256(db)
    if before != after:
        print(f"ERROR 主库在只读清单生成期间发生变化：{before} → {after}", file=sys.stderr)
        return 2

    rep["db_sha256"] = before
    if args.note:
        rep["note"] = args.note
    print(f"total_rows={rep['total_rows']} cat_a_review={rep['cat_a_review_total']} "
          f"missing_city={rep['missing_city_total']} counts={rep['counts']}")
    for x in rep["fillable"]:
        print(f"  FILL {x['school_id']} {x['name']} {x['year']} {x['province']} city→{x['proposed_city']} | {x['reason']}")
    for x in rep["keep_empty"]:
        print(f"  KEEP {x['school_id']} {x['name']} {x['year']} {x['province']} city=保留NULL")
    for x in rep["manual"]:
        print(f"  MANUAL {x['school_id']} {x['name']} {x['year']} {x['reason']}")

    if args.out_dir:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        md_path = out_dir / f"{args.stem}.md"
        js_path = out_dir / f"{args.stem}.json"
        md_path.write_text(to_markdown(rep, before, args.note), encoding="utf-8")
        js_path.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"written: {md_path}")
        print(f"written: {js_path}")
    print(f"db_sha256 unchanged: {before}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
