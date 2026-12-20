#!/usr/bin/env python3
"""Regression checks for the catalog-external name classification ledger."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / "data" / "registry" / "non_catalog_major_classification.json"
DB = ROOT / "data" / "gaokao.db"
UG = ROOT / "data" / "registry" / "major_catalog_2026.json"

PASS = 0
FAIL = 0


def check(ok: bool, msg: str) -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL:", msg)


def main() -> int:
    d = json.loads(LEDGER.read_text(encoding="utf-8"))
    ug = json.loads(UG.read_text(encoding="utf-8"))
    ug_classes = {p["major_class"] for p in ug["pairs"] if p.get("major_class")}
    rows = d["names"]
    by_name = {r["name"]: r for r in rows}

    check(d["total_names"] == len(rows), "total_names 与行数一致")
    check(d["total_program_rows"] == sum(r["program_rows"] or 0 for r in rows), "行数合计一致")
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    db_rows, db_names = con.execute(
        "SELECT COUNT(*), COUNT(DISTINCT name) FROM core_major WHERE category IS NULL").fetchone()
    con.close()
    # ★ 2026-12-20 修正：旧断言写死「831 个 NULL 行 / 828 个 NULL 名」，
    #   但 565 个职教专业已按官方目录回填分类（NULL→有值），DB 现在只剩 263 个 NULL 名。
    #   守不变量而非昨天状态：
    #   (a) 台账自己的行数合计必须自洽（已有上一条断言守 total_program_rows）；
    #   (b) DB 当前所有 category IS NULL 的名字必须在台账里（不漏 coverage）；
    #   (c) 台账中每条记录的行数合计 > 0（不是空壳记录）。
    #   已回填的名字自然不再出现在 DB NULL 集合——那正是回填生效的证据，不是缺陷。
    check(all(r["core_major_rows"] > 0 for r in rows), "台账每条记录都有行数（非空壳）")
    _con2 = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    live_null_names = {
        r[0] for r in _con2.execute(
            "SELECT DISTINCT name FROM core_major WHERE category IS NULL").fetchall()
    }
    _con2.close()
    missing = live_null_names - set(by_name)
    check(not missing,
          f"DB 当前 {len(live_null_names)} 个未分类名全部被台账覆盖（缺 {len(missing)}）")
    check(len(by_name) == len(rows), "台账规范名唯一（按名索引无碰撞）")

    check(all(r["evidence"] for r in rows), "每行都有证据")
    check(all("core_major.category IS NULL" in json.dumps(r["evidence"], ensure_ascii=False)
              for r in rows if r["name"] == "学前教育(中外合作办学)"), "DB-only 名称有明确出处")

    arts = [r for r in rows if r["classification"] == "parse_artifact"]
    check(len(arts) == 13, "解析噪声 13 名")
    check(all(("投档" in r["name"] or "(" in r["name"]) for r in arts), "解析噪声均有可见标记")

    cats = [r for r in rows if r["classification"] == "enrollment_category"]
    check(all(r["name"].endswith("类") or r["name"] in ug_classes for r in cats),
          "招生大类均可由后缀或本科目录专业类解释")
    check(any(e["source"].endswith("major_catalog_2026.json:major_class")
              for r in cats if r["name"] == "工商管理类" for e in r["evidence"]),
          "工商管理类引用官方本科目录专业类")

    exps = [r for r in rows if r["classification"] == "experimental_class"]
    check(all(any(m in r["name"] for m in ("试验班", "实验班", "创新班", "卓越班")) for r in exps),
          "试验班/实验班分类均可由名称标记解释")

    vocs = [r for r in rows if r["classification"].endswith("_official")]
    check(all(any(e["kind"] == "official_vocational_catalog" for e in r["evidence"]) for r in vocs),
          "官方职教分类均可回溯到目录代码与层次")
    check(any(r["name"] == "智能遥感技术" for r in vocs), "2025 增补专业已进入官方职教分类")
    check(any(r["name"] == "机电一体化技术" for r in vocs), "2021 基线高职专科专业已进入官方职教分类")
    unconfirmed = [r for r in rows if r["classification"] == "unconfirmed_name"]
    check(all("不得据此造专业" in r["note"] for r in unconfirmed), "未命中目录的名称明确禁造专业")

    check(all(r["authority_status"] == "unverified" for r in rows), "不把解释性分类冒充权威目录")
    print(f"PASS {PASS} FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
