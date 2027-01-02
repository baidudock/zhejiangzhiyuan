#!/usr/bin/env python3
"""一流本科专业建设点（教育部「双万计划」）官方名单导入。

来源与结构性事实（2026-12-20 核实，2026-12-21 扩省，详见 docs/架构设计/49）：
  * 教育部三轮通知：教高厅函〔2019〕46号（2019 年度）、〔2021〕7号（2020 年度）、
    〔2022〕14号（2021 年度）。通知为「部内发送」，教育部公开网站不挂名单。
  * 名单附件按省拆分（原始附件名形如 `12安徽省.xlsx`），且**只含省（区、市）属高校**：
    「中央部门所属高校（含部省合建高校）一流专业建设点名单直接发送至本校」。
  * 因此本脚本按「省 × 年度」逐份收：只收有官方附件可回溯的，缺省就是缺，不推算。
  * 少数省份（如河北）省教育厅会自行发文公布本省完整名单（通知正文给全省口径，
    附件 PDF 含「(河北省)」省属页 + 「(某校)」部省合建单校页），此时按 PDF 解析，
    两段合计必须等于通知正文口径。附件形态支持 xlsx（默认）与 pdf（fmt="pdf"）。
  * 部属/部省合建高校的全校名单由校方自行公布，由 etl/first_class_major_school_import.py
    单独采集，写入同一张表（source_kind='高校自公布'）；本脚本只管省级附件
    （source_kind='省级附件'），重跑只替换本类行，不碰校方自公布行。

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
import re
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
    # ---- 河北：省教育厅在教育部通知之外自行发文公布本省名单（冀教高函〔2022〕41号），
    # 通知正文给出全省口径 110（国家级）/ 239（省级）；附件 1/2 为「(河北省)」省属高校
    # 93/227，另附「(河北大学)」单校页 17/12（河北大学为部省合建高校，名单直发本校）。
    # 两段合计 110/239 与通知正文逐项一致。来源为河北科技大学教务处公开的完整 PDF。
    dict(year=2021, province="河北省", file="2021/河北省.pdf", fmt="pdf",
         doc_no="冀教高函〔2022〕41号",
         page_url="https://jiaowu.web.hebust.edu.cn/tzgg/a3071d6963ce407597bb45af30fac8a9.htm",
         attach_url=("https://jiaowu.web.hebust.edu.cn/docs/2025-09/"
                     "3c284ee9501a4304b920de1bf4663d66.pdf"),
         expect={"国家级": 110, "省级": 239},
         anchor="河北省教育厅通知正文：全省 110 个国家级 / 239 个省级（省属 93/227 + 河北大学 17/12）"),
    # ---- 山东 2019：教育部通知附件 1/2 的「（山东省）」页（省属高校，附件 1 国家级 / 附件 2 省级）。
    # 省级 478 = 省属 473（省厅口径：2019 年省属高校立项 473 个）+ 哈工大威海校区 5 行（附件原样列在
    # 山东页，备注「威海校区」，按校区校名挂 SX00017 哈尔滨工业大学(威海)，不挂本部）。
    # 国家级 157 与校方公开抽查一致（山师 16+4=20、山财 13 国家级）。序号 1..157 / 1..478 连续（第 2 行合并单元格显示「...」）。
    dict(year=2019, province="山东省", file="2019/山东省.xlsx",
         doc_no="教高厅函〔2019〕46号",
         page_url="https://jwc.lyu.edu.cn/2021/0922/c11682a188287/page.htm",
         attach_url=("https://jwc.lyu.edu.cn/_upload/article/files/7a/aa/"
                     "23f27d81416896ddb02ab5176597/"
                     "0f77bc55-58f8-48c6-a568-35095aaa0c8a.xlsx"),
         expect={"国家级": 157, "省级": 478},
         anchor="教育部办公厅通知附件 1/2「（山东省）」页原文：序号 1..157 / 1..478 连续；"
                "省级 473（省属，省厅 2019 口径）+ 哈工大威海 5 = 478；校方抽查山师 16+4、山财 13 一致"),
]

# 省厅公开的三年累计口径（安徽）：国家级 298、省级 617（44 所省属本科高校）
ANCHOR_TOTAL = {"安徽省": {"国家级": 298, "省级": 617}}
LEVELS = ("国家级", "省级")

# 附件「备注」列里的校区标注 → 库内独立校区校名（只收已核实的；不认识的直接拒收，不猜）。
# 山东 2019 省级表把哈工大威海 5 行列在山东页，备注「威海校区」；core_school 有
# SX00017「哈尔滨工业大学(威海)」，必须挂校区、不得挂到本部（哈尔滨工业大学）。
CAMPUS_REMARK = {"威海校区": "哈尔滨工业大学(威海)"}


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
        header = [norm(c) for c in rows[hi]]
        col_note = header.index("备注") if "备注" in header else None
        for r in rows[hi + 1:]:
            if not r or r[0] is None or norm(r[0]) == "":
                continue
            school, major = norm(r[col_school]), norm(r[col_major])
            # 备注列：纯数字（如临沂大学 1..13 的编号）忽略；校区标注按已核实映射换校名
            note = norm(r[col_note]) if col_note is not None and len(r) > col_note else ""
            if note and not note.isdigit():
                if note not in CAMPUS_REMARK:
                    raise SystemExit(f"{path.name}/{level} 未知备注「{note}」（{school}/{major}），拒收不猜")
                school = CAMPUS_REMARK[note]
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


def parse_pdf(path: Path, expect: dict[str, int]) -> list[dict[str, Any]]:
    """解析省厅通知 PDF：正文 + 附件名单（每行 序号/高校名称/专业名称 各占一行）。

    结构变化（缺名单标题、序号不连续、截断、条数与通知口径不符、文件内重复）一律拒收整份。
    同时解析「(河北省)」全省页与「(某校)」单校附页（部省合建高校名单直发本校），
    以两者合计对齐通知正文口径；不区分来源页，只校验总条数。
    """
    try:
        import fitz  # PyMuPDF
    except ImportError as e:  # pragma: no cover
        raise SystemExit(f"解析 PDF 需要 PyMuPDF（fitz）：{e}")
    doc = fitz.open(path)
    flat: list[str] = []
    for pno in range(doc.page_count):
        for line in doc[pno].get_text().split("\n"):
            if line.strip():
                flat.append(line.strip())
    entries: list[dict[str, Any]] = []
    level: str | None = None
    scope: str | None = None
    expected = 0
    i = 0
    while i < len(flat):
        n = norm(flat[i])
        # 名单标题：只含 国家级 或 只含 省级（正文「国家级和省级」不会被匹配）
        if "一流本科专业建设点名单" in n and (("国家级" in n) != ("省级" in n)):
            level = "国家级" if "国家级" in n else "省级"
            scope = None
            expected = 0
            i += 1
            continue
        # 范围行：「(河北省)」「(河北大学)」
        if re.fullmatch(r"[（(][^（）()]{2,12}[)）]", n):
            scope = n.strip("（）()")
            expected = 0
            i += 1
            continue
        if n.replace(" ", "") in ("序号", "高校名称", "专业名称", "附件1", "附件2", "—"):
            i += 1
            continue
        if level is None or scope is None:
            i += 1
            continue
        if n.isdigit():
            # 页脚「— 2 —」在文本流里可能是 0/1 拆开的数字串，后面紧跟「—」
            j = i
            while j < len(flat) and norm(flat[j]).isdigit():
                j += 1
            if j < len(flat) and flat[j] == "—":
                i = j
                continue
            if int(n) != expected + 1:
                raise SystemExit(f"{path.name} 序号不连续：{n} != {expected + 1}")
            if i + 2 >= len(flat):
                raise SystemExit(f"{path.name} 文本截断（序号 {n} 缺校名/专业名）")
            school, major = norm(flat[i + 1]), norm(flat[i + 2])
            if not school or not major or "—" in (school, major):
                raise SystemExit(f"{path.name} 序号 {n} 有空校名/专业名")
            entries.append({"official_school_name": school, "major_name": major,
                            "level": level, "scope": scope})
            expected += 1
            i += 3
            continue
        # 范围行与表头之间的说明文字（仅出现在每个名单的第一行之前）
        if expected == 0 and ("名单" in n or "高校" in n or "如下" in n):
            i += 1
            continue
        raise SystemExit(f"{path.name} 无法解析的行：{flat[i]!r}")
    got = {lv: sum(1 for x in entries if x["level"] == lv) for lv in LEVELS}
    if got != expect:
        raise SystemExit(
            f"{path.name} 条数与省厅口径不符：文件 {got} != 锚点 {expect}")
    seen: set[tuple[str, str, str]] = set()
    for x in entries:
        key = (x["official_school_name"], x["major_name"], x["level"])
        if key in seen:
            raise SystemExit(f"{path.name} 文件内重复条目：{key}")
        seen.add(key)
    return entries


def parse_source(src: dict[str, Any]) -> list[dict[str, Any]]:
    """按附件格式分发解析（xlsx 默认 / pdf）。"""
    path = RAW / src["file"]
    if not path.exists():
        raise SystemExit(f"缺附件文件：{path}")
    if src.get("fmt") == "pdf":
        return parse_pdf(path, src["expect"])
    return parse_xlsx(path, src["expect"])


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
        entries = parse_source(src)
        rows = build_rows(entries, src, alias, major_idx)
        all_rows.extend(rows)
        sch_matched = len({r["official_school_name"] for r in rows
                           if r["match_status"] == "matched"})
        sch_total = len({r["official_school_name"] for r in rows})
        major_hit = sum(1 for r in rows if r["major_id"])
        registry.append({
            "province": src["province"], "year": src["year"], "doc_no": src["doc_no"],
            "format": src.get("fmt", "xlsx"),
            "scopes": sorted({r.get("scope", "") for r in entries} - {""}),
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
            con.execute(
                f"DELETE FROM {TABLE} WHERE source_kind='省级附件' "
                "AND province=? AND batch_year=?",
                (src["province"], src["year"]))
        con.executemany(
            f"""INSERT INTO {TABLE}
                (official_school_name, school_id, major_name, major_id, level,
                 batch_year, province, match_status, doc_no, source_url, source_kind)
                VALUES (:official_school_name, :school_id, :major_name, :major_id, :level,
                        :batch_year, :province, :match_status, :doc_no, :source_url,
                        '省级附件')""",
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
