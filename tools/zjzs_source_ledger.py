"""Build the Zhejiang exam-authority source ledger used by ETL scripts.

Run with Python 3.14 for xlrd/PDF support:
    /c/Python314/python.exe tools/zjzs_source_ledger.py
    /c/Python314/python.exe tools/zjzs_source_ledger.py --apply

The ledger records only sources already used by this project. It never downloads
new files and never invents a SHA-256: a hash comes from a local retained file
or from ops_import_batch. Article/index pages have no binary hash.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
OUT_JSON = ROOT / "data" / "registry" / "zjzs_source_ledger.json"
OUT_CSV = ROOT / "data" / "registry" / "zjzs_source_ledger.csv"

ZJZS = "https://www.zjzs.net"
ART_POLICE = f"{ZJZS}/art/2026/3/16/art_156_12122.html"
ART_RECALL = f"{ZJZS}/art/2026/6/22/art_155_12417.html"
ART_HOTQA = f"{ZJZS}/art/2026/7/27/art_45_12576.html"

# Every URL below was observed in project code/docs or fetched from an official
# article page during the 2026-12-14 audit. Do not add guessed URLs here.
RECORDS: list[dict[str, Any]] = [
    # --- 平行投档分数线 -------------------------------------------------
    {
        "source_id": "ZJZS-REC-2021-D1", "title": "2021 普通类第一段平行投档分数线表",
        "kind": "投档线", "article_url": f"{ZJZS}/art/2021/7/19/art_45_7191.html",
        "file_url": f"{ZJZS}/plug-in/ueditor/jsp/upload/20210719/16811626661690633.rar",
        "local_path": "data/raw/plan/16811626661690633.xls", "format": "xls",
        "years": [2021], "segments": ["一段"], "dataset": "record",
        "batches": ["B01-official2021-d1"], "manual_batches": [],
        "usage": "2021 一段官方投档线增量入库",
        "note": "官方 RAR 内 XLS；本地保留的是解压后的 xls，哈希按解压文件计算。2026-12-31 已核对正文页附件与 file_url 一致。",
    },
    {
        "source_id": "ZJZS-REC-2022-D1", "title": "2022 普通类第一段平行投档分数线表",
        "kind": "投档线", "article_url": f"{ZJZS}/art/2022/7/19/art_45_7186.html",
        "file_url": f"{ZJZS}/picture/0/plug-in/ueditor/jsp/upload/2022719/1658197940564065496.rar",
        "local_path": "data/raw/plan/浙江省2022年普通高校招生普通类第一段平行投档分数线表.xls",
        "format": "xls", "years": [2022], "segments": ["一段"], "dataset": "record",
        "batches": ["B12022-一段"], "manual_batches": [],
        "usage": "2022 一段官方投档线全量入库",
        "note": "官方 RAR 内 XLS。2026-12-31 已核对正文页附件与 file_url 一致。",
    },
    {
        "source_id": "ZJZS-REC-2023-D1", "title": "2023 普通类第一段平行投档分数线表",
        "kind": "投档线", "article_url": f"{ZJZS}/art/2023/7/19/art_45_2052.html",
        "file_url": f"{ZJZS}/picture/0/plug-in/ueditor/jsp/upload/2023719/1689731170158052765.xls",
        "local_path": "data/raw/plan/zj2023_d1.xls", "format": "xls",
        "years": [2023], "segments": ["一段"], "dataset": "record",
        "batches": ["B12023-一段"], "manual_batches": [],
        "usage": "2023 一段官方投档线全量入库",
        "note": "2026-12-31 已核对正文页附件与 file_url 一致。",
    },
    {
        "source_id": "ZJZS-REC-2024-D1", "title": "2024 普通类第一段平行投档分数线表",
        "kind": "投档线",
        "article_url": f"{ZJZS}/art/2024/7/21/art_45_9899.html",
        "file_url": f"{ZJZS}/attach/0/80bebb3cf9b743aa800299669b4c6db5.xls",
        "local_path": "data/raw/plan/zj2024_d1.xls", "format": "xls",
        "years": [2024], "segments": ["一段"], "dataset": "record",
        "batches": ["B12024-一段"], "manual_batches": [],
        "usage": "2024 一段官方投档线全量入库", "note": "",
    },
    {
        "source_id": "ZJZS-REC-2025-D1", "title": "2025 普通类第一段平行投档分数线表",
        "kind": "投档线", "article_url": f"{ZJZS}/art/2025/7/21/art_45_11467.html",
        "file_url": f"{ZJZS}/attach/0/8d8d48bdfabe4347b73ccc6009f328e4.xls",
        "local_path": None, "format": "xls", "years": [2025], "segments": ["一段"],
        "dataset": "record", "batches": [], "manual_batches": [],
        "usage": "2025 一段官方投档线原文出处（供家长问答/信息中心查证）",
        "note": "2026-12-31 已核对正文页与附件；活库 2025 一段入库实际使用 B03-zj2025-1 合并版 xlsx（无考试院原件，见 EXCL-B03-ZJ2025-MERGED），本条仅登记官方原文页与原件附件供出处查证，不改写入库血缘与哈希。",
    },
    {
        "source_id": "ZJZS-REC-2021-D2", "title": "2021 普通类第二段平行投档分数线表",
        "kind": "投档线",
        "article_url": f"{ZJZS}/art/2021/7/30/art_45_7190.html",
        "file_url": f"{ZJZS}/picture/0/plug-in/ueditor/jsp/upload/20210730/91371627613510639.xls",
        "local_path": "data/raw/plan/zj2021_d2.xls", "format": "xls",
        "years": [2021], "segments": ["二段"], "dataset": "record",
        "batches": [], "manual_batches": ["G07-official-source-relabel"],
        "known_rows": 4289,
        "usage": "G-07 二段官方源逐条复核后替换 legacy 标签",
        "note": "没有单独 ops_import_batch；docs/05 记录 4,289 行，官方源与 legacy 数值 100% 一致。",
    },
    {
        "source_id": "ZJZS-REC-2022-D2", "title": "2022 普通类第二段平行投档分数线表",
        "kind": "投档线",
        "article_url": f"{ZJZS}/art/2022/7/28/art_155_7372.html",
        "file_url": f"{ZJZS}/picture/0/plug-in/ueditor/jsp/upload/2022728/1658992999589094791.xls",
        "local_path": "data/raw/plan/zj2022_d2.xls", "format": "xls",
        "years": [2022], "segments": ["二段"], "dataset": "record",
        "batches": [], "manual_batches": ["G07-official-source-relabel"],
        "known_rows": 4202,
        "usage": "G-07 二段官方源逐条复核后替换 legacy 标签", "note": "同上。",
    },
    {
        "source_id": "ZJZS-REC-2023-D2", "title": "2023 普通类第二段平行投档分数线表",
        "kind": "投档线",
        "article_url": f"{ZJZS}/art/2023/7/28/art_45_2335.html",
        "file_url": f"{ZJZS}/picture/0/plug-in/ueditor/jsp/upload/2023728/1690530151488082998.xls",
        "local_path": "data/raw/plan/zj2023_d2.xls", "format": "xls",
        "years": [2023], "segments": ["二段"], "dataset": "record",
        "batches": [], "manual_batches": ["G07-official-source-relabel"],
        "known_rows": 5061,
        "usage": "G-07 二段官方源逐条复核后替换 legacy 标签", "note": "同上。",
    },
    {
        "source_id": "ZJZS-REC-2024-D2", "title": "2024 普通类第二段平行投档分数线表",
        "kind": "投档线",
        "article_url": f"{ZJZS}/art/2024/7/30/art_45_10143.html",
        "file_url": f"{ZJZS}/attach/0/8f14027c51394439972c9b626e55e8e4.xls",
        "local_path": "data/raw/plan/zj2024_d2.xls", "format": "xls",
        "years": [2024], "segments": ["二段"], "dataset": "record",
        "batches": [], "manual_batches": ["G07-official-source-relabel"],
        "known_rows": 6990,
        "usage": "G-07 二段官方源逐条复核后替换 legacy 标签", "note": "同上。",
    },
    {
        "source_id": "ZJZS-REC-2025-D2", "title": "2025 普通类第二段平行投档分数线表",
        "kind": "投档线",
        "article_url": f"{ZJZS}/art/2025/7/30/art_155_11489.html",
        "file_url": f"{ZJZS}/attach/0/ba3d7d5ee3814ed0b2b926715a9d09f8.xls",
        "local_path": "data/raw/plan/zj2025_d2.xls", "format": "xls",
        "years": [2025], "segments": ["二段"], "dataset": "record",
        "batches": ["B12025-二段"], "manual_batches": [],
        "usage": "2025 二段官方投档线入库", "note": "",
    },
    {
        "source_id": "ZJZS-REC-2026-D2", "title": "2026 普通类第二段平行投档分数线表",
        "kind": "投档线",
        "article_url": f"{ZJZS}/art/2026/7/30/art_155_12589.html",
        "file_url": f"{ZJZS}/attach/0/35717ef769ac465f80794e479a4e6e29.xls",
        "local_path": "data/raw/plan/zj2026_d2.xls", "format": "xls",
        "years": [2026], "segments": ["二段"], "dataset": "record",
        "batches": ["B12026-二段"], "manual_batches": [],
        "usage": "2026 二段官方投档线入库", "note": "",
    },
    {
        "source_id": "ZJZS-REC-2026-D1", "title": "2026 普通类第一段平行投档分数线表",
        "kind": "投档线",
        "article_url": f"{ZJZS}/art/2026/7/21/art_155_12551.html",
        "file_url": f"{ZJZS}/attach/0/22238acf41fe4b17b534e4c1f258846d.xls",
        "local_path": "data/raw/2026/浙江省2026年普通高校招生普通类第一段平行投档分数线表.xls",
        "format": "xls", "years": [2026], "segments": ["一段"], "dataset": "record",
        "batches": ["B05-zj2026-1"], "manual_batches": [],
        "usage": "2026 一段官方投档线全量入库", "note": "",
    },

    # --- 分数段表 -------------------------------------------------------
    {
        "source_id": "ZJZS-RANK-2021", "title": "2021 普通高校招生成绩分数段表（总分）",
        "kind": "一分一段", "article_url": f"{ZJZS}/art/2021/6/26/art_45_7289.html",
        "file_url": f"{ZJZS}/plug-in/ueditor/jsp/upload/20210626/9911624688069633.pdf",
        "local_path": "data/raw/plan/rank2021.pdf", "format": "pdf",
        "years": [2021], "segments": [], "dataset": "score_rank",
        "batches": ["B06-rank2021"], "manual_batches": [],
        "usage": "2021 位次换算",
        "note": "最高分段为三列，曾因解析器只认两列漏行。2026-12-31 已核对正文页附件与 file_url 一致。",
    },
    {
        "source_id": "ZJZS-RANK-2022", "title": "2022 普通高校招生成绩分数段表（总分）",
        "kind": "一分一段", "article_url": f"{ZJZS}/art/2022/6/26/art_45_6960.html",
        "file_url": f"{ZJZS}/picture/0/plug-in/ueditor/jsp/upload/2022626/1656211358772041369.doc",
        "local_path": None, "format": "doc", "years": [2022], "segments": [],
        "dataset": "score_rank", "batches": [], "manual_batches": [],
        "usage": "2022 位次换算原文出处（供查证）",
        "note": "2026-12-31 已核对正文页与附件；活库 2022 一分一段入库源为 chei.com.cn 托管的考试院 .doc（见 EXCL-CHEI-RANK-2022），本条只登记考试院官网原文页，不改写入库血缘。",
    },
    {
        "source_id": "ZJZS-RANK-2023", "title": "2023 普通高校招生成绩分数段表（总分）",
        "kind": "一分一段", "article_url": f"{ZJZS}/art/2023/6/26/art_45_6936.html",
        "file_url": f"{ZJZS}/picture/0/plug-in/ueditor/jsp/upload/2023626/1687749056838007557.pdf",
        "local_path": "data/raw/plan/rank2023.pdf", "format": "pdf",
        "years": [2023], "segments": [], "dataset": "score_rank",
        "batches": ["B06-rank2023"], "manual_batches": [],
        "usage": "2023 位次换算",
        "note": "2026-12-31 已核对正文页附件与 file_url 一致。",
    },
    {
        "source_id": "ZJZS-RANK-2024", "title": "2024 普通高校招生成绩分数段表（总分）",
        "kind": "一分一段",
        "article_url": f"{ZJZS}/art/2024/6/26/art_155_9758.html",
        "file_url": f"{ZJZS}/attach/0/3a2fa631275c4ade92963934126d8062.pdf",
        "local_path": "data/raw/plan/rank2024.pdf", "format": "pdf",
        "years": [2024], "segments": [], "dataset": "score_rank",
        "batches": ["B06-rank2024"], "manual_batches": [],
        "usage": "2024 位次换算", "note": "",
    },
    {
        "source_id": "ZJZS-RANK-2025", "title": "2025 普通高校招生成绩分数段表（总分）",
        "kind": "一分一段", "article_url": f"{ZJZS}/art/2025/6/25/art_45_11373.html",
        "file_url": f"{ZJZS}/attach/0/a5aea92c4e474db78c43d1a86934dd2e.pdf",
        "local_path": "data/raw/plan/rank2025.pdf", "format": "pdf",
        "years": [2025], "segments": [], "dataset": "score_rank",
        "batches": ["B06-rank2025"], "manual_batches": [],
        "usage": "2025 位次换算",
        "note": "2026-12-31 已核对正文页下载附件与 file_url 一致。",
    },
    {
        "source_id": "ZJZS-RANK-2026", "title": "2026 普通高校招生成绩分数段表（总分）",
        "kind": "一分一段",
        "article_url": f"{ZJZS}/art/2026/6/26/art_155_12471.html",
        "file_url": f"{ZJZS}/attach/0/2af4db3ba885492fa7a607469eb75800.pdf",
        "local_path": "data/raw/2026/浙江省2026年普通高校招生成绩分数段表(总分).pdf",
        "format": "pdf", "years": [2026], "segments": [], "dataset": "score_rank",
        "batches": ["B06-rank2026"], "manual_batches": [],
        "usage": "2026 位次换算、控制线位次反查、一段代理预测上限",
        "note": "普通类全量表；rank.py 只读 category='普通类'。",
    },
    {
        "source_id": "ZJZS-RANK-2026-D2", "title": "2026 普通类二段线上考生成绩分数段表（总分）",
        "kind": "残余分数段", 
        "article_url": f"{ZJZS}/art/2026/7/24/art_155_12574.html",
        "file_url": f"{ZJZS}/attach/0/e51a740d46e74c69963076d92d9deb5e.pdf",
        "local_path": "data/raw/plan/rank2026_d2.pdf", "format": "pdf",
        "years": [2026], "segments": ["二段"], "dataset": "score_rank",
        "batches": ["B08-rank2026-d2"], "manual_batches": [],
        "usage": "二段线上未录取考生分布留证与交叉校验",
        "note": "原文明示不含已录取考生；禁止用于位次换算。",
    },

    # --- 投档及专业录取情况 ---------------------------------------------
    {
        "source_id": "ZJZS-RECALL-2023", "title": "2023 浙江省普通高校招生投档及专业录取情况",
        "kind": "录取情况", "article_url": ART_RECALL,
        "file_url": f"{ZJZS}/attach/0/8598b2f0dc0b491db72ae3715d7d6d6c.pdf",
        "local_path": "data/raw/plan/rec2023_new.pdf", "format": "pdf",
        "years": [2023], "segments": ["一段", "二段"], "dataset": "record_detail",
        "batches": ["B20-rec2023"], "manual_batches": [],
        "usage": "平均分、录取人数、学制、二段续投信息补录", "note": "PDF 有文本层。",
    },
    {
        "source_id": "ZJZS-RECALL-2024", "title": "2024 浙江省普通高校招生投档及专业录取情况",
        "kind": "录取情况", "article_url": ART_RECALL,
        "file_url": f"{ZJZS}/attach/0/295dcf296207484b8dfa397615f38bf8.pdf",
        "local_path": "data/raw/plan/rec2024_new.pdf", "format": "pdf",
        "years": [2024], "segments": ["一段", "二段"], "dataset": "record_detail",
        "batches": ["B20-rec2024"], "manual_batches": [],
        "usage": "平均分、录取人数、学制、二段续投信息补录", "note": "PDF 有文本层。",
    },
    {
        "source_id": "ZJZS-RECALL-2025", "title": "2025 浙江省普通高校招生投档及专业录取情况",
        "kind": "录取情况", "article_url": ART_RECALL,
        "file_url": f"{ZJZS}/attach/0/31bcbe901d224ebc9505f2d1c9e9a578.pdf",
        "local_path": "data/raw/plan/rec2025_new.pdf", "format": "pdf",
        "years": [2025], "segments": ["一段", "二段"], "dataset": "record_detail",
        "batches": ["B20-rec2025"], "manual_batches": [],
        "usage": "平均分、录取人数、学制、二段续投信息补录", "note": "PDF 有文本层。",
    },

    # --- 公安 / 军校公告与附件 ------------------------------------------
    {
        "source_id": "ZJZS-POLICE-NOTICE-2026", "title": "2026 年公安警察院校招生考试工作通知",
        "kind": "公告", "article_url": ART_POLICE, "file_url": None,
        "local_path": None, "format": "html", "years": [2026], "segments": ["提前批"],
        "dataset": "special_rule", "batches": [], "manual_batches": ["MANUAL-G13-2026-12-05"],
        "usage": "G-13 公安体测/体检/外语门槛", "note": "正文公告，二进制附件另列。",
    },
    {
        "source_id": "ZJZS-POLICE-PLAN-2026", "title": "附件1 浙江警察学院 2026 分专业招生生源计划",
        "kind": "计划", "article_url": ART_POLICE,
        "file_url": f"{ZJZS}/attach/0/97640fcd0aed4b9e953d149d3a3e6636.doc",
        "local_path": "data/police/zj_2026_police_plan_enroll.doc", "format": "doc",
        "years": [2026], "segments": ["提前批"], "dataset": "police_plan",
        "batches": [], "manual_batches": ["MANUAL-G16-2026-12-05"],
        "usage": "浙江警察学院 950 人分市分性别计划",
        "note": "原件是图片型 Word；项目按行列双向求和校验人工转录。",
    },
    {
        "source_id": "ZJZS-POLICE-SUBJECT-2026", "title": "附件2 浙江警察学院 2026 招生专业选考科目要求",
        "kind": "选考科目", "article_url": ART_POLICE,
        "file_url": f"{ZJZS}/attach/0/d797061e5ade429b9589123a6ef6699f.doc",
        "local_path": "data/police/zj_2026_police_subject.doc", "format": "doc",
        "years": [2026], "segments": ["提前批"], "dataset": "police_plan",
        "batches": [], "manual_batches": ["MANUAL-G16-2026-12-05"],
        "usage": "浙江警察学院 10 个公安专业选考科目",
        "note": "basis_year=2026，match_method=manual。",
    },
    {
        "source_id": "ZJZS-POLICE-FITNESS-2026", "title": "附件3 公安警察院校体能测试要求和评分标准",
        "kind": "体测标准", "article_url": ART_POLICE,
        "file_url": f"{ZJZS}/attach/0/b4781f3dc71f49d889172972161443b2.doc",
        "local_path": "data/police/zj_2026_police_fitness.doc", "format": "doc",
        "years": [2026], "segments": ["提前批"], "dataset": "special_rule",
        "batches": [], "manual_batches": ["MANUAL-G13-2026-12-05"],
        "usage": "四项体能测试阈值与评分表", "note": "Word COM 转 txt 后抽取。",
    },
    {
        "source_id": "ZJZS-MILITARY-GUIDE-2026", "title": "2026 年浙江省军校招生考生指南",
        "kind": "公告", "article_url": f"{ZJZS}/art/2026/6/27/art_156_12459.html",
        "file_url": f"{ZJZS}/attach/0/ee892ff86eb2465fac137cc0205a96a4.docx",
        "local_path": "data/police/attach/zjzs_2026_junxiao_guide.docx", "format": "docx",
        "years": [2026], "segments": ["提前批"], "dataset": "special_rule",
        "batches": [], "manual_batches": ["MANUAL-G13-2026-12-05"],
        "usage": "军校招生规则来源登记", "note": "special_rules.json 中 source_url 指向正文公告。",
    },

    # --- 历年招生工作通知/实施方案原文（2026-12-31 逐页核对） -------------
    {
        "source_id": "ZJZS-POLICY-PLAN-2021",
        "title": "浙江省高等学校招生委员会关于做好2021年普通高校招生工作的通知（含《2021年浙江省普通高校招生工作实施意见》）",
        "kind": "政策文件", "article_url": f"{ZJZS}/art/2021/5/7/art_45_5542.html",
        "file_url": None, "local_path": None, "format": "html",
        "years": [2021], "segments": [], "dataset": "policy",
        "batches": [], "manual_batches": [],
        "usage": "2021 年浙江普通高校招生工作与招生计划政策依据原文",
        "note": "2026-12-31 已核对正文页标题与《2021年浙江省普通高校招生工作实施意见》印发说明。",
    },
    {
        "source_id": "ZJZS-POLICY-PLAN-2022",
        "title": "浙江省高等学校招生委员会关于做好2022年普通高校招生工作的通知（含《2022年浙江省普通高校招生工作实施意见》）",
        "kind": "政策文件", "article_url": f"{ZJZS}/art/2022/4/28/art_45_5480.html",
        "file_url": None, "local_path": None, "format": "html",
        "years": [2022], "segments": [], "dataset": "policy",
        "batches": [], "manual_batches": [],
        "usage": "2022 年浙江普通高校招生工作与招生计划政策依据原文",
        "note": "2026-12-31 已核对正文页标题与《2022年浙江省普通高校招生工作实施意见》印发说明。",
    },
    {
        "source_id": "ZJZS-POLICY-PLAN-2023",
        "title": "浙江省高等学校招生委员会关于做好2023年普通高校招生工作的通知（含《2023年浙江省普通高校招生工作实施意见》）",
        "kind": "政策文件", "article_url": f"{ZJZS}/art/2023/5/5/art_45_5667.html",
        "file_url": None, "local_path": None, "format": "html",
        "years": [2023], "segments": [], "dataset": "policy",
        "batches": [], "manual_batches": [],
        "usage": "2023 年浙江普通高校招生工作与招生计划政策依据原文",
        "note": "2026-12-31 已核对正文页标题与《2023年浙江省普通高校招生工作实施意见》印发说明。",
    },
    {
        "source_id": "ZJZS-POLICY-PLAN-2024",
        "title": "浙江省高等学校招生委员会关于做好2024年普通高校招生工作的通知（含《2024年浙江省普通高校招生工作实施意见》）",
        "kind": "政策文件", "article_url": f"{ZJZS}/art/2024/4/23/art_45_3194.html",
        "file_url": None, "local_path": None, "format": "html",
        "years": [2024], "segments": [], "dataset": "policy",
        "batches": [], "manual_batches": [],
        "usage": "2024 年浙江普通高校招生工作与招生计划政策依据原文",
        "note": "2026-12-31 已核对正文页标题与《2024年浙江省普通高校招生工作实施意见》印发说明。",
    },
    {
        "source_id": "ZJZS-POLICY-PLAN-2025",
        "title": "中共浙江省委教育工作领导小组秘书组关于做好2025年普通高校招生工作的通知（含《2025年浙江省普通高校招生工作实施方案》）",
        "kind": "政策文件", "article_url": f"{ZJZS}/art/2025/5/7/art_45_11110.html",
        "file_url": None, "local_path": None, "format": "html",
        "years": [2025], "segments": [], "dataset": "policy",
        "batches": [], "manual_batches": [],
        "usage": "2025 年浙江普通高校招生工作与招生计划政策依据原文",
        "note": "2026-12-31 已核对正文页标题与《2025年浙江省普通高校招生工作实施方案》印发说明。",
    },

    # --- 政策原文（2026-12-30 核实：家长问答规则出处逐条对应原文） --------
    {
        "source_id": "ZJZS-POLICY-PLAN-2026",
        "title": "中共浙江省委教育工作领导小组秘书组关于做好2026年普通高校招生工作的通知（含《2026年浙江省普通高校招生工作实施方案》）",
        "kind": "政策文件", "article_url": f"{ZJZS}/art/2026/5/20/art_45_12293.html",
        "file_url": f"{ZJZS}/attach/0/a10bee2073f543ec8b0d15f004099d59.docx",
        "local_path": None, "format": "html+docx", "years": [2026], "segments": [],
        "dataset": "policy", "batches": [], "manual_batches": [],
        "usage": "2026 年浙江普通高校招生工作实施方案原文依据",
        "note": "浙委教组通〔2026〕5号；正文页给出通知全文，附件为《2026年浙江省普通高校招生工作实施方案》.docx 原文。2026-12-30 已核对正文页标题与附件链接。",
    },
    {
        "source_id": "ZJZS-POLICY-VOLUNTEER-2026",
        "title": "浙江省教育考试院关于做好2026年普通高校招生网上填报志愿工作的通知",
        "kind": "通知公告", "article_url": f"{ZJZS}/art/2026/6/13/art_156_12376.html",
        "file_url": None, "local_path": None, "format": "html",
        "years": [2026], "segments": ["一段", "二段", "提前批"],
        "dataset": "policy", "batches": [], "manual_batches": [],
        "usage": "普通类每段不超过80个志愿、提前批5个院校传统志愿×6专业+服从调剂、填报时间与考生位次号原文依据",
        "note": "2026-12-30 已核对正文页「一、志愿设置（一）普通类」原文。",
    },
    # --- 历年普通类分段线公告（2026-12-31 逐页核对数字与 admit_control_line） ---
    {
        "source_id": "ZJZS-POLICY-LINE-2021",
        "title": "2021年浙江省普通高校招生各类别分数线",
        "kind": "分数线公告", "article_url": f"{ZJZS}/art/2021/6/25/art_45_6113.html",
        "file_url": None, "local_path": None, "format": "html",
        "years": [2021], "segments": ["一段", "二段"], "dataset": "policy",
        "batches": [], "manual_batches": [],
        "usage": "2021 普通类一段线495、二段线266、特控线589原文依据（本条仅登记考试院原文供查证，不改写入库血缘）",
        "note": "2026-12-31 已核对正文页：一段线495与活库一致，二段线原文266而活库 admit_control_line 为280，特控线589活库未收录；差异已列入人工复核，未擅改活库。",
    },
    {
        "source_id": "ZJZS-POLICY-LINE-2022",
        "title": "2022年浙江省普通高校招生各类别分数线",
        "kind": "分数线公告", "article_url": f"{ZJZS}/art/2022/6/25/art_45_6987.html",
        "file_url": None, "local_path": None, "format": "html",
        "years": [2022], "segments": ["一段", "二段"], "dataset": "policy",
        "batches": [], "manual_batches": [],
        "usage": "2022 普通类一段线497、二段线280、特控线592原文依据（对应 admit_control_line）",
        "note": "2026-12-31 已核对正文页数字与活库一致。",
    },
    {
        "source_id": "ZJZS-POLICY-LINE-2023",
        "title": "2023年浙江省普通高校招生各类别分数线",
        "kind": "分数线公告", "article_url": f"{ZJZS}/art/2023/6/26/art_45_6928.html",
        "file_url": None, "local_path": None, "format": "html",
        "years": [2023], "segments": ["一段", "二段"], "dataset": "policy",
        "batches": [], "manual_batches": [],
        "usage": "2023 普通类一段线488、二段线274、特控线594原文依据（对应 admit_control_line）",
        "note": "2026-12-31 已核对正文页数字与活库一致。",
    },
    {
        "source_id": "ZJZS-POLICY-LINE-2024",
        "title": "2024年浙江省普通高校招生各类别分数线",
        "kind": "分数线公告", "article_url": f"{ZJZS}/art/2024/6/25/art_45_9746.html",
        "file_url": None, "local_path": None, "format": "html",
        "years": [2024], "segments": ["一段", "二段"], "dataset": "policy",
        "batches": [], "manual_batches": [],
        "usage": "2024 普通类一段线492、二段线269、特控线595原文依据（对应 admit_control_line）",
        "note": "2026-12-31 已核对正文页数字与活库一致。",
    },
    {
        "source_id": "ZJZS-POLICY-LINE-2025",
        "title": "2025年浙江省普通高校招生各类别分数线",
        "kind": "分数线公告", "article_url": f"{ZJZS}/art/2025/6/25/art_45_11370.html",
        "file_url": None, "local_path": None, "format": "html",
        "years": [2025], "segments": ["一段", "二段"], "dataset": "policy",
        "batches": [], "manual_batches": [],
        "usage": "2025 普通类一段线490、二段线268、特控线592原文依据（对应 admit_control_line）",
        "note": "2026-12-31 已核对正文页数字与活库一致。",
    },
    {
        "source_id": "ZJZS-POLICY-LINE-2026",
        "title": "2026年浙江省普通高校招生各类别分数线",
        "kind": "分数线公告", "article_url": f"{ZJZS}/art/2026/6/25/art_45_12449.html",
        "file_url": None, "local_path": None, "format": "html",
        "years": [2026], "segments": ["一段", "二段"],
        "dataset": "policy", "batches": [], "manual_batches": [],
        "usage": "普通类一段线494、二段线266、特殊类型招生控制线594原文依据（对应 admit_control_line）",
        "note": "2026-12-30 已核对正文页数字与两条注释。",
    },

    # --- 公告 / 入口页 ---------------------------------------------------
    {
        "source_id": "ZJZS-HOTQA-2026", "title": "2026 年高考招生志愿填报热点问答（二段更新版）",
        "kind": "公告", "article_url": ART_HOTQA, "file_url": None,
        "local_path": None, "format": "html", "years": [2026], "segments": ["一段", "二段"],
        "dataset": "policy", "batches": [], "manual_batches": [],
        "usage": "README 专业平行 / 无服从调剂口径依据", "note": "无附件，不落二进制表。",
    },
    {
        "source_id": "ZJZS-G06-TOPIC-2024", "title": "2024 三位一体报考专题入口",
        "kind": "入口页", "article_url": f"{ZJZS}/art/2024/3/1/art_45_6043.html",
        "file_url": None, "local_path": None, "format": "html", "years": [2024],
        "segments": ["提前批"], "dataset": "g06_topic", "batches": [], "manual_batches": [],
        "usage": "G-06 三位一体来源发现", "note": "栏目入口，不是数据附件。",
    },
    {
        "source_id": "ZJZS-G06-TOPIC-2025", "title": "2025 三位一体报考专题入口",
        "kind": "入口页", "article_url": f"{ZJZS}/col/col363/index.html",
        "file_url": None, "local_path": None, "format": "html", "years": [2025],
        "segments": ["提前批"], "dataset": "g06_topic", "batches": [], "manual_batches": [],
        "usage": "G-06 三位一体来源发现", "note": "栏目入口，不是数据附件。",
    },
    {
        "source_id": "ZJZS-G06-TOPIC-2026", "title": "2026 三位一体报考专题入口",
        "kind": "入口页", "article_url": f"{ZJZS}/col/col392/index.html",
        "file_url": None, "local_path": None, "format": "html", "years": [2026],
        "segments": ["提前批"], "dataset": "g06_topic", "batches": [], "manual_batches": [],
        "usage": "G-06 三位一体来源发现", "note": "栏目入口，不是数据附件。",
    },
    {
        "source_id": "ZJZS-G06-NOTICE-2026", "title": "2026 三位一体招生相关通知",
        "kind": "入口页", "article_url": f"{ZJZS}/art/2026/3/5/art_395_12047.html",
        "file_url": None, "local_path": None, "format": "html", "years": [2026],
        "segments": ["提前批"], "dataset": "g06_topic", "batches": [], "manual_batches": [],
        "usage": "docs/34 引用的官方说明入口", "note": "栏目入口，不是数据附件。",
    },
    {
        "source_id": "ZJZS-PORTAL-ROOT", "title": "浙江省教育考试院官网根域",
        "kind": "入口页", "article_url": f"{ZJZS}", "file_url": None,
        "local_path": None, "format": "html", "years": [], "segments": [],
        "dataset": "portal", "batches": [], "manual_batches": [],
        "usage": "fetch_art.py/g06_plan_collect.py 相对链接解析基准域名",
        "note": "URL 基准，不是具体数据附件。",
    },
    {
        "source_id": "ZJZS-PORTAL-NEWS", "title": "浙江省教育考试院院公告栏",
        "kind": "入口页", "article_url": f"{ZJZS}/col/col27/index.html",
        "file_url": None, "local_path": None, "format": "html", "years": [],
        "segments": [], "dataset": "portal", "batches": [], "manual_batches": [],
        "usage": "家长端来源入口", "note": "入口页，无哈希。",
    },
    {
        "source_id": "ZJZS-PORTAL-LINKS", "title": "浙江省教育考试院友情链接目录",
        "kind": "入口页", "article_url": f"{ZJZS}/col/col15/index.html",
        "file_url": None, "local_path": None, "format": "html", "years": [],
        "segments": [], "dataset": "portal", "batches": [], "manual_batches": [],
        "usage": "AUTH-ZJZS-LINKS-001 官方发现入口", "note": "入口页，无哈希。",
    },
]

EXCLUDED = [
    {
        "source_id": "EXCL-CHEI-RANK-2022", "url": "https://t4.chei.com.cn/news/getfile/2197995405-2197995404-df77c926332e8bf7a5f02407c1c568d9.doc",
        "sha256": "c781a9474c836df393e09475d80efb1b727068480e924a9115a6d68652436d67",
        "reason": "2022 分段表原文为考试院 .doc，但本地留存来自 chei.com.cn 托管；不属于 www.zjzs.net 原件，不进主台账。",
    },
    {
        "source_id": "EXCL-B03-ZJ2025-MERGED", "url": None,
        "sha256": "37e644a7bd34dfcd1fee0ddbab9b222c00f592ffe8e4903951792f8b04757485",
        "reason": "ops_import_batch B03-zj2025-1 是合并版 xlsx，无考试院 source_url，不能追到官方原件。",
    },
]

URL_RE = re.compile(r"https?://[^\s\"'<>，。；）)]+")
SCAN_FILES = [
    ROOT / "README.md", ROOT / "etl", ROOT / "tools", ROOT / "docs",
    ROOT / "webapp", ROOT / "data" / "special_rules.json",
    ROOT / "data" / "registry" / "authority_sources.csv",
]
SKIP_NAMES = {"zjzs_source_ledger.json", "zjzs_source_ledger.csv"}


def _norm_url(u: str) -> str:
    u = u.rstrip(").,;，。；》>]\"'`。")
    if u.endswith("/") and len(u.split("://", 1)[-1].split("/")) == 2:
        return u.rstrip("/")
    return u


def scan_project_urls() -> set[str]:
    urls: set[str] = set()
    paths: list[Path] = []
    for base in SCAN_FILES:
        if base.is_file():
            paths.append(base)
        elif base.is_dir():
            paths.extend(p for p in base.rglob("*") if p.is_file())
    for p in paths:
        if p.name in SKIP_NAMES or p.suffix.lower() not in {".py", ".md", ".json", ".csv", ".html"}:
            continue
        if ".workbuddy-ai" in p.parts or "snapshots" in p.parts or "data/raw" in str(p).replace("\\", "/"):
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for u in URL_RE.findall(text):
            u = _norm_url(u)
            if "zjzs.net" in u:
                urls.add(u)
    return urls


def load_batches() -> dict[str, dict[str, Any]]:
    con = sqlite3.connect(DB)
    try:
        cur = con.execute(
            "SELECT batch_id, source_file, source_url, file_sha256, dataset, year,"
            " rows_total, rows_ok, rows_rejected, imported_at, note"
            " FROM ops_import_batch")
        keys = [d[0] for d in cur.description]
        return {r[0]: dict(zip(keys, r)) for r in cur.fetchall()}
    finally:
        con.close()


def resolve_local(rel: str | None) -> Path | None:
    if not rel:
        return None
    rel = rel.replace("\\", "/")
    candidates = [ROOT / rel]
    if not rel.startswith("data/"):
        candidates.append(ROOT / "data" / rel)
    for p in candidates:
        if p.is_file():
            return p
    return None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def file_structure(path: Path | None, fmt: str | None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "format": (fmt or (path.suffix.lower().lstrip(".") if path else None)),
        "size_bytes": None, "pages": None, "raw_rows": None, "raw_cols": None,
    }
    if path is None:
        return out
    out["size_bytes"] = path.stat().st_size
    suffix = (fmt or path.suffix.lower().lstrip(".")).lower()
    if suffix == "pdf":
        try:
            import pypdfium2 as pdfium
            out["pages"] = len(pdfium.PdfDocument(str(path)))
        except Exception:
            pass
    elif suffix == "xls":
        try:
            import xlrd
            sheet = xlrd.open_workbook(str(path)).sheet_by_index(0)
            out["raw_rows"] = sheet.nrows
            out["raw_cols"] = sheet.ncols
        except Exception:
            pass
    return out


def build_ledger() -> dict[str, Any]:
    batches = load_batches()
    records: list[dict[str, Any]] = []
    for meta in RECORDS:
        batch_rows = [batches[b] for b in meta["batches"] if b in batches]
        batch_ids = [b["batch_id"] for b in batch_rows]
        missing = [b for b in meta["batches"] if b not in batches]
        if missing:
            raise RuntimeError(f"{meta['source_id']}: missing ops_import_batch rows: {missing}")
        local = resolve_local(meta.get("local_path"))
        local_sha = _sha256(local) if local else None
        db_sha = next((b["file_sha256"] for b in batch_rows if b.get("file_sha256")), None)
        sha = db_sha or local_sha
        if local_sha and db_sha:
            verification = "match" if local_sha == db_sha else "mismatch_db_local"
        elif local_sha:
            verification = "local_only"
        elif db_sha:
            verification = "db_only"
        else:
            verification = "no_binary"
        structure = file_structure(local, meta.get("format"))
        structure["rows_total"] = sum(int(b["rows_total"] or 0) for b in batch_rows) or None
        structure["rows_ok"] = sum(int(b["rows_ok"] or 0) for b in batch_rows) or None
        structure["rows_rejected"] = sum(int(b["rows_rejected"] or 0) for b in batch_rows) or None
        if structure["rows_ok"] is None:
            structure["rows_ok"] = meta.get("known_rows")
        urls = []
        for u in [meta.get("article_url"), meta.get("file_url")] + [b.get("source_url") for b in batch_rows]:
            if u and u not in urls:
                urls.append(u)
        records.append({
            "source_id": meta["source_id"], "title": meta["title"], "kind": meta["kind"],
            "article_url": meta.get("article_url"), "file_url": meta.get("file_url"),
            "local_path": meta.get("local_path"), "sha256": sha,
            "db_sha256": db_sha, "local_sha256": local_sha,
            "verification": verification, "structure": structure,
            "years": meta.get("years", []), "segments": meta.get("segments", []),
            "dataset": meta.get("dataset"),
            "ingest_batches": batch_ids + meta.get("manual_batches", []),
            "imported_at": [b["imported_at"] for b in batch_rows],
            "batch_notes": [b["note"] for b in batch_rows],
            "usage": meta.get("usage", ""), "note": meta.get("note", ""),
            "urls": urls,
        })

    ledger_urls = {u for r in records for u in r["urls"]}
    observed = scan_project_urls()
    missing = sorted(observed - ledger_urls)
    if missing:
        raise RuntimeError("Unregistered zjzs.net URLs found in project:\n  " + "\n  ".join(missing))

    db_zjzs = {b["source_url"] for b in batches.values() if b.get("source_url") and "zjzs.net" in b["source_url"]}
    missing_db = sorted(db_zjzs - ledger_urls)
    if missing_db:
        raise RuntimeError("ops_import_batch zjzs URLs missing from ledger:\n  " + "\n  ".join(missing_db))

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "basis": "project code/docs + ops_import_batch + retained local files",
        "authority": "A; www.zjzs.net official domain only in main ledger",
        "counts": {
            "records": len(records),
            "with_sha256": sum(1 for r in records if r["sha256"]),
            "hash_mismatch_db_local": sum(1 for r in records if r["verification"] == "mismatch_db_local"),
            "with_ingest_batch": sum(1 for r in records if r["ingest_batches"]),
            "observed_zjzs_urls": len(observed),
            "excluded": len(EXCLUDED),
        },
        "records": records,
        "excluded_sources": EXCLUDED,
    }


CSV_FIELDS = [
    "source_id", "title", "kind", "article_url", "file_url", "local_path", "sha256",
    "db_sha256", "local_sha256", "verification", "format", "size_bytes", "pages", "raw_rows", "raw_cols",
    "rows_total", "rows_ok", "rows_rejected", "years", "segments", "dataset",
    "ingest_batches", "imported_at", "usage", "note",
]


def write_outputs(ledger: dict[str, Any]) -> tuple[Path, Path]:
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(ledger, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with OUT_CSV.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for r in ledger["records"]:
            s = r["structure"]
            writer.writerow({
                "source_id": r["source_id"], "title": r["title"], "kind": r["kind"],
                "article_url": r["article_url"] or "", "file_url": r["file_url"] or "",
                "local_path": r["local_path"] or "", "sha256": r["sha256"] or "",
                "db_sha256": r["db_sha256"] or "", "local_sha256": r["local_sha256"] or "",
                "verification": r["verification"], "format": s["format"] or "",
                "size_bytes": s["size_bytes"] if s["size_bytes"] is not None else "",
                "pages": s["pages"] if s["pages"] is not None else "",
                "raw_rows": s["raw_rows"] if s["raw_rows"] is not None else "",
                "raw_cols": s["raw_cols"] if s["raw_cols"] is not None else "",
                "rows_total": s["rows_total"] if s["rows_total"] is not None else "",
                "rows_ok": s["rows_ok"] if s["rows_ok"] is not None else "",
                "rows_rejected": s["rows_rejected"] if s["rows_rejected"] is not None else "",
                "years": "|".join(str(y) for y in r["years"]),
                "segments": "|".join(r["segments"]), "dataset": r["dataset"] or "",
                "ingest_batches": "|".join(r["ingest_batches"]),
                "imported_at": "|".join(r["imported_at"]),
                "usage": r["usage"], "note": r["note"],
            })
    return OUT_JSON, OUT_CSV


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="write JSON and CSV ledgers")
    args = ap.parse_args()
    ledger = build_ledger()
    print(json.dumps(ledger["counts"], ensure_ascii=False, indent=2))
    for r in ledger["records"]:
        if r["verification"] == "mismatch_db_local":
            print(f"HASH MISMATCH (kept for audit): {r['source_id']} "
                  f"db={r['db_sha256']} local={r['local_sha256']}")
    if args.apply:
        jp, cp = write_outputs(ledger)
        print(f"wrote {jp}")
        print(f"wrote {cp}")
    else:
        print("dry-run; pass --apply to write")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
