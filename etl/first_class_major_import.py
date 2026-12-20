#!/usr/bin/env python3
"""一流本科专业建设点（教育部「双万计划」）官方名单导入。

来源与结构性事实（2026-12-20 核实，详见 docs/架构设计/49）：
  * 教育部三轮通知：教高厅函〔2019〕46号（2019 年度）、〔2021〕7号（2020 年度）、
    〔2022〕14号（2021 年度）。通知为「部内发送」，教育部公开网站不挂名单。
  * 名单附件按省拆分（原始附件名形如 `12安徽省.xlsx`），且**只含省（区、市）属高校**：
    「中央部门所属高校（含部省合建高校）一流专业建设点名单直接发送至本校」。
  * 因此本脚本按「省 × 年度」逐份收：只收有官方附件可回溯的，缺省就是缺，不推算。

语义铁律：
  * 「一流本科专业建设点」是**官方建设点身份**，不是排名、没有分数，不进档位/预测/排序。
  * 校名、专业名两级都只做**精确命中**：校名走 core_school/alias（同 dual_high 的
    权威性排序，同分歧义留 NULL）；专业名走 core_major.name（重名时取 program_count
    最大者，再按 major_id 升序，规则确定可复现）。挂不上留 NULL + unmatched，不猜。
  * 条数锚点：每份附件的条目数必须等于省厅公开口径（如安徽 2020 省属 110+222），
    三年累计也要对上；对不上直接拒收，不写库。
  * DDL 走 schema_guard.apply_segment("FCM")，整块事务 + 自动快照。

用法：
    python -m etl.first_class_major_import            # dry-run
    python -m etl.first_class_major_import --apply    # 落库
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import openpyxl

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
RAW = ROOT / "data" / "raw" / "first_class_major"
REGISTRY = ROOT / "data" / "registry" / "first_class_major_sources.json"
TABLE = "ref_first_class_major"

# 已收录的「省 × 年度」。每加一个省/年，就在这里追加一条 + 放好附件文件。
# expect 是省厅公开口径（条数锚点），不是从文件里数出来的——先有锚点，再验文件。
SOURCES: list[dict[str, Any]] = [
    dict(year=2019, province="安徽省", file="2019/安徽省.xlsx",
         doc_no="教高厅函〔2019〕46号",
         page_url="https://jyt.ah.gov.cn/tsdw/gdjyc/tzgg/39854659.html",
         attach_url=("https://jyt.ah.gov.cn/oldfiles/jytoldfiles/uploads/file/"
                     "20200114/20200114120215_82316.xlsx"),
         expect={"国家级": 90, "省级": 253},
         anchor="安徽省教育厅转发页附件（官方原附件）"),
    dict(year=2020, province="安徽省", file="2020/安徽省.xlsx",
         doc_no="教高厅函〔2021〕7号",
         page_url="https://jwc.aqnu.edu.cn/info/1331/17961.htm",
         attach_url=("https://jwc.aqnu.edu.cn/system/_content/download.jsp?"
                     "urltype=news.DownloadAttachUrl&owner=1972359574"
                     "&wbfileid=65C007B620C6E69F6B725C1EA6FDABBB"),
         expect={"国家级": 110, "省级": 222},
         anchor="省厅公开：2020 年度省属高校国家级 110 / 省级 222（jyt.ah.gov.cn/xwzx/jyyw/40410330.html）"),
    dict(year=2021, province="安徽省", file="2021/安徽省.xlsx",
         doc_no="教高厅函〔2022〕14号",
         page_url="https://jwc.aqnu.edu.cn/info/1331/17971.htm",
         attach_url=("https://jwc.aqnu.edu.cn/system/_content/download.jsp?"
                     "urltype=news.DownloadAttachUrl&owner=1972359574"
                     "&wbfileid=92A64ACB6B4A1C7A634C630AFA3A4C4D"),
         expect={"国家级": 98, "省级": 142},
         anchor="省厅公开：2021 年度省属高校 240 个（国家级 98 / 省级 142），累计 298 / 617"),
]

# 省厅公开的三年累计口径（安徽）：国家级 298、省级 617（44 所省属本科高校）
ANCHOR_TOTAL = {"安徽省": {"国家级": 298, "省级": 617}}
LEVELS = ("国家级", "省级")


def norm(s: Any) -> str:
    return str(s or "").strip().replace("\u3000", "").replace("\xa0", "")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_xlsx(path: Path, expect: dict[str, int]) -> list[dict[str, Any]]:
    """解析一份省附件：两个 sheet（国家级/省级），表头含 序号/高校名称/专业名称。

    结构变化（缺 sheet、表头不对、条数与锚点不符、文件内重复）一律拒收整份。
    """
    wb = openpyxl.load_workbook(path, data_only=True)
    sheets = [ws.title for ws in wb.worksheets]
    if set(LEVELS) - set(sheets):
        raise SystemExit(f"{path.name} 缺 sheet：{set(LEVELS) - set(sheets)}（实得 {sheets}）")
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for level in LEVELS:
        ws = wb[level]
        rows = [r for r in ws.iter_rows(values_only=True)]
        hi = None
        for i, r in enumerate(rows):
            cells = [norm(c) for c in (r or [])]
            if cells and cells[0] == "序号":
                if "高校名称" not in cells or "专业名称" not in cells:
                    raise SystemExit(f"{path.name}/{level} 表头异常：{cells}")
                hi = i
                break
        if hi is None:
            raise SystemExit(f"{path.name}/{level} 找不到表头（序号/高校名称/专业名称）")
        col_school = [norm(c) for c in rows[hi]].index("高校名称")
        col_major = [norm(c) for c in rows[hi]].index("专业名称")
        for r in rows[hi + 1:]:
            if not r or r[0] is None or norm(r[0]) == "":
                continue
            school, major = norm(r[col_school]), norm(r[col_major])
            if not school or not major:
                raise SystemExit(f"{path.name}/{level} 有空校名/专业名：{r}")
            key = (school, major, level)
            if key in seen:
                raise SystemExit(f"{path.name} 文件内重复条目：{key}")
            seen.add(key)
            out.append({"official_school_name": school, "major_name": major,
                        "level": level})
        got = sum(1 for x in out if x["level"] == level)
        if got != expect[level]:
            raise SystemExit(
                f"{path.name}/{level} 条数与省厅口径不符：文件 {got} != 锚点 {expect[level]}")
    return out


def load_school_alias(con: sqlite3.Connection) -> dict[str, str]:
    """校名 → school_id（复用双高导入的权威性排序；同分歧义留空，绝不猜）。"""
    sys.path.insert(0, str(ROOT / "etl"))
    from dual_high_import import load_alias_map
    return load_alias_map(con)


def load_major_index(con: sqlite3.Connection) -> dict[str, str]:
    """专业名 → major_id。core_major 有重名（如「计算机科学与技术」两条），
    取 program_count 最大者（真实招生主体），并列时取 major_id 升序，规则确定可复现。"""
    idx: dict[str, str] = {}
    for name, mid, cnt in con.execute(
            "SELECT name, major_id, coalesce(program_count, 0) FROM core_major "
            "ORDER BY coalesce(program_count, 0) DESC, major_id ASC"):
        key = norm(name)
        if key and key not in idx:
            idx[key] = mid
    return idx


def build_rows(entries: list[dict[str, Any]],
               src: dict[str, Any], alias: dict[str, str],
               major_idx: dict[str, str]) -> list[dict[str, Any]]:
    rows = []
    for e in entries:
        sid = alias.get(norm(e["official_school_name"])) or None
        rows.append(dict(
            e,
            school_id=sid,
            major_id=major_idx.get(norm(e["major_name"])) or None,
            match_status="matched" if sid else "unmatched",
            batch_year=src["year"], province=src["province"],
            doc_no=src["doc_no"], source_url=src["page_url"],
        ))
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        alias = load_school_alias(con)
        major_idx = load_major_index(con)
    finally:
        con.close()

    all_rows: list[dict[str, Any]] = []
    registry: list[dict[str, Any]] = []
    for src in SOURCES:
        path = RAW / src["file"]
        if not path.exists():
            raise SystemExit(f"缺附件文件：{path}")
        entries = parse_xlsx(path, src["expect"])
        rows = build_rows(entries, src, alias, major_idx)
        all_rows.extend(rows)
        sch_matched = len({r["official_school_name"] for r in rows
                           if r["match_status"] == "matched"})
        sch_total = len({r["official_school_name"] for r in rows})
        major_hit = sum(1 for r in rows if r["major_id"])
        registry.append({
            "province": src["province"], "year": src["year"], "doc_no": src["doc_no"],
            "page_url": src["page_url"], "attach_url": src["attach_url"],
            "local_file": str(path.relative_to(ROOT)).replace("\\", "/"),
            "sha256": sha256(path),
            "counts": {lv: sum(1 for r in rows if r["level"] == lv) for lv in LEVELS},
            "total": len(rows),
            "schools_total": sch_total, "schools_matched": sch_matched,
            "majors_matched_rows": major_hit,
            "anchor": src["anchor"],
        })
        print(f"{src['province']} {src['year']}（{src['doc_no']}）："
              f"国家级 {registry[-1]['counts']['国家级']} / 省级 {registry[-1]['counts']['省级']}；"
              f"校名命中 {sch_matched}/{sch_total}；专业名命中 {major_hit}/{len(rows)}")

    # 三年累计锚点（省厅公开口径）
    for prov, exp in ANCHOR_TOTAL.items():
        got = {lv: sum(1 for r in all_rows
                       if r["province"] == prov and r["level"] == lv) for lv in LEVELS}
        if got != exp:
            raise SystemExit(f"{prov} 三年累计与省厅口径不符：{got} != {exp}")
        print(f"{prov} 三年累计：{got}（与省厅公开口径一致）")

    unmatched = sorted({r["official_school_name"] for r in all_rows
                        if r["match_status"] == "unmatched"})
    print(f"合计 {len(all_rows)} 条；未命中校名 {len(unmatched)} 个"
          + (f"：{unmatched[:5]}" if unmatched else ""))
    if not args.apply:
        print("dry-run 完成；未写库。要落库请加 --apply")
        return 0

    sys.path.insert(0, str(ROOT / "etl"))
    from schema_guard import apply_segment
    apply_segment(DB, "FCM")
    con = sqlite3.connect(DB)
    try:
        con.execute("BEGIN IMMEDIATE")
        before = con.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        for src in SOURCES:
            con.execute(f"DELETE FROM {TABLE} WHERE province=? AND batch_year=?",
                        (src["province"], src["year"]))
        con.executemany(
            f"""INSERT INTO {TABLE}
                (official_school_name, school_id, major_name, major_id, level,
                 batch_year, province, match_status, doc_no, source_url)
                VALUES (:official_school_name, :school_id, :major_name, :major_id, :level,
                        :batch_year, :province, :match_status, :doc_no, :source_url)""",
            all_rows)
        n = con.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        con.commit()
        print(f"落库：原 {before} 行 → 现 {n} 行（本次按 省×年度 替换）")
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    REGISTRY.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "captured_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "authority": "A（教育部教高厅函名单；附件按省公开，部属高校不在省级附件内）",
        "semantics": "官方建设点身份，非排名、无分数；不得折算进位次预测或冲稳保分档",
        "covered": sorted({f"{s['province']}/{s['year']}" for s in SOURCES}),
        "sources": registry,
    }
    REGISTRY.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"来源登记：{REGISTRY.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
