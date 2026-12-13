"""G-06 兜底采集回归：正文直述 + 图片/PDF 附件发现 + 不造数。

关键防线：比例表述（1:7、6倍）绝不能被当成计划数；
不合法 OCR 行不得落库（BB59）。
"""
from __future__ import annotations

import io
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import g06_ocr_collect as h  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", name)


# 1. 正文直述：四个专业四个数字
text = ("第四章 招生计划与报名办法 第十二条 招生计划：面向浙江省招生，其中"
        "小学教育（师范）专业70名、学前教育（师范）专业60名、"
        "特殊教育（师范）专业30名、护理学专业160名，在普通类提前录取。")
got = h.parse_prose_plan(text)
ok(len(got) == 4, "prose 4 majors")
ok([x["plan_count"] for x in got] == [70, 60, 30, 160], "prose counts")
ok(got[0]["major_name"] == "小学教育（师范）", "prose major name")

# 2. 比例/倍数表述不能当计划数
noise = ("招生计划数1:1划定校内投档基准线；按招生计划数1：7的比例确定名单；"
         "不超过分专业招生计划数的6倍；录取人数控制在填报人数的85%以内。")
ok(h.parse_prose_plan(noise) == [], "ratio prose not a plan")
ok(h.parse_prose_plan("没有招生计划字段，只有一句 blah。") == [], "no plan field")

# 3. 缺数字或超界不落
half = "招生计划：其中小学教育专业0名、护理学专业3000名、自动化专业18名。"
got = h.parse_prose_plan(half)
ok(len(got) == 1 and got[0]["major_name"] == "自动化", "prose zero/out-of-range dropped")

# 4. 附件发现：PDF 优先，模板图排除，相对路径补全
html = """
<a href="/_upload/a.pdf">章程附件</a>
<img src="/images/logo.png"><img src="/_upload/plan.png">
<img data-src="https://other.cn/t/plan.jpg">
<script>var x="&lt;img src=\\"\\/u\\/wechat.jpg\\"&gt;";</script>
"""
atts = h.discover_attachments(html, "https://zs.example.cn/art/1.htm")
urls = [u for u, k in atts]
ok(any(u.endswith("a.pdf") and k == "pdf" for u, k in atts), "pdf discovered")
ok(any(u.endswith("plan.png") for u in urls), "image discovered")
ok(not any("logo" in u for u in urls), "logo excluded")
ok(atts[0][1] == "pdf", "pdf ranked first")

# 5. JS 转义串里的图片（微信公众号正文）
js = '<p>\\u003cimg data-src=\\"https:\\/\\/mmbiz.cn\\/plan.png\\"\\u003e</p>'
atts = h.discover_attachments(js, "https://mp.weixin.qq.com/s/abc", js_escaped=True)
ok(any("mmbiz.cn/plan.png" in u for u, _ in atts), "js escaped image discovered")

# 6. 图片尺寸门槛：474×342 的官方原图必须放行，20×20 图标挡掉
from PIL import Image
buf = io.BytesIO(); Image.new("RGB", (474, 342), "white").save(buf, format="PNG")
ok(h._is_plan_image(None, buf.getvalue(), "img"), "474x342 original accepted")
buf2 = io.BytesIO(); Image.new("RGB", (20, 20), "white").save(buf2, format="PNG")
ok(not h._is_plan_image(None, buf2.getvalue(), "img"), "20x20 icon rejected")
ok(not h._is_plan_image(None, b"not a pdf", "pdf"), "fake pdf rejected")

# 7. clean_items：plan_count 缺失/0 全丢，重复专业只留一条
raw = [
    {"major_name": "计算机科学与技术", "plan_count": 10, "subject_req": "物理和化学"},
    {"major_name": "计算机科学与技术", "plan_count": 11},
    {"major_name": "会计学", "plan_count": None},
    {"major_name": "英语", "plan_count": 0},
    {"major_name": "合计", "plan_count": 99},
]
clean = h.clean_items(raw, "https://zs.example.cn", "plan.png", "ocr")
# 去重后剩 计算机 / 会计学(None 占位待补) / 英语(0 丢弃) / 合计(丢)
ok(len(clean) == 2 and clean[0]["plan_count"] == 10,
   "clean_items dedupe + keep placeholder")
ok(clean[1]["major_name"] == "会计学" and clean[1]["plan_count"] is None,
   "clean_items keeps None placeholder for column_repair")
ok(all(x["major_name"] != "合计" for x in clean), "clean_items drops total row")
ok("plan.png" in clean[0]["raw_snippet"], "clean_items keeps evidence")

