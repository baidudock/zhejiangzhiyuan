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

# ---------------------------------------------------------------------------
# 7. G-19b 增量导入前的抽取缺陷（2026-12-10，8 条）
#    每一条都对应一份真实报告，错误值曾准备写进 ref_employment_metric。
# ---------------------------------------------------------------------------

# 7a 「学校…届毕业生 95.63%，本科…95.24%，研究生…96.40%」
#     整体值要保住，分项不能冒充整体（浙工商 2023）。
scope_list = ("学校2023届毕业生毕业去向落实率为95.63%，本科毕业生毕业去向落实率为"
              "95.24%，毕业研究生毕业去向落实率为96.40%。")
g8 = cands(scope_list, "浙江工商大学", 2023)
ok(any(x["metric_code"] == "graduation_rate" and x["level_scope"] == "全体"
       and x["value"] == 95.63 for x in g8),
   f"并列分项前的全校值 95.63 必须保留（实得 {[(x['level_scope'], x['value']) for x in g8]}）")
ok(not any(x["metric_code"] == "graduation_rate" and x["level_scope"] == "全体"
           and x["value"] in (95.24, 96.40) for x in g8),
   "本科/研究生分项不得标成全体")

# 7b 「全校平均就业率为92.91%」是全口径，不能因同句有分项被丢（浙工大 2023）。
whole_avg = ("截至2023年12月，我校博士研究生就业率98.92%；硕士研究生就业率95.84%；"
             "普通本科毕业生就业率90.31%；全校平均就业率为92.91%。")
g9 = cands(whole_avg, "浙江工业大学", 2023)
ok(any(x["metric_code"] == "employment_rate" and x["level_scope"] == "全体"
       and x["value"] == 92.91 for x in g9),
   f"「全校平均就业率」必须落全体（实得 {[(x['level_scope'], x['value']) for x in g9]}）")

# 7c 「落实率最高，达95.91%」是某单位最高值，不是全校（宁诺 2024）。
top_rate = "毕业去向落实率最高，达95.91%。升学的毕业生攻读的专业涵盖金融、数据科技等。"
g10 = cands(top_rate, "宁波诺丁汉大学", 2024)
ok(not any(x["metric_code"] == "graduation_rate" and x["value"] == 95.91
           for x in g10), "「最高，达」的极值不落候选")

# 7d 出国率分母陷阱：占「留学人数」的比例是去向结构，不是出国率（浙传 2024）。
overseas_structure = ("我校共有245人被全球排名前100的知名大学录取，占出国（境）留学人数的"
                      "47.57%；有90人被全球排名101-200的知名大学录取，占出国（境）"
                      "留学人数的17.48%。")
g11 = cands(overseas_structure, "浙江传媒学院", 2024)
ok(not any(x["metric_code"] == "overseas_study_rate" for x in g11),
   f"「占留学人数」的结构比不落出国率（实得 {[(x['metric_code'], x['value']) for x in g11]}）")

# 7e 趋势下限变体「始终保持在6.47%及以上」（嘉兴南湖 2025）。
trend2 = ("近三届毕业生境内升学率持续增长、稳中有升，始终保持在6.47%及以上。")
g12 = cands(trend2, "嘉兴南湖学院", 2025)
ok(not any(x["metric_code"] == "further_study_rate" and x["value"] == 6.47
           for x in g12), "「保持在…及以上」的趋势下限不落候选")

# 7f 约数「稳定在94%左右」（嘉兴南湖 2025）。
approx = "近年来毕业生初次毕业去向落实率稳定在94%左右，工科专业毕业去向落实率达98%以上。"
g13 = cands(approx, "嘉兴南湖学院", 2025)
ok(not any(x["metric_code"] == "graduation_rate" and x["value"] == 94.0
           for x in g13), "「稳定在…左右」的约数不落候选")

# 7g 届次错配：正文引用往届值（温医大 2023 报告里的 2022 届 51.94）。
prev_year = "学校2022届毕业生升学率为51.94%，高出浙江省本科院校平均升学率30个百分点。"
g14 = cands(prev_year, "温州医科大学", 2023)
ok(not any(x["metric_code"] == "further_study_rate" and x["value"] == 51.94
           for x in g14), "正文提到的往届届次与报告年份不符时不落候选")

