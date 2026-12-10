"""G-11c 修复：单科门槛条款的**作用域**判定（2026-12-08 · Task #89）。

为什么必须单独一套
------------------
单科门槛（`单科成绩不低于 X 分`）是**硬拦截**（`SINGLE_SUBJECT_MARGIN` 在
`volunteer_plan.HARD_RISK` 里），且它和性别/语种限制有一个**关键差异**：

    性别/语种限制是「**只有**某专业受限」→ 其余专业**更宽松**。
    单科门槛是「某专业**必须**达到 X 分」→ 其余专业**不受影响**。

旧实现有**三处**致命缺陷：

    ① 抽取侧：`charter_extract.py` 用 `re.search(r"报考([^，。；：]{2,28}?)(?:专业|方向)")`
       猜 scope。抓到什么是算什么 —— 实测 137/260 行的 scope 是
       `6.英语、翻译`、`（四）"高本贯通"`、
       `科学与技术、软件工程、信息管理与信息系统4个中外合作办学`
       这类**脏值**（把整段列表、编号、章标题都塞进了 scope）。

    ② 视图侧：`v_charter_gate.subject_min` 用 `GROUP_CONCAT` **无条件**拼接
       **所有** scope 的条款（不加 `scope='all'` 过滤），
       于是「英语专业英语≥110」被当成**全校**门槛执行。

    ③ 闸门侧：`volunteer_pool.single_subject_warn()` 的 `_RULE_RE` 虽然解析出了
       `scope` 字段，但**从没用过它** —— 只比分数，作用域被完全忽略。
       实测「scope 前 4 字能在专业名里对上」的比例只有 **46/2000**。

实测影响面：137 条非校级条款涉及 **89 校**，2026 一段受影响 **2672 个单元 / 117 校**。
失效姿势是**误杀**：`英语>=110` 会把该校**所有**专业的考生都拦掉，
而这条门槛本来只针对英语专业。

三态作用域
----------
    作用域 = 具体专业 → `charter_scoped_clause` → `v_program_scoped_gate` 按专业匹配
    作用域 = 全校     → `charter_clause(scope='all')` → `v_charter_gate`（校级闸门）
    作用域 = 判不出   → **不落任何硬约束**（宁可漏报，绝不误杀）

★ 与 `charter_scope_gate`（性别/语种）的**关键差异**
----------------------------------------------------
`charter_scope_gate` 的判定顺序是「先找校级量词，找不到就**放弃**」，
因为那里判的是**限制**（restrict），提升到校级 = 误杀。

单科门槛的校级表述很稀疏：
    「外语单科成绩需达到90分及以上」  ← 前面**没有任何专业名**
这句话没说限制谁，**默认就是全校**。

所以本模块的判定顺序是**反的**：
    **先找专业名，找不到才是校级。**

这是「判不出就不落」原则在本模块的**唯一例外**，必须写清楚，
否则下一个人会把它「统一」回去。

⚠️ 这个反向判定的**安全边界**是「专业名必须真实存在」：
   专业级判定只有匹配到 `core_program` 里真实存在的专业名才成立。
   匹配不到 → 落到校级（更严的方向）。
   为此必须加一道**兜底**：句子里**出现**「专业」但绑定不成功 → 判不出来 → 不落库。
   否则「报考XX专业的考生英语成绩不低于90分」里 XX 解析不出时会误落到校级 → 误杀。

判定链（`_resolve_scope`）
--------------------------
    ① 取**比较词**（不低于/不得低于/≥…）位置作为锚点 `anchor`。
    ② 在锚点**左侧**绑定科目词（英语/外语/数学…）：
       「英语单科成绩不低于95分」→ 科目=英语。
       同一句可能有**多个**门槛，每个门槛**分别**绑定自己的科目
       （「英语不低于115分且数学不低于110分」→ 英语/数学）。
    ③ 沿锚点**向左回溯**，找**最近的「X专业」组**：
       找到且中间无分句边界 → **专业级**。
       找到但中间**有**分句边界 → 只在**该分句内**再找（见 ④）。
    ④ ★ 分句边界是**关键**：
       「英语、商务英语专业要求外语语种为英语，且英语专业要求英语单科成绩总分不低于95分…，
       商务英语专业要求英语单科成绩总分不低于90分…」
       —— 第二个门槛的「专业」在前一个分句里，必须**按分句切分后**分别判定。
       否则第二个门槛会绑到第一个门槛的专业组上（英语 vs 商务英语）→ 张冠李戴。
    ⑤ 找不到专业名 → **校级**。
    ⑥ 软化措辞（「慎重填报」「谨慎报考」「建议…的考生填报」）→ 不是硬门槛，不落库。
    ⑦ 分数越界（<1 或 >150）→ 不落库。
       浙江单科满分是 **150**（不是 750）；
       实测有 1 行是「大学英语四级 425 分」—— 那是**转段**要求、不是高考单科门槛。

用法
----
    from charter_subject_gate import extract_subject_clauses
    for c in extract_subject_clauses(text, school_id):
        ...   # c['level'] = 'program' | 'school'
               # c['scopes'] = [专业名, ...]
               # c['subject'] = '英语' | '外语' | ...
               # c['value'] = 95
"""
from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

if str(ROOT / "etl") not in sys.path:
    sys.path.insert(0, str(ROOT / "etl"))

from charter_scope_gate import (  # noqa: E402
    _list_ending_at, _match_major, _expand_class, major_vocab,
)

# --------------------------------------------------------------------------
# 科目词表
# --------------------------------------------------------------------------
# ★ 「外语」和「英语」是**两套口径**，但闸门侧必须**互认**：
#   章程写「英语单科成绩不低于95分」是**英语**；
#   章程写「外语单科成绩不低于100分」是**外语**。
#   浙江考生只报一科外语成绩（含日/俄/法等语种），不分「英语/外语」两科。
#   所以比较时「英语」门槛和「外语」门槛都用考生那一科来比
#   （见 `normalize_subject`）。
#
# 「政治」在浙江是「思想政治」；「文科综合/理科综合」是旧高考口径，
# 保留在表里只是防止误抽别的词。
_SUBJECT_RE = (
    r"(语文|数学|英语|外语|物理|化学|生物|历史|政治|地理|文科综合|理科综合)"
)

