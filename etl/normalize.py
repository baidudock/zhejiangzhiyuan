"""名称规范化与 ID 生成。

这里是整个数据地基最容易被低估的部分：同一所院校在不同年份、
不同来源里会写成十几种字符串。规范化规则一旦有歧义，
下游所有跨年趋势分析都会静默出错。
"""
from __future__ import annotations

import hashlib
import re
import unicodedata

# 括号内若命中这些词，说明是"层次标注"而非院校名的一部分，应剥离
_SUFFIX_HINTS = (
    "一流大学", "一流学科", "省重点", "中外合作", "独立学院",
    "2011计划", "示范性", "骨干校", "部省共建", "省部共建", "双一流",
    "省市共建", "民办", "公办", "省属", "市属", "重点建设", "应用型",
    "高水平", "双高", "特色", "转型", "试点",
)

# 括号内命中这些词的，是真实的办学地点/教学点，绝不能剥离
_KEEP_HINTS = ("教学点", "校区", "分校", "办学点", "学部")

_PAREN_TAIL = re.compile(r"[（(]\s*([^（）()]*?)\s*[)）]\s*$")


def to_halfwidth(s: str) -> str:
    """全角括号/空格转半角，便于统一处理。"""
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s)
    return s.replace("（", "(").replace("）", ")")


def strip_school_suffix(raw: str) -> tuple[str, list[str]]:
    """剥离院校名尾部的层次标注括号。

    浙江大学(一流大学建设高校) -> ('浙江大学', ['一流大学建设高校'])
    宁波大学(一流学科建设高校)(省重点建设高校) -> ('宁波大学', [...])
    北京大学医学部 -> ('北京大学医学部', [])
    """
    s = to_halfwidth(raw).strip()
    stripped: list[str] = []
    while True:
        m = _PAREN_TAIL.search(s)
        if not m:
            break
        inner = m.group(1)
        if any(h in inner for h in _KEEP_HINTS):
            break
        if not any(h in inner for h in _SUFFIX_HINTS):
            break
        stripped.append(inner)
        s = s[: m.start()].strip()
    return s, stripped


def normalize_school_key(name: str) -> str:
    """用于比对的强规范键：去括号标注、去空白、去常见分隔符。"""
    s, _ = strip_school_suffix(name)
    s = re.sub(r"[\s\u3000·・]+", "", s)
    return s


def split_major_name(raw: str) -> tuple[str, str | None]:
    """拆分招生专业名为 (基础专业名, 方向/说明)。

    人文科学试验班(中文与传播) -> ('人文科学试验班', '中文与传播')
    新闻传播学类(含智能与国际传播创新班) -> ('新闻传播学类', '含智能与国际传播创新班')
    计算机科学与技术 -> ('计算机科学与技术', None)
    """
    s = to_halfwidth(raw).strip()
    m = _PAREN_TAIL.search(s)
    if not m:
        return s, None
    return s[: m.start()].strip(), m.group(1).strip() or None


def normalize_major_key(name: str) -> str:
    s, _ = split_major_name(name)
    s = re.sub(r"[\s\u3000]+", "", s)
    return s


def h8(text: str) -> str:
    return hashlib.md5(text.encode("utf-8")).hexdigest()[:8]


def _key_norm(s: str) -> str:
    """只做空白归一的轻量键。

    不能复用 normalize_major_key：那个函数会再剥一层括号，而传进来的 base_name
    已经由 split_major_name 剥过一层了。二次剥离会把「小学教育(中外合作办学)」
    打回「小学教育」，于是中外合作与普通班撞成同一个招生单元——分数差 31 分、
    学费差十倍的两条记录被静默合并，其中一条直接丢弃。
    """
    return re.sub(r"[\s\u3000]+", "", s or "")


def make_lineage_key(school_id: str, base_name: str, direction: str | None,
                     level_flag: str = "B", tag: str = "") -> str:
    """跨年稳定的血缘键。方向、办学层次、变体标记参与哈希，但不含年份。

    level_flag: 浙江专业代号 001-499 为本科专业，501+ 为高职(专科)专业。
    同一所职业技术大学会同时招「护理(本科)」和「护理(专科)」，若不区分，
    两者会被合并成一个招生单元，推荐结果直接错位。

    tag: 同名同方向但存在多个专业代号时（通常是同一专业在不同选考科目要求下
    拆成多个招生单元），用专业代号区分。这是缺选科要求数据时的权宜之计。
    """
    sig = f"{school_id}|{_key_norm(base_name)}|{(direction or '').strip()}|{level_flag}|{tag}"
    return f"{school_id}-{h8(sig)}"


def level_from_code(major_code: str) -> str:
    """由专业代号推断办学层次。"""
    try:
        return "Z" if int(float(str(major_code or 0))) >= 500 else "B"
    except (TypeError, ValueError):
        return "B"


def make_program_id(year: int, lineage_key: str) -> str:
    return f"{year}-{lineage_key}"


_GUESS_TYPE = (
    ("医药", ("医科", "医学", "中医药", "药科", "护理", "卫生")),
    ("师范", ("师范", "教育学院")),
    ("财经", ("财经", "经济", "商学", "商学院", "金融", "外贸", "工商")),
    ("政法", ("政法", "公安", "警察", "司法", "检察")),
    ("艺术", ("艺术", "美术", "音乐", "戏剧", "电影", "传媒", "舞蹈", "工艺美院")),
    ("农林", ("农业", "农林", "林业", "农学", "兽医", "畜牧")),
    ("语言", ("外国语", "外语", "语言")),
    ("体育", ("体育",)),
    ("民族", ("民族",)),
    ("理工", ("理工", "工业", "科技", "工程", "技术", "交通", "建筑", "电子", "航空",
              "航天", "海事", "海洋", "矿业", "石油", "化工", "地质", "邮电", "水利",
              "电力", "铁道", "冶金", "纺织", "轻工", "机械", "信息")),
)


def guess_school_type(name: str) -> str:
    for t, keys in _GUESS_TYPE:
        if any(k in name for k in keys):
            return t
    return "综合"


def guess_ownership(name: str, remark: str = "") -> str:
    n, r = name, remark or ""
    if any(k in n for k in ("中外合作", "诺丁汉", "纽约", "利物浦", "昆山杜克", "肯恩", "香港中文大学（深圳）")):
        return "中外合作"
    if "独立学院" in r:
        return "独立学院"
    if "民办" in r or "民办" in n:
        return "民办"
    if "职业技术" in n or "职业学院" in n or "高等专科" in n:
        return "公办"
    return "公办"
