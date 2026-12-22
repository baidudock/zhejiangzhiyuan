#!/usr/bin/env python3
"""部属/部省合建高校「一流本科专业建设点」名单导入（校方自公布；P1：18 所全校累计表）。

背景（2026-12-22，详见 docs/架构设计/50、51）：
  * 教育部三轮通知（教高厅函〔2019〕46号 / 〔2021〕7号 / 〔2022〕14号）的名单附件按省拆分，
    只含省（区、市）属高校；中央部门所属高校（含部省合建高校）名单**直发本校**。
  * 因此部属高校只能逐校从校方教务处 / 本科招生网 / 新闻网公开页采集。
  * P1 先收 18 所「校方公布全校累计名单（HTML 表格）」的高校：表格无验证码、可机器解析、
    条数可与校方公开口径（正文总数 / 名单页序号 1..N 连续）逐项对齐。

语义铁律（与省级附件同一口径）：
  * 只做精确命中：校名走 core_school/alias；专业名走 core_major.name（重名取 program_count
    最大者，再按 major_id 升序）。挂不上留 NULL + unmatched，不猜。
  * 条数锚点：每校每级别条数必须等于校方公开口径（正文总数，或名单页序号 1..N 连续）；
    对不上整校拒收，不写库。
  * 年度：表格给出年度/批次就写 2019/2020/2021（「第一批/第二批/第三批」→ 2019/2020/2021
    年度，即使校方在批次后标注的是名单发布年 2021/2022）；校方累计表**未标注年度**的写 0
    （schema 注释：0 = 校方累计名单未标注年度），不推算。
  * 级别：表格写「北京市级 / 省级」归为「省级」；「校级」不属双万计划（国家级/省级），剔除。
  * 已由省厅附件覆盖的条目（如河北大学 2021 年度 17/12）不重复采集；本脚本只写
    source_kind='高校自公布' 的行，重跑只替换这一类行，不碰省级附件行。
  * province 统一写 '部属高校'（校方自公布不归属任何省级附件）；学校所在省份看
    core_school / ref_moe_school_list。

用法：
    python -m etl.first_class_major_school_import             # dry-run（需本地已抓取 HTML）
    python -m etl.first_class_major_school_import --fetch     # 缺失的原始页先抓取
    python -m etl.first_class_major_school_import --apply     # 落库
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

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
RAW = ROOT / "data" / "raw" / "first_class_major"
REGISTRY = ROOT / "data" / "registry" / "first_class_major_school_sources.json"
TABLE = "ref_first_class_major"
LEVELS = ("国家级", "省级")
VALID_YEARS = {0, 2019, 2020, 2021}
SOURCE_KIND = "高校自公布"
PROVINCE = "部属高校"
DOC_NO = "校级公布"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")

# 每校一张/多张表。字段说明：
#   school / file / page_url / page_title / anchor（口径说明）
#   tables: list of
#     index      —— 页面中第几个「>=3 行」的表格（0 起）
#     header     —— 表头（规范化后，逐列相等校验；两栏表写完整 6 列）
#     two_column —— 两栏并排表（央财：序号/专业/学院 × 2）
#     level      —— 固定级别字符串，或 {"col": 列名, "map": {原值: 级别}}；
#                    map 值为 None 表示该行不属双万计划（如青海大学「校级」），剔除
#     extra_levels —— 附加身份：[{"col": 列名, "when": 原值, "level": 级别}]
#                    （华农：级别=国家级 且 备注=省级 → 同时是省级建设点）
#     year       —— 固定整数（含 0），或 {"col": 列名, "kind": "int"}（去「年」转整数），
#                    或 {"col": 列名, "kind": "map", "map": {...}}；
#                    或 {"col": 列名, "kind": "batch", "map": {批: 年}, "suffix_ok": {...}}
#     expect     —— {级别: 条数} 锚点（必须与校方公开口径一致）
SCHOOLS: list[dict[str, Any]] = [
    dict(
        school="上海交通大学", file="school/上海交通大学.html",
        page_url="https://jwc.sjtu.edu.cn/info/1025/11756.htm",
        page_title="最新！交大60个专业入选国家级一流本科专业建设点",
        anchor="正文：获批国家级一流本科专业建设点累计达到60个；2021年度新增17个",
        tables=[dict(index=0, header=["序号", "学院", "专业名称", "批次"],
                     level="国家级",
                     year=dict(col="批次", kind="map",
                               map={"第一批": 2019, "第二批": 2020, "第三批": 2021}),
                     expect={"国家级": 60})],
        note="全校累计表，2019/2020/2021 三批齐全（批次→年度）",
    ),
    dict(
        school="上海外国语大学", file="school/上海外国语大学.html",
        page_url="https://info.shisu.edu.cn/87/da/c11a34778/page.htm",
        page_title="上外新增9个国家级一流本科专业建设点",
        anchor="正文：2020年度新增9个，至此共有21个专业入选国家级一流本科专业建设点",
        tables=[dict(index=0, header=["入选年份", "专业代码", "专业名称", "所属专业类"],
                     level="国家级", year=dict(col="入选年份", kind="int"),
                     expect={"国家级": 21})],
        note="全校累计表（仅国家级），页面截至 2020 年度（2019:12 + 2020:9 = 21），"
             "2021 年度未在此页体现",
    ),
    dict(
        school="上海财经大学", file="school/上海财经大学.html",
        page_url="https://news.sufe.edu.cn/d0/87/c192a184455/page.htm",
        page_title="喜报！我校又新增8个一流本科专业建设点",
        anchor="正文：共有24个专业入选国家级一流本科专业建设点，3个专业入选省级"
               "（其中2个同时获批国家级和省级）",
        tables=[
            dict(index=0, header=["序号", "专业名称", "学院", "入选年份"],
                 level="国家级", year=dict(col="入选年份", kind="int"),
                 expect={"国家级": 24}),
            dict(index=1, header=["序号", "专业名称", "学院", "入选年份", "备注"],
                 level="省级", year=dict(col="入选年份", kind="int"),
                 expect={"省级": 3}),
        ],
        note="表1 国家级 24（2019:9/2020:8/2021:7）；表2 省级 3（统计学、劳动与社会保障 2019，"
             "数据科学与大数据技术 2021；前两者备注 2020 年又入选国家级）",
    ),
    dict(
        school="东北大学", file="school/东北大学.html",
        page_url="https://aao.neu.edu.cn/8954/listm.htm",
        page_title="国家级一流本科专业建设点（教务处名单页）",
        anchor="教务处「国家级一流本科专业建设点」名单页：序号 1–39 连续，2019/2020/2021 齐全",
        tables=[dict(index=0, header=["序号", "专业名称", "获批时间"],
                     level="国家级", year=dict(col="获批时间", kind="int"),
                     expect={"国家级": 39})],
        note="全校累计表（仅国家级）39 个：2019:15 / 2020:12 / 2021:12",
    ),
    dict(
        school="中南民族大学", file="school/中南民族大学.html",
        page_url="https://www.scuec.edu.cn/jwc/info/1003/3456.htm",
        page_title="关于2024年一流本科专业建设点阶段性自查评审结果的公示",
        anchor="公示正文：共评出优秀专业5个、良好专业10个、整改专业9个（合计24个）",
        tables=[dict(index=0, header=["序号", "学院", "专业", "级别", "组别", "评审结果"],
                     level=dict(col="级别", map={"国家级": "国家级", "省级": "省级"}),
                     year=0, expect={"国家级": 7, "省级": 17})],
        note="校方 2024 年阶段性自查公示（覆盖全部 24 个建设点：国家级 7 + 省级 17），"
             "未标注年度",
    ),
    dict(
        school="中国地质大学(北京)", file="school/中国地质大学(北京).html",
        page_url="https://www.cugb.edu.cn/xynews/40964.jhtml",
        page_title="我校新增10个国家级、1个市级一流本科专业建设点",
        anchor="正文：截至目前共有国家级一流本科专业16个，北京市级一流本科专业4个",
        tables=[dict(index=0, header=["序号", "专业名称", "专业建设点级别", "获批年份"],
                     seq_restart=True,
                     level=dict(col="专业建设点级别", map={"国家级": "国家级", "省级": "省级"}),
                     year=dict(col="获批年份", kind="int"),
                     expect={"国家级": 16, "省级": 4})],
        note="全校累计表 16/4，页面截至 2020 年度（国家级 2019:6/2020:10，"
             "省级 2019:3/2020:1），2021 年度未在此页体现",
    ),
    dict(
        school="中央财经大学", file="school/中央财经大学.html",
        page_url="https://news.cufe.edu.cn/info/1002/52952.htm",
        page_title="四个第一！我校获批48个国家级和北京市一流本科专业建设点",
        anchor="正文：共获批48个，其中国家级35个、北京市一流本科专业建设点13个",
        tables=[
            dict(index=0, header=["序号", "专业", "所在学院", "序号", "专业", "所在学院"],
                 two_column=True, level="国家级", year=0, expect={"国家级": 35}),
            dict(index=1, header=["序号", "专业", "所在学院", "序号", "专业", "所在学院"],
                 two_column=True, level="省级", year=0, expect={"省级": 13}),
        ],
        note="两栏并排表：表1 国家级 35，表2 北京市级（归省级）13；未标注年度",
    ),
    dict(
        school="北京交通大学", file="school/北京交通大学.html",
        page_url="http://bksy.bjtu.edu.cn/major_construct/1.html",
        page_title="国家级一流本科专业建设点（本科生院名单页）",
        anchor="本科生院「国家级一流本科专业建设点」名单页：序号 1–47 连续，"
               "级别列全为「国家级一流本科专业建设点」",
        tables=[dict(index=0, header=["序号", "专业名称", "级别", "学院", "批次/时间"],
                     level=dict(col="级别",
                                map={"国家级一流本科专业建设点": "国家级"}),
                     year=dict(col="批次/时间", kind="batch",
                               map={"第一批": 2019, "第二批": 2020, "第三批": 2021},
                               suffix_ok={"第一批": {2019}, "第二批": {2021},
                                          "第三批": {2022}}),
                     expect={"国家级": 47})],
        note="全校累计表（仅国家级）47 个：第一批 17 / 第二批 17 / 第三批 13"
             "（批次后年份为名单发布年 2019/2021/2022，按批次归年度 2019/2020/2021）",
    ),
    dict(
        school="北京航空航天大学", file="school/北京航空航天大学.html",
        page_url="https://news.buaa.edu.cn/info/1002/56396.htm",
        page_title="北航新增20个一流本科专业建设点",
        anchor="正文：共获批60个，其中国家级49个、北京市级11个",
        tables=[dict(index=0, header=["序号", "专业", "级别"],
                     level=dict(col="级别", map={"国家级": "国家级", "北京市级": "省级"}),
                     year=0, expect={"国家级": 49, "省级": 11})],
        note="全校累计表 49/11（北京市级归省级）；未标注年度",
    ),
    dict(
        school="华中农业大学", file="school/华中农业大学.html",
        page_url="https://bksy.hzau.edu.cn/info/1017/1733.htm",
        page_title="华中农业大学国家级、省级一流本科专业建设点名单",
        anchor="正文：现有本科专业67个，其中国家级一流本科专业建设点31个、省级一流本科专业建设点29个",
        tables=[dict(index=0, header=["序号", "专业名称", "学院", "级别", "备注"],
                     level=dict(col="级别", map={"国家级": "国家级", "省级": "省级"}),
                     extra_levels=[dict(col="备注", when="省级", level="省级")],
                     year=0, expect={"国家级": 31, "省级": 29})],
        note="全校累计表：国家级 31；省级 29 = 级别列省级 19 + 级别国家级但备注「省级」10（同一专业两级）",
    ),
    dict(
        school="华中师范大学", file="school/华中师范大学.html",
        page_url="https://news.ccnu.edu.cn/info/1002/4537.htm",
        page_title="我校新增15个国家级一流本科专业建设点",
        anchor="正文：共获批45个国家级一流本科专业建设点；此外还有9个省级一流本科专业",
        tables=[
            dict(index=0, header=["序号", "专业", "培养单位", "入选时间"],
                 level="国家级", year=dict(col="入选时间", kind="int"),
                 expect={"国家级": 45}),
            dict(index=1, header=["序号", "专业", "培养单位", "入选时间"],
                 level="省级", year=dict(col="入选时间", kind="int"),
                 expect={"省级": 9}),
        ],
        note="表1 国家级 45（2019:17/2020:13/2021:15）；表2 省级 9（2020:2/2021:7）",
    ),
    dict(
        school="华侨大学", file="school/华侨大学.html",
        page_url="https://zsc.hqu.edu.cn/info/1012/3404.htm",
        page_title="我校26个专业入选2020年度一流本科专业建设“双万计划”",
        anchor="正文：2020年度 7个专业入选国家级、19个专业入选省级（累计 18/26 的其余批次未列）",
        tables=[
            dict(index=0, header=["序号", "专业名称", "所属学院"],
                 level="国家级", year=2020, expect={"国家级": 7}),
            dict(index=1, header=["序号", "专业名称", "所属学院"],
                 level="省级", year=2020, expect={"省级": 19}),
        ],
        note="页面为 2020 年度单年新增名单（7 国家级 + 19 省级），非累计表；"
             "2019/2021 年度未在此页，缺就是缺",
    ),
    dict(
        school="吉林大学", file="school/吉林大学.html",
        page_url="https://jwc.jlu.edu.cn/info/1463/8991.htm",
        page_title="国家级一流本科专业建设点名单（本科生院名单页）",
        anchor="本科生院「国家级一流本科专业建设点名单」：序号 1–62 连续",
        tables=[dict(index=0, header=["序号", "专业名称", "学院", "年度"],
                     level="国家级", year=dict(col="年度", kind="int"),
                     expect={"国家级": 62})],
        note="全校累计表（仅国家级）62 个：2019:33 / 2020:29；页面未列 2021 年度",
    ),
    dict(
        school="同济大学", file="school/同济大学.html",
        page_url="https://jwc.tongji.edu.cn/13/63/c30388a267107/page.htm",
        page_title="国家级一流本科专业建设点（本科生院名单页）",
        anchor="本科生院「国家级一流本科专业建设点」名单页：序号 1–60 连续，2019/2020/2021 齐全",
        tables=[dict(index=0, header=["序号", "专业名称", "学院", "获批年份"],
                     level="国家级", year=dict(col="获批年份", kind="int"),
                     expect={"国家级": 60})],
        note="全校累计表（仅国家级）60 个：2019:23 / 2020:18 / 2021:19",
    ),
    dict(
        school="武汉大学", file="school/武汉大学.html",
        page_url="https://news.whu.edu.cn/info/1002/67359.htm",
        page_title="全国第二 武大新增27个国家级一流本科专业建设点",
        anchor="正文：共82个专业获批国家级一流本科专业建设点",
        tables=[dict(index=0, header=["序号", "单位", "专业名称", "获批年份"],
                     level="国家级", year=dict(col="获批年份", kind="int"),
                     expect={"国家级": 82})],
        note="全校累计表（仅国家级）82 个：2019:31 / 2020:24 / 2021:27",
    ),
    dict(
        school="河北大学", file="school/河北大学.html",
        page_url="https://jwc.hbu.edu.cn/info/1109/3906.htm",
        page_title="河北大学国家级一流本科专业建设点增至24个",
        anchor="正文：国家级一流本科专业建设点增至24个（2019年13个 + 2020年11个）",
        tables=[dict(index=0, header=["序号", "专业名称", "专业代码", "专业类", "负责人",
                                      "所在学院", "年度"],
                     level="国家级", year=dict(col="年度", kind="int"),
                     expect={"国家级": 24})],
        note="仅补 2019/2020 两批国家级 24 个（13+11）；河北大学 2021 年度"
             "国家级 17 + 省级 12 已由河北省教育厅 PDF（省级附件）收录，不重复",
    ),
    dict(
        school="西安交通大学", file="school/西安交通大学.html",
        page_url="https://due.xjtu.edu.cn/info/1264/8655.htm",
        page_title="国家级一流本科专业建设点入选名单（教务处名单页）",
        anchor="教务处「国家级一流本科专业建设点入选名单」：序号 1–61 连续，2019/2020/2021 齐全",
        tables=[dict(index=0, header=["序号", "专业名称", "学院", "获批年份"],
                     level="国家级", year=dict(col="获批年份", kind="int"),
                     expect={"国家级": 61})],
        note="全校累计表（仅国家级）61 个：2019:20 / 2020:20 / 2021:21",
    ),
    dict(
        school="青海大学", file="school/青海大学.html",
        page_url="https://zsw.qhu.edu.cn/xxgk/xkjs/81c11ec8026740539e7a71acd4a74083.htm",
        page_title="青海大学一流本科专业建设项目一览表",
        anchor="本科招生网「一流本科专业建设项目一览表」：国家级 21 行 + 省级 9 行"
               "（校级 21 行不属双万计划，剔除）",
        tables=[dict(index=0, header=["专业类型", "专业", "教学单位"],
                     level=dict(col="专业类型",
                                map={"国家级一流本科专业建设点": "国家级",
                                     "省级一流本科专业建设点": "省级",
                                     "校级一流本科专业建设点": None}),
                     year=0, expect={"国家级": 21, "省级": 9})],
        note="一览表 国家级 21 + 省级 9；校级 21 行剔除；未标注年度",
    ),
]


def norm(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s or "").replace("\u3000", " ").replace("\xa0", " ")).strip()


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def table_grid(tb: Any) -> list[list[str]]:
    """把 HTML 表格展开成矩形网格（处理 rowspan / colspan；单元格文本压空白）。"""
    occ: dict[tuple[int, int], str] = {}
    out: list[list[str]] = []
    for ri, tr in enumerate(tb.find_all("tr")):
        cells = tr.find_all(["td", "th"], recursive=False) or tr.find_all(["td", "th"])
        cur: list[str] = []
        ci = 0
        for c in cells:
            while (ri, ci) in occ:
                cur.append(occ[(ri, ci)])
                ci += 1
            txt = norm(c.get_text(" "))
            rs = int(c.get("rowspan") or 1)
            cs = int(c.get("colspan") or 1)
            for dr in range(rs):
                for dc in range(cs):
                    if dr == 0 and dc == 0:
                        continue
                    occ[(ri + dr, ci + dc)] = txt
            cur.extend([txt] * cs)
            ci += cs
        while (ri, ci) in occ:
            cur.append(occ[(ri, ci)])
            ci += 1
        out.append(cur)
    return out


def _parse_year(raw: str, spec: dict[str, Any], ctx: str) -> int:
    kind = spec.get("kind")
    if kind == "int":
        m = re.fullmatch(r"(\d{4})\s*(?:年度?)?", norm(raw))
        if not m:
            raise SystemExit(f"{ctx} 年度无法解析：{raw!r}")
        return int(m.group(1))
    if kind == "map":
        key = norm(raw)
        if key not in spec["map"]:
            raise SystemExit(f"{ctx} 年度取值未登记：{raw!r}")
        return int(spec["map"][key])
    if kind == "batch":
        raw_n = norm(raw)
        batch, _, suffix = raw_n.partition("/")
        if batch not in spec["map"]:
            raise SystemExit(f"{ctx} 批次未登记：{raw!r}")
        ok = spec.get("suffix_ok", {}).get(batch)
        if ok is not None and suffix.isdigit() and int(suffix) not in ok:
            raise SystemExit(f"{ctx} 批次后缀年份异常：{raw!r}（期望 {sorted(ok)}）")
        return int(spec["map"][batch])
    raise SystemExit(f"{ctx} 未知 year 规则：{spec!r}")


def _resolve_year(spec: dict[str, Any], row: dict[str, str], ctx: str) -> int:
    y = spec.get("year", 0)
    if isinstance(y, int):
        return y
    raw = row.get(y["col"], "")
    if raw == "":
        raise SystemExit(f"{ctx} 年度列为空（专业 {row.get('专业名称') or row.get('专业')}）")
    return _parse_year(raw, y, ctx)


def parse_table(tb: Any, spec: dict[str, Any], ctx: str) -> tuple[list[dict[str, Any]], int]:
    """解析一张表 → (entries, 剔除行数)。表头/序号/锚点任一不符即抛 SystemExit。"""
    grid = table_grid(tb)
    header = spec["header"]
    hi = None
    for i, row in enumerate(grid):
        cells = [c for c in row if c]
        if cells[:len(header)] == header and len(cells) == len(header):
            hi = i
            break
    if hi is None:
        raise SystemExit(f"{ctx} 找不到表头 {header}（实得 {grid[:1]}）")
    col = {name: k for k, name in enumerate(header)}
    ncol = len(header)
    major_col = "专业名称" if "专业名称" in col else "专业"
    two_col = bool(spec.get("two_column"))
    seq_col = col.get("序号")

    logical: list[dict[str, str]] = []
    lefts: list[dict[str, str]] = []
    rights: list[dict[str, str]] = []
    for row in grid[hi + 1:]:
        cells = list(row) + [""] * (ncol - len(row))
        cells = cells[:ncol]
        if not any(cells):
            continue
        if two_col:
            half = ncol // 2
            lefts.append({header[k]: cells[k] for k in range(half)})
            right = {header[k]: cells[k] for k in range(half, ncol)}
            if any(right.values()):
                rights.append(right)
        else:
            logical.append({header[k]: cells[k] for k in range(ncol)})
    if two_col:
        # 两栏并排：左栏序号 1..k，右栏序号 k+1..N，按左栏全部、再右栏全部的顺序校验连续
        logical = lefts + rights

    entries: list[dict[str, Any]] = []
    skipped = 0
    next_seq = 1
    for d in logical:
        if seq_col is not None:
            seq = d.get("序号", "")
            if not seq.isdigit():
                skipped += 1  # 残行 / 合并单元格尾行
                continue
            n = int(seq)
            if n == next_seq:
                next_seq += 1
            elif n == next_seq - 1:
                # 同一条目拆成两行（如上海财大表2「数据科学与大数据技术」列了两个学院），
                # 序号重复允许，随后按 (专业, 级别, 年度) 去重
                pass
            elif n == 1 and spec.get("seq_restart"):
                # 表内按级别分段、序号各自从 1 起（如地大北京：国家级 1..16 后省级 1..4）
                next_seq = 2
            else:
                raise SystemExit(f"{ctx} 序号不连续：{seq} != {next_seq}")
        major = norm(d.get(major_col, ""))
        if not major:
            raise SystemExit(f"{ctx} 空专业名：{d}")
        lv_spec = spec["level"]
        if isinstance(lv_spec, str):
            level = lv_spec
        else:
            raw_lv = d.get(lv_spec["col"], "")
            level = lv_spec["map"].get(raw_lv, "__UNKNOWN__")
            if level is None:
                skipped += 1  # 不属双万计划（如青海大学「校级」）
                continue
            if level == "__UNKNOWN__":
                raise SystemExit(f"{ctx} 级别取值未登记：{raw_lv!r}（专业 {major}）")
        year = _resolve_year(spec, d, ctx)
        if year not in VALID_YEARS:
            raise SystemExit(f"{ctx} 年度越界：{year}（专业 {major}）")
        entries.append(dict(official_school_name=spec["_school"], major_name=major,
                            level=level, batch_year=year))
        for ex in spec.get("extra_levels", []):
            if norm(d.get(ex["col"], "")) == ex["when"]:
                entries.append(dict(official_school_name=spec["_school"], major_name=major,
                                    level=ex["level"], batch_year=year))

    # 去重（同专业同级别同年度只留一条；校名/学院不参与幂等键）
    seen: set[tuple[str, str, int]] = set()
    uniq: list[dict[str, Any]] = []
    for e in entries:
        key = (e["major_name"], e["level"], e["batch_year"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(e)

    exp = spec["expect"]
    got = {lv: sum(1 for e in uniq if e["level"] == lv) for lv in LEVELS}
    for lv, n in exp.items():
        if got.get(lv, 0) != n:
            raise SystemExit(
                f"{ctx} {lv} 条数与校方口径不符：解析 {got.get(lv, 0)} != 锚点 {n}")
    return uniq, skipped


def parse_school(spec: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    path = RAW / spec["file"]
    if not path.exists():
        raise SystemExit(f"缺原始页面：{path}（先跑 --fetch）")
    soup = BeautifulSoup(path.read_text(encoding="utf-8"), "html.parser")
    tbs = [t for t in soup.find_all("table") if len(t.find_all("tr")) >= 3]
    entries: list[dict[str, Any]] = []
    skipped = 0
    for tspec in spec["tables"]:
        idx = tspec["index"]
        if idx >= len(tbs):
            raise SystemExit(f"{spec['school']} 缺第 {idx} 张表（共 {len(tbs)} 张）")
        t2 = dict(tspec, _school=spec["school"])
        ctx = f"{spec['school']}/表{idx}"
        es, sk = parse_table(tbs[idx], t2, ctx)
        entries.extend(es)
        skipped += sk
    # 全校去重（多表之间：同专业同级别同年度只留一条）
    seen: set[tuple[str, str, int]] = set()
    uniq: list[dict[str, Any]] = []
    for e in entries:
        key = (e["major_name"], e["level"], e["batch_year"])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(e)
    meta = dict(skipped_rows=skipped)
    return uniq, meta


def fetch_raw(spec: dict[str, Any]) -> Path:
    import requests
    requests.packages.urllib3.disable_warnings()
    path = RAW / spec["file"]
    path.parent.mkdir(parents=True, exist_ok=True)
    last = ""
    for url in (spec["page_url"], spec["page_url"].replace("https://", "http://")):
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=25, verify=False)
            if r.encoding in (None, "ISO-8859-1"):
                r.encoding = r.apparent_encoding
            if r.status_code != 200 or len(r.text) < 2000:
                last = f"HTTP {r.status_code} len={len(r.text)}"
                continue
            path.write_text(r.text, encoding="utf-8")
            return path
        except Exception as e:  # noqa: BLE001
            last = str(e)[:120]
    raise SystemExit(f"抓取失败：{spec['school']} {spec['page_url']}（{last}）")


def load_school_alias(con: sqlite3.Connection) -> dict[str, str]:
    sys.path.insert(0, str(ROOT / "etl"))
    from dual_high_import import load_alias_map
    return load_alias_map(con)


def load_major_index(con: sqlite3.Connection) -> dict[str, str]:
    idx: dict[str, str] = {}
    for name, mid, cnt in con.execute(
            "SELECT name, major_id, coalesce(program_count, 0) FROM core_major "
            "ORDER BY coalesce(program_count, 0) DESC, major_id ASC"):
        key = norm(name)
        if key and key not in idx:
            idx[key] = mid
    return idx


def build_rows(entries: list[dict[str, Any]], spec: dict[str, Any],
               alias: dict[str, str], major_idx: dict[str, str]) -> list[dict[str, Any]]:
    rows = []
    for e in entries:
        sid = alias.get(norm(e["official_school_name"])) or None
        rows.append(dict(
            e,
            school_id=sid,
            major_id=major_idx.get(norm(e["major_name"])) or None,
            match_status="matched" if sid else "unmatched",
            province=PROVINCE,
            doc_no=DOC_NO,
            source_url=spec["page_url"],
            source_kind=SOURCE_KIND,
        ))
    return rows


def ensure_source_kind(con: sqlite3.Connection) -> bool:
    """旧库升级：ref_first_class_major 补 source_kind 列（幂等；已存在返回 False）。"""
    cols = {r[1] for r in con.execute(f"PRAGMA table_info({TABLE})")}
    if "source_kind" in cols:
        return False
    con.execute(f"ALTER TABLE {TABLE} ADD COLUMN source_kind TEXT NOT NULL "
                "DEFAULT '省级附件'")
    con.commit()
    return True


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--fetch", action="store_true", help="缺失的原始页先抓取")
    ap.add_argument("--schools", default="", help="只跑指定学校（逗号分隔）")
    args = ap.parse_args()

    want = [x.strip() for x in args.schools.split(",") if x.strip()]
    specs = [s for s in SCHOOLS if not want or s["school"] in want]
    if want:
        missing = set(want) - {s["school"] for s in specs}
        if missing:
            raise SystemExit(f"未登记学校：{sorted(missing)}")

    for s in specs:
        if args.fetch and not (RAW / s["file"]).exists():
            p = fetch_raw(s)
            print(f"抓取：{s['school']} → {p.relative_to(ROOT)}")

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        alias = load_school_alias(con)
        major_idx = load_major_index(con)
    finally:
        con.close()

    all_rows: list[dict[str, Any]] = []
    registry: list[dict[str, Any]] = []
    for spec in specs:
        entries, meta = parse_school(spec)
        rows = build_rows(entries, spec, alias, major_idx)
        all_rows.extend(rows)
        path = RAW / spec["file"]
        sch_id = alias.get(spec["school"])
        unmatched_majors = sorted({r["major_name"] for r in rows if not r["major_id"]})
        year_dist: dict[str, int] = {}
        for r in rows:
            k = f"{r['batch_year']}/{r['level']}"
            year_dist[k] = year_dist.get(k, 0) + 1
        registry.append({
            "school": spec["school"], "school_id": sch_id,
            "page_url": spec["page_url"], "page_title": spec["page_title"],
            "local_file": str(path.relative_to(ROOT)).replace("\\", "/"),
            "sha256": sha256(path),
            "counts": {lv: sum(1 for r in rows if r["level"] == lv) for lv in LEVELS},
            "total": len(rows),
            "year_dist": dict(sorted(year_dist.items())),
            "skipped_rows": meta["skipped_rows"],
            "majors_matched_rows": sum(1 for r in rows if r["major_id"]),
            "unmatched_majors": unmatched_majors,
            "anchor": spec["anchor"], "note": spec["note"],
        })
        print(f"{spec['school']:<12} 共 {len(rows):>3} 条 "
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
        added = ensure_source_kind(con)
        if added:
            print("旧库升级：ref_first_class_major 已补 source_kind 列（默认 '省级附件'）")
        con.execute("BEGIN IMMEDIATE")
        before = con.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        names = [s["school"] for s in specs]
        if want:
            con.executemany(
                f"DELETE FROM {TABLE} WHERE source_kind=? AND official_school_name=?",
                [(SOURCE_KIND, n) for n in names])
        else:
            con.execute(f"DELETE FROM {TABLE} WHERE source_kind=?", (SOURCE_KIND,))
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
        scope = "指定学校" if want else "整类"
        print(f"落库：原 {before} 行 → 现 {n} 行（本次按 source_kind='{SOURCE_KIND}'、{scope}替换）")
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()

    REGISTRY.parent.mkdir(parents=True, exist_ok=True)
    if want and REGISTRY.exists():
        old = json.loads(REGISTRY.read_text(encoding="utf-8"))
        merged = {x["school"]: x for x in old.get("schools", [])}
        merged.update({x["school"]: x for x in registry})
        registry = [merged[k] for k in sorted(merged)]
    payload = {
        "captured_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "authority": "A（校方官网自公布；名单为教育部直发本校后由校方公开）",
        "semantics": "官方建设点身份，非排名、无分数；不得折算进位次预测或冲稳保分档",
        "scope": "部属/部省合建高校（P1：校方公布全校累计名单的 HTML 表格）",
        "source_kind": SOURCE_KIND,
        "schools": registry,
    }
    REGISTRY.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"来源登记：{REGISTRY.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