# 科目词必须在**比较词左侧**，中间只允许「成绩类」修饰
#
# ★ 修饰词表必须够宽，且**顺序不定**：
#   「英语单科成绩**总分**不低于95分」
#   「外语单科**成绩原始分**不低于110分」
#   「英语**文化成绩**不低于110分」     ← 河北/天津一带常用「文化成绩」
#   「**高考**英语**笔试成绩**不低于100分」
#   窄了或写死顺序就把整条门槛丢掉（漏报）。
_SUBJ_MOD = (r"(?:单科|科目|成绩|分数|原始分|总分|总成绩|卷面分|文化成绩|文化分|"
             r"笔试成绩|笔试|高考|统考|按|以|满分|计算|折合|折算|的|该|要求|标准|"
             r"须|需|应|均|都|不低于)")
_SUBJ_BEFORE = re.compile(_SUBJECT_RE + _SUBJ_MOD + r"*$")

# 「文化成绩」这类修饰词**在科目词之前**也常见：
#   「要求考生高考英语文化成绩不低于100分」
#   「其英语笔试成绩（满分为150分时）要求不低于100分」
# 所以科目词前面允许挂「高考/统考/考生/其/的」等前缀。
_SUBJ_PREFIX = re.compile(r"(?:高考|统考|考生|其|该|的|普通高考|全国|外语科目)+$")

# 「数学单科成绩要求：理科试验班类（数学）专业≥120分」——**标签式**科目声明
_SUBJ_LABEL = re.compile(
    r"(语文|数学|英语|外语|物理|化学|生物|历史|政治|地理)"
    r"(?:单科|科目)?(?:成绩|分数)?要求\s*[:：]")

# 比较词
_CMP = re.compile(
    r"(?:不低于|不得低于|不得少于|不小于|大于等于|须达到|应达到|应不低于|"
    r"必须达到|需达到|达到|≥|>=)\s*(\d{2,3})\s*分")

# 软化措辞 → 不是硬门槛
_SOFT_AFTER = re.compile(
    r"(?:慎重|谨慎|建议|提醒|注意|尽量|最好|宜报|慎报|慎选)")
# 「XX单科成绩未达到95分的考生慎重填报」——**未达到**= 已达标的考生不受限
_SOFT_PATTERN = re.compile(
    r"(?:未达到|未达|达不到|低于)\s*\d{2,3}\s*分[^。；]{0,20}"
    r"(?:慎重|谨慎|建议)")

# 分句边界（★ 作用域判定的关键）
_CLAUSE_BREAK = re.compile(r"[。；;！!？?]")

# ★ **逗号也是分句边界** —— 但只对「并列的专业组」生效。
#   「英语、商务英语专业要求…，且英语专业要求英语单科成绩不低于95分」
#   第二个门槛属于「英语专业」，不属于「英语、商务英语」。
#   若不按逗号切，第二个门槛会绑到第一个的专业组 → 张冠李戴。
_CLAUSE_SPLIT = re.compile(r"[，,；;。！？!]")

# 「X专业」标记
_MAJOR_MARK = re.compile(r"专业")

# 「专业」的普通名词用法（这些不是专业名）
_NOT_MAJOR_CTX = re.compile(
    r"(?:不设专业级差|分配专业|确定考生专业|专业级差|转专业|专业调剂|"
    r"专业目录|专业设置|专业介绍|专业名称|专业代码|专业分数线|专业总数)")

# 「报考X专业的考生」强绑定
_APPLICANT = re.compile(r"报考(?:我校|该校)?[^，。；：]{0,24}?专业(?:的)?考生")

# 「填报X专业的考生」
_APPLICANT2 = re.compile(r"填报(?:我校|该校)?[^，。；：]{0,24}?专业(?:的)?考生")

# 省份条件（区内/区外/浙江省考生/外省考生）—— 门槛**按省份分档**，
# 对浙江考生只能用**浙江省**那一档；其它档位不能当作通用门槛。
#
# ★ 实测：西藏大学「区内语文≥80分/区外语文≥90分」、
#   温州大学「浙江省考生要求外语单科成绩不低于60分，外省考生要求…不低于50分」。
#   对浙江考生：**区外/外省**那一档才是适用的（「区外」含浙江），
#   「区内/浙江省」那一档是给本地考生的，不能拿来卡浙江考生 ——
#   否则会把门槛抬高（更严），对本地生反而是错的。
_PROVINCE_LOCAL = re.compile(r"(?:区内|本区)")
_PROVINCE_OUT = re.compile(r"(?:区外|外省|省外|非浙江|非本省)")
_PROVINCE_ZJ = re.compile(r"(?:浙江省?考生|浙江考生|省内考生|本省考生)")

# ★ 招生计划**分档**（新疆/西藏等）：普通类 / 单列类 / 双语类 …
#   浙江考生一律是**普通类**，只有普通类那一档适用。
#   实测：伊犁师范大学「普通类…数学≥40分，单列类…数学≥35分」——
#   两条都收就会互相冲突（35 分那条对浙江考生是错的）。
_PLAN_LOCAL = re.compile(r"(?:普通类|普通计划|汉语言|民考汉)")
_PLAN_OUT = re.compile(r"(?:单列类|双语类|民语言|民考民|定向|南疆单列|援疆)")

# 口试不是高考单科
_ORAL_EXAM = re.compile(r"口试")


def _norm_parens(s: str) -> str:
    """全角括号 → 半角。

    ★ 为什么必须有：章程里写「临床医学（中外合作办学）」，
      而 `core_program.base_name` 里存的是「临床医学(中外合作办学)」
      （实测 757/758 个带括号的 base_name 用半角）。
      不归一化 → 专业名对不上 → 作用域判不出来 → 门槛被丢弃（漏报）。
    """
    return s.replace("（", "(").replace("）", ")")


