#!/usr/bin/env python3
"""部属高校一流本科专业名单 P4 导入（4 所边界校正文锚点 + 2 所拒收记录）。

承接 50 号可得性评估中「列项边界不清」的 4 所 list 高校与 2 所 blocked 高校：
  * 中国民航大学、中国矿业大学(北京)、中央美术学院、中国人民公安大学：
    逐页核对后，校方新闻正文均含**完整专业名清单 + 总数锚点**，可按 P2 的
    正文枚举规则（最长优先、不重叠、条数锚点拒收）安全入库。
  * 大连海事大学、北京电子科技学院：如实拒收，不推算（见 REJECTED）。

与 P1/P2/P3 写入同一张表（source_kind='高校自公布'），只替换本校行。

语义铁律（同 49/51/52/53）：
  * 官方建设点身份，不是排名、没有分数；不进档位/预测/排序。
  * 条数锚点：正文「N 个专业」与抽取数逐项相等，不符整校拒收。
  * 专业名走 core_major.name 精确命中，未命中必须显式列出、绝不按前缀挂靠。
  * 年度以校方通知明确写的为准；缺的批次留空不推算。
  * 同一专业先省级后升国家级，按逐条建设点身份两条都留（同东北师大口径）。

四校来源与锚点：
  * 中国民航大学：2020 年度（6=国2+省4）+ 2021 年度（11=国4+省7），
    合计 17 条；2019 年度仅有累计数「2019 年至今 13 个」无专业名，不推算。
  * 中国矿业大学(北京)：2020 年度 10 条（国6+北京市级4）；
    累计「国家级 15 / 北京市级 5」未列明名单，不推算。
  * 中央美术学院：2019（国6+省2）+ 2020（国5+省1）+ 2021（国5+省3），
    合计 22 条（国16+省6），与校方「国家级 16、北京市级一流专业 6」完全吻合；
    「雕塑」入选的北京高校百个「重点建设一流专业」是另一项目，不入库。
  * 中国人民公安大学：2021 年度第三批（教高厅函〔2022〕14号）7 条
    （国4+北京市级3）；累计「国家级 11 / 北京市级 5」未列明名单，不推算。

用法：
    python -m etl.first_class_major_school_import_p4             # dry-run
    python -m etl.first_class_major_school_import_p4 --apply     # 落库（只替换本校行）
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

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
RAW = ROOT / "data" / "raw" / "first_class_major" / "p4"
REGISTRY = ROOT / "data" / "registry" / "first_class_major_school_sources_p4.json"
TABLE = "ref_first_class_major"
LEVELS = ("国家级", "省级")
VALID_YEARS = {0, 2019, 2020, 2021}
SOURCE_KIND = "高校自公布"
PROVINCE = "部属高校"
DOC_NO = "校级公布"

sys.path.insert(0, str(ROOT / "etl"))
from first_class_major_school_import import (  # noqa: E402
    ensure_source_kind, load_major_index, load_school_alias, norm, sha256,
)
from first_class_major_school_import_p2 import text_claim  # noqa: E402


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

# 逐校正文锚点：每校一个或多个 (source_file, page_url, page_title, claims)
SCHOOLS: list[dict[str, Any]] = [
    dict(school="中国民航大学",
         pages=[
             dict(file="中国民航大学_2020.html",
                  url="https://www.cauc.edu.cn/zhv5/info/1026/7298.htm",
                  title="中航大6个专业入选2020年度国家级和省级一流本科专业建设“双万计划”",
                  claims=[
                      dict(start=r"(?=通信工程、飞行技术)", end=r"2个专业入选国家级",
                           level="国家级", year=2020, expect=2),
                      dict(start=r"(?=交通工程、电气工程及其自动化、法学、油气储运工程)",
                           end=r"4个专业入选省级", level="省级", year=2020, expect=4),
                  ]),
             dict(file="中国民航大学_2021.html",
                  url="https://www.cauc.edu.cn/news2018/info/1004/12518.htm",
                  title="中航大11个专业入选2021年度一流本科专业建设“双万计划”",
                  claims=[
                      dict(start=r"(?=飞行器动力工程、工商管理、英语、计算机科学与技术)",
                           end=r"共4个专业获批成为国家级", level="国家级", year=2021, expect=4),
                      dict(start=r"(?=安全工程、土木工程、机械电子工程、自动化、信息与计算科学、统计学、材料化学)",
                           end=r"共7个专业获批成为省级", level="省级", year=2021, expect=7),
                  ]),
         ],
         anchor="2020 年度 6=国2+省4；2021 年度 11=国4+省7；累计 17 条",
         note="2019 年度仅「2019 年至今 13 个」累计数、无专业名，不推算"),

    dict(school="中国矿业大学(北京)",
         pages=[
             dict(file="中国矿业大学(北京)_新闻.html",
                  url="https://news8.cumtb.edu.cn/info/1003/15784.htm",
                  title="我校获6个国家级和4个北京市级一流本科专业建设点",
                  claims=[
                      dict(start=r"(?=工程力学、机械工程、计算机科学与技术、测绘工程、化学工程与工艺、地质工程)",
                           end=r"等6个专业入选国家级", level="国家级", year=2020, expect=6),
                      dict(start=r"(?=建筑学、消防工程、会计学、行政管理)",
                           end=r"等4个专业入选北京市", level="省级", year=2020, expect=4),
                  ]),
         ],
         anchor="2020 年度 10=国6+北京市级4",
         note="累计「国家级 15 / 北京市级 5」未列明名单，不推算；机电学院页为 2020 的子集"),

    dict(school="中央美术学院",
         pages=[
             dict(file="中央美术学院_2020.html",
                  url="https://www.cafa.edu.cn/st/2020/90120262.htm",
                  title="2020开门红：中央美术学院9个本科专业入选教育部“双万计划”及北京市“百个重点”",
                  claims=[
                      dict(start=r"(?=中国画、绘画、美术学、视觉传达设计、建筑学、实验艺术)",
                           end=r"六个专业入选国家级", level="国家级", year=2019, expect=6),
                      dict(start=r"(?=产品设计、艺术管理)",
                           end=r"两个专业入选北京市级", level="省级", year=2019, expect=2),
                  ]),
             dict(file="中央美术学院_2021.html",
                  url="https://www.cafa.edu.cn/st/2021/90120877.htm",
                  title="喜讯！中央美术学院五个专业获国家级一流本科专业建设点",
                  claims=[
                      dict(start=r"(?=“艺术史论”、“雕塑”、“书法学”、“产品设计”、“艺术与科技”)",
                           end=r"五个专业获国家级", level="国家级", year=2020, expect=5),
                      dict(start=r"(?=数字媒体艺术获北京市级)",
                           end=r"一流专业。", level="省级", year=2020, expect=1),
                  ]),
             dict(file="中央美术学院_2022.html",
                  url="https://www.cafa.edu.cn/st/2022/90121719.htm",
                  title="中央美院国家级和省级一流本科专业建设点增至23个",
                  claims=[
                      dict(start=r"(?=“数字媒体艺术”“风景园林”“摄影”“服装与服饰设计”“公共艺术”)",
                           end=r"5个国家级一流本科专业", level="国家级", year=2021, expect=5),
                      dict(start=r"(?=“动画”“文物保护与修复”“工艺美术”)",
                           end=r"3个北京市级一流本科专业", level="省级", year=2021, expect=3),
                  ]),
         ],
         anchor="国16+省6=22，与校方「国家级 16、北京市级一流专业 6」吻合",
         note="「雕塑」入选的北京高校百个「重点建设一流专业」属另一项目，不入库"),

    dict(school="中国人民公安大学",
         pages=[
             dict(file="中国人民公安大学_新增.html",
                  url="https://www.ppsuc.edu.cn/info/1533/11298.htm",
                  title="4+3！公大一流本科专业建设点再新增！",
                  claims=[
                      dict(start=r"(?=公安情报学、涉外警务)",
                           end=r"4个专业入选国家级", level="国家级", year=2021, expect=4),
                      dict(start=r"(?=国内安全保卫、警务指挥与战术、公安视听技术)",
                           end=r"3个专业入选北京市", level="省级", year=2021, expect=3),
                  ]),
         ],
         anchor="2021 年度第三批 7=国4+北京市级3（教高厅函〔2022〕14号）",
         note="累计「国家级 11 / 北京市级 5」未列明名单，不推算"),
]

# 如实拒收：只记录，不入库
REJECTED = [
    dict(school="大连海事大学",
         url="https://www.dlmu.edu.cn/info/1885/100858.htm",
         title="我校17个专业入选2021年度国家级和省级一流本科专业",
         reason="正文只有总数锚点「17 个专业，其中国家级 8、省级 9」，未列任何专业名清单；"
                "按「缺就是缺、不推算」不入库"),
    dict(school="北京电子科技学院",
         url="https://www.besti.edu.cn/49.news.detail.phtml?news_id=1024",
         title="…信息工程专业获评国家级一流本科专业建设点",
         reason="校网持续超时（read timeout / proxy error），仅检索标题提到 1 个专业，"
                "无法抓取正文核对级别与年度锚点；不入库"),
]


def text_of(file: str) -> str:
    fp = RAW / file
    if not fp.exists():
        raise SystemExit(f"缺原始页面：{fp}")
    soup = BeautifulSoup(fp.read_text(encoding="utf-8"), "html.parser")
    for t in soup(["script", "style"]):
        t.decompose()
    return re.sub(r"\s+", " ", soup.get_text(" ")).strip()


def parse_school(spec: dict[str, Any], major_names: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    files: list[str] = []
    hashes: dict[str, str] = {}
    for pg in spec["pages"]:
        f = pg["file"]
        files.append(f)
        hashes[f] = sha256(RAW / f)
        text = text_of(f)
        for ci, claim in enumerate(pg["claims"]):
            ctx = f"{spec['school']}/{f}/claim{ci}"
            entries.extend(text_claim(text, claim, ctx, major_names))
    return dedup(entries), {"files": files, "sha256": hashes}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="落库（只替换本批学校行）")
    ap.add_argument("--schools", default="", help="逗号分隔学校名，默认全部")
    args = ap.parse_args()
    want = [x.strip() for x in args.schools.split(",") if x.strip()]
    specs = [s for s in SCHOOLS if not want or s["school"] in want]

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        alias = load_school_alias(con)
        major_idx = load_major_index(con)
    finally:
        con.close()
    major_names = sorted(major_idx, key=len, reverse=True)

    all_rows: list[dict[str, Any]] = []
    registry: list[dict[str, Any]] = []
    for spec in specs:
        school = spec["school"]
        entries, meta = parse_school(spec, major_names)
        rows = []
        for e in entries:
            sid = alias.get(norm(e["official_school_name"])) or None
            rows.append(dict(e, school_id=sid,
                             major_id=major_idx.get(norm(e["major_name"])) or None,
                             match_status="matched" if sid else "unmatched",
                             province=PROVINCE, doc_no=DOC_NO,
                             source_url=spec["pages"][0]["url"], source_kind=SOURCE_KIND))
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
            "pages": [{"url": p["url"], "title": p["title"], "file": p["file"]} for p in spec["pages"]],
            "sha256": meta["sha256"],
            "total": len(rows),
            "counts": {lv: sum(1 for r in rows if r["level"] == lv) for lv in LEVELS},
            "year_dist": dict(sorted(yd.items())),
            "unmatched_majors": unmatched,
            "anchor": spec["anchor"], "note": spec["note"],
        })
        print(f"{school:<14} {len(rows):>3} 条 "
              f"{registry[-1]['counts']} {yd} 校名{'✓' if registry[-1]['school_id'] else '✗'}")

    print(f"合计 {len(all_rows)} 条 / {len({r['official_school_name'] for r in all_rows})} 校")
    print(f"拒收 {len(REJECTED)} 校：" + "、".join(r["school"] for r in REJECTED))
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
            [(SOURCE_KIND, s["school"]) for s in specs])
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
        print(f"落库：原 {before} → 现 {after} 行（仅替换本批 {len(specs)} 校）")
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    REGISTRY.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "captured_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "authority": "A（校方官网自公布，含教育部通知正文枚举）",
        "semantics": "官方建设点身份，非排名、无分数",
        "scope": "P4 边界校 4 所正文锚点入库 + 2 所拒收记录",
        "source_kind": SOURCE_KIND,
        "schools": registry,
        "rejected": REJECTED,
    }
    REGISTRY.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"来源登记：{REGISTRY.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
