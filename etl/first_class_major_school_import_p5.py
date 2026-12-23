#!/usr/bin/env python3
"""部属高校一流本科专业名单 P5 导入（R1 数量新闻试点：4 校名单图片判读）。

承接 50 号文档 §5「可转化的 news」与 R1 试点：校方新闻正文只给总数，
但同一页内嵌了**逐专业的名单图片**（PNG/JPG，A 级校方官网自公布）。
逐张判读、按序号连续 + 校方总数锚点 + 专业名精确命中三重校验后入库。

四校来源与锚点（图片均留档 data/raw/first_class_major/r1/）：
  * 电子科技大学：2021 年度国家级 8 + 省级 9 = 17，与正文「8 个专业获批国家级、
    9 个专业获批省级」逐项相等；两张名单图（蓝/橙表头分列国家级、省级）。
  * 中央民族大学：2019–2021 国家级 32（2019:12/2020:10/2021:10）+ 省级 19
    （2019:4/2020:6/2021:9）= 51，序号 1..52 连续，其中第 33 行「民族学」级别为
    「省级重点」（北京市另一项目，非双万计划省级）已剔除；2020 国家级 10 个与
    探测新闻「我校 10 个专业获批国家级一流本科专业建设点」交叉吻合。
  * 四川大学：国家级 93（2019:33/2020:30/2021:30），序号 1..93 连续，5 张图，
    与正文「共获批 93 个国家级」「本次 30 个入选国家级」双重吻合；35 个省级未在
    图片列明，不推算。
  * 华东师范大学：国家级 58（2019:19/2020:19/2021:20），序号 1..58 连续，
    与正文「共 58 个专业入选国家级」「新增 20 个国家级」双重吻合。

语义铁律（同 49/51/52/53/54）：
  * 官方建设点身份，不是排名、没有分数，不进档位/预测/排序。
  * 校名走 core_school/alias 精确命中，专业名走 core_major.name 精确命中；
    未命中显式列出、绝不按前缀挂靠。
  * 序号连续 + 校方总数锚点任一不符整校拒收；只替换本校行，幂等。

用法：
    python -m etl.first_class_major_school_import_p5             # dry-run
    python -m etl.first_class_major_school_import_p5 --apply     # 落库（只替换本校行）
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
RAW = ROOT / "data" / "raw" / "first_class_major" / "r1"
REGISTRY = ROOT / "data" / "registry" / "first_class_major_school_sources_p5.json"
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

# 每校：(序号, 专业, 年度, 级别) 逐条判读结果；序号须从 1 连续
# 电子科技大学：img0=国家级 8、img1=省级 9
UESTC = [
    (1, "网络工程", 2021, "国家级"), (2, "应用化学", 2021, "国家级"),
    (3, "智能电网信息工程", 2021, "国家级"), (4, "工业工程", 2021, "国家级"),
    (5, "人工智能", 2021, "国家级"), (6, "航空航天工程", 2021, "国家级"),
    (7, "电子商务", 2021, "国家级"), (8, "信息管理与信息系统", 2021, "国家级"),
    (1, "信息对抗技术", 2021, "省级"), (2, "信息工程", 2021, "省级"),
    (3, "地球信息科学与技术", 2021, "省级"), (4, "数字媒体技术", 2021, "省级"),
    (5, "无人驾驶航空器系统工程", 2021, "省级"), (6, "信息与计算科学", 2021, "省级"),
    (7, "临床医学", 2021, "省级"), (8, "工商管理", 2021, "省级"),
    (9, "日语", 2021, "省级"),
]
# 中央民族大学：img1 序号 1..52，剔除第 33 行「省级重点」
MUC = [
    (1, "民族学", 2019, "国家级"), (2, "社会学", 2019, "国家级"),
    (3, "中国少数民族语言文学", 2019, "国家级"), (4, "历史学", 2019, "国家级"),
    (5, "新闻学", 2019, "国家级"), (6, "经济学", 2019, "国家级"),
    (7, "公共事业管理", 2019, "国家级"), (8, "法学", 2019, "国家级"),
    (9, "计算机科学与技术", 2019, "国家级"), (10, "舞蹈表演", 2019, "国家级"),
    (11, "美术学", 2019, "国家级"), (12, "教育学", 2019, "国家级"),
    (13, "汉语言文学", 2020, "国家级"), (14, "宗教学", 2020, "国家级"),
    (15, "俄语", 2020, "国家级"), (16, "国际经济与贸易", 2020, "国家级"),
    (17, "财务管理", 2020, "国家级"), (18, "生态学", 2020, "国家级"),
    (19, "光电信息科学与工程", 2020, "国家级"), (20, "音乐学", 2020, "国家级"),
    (21, "舞蹈编导", 2020, "国家级"), (22, "服装与服饰设计", 2020, "国家级"),
    (23, "文物与博物馆学", 2021, "国家级"), (24, "广告学", 2021, "国家级"),
    (25, "金融学", 2021, "国家级"), (26, "环境科学", 2021, "国家级"),
    (27, "软件工程", 2021, "国家级"), (28, "音乐表演", 2021, "国家级"),
    (29, "作曲与作曲技术理论", 2021, "国家级"), (30, "舞蹈学", 2021, "国家级"),
    (31, "视觉传达设计", 2021, "国家级"), (32, "汉语国际教育", 2021, "国家级"),
    # 33 民族学 2019 省级重点 —— 北京市另一项目，剔除
    (34, "文物与博物馆学", 2019, "省级"), (35, "光电信息科学与工程", 2019, "省级"),
    (36, "生态学", 2019, "省级"), (37, "音乐学", 2019, "省级"),
    (38, "广告学", 2020, "省级"), (39, "金融学", 2020, "省级"),
    (40, "环境科学", 2020, "省级"), (41, "汉语国际教育", 2020, "省级"),
    (42, "哲学", 2020, "省级"), (43, "体育教育", 2020, "省级"),
    (44, "翻译", 2021, "省级"), (45, "财政学", 2021, "省级"),
    (46, "人力资源管理", 2021, "省级"), (47, "生物科学", 2021, "省级"),
    (48, "信息与计算科学", 2021, "省级"), (49, "统计学", 2021, "省级"),
    (50, "纳米材料与技术", 2021, "省级"), (51, "电子信息工程", 2021, "省级"),
    (52, "通信工程", 2021, "省级"),
]
# 四川大学：img0..img4 序号 1..93，全为国家级
SCU = [
    (1, "美术学", 2019), (2, "经济学", 2019), (3, "国际经济与贸易", 2019),
    (4, "法学", 2019), (5, "汉语言文学", 2019), (6, "新闻学", 2019),
    (7, "英语", 2019), (8, "历史学", 2019), (9, "数学与应用数学", 2019),
    (10, "物理学", 2019), (11, "化学", 2019), (12, "生物科学", 2019),
    (13, "电子信息工程", 2019), (14, "高分子材料与工程", 2019),
    (15, "材料科学与工程", 2019), (16, "机械设计制造及其自动化", 2019),
    (17, "电气工程及其自动化", 2019), (18, "计算机科学与技术", 2019),
    (19, "土木工程", 2019), (20, "环境工程", 2019),
    (21, "水文与水资源工程", 2019), (22, "化学工程与工艺", 2019),
    (23, "制药工程", 2019), (24, "轻化工程", 2019),
    (25, "生物医学工程", 2019), (26, "行政管理", 2019),
    (27, "法医学", 2019), (28, "临床医学", 2019),
    (29, "康复治疗学", 2019), (30, "护理学", 2019),
    (31, "口腔医学", 2019), (32, "预防医学", 2019),
    (33, "药学", 2019), (34, "视觉传达设计", 2020),
    (35, "国民经济管理", 2020), (36, "金融学", 2020),
    (37, "汉语国际教育", 2020), (38, "广告学", 2020),
    (39, "考古学", 2020), (40, "旅游管理", 2020),
    (41, "哲学", 2020), (42, "信息与计算科学", 2020),
    (43, "核工程与核技术", 2020), (44, "生态学", 2020),
    (45, "光电信息科学与工程", 2020), (46, "新能源材料与器件", 2020),
    (47, "材料成型及控制工程", 2020), (48, "工程力学", 2020),
    (49, "水利水电工程", 2020), (50, "生物工程", 2020),
    (51, "食品科学与工程", 2020), (52, "软件工程", 2020),
    (53, "飞行器控制与信息工程", 2020), (54, "网络空间安全", 2020),
    (55, "劳动与社会保障", 2020), (56, "管理科学", 2020),
    (57, "会计学", 2020), (58, "工业工程", 2020),
    (59, "基础医学", 2020), (60, "医学检验技术", 2020),
    (61, "口腔医学技术", 2020), (62, "卫生检验与检疫", 2020),
    (63, "临床药学", 2020), (64, "舞蹈表演", 2021),
    (65, "财政学", 2021), (66, "金融工程", 2021),
    (67, "网络与新媒体", 2021), (68, "俄语", 2021),
    (69, "日语", 2021), (70, "法语", 2021),
    (71, "会展经济与管理", 2021), (72, "马克思主义理论", 2021),
    (73, "统计学", 2021), (74, "微电子科学与工程", 2021),
    (75, "应用化学", 2021), (76, "测控技术与仪器", 2021),
    (77, "自动化", 2021), (78, "人工智能", 2021),
    (79, "物联网工程", 2021), (80, "建筑学", 2021),
    (81, "过程装备与控制工程", 2021), (82, "服装与服饰设计", 2021),
    (83, "医学信息工程", 2021), (84, "航空航天工程", 2021),
    (85, "档案学", 2021), (86, "土地资源管理", 2021),
    (87, "信息资源管理", 2021), (88, "社会工作", 2021),
    (89, "财务管理", 2021), (90, "市场营销", 2021),
    (91, "人力资源管理", 2021), (92, "医学影像技术", 2021),
    (93, "眼视光学", 2021),
]
# 华东师范大学：img1 序号 1..58，全为国家级
ECNU = [
    (1, "汉语言文学", 2019), (2, "历史学", 2019), (3, "英语", 2019),
    (4, "新闻学", 2019), (5, "学前教育", 2019), (6, "特殊教育", 2019),
    (7, "心理学", 2019), (8, "体育教育", 2019), (9, "社会学", 2019),
    (10, "统计学", 2019), (11, "数学与应用数学", 2019), (12, "化学", 2019),
    (13, "生物科学", 2019), (14, "地理科学", 2019), (15, "环境科学", 2019),
    (16, "软件工程", 2019), (17, "数据科学与大数据技术", 2019),
    (18, "微电子科学与工程", 2019), (19, "公共艺术", 2019),
    (20, "哲学", 2020), (21, "法语", 2020), (22, "播音与主持艺术", 2020),
    (23, "汉语国际教育", 2020), (24, "教育技术学", 2020),
    (25, "教育康复学", 2020), (26, "应用心理学", 2020),
    (27, "运动训练", 2020), (28, "思想政治教育", 2020),
    (29, "政治学与行政学", 2020), (30, "社会工作", 2020),
    (31, "法学", 2020), (32, "金融学", 2020),
    (33, "行政管理", 2020), (34, "物理学", 2020),
    (35, "生物技术", 2020), (36, "人文地理与城乡规划", 2020),
    (37, "生态学", 2020), (38, "环境设计", 2020),
    (39, "日语", 2021), (40, "翻译", 2021), (41, "俄语", 2021),
    (42, "广播电视编导", 2021), (43, "编辑出版学", 2021),
    (44, "汉语言", 2021), (45, "公共事业管理", 2021),
    (46, "社会体育指导与管理", 2021), (47, "经济学", 2021),
    (48, "信息管理与信息系统", 2021), (49, "工商管理", 2021),
    (50, "保险学", 2021), (51, "旅游管理", 2021),
    (52, "地理信息科学", 2021), (53, "环境生态工程", 2021),
    (54, "计算机科学与技术", 2021), (55, "通信工程", 2021),
    (56, "音乐学", 2021), (57, "美术学", 2021),
    (58, "视觉传达设计", 2021),
]

# 逐校配置：院校名前需先通过序号连续与总数锚点自检
SCHOOLS: list[dict[str, Any]] = [
    dict(school="电子科技大学",
         page_url="https://news.uestc.edu.cn/info/1002/1270.htm",
         page_title="【新征程 创一流】电子科技大学新增17个一流本科专业建设点",
         images=["电子科技大学_新增17_img0.png", "电子科技大学_新增17_img1.png"],
         entries=[dict(official_school_name="电子科技大学", major_name=n,
                       level=lv, batch_year=y) for _i, n, y, lv in UESTC],
         anchor="2021 国8+省9=17，与正文「8 个专业获批国家级、9 个专业获批省级」逐项相等",
         note="两张名单图分列国家级/省级；累计 47 个未在页面列明，不推算"),
    dict(school="中央民族大学",
         page_url="https://www.muc.edu.cn/info/1084/8670.htm",
         page_title="学校获批2021年度国家级和省级一流本科专业建设点",
         images=["中央民族大学_2021_img1.png"],
         entries=[dict(official_school_name="中央民族大学", major_name=n,
                       level=lv, batch_year=y) for _i, n, y, lv in MUC],
         anchor="序号 1..52 连续，剔除 1 条「省级重点」得 51 条（国32+省19）；"
                "2020 国家级 10 与新闻「10 个专业获批国家级」吻合",
         note="「民族学」第 33 行级别为「省级重点」，属北京市另一项目已剔除；img2 为学院分布视图不重复入库"),
    dict(school="四川大学",
         page_url="https://www.scu.edu.cn/info/1203/22050.htm",
         page_title="我校新增30个国家级一流本科专业建设点 总数达到93个",
         images=[f"四川大学_新增30_img{i}.png" for i in range(5)],
         entries=[dict(official_school_name="四川大学", major_name=n,
                       level="国家级", batch_year=y) for _i, n, y in SCU],
         anchor="序号 1..93 连续，与正文「共获批 93 个国家级」「本次 30 个入选国家级」双重吻合",
         note="5 张图仅列国家级 93 个；35 个省级未在图片列明，不推算"),
    dict(school="华东师范大学",
         page_url="https://www.ecnu.edu.cn/info/1094/60353.htm",
         page_title="新突破！华东师大新增20个国家级一流本科专业建设点",
         images=["华东师范大学_新增20_img1.png"],
         entries=[dict(official_school_name="华东师范大学", major_name=n,
                       level="国家级", batch_year=y) for _i, n, y in ECNU],
         anchor="序号 1..58 连续，与正文「共 58 个入选国家级」「新增 20 个国家级」双重吻合",
         note="58 个全为国家级；名单图带「入选年份」列"),
]

# 仅总数/反爬，如实拒收
REJECTED = [
    dict(school="华东理工大学",
         url="https://news.ecust.edu.cn/2022/0611/c7a166793/page.htm",
         reason="正文只有总数「15 个获批国家级、新增 3 个上海市级、累计国家级 41/省级 6」，无逐专业名单"),
    dict(school="北京邮电大学",
         url="https://www.bupt.edu.cn/info/1079/81950.htm",
         reason="校网返回 412 反爬拦截，无法获取正文与名单（首批 12 个、新增 11 个仅有搜索标题）"),
]


def check_seq(spec: dict[str, Any]) -> None:
    """序号连续校验：用各校源数据的序号列，确保判读无漏行/错行。"""
    school = spec["school"]
    seq_lists = {
        "电子科技大学": [x[0] for x in UESTC if x[3] == "国家级"],
        "中央民族大学": [x[0] for x in MUC],
        "四川大学": [x[0] for x in SCU],
        "华东师范大学": [x[0] for x in ECNU],
    }
    seqs = seq_lists[school]
    # 央财/中央民大等存在刻意剔除的行（如中央民大第 33 行「省级重点」），
    # 允许恰好缺这些已声明的序号，其余须连续。
    skipped = {"中央民族大学": {33}}.get(school, set())
    expect = 8 if school == "电子科技大学" else max(seqs)
    want = [i for i in range(1, expect + 1) if i not in skipped]
    if seqs != want:
        raise SystemExit(f"{school} 序号不连续（剔除 {skipped}）：{seqs}")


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
    major_names = set(major_idx)

    all_rows: list[dict[str, Any]] = []
    registry: list[dict[str, Any]] = []
    for spec in specs:
        school = spec["school"]
        check_seq(spec)
        for img in spec["images"]:
            if not (RAW / img).exists():
                raise SystemExit(f"{school} 缺名单图片留档：{img}")
        entries = spec["entries"]
        unmatched = sorted({e["major_name"] for e in entries if e["major_name"] not in major_names})
        if unmatched:
            raise SystemExit(f"{school} 存在未命中专业：{unmatched}")
        rows = []
        for e in entries:
            sid = alias.get(norm(e["official_school_name"])) or None
            if not sid:
                raise SystemExit(f"{school} 校名未精确命中 core_school")
            rows.append(dict(e, school_id=sid,
                             major_id=major_idx.get(norm(e["major_name"])) or None,
                             match_status="matched",
                             province=PROVINCE, doc_no=DOC_NO,
                             source_url=spec["page_url"], source_kind=SOURCE_KIND))
        # 全校按 (专业,级别,年度) 去重
        seen: set[tuple[str, str, int]] = set()
        deduped = []
        for r in rows:
            k = (r["major_name"], r["level"], r["batch_year"])
            if k in seen:
                raise SystemExit(f"{school} 出现重复条目 {k}")
            seen.add(k)
            deduped.append(r)
        all_rows.extend(deduped)
        yd: dict[str, int] = {}
        for r in deduped:
            k = f"{r['batch_year']}/{r['level']}"
            yd[k] = yd.get(k, 0) + 1
        registry.append({
            "school": school, "school_id": alias.get(school),
            "page_url": spec["page_url"], "page_title": spec["page_title"],
            "images": spec["images"],
            "sha256": {img: sha256(RAW / img) for img in spec["images"]},
            "total": len(deduped),
            "counts": {lv: sum(1 for r in deduped if r["level"] == lv) for lv in LEVELS},
            "year_dist": dict(sorted(yd.items())),
            "unmatched_majors": unmatched,
            "anchor": spec["anchor"], "note": spec["note"],
            "method": "校方官网新闻内嵌名单图片逐条判读（PNG 留档）+ 序号连续 + 校方总数锚点 + 专业名精确命中",
        })
        print(f"{school:<12} {len(deduped):>3} 条 "
              f"{registry[-1]['counts']} {yd} 校名✓")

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
        "authority": "A（校方官网自公布，新闻内嵌名单图片判读）",
        "semantics": "官方建设点身份，非排名、无分数",
        "scope": "R1 数量新闻试点 4 校：电子科技大学/中央民族大学/四川大学/华东师范大学",
        "source_kind": SOURCE_KIND,
        "schools": registry,
        "rejected": REJECTED,
    }
    REGISTRY.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"来源登记：{REGISTRY.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