# --------------------------------------------------------------------------
# ★ 括号保留的专业名词表（**不复用** `charter_scope_gate._list_ending_at`）
# --------------------------------------------------------------------------
# 为什么必须另建一套
# ------------------
# `_list_ending_at` 走 `_mask_parens`，会把「（中外合作办学）」整段掩掉，
# 于是「机械工程（中外合作办学）专业」只得到 `机械工程` ——
# 而 `机械工程` 在 core_program 里是 **308 个单元的主干**，
# 一旦按专业级落库，这条门槛会命中该校所有机械工程单元（含非中外的）→ 误杀。
#
# 实测：`环境科学(中外合作办学)` base=4 / enroll=32，但主干前缀 415 个 ——
#       丢掉括号就是 100 倍的过匹配。
#
# 所以本模块的组解析**保留括号**，输出「主干 + 限定词」两段，
# 由 `v_program_scoped_gate` 侧按「主干相等 且 限定词出现在括号里」匹配。
_QUAL_SEP = re.compile(r"([（(])")


def _qual_vocab() -> tuple[set[str], dict[str, str], re.Pattern]:
    """返回 (完整名集合含括号, enroll_name→base_name, 括号保留的主干正则)。

    与 `major_vocab` 的差别：这里**不掩括号**，
    `环境科学(中外合作办学)` 会作为一个整体 token 被匹配到。
    """
    global _QUAL_SET, _QUAL_RE
    if _QUAL_SET is None:
        base, e2b, _ = major_vocab()
        st: set[str] = set()
        for n in base:
            st.add(_norm_parens(n))
        for en in e2b:
            st.add(_norm_parens(en))
        _QUAL_SET = {n for n in st if n}
        alt = "|".join(re.escape(n) for n in sorted(_QUAL_SET, key=len, reverse=True))
        _QUAL_RE = re.compile(r"(?:" + alt + r")")
    return _QUAL_SET, {}, _QUAL_RE


_QUAL_SET: set[str] | None = None
_QUAL_RE: re.Pattern | None = None

# 群组限定词：这些**不是**专业名，而是「一类专业」的标签。
# 「中外合作办学专业要求外语不低于90分」—— 章程没说哪个专业，
# 说的是**所有中外合作办学专业**。
#
# ★ 实测覆盖：%中外合作办学% 4709 个单元、%高本贯通% 136、%国际班% 39、
#   %学术互认% 9。而「艺术类/体育类」这类**不能**按限定词匹配 ——
#   那是学科门类，得走 base_name 前缀（另见 `_CLASS_PREFIX`）。
_GROUP_QUAL = re.compile(
    r"^(?:中外合作办学|高本贯通|学术互认|国际班|双语班|双语教学|"
    r"少数民族班|民族班|预科班|定向|中外高水平大学学生交流计划)$")

# 「艺术类/体育类/美术类…」——学科门类前缀
_CLASS_PREFIX = re.compile(r"^(艺术|体育|美术|音乐|舞蹈|表演|设计)类?$")

# 两个专业 token 之间允许的列表连接符（保留括号后，逗号也算）
_QUAL_GAP = re.compile(r"^(?:、|，|,|；|;|以及|和|及|与|含|包括|等|\s)*$")


def _split_qualified(tok: str) -> tuple[str, str]:
    """把 `环境科学(中外合作办学)` 拆成 ('环境科学', '中外合作办学')。

    没有括号 → ('环境科学', '')。
    ★ 只认**第一对**括号：`经济学(中外合作办学)` 的限定词是「中外合作办学」；
      `小学教育(经亨颐实验班)` 的限定词是「经亨颐实验班」。
      多重括号的罕见情形取第一段即可 —— 匹配时用的是「限定词出现在括号里」，
      不是全等，所以不要求拆得绝对精确。
    """
    t = tok.strip()
    i = t.find("(")
    if i < 0:
        return t, ""
    j = t.find(")", i + 1)
    if j < 0:
        return t[:i], t[i + 1:]
    return t[:i], t[i + 1:j]


def _major_groups_before(norm: str, limit: int) -> list[tuple[list[str], int, int]]:
    """在 norm[:limit] 里找所有「X专业」组，**保留括号限定词**。

    返回 [(专业名列表, 组起点, 组终点), ...]，按**从右到左**排序。
    专业名可能是 `环境科学(中外合作办学)` 这种带括号的完整形态，
    也可能是 `中外合作办学` 这种**群组词**（无主干）。
    """
    out: list[tuple[list[str], int, int]] = []
    _, _, rx = _qual_vocab()
    for pm in _MAJOR_MARK.finditer(norm, 0, limit):
        names = _qual_list_ending_at(norm, pm.end(), rx, pm.start())
        if not names:
            continue
        out.append((names, pm.start(), pm.end()))
    if out:
        out.reverse()
        return out

    # ★ 回退：「视觉传达设计、环境设计要求外语单科成绩不低于60分」——
    #   句子里**没有**「专业」二字，但显然是针对这两个专业的。
    #   只在「紧贴比较词之前就是专业名列表」时成立。
    hits = [(m.start(), m.end(), m.group(0)) for m in rx.finditer(norm, 0, limit)]
    if not hits:
        return out
    keep_idx = [len(hits) - 1]
    for i in range(len(hits) - 2, -1, -1):
        gap = norm[hits[i][1]:hits[keep_idx[-1]][0]]
        if _QUAL_GAP.match(gap):
            keep_idx.append(i)
        else:
            break
    names = []
    for i in reversed(keep_idx):
        nm = hits[i][2]
        pm2 = re.match(r"[(（]([^（()）]{1,30})[)）]", norm[hits[i][1]:hits[i][1] + 40])
        if pm2:
            nm = f"{nm}({pm2.group(1)})"
        if nm not in names:
            names.append(nm)
    # 组尾必须紧贴比较词（中间只允许「等」「的」）
    last_end = hits[keep_idx[0]][1]
    if re.fullmatch(r"(?:等|的|均|都|应|须|需|要求)*", norm[last_end:limit]):
        return [(names, hits[keep_idx[0]][0], last_end)]
    return out