# 8. 真实缓存源：杭州师范 2024/2025 正文直述
import sqlite3
sys.path.insert(0, str(ROOT / "etl"))
import g06_plan_collect as g
con = sqlite3.connect(ROOT / "data" / "gaokao.db")
for sid in (72, 42):
    lp = con.execute("SELECT local_path FROM g06_plan_source WHERE source_id=?", (sid,)).fetchone()[0]
    plain = re.sub(r"\s+", " ", g.decode_raw(Path(lp).read_bytes()))
    items = h.parse_prose_plan(plain)
    ok(len(items) == 4, f"real hznu {sid} 4 majors")
    ok(sum(x["plan_count"] for x in items) == 320, f"real hznu {sid} total 320")

# 9. 真实源：湖州学院 PDF 附件能发现；模板/二维码不被误认
for sid in (81, 51):
    url, lp = con.execute("SELECT charter_url,local_path FROM g06_plan_source WHERE source_id=?",
                          (sid,)).fetchone()
    atts = h.discover_attachments(g.decode_raw(Path(lp).read_bytes()), url)
    ok(any(k == "pdf" for _, k in atts), f"huzhou {sid} pdf discovered")

# 10. 浙江海洋型：表头被 OCR 切成「招生计 | 划数」，简表兜底仍须抽到 110 人
zou_rows = [
    ["专业名称", "招生计", "划数", "选考科目要求", "（元/学年）", "学费参考", "就读校区"],
    ["海洋科学", "10", "物理，化学（2门科目考生", "均须选考方可报考）", "5500"],
    ["水产养殖学", "10", "物理，化学（2门科目考生", "均须选考方可报考）", "5000"],
    ["船舶与海洋工程", "15", "物理，化学（2门科目考生", "均须选考方可报考）", "5500"],
    ["数学与应用数学", "（师范）", "15", "物理，化学（2门科目考生", "均须选考方可报考）", "4800"],
    ["物理学（师范）", "10", "物理，化学（2门科目考生", "均须选考方可报考）", "4800"],
    ["历史学（师范）", "10", "历史(1门科目考生必须选", "考方可报考)", "4800"],
    ["小学教育（师范）", "30", "不提科目要求", "4800"],
    ["英语（师范）", "10", "不提科目要求", "4800"],
    ["注：每位考生只能选报其中一个专业，专业之间均不予兼报。"],
]
got = h.parse_major_plan_rows(zou_rows)
ok(len(got) == 8, "zou simple table 8 majors")
ok(sum(x["plan_count"] for x in got) == 110, "zou total 110 matches charter")
ok(got[3]["major_name"] == "数学与应用数学（师范）", "zou split major joined")

# 11. 浙江警察型：按地市矩阵取「总计」列，合计必须回到官方 1050
police_rows = [
    ["地市", "总计", "杭州", "宁波", "温州", "湖州", "嘉兴", "绍兴", "金华"],
    ["人数"],
    ["1050", "150", "120", "142", "57", "96", "61", "88", "55"],
    ["批次", "总计"],
    ["1050", "668", "157", "127", "23", "102", "18", "121", "21"],
    ["治安学", "165", "143", "22", "22", "18", "21", "14", "10"],
    ["侦查学", "165", "145", "20", "22", "18", "21", "14", "10"],
    ["涉外警务", "80", "60", "20"],
    ["经济犯罪侦查", "90", "76", "14", "12", "10", "12", "00"],
    ["普通类提前", "警务指挥与战术", "60", "52", "00"],
    ["刑事科学技术", "120", "102", "18", "16", "12", "16", "11", "10"],
    ["（智能交通方向）", "交通管理工程", "140", "120", "20", "19", "15", "17", "12"],
    ["网络安全与执法", "150", "127", "23", "19", "16", "18", "00", "13"],
    ["（数据警务技术方向）", "网络安全与执法", "80", "89", "12"],
    ["注：2024年面向浙江省生源共招生1050人，全部为公安专业。"],
]
got = h.parse_city_matrix(police_rows)
ok(len(got) == 9, "police 9 majors")
ok(sum(x["plan_count"] for x in got) == 1050, "police total 1050 matches charter")
ok(any(x["major_name"] == "警务指挥与战术" for x in got), "police merged-cell major")
ok(any(x["major_name"] == "交通管理工程（智能交通方向）" for x in got),
   "police direction joined")

# 12. PDF 文本层直读（湖州学院）：比渲染 OCR 更准，且带选考科目
import tempfile
pdf_text = (
    "2024 年招生计划总数30 人，具体招生计划如下：\n"
    "招生专业\n招生计划\n选考科目要求\n"
    "计算机科学与技术\n10\n物理,化学（2 门科目考生均须选考方可报考）\n"
    "电子信息工程\n10\n物理,化学（2 门科目考生均须选考方可报考）\n"
    "软件工程\n10\n物理,化学（2 门科目考生均须选考方可报考）\n"
    "第十五条\n报名条件\n"
)
class _FakePage:
    def get_text(self): return pdf_text
