"""G-19 就业指标抽取回归：口径守卫 + 学历作用域 + 表行压平。

背景：
  - G-19a 已经处理「宽窄口径混用」「分布表末列当落实率」「修饰词就业率」；
  - 本轮（2026-12-10）新增两类静默错误：
      ① 百分比列序列被压平成一行，标签属于列名而不是这一格；
      ② level_scope 缺「博士生」，且「总体」无条件压过学历词。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import employment_report_import as E  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", name)


def cands(text: str, school: str = "测试校", year: int = 2024) -> list[dict]:
    out: list[dict] = []
    E.extract_candidates(text, {"school": school, "title": "测试报告", "url": ""},
                         year, "unit-test", "测试报告", out)
    return out


# ---------------------------------------------------------------------------
# 1. 表行压平守卫：值后面紧跟另一个百分数 → 不能当单值指标
# ---------------------------------------------------------------------------
ok(E.bad_context("employment_rate", "", "", "%89.00%92.70%") is True,
   "并列百分数串被拦（表行压平）")
ok(E.bad_context("graduation_rate", "", "", "%和78.1%") is True,
   "「分别为X%和Y%」被拦（取错口径）")
ok(E.bad_context("graduation_rate", "", "", "%,升学率为78.1%") is False,
   "带自身标签的正当并列不误拦")
ok(E.bad_context("employment_rate", "", "", "%,与去年同期基本持平") is False,
   "普通句读不误拦")

# 温州肯恩 2024 的表行：曾经抽成「全体 90.94」「本科生 92.59」
flat_row = ("与设计学院合计人数34210013781660学院人数比例51.82%15.15%"
            "20.76%12.27%100.00%就业率90.94%89.00%92.70%87.65%90.61%")
g = cands(flat_row, "温州肯恩大学")
ok(all(not (x["metric_code"] == "employment_rate"
            and x["value"] in (90.94, 89.0, 92.7, 87.65)) for x in g),
   f"表行里的分学院就业率不落候选（实得 {[(x['value'], x['level_scope']) for x in g]}）")

# 正文直述仍然要保留
prose = ("截止到2024年12月31日,2024届本科毕业生就毕业去向的回复率为100%,"
         "就业率达90.61%,与去年同期基本持平。")
g2 = cands(prose, "温州肯恩大学")
ok(any(x["metric_code"] == "employment_rate" and x["value"] == 90.61
       for x in g2), "正文里的单值就业率仍然抽取")

# ---------------------------------------------------------------------------
# 2. 分组率守卫：生源地 / 民族分组不是全校指标
# ---------------------------------------------------------------------------
grouped = ("2023届毕业生中，来自东部和中部地区的毕业生就业率基本持平，"
           "分别为93.40%和93.78%，西部地区生源的毕业生就业率为87.58%。")
g3 = cands(grouped, "浙江工业大学")
ok(not any(x["metric_code"] == "employment_rate" for x in g3),
   f"生源地分组就业率不落候选（实得 {[x['value'] for x in g3]}）")

ethnic = ("2023届总体毕业生中，汉族、少数民族毕业去向落实率分别为92.46%、91.81%。"
          "本科毕业生中，汉族、少数民族毕业去向落实率分别为92.70%、91.46%。")
g4 = cands(ethnic, "嘉兴大学")
ok(not any(x["metric_code"] == "graduation_rate" and x["value"] == 92.7
           for x in g4), "民族分组落实率不落候选")

college_rank = ("学校2025届本科毕业生中，毕业去向落实率较高的学院是"
                "艺术学院（97.76%）、东方语言学院（96.71%）。")
g4b = cands(college_rank, "浙江越秀外国语学院", 2025)
ok(not any(x["metric_code"] == "graduation_rate" and x["value"] == 97.76
           for x in g4b), "学院排名里的落实率不落候选")

class_rank = ("普本升学率近10.00%，特色班成电班升学率高达46.88%。")
g4c = cands(class_rank, "杭州电子科技大学信息工程学院", 2024)
ok(not any(x["metric_code"] == "further_study_rate" and x["value"] == 46.88
           for x in g4c), "特色班升学率不落候选")
ok(any(x["metric_code"] == "further_study_rate" and x["value"] == 10.0
       and x["level_scope"] == "本科生" for x in g4c),
   "普本升学率仍抽取且归本科生")

trend = ("多年来毕业生初次去向落实率均保持在98%以上，"
         "近三届毕业生在省内就业的比例均在94.04%及以上。")
g4d = cands(trend, "杭州职业技术学院", 2023)
ok(not any(x["metric_code"] in ("graduation_rate", "region_zhejiang_share")
           and x["value"] in (98.0, 94.04) for x in g4d),
   f"「均保持/均在…以上」的趋势下限不落候选（实得 {[x['value'] for x in g4d]}）")

# ---------------------------------------------------------------------------
# 3. level_scope：博士生必须单独成词
# ---------------------------------------------------------------------------
ok(E.level_scope("•去向分布：30.77%继续升学，69.23%直接工作。博士生", len("•去向分布：30.77%继续升学，69.23%直接工作。博士生"))
   == "博士生", "博士生就业率不再被判成全体")
ok(E.level_scope("硕士毕业生落实毕业去向人数为62人", len("硕士毕业生落实毕业去向人数为62人")) == "硕士生",
   "硕士毕业生仍判硕士生")
ok(E.level_scope("普本升学率近", len("普本升学率近")) == "本科生",
   "「普本」归本科生口径")
ok(E.level_scope("2023届毕业研究生就业情况", len("2023届毕业研究生就业情况")) == "研究生",
   "毕业研究生仍判研究生")

# ---------------------------------------------------------------------------
# 4. 「总体」只在同句里没有学历词时才压过学历词
# ---------------------------------------------------------------------------
ok(E.level_scope("境内高考统招本科毕业生去向分析总体去向落实率：", len("境内高考统招本科毕业生去向分析总体去向落实率："))
   == "本科生", "「本科毕业生…总体」是本科内部总体")
ok(E.level_scope("2024届毕业生共计2625人，其中本科生1837人。总体", len("2024届毕业生共计2625人，其中本科生1837人。总体"))
   == "全体", "跨句的「总体」仍是全体")
ok(E.level_scope("总体就业率", len("总体就业率")) == "全体", "裸「总体」判全体")
hdu_total = ("我校24届毕业生6389人（本科毕业生4096人、硕士毕业生2248人、"
             "博士研究生45人）总体就业去向落实率为")
ok(E.level_scope(hdu_total, len(hdu_total)) == "全体",
   "列举完学历构成后的「总体」是全口径，不是博士生")
wmu_total = ("硕士毕业生1973人，博士毕业生125人。数据来源：浙江省高校毕业生就业管理系统"
             "毕业生毕业去向分布学校2024届毕业生毕业去向落实率为")
ok(E.level_scope(wmu_total, len(wmu_total)) == "全体",
   "「学校2024届毕业生…落实率」是全口径，不被前面的博士人数带偏")

# ---------------------------------------------------------------------------
# 5. 图片型 PDF 的 OCR 文本必须真的落盘且有内容
# ---------------------------------------------------------------------------
ocr_txt = (ROOT / "data" / "employment" / "reports"
           / "温州肯恩大学_2024_f2443097.txt")
if ocr_txt.exists():
    t = ocr_txt.read_text(encoding="utf-8")
    flat = re.sub(r"\s+", "", t)
    ok(len(flat) >= 200, f"温州肯恩 2024 OCR 文本非空（{len(flat)} 字）")
    g5 = cands(t, "温州肯恩大学", 2024)
    ok(any(x["metric_code"] == "employment_rate" and x["value"] == 90.61
           for x in g5), "OCR 文本里的本科就业率 90.61 可抽取")
    ok(not any(x["metric_code"] == "further_study_rate" and x["value"] == 92.7
               for x in g5), "OCR 文本里被错配的升学率 92.7 被拦下")

# ---------------------------------------------------------------------------
# 6. 「省内就业城市」是市内分项，不是全省占比
# ---------------------------------------------------------------------------
city_breakdown = ("就业区域分布：学校2025届毕业生主要选择在浙江省内就业（82.55%），"
                  "服务地方经济发展。省内就业城市：在省内就业的毕业生主要流向了"
                  "湖州市（28.82%），其次是杭州市（24.87%）。")
g6 = cands(city_breakdown, "湖州学院", 2025)
ok(any(x["metric_code"] == "region_zhejiang_share" and x["value"] == 82.55
       for x in g6), "省内总体占比仍抽取")
ok(not any(x["metric_code"] == "region_zhejiang_share"
           and x["value"] in (28.82, 24.87) for x in g6),
   f"省内就业城市分项不落候选（实得 {[x['value'] for x in g6]}）")

within_province = ("在浙江省内，就业地域呈现核心城市集聚态势：留温（温州）比例最高，"
                   "占省内就业总数的36.84%，其次为杭州（22.81%）与宁波（19.30%）。")
g7 = cands(within_province, "温州肯恩大学", 2025)
ok(not any(x["metric_code"] == "region_zhejiang_share" and x["value"] == 36.84
           for x in g7),
   f"「占省内就业总数」分项不落候选（实得 {[x['value'] for x in g7]}）")

print(f"PASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