def _qual_list_ending_at(text: str, end: int, rx: re.Pattern,
                         mark_start: int | None = None) -> list[str]:
    """抽取以 end 结尾的连续专业名列表（**不掩括号**）。

    与 `_list_ending_at` 同构，但：
      ① 不做括号掩码 —— `环境科学(中外合作办学)` 整体命中；
      ② 长度优先的 alternation 保证 `商务英语` 不会被 `英语` 抢先命中；
      ③ 群组词（`中外合作办学`）也能作为 token 命中。

    `mark_start` = 「专业」二字的位置。群组词要在这里**往前**找，
    因为它不在专业名词表里，只能靠 `_GROUP_QUAL` 识别。
    """
    hits = [(m.start(), m.end(), m.group(0)) for m in rx.finditer(text, 0, end)]

    # ★ 学科门类词优先：「艺术、体育类专业≥60分」「美术类专业…」
    #   它不在专业名词表里（表里只有具体专业名）。
    #   ★ 必须**先于** hits 分支判：`艺术` 这个词可能在别的专业名里
    #     命中（例如 `艺术史论`），hits 非空就不会走到门类分支，
    #     于是「艺术、体育类专业」被错绑成前一个专业组 → 张冠李戴。
    if mark_start is not None:
        tail2 = re.sub(r"(?:等)?(?:[一二三四五六七八九十百\d]+个)?$",
                       "", text[:mark_start])
        # ★ 只取**紧贴「专业」二字之前**的那一段门类词。
        #   不能对整段 `tail2` 做 findall —— 后面的分句里只要出现
        #   「设计」「表演」「美术」这类词就会被命中，
        #   导致后面每一条门槛都绑到同一个门类上（实测浙江师范大学连串 3 条）。
        seg = re.search(r"([^，。；：（）()]{1,16}类)$", tail2)
        got: list[str] = []
        if seg:
            for part in re.split(r"[、,]", seg.group(1).strip()):
                part = part.strip()
                # ★ 去掉条目编号（`4.`、`（2）`、`第5条`）——
                #   章程常用「4.艺术类、体育类专业」的写法，编号粘在第一个
                #   门类词上，`_CLASS_PREFIX.match('4.艺术类')` 必然失败，
                #   于是「艺术类」被静默丢掉（实测浙江师范大学六门槛句）。
                part = re.sub(r"^(?:第)?[（(]?[\d一二三四五六七八九十百]+[)）.．、]?", "", part).strip()
                if not part:
                    continue
                if not part.endswith("类"):
                    part += "类"
                if _CLASS_PREFIX.match(part):
                    got.append(part)
        if got:
            return got

    # ★ 群组词：「中外合作办学专业」「高本贯通专业」
    #   这类组**没有主干专业名**，专业名词表里查不到，必须单独识别。
    #   放在最前判 —— 否则「中外合作办学」会被当成「没有专业名」而落到校级。
    if mark_start is not None:
        tail = re.sub(r"(?:等)?(?:[一二三四五六七八九十百\d]+个)?$",
                      "", text[:mark_start])
        gm = re.search(r"([^，。；：、（）()]{2,20})$", tail)
        if gm and _GROUP_QUAL.match(gm.group(1).strip()):
            return [gm.group(1).strip()]

    if not hits:
        return []
    keep_idx = [len(hits) - 1]
    for i in range(len(hits) - 2, -1, -1):
        gap = text[hits[i][1]:hits[keep_idx[-1]][0]]
        if _QUAL_GAP.match(gap):
            keep_idx.append(i)
        else:
            break
    names: list[str] = []
    for i in reversed(keep_idx):
        name = hits[i][2]
        # ★ 把 token **紧随其后**的括号限定词补回来。
        #   `林学(中加合作办学项目)` 的完整形态不在 `_qual_vocab` 里
        #   （它只是 4 个单元、拼写各异），正则只命中 `林学`，
        #   括号被跳过 → 存进去就是裸 `林学`（该校全部林学单元都会被命中）。
        #   补回来后 `_filter_real` 会因「完整名不在库里」而丢掉它 —— 正确。
        tail = text[hits[i][1]:hits[i][1] + 40]
        pm = re.match(r"[(（]([^（()）]{1,30})[)）]", tail)
        if pm:
            name = f"{name}({pm.group(1)})"
        if name not in names:
            names.append(name)
    return names


def _subject_of(norm: str, anchor: int) -> tuple[str | None, int]:
    """找出 anchor（比较词起点）**左侧**的科目词。

    返回 (科目, 科目词起点)。找不到返回 (None, anchor)。

    ★ 必须「每个门槛单独绑定自己的科目」：
      「英语（外语）单科成绩不低于115分且数学单科成绩不低于110分」
      两个门槛的科目不同（英语/数学）—— 若只看整句第一个科目，
      数学门槛会被写成英语门槛 → 考生数学 105 分被误判英语不足。
    """
    # ★ 窗口不能太窄：
    #   「英语专业要求英语单科成绩总分不低于95分」——
    #   科目词「英语」距比较词 8 字，但前面还可能有「且」「要求」等。
    #   实测「商务英语专业要求英语单科成绩总分不低于90分」窗口要 20+。
    #   窗口内若出现分句边界，只取边界之后的部分（不跨分句取科目）。
    tail = norm[max(0, anchor - 40):anchor]
    cut = 0
    for m in _CLAUSE_SPLIT.finditer(tail):
        cut = m.end()
    tail = tail[cut:]
    # ★ 「英语（外语）单科成绩不低于115分」—— 括号里是**同义科目别名**，
    #   不剥掉就绑不上科目词。只在「括号内容 ≤6 字且不含专业」时剥。
    # ★ 「英语笔试成绩（满分为150分时）要求不低于100分」——
    #   括号里是**分值换算说明**，不是专业名。这里剥掉所有括号内容，
    #   只在「科目绑定」这一个用途上剥 —— 作用域判定仍用原文。
    tail_s = re.sub(r"[（(][^（()）]{1,40}[)）]", "", tail)
    m = _SUBJ_BEFORE.search(tail_s)
    if m:
        # 位置映射：剥离后的偏移不能直接用于原文 —— 但 `_subject_of` 的第二个
        # 返回值只用于「科目是否在分句之外」的判断，用近似位置即可。
        return m.group(1), max(0, anchor - 40) + cut + m.start(1)
    # ★ 「要求考生**高考**英语文化成绩不低于100分」——
    #   科目词前面挂了「高考/考生/其」等前缀，`_SUBJ_BEFORE` 的 `$` 锚不住。
    #   在科目词与比较词之间允许修饰词、科目词之前允许前缀。
    m2 = re.search(_SUBJECT_RE + _SUBJ_MOD + r"*" + r"\s*$", tail_s)
    if m2:
        pre = tail_s[:m2.start(1)]
        if _SUBJ_PREFIX.search(pre) or not pre.strip():
            return m2.group(1), max(0, anchor - 40) + cut + m2.start(1)
    lm = None
    for lm in _SUBJ_LABEL.finditer(norm[:anchor]):
        pass
    if lm:
        seg = norm[lm.end():anchor]
        if not _CLAUSE_BREAK.search(seg) and not _SUBJ_BEFORE.findall(seg):
            return lm.group(1), lm.start(1)
    return None, anchor