class _FakeDoc:
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def __iter__(self): return iter([_FakePage()])
    def close(self): pass
import fitz as _fitz
old_open = _fitz.open
_fitz.open = lambda *a, **k: _FakeDoc()
try:
    items = h.parse_pdf_text_plan(Path("dummy.pdf"))
finally:
    _fitz.open = old_open
ok(len(items) == 3, "pdf text layer 3 majors")
ok(sum(x["plan_count"] for x in items) == 30, "pdf text total 30")
ok(items[0]["subject_req"] and "物理" in items[0]["subject_req"], "pdf text subject")

# 13. 总量对账闸门：OCR 静默漏行必须拦下，不能把半张表当全表
ok(h.official_total("学校三位一体招生面向浙江省招生，总计划数450名。具体如下表：") == 450,
   "official_total 总计划数")
ok(h.official_total("招生总计划数为 115人。具体如下表：") == 115,
   "official_total 招生总计划数")
ok(h.official_total("2024年国科大计划在浙江省通过“三位一体”方式招收39人。") == 39,
   "official_total 招收N人")
ok(h.official_total("本章程没有任何总量表述。") is None, "official_total 无总量返回 None")

half = [{"major_name": "计算机类", "plan_count": 40},
        {"major_name": "自动化", "plan_count": 35},
        {"major_name": "材料科学与工程", "plan_count": 15}]
ok(h.reconcile(half, 450) == (False, "合计 90 < 官方总量 450（缺 360 人，判定抽取不完整）"),
   "reconcile 偏小必须拒绝")
ok(h.reconcile(half, 90)[0] is True, "reconcile 相等通过")
ok(h.reconcile(half, 60)[0] is False, "reconcile 偏大拒绝")
ok(h.reconcile(half, None)[0] is True, "reconcile 无总量但有值放行")
# ★ 无官方总量 ≠ 可以放行空结果（杭电 2026 的漏洞）：
#   一行都没抽出来时必须拒绝，否则「抽取失败」会被记成「成功」。
ok(h.reconcile([], None)[0] is False, "reconcile 无总量且 0 行必须拒绝")
ok(h.reconcile([{"major_name": "x", "plan_count": None}], None)[0] is False,
   "reconcile 无总量且 0 人必须拒绝")

# 14. 官方总量：HTML 把数字拆成空格（杭电 2026「总计划数 4 1 0 名」）
ok(h.official_total("总计划数 4 1 0 名。") == 410, "official_total 拆位数字")
ok(h.official_total("总计划数450名。") == 450, "official_total 正常数字")
ok(h.official_total("2024 年 2025 学年招生。") is None,
   "official_total 不把学年串成数字")

# 15. 表头竖切：OCR 把「招生计划」拆成「招生」+「计划」两框
cands = h._header_candidates([
    ([[463, 5], [498, 5], [498, 25], [463, 25]], "招生"),
    ([[463, 26], [499, 26], [499, 46], [463, 46]], "计划"),
])
texts = [t for _x, t, _y0, _y1 in cands]
ok("招生计划" in texts, "竖切表头能合并出「招生计划」")
ok(not any(t.endswith("20") for t in texts),
   "表头候选不得粘连数据格（不出现 '招生计划20'）")
ok(any(t == "招生计划" for t in texts), "表头候选精确命中")

# 16. 括号规范化：半角括号 + 多余右括号
ok(h._norm_brackets("电子信息类（电子信息学院)）") == "电子信息类（电子信息学院）",
   "括号规范化")
ok(h._norm_brackets("机械设计制造及其自动化") == "机械设计制造及其自动化",
   "无括号名不受影响")

# 17. 科目词判定：既不能用「包含」（智能科学与技术），
#     也不能只按「开头」（物理学（师范）/历史学（师范）会被误杀）
ok(h._has_subject_kw("物理，化学（2门科目考生均须选考方可报考）"), "科目列开头")
ok(h._has_subject_kw("不提科目要求"), "科目列 不提")
ok(h._has_subject_kw("生均须选考方可报考）"), "科目列 选考")
ok(h._has_subject_kw("物理，化学"), "科目清单（逗号分隔）")
ok(not h._has_subject_kw("智能科学与技术"), "「智能科学与技术」不是科目")
ok(not h._has_subject_kw("数字媒体技术"), "「数字媒体技术」不是科目")
ok(not h._has_subject_kw("软件工程"), "「软件工程」不是科目")
ok(not h._has_subject_kw("物理学（师范）"), "「物理学（师范）」不是科目")
ok(not h._has_subject_kw("历史学（师范）"), "「历史学（师范）」不是科目")
ok(not h._has_subject_kw("生物科学类"), "「生物科学类」不是科目")

