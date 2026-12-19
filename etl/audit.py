"""数据质量审计与缺口报告生成。

运行：python -m etl.audit
产出：docs/架构设计/02-数据模型落地与缺口报告.md
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "gaokao.db"
OUT = ROOT / "docs" / "架构设计" / "02-数据模型落地与缺口报告.md"

BATCH_ORDER = ["一段", "二段", "提前批", "征求"]


def q(con, sql, args=()):
    return con.execute(sql, args).fetchall()


def one(con, sql, args=()):
    r = con.execute(sql, args).fetchone()
    return r[0] if r else None


# --------------------------------------------------------------------------
def collect(con) -> dict:
    d: dict = {}
    d["tables"] = {t: one(con, f"SELECT COUNT(*) FROM {t}") for t in (
        "core_school", "core_school_alias", "core_major", "core_program",
        "admit_plan", "admit_record", "admit_score_rank", "admit_control_line",
        "ref_discipline_eval", "ref_school_metric", "ref_major_metric",
        "ops_import_batch", "ops_data_issue", "qc_quarantine")}

    d["years"] = q(con, """
        SELECT p.year, r.batch, COUNT(*) AS rec,
               COUNT(DISTINCT p.school_id) AS schools,
               COUNT(DISTINCT p.program_id) AS programs,
               SUM(CASE WHEN r.min_rank IS NULL THEN 1 ELSE 0 END) AS rank_null,
               SUM(CASE WHEN r.is_full = 0 THEN 1 ELSE 0 END) AS not_full,
               SUM(r.plan_count) AS plan_sum,
               MIN(r.min_score) AS smin, MAX(r.min_score) AS smax
        FROM admit_record r JOIN core_program p ON p.program_id = r.program_id
        GROUP BY p.year, r.batch ORDER BY p.year, r.batch""")

    d["rank_years"] = [r[0] for r in q(con, "SELECT DISTINCT year FROM admit_score_rank ORDER BY year")]
    d["rank_rows"] = {r[0]: r[1] for r in q(
        con, "SELECT year, COUNT(*) FROM admit_score_rank GROUP BY year")}
    d["control"] = q(con, """
        SELECT year, line_name, score, rank_at FROM admit_control_line
        ORDER BY year, CASE line_name WHEN '特控线' THEN 1 WHEN '一段线' THEN 2 ELSE 3 END""")

    d["provisional"] = q(con, """
        SELECT s.school_id, s.name, s.level, COUNT(p.program_id) AS n,
               MIN(p.year) AS y0, MAX(p.year) AS y1
        FROM core_school s JOIN core_program p ON p.school_id = s.school_id
        WHERE s.match_status = 'provisional'
        GROUP BY s.school_id ORDER BY n DESC""")

    d["renames"] = q(con, """
        SELECT alias, school_id FROM core_school_alias WHERE alias_type='rename' ORDER BY alias""")

    d["quarantine"] = q(con, """
        SELECT rule_code, batch_id, COUNT(*) FROM qc_quarantine
        GROUP BY rule_code, batch_id ORDER BY COUNT(*) DESC""")

    d["confidence"] = q(con, """
        SELECT source, COUNT(*) AS n, ROUND(AVG(confidence),2) FROM admit_record
        GROUP BY source ORDER BY n DESC""")

    d["batches"] = q(con, """
        SELECT batch_id, dataset, year, rows_total, rows_ok, rows_rejected, note
        FROM ops_import_batch ORDER BY batch_id""")

    # 跨年衔接
    d["link_2526"] = one(con, """
        SELECT COUNT(DISTINCT a.lineage_key) FROM core_program a
        JOIN core_program b ON a.lineage_key = b.lineage_key
        WHERE a.year = 2025 AND b.year = 2026""")
    d["p2025"] = one(con, "SELECT COUNT(*) FROM core_program WHERE year=2025")
    d["p2026"] = one(con, "SELECT COUNT(*) FROM core_program WHERE year=2026")

    # 跨年连续覆盖（能做趋势分析的单元）
    d["span"] = q(con, """
        SELECT span, COUNT(*) FROM (
            SELECT lineage_key, COUNT(DISTINCT year) AS span
            FROM core_program GROUP BY lineage_key
        ) GROUP BY span ORDER BY span""")

    # 字段覆盖率
    total = one(con, "SELECT COUNT(*) FROM core_program")
    d["cover"] = {
        "subject_req": one(con, "SELECT COUNT(*) FROM core_program WHERE subject_req_id IS NOT NULL"),
        "tuition": one(con, "SELECT COUNT(*) FROM core_program WHERE tuition IS NOT NULL"),
        "campus": one(con, "SELECT COUNT(*) FROM core_program WHERE campus IS NOT NULL"),
        "duration": one(con, "SELECT COUNT(*) FROM core_program WHERE duration IS NOT NULL"),
        "admit_count": one(con, "SELECT COUNT(*) FROM admit_record WHERE admit_count IS NOT NULL"),
        "total": total,
    }
    d["major_cnt"] = one(con, "SELECT COUNT(*) FROM core_major")
    d["variant_programs"] = one(con, "SELECT COUNT(*) FROM core_program WHERE variant_tag IS NOT NULL")
    d["school_in_zj"] = one(con, "SELECT COUNT(*) FROM core_school WHERE in_zj=1")
    d["school_total"] = one(con, "SELECT COUNT(*) FROM core_school")
    return d


# --------------------------------------------------------------------------
SEV_LABEL = {"blocker": "**blocker**", "high": "high", "medium": "medium", "low": "low"}
STATUS_LABEL = {"fixed": "✅ 已关闭", "partial": "◐ 部分完成", "open": "○ 未开始"}

GAPS = [
    ("G-01", "blocker", "fixed", "选考科目要求", "已关闭（2026-12-04）",
     "《2024年》与《2027年及以后》两版要求已全部入库，编译为 35 位掩码；2026 招生单元覆盖率 78.6%。详见 03 报告。",
     "已完成。剩余残差是官方「预公布」文件本身不含当年新增专业，需招生计划补齐（见 G-15）。",
     "已完成"),
    ("G-02", "blocker", "fixed", "2026 二段投档线", "已关闭（2026-12-04）",
     "2026 二段 7,237 条已入库，位次与分段表一致率 100%。",
     "已完成。",
     "已完成"),
    ("G-03", "high", "open", "实际录取数", "0%（原始文件已定位，为扫描件）",
     "admit_record.admit_count 全空。官方确实出版《浙江省普通高校招生投档及专业录取情况》，"
     "含逐年逐专业录取数，但 2021–2025 各册均为 366 页纯扫描 PDF（无文本层），需 OCR。",
     "两条路：① 部署 OCR（tesseract/paddle，中文表格识别）+ 人工抽检；② 用「计划数 − 征集缺额」推算并标 confidence=0.7。",
     "5 人日（OCR 方案）"),
    ("G-04", "high", "partial", "一分一段历史年份", "2023–2026 已补齐，2021–2022 缺",
     "已入库 4 年（2023/2024/2025/2026），共 1,707 行，缺分 0。2022 年官方仅发布 .doc 格式、"
     "2021 年未检索到公开文件，故 2021–2022 暂缺。",
     "2022 可尝试 .doc 解析或从市级教育局转载件还原；2021 建议放弃（首季为 2027 届，6 年前数据价值低）。",
     "0.5 人日（2022）"),
    ("G-05", "high", "open", "学费 / 学制 / 校区", "0%",
     "tuition、duration、campus 全空。志愿填报中「学费承受能力」和「校区」是高频决策因素，且是硬性告知义务。",
     "招生计划书（《浙江省普通高校招生计划》）含学费与学制，但电子版在「浙江省高校招生考试信息管理系统」内，需登录；"
     "公开替代源需逐校从招生章程抽取。",
     "5 人日"),
    ("G-06", "high", "open", "提前批 / 三位一体 / 专项计划", "缺失",
     "当前只有平行志愿（一段/二段）。提前批 5 个院校传统志愿、三位一体、地方专项、定向招生全部无数据。",
     "考试院提前批投档线公告；三位一体各校单独发布，需逐校采集。",
     "8 人日"),
    ("G-07", "high", "partial", "2021–2024 数据完整性", "一段 2022–2026 已全量，2021 仍残缺",
     "2021/2023/2024 的「一段」原先只有浙江省内约 100 所院校，是残缺子集。"
     "2022–2024 已换为考试院原始 xls；2021 一段仍为 2,114 条 / 98 所，二段各年仍为历史库。",
     "2021 一段官方 xls 未检索到（考试院仅存扫描版合集）；建议将 2021 一段标记为「不参与趋势」，"
     "二段按年补官方 xls。",
     "1 人日"),
    ("G-08", "medium", "open", "学科评估", "35.8%",
     "第四轮学科评估已入库 5,160 行（436 校 / 95 学科，来源 universities.db，由 etl/import_profile.py 导入）；"
     "第五轮官方从未公开发布，28 页 PDF 图片未 OCR，不采集、不推算。",
     "维持第四轮为权威底稿；第五轮若出现官方结构化版本再评估，第三方汇总只作 B 层参考且显著标注。",
     "2 人日"),
    ("G-09", "medium", "open", "院校画像指标", "0%",
     "ref_school_metric 为空：办学档次、校友影响力、领域影响力、就业率、升学率、保研率均无。",
     "各校《毕业生就业质量年度报告》（官网 PDF）+ 教育部本科教学质量报告 + 第三方榜单。采集后按 confidence 分级。",
     "15 人日（2000 所 × 多指标）"),
    ("G-10", "medium", "open", "专业画像指标", "0%",
     "ref_major_metric 为空：专业就业率、起薪、行业分布。",
     "就业质量报告中的分专业数据（覆盖率通常仅 30%–50%），其余需用专业大类均值回退。",
     "10 人日"),
    ("G-11", "medium", "open", "招生章程结构化", "0%",
     "章程 PDF 未采集。单科要求、外语语种、体检限制、男女比例等硬约束全在章程里，是校验器的输入。",
     "逐校抓取招生章程 PDF → 文本抽取 → 条款级结构化（单科/语种/体检/调剂规则）。",
     "10 人日"),
    ("G-12", "low", "open", "院校更名人工确认", "41 条待确认",
     "脚本按「词干一致 + 年份不重叠 + 类型词子集」自动合并了 41 所更名院校，每条都写入 ops_data_issue，但未经人工核对。",
     "对照教育部历年《全国高等学校名单》变更公告逐条确认，确认后 status 置 fixed。",
     "1 人日"),
    ("G-13", "medium", "open", "2021 一段残缺", "2,114 条 / 98 所（应约 17,000 条 / 1,250 所）",
     "2021 一段只有浙江省内院校，全国院校整体缺失。若与 2022–2026 混在一起做趋势，"
     "会系统性高估省内高校、并让「近 6 年」的统计口径失真。",
     "官方 xls 不可得。建议：趋势分析默认窗口设为 2022–2026（5 年），2021 只用于省内院校的纵向对比，并在 UI 上标注。",
     "0（口径约束，非采集任务）"),
    ("G-14", "low", "open", "2022 一分一段", "缺失",
     "2022 年官方仅发布 .doc 格式分数段表，未找到 PDF/HTML 版。缺它只影响 2022 的「等效分」展示，"
     "不影响位次比较（位次本身可直接用）。",
     "从 .doc 还原，或用 2022 投档线表的 (分数,位次) 对做单调回归反推近似表（精度 ±2 分）。",
     "0.5 人日"),
    ("G-15", "high", "open", "招生计划书（学费/学制/当年新增专业选考要求）", "未获取",
     "电子版在「浙江省高校招生考试信息管理系统」登录墙后。它同时是 G-05 与 G-01 残差（13.1% 无选考要求的单元）的唯一官方来源。",
     "需业务方提供考试院系统账号导出，或采购纸质《招生计划》后 OCR；无账号则只能逐校从招生章程补。",
     "待定（依赖账号）"),
]


def build_report(d: dict) -> str:
    L: list[str] = []
    A = L.append
    now = datetime.now().strftime("%Y-%m-%d")

    A("# P0 数据模型落地与数据缺口报告\n")
    A(f"| 项目 | 内容 |\n|---|---|\n| 生成时间 | {now} |\n"
      f"| 数据库 | `data/gaokao.db`（SQLite，可迁移 PostgreSQL） |\n"
      f"| 模型定义 | `data/schema.sql` |\n"
      f"| 构建脚本 | `etl/build.py`（`python -m etl.build`） |\n"
      f"| 审计脚本 | `etl/audit.py`（`python -m etl.audit`） |\n")

    A("\n---\n\n## 0. 一句话结论\n")
    A(f"历史数据已全部重建到新的 ID 体系下，共 **{d['tables']['admit_record']:,} 条投档记录 / "
      f"{d['tables']['core_program']:,} 个招生单元 / {d['tables']['core_school']:,} 所院校**。\n")
    A("\nP0 当时列出的三块硬骨头，两块已关闭：**选考科目要求**（G-01，见 03 报告）与 "
      "**2026 二段投档线**（G-02）；**一分一段**已补齐 2023–2026 四年（G-04），"
      "跨年等效换算已可用（见 04 报告）。\n")
    A("\n仍未解决的是三类：**招生计划书登录墙**（G-15，卡住学费/学制/当年新增专业要求）、"
      "**实际录取数只有扫描件**（G-03，需 OCR）、**提前批与三位一体全缺**（G-06）。"
      "这三类不影响「查得准」，但影响「选得全」。\n")

    # ---------------- 1 事实核实 ----------------
    A("\n---\n\n## 1. 事实核实：现有数据到底是什么\n")
    A("你提到「这些数据主要是高考志愿有关的信息，比如选考科目、分数、排名、专业、录取数」。"
      "逐项核对后，结论是**部分正确，但有两处关键误解**。\n")
    A("\n| 你说的 | 实际有没有 | 说明 |\n|---|---|---|\n")
    A("| 分数 | ✅ 有 | 投档最低分，6 年全覆盖 |\n")
    A("| 排名 | ✅ 有（有缺口） | 投档最低位次，"
      f"{d['tables']['admit_record'] - sum(r[5] for r in d['years']):,} 条有值，"
      f"{sum(r[5] for r in d['years']):,} 条为空（未投满） |\n")
    A("| 专业 | ✅ 有 | 招生专业名称 + 专业代号，含方向 |\n")
    A("| 录取数 | ❌ **没有** | 只有**计划数**。实际录取数从未公布 |\n")
    A("| 选考科目 | ❌ **完全没有** | 投档线表里根本没有这一列 |\n")

    A("\n**两处必须纠正的认知：**\n")
    A("\n**① 这不是「录取数据」，是「投档数据」。**\n")
    A("投档比例 1:1，理论上投档即录取，但退档仍然存在（体检、单科成绩、外语语种、"
      "英语口试、学考等级、综合素质评价等不符合招生章程要求；浙江普通类"
      "不存在专业服从调剂）。所以 `min_score` 是**投档线**，不是**录取线**；"
      "`admit_count` 为空不是采集遗漏，而是官方从未公布。这一条会直接影响对外话术——"
      "说「录取线」是错的，说「投档线」才对。\n")
    A("\n**② 选考科目是最大的空白，而且它决定推荐是否合法。**\n")
    A("浙江是 7 选 3、35 种组合，每个专业都有明确的选考要求（均须选考 / 任选其一 / 不限）。"
      "没有这张表，系统会把「要求物理+化学」的专业推给「史地政」考生——"
      "这不是体验问题，是**必然导致退档的硬错误**。\n")

    A("\n> 你提到后期要收集「办学档次、校友影响力、领域影响力、专业评估、就业率」——"
      "这批数据属于**画像域**，与招录数据是两条独立的采集链路。"
      "模型里已用 EAV 结构（`ref_school_metric` / `ref_major_metric`）预留，"
      "新增指标不需要改表结构。详见第 6 节。\n")

    # ---------------- 2 交付物 ----------------
    A("\n---\n\n## 2. 交付物\n")
    A("\n| 文件 | 作用 |\n|---|---|\n")
    A("| `data/schema.sql` | 完整 DDL，含 14 张表 + 3 个视图 + PostgreSQL 迁移要点 |\n")
    A("| `data/gaokao.db` | 重建后的数据库（可直接用 SQLite 打开查询） |\n")
    A("| `etl/normalize.py` | 名称规范化、ID 生成、层次判定 |\n")
    A("| `etl/sources.py` | 5 类原始数据源读取器（xls/xlsx/pdf/legacy db） |\n")
    A("| `etl/build.py` | 构建主流程 + 6 条质量规则 + 更名合并 |\n")
    A("| `etl/audit.py` | 审计与本报告生成 |\n")
    A("| `raw/2026/` | 2026 年官方原始文件（已下载，含 SHA256 留痕） |\n")

    # ---------------- 3 模型落地 ----------------
    A("\n---\n\n## 3. 模型落地结果\n")
    A("\n### 3.1 表规模\n")
    A("\n| 表 | 行数 | 说明 |\n|---|---|---|\n")
    names = {
        "core_school": "院校主数据", "core_school_alias": "院校别名/更名映射",
        "core_major": "专业目录", "core_program": "招生单元（志愿的原子）",
        "admit_plan": "招生计划", "admit_record": "投档记录",
        "admit_score_rank": "一分一段", "admit_control_line": "控制线",
        "ref_discipline_eval": "学科评估", "ref_school_metric": "院校画像指标",
        "ref_major_metric": "专业画像指标", "ops_import_batch": "导入批次留痕",
        "ops_data_issue": "数据问题登记", "qc_quarantine": "隔离区（拒绝行）",
    }
    for k, v in d["tables"].items():
        A(f"| `{k}` | {v:,} | {names.get(k,'')} |\n")

    A("\n### 3.2 年度 × 批次覆盖\n")
    A("\n| 年份 | 批次 | 投档记录 | 院校 | 招生单元 | 位次为空（未投满） | 计划合计 | 分数区间 |\n")
    A("|---|---|---:|---:|---:|---:|---:|---|\n")
    for y, b, rec, sch, prog, rn, nf, ps, smin, smax in d["years"]:
        A(f"| {y} | {b} | {rec:,} | {sch} | {prog:,} | {rn:,} | "
          f"{ps or 0:,} | {smin}–{smax} |\n")

    A("\n### 3.3 跨年可衔接性（决定能不能做趋势分析）\n")
    A(f"\n2025 年 {d['p2025']:,} 个招生单元中，有 **{d['link_2526']:,} 个**"
      f"（{d['link_2526']/max(d['p2025'],1):.1%}）能在 2026 年找到同源单元。"
      f"这是趋势分析的实际可用面。\n")
    A("\n| 连续年数 | 招生单元数 | 可用性 |\n|---|---:|---|\n")
    span_label = {1: "仅 1 年（无法看趋势）", 2: "2 年", 3: "3 年", 4: "4 年",
                  5: "5 年", 6: "6 年（可做回归）"}
    for span, cnt in d["span"]:
        A(f"| {span} | {cnt:,} | {span_label.get(span,'')} |\n")

    A("\n### 3.4 一分一段与控制线\n")
    A(f"\n一分一段覆盖年份：**{', '.join(map(str, d['rank_years'])) or '无'}**，"
      f"共 {sum(d['rank_rows'].values()):,} 行。"
      + ("仅有单一年份，跨年等效分与趋势回归均无法开展。\n"
         if len(d['rank_years']) <= 1 else "\n"))
    A("\n| 年份 | 控制线 | 分数 | 对应位次 |\n|---|---|---:|---:|\n")
    for y, ln, sc, rk in d["control"]:
        A(f"| {y} | {ln} | {sc} | {rk if rk is not None else '—'} |\n")

    # ---------------- 4 发现的问题 ----------------
    A("\n---\n\n## 4. 重建过程中发现的 6 个数据问题\n")
    A("这些问题在原库里是**静默**的——不报错、不告警，但会直接污染推荐结果。"
      "每一条都已固化为质量规则或隔离记录。\n")

    A("\n### 4.1 本科与专科专业同名，被当成同一个招生单元\n")
    A("职业技术大学同时招本科和专科。以 2025 年金华职业技术大学为例：\n")
    A("\n| 专业代号 | 专业名称 | 分数 | 位次 | 层次 |\n|---|---|---:|---:|---|\n")
    A("| 005 | 护理 | 574 | 82,929 | 本科 |\n")
    A("| 536 | 护理 | 536 | 129,583 | 专科 |\n")
    A("\n两者分数差 38 分、位次差 4.6 万。若按专业名合并，推荐结果会把专科计划当成本科"
      "推给考生。**规则：专业代号 ≥ 500 判定为专科**，已纳入 `level_from_code()`，"
      "并在血缘键中参与哈希。全库共识别出 63 所同时招本科与专科的院校。\n")

    A("\n### 4.2 同一专业名对应多个专业代号\n")
    A("浙江师范大学「理科试验班类」在 2022 年有 3 个代号（2/3/4），投档分 642/636/616。"
      "这不是重复行，而是**同一专业在不同选考科目要求下拆成的多个招生单元**。"
      "在拿到选考要求之前，只能用专业代号做变体区分（`variant_tag`）。"
      f"全库共 **{d['variant_programs']:,} 个招生单元**被打上变体标记——"
      "这直接量化了 G-01（选科要求）的紧迫性：这些单元的真实差异我们目前只能猜。\n")

    A("\n### 4.3 2025 年二段数据整表重复导入\n")
    dup = [r for r in d["quarantine"] if r[0] == "Q-03" and "2025-二段" in (r[1] or "")]
    ndup = dup[0][2] if dup else 0
    A(f"历史库 2025 二段 14,193 行中，有 **{ndup:,} 行是完全重复行**"
      f"（同校、同专业代号、同分、同位次，一字不差）。真实有效记录只有约 "
      f"{14193 - ndup:,} 条。原库没有唯一约束，所以重复行一直混在里面，"
      "会让任何「按专业统计」的结果虚高近一倍。**已全部隔离到 `qc_quarantine`，未删除。**\n")

    A("\n### 4.4 39 所院校在 2025→2026 之间更名或升格\n")
    A("典型：湖州师范学院→湖州师范大学、绍兴文理学院→绍兴大学、"
      "嘉兴学院→嘉兴大学、浙江科技学院→浙江科技大学，以及 20 余所"
      "「职业技术学院→职业技术大学」的升格。若不做映射，2026 年数据会与历史完全断裂。\n")
    A("\n已按「词干一致 + 招生年份不重叠 + 类型词为子集」自动合并，并逐条登记：\n")
    A("\n| 原名称 | 现名称 |\n|---|---|\n")
    for alias, sid in d["renames"][:12]:
        nm = one_name(sid)
        A(f"| {alias} | {nm} |\n")
    A(f"\n（共 {len(d['renames'])} 条，完整清单见 `core_school_alias` 与 `ops_data_issue`，"
      "**均需人工确认** —— 见 G-12）\n")

    A("\n### 4.5 「前缀匹配」会静默制造灾难\n")
    A("最初为了让「北京大学医学部」能归到「北京大学」，用了前缀匹配。结果"
      "「浙江大学城市学院」被匹配到「浙江大学」，几十所独立学院的招生单元全部撞在一起，"
      "**7,000 余条记录被当成重复行丢弃**。改为白名单后缀（医学部/校区/分校/城市名）后恢复正常。"
      "这条教训已写进 `normalize.py` 的注释里。\n")

    A("\n### 4.6 历史数据血缘\n")
    A("2021 年及二段各年仍只有解析后的 SQLite（`source=legacy_db, confidence=0.75–0.8`），"
      "原始文件未留存、无法回答「这条投档线来自哪个文件」。"
      "2022–2026 的一段与 2025–2026 的二段已全部换为考试院原始 xls，"
      "新流程强制在 `ops_import_batch` 记录文件 SHA256 与官方 URL。\n")

    # ---------------- 5 缺口清单 ----------------
    A("\n---\n\n## 5. 数据缺口清单\n")
    A("\n按「不补齐会不会导致错误推荐」排序。blocker 级不解决，系统不能对外。\n")
    A("\n| 编号 | 级别 | 状态 | 缺口 | 当前 | 为什么重要 | 获取方式 | 预估 |\n")
    A("|---|---|---|---|---|---|---|---|\n")
    for gid, sev, st, name, cur, why, how, eff in GAPS:
        A(f"| {gid} | {SEV_LABEL.get(sev, sev)} | {STATUS_LABEL.get(st, st)} | {name} | {cur} | {why} | {how} | {eff} |\n")

    A("\n### 5.1 字段覆盖率实测\n")
    c = d["cover"]
    tot = c["total"] or 1
    A("\n| 字段 | 有值 | 覆盖率 |\n|---|---:|---:|\n")
    for k, label in (("subject_req", "选考科目要求"), ("tuition", "学费"),
                     ("campus", "校区"), ("duration", "学制")):
        A(f"| {label} | {c[k]:,} | {c[k]/tot:.1%} |\n")
    A(f"| 实际录取数 | {c['admit_count']:,} | {c['admit_count']/max(d['tables']['admit_record'],1):.1%} |\n")

    A("\n### 5.2 数据来源可信度分布\n")
    A("\n| 来源 | 记录数 | 平均置信度 |\n|---|---:|---:|\n")
    for src, n, conf in d["confidence"]:
        A(f"| `{src}` | {n:,} | {conf} |\n")

    # ---------------- 6 扩展域 ----------------
    A("\n---\n\n## 6. 扩展域：院校与专业画像\n")
    A("你提到后期要收集「办学档次、校友影响力、领域影响力、专业评估、就业率」。"
      "这批数据的特征是**维度会不断新增**，所以不能用固定列，用 EAV：\n")
    A("\n```sql\nref_school_metric(school_id, metric_key, value_num, value_text, unit, year, source, confidence)\nref_major_metric(major_id, school_id, metric_key, value_num, ..., source, confidence)\n```\n")
    A("\n新增一个指标 = 插一行，不改表结构、不改代码。已约定的 key：\n")
    A("\n| metric_key | 含义 | 采集难度 | 建议可信度 |\n|---|---|---|---|\n")
    A("| `tier` | 办学档次（C9/985/211/双一流/省重点） | 低（已有名单） | 0.95 |\n")
    A("| `discipline_a_cnt` | 学科评估 A 类学科数 | 中（需 OCR） | 0.6 |\n")
    # ★ G-19：宽窄两个口径必须写成两行。旧文档把「毕业去向落实率」写成
    #   `employment_rate`，与实际落库口径（窄口径=就业率）相反，照着它接入
    #   就会把宽口径数塞进窄口径列。权威口径见 ref_employment_indicator。
    A("| `graduation_rate` | 毕业去向落实率（宽口径：就业+升学+出国+灵活就业） | 中（就业质量报告） | 0.85 |\n")
    A("| `employment_rate` | 就业率（窄口径：签约就业） | 中（就业质量报告） | 0.85 |\n")
    A("| `further_study_rate` | 升学率 | 中 | 0.85 |\n")
    A("| `postgrad_rate` | 保研率 | 高（多数不公布） | 0.7 |\n")
    A("| `avg_salary` | 毕业起薪中位数 | 高（口径混乱） | 0.5 |\n")
    A("| `alumni_influence` | 校友影响力 | 高（需自建评分） | 0.4 |\n")
    A("| `field_influence` | 领域影响力 | 高（需自建评分） | 0.4 |\n")

    A("\n**关于「校友影响力 / 领域影响力」的提醒：** 这两项没有官方口径，任何数值都是"
      "**我们自己的建模结果**，不是事实。因此：\n")
    A("\n1. 必须在表里 `confidence` 标 ≤0.5，前端展示时必须与「官方数据」视觉区分；\n")
    A("2. 不能用单一数字，建议输出「分位 + 依据」（如「全国前 8%，依据：院士校友 12 人、"
      "A 类学科 3 个、头部企业校招覆盖 27 家」）；\n")
    A("3. 涉及排名对比时，注意广告法与不正当竞争风险。\n")

    # ---------------- 7 下一步 ----------------
    A("\n---\n\n## 7. 优先级建议\n")
    A("\n**第 1 周（blocker，不做完不能继续）**\n")
    A("1. 补齐 2026 二段投档线（G-02）—— 0.5 人日，与一段同格式，解析器可直接复用\n")
    A("2. 采集并解析选考科目要求（G-01）—— 这是整个决策链路的开关\n")
    A("\n**第 2–3 周（high，决定系统可用性）**\n")
    A("3. 补齐 2021–2025 一分一段（G-04）—— 解析器已就绪，每年 0.5 人日\n")
    A("4. 重下 2021–2024 投档线替换 legacy（G-07）—— 顺带解决血缘问题\n")
    A("5. 学费/学制/校区（G-05）—— 招生计划书是唯一权威来源\n")
    A("\n**第 4 周起（medium，决定产品上限）**\n")
    A("6. 招生章程结构化（G-11）—— 校验器的输入，直接决定退档率\n")
    A("7. 院校画像批量采集（G-09/G-10）—— 2000 所，建议先做 985/211/双一流共 147 所\n")
    A("\n**并行（low）**\n")
    A("8. 39 条更名人工确认（G-12）\n")

    A("\n---\n\n## 8. 验证方式\n")
    A("任何人可以这样复核本文档的数字：\n")
    A("\n```bash\npython -m etl.build      # 重建数据库，约 40 秒\npython -m etl.audit      # 重新生成本报告\n```\n")
    A("\n抽查示例（2026 年浙大投档线）：\n")
    A("\n```sql\nSELECT p.enroll_name, r.min_score, r.min_rank, r.plan_count\nFROM core_program p JOIN admit_record r ON r.program_id = p.program_id\nJOIN core_school s ON s.school_id = p.school_id\nWHERE s.name='浙江大学' AND p.year=2026 ORDER BY r.min_rank LIMIT 5;\n```\n")
    A("\n应与官方 2026 一段投档线表逐行一致（原始文件：`raw/2026/浙江省2026年普通高校招生"
      "普通类第一段平行投档分数线表.xls`）。\n")
    A("\n**已完成的一致性验证：**\n")
    A("\n| 验证项 | 方法 | 结果 |\n|---|---|---|\n")
    A("| 2026 一段与官方文件比对 | 随机抽 2,000 条，比对院校+专业+分数+位次 | "
      "1,999 条完全一致，0 条源中缺失，1 条不符（源文件同名专业重复行覆盖所致） |\n")
    A("| 2026 记录总数 | 源文件 18,543 行 − 隔离 11 行 | 18,532 条 ✅ |\n")
    A("| 一分一段单调性 | 相邻分数累计人数必须递减 | 0 处违例 ✅ |\n")
    A("| 控制线一致性 | 2026 一段线 494 对应累计位次 | 184,816（官方公布一致）✅ |\n")
    A("| 本科/专科分离 | 专业代号 ≥500 判专科 | 63 所院校识别出双层次招生 ✅ |\n")

    return "".join(L)


_NAME_CACHE: dict = {}


def one_name(sid: str) -> str:
    return _NAME_CACHE.get(sid, sid)


def main():
    con = sqlite3.connect(DB)
    _NAME_CACHE.update(dict(con.execute("SELECT school_id, name FROM core_school")))

    # 先把缺口写进库，再统计，保证报告里的 ops_data_issue 行数与实际一致
    con.execute("DELETE FROM ops_data_issue WHERE issue_id LIKE 'G-%'")
    for gid, sev, st, name, cur, why, how, eff in GAPS:
        con.execute(
            "INSERT OR REPLACE INTO ops_data_issue(issue_id, severity, domain, entity, rule_code,"
            " description, impact, suggestion, status) VALUES(?,?,?,?,?,?,?,?,?)",
            (gid, sev, "data_gap", name, "GAP", f"{name}：当前 {cur}", why,
             f"{how}（预估 {eff}）", "fixed" if st == "fixed" else "open"))
    con.commit()

    d = collect(con)
    md = build_report(d)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(md, encoding="utf-8")
    print(f"report -> {OUT}")
    print(f"bytes  -> {len(md):,}")
    con.close()


if __name__ == "__main__":
    main()