def _is_soft(norm: str, anchor: int, value_end: int) -> bool:
    """这一处门槛是不是**软要求**（不是硬拦截）？"""
    if _SOFT_PATTERN.search(norm):
        return True
    after = norm[value_end:value_end + 40]
    brk = _CLAUSE_BREAK.search(after)
    if brk:
        after = after[:brk.start()]
    if _SOFT_AFTER.search(after):
        return True
    before = norm[max(0, anchor - 20):anchor]
    if re.search(r"(?:一般|通常|大多|建议)", before):
        # ★ 「原则上」是例外：宁波诺丁汉大学「英语单科成绩原则上不低于120分」
        #   「原则上」= 通常如此，仍属学校要求 → 按硬门槛处理，保留原文。
        return True
    return False


def _province_tier(norm: str, anchor: int) -> str:
    """这个门槛属于哪一档？'zj' | 'out' | 'other'。

    'zj'   = 对浙江考生生效
    'out'  = **不**对浙江考生生效（区内/单列类/双语类…）→ 必须丢弃
    'other' = 与省份/计划类型无关 → 通用

    ★ 浙江考生 = 区外考生 + 普通类计划。
      所以：
        「区内」→ 浙江不适用 → 'out'
        「区外」→ 浙江适用   → 'zj'
        「浙江省考生」→ 'zj'
        「普通类」→ 'zj'
        「单列类/双语类/民语言」→ 'out'
      方向容易搞反：「区内」和「单列类」看着像「本地」，但那个「本地」
      **不是浙江**，对浙江考生是**不适用**。
    """
    # 看门槛**所在分句**
    seg_start = 0
    for m in _CLAUSE_SPLIT.finditer(norm, 0, anchor):
        seg_start = m.end()
    seg = norm[seg_start:anchor]
    # ★ 括号内容要先摊平（2026-12-08）：档位词经常写在**门槛数字之后**的
    #   括号里 —— 「藏语文≥100分（仅区内）」的「区内」在 anchor 右边，
    #   只切到 anchor 永远看不到，于是「仅区内」被当成通用条款落库，
    #   让浙江考生被一条根本不适用于他们的门槛硬拦（误杀）。
    #   括号内的逗号不是分句边界，所以按「所在分句 + 紧随的括号」拼一段。
    tail = norm[anchor:anchor + 30]
    m2 = re.match(r"[^，,；;。！？!]{0,6}[（(]([^（()）]{1,20})[)）]", tail)
    if m2:
        seg = seg + m2.group(1)
    if _PROVINCE_LOCAL.search(seg):
        return "out"
    if _PROVINCE_OUT.search(seg):
        return "zj"
    if _PROVINCE_ZJ.search(seg):
        return "zj"
    if _PLAN_OUT.search(seg):
        return "out"
    if _PLAN_LOCAL.search(seg):
        return "zj"
    return "other"


def _resolve_scope(norm: str, anchor: int, value_end: int,
                   school_id: str | None) -> tuple[list[str], str | None]:
    """判定一个门槛的作用域。

    返回 (专业名列表, level)：
        level='program' → 专业级
        level='school'  → 校级
        level=None      → 判不出来，**不落任何硬约束**
    """
    _subj, subj_start = _subject_of(norm, anchor)

    # ★ ① 先认**群组词**（2026-12-08）：`报考中外合作办学专业的考生，外语≥100分`。
    #   `_filter_real` 只放行 core_program 里真实存在的专业名，
    #   「中外合作办学」不在其中（它不是一个专业，是一类），
    #   于是会掉到下面的「校级」分支 → 让全校被 100 分卡住（误杀）。
    #   群组词必须单独认，且认在专业名**之前** —— 它是更具体的限定。
    clause_start = 0
    for m in _CLAUSE_SPLIT.finditer(norm, 0, anchor):
        clause_start = m.end()
    gm = _group_word_before(norm, clause_start, anchor)
    if not gm and clause_start > 0:
        # ★ 群组词常写在前一分句：「报考中外合作办学专业的考生，外语≥100分」。
        #   门槛那一段（「外语文化成绩不低于」）里根本没有群组词。
        #   只有在后一分句**没再点别的专业**时才允许回溯 ——
        #   否则「报考英语专业…，中外合作办学专业外语≥90」会把两条绑混。
        back_start = 0
        for m in _CLAUSE_SPLIT.finditer(norm, 0, clause_start - 1):
            back_start = m.end()
        seg_cur = norm[clause_start:anchor]
        if not _MAJOR_MARK.search(seg_cur):
            gm = _group_word_before(norm, back_start, clause_start)
    if gm:
        return [gm], "program"

    # ★ 作用域只在**同一分句**内找。
    #   「英语、商务英语专业要求…，且英语专业要求英语单科成绩不低于95分，
    #    商务英语专业要求英语单科成绩总分不低于90分」
    #   第二个门槛必须绑到「商务英语专业」，不能绑到前面的「英语、商务英语」。
    limit = anchor

    groups = _major_groups_before(norm, limit)
    for names, g_start, g_end in groups:
        # 只接受**同一分句**内的专业组
        cont = False
        if g_start < clause_start:
            # ★ 例外：专业组在**前**一分句，门槛在后一分句。
            #   实测：浙江海洋大学「海洋科学（星颉实验班）专业宜英语语种考生报考，
            #   且外语单科成绩不低于110分」—— 若一律拒绝，这条门槛会落到校级
            #   → 该校所有专业被 110 分卡住（误杀）。
            #   判据见 `_is_continuation`（纯填充 / 语种自述 / 报考限定 / 三段式定语）。
            if not _is_continuation(norm, g_start, g_end, clause_start):
                continue
            cont = True
        between = norm[g_end:limit]
        if not cont:
            # 同一分句内：中间不能有句末标点、不能再出现第二个「专业」组
            if _CLAUSE_BREAK.search(between):
                continue
            if _MAJOR_MARK.search(between):
                continue
        ctx = norm[max(0, g_start - 10):g_end + 6]
        if _NOT_MAJOR_CTX.search(ctx):
            continue
        # ★ 专业名必须**真实存在**，否则不落库。
        #   这是反向判定（先找专业、找不到才校级）的**安全边界**：
        #   「报考XX专业的考生英语≥90分」里 XX 若解析成脏 token（`序号报考`、
        #   `学校各`、`科学与技术、软件工程、信息管理与信息系统4个中外合作办学`），
        #   按专业级落库 → BB47 直接拦（scope 必须存在于 core_program），
        #   按校级落库 → 误杀全校。两条都是错的 → 只能丢弃。
        real = _filter_real(names)
        if not real:
            return [], None
        return real, "program"

    # 找不到专业名 → **校级**
    #
    # ★ 这里与 charter_scope_gate 的方向**相反**，必须写清楚：
    #   「外语单科成绩需达到90分及以上」前面没有任何专业名 ——
    #   章程没说限制谁，**默认就是全校**。
    #   若照抄 gender/language 的「判不出就不落」，绝大多数单科门槛会被丢掉 → 漏报。
    #
    # ⚠️ 但若句子里**出现**「专业」却绑定不成功 → 判不出来，不落库。
    #   否则「报考XX专业的考生英语成绩不低于90分」里 XX 解析不出时会误落校级 → 误杀。
    if _MAJOR_MARK.search(norm[clause_start:limit]):
        return [], None
    return [], "school"


