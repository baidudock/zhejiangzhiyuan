#!/usr/bin/env python3
"""部属高校一流本科专业名单 P2 导入（校方单年表 + 正文枚举，25 所）。

承接 50 号可得性评估与 51 号 P1 落地：P2 处理 8 所单年表格、3 所学院级表格、
14 所正文枚举高校。与 P1 写入同一张表（source_kind='高校自公布'），
但**只替换本校行**，不碰 P1 的 18 所与省级附件行。

语义铁律（同 P1 / 49）：
  * 官方建设点身份，不是排名、没有分数；不进档位/预测/排序。
  * 条数锚点：表格用校方公开总数或序号连续；正文枚举用校方公开的「N 个专业」
    数量，且抽取到的专业名数必须**逐项相等**，否则整校拒收。
  * 正文枚举按 core_major.name 做**最长优先、不重叠**扫描，避免「化学」命中
    「应用化学」这类子串重复；抽到的专业名仍走精确命中索引。
  * 年度以校方页面明确写的年度为准；页面没写年度（如央美/地大武汉学院表部分行）
    不推算，写 0。缺的批次留空。

用法：
    python -m etl.first_class_major_school_import_p2             # dry-run
    python -m etl.first_class_major_school_import_p2 --apply     # 落库（只替换本校行）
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
REGISTRY = ROOT / "data" / "registry" / "first_class_major_school_sources_p2.json"
TABLE = "ref_first_class_major"
LEVELS = ("国家级", "省级")
VALID_YEARS = {0, 2019, 2020, 2021}
SOURCE_KIND = "高校自公布"
PROVINCE = "部属高校"
DOC_NO = "校级公布"

sys.path.insert(0, str(ROOT / "etl"))
from first_class_major_school_import import (  # noqa: E402
    ensure_source_kind, load_major_index, load_school_alias, norm, parse_table,
    sha256, table_grid,
)

# 每校一个配置文件（P2 抓取的原始页，gitignored）。claims 为逐条可核验的名单：
#   kind='table'：复用 P1 的 parse_table（表头/序号/级别/年度/锚点）
#   kind='text' ：start/end 正则圈定正文枚举段，最长优先匹配 core_major 专业名
SCHOOLS: list[dict[str, Any]] = [
    dict(school="中国石油大学(华东)", file="p2/中国石油大学(华东)_0.html",
         page_url="https://news.upc.edu.cn/info/1823/103696.htm",
         page_title="学校新增11个国家级一流本科专业建设点",
         anchor="正文：2020年度新增11个国家级；表内序号 1..11 连续",
         note="仅 2020 年度新增 11 个国家级；正文给出累计 22/13，未列累计名单",
         claims=[dict(kind="table", index=0, header=["序号", "专业名称", "所在学院"],
                      level="国家级", year=2020, expect={"国家级": 11})]),
    dict(school="中国矿业大学", file="p2/中国矿业大学_0.html",
         page_url="https://jwb.cumt.edu.cn/info/1041/5171.htm",
         page_title="我校新增10个国家级一流本科专业建设点",
         anchor="正文：10 个国家级 + 6 个省级；附1/附2 两表",
         note="2020 年度新增；累计 24/7 未在页面列明",
         claims=[dict(kind="table", index=0, header=["序号", "专业名称", "学院"],
                      level="国家级", year=2020, expect={"国家级": 10}),
                 dict(kind="table", index=1, header=["序号", "专业名称", "学院"],
                      level="省级", year=2020, expect={"省级": 6})]),
    dict(school="云南大学", file="p2/云南大学_0.html",
         page_url="https://office.ynu.edu.cn/info/1001/1018.htm",
         page_title="云南大学十七个专业入选首批国家级一流本科专业建设点项目",
         anchor="标题：17 个首批国家级；表2 序号 1..13 连续（省级）",
         note="2019 年度首批：国家级 17 + 省级 13；2020/2021 未在此页",
         claims=[dict(kind="table", index=0,
                      header=["序号", "学院 名称", "专业名称"], level="国家级",
                      year=2019, expect={"国家级": 17}),
                 dict(kind="table", index=1,
                      header=["序号", "学院 名称", "专业名称"], level="省级",
                      year=2019, expect={"省级": 13})]),
    dict(school="北京师范大学", file="p2/北京师范大学_0.html",
         page_url="https://news.bnu.edu.cn/zx/ttgz/128288.htm",
         page_title="北师大新增10个国家级一流本科专业建设点 累计入选46个",
         anchor="正文：2021 年 16 个推荐全部入选；表内国家级 10 + 省级 6",
         note="仅 2021 年度的 16 条；2019/2020 两页未列专业名（见 50 号文档），不推算",
         claims=[dict(kind="table", index=0,
                      header=["序号", "专业名称", "入选级别"],
                      level=dict(col="入选级别", map={"国家级": "国家级", "省级": "省级"}),
                      year=2021, expect={"国家级": 10, "省级": 6})]),
    dict(school="北京语言大学", file="p2/北京语言大学_0.html",
         page_url="http://news.blcu.edu.cn/info/1011/20432.htm",
         page_title="北语5个专业获批国家级一流本科专业建设点、4个专业获批省级",
         anchor="正文：5 个国家级 + 4 个省级；表1/表2 各 5/4 行",
         note="2020 年度新增；另有 2019 年度 5 国 + 1 省在另一页正文枚举",
         claims=[dict(kind="table", index=0, header=["序号", "专业名称"],
                      level="国家级", year=2020, expect={"国家级": 5}),
                 dict(kind="table", index=1, header=["序号", "专业名称"],
                      level="省级", year=2020, expect={"省级": 4}),
                 dict(kind="text",
                      start=r"建设点名单。北京语言大学", end=r"等5个专业获批国家级",
                      level="国家级", year=2019, expect=5,
                      source_file="p2/北京语言大学_1.html",
                      page_url2="http://news.blcu.edu.cn/info/1011/18695.htm"),
                 dict(kind="text",
                      start=r"阿拉伯语等5个专业获批国家级一流本科专业建设点、", end=r"获批省级一流本科专业建设点",
                      level="省级", year=2019, expect=1,
                      source_file="p2/北京语言大学_1.html",
                      page_url2="http://news.blcu.edu.cn/info/1011/18695.htm")]),
    dict(school="北方民族大学", file="p2/北方民族大学_0.html",
         page_url="https://www.nmu.edu.cn/info/1103/25497.htm",
         page_title="喜报！我校新增9个国家级一流本科专业建设点",
         anchor="正文：2021 年度新增 9 个国家级；表内序号 1..9",
         note="仅 2021 年度新增；累计 13 个未在页面列明",
         claims=[dict(kind="table", index=0,
                      header=["序号", "专业名称", "所属学院"], level="国家级",
                      year=2021, expect={"国家级": 9})]),
    dict(school="宁夏大学", file="p2/宁夏大学_0.html",
         page_url="https://jyxy.nxu.edu.cn/info/1058/3986.htm",
         page_title="宁夏大学获批8个国家级和6个省级一流本科专业建设点",
         anchor="正文：8 个国家级 + 6 个省级；表内建设级别列",
         note="2020 年度新增；2019 年度首批 17 个在另一页但无专业名，不推算",
         claims=[dict(kind="table", index=0,
                      header=["序号", "学院", "专业", "建设级别"],
                      level=dict(col="建设级别", map={"国家级": "国家级", "省级": "省级"}),
                      year=2020, expect={"国家级": 8, "省级": 6})]),
    dict(school="浙江大学", file="p2/浙江大学_0.html",
         page_url="https://www.zju.edu.cn/2020/0113/c41533a1950694/pagem.htm",
         page_title="我校36个专业入选首批国家级一流本科专业建设点",
         anchor="正文：首批 36 个专业全部入选；表内序号 1..36",
         note="2019 年度首批（国家级）36 个",
         claims=[dict(kind="table", index=0,
                      header=["序号", "专业名称", "所在院系"], level="国家级",
                      year=2019, expect={"国家级": 36})]),
    dict(school="中国地质大学(武汉)", file="p2/中国地质大学(武汉)_0.html",
         page_url="https://xgxy.cug.edu.cn/info/1012/2216.htm",
         page_title="我院地理信息科学专业入选国家级一流本科专业建设点名单（附全校名单）",
         anchor="学院页所附全校名单：序号 1..35 连续，建设点级别/入选时间列齐全",
         note="全校名单 35 条（国家级 24：2019:16/2020:8；省级 11：2019:1/2020:10）；"
              "本科生院另页 2021 年度新增 23 个，因存在跨年重复风险未合并，留待 P3",
         claims=[dict(kind="table", index=0,
                      header=["序号", "专业名称", "建设点级别", "入选时间"],
                      level=dict(col="建设点级别", map={"国家级": "国家级", "省级": "省级"}),
                      year=dict(col="入选时间", kind="int"),
                      expect={"国家级": 24, "省级": 11})]),
    dict(school="武汉理工大学", file="p2/武汉理工大学_0.html",
         page_url="http://news.whut.edu.cn/zhxw/202103/t20210301_831035.shtml",
         page_title="我校19个专业入选第二批国家级一流本科专业建设点",
         anchor="正文：19 个国家级 + 4 个省级入选；另管理学院页 6 条含年度/级别",
         note="2020 年度校级新闻 19/4；管理学院 6 条为学院级（2019–2021），"
              "两页可能被重复计入（如会计学），按同校去重后入库",
         claims=[dict(kind="text",
                      start=r"建设点名单。我校",
                      end=r"等19个专业入选国家级", level="国家级", year=2020, expect=19),
                 dict(kind="text",
                      start=r"等19个专业入选国家级一流本科专业建设点，",
                      end=r"等4个专业入选省级", level="省级", year=2020, expect=4),
                 dict(kind="table", index=0,
                      header=["序号", "专业名称", "获批等级", "获批年度"],
                      level=dict(col="获批等级", map={"国家级": "国家级", "省级": "省级"}),
                      year=dict(col="获批年度", kind="int"),
                      expect={"国家级": 4, "省级": 2},
                      source_file="p2/武汉理工大学_1.html",
                      page_url2="http://som.whut.edu.cn/xyxw/202206/t20220614_1291293.shtml")]),
    dict(school="西北农林科技大学", file="p2/西北农林科技大学_1.html",
         page_url="https://sjxy.nwafu.edu.cn/xyxwB/bbfaa50cfced4f74a44e89dddfe449b3.htm",
         page_title="水建学院一流本科专业建设点入选专业（2019–2021）",
         anchor="正文：学院 5 个专业入选，其中国家级 4；表内 5 行含级别/年度",
         note="仅水利与建筑工程学院 5 条（国家级 4 / 省级 1）；全校名单未公开，不推算",
         claims=[dict(kind="table", index=0,
                      header=["序号", "专业", "级别", "入选年度"],
                      level=dict(col="级别", map={"国家级": "国家级", "省级": "省级"}),
                      year=dict(col="入选年度", kind="int"),
                      expect={"国家级": 4, "省级": 1})]),

    # ---- 正文枚举型（14 所）----
    dict(school="中国石油大学(北京)", file="p2/中国石油大学(北京)_0.html",
         page_url="https://www.cup.edu.cn/news/sx/fba892bb9da540d4b09335373940e555.htm",
         page_title="中石大6个专业获批2020年度国家级一流本科专业建设点",
         anchor="正文：能源与动力工程等6个国家级，自动化等3个省级",
         note="2020 年度新增；累计 17/5 未在页面列明",
         claims=[dict(kind="text", start=r"中国石油大学（北京）",
                      end=r"6个专业获批国家级", level="国家级", year=2020, expect=6),
                 dict(kind="text", start=r"获批国家级一流本科专业建设点，",
                      end=r"3个专业获批省级", level="省级", year=2020, expect=3)]),
    dict(school="厦门大学", file="p2/厦门大学_0.html",
         page_url="https://news.xmu.edu.cn/info/1025/56158.htm",
         page_title="第三批国家级一流本科专业建设点名单公布 厦大20个专业入选",
         anchor="正文：新增20个国家级、6个省级，均给出「分别是」清单",
         note="2021 年度第三批；累计 64/34 未在页面列明",
         claims=[dict(kind="text", start=r"厦大新增的20个国家级一流专业分别是:",
                      end=r"。", level="国家级", year=2021, expect=20),
                 dict(kind="text", start=r"6个本科专业入选省级一流，分别是",
                      end=r"。", level="省级", year=2021, expect=6)]),
    dict(school="哈尔滨工业大学", file="p2/哈尔滨工业大学_0.html",
         page_url="http://hitef.hit.edu.cn/2023/0303/c15690a291869/page.htm",
         page_title="我校新增42个一流本科专业建设点",
         anchor="正文：此次获批22个国家级、20个省级，均给出「分别是」清单",
         note="2021 年度（页面 2023 年发布）；累计 48/28 未在页面列明",
         claims=[dict(kind="text", start=r"此次获批的22个国家级一流本科专业建设点分别是：",
                      end=r"。", level="国家级", year=2021, expect=22),
                 dict(kind="text", start=r"此次获批的20个省级一流本科专业建设点分别是：",
                      end=r"。", level="省级", year=2021, expect=20)]),
    dict(school="河海大学", file="p2/河海大学_0.html",
         page_url="https://www.hhu.edu.cn/2022/0611/c166a238065/page.htm",
         page_title="河海大学13个专业入选第三批国家级一流本科专业建设点",
         anchor="正文：本轮 13 个国家级 + 7 个省级，均给出「分别是」清单",
         note="2021 年度第三批",
         claims=[dict(kind="text", start=r"入选本轮国家级一流本科专业建设点的13个专业分别是：",
                      end=r"。", level="国家级", year=2021, expect=13),
                 dict(kind="text", start=r"同批公布入选的7个省级一流本科专业建设点分别是：",
                      end=r"。", level="省级", year=2021, expect=7)]),
    dict(school="贵州大学", file="p2/贵州大学_0.html",
         page_url="http://dj.gzu.edu.cn/2020/0421/c10367a133921/page.htm",
         page_title="我校17个专业入选2019年度国家级一流本科专业建设点名单",
         anchor="正文：法学等17个专业入选（含「等17个专业」口径）",
         note="2019 年度首批（国家级）17 个",
         claims=[dict(kind="text", start=r"我校此次获评国家级一流专业建设点的专业包括：",
                      end=r"等\s*17个专业", level="国家级", year=2019, expect=17)]),
    dict(school="郑州大学", file="p2/郑州大学_0.html",
         page_url="http://www.zzu.edu.cn/info/1217/79302.htm",
         page_title="郑州大学新增22个国家级一流本科专业建设点",
         anchor="正文：此次获批22个国家一流本科专业，给出「分别为」清单",
         note="2021 年度第三批 22 个国家级；另批 12 个省级未列专业名，不推算",
         claims=[dict(kind="text", start=r"此次学校获批的22个国家一流本科专业分别为：",
                      end=r"。", level="国家级", year=2021, expect=22)]),
    dict(school="西南财经大学", file="p2/西南财经大学_2.html",
         page_url="https://news.swufe.edu.cn/info/1003/62211.htm",
         page_title="我校新增8个专业入选国家级一流本科专业建设点",
         anchor="正文：经济统计学等8个国家级，计算机科学与技术等2个省级",
         note="2020 年度新增；累计 16/6 未在页面列明",
         claims=[dict(kind="text", start=r"7号\)，我校",
                      end=r"8个专业入选2020年度国家级", level="国家级", year=2020, expect=8),
                 dict(kind="text", start=r"入选率达88.9%。另有",
                      end=r"2020年度省级", level="省级", year=2020, expect=2)]),
    dict(school="北京林业大学", file="p2/北京林业大学_0.html",
         page_url="http://news.bjfu.edu.cn/lsyw/363612.html",
         page_title="我校10个专业获批第二批“双万计划”一流本科专业建设点",
         anchor="正文：2019 年度 12 国 + 4 省；2020 年度 6 国 + 4 省，四组均列专业名",
         note="2019/2020 两批四组；累计 18/8 与正文一致",
         claims=[dict(kind="text", start=r"我校2019年度有",
                      end=r"等12个专业入选国家级", level="国家级", year=2019, expect=12),
                 dict(kind="text", start=r"2020年度，",
                      end=r"6个专业入选国家级", level="国家级", year=2020, expect=6),
                 dict(kind="text", start=r"建设点。(?=国际经济与贸易)",
                      end=r"等4个专业入选2019年度北京市级", level="省级", year=2019, expect=4),
                 dict(kind="text", start=r"建设点。(?=数学与应用数学)",
                      end=r"等4各专业入选2020年度北京市级", level="省级", year=2020, expect=4)]),
    dict(school="复旦大学", file="p2/复旦大学_0.html",
         page_url="https://news.fudan.edu.cn/2022/0701/c2338a131803/page.htm",
         page_title="我校新增20个国家级一流本科专业建设点",
         anchor="正文：此次入选20个专业「分别是」（2021）；另页 2020 年度 20 个「分别是」",
         note="2020 与 2021 两批各 20 个国家级；2019 年度 21 个未列专业名，不推算",
         claims=[dict(kind="text", start=r"此次入选的20个专业分别是：",
                      end=r"。", level="国家级", year=2021, expect=20, skip_dept=True),
                 dict(kind="text", start=r"分别是：(?=金融学、国际经济与贸易)",
                      end=r"。", level="国家级", year=2020, expect=20,
                      source_file="p2/复旦大学_1.html",
                      page_url2="https://news.fudan.edu.cn/2021/0324/c1644a108232/page.htm")]),
    dict(school="南京大学", file="p2/南京大学_0.html",
         page_url="https://jw.nju.edu.cn/cc/01/c24774a510977/page.htm",
         page_title="我校新增23个国家级一流本科专业建设点",
         anchor="正文：此次获评的23个国家级一流专业建设点「包括」清单",
         note="2020 年度 23 个国家级；2019 年度首批 23 个未在页面列专业名，不推算",
         claims=[dict(kind="text", start=r"我校此次获评的国家级一流专业建设点包括：",
                      end=r"。", level="国家级", year=2020, expect=23)]),
    dict(school="山东大学", file="p2/山东大学_0.html",
         page_url="https://www.view.sdu.edu.cn/info/1003/166672.htm",
         page_title="山东大学16个专业新入选国家级一流本科专业建设点",
         anchor="正文：16 个国家级 + 9 个省级，均给出「包括」清单",
         note="2021 年度第三批",
         claims=[dict(kind="text", start=r"此次山东大学获评的国家级一流专业建设点包括：",
                      end=r"。", level="国家级", year=2021, expect=16),
                 dict(kind="text", start=r"获评的省级一流专业建设点包括：",
                      end=r"。", level="省级", year=2021, expect=9)]),
    dict(school="中国民用航空飞行学院", file="p2/中国民用航空飞行学院_2.html",
         page_url="https://www.cafuc.edu.cn/info/1127/41178.htm",
         page_title="中飞院新增4个国家级和2个省级一流本科专业建设点",
         anchor="正文：4 个国家级 + 2 个省级，逐一点名；累计 6/3",
         note="2021 年度第三批（正文写「第三批」）",
         claims=[dict(kind="text", start=r"中国民用航空飞行学院（以下简称“中飞院”）",
                      end=r"共4个专业获批成为第三批国家级", level="国家级", year=2021, expect=4),
                 dict(kind="text", start=r"(?=电气工程及其自动化、工商管理)",
                      end=r"共2个专业获批成为省级", level="省级", year=2021, expect=2)]),
    dict(school="国际关系学院", file="p2/国际关系学院_0.html",
         page_url="https://www.uir.edu.cn/info/1331/7141.htm",
         page_title="喜讯！我校本科专业全部入选一流本科专业建设点",
         anchor="正文：日语 1 个国家级，传播学/行政管理/数据科学与大数据技术 3 个北京市级",
         note="2021 年度第三批；全校 10 个专业的其余批次未列，不推算",
         claims=[dict(kind="text", start=r"我校申报的",
                      end=r"专业获批国家级", level="国家级", year=2021, expect=1),
                 dict(kind="text", start=r"获批国家级一流专业建设点，",
                      end=r"3个专业获批北京市级", level="省级", year=2021, expect=3)]),
    dict(school="大连民族大学", file="p2/大连民族大学_0.html",
         page_url="https://klbbu.dlnu.edu.cn/info/1009/1361.htm",
         page_title="我校新增4个国家级一流本科专业建设点",
         anchor="正文：4 个国家级 + 8 个辽宁省一流，逐一点名",
         note="2021 年度；累计 9/27 未在页面列明",
         claims=[dict(kind="text", start=r"(?=我校应用化学、环境工程)",
                      end=r"等4个专业入选2021年度国家级", level="国家级", year=2021, expect=4),
                 dict(kind="text", start=r"(?=化学工程与工艺、食品科学与工程)",
                      end=r"等8个专业入选2021年度辽宁省", level="省级", year=2021, expect=8)]),
]


def text_claim(text: str, claim: dict[str, Any], ctx: str, major_names: list[str]) -> list[dict[str, Any]]:
    """从正文枚举段抽取专业名：最长优先、不重叠；条数必须等于锚点。"""
    sm = re.search(claim["start"], text)
    if not sm:
        raise SystemExit(f"{ctx} 找不到起点 {claim['start']!r}")
    tail = text[sm.end():]
    em = re.search(claim["end"], tail)
    if not em:
        raise SystemExit(f"{ctx} 找不到终点 {claim['end']!r}")
    seg = tail[:em.start()]
    found: list[str] = []
    i = 0
    while i < len(seg):
        hit = next((n for n in major_names if seg.startswith(n, i)), None)
        if hit:
            # 复旦等校按学院/系分组列举，院系名可能包含专业名（如「经济学院」含「经济学」）。
            # 命中后紧跟「院/系」说明是院系名而非专业，跳过并继续扫描。
            if not (claim.get("skip_dept") and seg[i + len(hit):i + len(hit) + 1] in ("院", "系")):
                if hit not in found:
                    found.append(hit)
            i += len(hit)
        else:
            i += 1
    if len(found) != claim["expect"]:
        raise SystemExit(f"{ctx} 正文枚举条数 {len(found)} != 锚点 {claim['expect']}；"
                         f"片段={seg[:200]!r}；命中={found}")
    year = claim["year"]
    if year not in VALID_YEARS:
        raise SystemExit(f"{ctx} 年度越界：{year}")
    return [dict(official_school_name=ctx.split("/")[0], major_name=n,
                 level=claim["level"], batch_year=year) for n in found]


def parse_school(spec: dict[str, Any], major_names: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    path = RAW / spec["file"]
    if not path.exists():
        raise SystemExit(f"缺原始页面：{path}")
    soup = BeautifulSoup(path.read_text(encoding="utf-8"), "html.parser")
    caches: dict[str, str] = {}
    entries: list[dict[str, Any]] = []
    for ci, claim in enumerate(spec["claims"]):
        f = claim.get("source_file", spec["file"])
        if f not in caches:
            fp = RAW / f
            if not fp.exists():
                raise SystemExit(f"缺原始页面：{fp}")
            sp = BeautifulSoup(fp.read_text(encoding="utf-8"), "html.parser")
            for t in sp(["script", "style"]):
                t.decompose()
            caches[f] = re.sub(r"\s+", " ", sp.get_text(" ")).strip()
        ctx = f"{spec['school']}/claim{ci}"
        if claim["kind"] == "table":
            sp = BeautifulSoup((RAW / f).read_text(encoding="utf-8"), "html.parser")
            tbs = [t for t in sp.find_all("table") if len(t.find_all("tr")) >= 3]
            idx = claim["index"]
            if idx >= len(tbs):
                raise SystemExit(f"{ctx} 缺第 {idx} 张表（共 {len(tbs)} 张）")
            es, _ = parse_table(tbs[idx], dict(claim, _school=spec["school"]), ctx)
        else:
            es = text_claim(caches[f], claim, ctx, major_names)
        entries.extend(es)
    # 全校去重（多 claim 之间同专业同级别同年度只留一条）
    seen: set[tuple[str, str, int]] = set()
    out: list[dict[str, Any]] = []
    for e in entries:
        key = (e["major_name"], e["level"], e["batch_year"])
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out, {"raw_claims": len(entries), "deduped": len(entries) - len(out)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--schools", default="")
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
        entries, meta = parse_school(spec, major_names)
        rows = []
        for e in entries:
            sid = alias.get(norm(e["official_school_name"])) or None
            rows.append(dict(e, school_id=sid,
                             major_id=major_idx.get(norm(e["major_name"])) or None,
                             match_status="matched" if sid else "unmatched",
                             province=PROVINCE, doc_no=DOC_NO,
                             source_url=spec["page_url"], source_kind=SOURCE_KIND))
        all_rows.extend(rows)
        yd: dict[str, int] = {}
        for r in rows:
            k = f"{r['batch_year']}/{r['level']}"
            yd[k] = yd.get(k, 0) + 1
        unmatched = sorted({r["major_name"] for r in rows if not r["major_id"]})
        registry.append({
            "school": spec["school"], "school_id": alias.get(spec["school"]),
            "page_url": spec["page_url"], "page_title": spec["page_title"],
            "total": len(rows),
            "counts": {lv: sum(1 for r in rows if r["level"] == lv) for lv in LEVELS},
            "year_dist": dict(sorted(yd.items())),
            "sha256": sha256(RAW / spec["file"]),
            "skipped_rows": meta["deduped"],
            "unmatched_majors": unmatched,
            "anchor": spec["anchor"], "note": spec["note"],
        })
        print(f"{spec['school']:<14} {len(rows):>3} 条 "
              f"{registry[-1]['counts']} {yd}"
              f" 校名{'✓' if registry[-1]['school_id'] else '✗'}"
              + (f" 未命中专业 {unmatched}" if unmatched else ""))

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
        "authority": "A（校方官网自公布）",
        "semantics": "官方建设点身份，非排名、无分数",
        "scope": "P2：8 所单年表 + 3 所学院级 + 14 所正文枚举高校",
        "source_kind": SOURCE_KIND,
        "schools": registry,
    }
    REGISTRY.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"来源登记：{REGISTRY.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