# 18. 字形模板：单字符模板从多字符格切出
import numpy as np
tpl = h.pdr.DigitTemplates() if hasattr(h, "pdr") else None
import plan_digit_reader as pdr
t = pdr.DigitTemplates()
# 造一个「25」字形：左半 2、右半 5（用不同笔画区分）
g25 = np.zeros((10, 20), dtype=np.uint8)
g25[:, :8] = 1          # 「2」：整块
g25[:, 12:] = 1         # 「5」：整块（另一个位置）
t.add("25", g25)
sub = pdr._slice_char(g25, 1, 2)
ok(sub is not None and sub.shape[1] < g25.shape[1],
   "多字符可切出单字符")
if sub is not None:
    t.add_part("5", sub)
    v, sc = t.classify(sub)
    ok(v == "5" and sc >= pdr.MIN_SCORE_SINGLE,
       f"单字符模板能匹配自身（{v}/{sc:.3f}）")

# 19. 伪正确防线：解出的值的位数必须与未知格的字宽相符
#     杭电 2026 第一页：未知 5 行各 6px 宽（装得下 1 位数），
#     用整源总量 410 去解会得到 64（2 位数）→ 必须拒绝。
res = [(0, "20", 1.0), (1, "20", 1.0), (2, None, 0.2), (3, None, 0.2)]
out, why = pdr.resolve_by_total(res, 100, [15, 15, 6, 6])
ok(out[2][1] is None and out[3][1] is None,
   "解出 30（2位）与 6px 未知格不符 → 拒绝解算（伪正确防线）")
ok("伪正确" in why, "拒绝理由写明伪正确")
#     真正的解：5 个未知行各 5，合计 20+20+5×2=50，字宽 6px → 放行
res2 = [(0, "20", 1.0), (1, "20", 1.0), (2, None, 0.2), (3, None, 0.2)]
out2, why2 = pdr.resolve_by_total(res2, 50, [15, 15, 6, 6])
ok(out2[2][1] == "5" and out2[3][1] == "5",
   "解出 5（1位）与 6px 未知格相符 → 允许解算")
ok("解出" in why2, "解算成功有说明")
#     杭电 2024 真实场景：13 个未知行各 12px 宽（单字符「5」），
#     已识别 385，官方总量 450 → 差 65 → 13×5，5 是 1 位，与 12px 相符。
#     这里用 2 行模拟：30+40=70，80-70=10，10/2=5（1 位）→ 与 12px 相符 → 放行
res4 = [(0, "30", 1.0), (1, "40", 1.0), (2, None, 0.2), (3, None, 0.2)]
out4, why4 = pdr.resolve_by_total(res4, 80, [27, 30, 12, 12])
ok(out4[2][1] == "5" and out4[3][1] == "5",
   "12px 单字符格解出 5（1位）→ 放行（杭电 2024 真实场景）")
#     同样 12px 格，若解出的是两位数 → 必须拒绝
res4c = [(0, "30", 1.0), (1, "40", 1.0), (2, None, 0.2), (3, None, 0.2)]
out4c, why4c = pdr.resolve_by_total(res4c, 90, [27, 30, 12, 12])
ok(out4c[2][1] is None, "12px 未知格 + 10（2位）→ 拒绝（装不下两位数）")
ok("伪正确" in why4c, "两位数被判伪正确")
#     未知行宽度不一致 → 不是同一个字形 → 拒绝
res5 = [(0, "20", 1.0), (1, None, 0.2), (2, None, 0.2)]
out5, why5 = pdr.resolve_by_total(res5, 50, [15, 6, 13])
ok(out5[1][1] is None and out5[2][1] is None,
   "未知行宽度不一致 → 拒绝解算")
ok("不是同一个字形" in why5, "同字形守卫有说明")

# 20. 整除守卫
res3 = [(0, "20", 1.0), (1, None, 0.2), (2, None, 0.2)]
out3, why3 = pdr.resolve_by_total(res3, 45)
ok(out3[1][1] is None and out3[2][1] is None, "不能整除时拒绝解算")
ok("整除" in why3, "整除守卫有说明")

# 21. 范围守卫
res4 = [(0, "20", 1.0), (1, None, 0.2)]
out4, why4 = pdr.resolve_by_total(res4, 120)
ok(out4[1][1] is None, "解出 100 超出 1-99 范围 → 拒绝")
ok("超出合理范围" in why4, "范围守卫有说明")

# 22. filter_bands：剔超宽杂格并**保留原始行带序号**
#    ★ 序号不能重编号：行带序号是「专业行 ↔ 数字格」对齐的权威依据，
#      重编号会让两边整体错位（错的数字配错的名字，对账闸门也看不出来）。
fb, fbw, whyf = pdr.filter_bands([(0, "20", 1.0), (1, None, 0.2), (2, "10", 1.0)],
                                  [12, 132, 20])