def _is_continuation(norm: str, g_start: int, g_end: int, clause_start: int) -> bool:
    """专业组在前一分句、门槛在后一分句时，判断后者是不是前者的**续写**。

    放行条件（全部满足）：
      ① 组尾到分句边界**只有一个**逗号；
      ② 间隔里只有「等N个」「要求」「的」这类填充词 ——
         **不能**有「报考/招收/录取/语种」这类评价性谓语。
      ③ 间隔不以分句连接词（且/并/同/另/其/该/除）开头。

    ★ 为什么必须放行：河北大学
      「…等6个专业，要求外语单科成绩不低于75分」
      —— 不放行就落到校级。

    ★ 为什么必须拒绝：浙江海洋大学
      「海洋科学（星颉实验班）专业宜英语语种考生报考，且外语单科成绩不低于110分」
      间隔是「宜英语语种考生报考，」—— 这是一个**独立的要求**（语种要求），
      后半句「外语不低于110」并没有绑定到海洋科学 —— 该校其它专业同样受约束。
      放行就变成专业级 → 漏报（其它专业被漏掉）。
    """
    if clause_start <= g_end:
        return False
    gap = norm[g_end:clause_start]
    if not gap:
        return False
    # ① ★ **三段式先判**：`gap` 里 ≥2 个逗号也可能成立。
    #    「X专业，是我校与…合作举办的中外合作办学项目，要求考生外语不低于90分」
    #    「英语专业，只招英语语种考生，须口试合格，且高考英语文化成绩应达到110分」
    #    中间各段都是**该专业的定语**（项目属性 / 语种 / 口试），不是另一项独立要求。
    #    ★ 必须放在「只有一个逗号」检查**之前** —— 否则永远走不到这里。
    if gap.count("，") + gap.count(",") >= 2:
        mid = gap[:gap.rindex("，")] if "，" in gap else gap[:gap.rindex(",")]
        # 中间段不能含**另一条门槛**（含数字分）
        if re.search(r"\d{2,3}\s*分", mid):
            return False
        # 中间段不能是**另一个**专业组。
        # ★ 必须先剥掉「专业（的考生）」这种**指代**用法 ——
        #   「…和林学(中加合作办学项目)专业的考生，其高考外语成绩要求…」
        #   这里的「专业」是回指前面的专业组，不是新的组。
        mid_clean = re.sub(r"专业(?:的)?(?:考生|学生|投档|录取)?", "", mid)
        if _MAJOR_MARK.search(mid_clean):
            return False
        # 每一段都必须与「该专业」相关
        segs = [x for x in re.split(r"[，,]", mid) if x.strip()]
        if segs and all(re.search(
                r"(?:项目|办学|合作|语种|口试|授课|培养|本专业|该专业|"
                r"学院|课程|教学|只招|仅招|合格|要求)", x) for x in segs):
            return True
        return False

    # ② 只有一个逗号
    if gap.count("，") + gap.count(",") != 1:
        return False
    # ★ 前半句是**该专业自己的语种要求**时，后半句的单科门槛由「且」「同时」「并」
    #   连过来 —— 属于同一专业。
    #   实测：中国计量大学「金融工程（中外合作办学）专业宜英语语种考生报考，
    #   要求外语单科成绩不低于105分」；浙江海洋大学「…专业宜英语语种考生报考，
    #   且外语单科成绩不低于110分」。
    #   这类句子若落到校级，会把同校其它专业一并卡住（误杀）。
    #
    # ⚠️ 必须**只认语种**，不能认「只招男生」这类性别限制 ——
    #   「机械工程专业只招男生，外语单科成绩不低于90分」里后半句是**全校**要求，
    #   认了性别就会把机械工程当成专业级 → 漏掉其它专业（漏报）。
    _LANG_SELF = re.compile(r"(?:语种|外语语种|英语语种|日语语种|俄语语种)")
    if re.search(r"[，,](?:且|同时|并|还|另|另外)?\s*$", gap) and _LANG_SELF.search(gap):
        # 但必须确认后半句是**同一句的续写**：分句边界之后不能再出现「专业」
        if _MAJOR_MARK.search(norm[clause_start:clause_start + 200].split("，")[0]):
            return False
        return True
    # ★ 「报考X专业的考生，英语文化成绩不低于110分」——
    #   前半句是**考生限定语**（报考X的考生），后半句才是要求。
    #   这类句式里逗号不是分句边界，而是主语与谓语的停顿。
    #   实测：华北理工大学「报考英语专业的考生，英语文化成绩不低于110分」；
    #   温州医科大学「报考临床医学（中外合作办学）专业的考生，要求外语不低于120分」。
    #   ★ 回溯窗口要够长：专业名本身可能带括号限定词（`临床医学(中外合作办学)` 13 字），
    #     「报考」在它前面 30 字内。
    _pre = norm[max(0, g_start - 60):clause_start + 1]
    if _APPLICANT.search(_pre) or _APPLICANT2.search(_pre):
        return True
    # ★ 「…专业的考生，其高考外语成绩要求不低于110分」——
    #   专业列表很长（4 项 × 8 字），`_APPLICANT` 的 24 字上限兜不住。
    #   只要「报考」出现在专业组起点之前、「的考生」紧贴分句边界即可。
    if gap.rstrip("，,").endswith("的考生") and re.search(
            r"(?:报考|填报|报读)", norm[max(0, g_start - 80):g_start]):
        return True
    # ★ 「X专业，是我校与…合作举办的中外合作办学项目，要求考生外语不低于90分」——
    #   **三段式**：专业名 → 项目属性说明 → 要求。
    #   `gap` 里有两个逗号，但中间那段是**该专业的定语**，不是另一项独立要求。
    #   实测：河北科技大学（环境科学/金属材料工程 中外合作办学）、
    #   保定学院（「英语专业，只招英语语种考生，须口试合格，且高考英语文化成绩应达到110分」）。
    if gap.count("，") + gap.count(",") >= 2:
        # ① 中间各段都不能含**另一条门槛**（含数字分）。
        mid = gap[:gap.rindex("，")] if "，" in gap else gap[:gap.rindex(",")]
        if re.search(r"\d{2,3}\s*分", mid):
            return False
        # ② 中间段不能是另一个专业组
        if _MAJOR_MARK.search(mid):
            return False
        # ③ 每一段都必须与「该专业」相关（本项目/语种/口试/授课/只招…）
        segs = [x for x in re.split(r"[，,]", mid) if x.strip()]
        if segs and all(re.search(
                r"(?:项目|办学|合作|语种|口试|授课|培养|本专业|该专业|"
                r"学院|课程|教学|只招|仅招|合格|要求)", x) for x in segs):
            return True
    # ② 间隔必须**纯填充**：不允许谓语/语种词
    if re.search(r"(?:报考|招收|招录|录取|语种|要求|条件|限|须|需|的考生|考生)", gap):
        return False
    if not re.fullmatch(r"(?:等)?(?:[一二三四五六七八九十百\d]+个)?(?:专业)?"
                        r"(?:均|都|应|须|须达到|需达到|的)*[，,]", gap):
        return False
    # ③ 分句边界之后不能以连接词开头（「且外语…」说明是新的一项要求）
    return True


