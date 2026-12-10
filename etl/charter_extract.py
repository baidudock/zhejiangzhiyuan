"""G-11 第二步：抓取章程正文并抽取结构化硬约束条款。

输入  data/charter/charter_index.json   （charter_index.py 产出）
输出  data/charter/html/<id>.html        （原件留痕，仅审计用）
      data/gaokao.db  school_charter / charter_clause

用法：
    python etl/charter_extract.py --limit 5          # 试跑，不写库
    python etl/charter_extract.py --apply            # 全量落库
    python etl/charter_extract.py --apply --year 2026

设计要点：
  1. 同分排序规则里的单科成绩不是报考门槛，必须排除。
  2. 「不限」存为 operator='free'，与「章程未提及」严格区分。
  3. 每条结论都带 raw_text 原句和 source_url，可追溯、可复核。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

# ★ 性别 / 语种限制的**作用域**判定（2026-12-08 新增）。
#   这两类限制几乎全是专业级的，旧实现用 MAX() 提升成校级 →
#   20 校 275 个 2026 一段单元被误拦。详见该模块 docstring。
from charter_scope_gate import extract_scope_gates  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
IDX = ROOT / "data" / "charter" / "charter_index.json"
HTML_DIR = ROOT / "data" / "charter" / "html"
SCHEMA = ROOT / "data" / "schema.sql"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"

# ---------------------------------------------------------------- 文本清洗

# 正文容器起始标签。**不能**用 `<div class="content">(.*?)</div>` 抓正文 ——
# 那是非贪婪匹配，会在**第一个** `</div>` 处截断，把后续正文整段丢掉。
#
# 踩坑 #54（2026-12-07 修复）：
#   章程网页的正文里嵌了表格（学费表、招生计划表），表格单元格本身是 <div>。
#   非贪婪正则只拿到第一个表格就收工，于是「体检要求 / 身体条件 / 录取规则 /
#   校区地址」这些**后半段章节全部丢失**。
#   失效姿势极其隐蔽：parse_status 仍是 'ok'，text_len 也 > 300，
#   巡检 BB21 看的是「有章程的单元数」，所以完全看不出来 ——
#   实测 435 篇章程因此是**零条款**，涉及 1,003 个 2026 一段招生单元。
#   例：长春理工大学章程原文 1,398 字（实际 70 KB HTML，真实正文 4,578 字），
#       物理限制在原文 offset 52,388，而旧正则只截到约 49,500。
#
# 正解：按 <div> **嵌套深度**配平，找到真正闭合的那个 </div>。
CONTENT_START_RE = re.compile(r'<div[^>]*class="[^"]*\bcontent\b[^"]*"[^>]*>', re.I)
DIV_TAG_RE = re.compile(r"<(/?)div\b[^>]*>", re.I)
TAG_RE = re.compile(r"<[^>]+>")
CHAPTER_RE = re.compile(r"(?:第[一二三四五六七八九十百]+章|^[一二三四五六七八九十]+、)\s*([^\s，。；：:]{2,14})")
SENT_SPLIT_RE = re.compile(r"(?<=[。；;！!？?])|\n+")
CHAPTER_CUT_RE = re.compile(r"第[一二三四五六七八九十百]+章|[一二三四五六七八九十]+、")


def extract_content_block(h: str) -> str | None:
    """取出正文容器的内容（按 <div> 嵌套深度配平）。

    找不到容器时返回 None，交给调用方决定是否退回整页清洗。
    """
    m = CONTENT_START_RE.search(h)
    if not m:
        return None
    start = m.end()
    depth = 1
    for t in DIV_TAG_RE.finditer(h, start):
        depth += -1 if t.group(1) else 1
        if depth == 0:
            return h[start:t.start()]
    # 文档被截断（抓取不完整）——取到末尾，交给上层按 parse_status 标记
    return h[start:]


def html_to_text(h: str) -> str:
    block = extract_content_block(h)
    if block is not None:
        h = block
    h = re.sub(r"<script.*?</script>", "", h, flags=re.S | re.I)
    h = re.sub(r"<style.*?</style>", "", h, flags=re.S | re.I)
    h = TAG_RE.sub(" ", h)
    h = (h.replace("&nbsp;", " ").replace("&#160;", " ")
          .replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
          .replace("&quot;", '"').replace("&#39;", "'"))
    return re.sub(r"\s+", " ", h).strip()


def fetch(url: str, attempts: int = 3) -> str:
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            return urllib.request.urlopen(req, timeout=35).read().decode("utf-8", "ignore")
        except Exception:
            if i == attempts - 1:
                raise
            time.sleep(1.0 * (i + 1))


# ---------------------------------------------------------------- 院校匹配

def norm_name(s: str) -> str:
    # 括号里的地名是校名的一部分：(北京)/(华东) 是两所不同的学校。
    # 早期版本把括号内容全部删掉，导致中国石油大学(华东)误配到(北京)，必须保留。
    s = s.replace("（", "(").replace("）", ")")
    return re.sub(r"[\s·、,，]", "", s).strip()


def parent_name(s: str) -> str:
    """仅用于弱关联：医学部/医学院校区找主校，不参与精确匹配。"""
    n = re.sub(r"\([^)]*\)$", "", norm_name(s))
    n = re.sub(r"(医学部|医学院|分校)$", "", n)
    return n


# 索引标题里残留的年份前缀与文书后缀（踩坑 #60）。
# 「2025长沙科技学院」剥年份后仍是「长沙科技学院」，能精确匹配；
# 「国防科技大学招生章程（无军籍）」剥后缀后是「国防科技大学」。
#
# 注意：清洗只剥**前缀年份**和**尾部文书**，绝不动校名中间的括号
# ——「中国石油大学(北京)」的括号是校名的一部分（坑 #14）。
_TITLE_YEAR_RE = re.compile(r"^\d{4}\s*年?\s*")
_TITLE_DOC_RE = re.compile(r"(招生章程|招生简章|招生政策|招生说明)(（[^）]*）)?$")


def clean_school_name(s: str) -> str:
    """把带年份前缀/文书后缀的标题还原成院校名。"""
    t = _TITLE_YEAR_RE.sub("", s.strip())
    t = _TITLE_DOC_RE.sub("", t)
    return t.strip()


def build_matcher(conn: sqlite3.Connection):
    exact = {}
    for sid, name in conn.execute("SELECT school_id, name FROM core_school"):
        exact[name] = sid
    alias = {}
    for a, sid in conn.execute("SELECT alias, school_id FROM core_school_alias"):
        alias[a] = sid
    normalized = {}
    for sid, name in conn.execute("SELECT school_id, name FROM core_school"):
        normalized.setdefault(norm_name(name), sid)

    def match(name: str):
        if name in exact:
            return exact[name], "exact"
        if name in alias:
            return alias[name], "alias"
        n = norm_name(name)
        if n in normalized:
            return normalized[n], "normalized"
        # 标题带年份前缀/文书后缀：剥掉再匹配（踩坑 #60）。
        # 放在 normalized 之后，保证精确匹配优先；
        # 剥出来的名字必须**唯一命中** exact/alias/normalized 才认，
        # 命中不了就走下面的 parent 弱关联，绝不猜。
        cleaned = clean_school_name(name)
        if cleaned and cleaned != name:
            if cleaned in exact:
                return exact[cleaned], "cleaned"
            if cleaned in alias:
                return alias[cleaned], "cleaned"
            cn = norm_name(cleaned)
            if cn in normalized:
                return normalized[cn], "cleaned"
        # 医学部/校区变体：父校章程只能作为弱关联，不能当作本校有章程
        parent = parent_name(name)
        if parent and parent != n and parent in normalized:
            return normalized[parent], "parent"
        return None, "none"

    return match


# ---------------------------------------------------------------- 条款规则

SAME_SCORE_HINT = re.compile(r"同分|排序|投档成绩相同|依次按|顺序|位次相同|总分相同")

RULES = [
    # (category, regex, operator, subject_group, value_group, confidence)
    #
    # ★ 2026-12-08：language / gender 的 **restrict** 规则已移出，
    #   改由 `etl/charter_scope_gate.py` 统一处理。
    #   原因：这两类限制**几乎全是专业级的**，而旧实现用
    #   `MAX(CASE…)` 把它们提升成校级限制 → 20 校 275 个 2026 一段单元被误拦。
    #   详见 charter_scope_gate 模块 docstring。
    #
    # ★ 旧 `gender/restrict` 规则的 value_group 写成了 **0**，
    #   而 `m.group(val_g) if val_g else None` 把捕获组 0 当假值 →
    #   整条规则**静默丢弃**（8 条性别限制一条没进过库）。
    #   这就是「捕获组 0 是假值」的经典陷阱，详见下面那行注释。
    #
    # ★★ 但 **free 规则仍留在本表**（language/free、gender/free）：
    #   「放宽」方向不会误杀，只可能漏报 ——
    #   把专业级 free 当成校级 free，方向是**更宽松**，安全。
    #   而 restrict 方向一旦被提升成校级，就是**误杀**，必须按专业拆开。
    #   两条方向的安全等级不同，所以处理方式也不同。
    ("single_subject",
     re.compile(r"(语文|数学|英语|外语|物理|化学|生物|历史|政治|地理|文科综合|理科综合)"
                r"[^。；]{0,18}?(?:单科|成绩)?[^。；]{0,10}?"
                r"(?:不低于|不得低于|大于等于|达到|须达到|应达到|≥|>=)\s*(\d{2,3})\s*分"),
     ">=", 1, 2, 0.9),
    # ★★ 2026-12-08（Task #88）：language/free 与 gender/free 重写。
    #
    #   旧正则只认「主语在前、否定词在后」一种语序：
    #     「外语语种不限」✓  「男女比例不限」✓
    #   但中文章程里**否定词前置**才是主流：
    #     「各专业招生均不限考生外语语种」  ← 旧正则 0 命中
    #     「各专业录取无外语语种限制」      ← 旧正则 0 命中
    #     「所有专业均不设男女生比例限制」  ← 旧正则 0 命中
    #   实测：742 篇章程有语种「不限」表述却没入库，842 篇性别「不限」没入库
    #   （含北航、中华女子学院、中央财经等大校）。
    #
    #   ★ 但 free 漏抽**不会误杀**（漏了等于无约束），危害是：
    #     ① `charter_gate.py` 的「本校有无章程条款」判断失真；
    #     ② 覆盖率统计偏低，掩盖真正的 restrict 缺口；
    #     ③ 家长在详情页看不到「本校明确不限」这条**正面信息**。
    #   所以修，但不值得为它冒任何误杀风险 —— 因此下面加了 `_school_level_free()` 守卫。
    #
    #   语序设计照搬 physical/free 的 A/B/C 三段式（同一套思路，别另发明）。
    ("language",
     re.compile(
         # A1 否定词在前：「不限考生外语语种」「不限制外语语种」「无外语语种限制」
         #    「不设限制」「无要求」也算 —— 「对报考语种不设限制」
         r"(?:不限|不限制|不作限制|不限定|不做要求|不作要求|无|不设|没有)"
         r"[^。；]{0,10}?(?:考生|报考|应试|招生|专业)?[^。；]{0,6}?"
         r"(?:外语语种|应试语种|报考语种|外语|语种)"
         # A2 主语在前且以「专业」为量词：「各类专业不限制外语语种」
         #    「学校录取专业不限制考生应试的外语语种」
         #    「所有普通高职（专科）专业外语语种不限」
         #    ★ 量词白名单必须**锚定**在「专业」二字之前：`(?:各类|所有|…)?专业`。
         #      不用裸 `专业[^。；]{0,8}?不限…` —— 那样「英语专业不限外语语种」
         #      会从「专业」二字起匹配，绕过 `_school_level_free()` 的专业名判定。
         #    ★ 命中后**必须**含「专业」二字，否则「语种不限」这类裸句
         #      会从任意位置起步，把「专业语种不限」的「专业」丢在匹配之外。
         r"|(?:(?:各类|各种|所有|全部|全校|招生|录取|本校|学校|学院|我校|本院|普通|本科|专科"
         r"|高职|上述|其余|其他|其它|以上|各|该)(?:[^。；]{0,6}?))?专业"
         r"(?:[^。；]{0,10}?"
         r"(?:不限|不限制|不作限制|不限定|不做要求|不作要求|无|不设|没有)[^。；]{0,10}?"
         r"(?:外语语种|应试语种|报考语种|外语|语种)"
         r"|(?:外语语种|应试语种|报考语种|外语|语种)[^。；]{0,10}?"
         r"(?:不限|不限制|不作限制|不限定|不做要求|不作要求|无|不设|没有))"
         # A3 名词形式：「对报考语种不设限制」「语种没有限制」
         r"|(?:外语语种|应试语种|报考语种|语种)[^。；]{0,6}?"
         r"(?:不设|无|没有)(?:任何)?(?:限制|要求)"
         # B 主语在前：「外语语种不限」「语种不限制」
         r"|(?:外语语种|应试语种|报考语种|外语|语种)[^。；]{0,10}?"
         r"(?:不限|不限制|不作限制|不限定|不做要求|不作要求|无限制|没有限制|无要求)"
         # C 裸标签：「语种要求：不限」
         r"|语种[^。；]{0,4}要求[^。；]{0,4}[:：][^。；]{0,4}"
         r"(?:不限|不限制|不作限制|无限制)"),
     # value_group=None：新正则全是非捕获组，value 由 _FREE_VALUE 统一给出。
     "free", None, None, 0.9),
    ("gender",
     re.compile(
         # A1 否定词在前：「无男女生比例限制」「不设性别比例限制」「不限制男女比例」
         r"(?:不限|不限制|不作要求|不做要求|不设|无|没有)[^。；]{0,10}?"
         r"(?:男女|男女生|男女性别|性别)[^。；]{0,8}?(?:比例|限制|要求)?"
         # A2 「专业」作量词在否定词前：「所有专业均不作男女比例限定」
         #    ★ 同样必须锚定量词，「专业均不作…」不能裸匹配。
         #    ★ 「均」必须放在否定词**前**：「所有专业**均**不作男女比例限定」；
         #      早期版本把「均」放在「专业」紧后、否定词在更后，结果
         #      「均不作」被 `[^。；]{0,10}?` 吃掉却匹配不到否定词而整条失配。
         r"|(?:(?:各类|各种|所有|全部|全校|招生|录取|本校|学校|学院|我校|本院|普通|本科|专科"
         r"|高职|上述|其余|其他|其它|以上|各|该)(?:[^。；]{0,6}?))?专业(?:均|一律|全部)?"
         r"(?:[^。；]{0,10}?"
         r"(?:不限|不限制|不作要求|不做要求|不作限定|不设|无|没有)[^。；]{0,10}?"
         r"(?:男女|男女生|男女性别|性别)"
         r"|(?:男女|男女生|男女性别|性别)[^。；]{0,10}?"
         r"(?:不限|不限制|不作要求|不做要求|不作限定|不设|无|没有))"
         # A2b 「专业…不作男女比例限定」——「不作限定」是**四字词**，
         #     必须整体列入否定词表，否则 `不设|无|没有` 都匹配不上。
         #     ★ 必须把「男女比例/限制」一起吃掉：只匹配到「专业不作男女」时，
         #       守卫看到的窗口是「所有专业 + 专业不作男女」，
         #       `_PROG_NAME_AHEAD` 会把「所有专业」当成专业名 → 误判专业级。
         #       所以尾部要把性别词后的 `比例/限制/要求/限定` 也纳入匹配。
         r"|专业(?:均|一律|全部)?[^。；]{0,6}?不(?:作|做)(?:任何)?(?:比例)?"
         r"[^。；]{0,8}?(?:男女|男女生|男女性别|性别)[^。；]{0,6}?(?:比例|限制|要求|限定)"
         # A3 名词形式：「男女比例无要求」「对录取新生的男女比例无要求」
         r"|(?:男女|男女生|男女性别|性别)[^。；]{0,8}?(?:比例|要求)[^。；]{0,4}?"
         r"(?:不设|无|没有)(?:任何)?(?:限制|要求|限定)"
         # B 主语在前：「男女比例不限」「性别不限」「男、女不限」
         #    ★ 顿号形式「男、女不限」必须放行 —— 吉林工程技术师范学院就写这个。
         r"|(?:男女|男女生|男女性别|性别|男、女|男、女生)[^。；]{0,10}?"
         r"(?:不限|不限制|无限制|不作要求|不做要求)"
         # C 裸标签：「男女比例：不限」
         r"|(?:男女|性别)[^。；]{0,4}(?:比例|要求)[^。；]{0,4}[:：][^。；]{0,4}"
         r"(?:不限|不限制|无限制)"),
     "free", None, None, 0.9),
    ("tuition",
     re.compile(r"(\d{1,3}(?:[,\s]\d{3})+|\d{3,6})\s*元\s*/\s*(?:年|学年)"),
     "=", None, 1, 0.85),
    ("campus",
     re.compile(r"(?:学校|学院)?地址\s*[:：]\s*([^。；]{4,120})"),
     "=", None, 1, 0.7),
]

# ★ G-11e：补齐言语/听力/嗅觉类触发词。
#   旧表只认色觉/身高/视力，导致「英语专业不招收有口吃、发音系统疾病
#   或有影响听力疾病的考生」这类**会退档的硬限制**整句漏掉
#   （实测 317/2849 篇章程含此类表述却零 physical 条款）。
#   注意：这里只是「值得送进体检判定」的触发器，是否构成硬限制仍由
#   `_has_hard_physical_restriction()` 决定，落不落库仍由
#   `school_physical_rule.noncolor_rules()` 的专业绑定决定。
#   只收明确的障碍词，不收裸「言语」「听力」（会在「听力正常」里误触发）。
_OLD_PHYSICAL_RE = re.compile(r"体检|色盲|色弱|视力|身高|患有下列疾病|不宜就读|不予录取")
# G-11e 新触发词（与 school_physical_rule 的 NEG 同口径才落硬限）
_G11E_PHYSICAL_RE = re.compile(
    r"口吃|发音系统疾病|发音障碍|影响听力|听力障碍|听力异常|嗅觉迟钝|言语障碍")
_G11E_HARD_NEG = re.compile(
    r"不予录取|不予招收|不招收|不能录取|不得录取|不得报考|不能报考|"
    r"不得就读|不能就读|限报|不录取")
PHYSICAL_RE = re.compile(
    _OLD_PHYSICAL_RE.pattern + "|" + _G11E_PHYSICAL_RE.pattern)


def g11e_trigger_allowed(sent: str) -> bool:
    """新触发词单独出现时，必须有明确硬否定才送进体检抽取。

    不加这道闸门会把「无口吃；」「仅作提醒，不做录取限制」
    「学前教育专业口吃不宜报考」全部记成 physical/restrict ——
    踩坑 #61（放宽表述被标成硬限制）的重演。更隐蔽的是每篇章程最多
    收 3 条 physical，噪声条款还会**挤掉**原有的色盲/身高条款。

     sentence 里若本来就有色盲/身高/视力等老触发词，说明是同一段正文，
    保持原判据不动，避免影响既有 17,578 条条款。
    """
    if not _G11E_PHYSICAL_RE.search(sent) or _OLD_PHYSICAL_RE.search(sent):
        return True
    return bool(_G11E_HARD_NEG.search(sent))
PHYSICAL_REF_RE = re.compile(r"招生体检工作指导意见")

# ---------------------------------------------------------------- free 方向守卫
#
# ★ 为什么需要守卫（Task #88，2026-12-08）：
#   新的 language/free、gender/free 用「否定词前置」语序匹配，覆盖面大幅提升，
#   但副作用是「**英语专业**不限外语语种」也会被匹配到 ——
#   这是**专业级**的放宽，不是校级放宽。若把它写成 scope='all'，
#   就会取消同一所学校其它地方的校级 restrict → **误杀**（方向反了）。
#
#   判据：命中文本（含紧邻前缀）里若出现「具体专业名 + 专业」，则不是校级 free。
#   但「其他专业 / 其余专业 / 各专业 / 所有专业 / 全校 / 招生专业」是**全校量词**，
#   必须放行 —— 它们恰恰是校级 free 的标准写法。
#
#   ★ 注意不能只判「有没有『专业』二字」：
#     「除英语专业外，其他专业不限语种」里既有具体专业名又有量词，
#     量词在**后**、专业名在**前**，必须以量词优先判定（量词命中即校级）。
#
#   ★★ 二次踩坑（同日修复）：`_ORG_PREFIX` 第一版收了单字 `校|院`，
#     把 `英语专业不限外语语种` 的前缀 `英语` 剥成空串 → 守卫误放行。
#     机构前缀只能认**完整词**（我校/本校/本院/学校/学院），绝不收单字。
_QUANT_ALL = re.compile(
    r"其[它他余](?:各)?专业|其余(?:各)?专业|各(?:招生|本科|专科)?专业"
    r"|所有(?:招生)?专业|全部专业|全校|招生专业|招生专业（类）"
    # ★ 「学校专业 / 学院专业 / 我校专业 / 本院专业」也是全校量词。
    #   实测踩坑：「学校专业不限制考生应试的外语语种」被 _PROG_NAME_AHEAD
    #   误判成「专业名=学校专业」，整条 free 被丢弃。学校/学院不是专业名。
    r"|(?:学校|学院|我校|本院|校)(?:各)?专业"
    # ★ 量词与「专业」之间可夹修饰语：「学校**录取**专业」「所有**普通高职（专科）**专业」
    #   「全校**各招生**专业」。夹的必须是量词性修饰语，不能是专业名。
    r"|(?:学校|学院|我校|本院|全校|所有|全部|各|该)(?:录取|招生|普通|本科|专科|高职|"
    r"开设|设置|[（(][^）)]{0,10}[）)]|[^。；]{0,6}?){0,3}专业"
    r"|(?:各类|各种|该类|上述|以上)(?:[^。；]{0,4}?)专业"
    # ★ 「非外语类专业」「非外国语言文学类专业」「除外语类专业外」——
    #   「非/除 + 类」是**排除式量词**，指的是一个类，不是单个专业名。
    #   实测：「非外语类专业不限制语种」被当成专业级，18 条 free 丢失。
    r"|(?:非|除)[^。；]{0,10}?类(?:的)?专业"
    # ★ 「外语类专业」是**学科门类**，不是具体专业名（具体名是「英语专业」）。
    #   但它确实不是校级量词 —— 由 `_school_level_free()` 按「本校是否只有外语类」
    #   上下文判定，这里不列。
    r"|专业(?:均|一律)")
# 量词字：出现在「专业」前 2–10 字内即认为是量词，不是专业名。
_QUANT_CHARS = "其各所全招校院该上类种余它他、，的"
# 具体专业名 + 「专业」：`英语专业` / `商务英语专业` / `护理学专业`。
#
# ★ 难点：`专业` 二字在文本里出现两次不同身份 ——
#     `英语专业`   → 「专业」是**名字尾巴**，这是专业级（必须拦）
#     `各类专业`   → 「专业」是**量词**，这是校级（必须放）
#   所以不能只判「专业前有 2–10 字」。
#
#   判据：
#     ① 前缀里出现**专业名的语法标记**（`除…之外` / `除…外` / `以外的` /
#        `以外的其他`）→ 那是「除 X 专业之外，其他专业…」句式，**校级**。
#        实测：`除英语之外的专业不限考生的应试外语语种`（天津职业技术师范大学）
#     ② 否则，若「专业」前的 2–10 字**不含任何量词字**（其各所全招校院该上类种余）
#        且**不以「的」开头** → 是专业名 → 专业级。
_PROG_NAME_AHEAD = re.compile(r"(?:^|[^" + _QUANT_CHARS + r"])[^\s，。；：、]{2,10}专业")
# ① 排除句式：「除 X 专业之外(的)」「除 X 外」「以外的(其他)专业」
_EXCEPT_FRAME = re.compile(r"除[^。；]{0,20}?(?:之外|以外|外)|以外的|非[^。；]{0,10}?类")
# ★ 标签式：「经批准有语种限制的专业及允许招生的语种：不限」
#   这是**表格行标签**，冒号前的「…的专业」是标签的一部分，不是专业名。
_LABEL_TAIL = re.compile(r"(?:专业|语种|比例|要求)[^。；]{0,20}?[:：][^。；]{0,10}$")
# ★ 门类词：`外语类专业` / `非外语类专业` / `外国语言文学类专业` 是**学科门类**，
#   不是具体专业名（具体名是 `英语专业` / `翻译专业`）。
#   门类级的「不限」实际上就是校级（因为其余专业都是非外语类，也都不限），
#   所以按校级处理 —— 但必须**不含**具体语种名，否则 `英语专业` 会被误放行。
#   ★ 用 search 而不是 match：tok 可能是 ` 对非外语` / `外语类专业外（英语`，
#     门类词在中间，match 会漏。
_CATEGORY_WORDS = re.compile(
    r"(?:非|除)?(?:外语|外国语言文学|语言|文史|理工|艺术|体育|师范|医学|农林|财经|政法|民族|军事|公安)"
    r"(?:类|门类|学科)?")


def _is_program_name(token: str) -> bool:
    """判断「专业」二字前面的那段字是不是**具体专业名**。

    返回 True 表示「这是某个具体专业」，该 free 属于专业级，不能升校级。

    ★ 关键：先把序号/标签/动词等**非名字成分**剥掉再判，
      否则 `第十三条 男女比例：考生报考专业不限…` 的 tok 会是 `：考生报考`，
      被当成专业名 → 整条 free 丢失（实测 26 条）。
    """
    tok = token.strip()
    if not tok:
        return False
    # ⓪ 剥掉序号 / 标签 / 动词尾巴
    tok = _WINDOW_NOISE_HEAD.sub("", tok)
    tok = _WINDOW_NOISE_TAIL.sub("", tok)
    if not tok:
        return False
    # ① 「专业」前紧贴的是否定词/动词 → 「专业」是普通名词（专业级差/专业调剂），不是专业名
    if _NOT_MAJOR_BEFORE.search(tok):
        return False
    # ② 门类词（外语类专业 / 非外语类专业）不是具体专业名
    if _CATEGORY_WORDS.match(tok):
        return False
    # ③ 含具体语种名 → 是具体专业（英语专业 / 商务英语专业 / 日语专业）
    if _LANG_MAJOR_HINT.search(tok):
        return True
    # ④ 含量词字 → 是量词（各类 / 所有 / 学校录取 …）
    if any(ch in _QUANT_CHARS for ch in tok):
        return False
    return True


# 「专业」前紧贴否定词/动词 → 不是专业名（`不设专业级差` / `按专业` / `各专业`）
_NOT_MAJOR_BEFORE = re.compile(
    r"(?:不设|无|没有|设置|按|分|各|该|本|其|招收|录取|招生|批次|科类|门|类|的|和|与|及|"
    r"报考|填报|选择|确定|分配|安排|进入|就读|开设|设置)$")
# ★ 窗口清洗：把「专业」二字前面那些**非名字成分**剥掉再判专业名。
#   实测三种污染：
#     `第十三条 男女比例：考生报考专业不限男女比例`  → tok='：考生报考'
#     `（七）非外语专业不限制…`                      → tok='（七）非外语'
#     `第十四条 报考专业语种不限…`                   → tok=' 报考'
#   这些都是序号 / 标签 / 动词，不是专业名。
_WINDOW_NOISE_HEAD = re.compile(
    r"^(?:第[一二三四五六七八九十百零〇0-9]{1,4}[条章节款项]?|"
    r"[（(][一二三四五六七八九十0-9]{1,3}[）)]|"
    r"[一二三四五六七八九十]{1,3}[、.．]|"
    r"[0-9]{1,2}[、.．]|\s)+")
_WINDOW_NOISE_TAIL = re.compile(
    r"(?:考生|学生|凡|对|的|和|与|及|按|在|于|报考|填报|选择|确定|分配|安排|"
    r"进入|就读|开设|设置|录取|招生|招收|批次|科类|专业|[:：，,、])+$")
# ★ 「专业」二字**紧跟着**这些 → 它是普通名词，不是专业名的尾巴。
#   `分配专业，无男女生比例限制`  → 「专业」后是逗号，指「专业分配」
#   `有男女生比例要求的专业：无…`   → 「专业」后是冒号，是标签
#   `确定考生专业，男女比例不限`   → 「专业」后是逗号
_NOT_MAJOR_AFTER_CTX = re.compile(r"^(?:[，,。；;：:、）)]|及|和|与|的|$)|(?:[，,。；;：:、]专业$)")


# 具体语种名 —— 用于区分「英语专业」（具体）与「外语类专业」（门类）。
_LANG_MAJOR_HINT = re.compile(
    r"英语|日语|俄语|法语|德语|西班牙语|阿拉伯语|朝鲜语|韩语|葡萄牙语|意大利语|"
    r"翻译|商务英语|英语师范|外国语言|小语种")

# free 条款的 value 固定为「不限」——它表示「无约束」，不是某个具体值。
_FREE_VALUE = "不限"


def _school_level_free(sent: str, m: re.Match) -> bool:
    """判断这个 free 命中是不是**校级**（而不是被点名的某个专业）。

    ★ 判据一律看**匹配到的文本本身**（`m.group(0)`）与它**紧邻的前缀**，
      绝不看「有没有『专业』二字」——「专业」既可能是量词（各类专业），
      也可能是专业名的尾巴（英语专业）。

    判定顺序（顺序不能换）：
      1. 命中文本里出现**校级量词**（各专业/所有专业/招生专业/全校…）→ 校级。
      2. 命中文本里出现**具体专业名 + 专业**（`英语专业` / `商务英语专业`）
         → 专业级。此时「专业」是名字的尾巴，不是量词。
         注意必须用 `(?:^|[^量词])` 排除量词本身：`各类专业` 里的「类专业」
         不是专业名。
      3. 其余 → 校级（「外语语种不限」「专业语种不限」等裸句）。
    """
    text = m.group(0)
    # 1 校级量词直接放行
    if _QUANT_ALL.search(text):
        return True
    # 2 「除 X 之外(的)专业…」句式 → 校级。
    #   实测：`除英语之外的专业不限考生的应试外语语种`（天津职业技术师范大学）
    #   `除英语专业外，其他专业不限语种`
    #
    # ★ 窗口必须取「前 14 字 + 整个命中文本」：只取 text[:4] 会截掉量词，
    #   于是 `所有专业不作男女比例限制`（命中='专业不作男女比例'）的窗口变成
    #   `所有专业不作`，量词「所有专业」既判不到也躲不过专业名判定 → 误判专业级。
    pre = sent[max(0, m.start() - 14):m.start()]
    window = pre + text
    if _QUANT_ALL.search(window):
        return True
    if _EXCEPT_FRAME.search(window):
        return True
    # 2b 标签式：「…的专业及允许招生的语种：不限」→ 冒号前是表格标签，校级
    if _LABEL_TAIL.search(pre):
        return True
    # 3 具体专业名 + 专业 → 专业级
    pm = _PROG_NAME_AHEAD.search(window)
    if pm:
        # 取出「专业」二字前面的那段字（去掉量词字前缀）再判是不是专业名
        tok = pm.group(0)
        if tok.endswith("专业"):
            tok = tok[:-2]
        tok = tok.lstrip(_QUANT_CHARS)
        # ★ 「专业」在文本里的**后面**紧跟着什么，决定它是名字还是普通名词：
        #   `分配专业，` / `专业：` / `确定考生专业，` → 普通名词（专业调剂/专业志愿）
        #   `专业不限…` / `专业招生不限…`               → 可能是名字尾巴
        after = window[pm.end():pm.end() + 6]
        if _NOT_MAJOR_AFTER_CTX.match(after) or _NOT_MAJOR_AFTER_CTX.search(pm.group(0)):
            return True
        if _is_program_name(tok):
            return False
    return True


# 「**放宽**表述」：明确说没有限制 / 不作要求 / 不设门槛。
#
# 为什么必须单独识别：这类句子含「体检」「身高」等关键词，会被
# PHYSICAL_RE 命中；若直接归 restrict，家长会误以为该专业有体检门槛。
# 典型误报：长沙科技学院「第十七条 学校所有招生专业均无身高要求」
# ——它说的是「没有门槛」，下游却当成「有门槛」，方向完全反了。
#
# ★ 三处必须做对，否则 free 会变成新的污染源：
#
# (1) 【必须绑定到体检对象】——「无」修饰的是什么，决定语义。
#     「单科成绩要求：无要求」是**单科分数**规则，不是体检；
#     「体检要求：无」/「专业无体检要求限制」才是体检放宽。
#     所以 free 的正则只能接受「体检/身体/健康/专业 + 无 + 要求/限制」，
#     不能接受裸的「无要求」。否则会把 16 条单科/语种/男女比例条款
#     误吸进 physical/free。
#
# (2) 【必须先剥掉否定前缀】——「除以下专业外，其他专业无体检受限要求：
#     轻度色觉异常…不能录取专业：生物医学工程…」
#     前后半句方向相反：前面是放宽、后面是限制，**整句仍有限制**。
#     判据不能只看「有没有硬词」，还要看硬词**前面有没有否定**。
#
# (3) 【不能让硬词否决掉自己】——「均无身高要求」里「身高」本身
#     不是限制，是被否定的对象。若把「身高」列进硬限制词表，
#     free 永远匹配不上自己 —— 这正是第一版 free 匹配到 0 条
#     目标条款、却污染了 16 条无关条款的原因。
#
# 做法：先剥掉「不设/无/没有/不作/不…」这类否定前缀，
# 再看剩下的宾语里有没有真正的限制词。
PHYSICAL_FREE_RE = re.compile(
    # 顺序 A：否定词在前 —— 「不设录取体检要求」「无额外特殊体检要求」
    r"(?:不设|不作|不予设置|不设限|无)[^。；]{0,6}?"
    r"(?:体检|身体|健康|身体状况|录取)[^。；]{0,6}?"
    r"(?:要求|限制|门槛|条件)"
    # 顺序 B：主语在前 —— 「其他专业无特殊体检限制」
    r"|(?:体检|身体|健康|身体状况|招生专业|专业|录取)[^。；]{0,12}?"
    r"(?:均无|一律无|都无|无|不设|不作|没有|不予设置|不设限)[^。；]{0,8}?"
    r"(?:要求|限制|门槛|条件)"
    # 顺序 C：直接对量化指标说「不限制」—— 「不限制身高」
    r"|不(?:限制|限)[^。；]{0,6}?(?:身高|体重|视力|BMI|色觉|色盲|色弱)"
)

# ★ free 匹配文本里**必须出现物理关键词**。
#   否则「各专业无男女比例限制」「专业录取无男女比例和往届生限制」
#   这类**性别/分数**规则会被吸进 physical/free ——
#   它们同样含「无…限制」，但被否定的对象不是体检。
#   实测有 9 条属于这种污染（free 199 → 188，净减 11 条噪声）。
_PHYSICAL_KEYWORD_RE = re.compile(
    r"体检|身体|健康|身高|体重|视力|BMI|色觉|色盲|色弱|体格|身体状况"
)

# 「除…外」**例外作用域**：句子里出现这个结构，说明学校承认存在一批
# 受限专业，只是「除它们以外」都放行。
#   「除以下体检受限专业外，其他专业无体检要求。」
#   —— 语义是「有受限专业，其余没有」，**不是**「全部无限制」。
# 所以带这个结构的句子不能归 free。
_EXCEPT_SCOPE_RE = re.compile(r"除[^。；]{0,80}?(?:外|以外|之外)")
_EXCEPT_HARD_RE = re.compile(
    r"受限|限制|不能|不予|不得|色盲|色弱|色觉|疾病|患有|不宜|"
    r"特殊要求|不符合|不合格"
)
# ★ 但「除体检**不合格**考生外」是**国标例外**，不是校级限制：
#   「体检不合格」对所有考生都是一样的（谁都过不了体检），
#   它不构成「某个专业对某类考生设限」。
#   所以例外部分里出现「体检不合格」时，不算硬限制。
_EXCEPT_BENIGN_RE = re.compile(r"体检不合格|体检不合格考生")

# 句子中**确实存在硬限制**的表述 —— 用于否决「整句归 free」。
# ★ 这里刻意**不含** 身高/体重/BMI：
#   「所有专业均无身高要求」的「身高」是被否定的对象，不是限制本身。
#   把它们列进来会让 free 匹配不到自己（见上面的 (3)）。
#   身高/体重这类「量化指标」的真限制由「不能录取/不予录取/限报」
#   这类**后果词**兜住 —— 有后果才是真限制。
PHYSICAL_HARD_RE = re.compile(
    r"色盲|色弱|色觉异常|心脏病|疾病|不予录取|不得录取|不能录取|"
    r"限报|不宜就读|不得报考|患有|先天性|不能就读|不予招收|"
    r"不得招收|不予报考"
)

# 否定前缀：出现这些词时，后面的宾语是**被否定的对象**，不是限制。
# 用于把「均无身高要求」还原成「身高要求」再判断有没有真限制。
_NEG_PREFIX_RE = re.compile(
    r"(?:除|不含|不包括|不设|不作|不予|无|没有|均无|一律无|都无|不限制|不适用)"
    r"[^。；，,]{0,12}?(?=[为是]|$|[\s，,。；])"
)

# 真限制的「后果词」：有这些词才是硬限制。
# 身高/体重/BMI 只有与后果词共现时才算限制。
_PHY_QUANT_RE = re.compile(r"身高|体重|BMI|视力")
_PHY_CONSEQ_RE = re.compile(
    r"不予录取|不得录取|不能录取|不予招收|不得招收|限报|不得报考|不能报考|"
    r"不宜就读|患有|色盲|色弱|色觉异常|疾病"
)

# ★ 正向的**量化门槛**：明确要求「身高170CM以上」「体重不低于…」。
#   这类是**真的加严**，绝不能被 free 归掉。
#   实测踩坑：「…身体健康、无色弱色盲、五官端正」——
#   句子里「无色弱色盲」看起来像放宽，但同一句前面还有
#   「男生净身高170CM以上，女生净身高160CM以上」，
#   这是**明确的加严条款**，必须判成 restrict。
_PHY_POSITIVE_QUANT_RE = re.compile(
    r"身高[^。；]{0,12}?(?:以上|以下|不低于|不高于|不得低于|须达|应达|达到|≥|>=|>|<)"
    r"|体重[^。；]{0,12}?(?:以上|以下|不低于|不高于|不得低于|须达|应达|达到|≥|>=|>)"
    r"|净身高\s*\d"
)

# ★「**有范围限定**的放宽」：句子里出现「除…外」「除…的情形外」，
#   说明学校承认**存在**一批受限情形，只是「除它们以外」都放行。
#
#   「除国家规定的专业体检要求限制外，学校其他专业不设体检要求限制。」
#   「除意见第一部分明确的不予录取的情形外，学校相关专业没有体检要求限制。」
#
#   语义拆解：
#     · **学校层面**：无额外限制        → 这是放宽
#     · **国标层面**：仍按教学〔2003〕3号执行 → 这是「引用国标」
#   所以既不是「硬限制」（学校没加严），也不是纯粹「无限制」
#   （国标还在管）。判成 **ref**（引用国标）+ 附带 free 语义最准。
#
#   为什么不能判成 restrict：
#     「学校其他专业不设体检要求限制」被当成「有体检限制」，
#     家长端会误以为这些专业有校级体检门槛 —— 方向反了。
#   为什么不能判成纯 free：
#     国标（色盲色弱、传染病等）依然适用，free 会让人以为谁都能报。
#
#   判据：例外部分里若出现「国标/国家规定/指导意见/意见第一部分」等
#   **外部依据**，说明学校是在「引用国标」而非「自设限制」→ 判 ref。
_EXCEPT_EXTERNAL_RE = re.compile(
    r"国家规定|国标|教育部|指导意见|意见第|第一部分|有关规定|标准|规定"
)
# 例外部分里出现「专业体检要求限制」这类**泛指**，也是引用外部依据
_EXCEPT_GENERIC_RE = re.compile(r"专业体检要求限制|国家规定的专业|国标")


# 编号条目边界：「2.」「3.」「（一）」等。
# ★ 为什么必须在 free 判定里防这个：
#   「2.单科成绩要求：无要求 3.体检要求 学校新生录取和入学体检标准…执行」
#   是一句话里的**两个条目**：条目 2 讲单科分数（无要求），
#   条目 3 才是体检（遵国标）。若不防边界，正则会跨条目匹配成
#   「无…体检要求」→ 把一条**引用国标**的条款误判成「体检无限制」。
#   症状很隐蔽：value 里明明写着「体检标准严格按照教育部…执行」，
#   却被标成 free —— 方向反了，且比标成 restrict 更危险（会让人以为没门槛）。
_ITEM_BOUNDARY_RE = re.compile(r"\d{1,2}\s*[、.．]|[（(][一二三四五六七八九十\d]{1,3}[）)]")


def _match_physical_free(sent: str) -> bool:
    """判断句子是不是「体检放宽」表述。

    比直接 `PHYSICAL_FREE_RE.search(sent)` 多两层过滤：
    1. **匹配文本内部不得跨越编号条目边界**（见 _ITEM_BOUNDARY_RE 的说明）
    2. **匹配文本里必须出现物理关键词**（见 _PHYSICAL_KEYWORD_RE 的说明）
    """
    for m in PHYSICAL_FREE_RE.finditer(sent):
        txt = m.group(0)
        if _ITEM_BOUNDARY_RE.search(txt):
            continue  # 跨条目了，否定词和体检对象不在同一句义里
        if not _PHYSICAL_KEYWORD_RE.search(txt):
            continue  # 被否定的不是体检（如「无男女比例限制」）
        return True
    return False


def _scoped_relaxation(sent: str) -> bool:
    """判断是不是「**有范围限定**的放宽」。

    「除国家规定的专业体检要求限制外，学校其他专业不设体检要求限制。」
    「除意见第一部分明确的不予录取的情形外，学校相关专业没有体检要求限制。」

    语义：**学校层面无额外限制，但国标（教学〔2003〕3号）仍然适用**。
    既不是硬限制，也不是纯粹无限制 —— 应判 ref（引用国标）。

    判据：例外部分（除…外）里出现**外部依据**（国家规定/国标/教育部/
    指导意见/意见第一部分/有关规定）→ 说明学校在引用国标而非自设限制。
    """
    m = _EXCEPT_SCOPE_RE.search(sent)
    if not m:
        return False
    scope_txt = m.group(0)
    if _EXCEPT_EXTERNAL_RE.search(scope_txt) or _EXCEPT_GENERIC_RE.search(scope_txt):
        return True
    return False


def _has_hard_physical_restriction(sent: str) -> bool:
    """判断句子里**是否真的存在**硬性体检限制。

    ★ 不能简单用「句中是否出现硬词」—— 必须先剥掉否定前缀。
      「学校所有招生专业均无身高要求」出现「身高」，
      但「身高」前面是「均无」，是**被否定的对象** → 不是限制。
      「色弱不予录取医学类」出现「色弱」且无否定 → 是限制。

    实现：把否定前缀覆盖掉的那一段挖空，再看剩下部分有没有后果词。
    这样「除以下专业外，其他专业无体检受限要求：轻度色觉异常…不能录取专业：…」
    里的「不能录取」依然会被抓到 → 整句维持 restrict，不会误判成 free。
    """
    # ★ 有范围限定的放宽（引用国标）→ 不是硬限制
    if _scoped_relaxation(sent):
        return False

    # 「除…外」例外作用域：若例外部分里带受限词，整句仍有限制
    #   （但「除体检不合格考生外」是国标例外，不算 —— 见 _EXCEPT_BENIGN_RE）
    m = _EXCEPT_SCOPE_RE.search(sent)
    if m:
        scope_txt = m.group(0)
        scope_txt = _EXCEPT_BENIGN_RE.sub("", scope_txt)
        if _EXCEPT_HARD_RE.search(scope_txt):
            return True

    stripped = _NEG_PREFIX_RE.sub("", sent)
    if _PHY_CONSEQ_RE.search(stripped):
        return True
    # ★ 正向量化门槛（「男生净身高170CM以上」）= 真加严，不能归 free
    if _PHY_POSITIVE_QUANT_RE.search(sent):
        return True
    # 量化指标（身高/体重/BMI/视力）只有在句中出现「限制类后果词」时才算限制
    if _PHY_QUANT_RE.search(stripped) and re.search(
            r"不得|不能|不予|不宜|限制|须|应", stripped):
        # 「身高要求」若已无否定前缀且与「要求/须/应」共现，视为加严
        return True
    return False

# 「身体健康状况要求」作为**章节标题**出现时，说明学校专门有一节讲体检，
# 即使正文写的是「除上级主管部门规定外无其他特殊要求」，
# 这也是一条**有效的体检信息**（= 遵国标，无校级加严），应当显式记下来。
#
# 为什么必须要求它是**标题**而不是任意出现：
#   「对符合报考条件、思想政治品德考核和身体健康状况检查合格的考生……」
#   —— 这是**录取规则**里的通用表述，不是体检要求。
#   实测有 28 篇章程属于这种误报场景，若按「出现即命中」会把
#   录取规则段落错误地记成体检条款 —— 这正是踩坑 #38「静默精度损失」的翻版：
#   数据看着更全了，实际是把噪声混进了风控字段。
# 只认「十、」「第十条」这种编号标题，误报面缩到 2 篇（且都是真·体检章节）。
PHYSICAL_SECTION_RE = re.compile(
    r"(?:^|[。；\s])(?:第[一二三四五六七八九十百]{1,3}条|[一二三四五六七八九十]{1,3}[、.．])\s*"
    r"身体健康状况(?:要求|标准|规定)")


def _physical_section_hit(sent: str) -> str | None:
    """判断句子是否是「身体健康状况要求」章节，返回该章节标题后的正文。

    只在句子**以编号标题开头**时才认，命中后返回标题之后的内容。
    """
    m = PHYSICAL_SECTION_RE.search(sent)
    if not m:
        return None
    tail = sent[m.end():].strip(" ：:。;；")
    # 标题后直接跟「十、录取规则」说明这一节是空的，不算有效条款
    if not tail or re.match(r"^[一二三四五六七八九十]{1,3}[、.．]", tail):
        return None
    # 截到**下一个**编号章节标题为止 —— 否则「身体健康状况要求」的正文
    # 会把紧随其后的「十一、录取规则」整段吞进来，
    # 让条款 value 里混进无关内容（实测会吞进 40+ 字录取规则）。
    nxt = re.search(r"[一二三四五六七八九十]{1,3}[、.．]\s*\S", tail)
    if nxt:
        tail = tail[:nxt.start()].strip(" ：:。;；")
    return tail[:200] if tail else None


def extract_clauses(text: str, school_id: str | None = None) -> list[dict]:
    """返回 [{category,subject,operator,value,unit,raw_text,section,confidence}]

    ★ 2026-12-08 起，**带作用域**的性别/语种限制由
      `etl/charter_scope_gate.py` 抽取，结果分两路：
        · level='school'  → 进本表（scope='all'）→ v_charter_gate（校级闸门）
        · level='program' → 进 `charter_scoped_clause`（每专业一行）
                            → v_program_scoped_gate（专业级闸门）
      判不出作用域的**一律不落硬约束**（宁可漏报，绝不误杀）。

    ★ 2026-12-08（Task #89）：`single_subject` 改由
      `etl/charter_subject_gate.py` 抽取，同样分两路，**不走 RULES**。
      原因：它的作用域判定方向与性别/语种**相反**（先找专业名，找不到才校级），
      且旧实现猜 scope 时抓到的全是脏值（`6.英语、翻译`、
      `科学与技术、软件工程、信息管理与信息系统4个中外合作办学`）。
    """
    from charter_subject_gate import extract_subject_clauses
    out: list[dict] = []
    seen: set[tuple] = set()
    section = "正文"
    phys_count = 0

    for sent in SENT_SPLIT_RE.split(text):
        sent = sent.strip()
        if not sent:
            continue
        m = CHAPTER_RE.search(sent)
        if m:
            section = m.group(1)
        if len(sent) > 400:
            sent = sent[:400]

        # 住宿费/书本费里的金额不是学费
        fee_sent = (("住宿费" in sent) or ("书本费" in sent) or ("代管费" in sent)) and ("学费" not in sent)

        # ---------- 单科门槛（2026-12-08 · Task #89） ----------
        # ★ 必须**先于** `extract_scope_gates` 且独立成段：
        #   单科门槛的作用域判定方向与性别/语种**相反**（先找专业名，
        #   找不到才校级 —— 见 `charter_subject_gate` 模块文档），
        #   不能共用一套判定。
        # ★ 同分排序规则里常有「单科成绩」字样，但那不是门槛（`SAME_SCORE_HINT`）。
        if not SAME_SCORE_HINT.search(sent):
            for sc in extract_subject_clauses(sent, school_id):
                if sc["level"] != "school":
                    continue          # 专业级 → extract_scoped_clauses
                key = ("single_subject", sc["subject"], ">=", sc["value"],
                       "all", sent[:60])
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "category": "single_subject",
                    "subject": sc["subject"],
                    "operator": ">=",
                    "value": sc["value"],
                    "unit": "分",
                    "scope": "all",
                    "raw_text": sent[:300],
                    "section": section,
                    "confidence": sc["confidence"],
                })

        # ---------- 带作用域的性别 / 语种限制（2026-12-08 新增） ----------
        for sg in extract_scope_gates(sent, school_id):
            if sg["level"] != "school":
                continue          # 专业级条款走 charter_scoped_clause
            if sg["operator"] == "ratio":
                continue          # 比例上限不是硬限制
            key = ("scope", sg["category"], sg["operator"], sg["value"], "all", sent[:60])
            if key in seen:
                continue
            seen.add(key)
            out.append({
                "category": sg["category"],
                "subject": None,
                "operator": sg["operator"],
                "value": sg["value"],
                "unit": None,
                "scope": "all",
                "raw_text": sent[:300],
                "section": section,
                "confidence": sg["confidence"],
            })

        for category, rx, op, subj_g, val_g, conf in RULES:
            # ★ 2026-12-08（Task #89）：`single_subject` **不走** RULES 这条通路。
            #   旧实现在这里用 `re.search(r"报考(…)专业")` 猜 scope，
            #   抓到的全是脏值（`6.英语、翻译`、`（四）"高本贯通"`、
            #   `科学与技术、软件工程、信息管理与信息系统4个中外合作办学`），
            #   而下游 `v_charter_gate.subject_min` 又不过滤 scope →
            #   专业级门槛被当成全校门槛执行 → 误杀（89 校 / 2672 单元）。
            #
            #   现在由 `charter_subject_gate.extract_subject_clauses()` 统一处理：
            #     校级 → 这里（scope='all'）
            #     专业级 → `extract_scoped_clauses()`（scope=专业名）
            #   两处都**必须**排除，否则会重复落库。
            if category == "single_subject":
                continue
            if category == "tuition" and fee_sent:
                continue
            for m in rx.finditer(sent):
                # ★ `if subj_g` / `if val_g` 是**假值陷阱**：捕获组 0（整句）
                #   是合法的组号，但 `if 0` 为假 → 整条规则被静默丢弃。
                #   必须用 `is not None` 判定「有没有这个组」。
                subject = m.group(subj_g) if subj_g is not None else None
                value = m.group(val_g) if val_g is not None else _FREE_VALUE
                if value is None or value == "":
                    continue
                # ★ 2026-12-08（Task #88）：free 方向必须过校级守卫。
                #   「英语专业不限外语语种」是专业级放宽，写成 scope='all'
                #   会取消别处的校级 restrict → 误杀。
                if op == "free" and category in ("language", "gender"):
                    if not _school_level_free(sent, m):
                        continue
                if category == "campus":
                    value = CHAPTER_CUT_RE.split(value)[0].strip()[:80]
                    if len(value) < 4:
                        continue
                if category == "tuition":
                    # 千分位逗号/空格要去掉，否则 value='000' 会被当成 0 元
                    value = value.replace(",", "").replace(" ", "")
                # 单科门槛几乎都绑定具体专业（如「涉外警务专业外语≥115」）。
                # 不记录 scope 会让校验器把全校都拦掉。
                scope = "all"
                if category == "single_subject":
                    sm = re.search(r"报考([^，。；：]{2,28}?)(?:专业|方向)", sent)
                    if not sm:
                        sm = re.search(r"([^，。；：]{2,28}?)(?:专业|方向)[^。；]{0,12}?(?:考生|高考|不录取|须)", sent)
                    if sm:
                        scope = re.sub(r"^第[一二三四五六七八九十百]+条\s*", "", sm.group(1))
                        scope = re.sub(r"\s+", "", scope).strip()
                unit = "分" if category == "single_subject" else (
                    "元/年" if category == "tuition" else None)
                key = (category, subject, op, value[:60], scope, sent[:60])
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "category": category,
                    "subject": subject,
                    "operator": op,
                    "value": value.strip()[:200],
                    "unit": unit,
                    "scope": scope,
                    "raw_text": sent[:300],
                    "section": section,
                    "confidence": conf,
                })

        # 体检：区分「明确受限」与「仅引用指导意见」，并排除调剂语境
        if PHYSICAL_RE.search(sent) and phys_count < 3 and g11e_trigger_allowed(sent):
            has_hard = _has_hard_physical_restriction(sent)
            # 「放宽表述」且整句没有硬限制 → 语义是「没有门槛」，
            # 必须归 free，绝不能进 restrict / advice / ref。
            #
            # ★ free 必须**先过对象绑定**：PHYSICAL_FREE_RE 只接受
            #   「体检/身体/专业 + 无 + 要求/限制」这种句式，
            #   裸的「无要求」不算（那是单科分数规则，见常量注释 (1)）。
            # ★ has_hard 用的是「剥掉否定前缀后再找后果词」的判据，
            #   所以「均无身高要求」能正确判成 free，而
            #   「除以下专业外…轻度色觉异常…不能录取专业：…」仍判成 restrict。
            is_free = _match_physical_free(sent) and not has_hard
            in_transfer = ("调剂" in sent) and not has_hard
            if not in_transfer:
                if is_free:
                    op = "free"
                elif re.search(r"慎重|建议|用人单位|仅供参考|提示", sent):
                    op = "advice"
                elif _scoped_relaxation(sent) and PHYSICAL_REF_RE.search(sent):
                    # ★「除国标规定的情形外，本校无额外限制」= 引用国标，
                    #   学校层面没加严 → 判 ref（不是 restrict，也不是纯 free）。
                    #   判 restrict 会让家长误以为这些专业有校级体检门槛。
                    op = "ref"
                else:
                    op = "ref" if (PHYSICAL_REF_RE.search(sent) and not has_hard) else "restrict"
                key = ("physical", None, op, sent[:60])
                if key not in seen:
                    seen.add(key)
                    out.append({
                        "category": "physical",
                        "subject": None,
                        "operator": op,
                        "value": sent[:200],
                        "unit": None,
                        "scope": "all",
                        "raw_text": sent[:300],
                        "section": section,
                        "confidence": 0.75 if op in ("ref", "free") else 0.85,
                    })
                    phys_count += 1

        # 「身体健康状况要求」**章节**：正文没有触发 PHYSICAL_RE 时补一条。
        # 这类章程写的是「除上级主管部门规定外无其他特殊要求」，
        # 语义上等于「遵国标、无校级加严」—— 是一条**有效信息**，
        # 记成 NULL 等于告诉下游「这所学校没提体检」，两者含义完全不同。
        if phys_count < 3:
            sec_body = _physical_section_hit(sent)
            if sec_body:
                op = "advice" if re.search(r"慎重|建议|仅供参考|理性填报|就业", sec_body) else "ref"
                key = ("physical", None, op, sent[:60])
                if key not in seen:
                    seen.add(key)
                    out.append({
                        "category": "physical",
                        "subject": None,
                        "operator": op,
                        "value": sec_body,
                        "unit": None,
                        "scope": "all",
                        "raw_text": sent[:300],
                        "section": section,
                        "confidence": 0.7 if op == "advice" else 0.75,
                    })
                    phys_count += 1

    return out


def extract_scoped_clauses(text: str, school_id: str | None = None) -> list[dict]:
    """抽出**专业级**的性别 / 语种 / 单科门槛限制。

    返回 [{category, operator, value, scope, raw_text, section, confidence}]，
    每个专业一行（scope = 专业名）。

    ★ 校级条款不在这里 —— 它们由 `extract_clauses` 写进 `charter_clause`。
      两边混表就会把专业级限制又变成校级（这正是要修的缺陷）。

    ★ 单科门槛（2026-12-08 · Task #89）由 `charter_subject_gate` 抽，
      scope 可能是三种形态之一（视图侧 `v_program_scoped_gate` 分别匹配）：
        ① 具体专业名      `英语`、`环境科学(中外合作办学)`
        ② 群组词          `中外合作办学`、`高本贯通`、`国际班`
        ③ 学科门类词      `艺术类`、`体育类`
    """
    from charter_subject_gate import extract_subject_clauses

    out: list[dict] = []
    seen: set[tuple] = set()
    section = "正文"
    for sent in SENT_SPLIT_RE.split(text):
        sent = sent.strip()
        if not sent:
            continue
        m = CHAPTER_RE.search(sent)
        if m:
            section = m.group(1)
        if len(sent) > 400:
            sent = sent[:400]

        # ---------- 单科门槛（专业级） ----------
        if not SAME_SCORE_HINT.search(sent):
            for sc in extract_subject_clauses(sent, school_id):
                if sc["level"] != "program":
                    continue          # 校级 → extract_clauses
                for scope in sc["scopes"]:
                    key = ("single_subject", ">=", sc["value"], scope, sent[:60])
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append({
                        "category": "single_subject",
                        "subject": sc["subject"],
                        "operator": ">=",
                        "value": sc["value"],
                        "scope": scope,
                        "raw_text": sent[:300],
                        "section": section,
                        "confidence": sc["confidence"],
                    })

        # ---------- 性别 / 语种限制（专业级） ----------
        for sg in extract_scope_gates(sent, school_id):
            if sg["level"] != "program":
                continue
            for scope in sg["scopes"]:
                key = (sg["category"], sg["operator"], sg["value"], scope, sent[:60])
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "category": sg["category"],
                    "subject": None,
                    "operator": sg["operator"],
                    "value": sg["value"],
                    "scope": scope,
                    "raw_text": sent[:300],
                    "section": section,
                    "confidence": sg["confidence"],
                })
    return out


# ---------------------------------------------------------------- 建表

def g11_ddl() -> str:
    from schema_guard import assert_scoped, segment

    sql = segment("G-11")
    assert_scoped(sql, {"charter_clause", "school_charter", "core_school_parent",
                        "charter_scoped_clause", "v_charter_gate",
                        "v_charter_coverage", "v_program_charter_gate",
                        "v_program_scoped_gate"})
    return sql


def split_sql(sql: str) -> list[str]:
    """按分号切分 SQL，但忽略引号内的分号（GROUP_CONCAT 分隔符里有 '; '）。"""
    out: list[str] = []
    buf: list[str] = []
    quote = None
    for ch in sql:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            buf.append(ch)
        elif ch == ";":
            out.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        out.append("".join(buf))
    return out


def ensure_schema(conn: sqlite3.Connection):
    if conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='school_charter'").fetchone()[0]:
        return
    conn.executescript(g11_ddl())
    conn.commit()


# ---------------------------------------------------------------- 主流程

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写库；默认只试跑")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--year", type=int, default=0)
    ap.add_argument("--delay", type=float, default=0.15)
    ap.add_argument("--refresh", action="store_true", help="忽略本地缓存重新下载")
    ap.add_argument("--workers", type=int, default=8, help="并发下载线程数")
    args = ap.parse_args()

    items = json.loads(IDX.read_text(encoding="utf-8"))
    if args.year:
        items = [x for x in items if x["year"] == args.year]

    # 同一校同一年只保留最新发布的一篇
    best: dict[tuple, dict] = {}
    for x in items:
        k = (x["school_name"], x["year"])
        if k not in best or x["listed_date"] > best[k]["listed_date"]:
            best[k] = x
    items = sorted(best.values(), key=lambda x: x["dxsbb_id"])
    if args.limit:
        items = items[: args.limit]

    HTML_DIR.mkdir(parents=True, exist_ok=True)

    # 先并发下载缺失原件；已缓存的直接复用。串行下载 2,849 页要半小时，
    # 并发后约 3 分钟，且已下载的部分永不重复请求。
    todo = [x for x in items
            if args.refresh or not (HTML_DIR / f"{x['dxsbb_id']}.html").exists()]
    if todo:
        print(f"downloading {len(todo)} pages with {args.workers} workers", flush=True)

        def dl(x):
            fp = HTML_DIR / f"{x['dxsbb_id']}.html"
            try:
                fp.write_text(fetch(x["url"]), encoding="utf-8")
                return x["dxsbb_id"], None
            except Exception as e:
                return x["dxsbb_id"], str(e)

        done = fail = 0
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            for fut in as_completed([ex.submit(dl, x) for x in todo]):
                ident, err = fut.result()
                if err:
                    fail += 1
                    print(f"download fail {ident}: {err}", flush=True)
                else:
                    done += 1
                    if done % 200 == 0:
                        print(f"  downloaded {done}/{len(todo)}", flush=True)
        print(f"download done={done} fail={fail}", flush=True)

    conn = sqlite3.connect(DB)
    if args.apply:
        ensure_schema(conn)
    matcher = build_matcher(conn)

    stat = {"ok": 0, "empty": 0, "failed": 0, "clauses": 0, "nomatch": 0}
    for i, x in enumerate(items, 1):
        fp = HTML_DIR / f"{x['dxsbb_id']}.html"
        try:
            if not fp.exists():
                stat["failed"] += 1
                continue
            h = fp.read_text(encoding="utf-8", errors="ignore")
            text = html_to_text(h)
            # ★ 图片型章程的正文在扫描图里（HTML 只有导语），OCR 结果由
            #   `etl/charter_ocr.py` 落在 data/charter/ocr/<id>.txt。
            #   不优先读它的话，重抓会把 OCR 抽出来的条款覆盖成 0 条，
            #   同时把 parse_status 打回 'empty'（踩坑 #69）。
            ocr_fp = ROOT / "data" / "charter" / "ocr" / f"{x['dxsbb_id']}.txt"
            if ocr_fp.exists():
                ocr_txt = ocr_fp.read_text(encoding="utf-8", errors="ignore")
                if len(ocr_txt) > len(text):
                    text = ocr_txt
            # ★ 匹配必须**先于**抽取完成（2026-12-08 修复）。
            #   school_id 决定「外语类各专业」这类**类级**表述的展开范围 ——
            #   展开成该校自己的外语专业，而不是全国所有英语专业。
            #   旧顺序（先抽取、后匹配）导致 school_id 永远是 None，
            #   类级展开直接失败 → 整句作用域判不出来（漏报）。
            raw_name = x["school_name"]
            clean_name = clean_school_name(raw_name)
            sid, mt = matcher(raw_name)
            clauses = extract_clauses(text, sid)
            scoped = extract_scoped_clauses(text, sid)
            status = "ok" if len(text) > 300 and clauses else ("empty" if len(text) <= 300 else "ok")
            if mt == "none":
                stat["nomatch"] += 1
            stat[status] += 1
            stat["clauses"] += len(clauses) + len(scoped)

            if args.apply:
                cur = conn.execute(
                    """INSERT INTO school_charter
                       (school_id, school_name, match_type, year, source, source_url,
                        source_id, local_path, content_sha1, text_len, clause_count,
                        parse_status, fetched_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(source, source_id) DO UPDATE SET
                         school_id=excluded.school_id, school_name=excluded.school_name,
                         match_type=excluded.match_type,
                         text_len=excluded.text_len, clause_count=excluded.clause_count,
                         parse_status=excluded.parse_status, fetched_at=excluded.fetched_at""",
                    (sid, clean_name, mt, x["year"], "dxsbb", x["url"],
                     str(x["dxsbb_id"]), str(fp.relative_to(ROOT)),
                     hashlib.sha1(text.encode()).hexdigest()[:16], len(text),
                     # ★ clause_count 必须**含**专业级条款。
                     #   巡检 BB30 用「clause_count=0 且正文很长」判「正文被截断」，
                     #   若专业级条款不计入，一篇只有限语种限制的章程会被误判成
                     #   「正文在、条款没了」→ 假警报。
                     len(clauses) + len(scoped),
                     status, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                )
                cid = conn.execute(
                    "SELECT charter_id FROM school_charter WHERE source='dxsbb' AND source_id=?",
                    (str(x["dxsbb_id"]),)).fetchone()[0]
                conn.execute("DELETE FROM charter_clause WHERE charter_id=?", (cid,))
                conn.executemany(
                    """INSERT INTO charter_clause
                       (charter_id,category,subject,operator,value,unit,scope,raw_text,section,confidence)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    [(cid, c["category"], c["subject"], c["operator"], c["value"],
                      c["unit"], c["scope"], c["raw_text"], c["section"], c["confidence"])
                     for c in clauses],
                )
                # ★ 专业级条款落**另一张表**（charter_scoped_clause）。
                #   绝不能写进 charter_clause —— 那张表的 language/gender
                #   会被 v_charter_gate 用 MAX() 提升成**校级**限制。
                #   实测那样会误拦 20 校 275 个 2026 一段招生单元。
                conn.execute("DELETE FROM charter_scoped_clause WHERE charter_id=?", (cid,))
                conn.executemany(
                    """INSERT OR IGNORE INTO charter_scoped_clause
                       (charter_id,school_id,category,subject,operator,value,scope,raw_text,section,confidence)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    [(cid, sid, c["category"], c.get("subject"), c["operator"], c["value"],
                      c["scope"], c["raw_text"], c["section"], c["confidence"])
                     for c in scoped],
                )
                if i % 100 == 0:
                    conn.commit()
        except Exception as e:
            stat["failed"] += 1
            print(f"[{i}/{len(items)}] FAIL {x['school_name']}: {e}", flush=True)

        if i % 200 == 0:
            print(f"[{i}/{len(items)}] ok={stat['ok']} empty={stat['empty']} "
                  f"fail={stat['failed']} clauses={stat['clauses']}", flush=True)

    if args.apply:
        conn.commit()
        # ★ 重建的视图清单必须**包含** v_program_scoped_gate。
        #   它是专业级闸门的唯一入口 —— 不重建的话，
        #   抽了一堆专业级条款却没有任何视图消费它们，等于白抽。
        for v in ("v_program_charter_gate", "v_charter_gate", "v_charter_coverage",
                  "v_program_scoped_gate"):
            conn.execute(f"DROP VIEW IF EXISTS {v}")
        for stmt in split_sql(g11_ddl()):
            if "CREATE VIEW" in stmt.upper():
                conn.execute(stmt)
        conn.commit()
    conn.close()
    print("STAT", stat, "APPLY" if args.apply else "DRY-RUN")


if __name__ == "__main__":
    main()
