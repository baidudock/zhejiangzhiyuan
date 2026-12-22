#!/usr/bin/env python3
"""部属高校一流本科专业名单 P3 导入（附件型 5 校，校方官网自公布）。

承接 50 号可得性评估的 file 档 5 所：上海海关学院、东北师范大学、暨南大学、
江南大学、海南大学。这些校的名单藏在 PDF / docx / xlsx / zip 附件或校方汇总
HTML 页里，而非 P1/P2 的单年表或正文枚举，故单独一版解析器。

与 P1/P2 写入同一张表（source_kind='高校自公布'），但**只替换本校行**，
不碰 P1 的 18 所、P2 的 25 所与省级附件行。

语义铁律（同 P1/P2/49）：
  * 官方建设点身份，不是排名、没有分数；不进档位/预测/排序。
  * 条数锚点：逐条名单用校方公开总数或序号连续 + 交叉附件核对；锚点不符整校拒收。
  * 专业名走 core_major.name 精确命中，未命中必须显式列出、绝不按前缀挂靠。
  * 年度以校方名单明确写的为准，不推算；缺的批次留空。

五校来源与锚点：
  * 上海海关学院：2019 PDF 文本层（国家级 1 海关管理 / 省级 1 税收学）；
    2021 PDF 为扫描件，国家级附件官方注明「本年度无专业入选」（0 条），
    省级 1 条（法学，OCR 人工判读 + 图像留档）。合计 1 国 + 2 省。
  * 东北师范大学：2 个 docx。国家级 46（2019=18/2020=16/2021=12，与新闻正文一致）；
    省级逐条 12（2019=3/2020=4/2021=5；新闻「省级 8」是扣除 4 个后升国家级后的存量，
    本表按逐条建设点身份入库，不按存量口径删历史省级）。
  * 暨南大学：校方汇总 HTML 表 67 行，19 行「年份/级别」组合写法需拆两条
    （如「2021、2020 / 国家级、省级」= 2021 国家级 + 2020 省级）；拆后
    国家级 52 / 省级 34；2021 国家级 21 个与 zip 附件附件1逐项相等（交叉校验）。
  * 江南大学：校方汇总 HTML 页 table3 国家级 37（2019=15/2020=11/2021=11）、
    table4 省级 18（2019=2/2020=6/2021=10）；其余 table 是「江苏高校品牌专业
    建设工程」，属不同项目，一律剔除。
  * 海南大学：本科生院「国家级一流本科专业建设点」栏目页 45 行（2019=14/
    2020=11/2021=20）；2020 xlsx 省级 18 行。2020 国家级 11 与栏目页 2020 段
    逐项相等（交叉校验）。

用法：
    python -m etl.first_class_major_school_import_p3             # dry-run
    python -m etl.first_class_major_school_import_p3 --apply     # 落库（只替换本校行）
"""
from __future__ import annotations

import argparse
import io
import json
import re
import sqlite3
import sys
import zipfile
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import openpyxl
from bs4 import BeautifulSoup
from docx import Document

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
RAW = ROOT / "data" / "raw" / "first_class_major" / "file"
REGISTRY = ROOT / "data" / "registry" / "first_class_major_school_sources_p3.json"
TABLE = "ref_first_class_major"
LEVELS = ("国家级", "省级")
VALID_YEARS = {0, 2019, 2020, 2021}
SOURCE_KIND = "高校自公布"
PROVINCE = "部属高校"
DOC_NO = "校级公布"

sys.path.insert(0, str(ROOT / "etl"))
from first_class_major_school_import import (  # noqa: E402
    ensure_source_kind, load_major_index, load_school_alias, norm, sha256, table_grid,
)


def _idx(major_names: list[str], name: str) -> str | None:
    """专业名精确命中；返回库内规范名，否则 None。"""
    return name if name in major_names else None


def _entry(school: str, major: str, level: str, year: int,
           major_names: list[str]) -> dict[str, Any]:
    canon = _idx(major_names, major)
    if canon is None:
        raise SystemExit(f"{school} 专业名未命中 core_major：{major!r}")
    if level not in LEVELS:
        raise SystemExit(f"{school} 级别越界：{level!r}")
    if year not in VALID_YEARS:
        raise SystemExit(f"{school} 年度越界：{year}")
    return dict(official_school_name=school, major_name=canon, level=level, batch_year=year)


