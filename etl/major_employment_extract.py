"""G-10 专业级就业画像抽取器（只读，不写库）。

输入：data/employment/reports/*.txt（由 etl/employment_report_import.py 下载并
      抽出纯文本的就业质量报告，文件名「学校_届别_摘要」）。
输出：
    data/major_employment_candidates.json —— 专业级数值指标候选
    data/major_target_candidates.json     —— 专业级行业/职业去向候选

设计要点（踩坑记录）：
1. **表必须用「表题」锚定**。同一份报告里还有「学院及专业人数分布表」，
   行尾同样是百分比，但那是人数占比不是落实率。表题里必须同时出现
   「专业」与指标语义词。
2. **表题语义优先于表头**。宁波职院表题写「各专业毕业生的毕业去向落实率」，
   表头却写「就业率（%）」，取表题口径才对（全校 98.72% 与正文一致）。
   表题含糊时（如「分专业就业情况」）才用表头定口径，并按表头列序决定
   「深造率 + 就业率」两个百分比谁在前。
3. **指标值一律取本组最后一个百分比**。嘉兴大学表1-9 是 7 列占比
   （协议/升学/暂不/灵活/自主/待就业/落实率），落实率在最后一列；
   浙工大表2-10 是「深造率 + 就业率」，就业率在最后。
4. **一行可能是左右两栏**（树人/温理「专业 薪酬 专业 薪酬」、相关度分布）。
   必须按「文字→数字」边界切组，否则会张冠李戴。
5. **学院可能单独占一行，也可能与专业同列**；学历前缀（本科/专科）是
   纵向合并单元格，只出现一次但对整段生效。
6. **人数列顺序不固定**：嘉兴南湖是「就业人数 毕业人数」，多数是
   「毕业人数 就业人数」。必须按表头关键词出现顺序映射，否则人数会反。
7. **分布直方图不可反推均值**：嘉兴大学「各专业月均收入情况分布」是
   「2000-3500 元」区间占比，不能当平均月收入，只能跳过。
8. **文本型去向（行业/职业）会跨行折断**：PDF 里一个折行的单元格，
   它的第一行排在「行上方」、最后一行排在「行下方」，中间的「行」只含
   其余单元格。例（温州商学院表1-13）：
       货币银行服务业；其他金融          <- 目标值第 1 段
       管理学院 财务管理                <- 学院 + 专业（目标值缺）
       投资业                          <- 目标值第 2 段
   也有「专业」本身折行的情况：
       计算机科学与技术（二年            <- 专业第 1 段
       信息工程学院 软件开发业          <- 学院 + 目标（专业缺）
       制）                            <- 专业第 2 段
   两种情况列数一样，必须靠**专业词典消歧**判定折行的是「专业」还是
   「目标」，否则专业名会记成学院名（如 `传媒与设计艺术学院`）。
9. **折行单元格必须括号配平**：目标值含全角括号时（如
   `互联网平台服务业（工业互` / `联网平台、电商平台等）`），
   用「前缀+后缀」括号是否配平来判定后缀归属本行还是下一行。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
REPORTS = ROOT / "data" / "employment" / "reports"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
OUT_NUM = ROOT / "data" / "major_employment_candidates.json"
OUT_TXT = ROOT / "data" / "major_target_candidates.json"
OUT_NUM_UNMATCH = ROOT / "data" / "major_employment_unmatched.json"
OUT_TXT_UNMATCH = ROOT / "data" / "major_target_unmatched.json"

CAPTION_RE = re.compile(r"^表\s*\d+\s*[-–]\s*\d+")
# ★ 表号独占一行、表题落到下一行，是 PDF 文本层的常见断行：
#     `表1- 3` / `2023 届各学院及专业毕业生毕业去向落实率分布`
#   只认表号那一行会把整张表判成「无关表」直接丢掉。
CAPTION_NUM_ONLY = re.compile(r"^表\s*\d+\s*[-–]\s*\d+\s*$")
# NOISE_RE 把 `20\d{2}\s*届.*` 当页眉噪声，但表题本身也长这样
# （`2023 届各学院及专业毕业生毕业去向落实率分布`）。拼表题时必须放行。
YEAR_TITLE_RE = re.compile(r"^20\d{2}\s*届")
TOC_RE = re.compile(r"\.{4,}\s*\d+\s*$")

BLOCK_END_RESETS = [
    re.compile(r"^表\s*\d+\s*[-–]\s*\d+"),
    re.compile(r"^图\s*\d+"),
    re.compile(r"^[（(]?[一二三四五六七八九十]+[）)]"),
    re.compile(r"^\s*\d+\s*[、.]"),
    re.compile(r"^注[:：]"),
    re.compile(r"^数据来源"),
    re.compile(r"^附[:：]"),
    re.compile(r"^续图"),
    re.compile(r"^续表"),
    re.compile(r"^第[一二三四五六七八九十\d]+[篇章]"),
    re.compile(r"^单位[:：]"),
]

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def is_block_end(s: str) -> bool:
    """本行是否标志「上一张表到此结束」。

    ★ 必须排除「纯数字/纯百分比」行。`^\\s*\\d+\\s*[、.]` 这条章节号规则
    会把 `66.67%` 当成「66. 第67条」，于是整张表被提前关闭 ——
    温州大学 2023 表3-2（专业相关度）就只抽出了前 10 行，
    后面 24 行全部丢失，这正是「官方原件在手却替换不掉」的根因。

    判据：章节号后面一定跟着汉字标题（`1. 就业基本情况`、`二、就业质量`），
    而图表数据标签（`66.67%`）、坐标轴刻度（`100.00%`）不含汉字。
    """
    if not any(p.match(s) for p in BLOCK_END_RESETS):
        return False
    return bool(_CJK_RE.search(s))

# —— 表画像：按表题关键字判定 ——
# 值类型：pct = 百分比；num = 金额/数值；text = 文本去向
CAPTION_PROFILE = [
    ("主要行业", ("text", "industry")),
    ("主要职业", ("text", "occupation")),
    ("从事的主要职业", ("text", "occupation")),
    ("月收入", ("num", "avg_monthly_salary")),
    ("薪酬", ("num", "avg_monthly_salary")),
    ("相关度", ("pct", "major_relatedness")),
    ("升学率", ("pct", "further_study_rate")),
    ("深造率", ("pct", "further_study_rate")),
    # 「升学情况」不带「率」字，但表内最后一列就是升学率。
    # 中国计量大学 表1-9/1-10 写的是「国内外升学情况统计（按专业）」，
    # 只认「升学率」会让整表退化成 num 口径 → 每行被 1000≤v≤200000 过滤掉，
    # 58 行官方数据全丢。带「专业」的升学情况表必然是分专业的率表；
    # 不带「专业」的（如「升学情况分析」）在 is_caption 就被拦下。
    ("升学情况", ("pct", "further_study_rate")),
    # 「落实率 / 毕业去向」比「就业率」更具体，必须先匹配
    ("落实率", ("pct", "graduation_rate")),
    ("毕业去向", ("pct", "graduation_rate")),
    ("就业率", ("pct", "employment_rate")),
]

LEVEL_PREFIX = {
    "本科": "本科生", "普通本科": "本科生", "统招本科": "本科生",
    "专科": "专科生", "高职": "专科生", "普通专科": "专科生",
    "高职专科": "专科生", "专科生": "专科生", "本科及以上": "本科生",
    "研究生": "研究生", "硕士": "研究生", "硕士生": "研究生",
    "博士": "研究生", "硕士博士": "研究生",
}
LEVEL_WORDS = set(LEVEL_PREFIX)
LEVEL_MARKERS = {"本校本科平均": "本科生", "本校专科平均": "专科生",
                 "本校硕士平均": "研究生"}

COLLEGE_TAIL = ("学院", "学系", "大学", "职业技术学院", "分校", "校区",
                "研究所", "研究部", "书院", "教学部", "协同中心", "实验班",
                "分院")
TOTAL_WORDS = {"总计", "合计", "小计", "全校", "总体", "总人数", "校均",
               "本科合计", "专科合计", "硕士合计", "博士合计", "毕业生合计",
               "本校本科平均", "本校专科平均", "本校硕士平均",
               "本科平均", "专科平均", "全校平均", "平均", "全校合计",
               "本科", "专科", "研究生", "硕士", "博士"}

PCT_TOKEN = re.compile(r"^\d{1,3}(?:\.\d+)?%$")
NUM_TOKEN = re.compile(r"^\d{1,6}(?:\.\d{1,2})?$")
DASH_TOKENS = {"-", "—", "–", "/", "－", "*"}

# 表头词表：整行都是这些词时视为表头（跨行表头的续行，如「要行业」）
HEADER_VOCAB = {
    "学历", "学院名称", "专业名称", "行业", "职业", "名称", "人数",
    "毕业生人数", "就业人数", "总人数", "落实率", "就业率", "毕业去向落实率",
    "主要行业", "主要职业", "要行业", "专业", "学院", "合计", "总计",
    "毕业去向落实率(%)", "就业率(%)", "毕业去向落实率（%）", "就业率（%）",
    "比例", "占比", "情况", "分布", "总数", "要职业",
    # ★ 「毕业人数」漏收过一次，代价是整校人数列反了。
    #   纵排 PDF 的表头是
    #       专业 / 就业人数 / 毕业人数 / 毕业去向落实率
    #   一行一个词。`毕业人数` 不在词表里 → 该行不算表头 → 被当成
    #   「折行专业名」的续行丢掉，tbl.header 只剩 `专业 就业人数 毕业去向落实率`。
    #   于是 count_role() 只看得到就业侧列，按「毕业人数在前」兜底，
    #   把 35（就业）写进 grad_count、36（毕业）写进 employed_count，
    #   出现「落实人数 > 毕业人数」。嘉兴南湖学院 2023 表1-6 整表 34 行如此，
    #   AV06 一次报 27 条。数据源本身是对的，错在列映射。
    "毕业人数", "毕业生数", "分专业毕业人数",
    # ★ 「已就业人数」漏收过：四川工业科技学院 2022 表1-6/1-7 的表头是
    #       专业 / 毕业生人数 / 已就业人数 / 毕业去向落实率
    #   纵排单列一行一个词。`已就业人数` 不在词表里 → 该行不算表头 →
    #   tbl.header 缺了就业侧列，count_role() 只能按「毕业人数在前」兜底，
    #   结果 grad_count/employed_count 全为 None，BB54 的低落实率（28.57%、
    #   33.33%）虽真实却无法用人数自证，被当成抽错列。补进词表后
    #   count_role() 由子串 `就业人数` 命中，人数列恢复可读。
    "已就业人数", "已就业数",
}

# 表头续行（如「要行业」「要职业」）：整行只有一个表头词的后缀
HEADER_TAIL_RE = re.compile(
    r"^(要)?(行业|职业|名称|人数|落实率|就业率|毕业去向落实率|比例|占比|"
    r"情况|分布|总数|去向)$")

# 数值表表头关键词：一行里有 ≥2 个词条命中，才算多行表头。
# （只命中 1 个的纯文字行是「折行的专业名」或「学院名」，不是表头。）
HEADER_KEYWORDS = (
    "人数", "生数", "率", "就业", "落实", "毕业", "协议", "创业", "形式",
    "待就", "排名", "占比", "比例", "深造", "升学", "所在", "学院", "专业",
    "薪酬", "收入", "相关", "出国", "自主", "继续", "院系", "合计", "小计",
)

NOISE_RE = re.compile(
    r"^(\d{1,4}|20\d{2}\s*届.*|第\s*\d+\s*页.*|.*就业质量报告.*|"
    r".*毕业生就业质量年度报告.*|.*培养质量评价数据.*)$")


def is_noise(line: str) -> bool:
    s = line.strip()
    if not s:
        return True
    if NOISE_RE.match(s):
        return True
    if re.fullmatch(r"[-—–\s·|]+", s):
        return True
    return False


def normalize_name(name: str) -> str:
    n = re.sub(r"\s+", "", name)
    return n.replace("（", "(").replace("）", ")").strip()


def bracket_balance(s: str) -> int:
    """全角/半角括号净计数：>0 表示还有未闭合的左括号。"""
    bal = 0
    for ch in s:
        if ch in "（(":
            bal += 1
        elif ch in "）)":
            bal -= 1
    return bal


def is_header_line(s: str, kind: str = "num") -> bool:
    """跨行表头判定。表头行必须整行无数字——否则叙述性段落会被误当表头。"""
    if kind == "text":
        if "专业" in s and len(s) <= 70 and not re.search(r"\d", s):
            return True
        toks = s.split()
        if toks and all(t in HEADER_VOCAB for t in toks):
            return True
        if HEADER_TAIL_RE.match(s):
            return True
        return False
    # 数值表：≥2 个词条命中表头关键词 → 多行表头
    toks = s.split()
    if len(toks) >= 2 and not re.search(r"\d", s):
        hits = sum(1 for t in toks if any(k in t for k in HEADER_KEYWORDS))
        if hits >= 2:
            return True
    # ★ 纵向堆叠的表头：PDF 把 `专业` / `相关度` 拆成 4 行，每行只有 1 个词。
    #   旧实现要求 ≥2 个词条，于是整张表被判成「无表头」。
    #   温州大学 2023 表3-2/3-5（专业相关度分布）、表1-1 系列都是这个版式，
    #   共 29 张表被判 no_profile，该校 2023 届因此整届抽不出来。
    if len(toks) == 1 and toks[0] in HEADER_VOCAB:
        return True
    return False


def is_frag_line(s: str) -> bool:
    """文本表里「折行片段」的判定：既不是表头/噪声/小节标题，
    也不含学院名（否则就是新行），也没有百分比。"""
    if not s or is_noise(s):
        return False
    if is_header_line(s, "text"):
        return False
    if any(p.match(s) for p in BLOCK_END_RESETS):
        return False
    toks = s.split()
    if not toks:
        return False
    if len(toks) == 1 and toks[0] in LEVEL_WORDS:
        return False
    if any(is_college_tail(t) for t in toks):
        return False
    if re.search(r"\d{1,3}(?:\.\d+)?%", s):
        return False
    return True


def is_college_tail(name: str) -> bool:
    return any(name.endswith(s) for s in COLLEGE_TAIL)


# —— 散文行守卫 ——
# 报告正文里「…落实率均在92.00%以上。其中，人工智能技术服务、物联网应用技术、
# 电子商务…」这类叙述句，按空格切分后整段就是一个「名字」，而它里面**没有
# 人数、只有后面的百分比**。表体行的特征是「名 + 人数 + 率」或「名 + 率」，
# 但从 PDF 抽出来的行常常丢掉人数列；于是「名字后面跟着率」不足以判定是表体行。
# 下面三条只在**缺少人数**时生效，所以「旅游管理（中外合作办学） 33 100.00%」
# 这类带人数的真行不受影响。
PROSE_HINTS = ("其中", "均在", "均以", "以上", "以下", "所有", "分别",
               "相对", "比例", "说明", "注：", "其次是", "主要为")
PROSE_SEP_RE = re.compile(r"[、；。，]")


def is_prose_line(s: str) -> bool:
    """叙述性句子（不是表格行）。仅用于「该组缺人数」时的兜底判定。"""
    if not s:
        return False
    if any(w in s for w in PROSE_HINTS):
        return True
    # 「A、B、C」这种顿号串联：表格行里不会用顿号分隔列
    return bool(PROSE_SEP_RE.search(s))


def detect_level(text: str) -> str:
    if "专科毕业生" in text or "普通专科" in text or "高职专科" in text \
            or "专科生" in text:
        return "专科生"
    if "研究生" in text or "硕士" in text or "博士" in text:
        return "研究生"
    if "本科毕业生" in text or "本科生" in text or "普通本科" in text:
        return "本科生"
    return ""


def caption_profile(text: str) -> tuple[str, str] | None:
    for key, prof in CAPTION_PROFILE:
        if key not in text:
            continue
        # 「专业相关度」是学校级指标，除非表题明确按专业拆分
        if key == "相关度" and "专业相关度" in text and not any(
                k in text for k in ("各专业", "分专业", "按专业")):
            return None
        return prof
    return None


def header_profile(text: str) -> tuple[str, str] | None:
    """表题含糊时用表头定口径。"""
    if "相关度" in text:
        return "pct", "major_relatedness"
    if "落实率" in text or "毕业去向率" in text:
        return "pct", "graduation_rate"
    if "就业率" in text:
        return "pct", "employment_rate"
    if "深造率" in text or "升学率" in text:
        return "pct", "further_study_rate"
    if "薪酬" in text or "月收入" in text:
        return "num", "avg_monthly_salary"
    return None


def rate_row_ok(pcts: list[float], value: float) -> bool:
    """判断「取本组最后一个百分比」这一行是否真的是**率行**。

    2026-12-09（G-19）事故：旧实现无条件 `value = pcts[-1]`，遇到
    「毕业去向**分布**」类表就把最后一个分项当成落实率，方向完全反了。

    实例（S4133013291 表1-7 2023届各专业毕业去向分布）：
        计算机科学与技术 59.49% 6.33% 6.33% 21.52% 5.06% 1.27%
    六个百分比合计正好 100.00%，全是「签合同/升学/灵活/自主/待就业」分项，
    **行内根本没有落实率列**；旧实现抽成 1.27%，等于把「待就业占比」
    当成「落实率」——数值越小反而越差，方向正好相反。

    判据（按行内百分比个数与合计）：
      n=1            单列 → 就是率（如「民族学 16 100.00%」）
      sum≈200 且 n≥3  率 + 合计分布，率在最后一列 → 收
      sum≈100 且 n=2  未就业率+就业率 / 分项+待就业，末列必须是**大头**才收
                      （`药学 4.49% 95.51%` 收；`工程造价 98.08% 1.92%` 弃）
      sum≈100 且 n≥3  纯分布表，行内没有率列 → 弃
      其余           非合计行（率 + 若干分项）→ 收
    """
    n = len(pcts)
    if n == 0:
        return False
    if n == 1:
        return True
    total = sum(pcts)
    if abs(total - 200) <= 1.5:
        return True
    if abs(total - 100) <= 0.5:
        return n == 2 and value >= 50
    return True


def split_groups(tokens: list[str]) -> list[tuple[list[str], list[str], list[float]]]:
    """按「文字→数字」边界把一行切成若干组：(名称词, 数字原文, 百分比)。"""
    groups: list[tuple[list[str], list[str], list[float]]] = []
    names: list[str] = []
    nums: list[str] = []
    pcts: list[float] = []
    for t in tokens:
        if PCT_TOKEN.match(t):
            pcts.append(float(t.rstrip("%")))
        elif NUM_TOKEN.match(t):
            nums.append(t)
        elif t in DASH_TOKENS:
            continue
        else:
            if nums or pcts:
                groups.append((names, nums, pcts))
                names, nums, pcts = [], [], []
            names.append(t)
    if names or nums or pcts:
        groups.append((names, nums, pcts))
    return groups


def _unbalanced_brackets(s: str) -> bool:
    """括号是否没闭合（`服装与服饰设计(服装设计、服装` 就是半截）。"""
    opens = s.count("(") + s.count("（")
    closes = s.count(")") + s.count("）")
    return opens > closes


def merge_split_names(parts: list[str]) -> list[str]:
    """把 PDF 折行切碎的专业名拼回去。

    两种切法都要处理：
      1. 括号段被切到下一列：`机械工程` + `（中外合作）`；
      2. **名字内部被空格切断**：`服装与服饰设计(服装设计、服装` + `展示设计、鞋靴设计)`。
         第 2 种以前漏了，后果不只是「少一行」——前半截没数字被丢弃，
         后半截 `展示设计、鞋靴设计)` 带着数字被当成一个新专业入库，
         **凭空造出一条不存在的专业指标**（温州大学 2023 就出了这条）。
    """
    out: list[str] = []
    for p in parts:
        if out and (p.startswith("（") or p.startswith("(")) and len(p) <= 20:
            # 14 太窄：`（工艺装备自动化技术-高职合作）` 16 字，
            # 拆开后会凭空造出一个 `(工艺装备自动化技术-高职合作)` 专业。
            out[-1] = out[-1] + p
            continue
        if out and _unbalanced_brackets(out[-1]) and len(p) <= 20 \
                and not p[:1].isdigit():
            out[-1] = out[-1] + p
            continue
        out.append(p)
    return out


class Table:
    def __init__(self) -> None:
        self.caption = ""
        self.kind = ""
        self.metric = ""
        self.header = ""
        self.level = ""
        self.rows: list[dict] = []
        self.lines: list[str] = []      # 文本表原始行，flush 时统一解析
        self.row_level = ""       # 行内学历前缀（纵向合并单元格，全表生效）
        self.marker_level = ""    # 本校本科平均/本校专科平均 之类分段标记
        self.dist = False         # 分布表（多列构成），整表不可当率表


def count_role(header: str) -> str:
    """返回 'grad_first' / 'emp_first' / ''，用于映射人数列。

    表头常跨行（「毕业生 / 人数」被拆到两行），因此先去空格再匹配。
    只识别到就业侧列时默认「毕业人数在前」。
    """
    h = re.sub(r"\s+", "", header)
    i_emp = -1
    for k in ("就业人数", "落实人数", "落实毕业人数", "就业毕业生人数"):
        j = h.find(k)
        if j >= 0:
            i_emp = j
            break
    i_grad = -1
    for k in ("毕业人数", "毕业生人数", "毕业生数", "总人数"):
        j = h.find(k)
        if j >= 0:
            i_grad = j
            break
    if i_emp < 0:
        return ""
    if i_grad < 0:
        return "grad_first"
    return "emp_first" if i_emp < i_grad else "grad_first"


# —— 专业词典（供文本表折行消歧使用）——
_BY_NAME: dict[str, str] = {}
_BY_BASE: dict[str, str] = {}


def is_known_major(name: str) -> bool:
    """判断一个字符串是否可识别为本项目的专业名（用于折行消歧）。"""
    if not name:
        return False
    n = normalize_name(name)
    if n in _BY_NAME or n in _BY_BASE:
        return True
    base = re.sub(r"\([^)]*\)", "", n).strip()
    if base and (base in _BY_NAME or base in _BY_BASE):
        return True
    for sep in ("(", "·", "—", "-"):
        if sep in base:
            head = base.split(sep)[0].strip()
            if len(head) >= 2 and (head in _BY_NAME or head in _BY_BASE):
                return True
    return False


def parse_text_rows(lines: list[str], tbl: Table,
                    known=None) -> list[dict]:
    """解析行业/职业去向表（专业级）。

    结构：学历? 学院名称 专业名称 目标（目标可跨行折断）
    折断形态（PDF 阅读顺序：折行单元格首行在上、末行在下，居中行在中间）：
        [单元格第1段]        <- 行上方
        学院 专业            <- 行本体
        [单元格第2段]        <- 行下方
    「单元格」可能是「目标」也可能是「专业名」——两者列数一样，
    靠专业词典消歧。

    行间片段归属：相邻两行之间可能夹 1~2 段碎片。归属规则：
      * 碎片自带未闭合括号（balance>0）→ 是下一行的首段；
      * 碎片自带右括号（balance<0）→ 是上一行的末段；
      * 碎片括号配平 → 谁「缺这一段」就给谁（缺段 = 该行学院后只有
        1 个词条，major/target 有一项还没落地）。
    """
    known = known or is_known_major
    rows: list[dict] = []
    has_college_col = "学院" in tbl.header

    # —— 1. 切成行/碎片序列 ——
    seq: list[tuple[str, object]] = []
    level = ""
    for raw in lines:
        s = raw.strip()
        if not s or is_noise(s):
            continue
        if any(p.match(s) for p in BLOCK_END_RESETS):
            continue
        toks = s.split()
        if len(toks) == 1 and toks[0] in LEVEL_WORDS:
            level = LEVEL_PREFIX[toks[0]]
            seq.append(("level", toks[0]))
            continue
        ci = next((k for k, t in enumerate(toks) if is_college_tail(t)), None)
        if ci is None:
            if is_frag_line(s):
                seq.append(("frag", s))
            continue
        pre = toks[:ci]
        lvl = level
        if len(pre) == 1 and pre[0] in LEVEL_WORDS:
            lvl = LEVEL_PREFIX[pre[0]]
        rest = toks[ci + 1:] if has_college_col else toks
        seq.append(("row", {
            "line": s,
            "college": toks[ci] if has_college_col else "",
            "rest": rest,
            "level": lvl,
            "needs": len(rest) <= 1,
        }))

    # —— 2. 行间碎片分组 ——
    row_idx = [i for i, (k, _) in enumerate(seq) if k == "row"]
    if not row_idx:
        return rows
    mids: list[list[str]] = []
    for a, b in zip(row_idx, row_idx[1:]):
        mids.append([v for k, v in seq[a + 1:b] if k == "frag"])
    prefix_of: list[list[str]] = [[] for _ in row_idx]
    suffix_of: list[list[str]] = [[] for _ in row_idx]
    # 表首之前的碎片 → 首行的首段
    prefix_of[0] = [v for k, v in seq[:row_idx[0]] if k == "frag"]
    # 表末之后的碎片 → 末行的末段（开了括号的说明单元格未闭合，丢弃）
    tail = [v for k, v in seq[row_idx[-1] + 1:] if k == "frag"]
    if tail and bracket_balance(tail[0]) <= 0:
        suffix_of[-1] = tail[0:1]
    for i, m in enumerate(mids):
        if not m:
            continue
        if len(m) >= 2:
            # 两块碎片：第一块是本行末段，后面的归下一行
            suffix_of[i] = m[0:1]
            prefix_of[i + 1] = m[1:]
            continue
        f = m[0]
        bal = bracket_balance(f)
        if bal > 0:                       # 开了括号没闭合 → 下一行的首段
            prefix_of[i + 1] = m
        elif bal < 0:                     # 带右括号 → 本行的末段
            suffix_of[i] = m
        else:
            cur = seq[row_idx[i]][1]
            nxt = seq[row_idx[i + 1]][1]
            if cur["needs"]:
                suffix_of[i] = m
            elif nxt["needs"]:
                prefix_of[i + 1] = m
            else:
                prefix_of[i + 1] = m

    # —— 3. 组装行 ——
    for i, ri in enumerate(row_idx):
        info = seq[ri][1]
        prefix = "".join(prefix_of[i])
        suffix = "".join(suffix_of[i])
        rest = info["rest"]
        lvl = info["level"]
        if not rest:
            continue
        if len(rest) == 1:
            inline = rest[0]
            wrapped = prefix + suffix
            # 只有 1 个词条：折行的是「专业」还是「目标」？用专业词典消歧
            if known(inline) and not known(wrapped):
                major, target = inline, wrapped
            elif known(wrapped) and not known(inline):
                major, target = wrapped, inline
            else:
                major, target = inline, wrapped
        else:
            major = rest[0]
            target = prefix + "".join(rest[1:]) + suffix

        if not target or not major:
            continue
        if len(target) > 80 or re.search(r"\d{4}", target):
            continue
        if re.fullmatch(r"[\d\.\-%]+", target):
            continue
        if any(t in TOTAL_WORDS for t in (major, target)):
            continue
        # 「（二年制）」是专科的显式标记
        if "二年制" in major:
            lvl = "专科生"
        elif "四年制" in major:
            lvl = "本科生"
        rows.append({
            "major": normalize_name(major),
            "major_raw": major,
            "college": info["college"],
            "target": target,
            "target_type": tbl.metric,
            "level_prefix": lvl,
            "line": info["line"],
            "caption": tbl.caption,
        })
    return rows


def build_orphan_name(tokens: list[str]) -> tuple[str, str]:
    """把折行碎片拼回专业名；顺带抽出其中的学院名。

    「数据科学与大数据技」+「计算机学院 术」→ ("数据科学与大数据技术", "计算机学院")
    """
    college = ""
    rest: list[str] = []
    for t in tokens:
        if not college and is_college_tail(t):
            college = t
        else:
            rest.append(t)
    return "".join(rest), college


def is_orphan_name_line(s: str) -> bool:
    """只有专业名、没有数字的独立行 —— 多半是折行的专业名（上下行包裹）。

    例（宁波职院表1-2，两栏布局）：
        物流管理                          <- 专业名第 1 段
        45 100.00% 工艺美术品设计 82 100.00%
        （供应链管理）                     <- 专业名第 2 段
    也可能混着学院名：「计算机学院 术」。
    """
    if not s or is_noise(s):
        return False
    if is_header_line(s):
        return False
    if any(p.match(s) for p in BLOCK_END_RESETS):
        return False
    toks = s.split()
    if not toks:
        return False
    for t in toks:
        if NUM_TOKEN.match(t) or PCT_TOKEN.match(t):
            return False
    n = normalize_name("".join(toks))
    if not n or n in TOTAL_WORDS:
        return False
    if any(w in n for w in ("总计", "合计", "小计", "总体", "全校")):
        return False
    if is_college_tail(n):
        return False
    return True


def major_is_first(header: str) -> bool:
    """表头里「专业」排在「学院」之前 → 行内顺序是 [专业, 学院]。

    例：表2-13「2023届普通本科专业就业率100%专业」表头是
    「专业 所在学院 毕业生人数 就业率」，行是「高分子材料与工程 材料学院 46 100%」。
    """
    h = re.sub(r"\s+", "", header)
    i_maj = -1
    for k in ("专业名称", "本科专业", "专业"):
        j = h.find(k)
        if j >= 0:
            i_maj = j
            break
    i_col = -1
    for k in ("所在学院", "学院名称", "二级学院", "所在院系", "院系", "学院"):
        j = h.find(k)
        if j >= 0:
            i_col = j
            break
    if i_maj < 0 or i_col < 0:
        return False
    return i_maj < i_col


def is_caption(s: str) -> bool:
    """表题识别：`表1-6 …` 或 `表5 …`。

    单编号表题必须同时含「专业」和指标词才认，避免把「表3 各学院人数」
    这类无关表当成分专业表——那会凭空造出指标行。
    """
    if CAPTION_RE.match(s):
        return True
    if not re.match(r"^表\s*\d+(?![\d\-–])\s", s):
        return False
    return "专业" in s and any(k in s for k in
                              ("落实率", "就业率", "去向", "深造", "升学",
                               "薪资", "薪酬", "收入", "相关度", "满意度"))


DIST_HEADER_WORDS = ("协议和合同", "升学", "自主", "创业", "灵活",
                     "暂不", "待就业", "签约", "出国", "深造")


def is_distribution_table(lines: list[str], start: int, span: int = 14) -> bool:
    """表头里出现「构成类」词表时，判定为分布表（多列构成），整表不可当率表。

    ★ 这类表不是率表。典型是「毕业去向分布」：
        专业 | 协议和合同就业 | 升学 | 自主创业 | 灵活就业 | 暂不就业 | 待就业
      抽成文本后变成
        软件技术 48.86% / 49.62% / 0.00% / 0.00% / 0.00% / 0.00%
      第一个百分比只是「协议和合同就业」占比，**不是落实率**。
      按率表读会把 52.10% 当成落实率入库 —— BB54 值域检查抓的就是它
      （杭州职业技术学院 2023 整表如此，67 行全错）。

    为什么不用「后面跟着一串裸百分比」来判：温州大学 2023 表3-2（专业相关度）
    是正常率表，但表尾跟着一段**图表数据标签**（`66.67%` `72.86%` …），
    按裸百分比判会把整张率表误杀（实测 relatedness 126→81 行）。
    词表判据只认「同一行里出现 ≥3 个构成类词」，图表标签和率表都不会命中。
    """
    # 表题里写了「落实率」= 这张表带率列，不能整表丢弃。
    # 嘉兴大学 表1-9「各专业毕业去向及落实率分布」就是「6 个分项 + 落实率」
    # 的合并版式，按分布表整表跳过会把整校归零（实测 56 行 → 0）。
    if "落实率" in lines[start]:
        return False
    for s in lines[start:start + span]:
        hits = sum(1 for w in DIST_HEADER_WORDS if w in s)
        # 必须是「表头行」而不是叙述句：正文里也常写
        # 「协议和合同就业、升学、自主创业、灵活就业、暂不就业、待就业六类」，
        # 按词表一判就会把紧跟其后的正常率表误杀（嘉兴大学 2023 整校归零）。
        looks_header = (hits >= 3 and len(s) <= 60
                        and not re.search(r"[。，、；：]", s)
                        and len(s.split()) <= 14)
        if looks_header:
            return True
        if is_caption(s) and s != lines[start]:
            break          # 已进入下一张表
    return False


def looks_columnar(lines: list[str]) -> bool:
    """判断 PDF 文本层是不是「一格一行」的纵排表格。

    同一份就业质量报告，huaue 托管的 PDF 抽出的是
        `美术学(师范) 73 73 100.00%`（一行一条）；
    校方原件抽出的是
        `美术与设计学院` / `美术学(师范)` / `73` / `73` / `100.00%`（一格一行）。
    两种排版必须用不同预处理，否则校方原件会整表解析出 0 行。
    """
    only_cell = sum(1 for s in lines if re.fullmatch(
        r"\d+(?:\.\d+)?%?", s.strip()))
    inline = sum(1 for s in lines
                 if re.search(r"\d+\.\d{1,2}\s*%", s) and len(s.split()) >= 3)
    return only_cell >= 10 and only_cell > inline * 2


def collapse_columnar(lines: list[str]) -> list[str]:
    """把纵排单元格拼回「一行一条」，再交给既有解析器。

    只在表格内部拼接；表题、表头、页码、噪声行都作为边界 flush，
    避免把跨页内容粘成一条假记录。**不修改任何数字**，只加空格。
    """
    out: list[str] = []
    buf: list[str] = []
    in_text_table = False   # 文本去向表的折行有专门解析器，绝不能先拼行

    def flush() -> None:
        if buf:
            out.append(" ".join(buf))
            buf.clear()

    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        if is_caption(s):
            flush()
            prof = caption_profile(s)
            in_text_table = bool(prof and prof[0] == "text")
            out.append(s)
            continue
        if in_text_table:
            if is_block_end(s):
                in_text_table = False
            out.append(s)
            continue
        pct = bool(re.search(r"\d+\.\d{1,2}\s*%", s))
        # ★ 单元格本身就是纯数字/百分比，不能当成页码噪声或章节分隔符。
        #   反例：`100.00%` 会命中 BLOCK_END_RESETS 的 `^\d+\.`，
        #   `73` 会命中 NOISE_RE 的 `^\d{1,4}$`，一格一行就全被 flush 掉。
        cell = bool(re.fullmatch(r"\d+(?:\.\d+)?%?", s))
        boundary = ((is_noise(s) and not cell) or TOC_RE.search(s)
                    or is_caption(s)
                    or (not cell and any(p.match(s) for p in BLOCK_END_RESETS))
                    or is_header_line(s) or s in HEADER_VOCAB
                    or bool(HEADER_TAIL_RE.match(s)))
        if boundary:
            flush()
            out.append(s)
            continue
        buf.append(s)
        if pct:
            flush()
    flush()
    return out


# ── 纵排「分布表」的行重组 ──────────────────────────────────────
# ★ 2026-12-15 真实事故（NCSS 批量回源后发现）：
#   郑州财经学院 2023 表2-1-4「各专业毕业去向及落实率分布」在 PDF 文本层里是
#   **一格一行**：
#       专业 | 升学 | 协议和合同就业 | 待就业 | 灵活就业 | 自主创业 | 毕业去向落实率
#       酒店管理 | 4.11% | 82.19% | 0.00% | 12.33% | 1.37% | 100.00%
#   collapse_columnar 只在「遇到百分比就 flush」，于是第一格 `酒店管理 4.11%`
#   单独成行，后面 5 个百分比各自成行。解析器取「本组最后一个百分比」时，
#   拿到的是 **第一个百分比 4.11%（升学率）**，而不是落实率 100.00% ——
#   方向完全反了：酒店管理被记成落实率 4.11%（全省最差），
#   郑州财经学院 48 条专业级落实率全部取错。
#
#   郑州经贸学院 2023 表1-9 同一版式（播音与主持艺术 94.87% ← 实为落实率 98.08%）。
#
# 修法：纵排表里，**同一个数据行**是「名称 + N 个百分比」，
#   N = 表头里的百分比列数。`collapse_columnar` 不能按「遇到百分比就 flush」，
#   必须按「表头列数」把整行收满再 flush。
#
#   判据（全部来自原文，不猜）：
#     (a) 表头行里出现的百分比列名个数（升学/协议和合同就业/待就业/灵活就业/
#         自主创业/毕业去向落实率…）→ 该表每行的百分比个数；
#     (b) 只有「本行有名称 + 后面跟着一串纯百分比」时才收满一行；
#     (c) 收不满就不 flush（留给既有逻辑按旧路径处理）。
#
#   风险控制：**只对「表头明确是分布表（有 ≥2 个构成类分项列）」启用**，
#   普通率表（专业 | 人数 | 人数 | 落实率）仍走旧路径，避免把真行拆坏。
PCT_COLUMN_WORDS = ("升学", "协议和合同就业", "协议和合同", "待就业", "灵活就业",
                    "自主创业", "自主", "创业", "暂不就业", "出国", "出境",
                    "就业", "升学率", "落实率")
# 构成类分项（用于判断「这是分布表」）：出现 ≥2 个即认为是分布表
DISTRIB_COLS = ("升学", "协议和合同就业", "待就业", "灵活就业", "自主创业",
                "暂不就业", "创业", "出国")


def _header_pct_col_count(lines: list[str], start: int, span: int = 16) -> int:
    """从表头区数出「每行的百分比列数」。

    难点（2026-12-15 实测）：纵排 PDF 的表头会被拆行并在词中间插空格：
        郑州经贸学院：`协议和合同 就业 升学 灵活 就业 自主 创业 待就 业 毕业去 向`
                        `落实率`
        郑州财经学院：`升学 协议和合同就业 待就业 灵活就业 自主 创业 毕业去 向`
                        `落实率`
    所以必须**先去空格再匹配**，且表头可能横跨多行，要合并命中。

    规则：
      - 只扫表头区（遇到第一个含数字的行就停，避免把表体当成表头）；
      - 构成类分项词去重（「自主创业」与「创业」算同一列）；
      - 有末列「落实率/就业率」才 +1；
      - 合计 ≥3 才启用按列数收行（普通率表只有 1 个率列，不启用）。
    """
    merged: set[str] = set()
    has_rate = False
    seen = 0
    for s in lines[start:start + span]:
        t = s.strip()
        if not t:
            continue
        # 表体起点：含数字的行不是表头
        if re.search(r"\d", t):
            break
        flat = re.sub(r"\s+", "", t)
        if len(flat) > 120:
            continue
        merged |= {w for w in DISTRIB_COLS if w in flat}
        if "落实率" in flat or "就业率" in flat:
            has_rate = True
        seen += 1
        if seen > 8:
            break
    if "自主创业" in merged:
        merged.discard("自主")
    if "创业" in merged and "自主创业" in merged:
        merged.discard("创业")
    n = len(merged) + (1 if has_rate else 0)
    return n if n >= 3 else 0


def collapse_distribution_rows(lines: list[str]) -> list[str]:
    """把纵排「分布表」的一格一行，重组成「名称 + 全部百分比」一行。

    只处理满足下列全部条件的表：
      - 表题含「专业」且口径是率表；
      - 表头能数出 ≥3 个百分比列（构成类分项 ≥2 且有末列落实率/就业率）；
      - 表体行是「名称 + 一串纯百分比」。

    不满足的表原样返回，行为与旧路径完全一致。
    """
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        s = lines[i].strip()
        if not is_caption(s) or "专业" not in s:
            out.append(s)
            i += 1
            continue
        prof = caption_profile(s)
        if not prof or prof[0] == "text":
            out.append(s)
            i += 1
            continue
        j = i + 1
        ncols = _header_pct_col_count(lines, j)
        out.append(s)
        i += 1
        if not ncols:
            continue
        # —— 收集表体：直到下一张表题/章节/注/数据来源 ——
        cur: list[str] = []       # 当前行的全部 token（名字 + 已收百分比）
        cur_name = ""             # 当前行的名字部分
        cur_pcts: list[str] = []
        started = False

        def emit() -> None:
            nonlocal cur, cur_name, cur_pcts, started
            if cur_name:
                out.append(" ".join([cur_name] + cur_pcts))
            elif cur_pcts:
                out.append(" ".join(cur_pcts))
            cur, cur_name, cur_pcts, started = [], "", [], False

        while i < n:
            t = lines[i].strip()
            if not t:
                i += 1
                continue
            if is_caption(t) or t.startswith("数据来源") or t.startswith("注"):
                break
            if is_block_end(t) and not PCT_TOKEN.match(t):
                break
            # 表头行/表头碎片：原样吐出，并结束当前行
            if is_header_line(t) or t in HEADER_VOCAB or HEADER_TAIL_RE.match(t):
                emit()
                out.append(t)
                i += 1
                continue
            pcts = [x for x in t.split() if PCT_TOKEN.match(x)]
            if pcts:
                names = [x for x in t.split() if not PCT_TOKEN.match(x)]
                if names and _CJK_RE.search(" ".join(names)):
                    # 行首（名字 + 本行第一个百分比）
                    emit()
                    cur_name = " ".join(names)
                    cur_pcts = list(pcts)
                    started = True
                else:
                    # 续行：只有百分比，接到当前行
                    if not started:
                        cur_pcts = list(pcts)
                        started = True
                    else:
                        cur_pcts.extend(pcts)
                    # 收满即成行
                    if len(cur_pcts) >= ncols:
                        emit()
                i += 1
                continue
            # 无百分比：表头续行或噪声
            emit()
            out.append(t)
            i += 1
        emit()
    return out


def parse_file(txt: str) -> tuple[list[dict], list[dict], dict]:
    num_rows: list[dict] = []
    txt_rows: list[dict] = []
    diag = {"wrapped_skipped": 0, "no_profile": 0, "caption_ambig": 0,
            "dist_row": 0, "dist_table": 0, "caption_joined": 0,
            "prose_skipped": 0}

    raw_lines = txt.split("\n")
    lines = collapse_columnar(raw_lines) if looks_columnar(raw_lines) else raw_lines
    # ★ 2026-12-15：纵排「分布表」必须先按表头列数把整行收回来，
    #   否则取到的是**第一个分项**（如升学率 4.11%）而不是末列落实率。
    if looks_columnar(raw_lines):
        lines = collapse_distribution_rows(lines)
    i = 0
    tbl: Table | None = None
    cur_level = ""
    pending_orphan: list[str] = []   # 折行专业名的上半段（上一行的孤立行）

    def flush(t: Table | None) -> None:
        if not t:
            return
        if not t.metric:
            # 表头也没给出口径 → 整表丢弃
            return
        if t.kind == "text":
            for r in parse_text_rows(t.lines, t, is_known_major):
                r["level_scope"] = (r.get("level_prefix") or t.level
                                    or t.row_level or t.marker_level
                                    or cur_level or "全体")
                r.pop("level_prefix", None)
                txt_rows.append(r)
            return
        for r in t.rows:
            # ★ 层次必须在**解析该行的那一刻**定，不能等到 flush 时再定。
            #   2026-12-15 实测事故（河南工业大学 2023 表3-2）：表里先「硕士」段
            #   （本校硕士平均 80.79、食品科学与工程 95.24…）再「本科」段
            #   （本校本科平均 73.13、土木工程 91.75…）。旧实现把层次放在
            #   flush 时按 marker_level 取，**最后一个标记覆盖全表** →
            #   硕士段 8 行全被标成「本科生」，等于把研究生就业画像挂到
            #   本科招生专业上（与安徽财经 2023 的串层是同一类事故）。
            #   现在解析时就把当时的层次上下文记进行内（level_ctx）。
            r["level_scope"] = (t.level
                                or r.get("level_ctx")
                                or "全体")
            r.pop("level_prefix", None)
            r.pop("level_ctx", None)
            num_rows.append(r)

    while i < len(lines):
        s = lines[i].strip()
        i += 1
        if is_noise(s) or TOC_RE.search(s):
            # 文本表必须保留页码/页眉行作为「折行片段的边界」：
            # 否则跨页时上一行的末段会被误并到下一行的首段
            if (tbl is not None and tbl.kind == "text"
                    and not TOC_RE.search(s)):
                tbl.lines.append(s)
            continue

        if is_caption(s):
            flush(tbl)
            tbl = None
            # ★ 表号与表题分两行时先合并再判口径。
            #   旧实现只看表号行：`"专业" not in "表1- 3"` 成立 → 计 no_profile
            #   后 continue，整张表被丢掉。温州理工 2023 有 16 张、
            #   浙江工商 2024 有 6 张、浙水院 2024 有 7 张、宁职 2025 有 3 张。
            if CAPTION_NUM_ONLY.match(s) and i < len(lines):
                nxt = lines[i].strip()
                if (nxt and not is_caption(nxt) and not is_header_line(nxt)
                        and not TOC_RE.search(nxt)
                        and len(nxt) <= 60 and _CJK_RE.search(nxt)
                        and (not is_noise(nxt) or YEAR_TITLE_RE.match(nxt))):
                    s = s + " " + nxt
                    i += 1
                    diag["caption_joined"] = diag.get("caption_joined", 0) + 1
            if "专业" not in s:
                diag["no_profile"] += 1
                continue
            prof = caption_profile(s)
            if prof is None:
                # 表题只说「分专业…情况」，口径由表头决定
                prof = ("num", "")
                diag["caption_ambig"] += 1
            tbl = Table()
            tbl.caption = s
            tbl.kind, tbl.metric = prof
            tbl.level = detect_level(s)
            # 表头词表在「本行到下一张表题之间」，所以从当前行开始扫
            if prof[0] == "pct" and is_distribution_table(lines, i - 1):
                tbl.dist = True
                diag["dist_table"] = diag.get("dist_table", 0) + 1
            cur_level = ""
            continue

        if tbl is None:
            continue

        # ★ 还没见到表头行时，一律不当表体行处理。
        #   表题与表头之间常夹着正文段落（宁波职业技术学院 2023 表1-2 上方那句
        #   「…其中，人工智能技术服务、物联网应用技术、电子商务…」），
        #   段落里没有数字、只有末尾的百分比，会被当成「名字 + 率」的表格行。
        #   但表头行本身必须先放过 —— 否则表头永远填不上，整表被判成无表头。
        if tbl.kind != "text" and not tbl.header.strip() \
                and not is_header_line(s, tbl.kind):
            continue

        if is_block_end(s):
            # 表题与表头之间可能夹一个折行的表头首段（宁波职院 2023 表1-2：
            # `表1-2 …落实率` / `就业人` / `专业名称 就业率（%）…` / `数`）。
            # 此时 tbl 还没有表头，这一行既不是表体也不是真正的块尾。
            if not tbl.header.strip():
                continue
            flush(tbl)
            tbl = None
            continue

        # 表头行（可能跨多行）
        if is_header_line(s, tbl.kind):
            tbl.header += " " + s
            if tbl.kind != "text":
                if tbl.metric in ("", "graduation_rate") and \
                        tbl.caption and not any(
                            k in tbl.caption for k, _ in CAPTION_PROFILE):
                    hp = header_profile(s)
                    if hp:
                        tbl.kind, tbl.metric = hp
                lv = detect_level(s)
                if lv:
                    tbl.level = lv
            continue

        if tbl.kind == "text":
            tbl.lines.append(s)
            continue

        # ★ 分布表整表跳过（见 is_distribution_table 的说明）。
        #   一旦认定，本表后续所有行都不再当率表处理 —— 这类表常在跨页处
        #   重复表头（`专业` / `协议和合同就业…`），重复表头之后仍是分布表。
        if tbl.dist:
            continue

        # 折行的专业名：只有名字没有数字的孤立行
        if is_orphan_name_line(s):
            pending_orphan = s.split()
            continue

        # 本行下方也可能是折行专业名的下半段
        orphan_after: list[str] = []
        if i < len(lines) and is_orphan_name_line(lines[i].strip()):
            orphan_after = lines[i].strip().split()

        tokens = s.split()
        groups = split_groups(tokens)
        if not groups:
            continue

        # 单词行：学历分段标记 / 学院名单独成行
        if len(groups) == 1 and not groups[0][1] and not groups[0][2] \
                and len(groups[0][0]) == 1:
            w = groups[0][0][0]
            if w in LEVEL_MARKERS:
                tbl.marker_level = LEVEL_MARKERS[w]
                cur_level = LEVEL_MARKERS[w]
                continue
            if w in LEVEL_WORDS:
                cur_level = LEVEL_PREFIX[w]
                tbl.marker_level = cur_level
                continue
            if is_college_tail(w):
                continue

        skip_orphan = False
        orphan_college = ""
        major_first = major_is_first(tbl.header)
        for names, nums, pcts in groups:
            if not names:
                # 该组缺专业名 → 用上下行折行的孤立行补
                cand_toks = pending_orphan + orphan_after
                if not cand_toks:
                    continue
                cand, orphan_college = build_orphan_name(cand_toks)
                if not cand:
                    continue
                names = [cand]
                pending_orphan = []
                if orphan_after:
                    orphan_after = []
                    skip_orphan = True
            names = merge_split_names(names)
            if not names:
                continue
            # ★ 缺人数 + 带顿号/叙述词 → 是正文句子，不是表体行。
            #   宁波职业技术学院 2023 表1-2 上方那句「…其中，人工智能技术服务、
            #   物联网应用技术、电子商务…」被当成了一行，落库后变成
            #   「电子信息工程技术 100.0%」，与真行（96.73%）互相冲突。
            if not nums and is_prose_line(" ".join(names)):
                diag["prose_skipped"] += 1
                continue
            lvl_prefix = ""
            if names[0] in LEVEL_WORDS:
                lvl_prefix = LEVEL_PREFIX[names[0]]
                names = names[1:]
            if not names:
                continue

            if major_first:
                major = names[0]
                college = " ".join(names[1:])
            else:
                major = names[-1]
                college = " ".join(names[:-1])
            if college and not is_college_tail(college):
                college = ""
            if orphan_college:
                college = orphan_college
            # 括号前缀是学院名：（现代粮食产业学院）食品质量与安全(...)
            if not college:
                m = re.match(r"^[(（]([^()（）]*(?:学院|校区|分校))"
                             r"[)）]\s*(.+)$", major)
                if m:
                    college = m.group(1)
                    major = m.group(2)
            mnorm = normalize_name(major)
            if not mnorm or len(mnorm) < 2:
                continue
            if mnorm in TOTAL_WORDS:
                if mnorm in LEVEL_MARKERS:
                    tbl.marker_level = LEVEL_MARKERS[mnorm]
                    cur_level = LEVEL_MARKERS[mnorm]
                continue
            if re.fullmatch(r"[\d\.\-%]+", mnorm):
                continue
            # ★ 单位名不是专业名。双栏表右侧一列末尾常带一行「全校 4008 98.72%」，
            #   宁波职业技术学院 2023 表1-2 就是如此 —— 它会被当成「全校」这个专业
            #   落库。TOTAL_WORDS 只管表级汇总词，管不到行级。
            if mnorm in TOTAL_WORDS or mnorm.endswith(("全校", "全院", "总计",
                                                       "合计", "小计", "平均")):
                continue
            if is_college_tail(mnorm) and not college:
                continue
            if lvl_prefix:
                tbl.row_level = lvl_prefix

            rec = {
                "major": mnorm,
                "major_raw": major,
                "college": college,
                "line": s,
                "caption": tbl.caption,
                "header": tbl.header.strip(),
                # ★ 2026-12-15：把**此刻**的层次上下文记进行内。
                #   表里先「硕士」段后「本科」段时，flush 时统一取 marker_level
                #   会让后一段的标记覆盖全表（河南工业大学 2023 表3-2 踩坑）。
                "level_ctx": (lvl_prefix or tbl.row_level or tbl.marker_level
                              or cur_level or ""),
            }
            if tbl.kind == "num":
                if not nums:
                    continue
                val = float(nums[-1])
                if not (1000 <= val <= 200000):
                    continue
                if "平均" in mnorm:
                    continue
                rec["value"] = val
                rec["values"] = [val]
                rec["metric"] = tbl.metric
            else:
                if pcts:
                    value = pcts[-1]
                    # 分布表的最后一个百分比是分项不是率 → 整行丢弃
                    if not rate_row_ok(pcts, value):
                        diag["dist_row"] += 1
                        continue
                elif tbl.metric == "major_relatedness" and nums:
                    value = float(nums[-1])
                else:
                    continue
                if not (0 < value <= 100):
                    continue
                rec["value"] = value
                rec["values"] = pcts
                rec["metric"] = tbl.metric
                # 表头同时含深造率与就业率时，倒数第二个百分比是深造率
                h = tbl.header
                if ("深造率" in h or "升学率" in h) and "就业率" in h \
                        and len(pcts) >= 2:
                    rec["further_study_value"] = pcts[-2]
                role = count_role(h)
                if role and len(nums) >= 2:
                    if role == "emp_first":
                        rec["employed_count"] = int(float(nums[0]))
                        rec["grad_count"] = int(float(nums[1]))
                    else:
                        rec["grad_count"] = int(float(nums[0]))
                        rec["employed_count"] = int(float(nums[1]))
            tbl.rows.append(rec)
        if skip_orphan:
            i += 1
        elif orphan_after:
            pending_orphan = orphan_after
    flush(tbl)
    return num_rows, txt_rows, diag


def load_major_vocab() -> tuple[dict[str, str], dict[str, str]]:
    con = sqlite3.connect(DB)
    by_name: dict[str, str] = {}
    for mid, nm in con.execute("SELECT major_id, name FROM core_major"):
        by_name.setdefault(normalize_name(nm), mid)
    by_base: dict[str, str] = {}
    for mid, nm in con.execute(
            "SELECT major_id, base_name FROM core_program GROUP BY major_id, base_name"):
        by_base.setdefault(normalize_name(nm), mid)
    con.close()
    return by_name, by_base


def strip_trailing_paren(name: str) -> str:
    """去掉末尾的括号内容（可嵌套）：
    学前教育(平湖师范学院(联培)) -> 学前教育"""
    cur = name
    while cur.endswith(")") and "(" in cur:
        depth = 0
        start = -1
        for j in range(len(cur) - 1, -1, -1):
            if cur[j] == ")":
                depth += 1
            elif cur[j] == "(":
                depth -= 1
                if depth == 0:
                    start = j
                    break
        if start < 0:
            break
        cur = cur[:start].strip()
    return cur


def resolve_major(name: str, by_name: dict[str, str],
                  by_base: dict[str, str]) -> tuple[str, str]:
    n = normalize_name(name)
    if n in by_name:
        return by_name[n], "core_major"
    if n in by_base:
        return by_base[n], "core_program"
    # 报告里的专业名可能带「（联培）/（合作）/（XX学院）」等限定，库内另列
    tail = strip_trailing_paren(n)
    if tail and tail != n:
        if tail in by_name:
            return by_name[tail], "core_major_notrail"
        if tail in by_base:
            return by_base[tail], "core_program_notrail"
    base = re.sub(r"\([^)]*\)", "", n).strip()
    if base and base in by_name:
        return by_name[base], "core_major_base"
    if base and base in by_base:
        return by_base[base], "core_program_base"
    for sep in ("(", "·", "—", "-"):
        if sep in base:
            head = base.split(sep)[0].strip()
            if len(head) >= 2:
                if head in by_name:
                    return by_name[head], "core_major_prefix"
                if head in by_base:
                    return by_base[head], "core_program_prefix"
    return "", "unmatched"


def verified_jysd_hosts() -> set[str]:
    """official_urls.json 中带 verify_via 的 jysd 子域 = 校方官网已背书。

    ★ jysd.com 不是 edu.cn，单看域名会被 host_class 判成 media_quote，
      于是「校方就业网原文」抽出来的指标又被降级成第三方转载。
      与 collector / data_authority_audit 保持同一核验口径。
    """
    fp = ROOT / "data" / "employment" / "official_urls.json"
    out: set[str] = set()
    if not fp.exists():
        return out
    for e in json.loads(fp.read_text(encoding="utf-8")):
        if not e.get("verify_via"):
            continue
        h = (re.match(r"https?://([^/]+)", e.get("url") or "") or [None, ""])[1]
        if h and h.lower().endswith(".jysd.com"):
            out.add(h.lower())
    return out


def verified_school_alt_hosts() -> set[str]:
    """official_urls.json 中带 verify_via 的**非 edu.cn / 非 jysd** 校方自有域。

    与 verified_jysd_hosts 同一条纪律：manifest 里写了 verify_via 才算
    校方背书（collector 已实抓该页确认链出）。不在此集合内的一律 media_quote。
    """
    fp = ROOT / "data" / "employment" / "official_urls.json"
    out: set[str] = set()
    if not fp.exists():
        return out
    for e in json.loads(fp.read_text(encoding="utf-8")):
        if not e.get("verify_via"):
            continue
        h = (re.match(r"https?://([^/]+)", e.get("url") or "") or [None, ""])[1]
        if not h:
            continue
        h = h.lower()
        if ".edu.cn" in h or h.endswith(".jysd.com"):
            continue
        out.add(h)
    return out


def host_class(url: str | None) -> str:
    if not url:
        return "media_quote"
    m = re.match(r"https?://([^/]+)", url)
    host = (m.group(1) if m else "").lower()
    if ".edu.cn" in host:
        return "official_school"
    if ".gov.cn" in host:
        return "official_edu"
    if host.endswith(".jysd.com") and host in verified_jysd_hosts():
        return "official_school"
    # ★ 高校自建但不挂 edu.cn 的域名（民办/职业院校常见）。
    #   温州职业技术大学 www/jy.wzvtc.cn、浙江宇翔 zjyxxy.com.cn、
    #   浙江广厦 guangshaxy.com —— 台账 AUTH-SCHOOL-ALT-001 已确立这一类，
    #   采信前提是「校方官网真实链出该子域」（verify_via 已核验）。
    #   不做 `.cn` 通配：那是公共后缀，通配等于放行全中国。
    if host in verified_school_alt_hosts():
        return "official_school"
    return "media_quote"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()

    by_name, by_base = load_major_vocab()
    global _BY_NAME, _BY_BASE
    _BY_NAME, _BY_BASE = by_name, by_base
    status = {}
    if STATUS.exists():
        for s in json.loads(STATUS.read_text(encoding="utf-8")):
            if s.get("txt_path"):
                status[Path(s["txt_path"]).name] = s

    num_out: list[dict] = []
    txt_out: list[dict] = []
    num_unmatched: list[dict] = []
    txt_unmatched: list[dict] = []
    diags: dict[str, int] = {}
    files = sorted(REPORTS.glob("*.txt"))
    # ★ 只抽「仍被 status 追踪」的正文。
    #   报告换源后，旧的第三方转载 txt 还留在 reports/ 里，但它已经不在
    #   status 里了 → 没有 pdf_url → 会被判成 media_quote，且来源不可溯。
    #   继续抽它等于让已官方化的报告又被第三方版本污染一次
    #   （温州大学 2023 就同时抽出了官方行和 huaue 行）。
    #
    #   判据不能只看「文件名在不在 status 里」：有些报告的 status 有记录
    #   但没写 txt_path（嘉兴大学 2024、浙江科技大学 2025、广厦 2025），
    #   一律跳过会把真数据丢掉。所以只跳过「同校同届已有别的 txt 被追踪」
    #   的那一份 —— 那才是被换源后的旧文件。
    def _pair(name: str) -> tuple[str, int] | None:
        m = re.match(r"(.+?)_(\d{4})_([0-9a-f]{8})", name[:-4] if name.endswith(".txt") else name)
        return (m.group(1), int(m.group(2))) if m else None

    tracked_pairs = {_pair(Path(s["txt_path"]).name)
                     for s in status.values() if s.get("txt_path")}
    skipped_untracked = 0
    for fp in files:
        if fp.name not in status and _pair(fp.name) in tracked_pairs:
            skipped_untracked += 1
            continue
        txt = fp.read_text(encoding="utf-8", errors="ignore")
        num_rows, txt_rows, diag = parse_file(txt)
        if not num_rows and not txt_rows:
            continue
        st = status.get(fp.name, {})
        m = re.match(r"(.+?)_(\d{4})_([0-9a-f]{8})", fp.stem)
        school = st.get("school") or (m.group(1) if m else fp.stem)
        grad_year = st.get("grad_year") or (int(m.group(2)) if m else None)
        pdf_url = st.get("pdf_url")
        # ★ 正文页已官方化、但 PDF 仍指向 huaue 的（宁波职院 2023/2024：
        #   校方站只发正文不发附件），来源应以校方正文页为准。
        #   否则同一份原文抽出的行被标成 media_quote，回采永远「不算数」。
        #
        #   反向不能做：pdf_url 已经是校方 PDF 时**不得**改写成 official_url。
        #   两者指向同一份报告的两种载体，写哪一个都是「同一来源」，但改了
        #   source_url 就会让表上唯一键（…, value_num, source_url）变成新行，
        #   旧行既不在 matched 也不在 quarantine-stale 的清理范围内，
        #   结果同一指标存活两份 → AV09 直接爆（温州大学 2023 曾 +250 行）。
        if st.get("official_url") and not (
                (pdf_url or "").startswith("http")
                and host_class(pdf_url) != "media_quote"):
            pdf_url = st["official_url"]
        stype = host_class(pdf_url)
        for k, v in diag.items():
            diags[k] = diags.get(k, 0) + v
        for bucket, out, un in ((num_rows, num_out, num_unmatched),
                                (txt_rows, txt_out, txt_unmatched)):
            for r in bucket:
                mid, how = resolve_major(r["major"], by_name, by_base)
                rec = {
                    **r,
                    "school": school,
                    "grad_year": grad_year,
                    "major_id": mid,
                    "match_kind": how,
                    "source_title": st.get("title"),
                    "source_url": pdf_url,
                    "source_type": stype,
                }
                (out if mid else un).append(rec)

    Path(OUT_NUM).write_text(json.dumps(num_out, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    Path(OUT_TXT).write_text(json.dumps(txt_out, ensure_ascii=False, indent=1),
                              encoding="utf-8")
    Path(OUT_NUM_UNMATCH).write_text(
        json.dumps(num_unmatched, ensure_ascii=False, indent=1), encoding="utf-8")
    Path(OUT_TXT_UNMATCH).write_text(
        json.dumps(txt_unmatched, ensure_ascii=False, indent=1), encoding="utf-8")

    from collections import Counter
    print("files", len(files), f"（跳过未被 status 追踪的 {skipped_untracked} 个）")
    print("numeric rows", len(num_out), "unmatched", len(num_unmatched))
    print("  by metric", Counter(r["metric"] for r in num_out))
    print("  by level", Counter(r["level_scope"] for r in num_out))
    print("  schools", len(set(r["school"] for r in num_out)))
    print("  by match", Counter(r["match_kind"] for r in num_out))
    print("  distinct majors", len(set(r["major_id"] for r in num_out)))
    print("text rows", len(txt_out), "unmatched", len(txt_unmatched))
    print("  by type", Counter(r["target_type"] for r in txt_out))
    print("  schools", len(set(r["school"] for r in txt_out)))
    print("diag", diags)
    if args.debug:
        for r in num_unmatched[:30]:
            print("  UNMATCHED-N", r["school"], r["metric"], r["major"], "|", r["line"][:60])
        for r in txt_unmatched[:30]:
            print("  UNMATCHED-T", r["school"], r["target_type"], r["major"], "|", r["line"][:60])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