# 7h 「继续深造比例」含出国，与 further_study_rate（境内升学）口径不符（湖州学院 2025）。
with_overseas = ("学校2025届毕业生中，共有252人选择继续深造，继续深造比例为11.28%。"
                 "（一）国内升学学校2025届毕业生中，共有226人选择国内升学深造，升学率为10.11%。")
g15 = cands(with_overseas, "湖州学院", 2025)
ok(not any(x["metric_code"] == "further_study_rate" and x["value"] == 11.28
           for x in g15),
   "「继续深造比例」（含出国）不落升学率")
ok(any(x["metric_code"] == "further_study_rate" and x["value"] == 10.11
       for x in g15), "国内升学率 10.11 仍抽取")

# ---------------------------------------------------------------------------
# 8. 浙江传媒 2023 恢复轮暴露的四处错标（2026-12-10，踩坑 #82）
# ---------------------------------------------------------------------------
# 8a 「本专科毕业生」≠「专科毕业生」：3385 人的合计被标成 7 人的专科。
zjcm_all = ("截止2023年12月28日，我校2023届本专科毕业生总人数3385人，"
            "就业人数3233人，毕业去向落实率95.51%。")
g16 = cands(zjcm_all, "浙江传媒学院", 2023)
ok(not any(x["metric_code"] == "graduation_rate"
           and x["value"] == 95.51 for x in g16),
   "「本专科毕业生 95.51%」不落候选（词表无此档，不与全校值撞唯一键）")

# 8b 枚举完各学历人数后的泛化总结也是全体，不是最后枚举的那一项。
zjcm_sum = ("我校2023届毕业生共3585人，其中：研究生200人，本科生3378人，"
            "专科生7人。毕业生毕业去向落实率为95.65%。")
g17 = cands(zjcm_sum, "浙江传媒学院", 2023)
ok(not any(x["metric_code"] == "graduation_rate"
           and x["value"] == 95.65 and x["level_scope"] == "专科生" for x in g17),
   "枚举后的「毕业生落实率95.65%」不误标为专科生")

# 8c 分母是「省内就业人数」的城市分布不是留浙占比。
zjcm_city = ("浙江省内就业的1326人中有1066人在杭州市就业，"
             "占浙江省内就业人数的80.39%。")
g18 = cands(zjcm_city, "浙江传媒学院", 2023)
ok(not any(x["metric_code"] == "region_zhejiang_share"
           and x["value"] == 80.39 for x in g18),
   "「占省内就业人数的80.39%」（杭州占省内）不落留浙占比")

# 正当分母仍能抽到（占直接就业人数）。
zjcm_ok = ("1326人在浙江省内就业，占直接就业人数的53.62%。")
g19 = cands(zjcm_ok, "浙江传媒学院", 2023)
ok(any(x["metric_code"] == "region_zhejiang_share"
       and x["value"] == 53.62 for x in g19),
   "「占直接就业人数的53.62%」仍正常抽取（守卫不过度）")

# 8d 薪资引用往届调查：相距 120 字也要拒。
zjcm_salary = ("我校2023届毕业生就业创业基本情况。根据2023年12月浙江省教育评估院"
               "发布的“2022届和2020届（三年后）浙江省高校毕业生职业发展状况及人才培养"
               "质量调查报告”显示:用人单位对毕业生满意度99.66分，月收入7254.97元。")
g20 = cands(zjcm_salary, "浙江传媒学院", 2023)
ok(not any(x["metric_code"] == "avg_monthly_salary"
           and x["value"] == 7254.97 for x in g20),
   "引用 2022/2020 届调查的月薪不挂到 2023 届")


# ---------------------------------------------------------------------------
# 8e 专业级抽取器的四个「静默错」修复（2026-12-11 P0）
#    这些错都不会抛异常，只会让数据变少或变错，所以必须钉住。
# ---------------------------------------------------------------------------
import major_employment_extract as M  # noqa: E402

# (1) 章节号正则误伤纯百分比 -> 整表提前关闭。
#     温州大学 2023 表3-2（专业相关度）只抽出前 10 行，后 24 行全丢。
ok(not M.is_block_end("66.67%"), "裸百分比不当章节标题（否则整表被截断）")
ok(not M.is_block_end("100.00%"), "坐标轴刻度不当章节标题")
ok(M.is_block_end("1. 就业基本情况"), "「1. 标题」仍是章节标题")
ok(M.is_block_end("（二）就业质量"), "「（二）标题」仍是章节标题")