ok(len(fb) == 2 and fb[0][0] == 0 and fb[1][0] == 2,
   "filter_bands 剔超宽带并保留原始行带序号")
ok(fbw == [12, 20], "filter_bands 返回过滤后的 widths")
ok("剔除 1 个" in whyf, "filter_bands 有说明")

# ---------------------------------------------------------------------------
# 23. official_total：不能漏掉「招生计划为 N 人」「三位一体综合评价招生 N 人」
#     ★ 失效姿势：浙江警察学院 3 个年度 + 浙江海洋大学 3 个年度的官方总量
#       全部漏掉 → 对账闸门退化成「非空即通过」= 没有闸门。
# ---------------------------------------------------------------------------
ok(h.official_total("浙江警察学院面向浙江籍生源招生计划为 1050 人，分全省统招计划") == 1050,
   "official_total 认得「招生计划为 1050 人」")
ok(h.official_total("学校 2024 年通过“三位一体”综合评价招生 110 人") == 110,
   "official_total 认得「三位一体综合评价招生 110 人」")
ok(h.official_total("总计划数为60人，分为A组和B组2个专业组") == 60,
   "official_total 认得「总计划数为60人」")
ok(h.official_total("当考生人数超过12人者不予录取") is None,
   "official_total 不把「人数超过12人」当总量")
ok(h.official_total("2024 年 2025 学年 第一批") is None,
   "official_total 不把学年数字当总量")

# ---------------------------------------------------------------------------
# 24. _is_non_major：表头/说明行不能当专业名
#     ★ 失效姿势：浙江警察学院 2024 把 '地市' '人数' '总计批次' '层次'
#       '本科'（8 个）以及整句 '注：…共招生1050人…' 当成专业名落库。
#       它们长度/字数与真专业名一样，**靠长度筛不掉**，只能靠词表。
# ---------------------------------------------------------------------------
for w in ("地市", "人数", "总计批次", "层次", "本科", "批次", "专业名称",
          "招生计划", "选考科目", "A组", "提前批"):
    ok(h._is_non_major(w), f"非专业名被识别：{w}")
ok(h._is_non_major("注：2024年面向浙江省生源共招生1050人，全部为公安专业。"),
   "说明句不是专业名")
ok(not h._is_non_major("治安学"), "真专业名不被误杀：治安学")
ok(not h._is_non_major("交通管理工程（智能交通方向）"),
   "真专业名不被误杀：带方向括号")
ok(not h._is_non_major("英语（师范）"), "真专业名不被误杀：英语（师范）")
ok(not h._is_non_major("物理学（师范）"), "真专业名不被误杀：物理学（师范）")
ok(not h._is_non_major("电子信息类（电子信息学院）"), "真专业名不被误杀：含括号类名")

# ---------------------------------------------------------------------------
# 25. _mask_iou：必须容忍 1 像素位移
#     ★ 失效姿势：同一个「术」字，模板裁出来 19 行（混进了网格横线）、
#       孤儿裁出来 14 行；即使抹掉网格线，1px 错位也让相关系数从
#       1.00 掉到 0.57 —— 阈值 0.90 之下**真字也会被拒**。
#       用二值掩膜 IoU + 位移搜索，同一字 IoU = 1.00。
# ---------------------------------------------------------------------------
np = np
_a = np.zeros((14, 14), dtype=bool)
_a[3:12, 4:9] = True
_a[6, 4:12] = True
_b = np.zeros((14, 14), dtype=bool)
_b[3:12, 4:9] = True
_b[6, 4:12] = True
ok(h._mask_iou(_a, _b) > 0.99, "完全相同的字形 IoU ≈ 1")
_c = np.zeros((14, 14), dtype=bool)
_c[2:11, 4:9] = True
_c[5, 4:12] = True
ok(h._mask_iou(_a, _c, 0, 1) > 0.99, "错位 1 行仍能匹配上（位移容差）")
_d = np.zeros((14, 14), dtype=bool)
_d[3:12, 2:7] = True
_d[6, 2:10] = True
ok(h._mask_iou(_a, _d, 0, 0) < 0.5, "明显不同的字形 IoU 低")
# 位移搜索必须能找回真字
_tpl = {"术": [_a], "科": [_d]}
_v, _s = h._best_glyph_match(_c, _tpl)
ok(_v == "术" and _s > 0.99,
   f"位移搜索找回真字（{_v}/{_s:.2f}）")