def _group_word_before(norm: str, clause_start: int, limit: int) -> str | None:
    """本分句里、门槛之前，是否点了**群组词**（`中外合作办学`/`高本贯通`/`国际班`）。

    返回群组词本身（作为 scope），没有则 None。

    ★ 与 `_qual_list_ending_at` 里的群组词分支分工不同：
      那里处理的是「…、X（中外合作办学）专业」这类**列表末尾的括号限定**；
      这里处理的是「**报考中外合作办学专业的**考生，外语≥100分」——
      群组词本身就是被限定的对象，前面没有具体专业名。

    ★ 不能把群组词丢给 `_filter_real` 兜底：它只放行 core_program 里
      真实存在的**专业名**，群组词必然被过滤掉 → 掉到校级分支 → 误杀全校。
    """
    seg = norm[clause_start:limit]
    # 去掉「报考/填报/就读」等谓语与「专业的考生」等尾巴，只留名词部分
    seg = re.sub(r"(?:报考|填报|就读|选择|报读|招收|招录|录取)", "", seg)
    seg = re.sub(r"(?:专业|方向|类)?(?:的)?(?:考生|学生|投档|录取)?[、，,]?$", "", seg)
    seg = seg.strip("的、，, ")
    if not seg:
        return None
    # 取最后一个限定词（最靠近门槛的那个才是作用域）
    last = re.split(r"[、，,]", seg)[-1].strip()
    if last and _GROUP_QUAL.match(last):
        return last
    return None


def _filter_real(names: list[str]) -> list[str]:
    """只留下**真实存在**的专业名（含群组词、学科门类词）。

    三类放行：
      ① 完整名（含括号限定词）出现在 core_program 的 base_name / enroll_name 里；
      ② 群组词（`中外合作办学`、`高本贯通`）—— 由 `v_program_scoped_gate` 按
         限定词 LIKE 匹配，**不是**按专业名全等；
      ③ 学科门类词（`艺术`、`体育`、`美术`…）—— 按 base_name 前缀匹配。

    ★ 逐项过滤，**不是**全或无：
      「新农科求真实验班、新工科求真实验班、新文科求真实验班和林学(中加合作办学项目)」
      前三项是真实专业名，第四项不是（`林学(中加合作办学项目)` 库里没有这个完整名）。
      全或无会把整条门槛丢掉 → 漏报前三项。
      逐项过滤则保留前三项、丢掉第四项 —— 少拦一个比误拦全部好。
    """
    st, _, _ = _qual_vocab()
    out: list[str] = []
    for n in names:
        n = n.strip()
        if not n:
            continue
        if n in st:
            out.append(n)
        elif _GROUP_QUAL.match(n):
            out.append(n)
        elif _CLASS_PREFIX.match(n):
            out.append(n)
    return out