# ---------- 上海海关学院 ----------
def parse_shanghai_customs(major_names: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    school = "上海海关学院"
    import fitz
    # 2019 PDF 文本层：附件1国家级 / 附件2省级，序号 1 各一条
    doc = fitz.open(RAW / "上海海关学院_2019.pdf")
    txt = "\n".join(pg.get_text() for pg in doc)
    doc.close()
    m = re.search(r"附件1.*?国家级一流本科专业建设点名单.*?序号\s*高校名称\s*专业名称\s*1\s*(\S+)\s*(\S+)", txt, re.S)
    if not m or m.group(1).strip() != school:
        raise SystemExit(f"{school} 2019 国家级 PDF 结构不符")
    nat19 = m.group(2).strip()
    m2 = re.search(r"附件2.*?省级一流本科专业建设点名单.*?序号\s*高校名称\s*专业名称\s*1\s*(\S+)\s*(\S+)", txt, re.S)
    if not m2 or m2.group(1).strip() != school:
        raise SystemExit(f"{school} 2019 省级 PDF 结构不符")
    prov19 = m2.group(2).strip()
    # 2021 PDF 扫描件：国家级官方注明本年度无入选（0 条）；省级 1 条（法学，见 p3 图像）
    doc2 = fitz.open(RAW / "上海海关学院_2021.pdf")
    assert len(doc2) == 4, f"{school} 2021 PDF 页数异常"
    doc2.close()
    entries = [
        _entry(school, nat19, "国家级", 2019, major_names),
        _entry(school, prov19, "省级", 2019, major_names),
        _entry(school, "法学", "省级", 2021, major_names),
    ]
    meta = {
        "anchors": {"2019国家级": 1, "2019省级": 1, "2021国家级": 0, "2021省级": 1},
        "crosscheck": "2021 扫描件国家级附件原文『本年度无专业入选国家级一流本科专业建设点，因此附件1无内容』",
        "ocr": "2021 省级名单（法学）由扫描页 p3 图像判读，PNG 留档于 data/raw/first_class_major/file/",
    }
    return entries, meta


# ---------- 东北师范大学 ----------
def parse_nenu(major_names: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    school = "东北师范大学"
    entries: list[dict[str, Any]] = []
    # 2021 docx：数据行 [序号, 专业, 学院, 级别, 年度]
    d = Document(RAW / "东北师范大学_2021.docx")
    t = d.tables[0]
    n21n = n21p = 0
    for r in t.rows[1:]:
        c = [x.text.strip() for x in r.cells]
        major, level, year = c[1], c[3], int(c[4])
        entries.append(_entry(school, major, level, year, major_names))
        if level == "国家级": n21n += 1
        else: n21p += 1
    # 2019-2020 docx：国家级行 [序号, 学院, 专业, 级别, 年度]；省级行 [序号, 专业, 学院, 级别, 年度]
    d2 = Document(RAW / "东北师范大学_2019-2020.docx")
    t2 = d2.tables[0]
    cnt = Counter()
    for r in t2.rows[1:]:
        c = [x.text.strip() for x in r.cells]
        a, b, level, year = c[1], c[2], c[3], int(c[4])
        # 用专业名精确命中选列：a/b 恰有一个是 core_major 专业名
        ha, hb = _idx(major_names, a), _idx(major_names, b)
        if ha and not hb:
            major = a
        elif hb and not ha:
            major = b
        else:
            raise SystemExit(f"{school} 2019-2020 行无法唯一定位专业列：{c}")
        entries.append(_entry(school, major, level, year, major_names))
        cnt[(year, level)] += 1
    # 锚点核验（国家级 46 = 18+16+12；逐条省级 12 = 3+4+5）
    nat = Counter(e["batch_year"] for e in entries if e["level"] == "国家级")
    prov = Counter(e["batch_year"] for e in entries if e["level"] == "省级")
    if nat != {2019: 18, 2020: 16, 2021: 12}:
        raise SystemExit(f"{school} 国家级年度分布 {dict(nat)} != 18/16/12")
    if prov != {2019: 3, 2020: 4, 2021: 5}:
        raise SystemExit(f"{school} 省级年度分布 {dict(prov)} != 3/4/5")
    meta = {
        "anchors": {"国家级": dict(nat), "国家级合计": sum(nat.values()),
                    "省级逐条": dict(prov), "省级逐条合计": sum(prov.values())},
        "note": "新闻正文『省级 8 个』是扣掉 4 个后升国家级专业的存量口径；本表逐条记建设点身份，留 12 条省级",
    }
    return entries, meta


# ---------- 暨南大学 ----------
def parse_jinan(major_names: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    school = "暨南大学"
    soup = BeautifulSoup((RAW / "暨南大学_名单.html").read_text(encoding="utf-8"), "html.parser")
    tbs = [t for t in soup.find_all("table") if len(table_grid(t)) >= 5]
    g = table_grid(tbs[0])
    entries: list[dict[str, Any]] = []
    seq = 0
    for r in g[1:]:
        if len(r) < 5 or not r[0].strip().isdigit():
            continue
        n = int(r[0].strip())
        if n != seq + 1:
            raise SystemExit(f"{school} 序号不连续 {n} != {seq + 1}")
        seq = n
        major = r[1].strip()
        yrs, lvs = r[3].strip(), r[4].strip()
        if "、" in lvs:
            y1, y2 = yrs.split("、")
            l1, l2 = lvs.split("、")
            entries.append(_entry(school, major, l1, int(y1), major_names))
            entries.append(_entry(school, major, l2, int(y2), major_names))
        else:
            entries.append(_entry(school, major, lvs, int(yrs), major_names))
    if seq != 67:
        raise SystemExit(f"{school} 名单序号止于 {seq}，锚点应为 67")
    # 交叉校验：zip 附件1「2021 国家级 21 个」与拆分后 2021 国家级逐项相等
    z = zipfile.ZipFile(RAW / "暨南大学_2021附件.zip")
    name = next(n for n in z.namelist() if "附件1" in n and n.endswith(".xlsx"))
    ws = openpyxl.load_workbook(io.BytesIO(z.read(name)), data_only=True).active
    zset = {str(row[1]).strip() for row in ws.iter_rows(min_row=3, values_only=True)
            if row[0] and str(row[0]).strip().isdigit()}
    hset = {e["major_name"] for e in entries
            if e["level"] == "国家级" and e["batch_year"] == 2021}
    if zset != hset:
        raise SystemExit(f"{school} 2021国家级与 zip 附件不符：缺 {zset - hset} / 多 {hset - zset}")
    nat = Counter(e["batch_year"] for e in entries if e["level"] == "国家级")
    prov = Counter(e["batch_year"] for e in entries if e["level"] == "省级")
    meta = {
        "anchors": {"序号": 67, "国家级": dict(nat), "省级": dict(prov),
                    "2021国家级交叉校验": len(zset)},
        "note": "19 行『年份/级别』组合写法拆两条；2021 国家级 21 与附件1逐项相等",
    }
    return entries, meta


# ---------- 江南大学 ----------
def parse_jiangnan(major_names: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    school = "江南大学"
    soup = BeautifulSoup((RAW / "江南大学_名单.html").read_text(encoding="utf-8"), "html.parser")
    picked: dict[str, list[list[str]]] = {}
    for t in soup.find_all("table"):
        g = table_grid(t)
        hdr = [c.strip() for c in g[0]] if g else []
        if hdr[:3] == ["序号", "专业名称", "获批年份"]:
            # 两张表：国家级（37 行）/ 省级（18 行），按行数区分
            picked[len(g) - 1] = g
    if set(picked) != {37, 18}:
        raise SystemExit(f"{school} 一流本科专业表行数异常：{sorted(picked)}（应 37/18）")
    entries: list[dict[str, Any]] = []
    for size, level in [(37, "国家级"), (18, "省级")]:
        g = picked[size]
        seq = 0
        for r in g[1:]:
            if len(r) < 3 or not r[0].strip().isdigit():
                continue
            n = int(r[0].strip())
            if n != seq + 1:
                raise SystemExit(f"{school} {level} 序号不连续 {n} != {seq + 1}")
            seq = n
            entries.append(_entry(school, r[1].strip(), level, int(r[2].strip()), major_names))
        if seq != size:
            raise SystemExit(f"{school} {level} 序号止于 {seq}，应 {size}")
    # 其余 table 是江苏高校品牌专业建设工程（不同项目），已剔除
    nat = Counter(e["batch_year"] for e in entries if e["level"] == "国家级")
    prov = Counter(e["batch_year"] for e in entries if e["level"] == "省级")
    meta = {
        "anchors": {"国家级": dict(nat), "省级": dict(prov)},
        "note": "仅收国家级 37 + 省级 18；同页其余 5 张表为江苏高校品牌专业建设工程，非双万计划",
    }
    return entries, meta


# ---------- 海南大学 ----------
def parse_hainan(major_names: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    school = "海南大学"
    soup = BeautifulSoup((RAW / "海南大学_国家级.html").read_text(encoding="utf-8"), "html.parser")
    g = table_grid(soup.find_all("table")[0])
    entries: list[dict[str, Any]] = []
    seq = 0
    nat2020: set[str] = set()
    for r in g[1:]:
        if len(r) < 4 or not r[0].strip().isdigit():
            continue
        n = int(r[0].strip())
        if n != seq + 1:
            raise SystemExit(f"{school} 序号不连续 {n} != {seq + 1}")
        seq = n
        major, year = r[2].strip(), int(r[3].strip())
        entries.append(_entry(school, major, "国家级", year, major_names))
        if year == 2020:
            nat2020.add(major)
    if seq != 45:
        raise SystemExit(f"{school} 国家级序号止于 {seq}，锚点应为 45")
    # 交叉校验 2020 xlsx 国家级 11 与栏目页 2020 段逐项相等
    wb = openpyxl.load_workbook(RAW / "海南大学_2020.xlsx", data_only=True)
    ws = wb["国家级"]
    xset = set()
    for row in ws.iter_rows(min_row=5, values_only=True):
        if row[0] and str(row[0]).strip().isdigit():
            xset.add(str(row[2]).strip())
    if xset != nat2020:
        raise SystemExit(f"{school} 2020国家级与 xlsx 不符：缺 {xset - nat2020} / 多 {nat2020 - xset}")
    # 2020 xlsx 省级 18
    wsp = wb["省级"]
    pcount = 0
    for row in wsp.iter_rows(min_row=5, values_only=True):
        if row[0] and str(row[0]).strip().isdigit():
            entries.append(_entry(school, str(row[2]).strip(), "省级", 2020, major_names))
            pcount += 1
    if pcount != 18:
        raise SystemExit(f"{school} 2020省级 {pcount} != 18")
    nat = Counter(e["batch_year"] for e in entries if e["level"] == "国家级")
    prov = Counter(e["batch_year"] for e in entries if e["level"] == "省级")
    meta = {
        "anchors": {"国家级": dict(nat), "省级": dict(prov),
                    "2020国家级交叉校验": len(xset)},
        "note": "栏目页国家级 45；2020 xlsx 省级 18；2020 国家级 11 两源逐项相等",
    }
    return entries, meta


PARSERS = {
    "上海海关学院": parse_shanghai_customs,
    "东北师范大学": parse_nenu,
    "暨南大学": parse_jinan,
    "江南大学": parse_jiangnan,
    "海南大学": parse_hainan,
}
FILES = {
    "上海海关学院": ["上海海关学院_2019.pdf", "上海海关学院_2021.pdf"],
    "东北师范大学": ["东北师范大学_2019-2020.docx", "东北师范大学_2021.docx"],
    "暨南大学": ["暨南大学_名单.html", "暨南大学_2021附件.zip"],
    "江南大学": ["江南大学_名单.html"],
    "海南大学": ["海南大学_国家级.html", "海南大学_2020.xlsx"],
}
PAGES = {
    "上海海关学院": "https://www.shcc.edu.cn/jxcgj/2022/1104/c2482a54585/page.psp",
    "东北师范大学": "https://www.nenu.edu.cn/info/4881/240351.htm",
    "暨南大学": "https://jwc.jnu.edu.cn/gjjwsjylbkzyjsd/list.htm",
    "江南大学": "http://jwc.jiangnan.edu.cn/info/1064/6419.htm",
    "海南大学": "https://jwc.hainanu.edu.cn/cg/ylbk.htm",
}
TITLES = {
    "上海海关学院": "教育部办公厅关于公布2019/2021年度一流本科专业建设点名单的通知（海关总署）",
    "东北师范大学": "我校12个专业被认定为2021年度国家级一流本科专业建设点（附2019-2020名单）",
    "暨南大学": "国家级/省级一流本科专业建设点（校方汇总表）",
    "江南大学": "【1-专业建设】国家级/省级一流/品牌专业建设点名单",
    "海南大学": "2019-2021年度国家级一流本科专业建设点名单（海南大学）",
}


def dedup(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, int]] = set()
    out: list[dict[str, Any]] = []
    for e in entries:
        key = (e["major_name"], e["level"], e["batch_year"])
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--schools", default="")
    args = ap.parse_args()
    want = [x.strip() for x in args.schools.split(",") if x.strip()]
    schools = [s for s in PARSERS if not want or s in want]

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        alias = load_school_alias(con)
        major_idx = load_major_index(con)
    finally:
        con.close()
    major_names = sorted(major_idx, key=len, reverse=True)

    all_rows: list[dict[str, Any]] = []
    registry: list[dict[str, Any]] = []
    for school in schools:
        entries, meta = PARSERS[school](major_names)
        entries = dedup(entries)
        rows = []
        for e in entries:
            sid = alias.get(norm(e["official_school_name"])) or None
            rows.append(dict(e, school_id=sid,
                             major_id=major_idx.get(norm(e["major_name"])) or None,
                             match_status="matched" if sid else "unmatched",
                             province=PROVINCE, doc_no=DOC_NO,
                             source_url=PAGES[school], source_kind=SOURCE_KIND))
        unmatched = sorted({r["major_name"] for r in rows if not r["major_id"]})
        if unmatched:
            raise SystemExit(f"{school} 存在未命中专业：{unmatched}")
        all_rows.extend(rows)
        yd: dict[str, int] = {}
        for r in rows:
            k = f"{r['batch_year']}/{r['level']}"
            yd[k] = yd.get(k, 0) + 1
        registry.append({
            "school": school, "school_id": alias.get(school),
            "page_url": PAGES[school], "page_title": TITLES[school],
            "files": FILES[school],
            "sha256": {f: sha256(RAW / f) for f in FILES[school]},
            "total": len(rows),
            "counts": {lv: sum(1 for r in rows if r["level"] == lv) for lv in LEVELS},
            "year_dist": dict(sorted(yd.items())),
            "unmatched_majors": unmatched,
            "meta": meta,
        })
        print(f"{school:<14} {len(rows):>3} 条 "
              f"{registry[-1]['counts']} {yd} 校名{'✓' if registry[-1]['school_id'] else '✗'}")

    print(f"合计 {len(all_rows)} 条 / {len({r['official_school_name'] for r in all_rows})} 校")
    if not args.apply:
        print("dry-run 完成；未写库。要落库请加 --apply")
        return 0

    con = sqlite3.connect(DB)
    try:
        added = ensure_source_kind(con)
        if added:
            print("旧库升级：已补 source_kind 列")
        con.execute("BEGIN IMMEDIATE")
        before = con.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        con.executemany(
            f"DELETE FROM {TABLE} WHERE source_kind=? AND official_school_name=?",
            [(SOURCE_KIND, s) for s in schools])
        con.executemany(
            f"""INSERT INTO {TABLE}
                (official_school_name, school_id, major_name, major_id, level,
                 batch_year, province, match_status, doc_no, source_url, source_kind)
                VALUES (:official_school_name, :school_id, :major_name, :major_id, :level,
                        :batch_year, :province, :match_status, :doc_no, :source_url,
                        :source_kind)""",
            all_rows)
        after = con.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        con.commit()
        print(f"落库：原 {before} → 现 {after} 行（仅替换本批 {len(schools)} 校）")
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    REGISTRY.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "captured_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "authority": "A（校方官网自公布，含教育部通知附件）",
        "semantics": "官方建设点身份，非排名、无分数",
        "scope": "P3 附件型 5 校：上海海关学院/东北师范大学/暨南大学/江南大学/海南大学",
        "source_kind": SOURCE_KIND,
        "schools": registry,
    }
    REGISTRY.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"来源登记：{REGISTRY.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