# ---------------------------------------------------------------------------
# 26. _text_lines_in_band：横线不能被当成文字行
#     ★ 失效姿势：横线只占 1px 高但横跨整条列带（120 列墨迹），
#       文字行只有十几到三十几列。用「高度」判会把横线当成文字行，
#       于是「孤儿行在最后」的判据恒不成立 → 一个孤儿字都找不回来。
#     竖线会给每一行都加 1 个墨迹像素，必须单独剔掉。
# ---------------------------------------------------------------------------
_im = Image.new("L", (130, 90), 255)
from PIL import ImageDraw  # noqa: E402
_dm = ImageDraw.Draw(_im)
for _y in (0, 30, 60, 89):
    _dm.line([(0, _y), (129, _y)], fill=0, width=1)
_dm.line([(0, 0), (0, 89)], fill=0, width=1)      # 竖线
_dm.rectangle([40, 5, 60, 25], fill=0)            # 文字行 1
_dm.rectangle([45, 40, 55, 55], fill=0)           # 文字行 2
_dark = np.array(_im) < 160
_lines = h._text_lines_in_band(_dark, 30, 60, 1, 120)
ok(len(_lines) == 1, f"带内只认出 1 个文字行（实得 {len(_lines)}）")
ok(_lines and _lines[0][0] >= 38 and _lines[0][1] <= 58,
   f"文字行定位正确（实得 {_lines}）")

# ---------------------------------------------------------------------------
# 27. _strip_grid：竖线判据必须是「上下顶到边」，不能是 80%
#     ★ 失效姿势：数字「1」本身是一根竖笔画，在矮行带里占比超 80%，
#       被当成竖网格线整列抹平 → 该格变成「空单元格」→
#       read_column_wide 静默跳过 → 合计凭空少一行，日志看不出异常。
# ---------------------------------------------------------------------------
_one = Image.new("L", (40, 30), 255)
ImageDraw.Draw(_one).rectangle([18, 2, 20, 27], fill=0)   # 竖笔画占 26/30
_g1 = pdr.cell_glyph(_one, (0, 0, 40, 30))
ok(_g1 is not None and _g1.shape[1] <= 3,
   f"数字「1」的竖笔画不被当竖线抹掉（实得 {None if _g1 is None else _g1.shape}）")

# ---------------------------------------------------------------------------
# 28. _is_non_major：表头词 / 说明句 / 纯数字都不是专业名，
#     但**带括号顿号的真专业类名**必须放行。
#     ★ 失效姿势：早先「名字里含 、 就判非专业名」，
#       把「土木类（土木工程、建筑环境与能源应用工程、工程管理）」
#       这类**官方专业类名**整类丢掉——它不是噪声，是真数据。
# ---------------------------------------------------------------------------
for _bad in ("地市", "人数", "总计", "批次", "层次", "本科",
             "注：2025年面向浙江省生源共招生1050人，全部为公安专业"):
    ok(h._is_non_major(_bad), f"非专业名判对：{_bad}")
for _good in ("治安学", "经济犯罪侦查", "数据警务技术",
              "土木类（土木工程、建筑环境与能源应用工程、工程管理）",
              "交通管理工程（智能交通方向）"):
    ok(not h._is_non_major(_good), f"真专业名放行：{_good}")

# ---------------------------------------------------------------------------
# 29. find_aggregate_bands：合计行的标签与数值**可能不在同一行带**
#     ★ 失效姿势（浙江警察学院）：标签「总计」垂直居中跨带 2-3，
#       墨迹溢出到数值所在的带 3（只剩 y 0..5 的底边残影）。
#       若按「名字格墨迹为空」判，残影让它看起来「有名字」，
#       合计行漏剔 → 合计 1050 变 2100。
#       判据必须是「**这一带里没有专业名文字**」。
# ---------------------------------------------------------------------------
from PIL import Image as _Img, ImageDraw as _Draw  # noqa: E402

_ag = _Img.new("L", (120, 60), 255)
_dag = _Draw.Draw(_ag)
for _y in (0, 30, 59):
    _dag.line([(0, _y), (119, _y)], fill=0, width=1)
for _x in (0, 60, 119):
    _dag.line([(_x, 0), (_x, 59)], fill=0, width=1)
_dag.rectangle([10, 8, 40, 22], fill=0)      # 带0：专业名文字
_dag.rectangle([70, 10, 80, 20], fill=0)     # 带0：计划数
_dag.rectangle([70, 40, 80, 50], fill=0)     # 带1：计划数（无专业名）
_boxes_ag = [([(10, 8), (40, 8), (40, 22), (10, 22)], "甲专业", 0.9)]
_agg = h.find_aggregate_bands(_ag, [(0, 30), (30, 59)], (0, 60), (60, 119),
                              _boxes_ag)
ok(_agg == {1}, f"只把「有数无名」的带判为合计行（实得 {sorted(_agg)}）")
# 不传 boxes 时必须**不误判**（宁可漏剔，也不能把整页当合计行）
ok(h.find_aggregate_bands(_ag, [(0, 30), (30, 59)], (0, 60), (60, 119))
   == {0, 1},
   "不传 boxes 时退化为「全部有数无名」——调用方必须传 boxes")

