#!/usr/bin/env python3
"""双高计划建设单位名单导入（教育部/财政部 教职成函〔2019〕14号）。

源：教育部官网通知页 + 官方 .docx 附件，不用第三方转载名单。
    https://www.moe.gov.cn/srcsite/A07/moe_737/s3876_qt/201912/t20191213_411947.html
    https://www.moe.gov.cn/srcsite/A07/moe_737/s3876_qt/201912/W020191213608316167789.docx

语义铁律：
  * 「双高计划」是**建设计划身份**，不是排名、没有分数，不折算、不进引擎排序。
  * 2019 名单里的校名可能与 2026 库内名不同：只做精确命中（name/name_raw/short_name/
    core_school_alias.alias）；挂不上就 school_id=NULL + match_status='unmatched'。
    **不许按相似度猜**，更不许拿校名前缀去匹配独立学院。
  * DDL 走 schema_guard.apply_segment("DUALHIGH")，整块事务 + 自动快照。

用法：
    python -m etl.dual_high_import            # dry-run
    python -m etl.dual_high_import --apply    # 落库
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
DOCX = ROOT / "data" / "raw" / "dual_high" / "W020191213608316167789.docx"
REGISTRY = ROOT / "data" / "registry" / "dual_high_source.json"
NOTICE = ("https://www.moe.gov.cn/srcsite/A07/moe_737/s3876_qt/201912/"
          "t20191213_411947.html")
ATTACH = ("https://www.moe.gov.cn/srcsite/A07/moe_737/s3876_qt/201912/"
          "W020191213608316167789.docx")
DOC_NO = "教职成函〔2019〕14号"
YEAR = 2019
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
# 官方附件 6 张表：高水平学校 A/B/C + 高水平专业群 A/B/C
EXPECTED = [("高水平学校", "A", 10), ("高水平学校", "B", 20),
            ("高水平学校", "C", 26), ("高水平专业群", "A", 26),
            ("高水平专业群", "B", 59), ("高水平专业群", "C", 56)]


def norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").strip()


def _cell_text(tc: ET.Element) -> str:
    return "".join(t.text or "" for t in tc.iter(W + "t")).strip()


def parse_docx(path: Path) -> list[dict[str, str]]:
    """按正文顺序读标题 + 表格，标题决定该表的 plan_type/grade。"""
    with zipfile.ZipFile(path) as z:
        root = ET.fromstring(z.read("word/document.xml"))
    body = root.find(W + "body")
    if body is None:
        raise SystemExit("docx 无 word/document.xml body")
    out: list[dict[str, str]] = []
    current: tuple[str, str] | None = None
    seen: list[tuple[str, str, int]] = []
    for el in body:
        if el.tag == W + "p":
            text = "".join(t.text or "" for t in el.iter(W + "t")).strip()
            if "高水平" in text and "建设单位" in text and "档" in text:
                ptype = "高水平学校" if "高水平学校建设单位" in text else "高水平专业群"
                grade = next((g for g in "ABC" if f"{g}档" in text), None)
                if grade is None:
                    raise SystemExit(f"标题里读不出档次：{text}")
                current = (ptype, grade)
        elif el.tag == W + "tbl" and current is not None:
            rows = [[_cell_text(tc) for tc in tr.findall(W + "tc")]
                    for tr in el.findall(W + "tr")]
            if not rows or rows[0][0] != "学校名称":
                raise SystemExit(f"表头异常，拒收整表：{rows[:1]}")
            names = [r[0] for r in rows[1:] if r and r[0]]
            groups = [r[1] for r in rows[1:] if r and r[0]]
            seen.append((current[0], current[1], len(names)))
            for n, g in zip(names, groups):
                out.append({"official_name": n, "plan_type": current[0],
                            "grade": current[1], "major_groups": g})
    if seen != EXPECTED:
        raise SystemExit(f"官方附件表结构变化，拒收：{seen} != {EXPECTED}")
    if len(out) != 197:
        raise SystemExit(f"名单应为 197 条，实际 {len(out)}")
    if len({(r["official_name"], r["plan_type"], r["grade"]) for r in out}) != 197:
        raise SystemExit("名单内部有重复条目")
    return out


def load_alias_map(con: sqlite3.Connection) -> dict[str, str]:
    """校名 → school_id；同名冲突时优先有教育部代码且有当年招生单元的正式院校。

    ★ 库里有 141 个 `SX000xx` 的 provisional 占位行（例如「温州职业技术学院」
      SX00035，2026 招生单元 0），而真正的学校已升格为「温州职业技术大学」
      S4133010864（34 个单元）。直接按名字取会挂到空壳上；
      把冲突一律置空又会漏掉能确定的 63 条。这里按**可验证的权威性**排序，
      只有同分不同 ID 才判为歧义并留 NULL（绝不按拼音/前缀猜）。
    """
    info: dict[str, tuple[int, int]] = {}
    try:
        for sid, code, status in con.execute(
                "SELECT school_id, moe_code, match_status FROM core_school"):
            units = con.execute(
                "SELECT COUNT(*) FROM core_program WHERE school_id=? AND year=2026",
                (sid,)).fetchone()[0]
            info[sid] = ((1 if code else 0) + (1 if units else 0)
                         + (1 if status == "matched" else 0), units)
    except sqlite3.Error:
        pass
    idx: dict[str, str] = {}
    for table, col in (("core_school", "name"), ("core_school", "name_raw"),
                       ("core_school", "short_name"), ("core_school_alias", "alias")):
        try:
            rows = con.execute(f"SELECT {col}, school_id FROM {table}").fetchall()
        except sqlite3.Error:
            continue
        for name, sid in rows:
            key = norm(name or "")
            if not key or not sid:
                continue
            prev = idx.get(key)
            if prev is None:
                idx[key] = sid
            elif prev == sid:
                continue
            else:
                a, b = info.get(prev, (0, 0)), info.get(sid, (0, 0))
                if a > b:
                    continue
                if b > a:
                    idx[key] = sid
                else:
                    idx[key] = ""  # 同分歧义：宁可不挂
    return idx


def build_source_registry(entries: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "captured_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "doc_no": DOC_NO, "year": YEAR,
        "notice_url": NOTICE, "attachment_url": ATTACH,
        "local_file": str(DOCX.relative_to(ROOT)).replace("\\", "/"),
        "sha256": hashlib.sha256(DOCX.read_bytes()).hexdigest(),
        # JSON 的 key 必须是字符串：Counter 的元组 key 会让写登记在**落库之后**炸掉，
        # 留下「数据已改、来源未登记」的半截状态。
        "counts": {f"{t}/{g}": n for (t, g), n in
                   Counter((e["plan_type"], e["grade"]) for e in entries).items()},
        "total": len(entries),
        "authority": "A（教育部/财政部官方名单）",
        "semantics": "建设计划身份，非排名、无分数；不得折算进位次预测或冲稳保分档",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    entries = parse_docx(DOCX)
    registry = build_source_registry(entries)
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        alias = load_alias_map(con)
    finally:
        con.close()
    rows: list[dict[str, Any]] = []
    for e in entries:
        sid = alias.get(norm(e["official_name"]))
        rows.append(dict(e, school_id=sid or None,
                         match_status="matched" if sid else "unmatched",
                         doc_no=DOC_NO, source_url=NOTICE, source_year=YEAR))
    matched = sum(1 for r in rows if r["match_status"] == "matched")
    print(f"官方名单 {len(rows)} 条：{registry['counts']}")
    print(f"精确命中库内院校 {matched}；未命中 {len(rows) - matched}（school_id 留 NULL）")
    for r in rows:
        if r["match_status"] == "unmatched":
            print("  未命中：", r["official_name"], "/", r["plan_type"], r["grade"])
    if not args.apply:
        print("dry-run 完成；未写库。要落库请加 --apply")
        return 0

    sys.path.insert(0, str(ROOT / "etl"))
    from schema_guard import apply_segment
    apply_segment(DB, "DUALHIGH")
    con = sqlite3.connect(DB)
    try:
        con.execute("BEGIN IMMEDIATE")
        before = con.execute("SELECT COUNT(*) FROM ref_dual_high_plan").fetchone()[0]
        con.execute("DELETE FROM ref_dual_high_plan WHERE doc_no=? AND source_year=?",
                    (DOC_NO, YEAR))
        con.executemany(
            """INSERT INTO ref_dual_high_plan
               (official_name, school_id, plan_type, grade, major_groups,
                match_status, doc_no, source_url, source_year)
               VALUES (:official_name, :school_id, :plan_type, :grade, :major_groups,
                       :match_status, :doc_no, :source_url, :source_year)""", rows)
        n = con.execute("SELECT COUNT(*) FROM ref_dual_high_plan").fetchone()[0]
        con.commit()
        print(f"落库：原 {before} 行 → 现 {n} 行（本次替换同文号同年份）")
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    REGISTRY.parent.mkdir(parents=True, exist_ok=True)
    REGISTRY.write_text(json.dumps(registry, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(f"来源登记：{REGISTRY.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