def extract_subject_clauses(text: str, school_id: str | None = None) -> list[dict]:
    """从章程正文里抽出**带作用域**的单科门槛。

    返回 [{category, operator, value, unit, subject, scopes, level,
            raw_text, confidence}]：
        level='program' → 专业级，落 `charter_scoped_clause`
        level='school'  → 校级，落 `charter_clause`(scope='all')
    """
    out: list[dict] = []
    seen: set[tuple] = set()
    from charter_extract import SENT_SPLIT_RE  # 延迟导入，避免循环依赖

    for sent in SENT_SPLIT_RE.split(text):
        sent = sent.strip()
        if not sent:
            continue
        norm = _norm_parens(re.sub(r"\s+", "", sent))
        cursor = 0

        # ★ 按**分句**切分后逐段判定，但把**整句**一起传下去。
        #   「…且英语专业要求英语单科成绩总分不低于95分，商务英语专业要求…不低于90分」
        #   两个门槛必须**各自**在自己的分句里找专业组；
        #   而「海洋科学（星颉实验班）专业宜英语语种考生报考，且外语单科成绩不低于110分」
        #   专业组在**前**一分句 —— 必须能跨逗号看到它（见 `_is_continuation`）。
        #   所以：clause 只用来定位门槛，作用域在 `norm`（整句）上判，
        #   由 `_resolve_scope` 内部的 `clause_start` / `_is_continuation` 把边界关死。
        for clause in _CLAUSE_SPLIT.split(norm):
            clause = clause.strip()
            # 分句在整句中的起始偏移 —— 用来把 clause 内的 anchor 映射回 norm
            cpos = norm.find(clause, cursor)
            if cpos < 0:
                continue
            cursor = cpos + len(clause)
            # 分句内可能还有多个门槛（「英语不低于115分且数学不低于110分」）
            for cm in _CMP.finditer(clause):
                value = int(cm.group(1))
                anchor = cpos + cm.start()
                value_end = cpos + cm.end()

                # ① 分数越界 → 不落库
                #    浙江单科满分 150（不是 750）。
                #    「大学英语四级必须达到425分」是**转段**要求，不是高考单科门槛。
                if value < 1 or value > 150:
                    continue
                # ② 口试**本身**的门槛不是高考单科
                #    （「口试成绩不低于80分（满分100分）」）。
                #    ★ 只排除「口试成绩/口试分」紧贴比较词的 ——
                #    「须口试合格，且高考英语文化成绩应达到110分」里
                #    「口试」只是并列条件，不能因此丢掉英语门槛（保定学院）。
                if re.search(r"口试(?:成绩|分数|得分)?(?:须|需|应|要求|不低于|达到)*\s*$",
                             norm[max(0, anchor - 12):anchor]):
                    continue
                # ③ 软化措辞 → 不是硬门槛
                if _is_soft(norm, anchor, value_end):
                    continue

                subject, _subj_start = _subject_of(norm, anchor)
                if not subject:
                    continue

                scopes, level = _resolve_scope(norm, anchor, value_end, school_id)
                if level is None:
                    continue
                # ④ 分档不适用的（区内 / 单列类 / 双语类…）→ 丢弃
                #    ★ 必须在落库前判：这些档位的分数对浙江考生是**错的**，
                #      收进来就会把门槛抬错或压错。
                tier = _province_tier(norm, anchor)
                if tier == "out":
                    continue

                key = (subject, value, level, tuple(scopes))
                if key in seen:
                    continue
                seen.add(key)
                out.append({
                    "category": "single_subject",
                    "operator": ">=",
                    "value": str(value),
                    "unit": "分",
                    "subject": subject,
                    "scopes": scopes,
                    "level": level,
                    "raw_text": sent[:300],
                    "confidence": 0.9 if level == "program" else 0.8,
                    "province_tier": _province_tier(norm, anchor),
                })
    return out


def normalize_subject(subject: str | None) -> str | None:
    """把科目名归一成闸门侧可比的 key。

    ★ 「英语」和「外语」必须**互认**：
      章程写「英语单科成绩不低于95分」，考生报的是「外语」科目分；
      章程写「外语单科成绩不低于100分」，考生报的是英语分。
      浙江考生只报一科外语（含日/俄/法等语种），不分「英语/外语」两科。
    """
    if not subject:
        return None
    s = subject.strip()
    if s in ("英语", "外语"):
        return "外语"
    return s


def subject_scores_of(profile_physical: dict | None) -> dict[str, float]:
    """从考生画像里取出单科成绩（键已归一成 `normalize_subject` 的口径）。"""
    if not profile_physical:
        return {}
    raw = profile_physical.get("subject_scores") or {}
    out: dict[str, float] = {}
    for k, v in raw.items():
        try:
            out[normalize_subject(k) or k] = float(v)
        except (TypeError, ValueError):
            continue
    return out


if __name__ == "__main__":
    from charter_extract import html_to_text, SENT_SPLIT_RE

    con = sqlite3.connect(DB)
    rows = con.execute(
        "SELECT charter_id, school_id, school_name, year, local_path FROM school_charter "
        "WHERE local_path IS NOT NULL ORDER BY charter_id").fetchall()
    con.close()
    n_sent = 0
    hits = 0
    prog = 0
    sch = 0
    for cid, sid, name, yr, lp in rows:
        p = ROOT / lp
        if not p.exists():
            continue
        text = html_to_text(p.read_text(encoding="utf-8", errors="ignore"))
        for s in SENT_SPLIT_RE.split(text):
            s = s.strip()
            if not s:
                continue
            n_sent += 1
            gs = extract_subject_clauses(s, sid)
            if not gs:
                continue
            hits += 1
            print(f"[{cid}] {name} {yr}")
            for g in gs:
                if g["level"] == "program":
                    prog += 1
                else:
                    sch += 1
                sc = g["scopes"] if len(g["scopes"]) <= 8 else g["scopes"][:8] + ["…"]
                print(f"    {g['subject']}>={g['value']} level={g['level']} "
                      f"tier={g['province_tier']} scopes={sc}")
            print(f"    >> {s[:180]}")
    print(f"\n扫描 {n_sent} 句，命中 {hits} 句（专业级 {prog} / 校级 {sch}）")