# ---------------------------------------------------------------------------
# 30. _resolve_multipage：跨页回填必须按**行带号**，不能按位置
#     ★ 失效姿势：每页的 items 与 digits 是各自过滤的两条流，
#       长度可能相等而顺序不同。按位置 zip 会把**错的数字配给对的名字**，
#       而合计照样对得上——对账闸门放行，这是最危险的一类错误。
# ---------------------------------------------------------------------------
_mp_items = [{"major_name": "乙专业", "_band_idx": 4, "category": None},
             {"major_name": "甲专业", "_band_idx": 5, "category": None}]
_mp = h._resolve_multipage([[(4, "10", 1.0), (5, "20", 1.0)]], [[13, 13]],
                           [_mp_items], 30,
                           [(Path("dummy.png"), "a0")], "u")
_got = {x["major_name"]: x["plan_count"] for x in _mp}
ok(_got.get("乙专业") == 10 and _got.get("甲专业") == 20,
   f"跨页按行带号回填（不按位置）——实得 {_got}")

# ---------------------------------------------------------------------------
# 31. rec_only_read：RapidOCR 的 rec-only 返回结构是
#       res = ([[box, text, score]], [...])，文本在 **inner[1]**。
#     ★ 失效姿势：取 inner[0]（四点框）会得到 '[0, 0]' 这种假读数，
#       假读数还 isdigit 不成立，于是「静默读不出」——比读错更隐蔽。
# ---------------------------------------------------------------------------
class _FakeOCR:
    def __init__(self, text: str) -> None:
        self.text = text

    def __call__(self, img, **kw):
        box = [[0, 0], [1, 0], [1, 1], [0, 1]]
        return ([[box, self.text, 0.99]], None)


_glyph = np.full((20, 14), 255, np.uint8)
_glyph[4:16, 4:10] = 0
_rv, _votes = pdr.rec_only_read(_FakeOCR("90"), _glyph)
ok(_rv == "90" and _votes == 3,
   f"rec-only 从 inner[1] 取到读数（实得 {_rv!r}/{_votes}）")
_rv2, _v2 = pdr.rec_only_read(_FakeOCR("A"), _glyph)
ok(_rv2 is None and _v2 == 0,
   f"rec-only 非数字不采信（实得 {_rv2!r}/{_v2}）")

# ---------------------------------------------------------------------------
# 32. _header_candidates：表头候选里**不能有句子**。
#     ★ 失效姿势（浙江海洋大学 2026）：脚注
#       「注：每位考生只能选报其中一个专业，专业之间均不予兼报。」
#       框宽 830px，把「招生计」「划数」「选考科目要求」「学费参考」
#       全并进同一个「列」→「招生计划数」永远配不成对 → locate 返回 None。
# ---------------------------------------------------------------------------
def _b(x0, y0, x1, y1, t):
    return ([[x0, y0], [x1, y0], [x1, y1], [x0, y1]], t, 0.99)


_hc = h._header_candidates([
    _b(236, 100, 1066, 130,
       "注：每位考生只能选报其中一个专业，专业之间均不予兼报。"),
    _b(296, 7, 396, 30, "招生计"),
    _b(300, 30, 392, 53, "划数"),
])
_txt = "".join(c[1] for c in _hc)
ok("注：" not in _txt and "兼报" not in _txt,
   f"表头候选剔除句子（实得 {_txt!r}）")
ok(any("招生计" in c[1] for c in _hc), "表头候选保留真表头")

# ---------------------------------------------------------------------------
# 33. _header_candidates：x 分组必须与**组锚点**比，不能与组包围盒比。
#     ★ 失效姿势：包围盒随成员增多不断扩张 → **链式吞并**，
#       从左到右 5 个表头格最后全变成同一个「列」。
# ---------------------------------------------------------------------------
_hc2 = h._header_candidates([
    _b(10, 7, 60, 30, "序号"),
    _b(70, 7, 180, 30, "招生专业"),
    _b(190, 7, 300, 30, "计划数"),
    _b(310, 7, 430, 30, "学费"),
    _b(440, 7, 560, 30, "选考科目"),
])
ok(len(_hc2) == 5,
   f"x 分组按锚点、不链式吞并（5 格应得 5 组，实得 {len(_hc2)}）")

# ---------------------------------------------------------------------------
# 34. _header_candidates：上下折行必须是**同一列**（x 区间实质重叠）。
#     ★ 失效姿势：只看 y 相邻会把**并排**的表头格当成上下折行，
#       「招生计」(x 296–396) 与「学费参考」(x 862–992) 的 y 区间
#       几乎相同，拼成「招生计学费参考」。
# ---------------------------------------------------------------------------
_hc3 = h._header_candidates([
    _b(296, 7, 396, 30, "招生计"),
    _b(862, 7, 992, 30, "学费参考"),
])
_t3 = [c[1] for c in _hc3]
ok(not any("学费参考" in t for t in _t3 if "招生计" in t),
   f"并排表头不拼成折行（实得 {_t3}）")

