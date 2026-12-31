#!/usr/bin/env python3
"""浙江省属本科高校「一流本科专业建设点」名单导入（校方自公布；ZJ 专项）。

背景（2026-12-31 核实）：
  * 浙江省教育厅未单独公开三批省级一流本科专业建设点完整名单（只有 2019 年浙江日报
    新闻口径 187 国家级 / 437 省级）；教育部通知附件按校分送，各校转发只保留本校行。
  * 因此浙江只能走「高校自公布」路径：逐校从教务处/本科院官网采集（同 51–55 号文档
    的部属高校路径）。
  * 本脚本支持两类原始件：
      - html：校方官网 HTML 表格（复用 P1 表格解析：表头校验 / 序号连续 / 条数锚点）
      - pdf ：教育部办公厅通知「分送」名单 PDF（附件 1 国家级 / 附件 2 省级，按年度
              分文件；fitz 抽文本层后按「序号 高校名称 专业名称」三段解析）
    只写 source_kind='高校自公布' 且 province='浙江省' 的行，重跑只替换本校行，
    不碰部属高校行与省级附件行。

语义铁律（同 49/51/52/53/54/55）：
  * 官方建设点身份，不是排名、没有分数，不进档位/预测/排序。
  * 校名走 core_school/alias 精确命中，专业名走 core_major.name 精确命中；挂不上留 NULL。
  * 条数锚点：每校每级别条数必须等于校方公开口径（正文总数或名单页序号 1..N 连续），
    对不上整校拒收，不写库。
  * 同专业「先省后国」升级：年度名单如实分年记录（与省级附件口径一致，两条并存），
    现役累计口径另记在 registry 的 anchor 里，不做合并去重。

用法：
    python -m etl.first_class_major_zj_import             # dry-run
    python -m etl.first_class_major_zj_import --apply     # 落库（只替换浙江省校方自公布行）
    python -m etl.first_class_major_zj_import --schools 浙江工商大学
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from first_class_major_school_import import (  # noqa: E402
    LEVELS, RAW, TABLE, VALID_YEARS, build_rows as _p1_build_rows,
    load_major_index, load_school_alias, norm, parse_school, sha256, table_grid,
)

DB = ROOT / "data" / "gaokao.db"
REGISTRY = ROOT / "data" / "registry" / "first_class_major_zj_sources.json"
SOURCE_KIND = "高校自公布"
PROVINCE = "浙江省"

# 每校 spec：
#   kind="html" → 同 P1：file / page_url / page_title / anchor / tables[...] / note
#   kind="pdf"  → files[{file,url,year,doc_no}] / expect{级别: 条数} / anchor / note
SCHOOLS: list[dict[str, Any]] = [
    {
        "school": "浙江工商大学",
        "kind": "pdf",
        "page_url": "https://jww.zjgsu.edu.cn/2023/0531/c1346a139206/page.htm",
        "page_title": "教育部办公厅公布国家级和省级一流本科专业建设点名单的通知",
        "files": [
            {"file": "zj/zjgsu/2019.pdf", "year": 2019,
             "doc_no": "教高厅函〔2019〕46号",
             "url": "https://jww.zjgsu.edu.cn/_upload/article/files/62/c6/1bef5579406990222bc9eb1f7733/3c49f318-d89a-4424-93eb-785cdc4e9d7b.pdf"},
            {"file": "zj/zjgsu/2020.pdf", "year": 2020,
             "doc_no": "教高厅函〔2021〕7号",
             "url": "https://jww.zjgsu.edu.cn/_upload/article/files/62/c6/1bef5579406990222bc9eb1f7733/3e6a51ca-befb-45fd-95ad-d9fb30449ed6.pdf"},
            {"file": "zj/zjgsu/2021.pdf", "year": 2021,
             "doc_no": "教高厅函〔2022〕14号",
             "url": "https://jww.zjgsu.edu.cn/_upload/article/files/62/c6/1bef5579406990222bc9eb1f7733/840823d4-b1f1-4c3b-be80-58bae0223d48.pdf"},
        ],
        "expect": {"国家级": 32, "省级": 25},
        "anchor": ("分送名单：2019 国15/省13、2020 国12/省4、2021 国5/省8；"
                   "校方 2022-06-14 新闻：国家级累计 32 个、省级现役 12 个"
                   "（10+2 个省级后升级为国家级）"),
        "note": "教育部办公厅通知分送原件（附件1/2），三份 PDF 由教务处页面下载",
    },
    {
        "school": "丽水学院",
        "kind": "html_typed",
        "file": "zj/lsu/20230506.html",
        "page_url": "http://jwc.lsu.edu.cn/2023/0506/c1417a329815/page.htm",
        "page_title": "关于做好2023年度国家级、省级一流本科专业建设点专业建设计划、总结及经费预算的通知",
        "tables": [
            {"index": 0, "header": ["序号", "类型", "专业类代码", "专业名称"],
             "type_col": "类型", "major_col": "专业名称"},
            {"index": 1, "header": ["序号", "类型", "专业类代码", "专业名称"],
             "type_col": "类型", "major_col": "专业名称"},
        ],
        "expect": {"国家级": 2, "省级": 9},
        "anchor": ("教务处通知两张表（序号 1..5 / 1..6）：国家级 2020 护理学、2021 计算机科学与技术；"
                   "省级 2019 六个 + 2020 电子商务 + 2021 汉语言文学、园林；与学校"
                   "「一流、优势特色专业一览表」一致"),
        "note": "两张表按年度分段，类型列同时含年度与级别",
    },
]


# --------------------------------------------------------------------------- #
# PDF 分送名单解析
# --------------------------------------------------------------------------- #
def _pdf_text(path: Path) -> str:
    import fitz  # PyMuPDF

    doc = fitz.open(path)
    try:
        return "\n".join(doc[i].get_text() for i in range(doc.page_count))
    finally:
        doc.close()


SEC_RE = re.compile(r"(20\d\d)\s*年度\s*(国家级|省级)\s*一流本科专业建设点名单")
SEQ_RE = re.compile(r"^(\d{1,4})(?:[.、]\s*|\s+)?(.*)$")


def parse_pdf_fensong(spec: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """解析教育部「分送」名单 PDF：按年度/级别分段，逐条读「序号 → 高校 → 专业」。"""
    school = spec["school"]
    entries: list[dict[str, Any]] = []
    segments: list[dict[str, Any]] = []
    for fspec in spec["files"]:
        path = RAW / fspec["file"]
        if not path.exists():
            raise SystemExit(f"{school} 缺 PDF：{path}")
        flat = re.sub(r"\s+", " ", _pdf_text(path))
        # 通知正文的附件名也会出现「YYYY 年度…名单（分送）」，只认紧跟表头「序号 高校名称」的段头
        marks = [m for m in SEC_RE.finditer(flat)
                 if "序号" in flat[m.end(): m.end() + 60]]
        if not marks:
            raise SystemExit(f"{school}/{path.name} 找不到「YYYY 年度国家级/省级…名单」段头")
        for i, m in enumerate(marks):
            year = int(m.group(1))
            level = m.group(2)
            if year != fspec["year"]:
                raise SystemExit(
                    f"{school}/{path.name} 段头年度 {year} != 文件登记 {fspec['year']}")
            end = marks[i + 1].start() if i + 1 < len(marks) else len(flat)
            seg = flat[m.end():end]
            seg = re.sub(r"^\s*序号\s*高校名称\s*专业名称\s*备注", "", seg)
            toks = [t for t in seg.split(" ") if t]
            seqs: list[int] = []
            got: list[str] = []
            k = 0
            while k < len(toks):
                mm = SEQ_RE.match(toks[k])
                if not mm:
                    k += 1
                    continue
                seq, rest = int(mm.group(1)), mm.group(2).strip()
                if rest.startswith(school):
                    major = rest[len(school):].strip()
                elif rest == "" and k + 1 < len(toks) and toks[k + 1].startswith(school):
                    major = toks[k + 1][len(school):].strip()
                    k += 1
                else:
                    raise SystemExit(f"{school}/{path.name} 第 {seq} 行不是本校：{toks[k]!r}")
                k += 1
                if major == "":
                    if k >= len(toks):
                        raise SystemExit(f"{school}/{path.name} 第 {seq} 行缺专业名")
                    major = toks[k]
                    k += 1
                if not major or major.isdigit():
                    raise SystemExit(f"{school}/{path.name} 第 {seq} 行专业名异常：{major!r}")
                seqs.append(seq)
                got.append(major)
            if seqs != list(range(1, len(seqs) + 1)):
                raise SystemExit(f"{school}/{path.name} {year}/{level} 序号不连续：{seqs}")
            if not got:
                raise SystemExit(f"{school}/{path.name} {year}/{level} 未解析出专业")
            segments.append({"file": fspec["file"], "year": year, "level": level,
                             "count": len(got), "majors": got})
            for major in got:
                entries.append(dict(official_school_name=school, major_name=major,
                                    level=level, batch_year=year))

    exp = spec["expect"]
    got_lv = {lv: sum(1 for e in entries if e["level"] == lv) for lv in LEVELS}
    for lv, n in exp.items():
        if got_lv.get(lv, 0) != n:
            raise SystemExit(
                f"{school} {lv} 条数与校方口径不符：解析 {got_lv.get(lv, 0)} != 锚点 {n}")

    seen: set[tuple[str, str, int]] = set()
    uniq: list[dict[str, Any]] = []
    for e in entries:
        key = (e["major_name"], e["level"], e["batch_year"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(e)
    meta = {"skipped_rows": len(entries) - len(uniq), "segments": segments}
    return uniq, meta


# --------------------------------------------------------------------------- #
# HTML 表格解析：类型列同时含年度与级别（如「2020年度国家级一流本科专业建设点」）
# --------------------------------------------------------------------------- #
TYPE_RE = re.compile(r"(20\d\d)\s*年度?\s*(国家级|省级)\s*一流本科专业建设点")


def parse_html_typed(spec: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """解析校方 HTML 表格：类型列形如「YYYY年度国家级/省级一流本科专业建设点」。

    每张表要求表头精确匹配、序号 1..N 连续；类型列不匹配的行（优势特色专业、
    校级项目等）计入 skipped_rows，不写库。
    """
    from bs4 import BeautifulSoup

    school = spec["school"]
    path = RAW / spec["file"]
    if not path.exists():
        raise SystemExit(f"{school} 缺原始页面：{path}")
    soup = BeautifulSoup(path.read_text(encoding="utf-8"), "html.parser")
    tbs = [t for t in soup.find_all("table") if len(t.find_all("tr")) >= 3]
    entries: list[dict[str, Any]] = []
    skipped = 0
    for tspec in spec["tables"]:
        idx = tspec["index"]
        if idx >= len(tbs):
            raise SystemExit(f"{school} 缺第 {idx} 张表（共 {len(tbs)} 张）")
        grid = table_grid(tbs[idx])
        header = tspec["header"]
        hi = None
        for i, row in enumerate(grid):
            cells = [c for c in row if c]
            if cells[:len(header)] == header and len(cells) == len(header):
                hi = i
                break
        if hi is None:
            raise SystemExit(f"{school}/表{idx} 找不到表头 {header}（实得 {grid[:1]}）")
        col = {name: k for k, name in enumerate(header)}
        ncol = len(header)
        seqs: list[int] = []
        for row in grid[hi + 1:]:
            cells = (list(row) + [""] * ncol)[:ncol]
            if not any(cells):
                continue
            seq = cells[col["序号"]]
            if not seq.isdigit():
                skipped += 1
                continue
            seqs.append(int(seq))
            typ = cells[col[tspec["type_col"]]]
            m = TYPE_RE.search(typ)
            if not m:
                skipped += 1
                continue
            year, level = int(m.group(1)), m.group(2)
            if year not in VALID_YEARS:
                raise SystemExit(f"{school} 年度越界：{year}（{typ}）")
            major = norm(cells[col[tspec["major_col"]]])
            if not major:
                raise SystemExit(f"{school}/表{idx} 第 {seq} 行空专业名")
            entries.append(dict(official_school_name=school, major_name=major,
                                level=level, batch_year=year))
        if seqs != list(range(1, len(seqs) + 1)):
            raise SystemExit(f"{school}/表{idx} 序号不连续：{seqs}")

    exp = spec["expect"]
    got_lv = {lv: sum(1 for e in entries if e["level"] == lv) for lv in LEVELS}
    for lv, n in exp.items():
        if got_lv.get(lv, 0) != n:
            raise SystemExit(
                f"{school} {lv} 条数与校方口径不符：解析 {got_lv.get(lv, 0)} != 锚点 {n}")

    seen: set[tuple[str, str, int]] = set()
    uniq: list[dict[str, Any]] = []
    for e in entries:
        key = (e["major_name"], e["level"], e["batch_year"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(e)
    return uniq, {"skipped_rows": skipped, "segments": []}


def parse_spec(spec: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    kind = spec.get("kind", "html")
    if kind == "html":
        return parse_school(spec)
    if kind == "html_typed":
        return parse_html_typed(spec)
    if kind == "pdf":
        return parse_pdf_fensong(spec)
    raise SystemExit(f"{spec['school']} 未知 kind={kind}")


def build_rows(entries: list[dict[str, Any]], spec: dict[str, Any],
               alias: dict[str, str], major_idx: dict[str, str]) -> list[dict[str, Any]]:
    rows = _p1_build_rows(entries, spec, alias, major_idx)
    for r in rows:
        r["province"] = PROVINCE
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--schools", default="")
    args = ap.parse_args()

    if not SCHOOLS:
        raise SystemExit("SCHOOLS 为空：先根据探测结果登记可解析学校")

    want = [x.strip() for x in args.schools.split(",") if x.strip()]
    specs = [s for s in SCHOOLS if not want or s["school"] in want]
    if want:
        missing = set(want) - {s["school"] for s in specs}
        if missing:
            raise SystemExit(f"未登记学校：{sorted(missing)}")

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        alias = load_school_alias(con)
        major_idx = load_major_index(con)
    finally:
        con.close()

    all_rows: list[dict[str, Any]] = []
    registry: list[dict[str, Any]] = []
    for spec in specs:
        entries, meta = parse_spec(spec)
        rows = build_rows(entries, spec, alias, major_idx)
        all_rows.extend(rows)
        sch_id = alias.get(spec["school"])
        unmatched_majors = sorted({r["major_name"] for r in rows if not r["major_id"]})
        year_dist: dict[str, int] = {}
        for r in rows:
            k = f"{r['batch_year']}/{r['level']}"
            year_dist[k] = year_dist.get(k, 0) + 1
        if spec.get("kind") == "pdf":
            files = [{"file": f["file"], "sha256": sha256(RAW / f["file"]), "url": f["url"],
                      "doc_no": f.get("doc_no", ""), "year": f["year"]}
                     for f in spec["files"]]
        else:
            files = [{"file": spec["file"], "sha256": sha256(RAW / spec["file"]),
                      "url": spec["page_url"], "year": None}]
        registry.append({
            "school": spec["school"], "school_id": sch_id,
            "page_url": spec["page_url"], "page_title": spec["page_title"],
            "files": files,
            "counts": {lv: sum(1 for r in rows if r["level"] == lv) for lv in LEVELS},
            "total": len(rows),
            "year_dist": dict(sorted(year_dist.items())),
            "skipped_rows": meta["skipped_rows"],
            "segments": [{"year": s["year"], "level": s["level"], "count": s["count"]}
                         for s in meta.get("segments", [])],
            "majors_matched_rows": sum(1 for r in rows if r["major_id"]),
            "unmatched_majors": unmatched_majors,
            "anchor": spec["anchor"], "note": spec["note"],
        })
        print(f"{spec['school']:<14} 共 {len(rows):>3} 条 "
              f"（国家级 {registry[-1]['counts']['国家级']} / 省级 {registry[-1]['counts']['省级']}）"
              f" 年度 {registry[-1]['year_dist']}"
              f" 校名 {'✓' if sch_id else '✗'} 专业命中 "
              f"{registry[-1]['majors_matched_rows']}/{len(rows)}"
              + (f" 未命中专业 {unmatched_majors}" if unmatched_majors else ""))

    years = {r["batch_year"] for r in all_rows}
    print(f"合计 {len(all_rows)} 条 / {len({r['official_school_name'] for r in all_rows})} 校；"
          f"年度集合 {sorted(years)}")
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
        names = [s["school"] for s in specs]
        con.executemany(
            f"DELETE FROM {TABLE} WHERE source_kind=? AND province=? AND official_school_name=?",
            [(SOURCE_KIND, PROVINCE, n) for n in names])
        con.executemany(
            f"""INSERT INTO {TABLE}
                (official_school_name, school_id, major_name, major_id, level,
                 batch_year, province, match_status, doc_no, source_url, source_kind)
                VALUES (:official_school_name, :school_id, :major_name, :major_id, :level,
                        :batch_year, :province, :match_status, :doc_no, :source_url,
                        :source_kind)""",
            all_rows)
        n = con.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        con.commit()
        print(f"落库：原 {before} 行 → 现 {n} 行（本次按 source_kind='{SOURCE_KIND}'、"
              f"province='{PROVINCE}'、{len(names)} 校替换）")
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    REGISTRY.parent.mkdir(parents=True, exist_ok=True)
    if REGISTRY.exists():
        old = json.loads(REGISTRY.read_text(encoding="utf-8"))
        merged = {x["school"]: x for x in old.get("schools", [])}
        merged.update({x["school"]: x for x in registry})
        registry = [merged[k] for k in sorted(merged)]
    payload = {
        "captured_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "authority": "A（校方官网自公布；名单为教育部/省厅直发本校后由校方公开）",
        "semantics": "官方建设点身份，非排名、无分数；不得折算进位次预测或冲稳保分档",
        "scope": "浙江省属本科高校（ZJ 专项：校方公布的名单页/分送原件）",
        "source_kind": SOURCE_KIND,
        "province": PROVINCE,
        "schools": registry,
    }
    REGISTRY.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"来源登记：{REGISTRY.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
