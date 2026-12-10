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


def merge_split_names(parts: list[str]) -> list[str]:
    out: list[str] = []
    for p in parts:
        if out and (p.startswith("（") or p.startswith("(")) and len(p) <= 14:
            out[-1] = out[-1] + p
        else:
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


def parse_file(txt: str) -> tuple[list[dict], list[dict], dict]:
    num_rows: list[dict] = []
    txt_rows: list[dict] = []
    diag = {"wrapped_skipped": 0, "no_profile": 0, "caption_ambig": 0,
            "dist_row": 0}

    lines = txt.split("\n")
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
            # 表题口径优先于行内标记（表题写「各专业本科毕业生」时，
            # 表内偶发的「研究生」字样不能把整表带偏）
            r["level_scope"] = (r.get("level_prefix") or t.level
                                or t.row_level or t.marker_level
                                or cur_level or "全体")
            r.pop("level_prefix", None)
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

        if CAPTION_RE.match(s):
            flush(tbl)
            tbl = None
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
            cur_level = ""
            continue

        if tbl is None:
            continue

        if any(p.match(s) for p in BLOCK_END_RESETS):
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


def host_class(url: str | None) -> str:
    if not url:
        return "media_quote"
    m = re.match(r"https?://([^/]+)", url)
    host = (m.group(1) if m else "").lower()
    if ".edu.cn" in host:
        return "official_school"
    if ".gov.cn" in host:
        return "official_edu"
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
    for fp in files:
        txt = fp.read_text(encoding="utf-8", errors="ignore")
        num_rows, txt_rows, diag = parse_file(txt)
        if not num_rows and not txt_rows:
            continue
        st = status.get(fp.name, {})
        m = re.match(r"(.+?)_(\d{4})_([0-9a-f]{8})", fp.stem)
        school = st.get("school") or (m.group(1) if m else fp.stem)
        grad_year = st.get("grad_year") or (int(m.group(2)) if m else None)
        pdf_url = st.get("pdf_url")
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
    print("files", len(files))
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