# ---------------------------------------------------------------------------
# 35. find_name_column_index：**不得有硬编码 x 上限**。
#     ★ 失效姿势（温州理工学院 2025）：专业名从 x=196 起
#       （左侧有「序号」「报考组别」两列），旧实现 x_lim=120
#       把整列专业名排除，转而选中「报考组别」(x 4–117)。
# ---------------------------------------------------------------------------
_cols5 = [(4, 117), (117, 409), (409, 512), (512, 600)]
_boxes5 = [
    _b(20, 10, 100, 40, "A组"),
    _b(196, 60, 400, 90, "创业管理"),
    _b(200, 100, 395, 130, "工商管理"),
    _b(210, 140, 390, 170, "机械工程"),
]
_n5 = h.find_name_column_index(_boxes5, _cols5)
ok(_n5 == 1, f"专业名列按内容选中 col#1（实得 col#{_n5}）")

# ---------------------------------------------------------------------------
# 36. major_rows_by_grid：有专业名列时**不得**再用 x_lim 预筛。
#     ★ 失效姿势：x_lim=120 把 x=196 起的整列专业名剔掉 →
#       rows_g 空 → column_repair「序号不匹配 [] vs [1..6]」→ 整源读不出。
#     这里只验证**判据方向**：名字中心落在 name_col 内就必须保留，
#     与 x 起点是否 ≥120 无关。
# ---------------------------------------------------------------------------
ok(h._name_col_gate_ok(196, 400, (117, 409)) is True,
   "name_col 内的高 x 名字必须保留（不受 x_lim 影响）")
ok(h._name_col_gate_ok(20, 100, (117, 409)) is False,
   "name_col 外的名字必须剔除")

# ---------------------------------------------------------------------------
# 37. make_page_cached_ocr：页级缓存**只拦「单参数 + 纯路径」**。
#     ★ 失效姿势（本函数被抽出来之前的真实事故）：缓存层把所有调用都当路径
#       处理 → rec_only_read() 传进来的字形 ndarray 被 str() 成超长键，
#       use_det/use_cls/use_rec 关键字被丢弃 → rec-only 通道整条失效 →
#       浙江警察学院 2025 的 '06'（实为 '90'）再也没被纠正，合计 84→966。
#     这条断言守的就是「非路径调用必须原样透传」。
# ---------------------------------------------------------------------------
_calls: list[tuple] = []


class _CountingOCR:
    def __init__(self) -> None:
        self.n = 0

    def __call__(self, *a, **kw):
        self.n += 1
        _calls.append((a, kw))
        return ([("box", f"read{self.n}", 0.99)], None)


_base = _CountingOCR()
_cached = h.make_page_cached_ocr(_base)

# 37a. 同一路径第二次必须命中缓存，底层只被调 1 次
_r1 = _cached("/tmp/page1.png")
_r2 = _cached("/tmp/page1.png")
ok(_base.n == 1, f"同路径页图只识别一次（底层调用 {_base.n} 次）")
ok(_r1[0] == _r2[0] and _r1[1] is None, "缓存命中返回同一批 boxes 且第二项为 None")

# 37b. Path 实例与等值字符串应共用同一键
_p = Path("/tmp/page2.png")
_cached(_p)
_cached(str(_p))
ok(_base.n == 2, f"Path 与等值 str 共用一个缓存键（底层累计 {_base.n} 次）")

# 37c. ★ 关键：带关键字/多参数/非路径的调用必须**原样透传**，不得缓存
_np_img = np.zeros((10, 10), np.uint8)
_cached(_np_img, use_det=False, use_cls=False, use_rec=True)
_last_args, _last_kw = _calls[-1]
ok(_last_args[0] is _np_img,
   "字形数组按对象身份原样透传（未被 str() 成键）")
ok(_last_kw == {"use_det": False, "use_cls": False, "use_rec": True},
   f"rec-only 关键字不得被丢弃（实得 {_last_kw}）")
ok(_base.n == 3, "非路径调用不进缓存，每次都真正识别")

# 37d. 同一数组调两次 → 底层必须被调两次（不能被误当页图缓存）
_cached(_np_img, use_det=False)
_cached(_np_img, use_det=False)
ok(_base.n == 5, f"同一字形数组两次调用都要真正识别（底层累计 {_base.n}）")
ok(len(_cached.cache) == 2, f"缓存里只留 2 个页图键（实得 {len(_cached.cache)}）")

print(f"PASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
