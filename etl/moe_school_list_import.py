#!/usr/bin/env python3
"""教育部《全国高等学校名单》全量导入（普通 2952 + 成人 244）。

口径铁律：
  - 官方源只有 moe.gov.cn 通知页的两个 .xls 附件，登记 JSON 保存两份 SHA-256；
  - 普通高校按 10 位学校标识码与 core_school 一一挂接，不按名称相似度猜；
  - 成人高校不参加普通高考录取：入名单表、link_status='adult_out_of_scope'，
    不建 core_school 行、不进引擎；
  - 名单按原文明确「未包含港澳台地区高等学校」，港澳台在浙招生走 provisional 行。

用法：
  python -m etl.moe_school_list_import            # dry-run
  python -m etl.moe_school_list_import --apply
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from schema_guard import apply_segment  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
REG = ROOT / "data" / "registry" / "moe_school_list_2026.json"
SEGMENT = "MOELIST"


def norm(s: str) -> str:
    return (s or "").strip().replace("（", "(").replace("）", ")").replace(" ", "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    reg = json.loads(REG.read_text(encoding="utf-8"))
    rows = reg["rows"]
    if reg["counts"] != {"普通": 2952, "成人": 244} or len(rows) != 3196:
        print("FAIL 官方名单条数异常：", reg["counts"], len(rows), file=sys.stderr)
        return 1
    if len({r["code"] for r in rows}) != len(rows):
        print("FAIL 官方名单标识码重复", file=sys.stderr)
        return 1

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    core = {r[0]: r[1] for r in con.execute("SELECT moe_code, name FROM core_school")}
    con.close()
    link = []
    for r in rows:
        if r["category"] == "普通":
            sid = "S" + r["code"]
            status = "linked" if core.get(r["code"]) else "unlinked"
            # 名称差异只接受全/半角括号与空白归一；其余差异必须人工裁定，不静默通过
            if status == "linked" and norm(core[r["code"]]) != norm(r["name"]):
                status = "unlinked"
        else:
            sid, status = None, "adult_out_of_scope"
        link.append((r, sid, status))
    bad = [r["code"] for r, _, s in link if s == "unlinked"]
    if bad:
        print(f"FAIL 普通高校未能精确挂接 {len(bad)} 条，样例 {bad[:10]}", file=sys.stderr)
        return 1

    print(f"教育部名单 {len(rows)} 所：普通 {reg['counts']['普通']}（全部精确挂接）、"
          f"成人 {reg['counts']['成人']}（不进志愿引擎）")
    print("官方附件 SHA-256:", {c: next(r["sha256"] for r in rows if r["category"] == c)
                                for c in ("普通", "成人")})
    if not args.apply:
        print("dry-run，未写库")
        return 0

    apply_segment(DB, SEGMENT)
    con = sqlite3.connect(DB)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    con.executemany(
        """INSERT INTO ref_moe_school_list
           (moe_code,name,category,level,authority,province,note,school_id,
            link_status,source_url,source_sha256,as_of,loaded_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(moe_code) DO UPDATE SET
             name=excluded.name, category=excluded.category, level=excluded.level,
             authority=excluded.authority, province=excluded.province, note=excluded.note,
             school_id=excluded.school_id, link_status=excluded.link_status,
             source_url=excluded.source_url, source_sha256=excluded.source_sha256,
             as_of=excluded.as_of, loaded_at=excluded.loaded_at""",
        [(r["code"], r["name"], r["category"], r["level"], r["authority"],
          r["province"], r["note"], sid, status, reg["source_page"],
          r["sha256"], reg["as_of"], now)
         for r, sid, status in link])
    con.commit()
    got = con.execute(
        "SELECT category,link_status,COUNT(*) FROM ref_moe_school_list GROUP BY 1,2"
    ).fetchall()
    con.close()
    print("落库校验:", got)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