# (2) 名字被空格切断 -> 前半截丢、后半截变成假专业。
merged = M.merge_split_names(["服装与服饰设计(服装设计、服装", "展示设计、鞋靴设计)"])
ok(merged == ["服装与服饰设计(服装设计、服装展示设计、鞋靴设计)"],
   f"括号未闭合时把折行后半截拼回（得到 {merged}）")
merged2 = M.merge_split_names(["机械设计制造及其自动化", "（工艺装备自动化技术-高职合作）"])
ok(merged2 == ["机械设计制造及其自动化（工艺装备自动化技术-高职合作）"],
   "16 字括号段也要拼回（旧上限 14 会造出「（工艺装备...）」假专业）")

# (3) 「毕业去向分布」是 6 列构成表，首个百分比不是落实率。
dist_lines = [
    "表1- 5 2023届各专业毕业生毕业去向分布",
    "专业",
    "协议和合同 就业 升学 自主 创业 灵活 就业 暂不 就业 待就业",
    "软件技术 48.86%",
    "49.62%",
]
ok(M.is_distribution_table(dist_lines, 0), "构成表（6 列去向）被判为分布表")
rate_lines = [
    "表1- 6 2023届各专业毕业去向落实率分布",
    "专业",
    "毕业人数",
    "就业人数",
    "落实率",
    "软件技术 76 76 100.00%",
]
ok(not M.is_distribution_table(rate_lines, 0),
   "带「落实率」的率表不当分布表（否则整校归零）")
prose_lines = [
    "表1- 7 2023届各专业毕业去向及落实率分布",
    "学校毕业生分为协议和合同就业、升学、自主创业、灵活就业、暂不就业、待就业六类。",
]
ok(not M.is_distribution_table(prose_lines, 0),
   "叙述句里的六个分项词不触发分布表判定")

# (4) 端到端：双栏版式（一行四格：专业|相关度|专业|相关度）必须全抽到。
two_col = """表3- 2  2023 届各专业本科毕业生专业相关度分布
专业
相关度
专业
相关度 金融工程 100.00%
土木工程 86.84%
物理学(师范) 100.00%
66.67%
72.86%
专业
相关度
专业
相关度 汉语言文学(师范) 98.25%
市场营销 80.00%
"""
rows_tc, _, _ = M.parse_file(two_col)
got_tc = {r["major"]: r["value"] for r in rows_tc if r.get("metric") == "major_relatedness"}
ok(got_tc.get("金融工程") == 100.0 and got_tc.get("土木工程") == 86.84,
   "双栏表前半段抽到")
ok(got_tc.get("汉语言文学(师范)") == 98.25,
   "双栏表跨图表标签后的后半段也抽到（表头重复不中断）")
ok(not any(m.startswith(("(", "（")) for m in got_tc),
   "不产生「以括号开头」的假专业")

# (5) 表号与表题被 PDF 断成两行（`表1- 3` / `2023 届…落实率分布`）。
#     旧实现只看到表号行，`"专业" not in "表1- 3"` 成立 → 整表按 no_profile 丢掉。
#     温州理工 2023 丢 16 张、浙工商 2024 丢 6 张、浙水院 2024 丢 7 张。
ok(bool(M.CAPTION_NUM_ONLY.match("表1- 3")) and
   not M.CAPTION_NUM_ONLY.match("表1- 3 2023届各专业落实率分布"),
   "CAPTION_NUM_ONLY 只认「纯表号」行")
split_caption = """表1- 3
2023 届各学院及专业毕业生毕业去向落实率分布
学院
专业
毕业人数
落实人数
毕业去向落实率
文学与传媒学院 广告学 68 68 100.00%
汉语言文学 347 335 96.54%
"""
rows_sp, _, diag_sp = M.parse_file(split_caption)
got_sp = {r["major"]: r["value"] for r in rows_sp}
ok(got_sp.get("广告学") == 100.0 and got_sp.get("汉语言文学") == 96.54,
   f"表号与表题分两行仍能整表抽出（得到 {got_sp}）")
ok(diag_sp.get("caption_joined") == 1,
   f"caption_joined 计数为 1（得到 {diag_sp.get('caption_joined')}）")

print(f"PASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
