"""G-11c 修复：性别 / 语种条款的**作用域**判定（2026-12-08）。

为什么必须单独一套
------------------
章程里的性别、语种限制**几乎全是专业级的**：

    「英语专业限英语语种考生报考」
    「助产专业限招女生」
    「只招男生专业：铁道机车运用与维护、城市轨道车辆应用技术…」

旧实现只有两条路，**两条都是错的**：

  ① `v_charter_gate` 用 `MAX(CASE …) END` 把条款提升成**校级**限制。
     实测 20 校 275 个 2026 一段招生单元被误拦（其中 185 个单元所在学校
     连 `language_free` 都没有，等于「全校只招英语考生」）。
     新疆农业大学 36 个单元、成都理工大学 21 个、济宁医学院 21 个 ……
     实际这些学校只锁了「英语 / 商务英语 / 翻译」等 1~3 个专业。

  ② 抽取规则 `gender/restrict` 的 `value_group` 写成了 **0**，
     而 `m.group(val_g) if val_g else None` 把捕获组 0 当成假值 →
     **整条规则静默丢弃**。实测 8 条性别限制（全部专业级）一条都没进过库，
     `v_charter_gate.gender_limit` 全表为 NULL ——
     性别闸门**从来没有生效过**。

正确做法：先判定**作用域**，再决定条款落在哪张表：

    作用域 = 具体专业 → `charter_scoped_clause` → `v_program_scoped_gate` 按专业匹配
    作用域 = 全校/各专业 → `charter_clause(scope='all')` → `v_charter_gate`（校级闸门）
    作用域 = 判不出来 → **不落任何硬约束**（宁可漏报，绝不误杀）

第三档是关键：判不出作用域就当成全校限制，是最危险的失效姿势 ——
「学校提前录取专业招生计划中女生计划占比不超过15%」这类句子一旦被提升成
校级 `gender_limit='女'`，该校**所有**女生的所有专业都会被拦掉。

精度优先的五道闸门
------------------
1. **真实专业名校验**：抽出的每个专业名必须在 `core_program.base_name`
   里真实存在过（与 `etl/school_physical_rule.py` 同一口径）。
   「飞行技术」「煤矿智能开采技术」在库里没有 → 判不出作用域 → 不落约束。
2. **教学语种 ≠ 报考语种**：「公共外语教学语种限英语」「入学后外语教学语种为英语」
   说的是**入学后教什么**，不是**报考要什么**。这类句子一律不落硬约束。
   判据是**主语**（`_teaching_subject`）：主语是「公共外语/教学外语/所学外语/
   外语学习/现行所修公共课」→ 教学语种；主语是「外语/高考外语/应试外语」→
   报考语种。
3. **软化词**：「用人单位一般只招女生」「建议身高不低于…」这类**不是硬限制**。
   注意「只招男生，女生慎报」里后半句是对**另一性别**的建议，不能把前半句一起软化。
4. **语种词不是专业名**：「非英语语种考生」里的「英语」是语种，不是专业。
5. **括号内容不算专业名**：「翻译（外交外事高级翻译）专业」里的括注是修饰语。

作用域判定的六条硬规则（实测踩过的坑）
--------------------------------------
R1 **列表吞并必须先收集再回填**：
   反向遍历时 `insert(0, …)` 会改变列表长度 → 配对错位 →
   **每组列表都丢掉第一个元素**（「英语、乌尔都语和印地语」→ 少了「英语」）。
R2 **「X专业」要从右往左找，且跳过被排除的那个**：
   「外语类专业除日语专业外其他专业只招收…」最右的「专业」属于「其他专业」
   ——那是**排除**表述。只取最右一个 → 整句被判成校级。
R3 **排除词窗口必须小（≤6 字）**：
   窗口太宽会把远处「其他专业」误判成对眼前「外语类专业」的排除。
R4 **类名必须锚定在真实专业名上**：
   「第十八条学校英语类专业」贪婪匹配得到「第十八条学校英语」→ 查表查不到
   → 整句作用域判不出来。必须逐字回退取最长真实后缀。
R5 **限制动词优先取「限制性」的那个**：
   「…只招收外语语种为英语的考生」里最后一个动词是「为」，取它会把
   整个排除子句圈进 left → 作用域误判成校级。
   裸「限」也不行 —— 它会命中「没有**限**制」。
R6 **语种列表分隔符只能是顿号 / 「或」，不能是逗号**：
   逗号在中文章程里是**分句**符，
   「英语专业要求外语语种为英语，英语单科成绩不低于105分」
   用逗号做分隔符会抽出 `英语，英语` 这种垃圾值。

用法：
    from charter_scope_gate import extract_scope_gates
    for g in extract_scope_gates(sent):
        ...   # g['level'] = 'program' | 'school'
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

# --------------------------------------------------------------------------
# 专业名词表（真实存在过的专业名）
# --------------------------------------------------------------------------
_BASE: set[str] | None = None
_ENROLL2BASE: dict[str, str] = {}
_ANY_RE: re.Pattern | None = None

_QUOTE_CHARS = "「」『』“”\"'‘’《》〈〉"
# 括号内容掩码字符（保留长度，便于位置对齐）
_MASK = "▪"

# 列表分隔符。「和/及/与」**不算**分隔符 ——
# 「铁道机车运用与维护」里就有「与」，按分隔符切就永远匹配不上。
_SEP = r"[、，,；;]"
# 连接词：两侧都是专业名时才算连接
_CONN = r"(?:以及|和|及|与)"


def major_vocab() -> tuple[set[str], dict[str, str], re.Pattern]:
    """返回 (base_name 集合, enroll_name→base_name 映射, 任意位置专业名正则)。

    备选表按**长度降序**排列 —— 否则「商务英语」里的「英语」会先命中，
    把一条针对「商务英语」的限制错记到「英语」上。
    """
    global _BASE, _ENROLL2BASE, _ANY_RE
    if _BASE is None:
        con = sqlite3.connect(DB)
        _BASE = {r[0] for r in con.execute(
            "SELECT DISTINCT base_name FROM core_program WHERE base_name IS NOT NULL")}
        for en, bn in con.execute(
                "SELECT DISTINCT enroll_name, base_name FROM core_program "
                "WHERE enroll_name IS NOT NULL AND base_name IS NOT NULL"):
            _ENROLL2BASE[en] = bn
        con.close()
        alt = "|".join(re.escape(n) for n in sorted(_BASE, key=len, reverse=True))
        _ANY_RE = re.compile(r"(?:" + alt + r")")
    return _BASE, _ENROLL2BASE, _ANY_RE


def _mask_parens(text: str) -> str:
    """把**修饰性**括号的内容替换成掩码字符（保留长度）。

    括注通常是修饰语（「外交外事高级翻译」），不是专业名。

    ★ 但有两种括号**不能**掩：
      ① 内容里带「专业」——「（含英语、商务英语专业）」本身就是专业列表；
      ② 内容整体就是一个专业名列表——「（英语和翻译）」。
    掩掉它们会直接丢掉作用域。
    """
    out = list(text)
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in "（(":
            close = "）" if ch == "（" else ")"
            j = text.find(close, i + 1)
            if j < 0:
                break
            inner = text[i + 1:j]
            if not _inner_is_list(inner):
                for k in range(i + 1, j):
                    out[k] = _MASK
            i = j + 1
            continue
        i += 1
    return "".join(out)


def _inner_is_list(inner: str) -> bool:
    """括号内容本身是不是一个专业名列表？"""
    if not inner:
        return False
    if "专业" in inner:
        return True
    _, _, rx = major_vocab()
    plain = re.sub(r"[、，,；;]|以及|和|及|与", "", inner)
    if not plain:
        return False
    covered = sum(len(m.group(0)) for m in rx.finditer(inner))
    return covered >= len(plain) - 1


def _clean_token(tok: str) -> str:
    """把一个候选 token 清理成可比对的专业名。"""
    t = (tok or "").strip()
    t = t.strip(_QUOTE_CHARS + " 　\t")
    t = re.sub(r"[（(][^（()）]*[)）]", "", t)
    t = re.sub(r"^(?:我校|学校|报考|招收|招录|其中|除|另|包括|含|等|的)+", "", t)
    t = re.sub(r"^(?:上述|下述|前述|这些|该|该等|两个|三个|四个|五个|六个|"
               r"七个|八个|九个|十个|\d+)+", "", t)
    t = t.strip(_QUOTE_CHARS + " 　\t")
    t = re.sub(r"(?:等)?(?:专业方向|专业|方向|系)$", "", t)
    t = t.strip(_QUOTE_CHARS + " 　\t")
    return t


def _match_major(tok: str) -> str | None:
    """token 是否是真实专业名？是则返回规范名（base_name），否则 None。"""
    base, e2b, _ = major_vocab()
    t = _clean_token(tok)
    if not t:
        return None
    if t in base:
        return t
    if t in e2b:
        return e2b[t]
    parts = [p for p in re.split(_CONN, t) if p]
    if len(parts) > 1:
        hits = []
        for p in parts:
            h = _match_major(p)
            if not h:
                return None
            hits.append(h)
        return hits[0] if len(hits) == 1 else None
    return None


def _last_major(text: str) -> str | None:
    """取 text **最靠后**的专业名（长度优先）。

    ★ 必须取最后一个而不是第一个：
      「英语、乌尔都语和印地语专业只招收英语语种考生」——
      第一个命中是「英语」，最后一个是「印地语」。
      作用域是**整组**，取单个就必然漏。
    """
    _, _, rx = major_vocab()
    last = None
    for m in rx.finditer(text):
        last = m.group(0)
    return last


# 两个专业名之间允许出现的填充物：分隔符 / 连接词 / 「专业」/ 掩码 / 括号
#
# ★ 这是**列表合并**的间隙，比「限制语前的间隙」严格得多。
#   合并间隙只允许列表成分；若放宽，会把跨分句的专业名并成一组
#   （「英语类专业…：俄语专业…」会并成 ['英语','俄语']）。
_GAP_OK = re.compile(r"^(?:[" + _MASK + r"、，,；;（）()「」]|专业|以及|和|及|与|含|包括|等)*$")
# 「X专业」与限制语之间允许的连接文本上限（防止跨句误配）
_MAX_GAP = 12
# 类级作用域的 gap 上限 —— 比普通稍宽，因为常夹着排除子句
# 「外语类专业除日语专业外其他专业只招收…」
_MAX_GAP_EXCL = 24
# 限制语前的间隙里**不允许**出现的标点 —— 出现即说明跨了分句
_GAP_BAD = re.compile(r"[，。；：？！,.;:!?]")


def _list_ending_at(text: str, end: int) -> list[str]:
    """抽取**以位置 end 结尾**的连续专业名列表。

    做法：在掩码文本上找出所有专业名，然后从**最后一个**往回走，
    只要相邻两个名字之间只有分隔符/连接词/「专业」/掩码/括号，就把它们并入列表。

      ① `英语、商务英语专业`       —— 顿号列表
      ② `英语专业、商务英语专业`   —— 每项各带「专业」
      ③ `翻译（外交外事高级翻译）专业` —— 括注被掩码
      ④ `英语和翻译专业`           —— 连接词

    ★ 反向吞并必须**先收集再回填**：
      旧实现一边反向遍历一边 `keep.insert(0, prev)` ——
      插入会改变列表长度，`zip(reversed(hits[:-1]), reversed(keep))`
      的配对随即错位，导致**每组列表都丢掉第一个元素**。
      实测「英语、乌尔都语和印地语专业」只得到 ['乌尔都语','印地语']，
      「英语、翻译专业」只得到 ['翻译']。
    """
    _, _, rx = major_vocab()
    masked = _mask_parens(text[:end])
    hits = [(m.start(), m.end(), m.group(0)) for m in rx.finditer(masked)]
    if not hits:
        return []
    # 反向吞并：先收集索引，再统一回填
    keep_idx = [len(hits) - 1]
    for i in range(len(hits) - 2, -1, -1):
        gap = masked[hits[i][1]:hits[keep_idx[-1]][0]]
        if _GAP_OK.match(gap):
            keep_idx.append(i)
        else:
            break
    names = []
    for i in reversed(keep_idx):
        name = hits[i][2]
        if name not in names:
            names.append(name)
    return names


# 标记与「X专业」之间允许的填充词
_FILLER = re.compile(r"^(?:方向)?(?:要求|条件|规定|标准|限|须|需|的|等)?[：:，,、\s]*$")
# 全校级表述
_GLOBAL_WORD = re.compile(
    r"所有(?:招生)?专业|各(?:招生)?专业|全部(?:招生)?专业|全校|"
    r"所有(?:本|高职|专科)?专业|各专业")
# 排除型表述（「除…外」「其它专业」「其余各专业」）
#
# ★ 「其余各专业」必须能命中：
#   「学校本科播音与主持艺术专业男女兼招…，其余各专业只招收女生」
#   旧正则只有 `其余专业`，匹配不到「其余各专业」→
#   作用域被错判成「播音与主持艺术」，而它恰恰是**唯一不限制**的那个。
#   这会让「男女兼招」的专业被误标成「只招女生」。
_EXCLUSION = re.compile(
    r"除[^。；]{0,80}?(?:外|以外|之外)|其[它他余](?:各)?专业|其余(?:各)?专业|其他(?:各)?专业")

# 「其余各专业」= 除前面那些之外**全部**专业 → 校级
#
# ★ 必须**先于**「X专业」组判：
#   「学校本科播音与主持艺术专业男女兼招…，其余各专业只招收女生」
#   若先按最近的「专业」组判，作用域会落到「播音与主持艺术」——
#   那是句中明确「男女兼招」的专业，方向完全反了。
_REST_ALL = re.compile(r"其余(?:各|所有)?专业|其他(?:各|所有)?专业|其它(?:各|所有)?专业")

# 紧贴在「专业」组**之前**的排除前缀（≤6 字窗口）
#
# ★ 窗口必须**小**：
#   「外语类专业除日语专业外其他专业只招收…」
#   对「外语类专业」而言，后面出现的「其他专业」离它有 10 个字 ——
#   不该把它算成「外语类专业被排除」。
#   只看紧邻的 6 字：「外其他」「日语专业」这类才会命中。
_EXCL_PREFIX = re.compile(r"(?:除[^。；]{0,6}?外|其[它他余]|其他|其它)")

# 限制动词（用于把作用域锚点从「标记起点」前移到真正的限制词）
_VERB = re.compile(r"只招收|仅招收|只招|仅招|只限|仅限|限定|限|要求为|为|是")
# ★ **限制性**动词 —— 作用域锚点必须优先取这些，不能取最后一个任意动词。
#   「…其他专业只招收外语语种为英语的考生」
#   最后一个动词是「为」，取它会把排除子句整段圈进 left → 作用域误判成校级。
#
# ★★ 不能用裸「限」：它会命中「没有**限**制」「不限」这类**否定**表述。
#   「学院所有专业（类）招生对男女比例没有限制，英语专业要求考生的外语语种为英语」
#   裸「限」匹配到「限制」→ 锚点落在「没有限制」上 → 作用域抓不到「英语专业」。
#   必须用「限 + 语种/考生」这种**带宾语**的形式。
_VERB_HARD = re.compile(r"只招收|仅招收|只招|仅招|只限|仅限|限定|限于|要求为|"
                         r"限(?=[^。；]{0,6}(?:语种|考生|报考))|"
                         r"要求(?=[^。；]{0,10}(?:语种|考生|外语))")
# 「X类各专业」——**类级**全局，不是校级
#
# ★ 「X」必须**紧邻**「类」，且要**回退到已知类名**才能用。
#   旧实现用 `([\u4e00-\u9fa5A-Za-z]{2,10})类` 贪婪匹配，会把
#   「第十八条学校英语类专业」整段吃成类名 → 解析出「第十八条学校英语」，
#   查表查不到 → 整句作用域判不出来（实测漏掉天外、大同等多校）。
#   改用「紧邻「类」前的 2~8 字」，再**逐字回退**去命中已知专业大类名。
_CLASS_SUFFIX = re.compile(r"([\u4e00-\u9fa5A-Za-z]{2,8})类(?:的)?(?:各)?(?:招生)?专业")

_CLASS_MEMBERS: dict[str, list[str]] | None = None
_CLASS_NAMES: set[str] | None = None

# 「外语类」这类**泛称**在 core_major 里没有对应行，必须靠语义判定。
# 「外语类各专业只招收英语考生」只约束外语类专业，不是全校。
_LANG_CLASS_WORD = re.compile(r"外语类|外语(?:类)?专业|外语(?:相关)?专业|"
                              r"英语类|小语种|非通用语种|语种类")
# 片段**尾部**的语种类词（用于「第二十条学校外语」这种带前缀噪声的场合）
_LANG_CLASS_TAIL = re.compile(r"(?:外语|英语|小语种|非通用语种|语种类)$")
# 外语类专业名判定
_LANG_MAJOR_RE = re.compile(
    r"英语|外语|翻译|语言|"
    r"^(?:日语|俄语|德语|法语|韩语|西班牙语|阿拉伯语|乌克兰语|乌尔都语|"
    r"印地语|老挝语|波斯语|波兰语|葡萄牙语|泰语|朝鲜语|蒙古语|孟加拉语|"
    r"尼泊尔语|匈牙利语|希腊语|希伯来语|意大利语|菲律宾语|马来语|缅甸语|"
    r"芬兰语|越南语|罗马尼亚语|梵语|斯瓦希里语|豪萨语|阿尔巴尼亚语|"
    r"波斯尼亚语|塞尔维亚语|摩尔多瓦语|塔吉克语|土库曼语|哈萨克语|"
    r"乌兹别克语|吉尔吉斯语|阿塞拜疆语|亚美尼亚语|格鲁吉亚语|冰岛语|"
    r"丹麦语|瑞典语|挪威语|芬兰语|荷兰语|爱尔兰语|威尔士语|马耳他语|"
    r"爱沙尼亚语|拉脱维亚语|立陶宛语|斯洛伐克语|斯洛文尼亚语|"
    r"克罗地亚语|保加利亚语|希腊文|拉丁语|古希腊语|希伯来文)")


def _is_lang_major(bn: str) -> bool:
    """base_name 是不是外语类专业？"""
    if not bn:
        return False
    if "汉语言" in bn or "中国语言" in bn or "语言学" in bn:
        return False          # 中国语言文学类不是外语类
    return bool(_LANG_MAJOR_RE.search(bn))


def _class_members() -> dict[str, list[str]]:
    """专业大类 → 其下所有 base_name。

    「外语类各专业只招收英语考生」里的「外语类」**不是**校级限制，
    它只约束外语类下的专业。若按校级处理，该校所有专业都会被锁死英语 ——
    这正是本模块要消灭的误伤。

    ★ 「类」本身也是**一个 base_name**（core_major 里有 109 个「…类」行，
      如「外国语言文学类」）。所以类名本身要**单独**并入成员集合，
      否则「外国语言文学类只招收英语语种考生」会匹配不到自己。
    """
    global _CLASS_MEMBERS, _CLASS_NAMES
    if _CLASS_MEMBERS is None:
        con = sqlite3.connect(DB)
        out: dict[str, list[str]] = {}
        for name, in con.execute("SELECT name FROM core_major WHERE name IS NOT NULL"):
            rows = con.execute(
                "SELECT DISTINCT base_name FROM core_program "
                "WHERE major_id = (SELECT major_id FROM core_major WHERE name = ?)",
                (name,)).fetchall()
            names = [r[0] for r in rows]
            # 类名本身也是可招生的专业
            if name in _BASE_CACHE():
                names.append(name)
            if names:
                seen: set[str] = set()
                out[name] = [x for x in names if not (x in seen or seen.add(x))]
        con.close()
        _CLASS_MEMBERS = out
        _CLASS_NAMES = set(out)
    return _CLASS_MEMBERS


def _BASE_CACHE() -> set[str]:
    base, _e2b, _rx = major_vocab()
    return base


def _resolve_class_name(raw: str) -> str | None:
    """把「…类」前缀回退成**已知专业大类名**。

    「第十八条学校英语类专业」→ 贪婪匹配得到「第十八条学校英语」，
    逐字回退后得到「英语」；但库里没有「英语类」，
    再退就是「英」「语」——都不是已知类名 → 返回 None。

    ★ 回退时**必须优先取最长命中**（先试 8 字，再 7 字…），
      否则「外国语言文学类」会被截成「外国语言文学」。
    """
    global _CLASS_NAMES
    if _CLASS_NAMES is None:
        _class_members()
    assert _CLASS_NAMES is not None
    raw = (raw or "").strip()
    if not raw:
        return None
    if raw in _CLASS_NAMES:
        return raw
    for n in range(len(raw) - 1, 0, -1):
        cand = raw[-n:]
        if cand in _CLASS_NAMES:
            return cand
    return None


def _class_from_text(win: str) -> str | None:
    """从窗口文本里解析出**类名**（用于 ④ 类级全局）。

    与 `_class_before` 的区别：这里的类名后面**没有**「专业」二字，
    形如「外语类各专业」「语言类专业」。
    同样必须锚定在真实专业名上。
    """
    m = _CLASS_SUFFIX.search(win)
    if not m:
        return None
    stem = _resolve_class_stem(m.group(1))
    if stem:
        return stem
    return _resolve_class_name(m.group(1))


def _school_lang_majors(school_id: str | None) -> list[str]:
    """该校**自己的**外语类专业名。

    「外语类各专业只招收英语考生」里的「外语类」不是校级限制，
    它只约束该校的外语类专业。用全库名单会把全国所有英语专业都算进来。
    """
    if not school_id:
        return []
    con = sqlite3.connect(DB)
    rows = con.execute(
        "SELECT DISTINCT base_name FROM core_program "
        "WHERE school_id = ? AND base_name IS NOT NULL", (school_id,)).fetchall()
    con.close()
    return [r[0] for r in rows if _is_lang_major(r[0])]


# 「报考X专业的考生」——**强绑定**的作用域线索（2026-12-08）
#
# 「报考英语专业的考生，英语单科成绩不低于95分（仅限英语语种考生报考）」
# 「报考我校英语、商务英语专业的考生，限其参加全国统考的外语语种为英语」
#
# ★ 必须四要素齐全：「报考」+「专业」+「的」+「考生」。
#   少了「考生」就变成「报考英语专业的考生必须……」
#   这类**主语从句**（描述对象，不是限制本身），不能当作用域线索。
#
# ★ 用**非捕获**分组，最后一个分组是「专业」列表的结束位置。
_APPLICANT_BIND_RE = re.compile(
    r"报考(?:我校|该校)?[^，。；：]{0,20}?专业(?:的)?考生")


def _resolve_scope(norm: str, ms: int, me: int,
                   school_id: str | None = None) -> tuple[list[str], str | None]:
    """判定限制语的作用域。

    返回 (专业名列表, level)：
        level='program' → 专业级
        level='school'  → 校级
        level=None      → **判不出来**，调用方必须放弃这条约束
    """
    names, level = _resolve_scope_raw(norm, ms, me, school_id)
    if level != "program" or not names:
        return names, level
    return _apply_qual_guard(names, norm, ms, me, school_id)


# ---------------------------------------------------------------- 括号限定词守卫
#
# ★ 2026-12-09（Task #90 附带修复）：为什么必须单独一道守卫
#
#   `_list_ending_at` 是在**括号被掩码**的文本上找专业名的，所以
#   「汽车检测与维修技术专业（定向培养军士生）只招男生」抽出来的是
#   **裸名**「汽车检测与维修技术」—— 括号里的「定向培养军士生」被丢掉了。
#
#   而 `v_program_scoped_gate` 的匹配规则里有「base_name 去括号主干 = scope」
#   这一条，于是裸名会命中**所有**派生单元。实测失效：
#     西藏职业技术学院 2025 章程「汽车检测与维修技术专业（定向培养军士生）
#     只招男生」→ scope 落成「汽车检测与维修技术」→ 2026 一段该专业的
#     **普通类**单元（program_type='普通'）被锁成「只招男生」→ 女生被误杀。
#     军士生是**提前批**，根本不在普通类池里。
#
#   修法：括号里的限定词若是**特殊类型标记**（中外合作办学/高本贯通/
#   定向培养军士/预科班…），它就是「另一种招生单元」，不能退回裸名。
#       · `X(Q)` 在库 → 绑到 `X(Q)`（精确）
#       · `X(Q)` 不在库 → **丢弃**（判不出来 → 不落硬约束）
#   描述性限定词（含师范/器乐/本科/某某方向）**不触发**本守卫 ——
#   它们不是另一种单元，裸名就是正确作用域。
#
# 影响面实测：全库 846 条性别/语种专业级条款里只有 **1 条**命中
# （即上面那条例），所以这是精确打击，不是口径大改。
_SPECIAL_QUAL = re.compile(
    r"^(?:中外合作办学|中外合作|高本贯通|专本贯通|中高职贯通|国际班|"
    r"学术互认|双语班|少数民族班|民族班|预科班|"
    r"定向培养军士生|定向培养军士|军士生|军士|"
    r"公费师范|优师专项|国家专项|地方专项|高校专项|农村专项|"
    r"中外高水平大学学生交流计划)$")

_PROGRAM_NAME_CACHE: dict[tuple[str, str], bool] = {}


def _program_name_exists(school_id: str, name: str) -> bool:
    """该校是否真有这个招生单元（base_name 或 enroll_name 全等）。"""
    key = (school_id, name)
    if key not in _PROGRAM_NAME_CACHE:
        con = sqlite3.connect(DB)
        n = con.execute(
            "SELECT COUNT(*) FROM core_program WHERE school_id=? "
            "AND (base_name=? OR enroll_name=?)", (school_id, name, name)).fetchone()[0]
        con.close()
        _PROGRAM_NAME_CACHE[key] = n > 0
    return _PROGRAM_NAME_CACHE[key]


def _apply_qual_guard(names: list[str], norm: str, ms: int, me: int,
                      school_id: str | None) -> tuple[list[str], str | None]:
    """「X专业（Q）」里 Q 是特殊类型标记时，不能退回裸名 X。

    ★ Q 的位置有两种，**都要看**：
      · 在 `left` 末尾：`X专业（Q）` + 限制语 —— 最常见
      · 在 `norm[ms:me]` 开头：`_verb_span` 会把动词短语向前扩到括号之前，
        于是 `ms` 落在「（」上，`left` 只到「专业」为止，
        括号整个落在 `ms` 与标记起点之间。实测西藏职院那条就是这样：
        `ms=41` 指向「（定向培养军士生）」的「（」，`left` 结尾是「专业」。
        只看 `left` 末尾会**漏判**，守卫等于没写。
    """
    if not school_id:
        return names, "program"
    qual = None
    m2 = re.match(r"[（(]([^（()）]{2,24})[)）]", norm[ms:me])
    if m2:
        qual = m2.group(1).strip()
    else:
        m3 = re.search(r"[（(]([^（()）]{2,24})[)）]\s*$", norm[:ms])
        if m3:
            qual = m3.group(1).strip()
    if not qual or not _SPECIAL_QUAL.match(qual):
        return names, "program"          # 描述性限定词，裸名即正确作用域
    kept: list[str] = []
    for n in names:
        qn = f"{n}({qual})"
        if _program_name_exists(school_id, qn):
            kept.append(qn)
        # `X(Q)` 不在库 → 这个限定词指的是**池外**的另一种单元（多为提前批）
        # → 丢弃，绝不退回裸名（退回就是误杀普通类单元）
    return (kept, "program") if kept else ([], None)


def _resolve_scope_raw(norm: str, ms: int, me: int,
                       school_id: str | None = None) -> tuple[list[str], str | None]:
    """作用域判定的原始实现（不做括号限定词守卫）。

    拆成两层是为了让守卫只作用在**最终结果**上：
    原始实现里有 8 个 `return …, "program"` 出口，逐个加守卫必然漏掉一个。
    """
    left = norm[:ms]

    # ⓿ 「**报考X专业的考生**」的强绑定（2026-12-08 新增）。
    #
    #   「报考英语专业的考生，英语单科成绩不低于95分（仅限英语语种考生报考）」
    #   「报考我校英语、商务英语专业的考生，限其参加全国统考的外语语种为英语」
    #
    #   这个句式把「考生」和「专业」用「的」直接连起来 ——
    #   作用域是**绑定**的，不是「就近推断」的。
    #   它必须排在 ② 之前，因为这类句子里限制语与「专业」之间隔着
    #   一大段（分数条件、口试条件等），按 gap 规则会判不出来。
    #
    #   ★ 判据要求「报考 + 专业 + 的 + 考生」四要素齐全，
    #     否则「报考英语专业的考生」这种**主语**也会被误当成限制语的作用域
    #     （那只是描述对象的从句，不是限制本身）。
    b = _APPLICANT_BIND_RE.search(norm)
    if b:
        hits = _list_ending_at(norm, b.end())
        if hits:
            return hits, "program"

    # ① 标记之后的「专业：」引导 ——「只招男生专业：A、B、C」
    fwd = norm[me:me + 120]
    m = re.match(r"\s*专业\s*[：:]\s*", fwd)
    if m:
        chunk = re.split(r"[。；;]", fwd[m.end():])[0]
        chunk = re.split(r"其[它他]专业|其余专业|其他专业", chunk)[0]
        hits = []
        for p in re.split(_SEP, chunk):
            h = _match_major(p)
            if h and h not in hits:
                hits.append(h)
        if hits:
            return hits, "program"

    # ② 标记之前最近的「X专业」组。
    #    中间允许有短连接文本（「只招收全国统一高考科目中」），但必须：
    #      · 没有句子边界（。；）
    #      · 没有「其他/其余/除…外」这类**排除**表述
    #      · 长度有上限
    #
    # ★ 「X专业」里的 X 可能是**专业大类**（「英语类专业」「外国语言文学类专业」）。
    #   这类不能当单个专业处理 —— 必须展开成类下所有专业，
    #   否则「英语类专业仅招收英语语种考生」会被误当成只锁「英语」一个专业。
    #   判据要读**原文**而不是专业名列表：「英语类专业」的列表项是「英语」，
    #   但原文里「专业」前面一个字是「类」→ 这是大类。
    #
    # ★★ 必须**从右往左**找「专业」，且**跳过被排除的那个**：
    #   「学校外语类专业除日语专业外其他专业只招收外语语种为英语的考生」
    #   最右的「专业」属于「其他专业」——那是被**排除**的表述，
    #   真正的受限对象是更左边的「外语类专业」（类级）。
    #   只取最右一个 → 整句被判成校级 → 该校所有专业都被锁英语。
    pm_cands = [m.start() for m in re.finditer(r"专业", left)]
    for pm_last in reversed(pm_cands):
        # ★ 排除词必须**紧贴**这个「专业」组，不能在远处：
        #   「外语类专业除日语专业外其他专业只招收…」
        #   对 pm=9（外语类专业）来说，20 字窗口里已经包含了后面的
        #   「除日语专业外其他专业」→ 会被误判成「被排除的那个」。
        #   正确做法：只看**紧邻**在「专业」之前的 6 个字
        #   （「外其他」「日语专业」这类前缀）。
        if _EXCL_PREFIX.search(left[max(0, pm_last - 6):pm_last]):
            continue
        # ★ 「X类专业」先看类级 —— 类级的 gap 判定更宽松：
        #   「外语类专业除日语专业外其他专业只招收…」
        #   「专业」与「只招收」之间隔了 17 字（含排除子句），
        #   按普通 gap 规则会被判为「跨度太大」而放弃，
        #   但它其实是「外语类专业（除日语外）」受限。
        cls = _class_before(left, pm_last)
        if cls:
            between = left[pm_last + 2:]
            if not _GAP_BAD.search(between) and len(between) <= _MAX_GAP_EXCL:
                expanded = _expand_class(cls, school_id)
                if expanded:
                    return expanded, "program"
                return [], None
        hits = _list_ending_at(left, pm_last + 2)
        if not hits:
            continue
        between = left[pm_last + 2:]
        if (len(between) <= _MAX_GAP
                and not _GAP_BAD.search(between)
                and (_FILLER.match(between) or _GAP_OK.match(between))):
            return hits, "program"
        # ★ 不能 `break` —— 更左边可能还有一个更合适的「X专业」组：
        #   「外语类专业除日语专业外其他专业只招收…」
        #   「日语专业」和「其他专业」都被排除/跨度太大，
        #   但更左边的「外语类专业」才是真正的受限对象。
        continue

    # ③ 标记左侧紧邻的真实专业名（「助产限招女生」）
    #
    # ★ 句子里有**排除型表述**时不能走这一档：
    #   「学校本科播音与主持艺术专业男女兼招，不设性别比例限制，其余各专业只招收女生」
    #   左侧最近的真实专业名是「播音与主持艺术」，但它是被**排除**的那个 ——
    #   真正受限的是「其余各专业」（校级）。
    tail = left[-12:]
    name = _last_major(tail)
    if name:
        prev_ch = left[-len(name) - 1] if len(left) > len(name) else ""
        after = norm[ms:ms + 4]
        # 「非英语语种考生」里的「英语」是语种，不是专业
        if (not after.startswith("语种") and prev_ch not in "非仅限"
                and not _EXCLUSION.search(left[-24:])):
            return [name], "program"

    # ④ 类级全局：「外语类各专业只招收英语考生」（类名后面没有紧跟「专业」二字）
    win = left[-30:]
    cm = _CLASS_SUFFIX.search(win)
    if cm and not _EXCLUSION.search(win):
        cls = _class_from_text(win)
        if cls:
            expanded = _expand_class(cls, school_id)
            if expanded:
                return expanded, "program"
            return [], None
        # 「外语类」这类泛称：退到**该校自己的**外语专业
        if _LANG_CLASS_WORD.search(win):
            langs = _school_lang_majors(school_id)
            if langs:
                return langs, "program"
            return [], None
        return [], None

    # ⑤ 全校级表述
    #
    # ★ 「其余各专业」是**全校级**，但它前面常有被排除的专业：
    #   「学校本科播音与主持艺术专业男女兼招…，其余各专业只招收女生」
    #   这里「其余各专业」= 除播音与主持艺术外**全部**专业 → 校级。
    #   但若不排除掉「播音与主持艺术」，它会被 ③ 抢答成专业级 →
    #   结果是唯一明确「男女兼招」的专业被误锁成「只招女生」。
    if _REST_ALL.search(win):
        return [], "school"

    if _GLOBAL_WORD.search(win) and not _EXCLUSION.search(win):
        # ★ 「各专业」也可能是「外语类各专业」——已被 ④ 捕获，
        #   到这里说明**真的是**全校级。
        return [], "school"

    return [], None


def _class_before(left: str, pm_pos: int) -> str | None:
    """「专业」二字**前面**紧邻的类名（没有则 None）。

    判据是**原文**，不是专业名列表：
      「英语类专业」→ 专业名列表给的是 ['英语']（因为 base_name 里没有「英语类」），
      但原文里「专业」前一个字是「类」→ 这是大类，必须展开。
      「外国语言文学类专业」→ 同理。
      「英语专业」→ 前一个字是「语」→ 不是类名。
    """
    if pm_pos < 1:
        return None
    if left[pm_pos - 1] != "类":
        return None
    # 类名 = 「类」前面连续的 2~10 个汉字/字母
    m = re.search(r"([一-鿿A-Za-z]{2,10})类$", left[:pm_pos])
    if not m:
        return None
    stem = _resolve_class_stem(m.group(1))
    if stem:
        return stem
    # ★ 「外语类」这类**泛称**在库里没有对应专业名，
    #   但它明确是类级表述 —— 不能因为「解析不出类名」就放弃，
    #   否则整句作用域判不出来（漏报）。
    #   交给 `_expand_class` 按语义（语种类）展开。
    #
    #   注意：原始片段可能带前缀噪声（「第二十条学校外语」），
    #   所以要在**尾部**找语种类词，而不是整串 `search`。
    raw = m.group(1)
    lm = _LANG_CLASS_TAIL.search(raw)
    if lm:
        return lm.group(0) + "类"
    return None


def _resolve_class_stem(raw: str) -> str | None:
    """把「…英语」这样的原始片段解析成**规范类名**。

    ★ 必须锚定在**真实专业名**上，不能直接用贪婪匹配的结果：
      「第十八条学校英语类专业」贪婪匹配得到「第十八条学校英语」，
      库里根本没这个名字 → 展开必然失败 → 整句作用域判不出来。
      正确做法是从尾部**逐字回退**，取最长的「真实专业名」后缀：
        「第十八条学校英语」→「英语」✓
        「外国语言文学」→「外国语言文学类」✓（类名本身是 base_name）

    回退优先取**最长命中**：先试 10 字，再 9 字…
    否则「外国语言文学类」会被截成「外国语言文学」。
    """
    base, _e2b, _rx = major_vocab()
    raw = (raw or "").strip()
    if not raw:
        return None
    for n in range(min(len(raw), 12), 0, -1):
        cand = raw[-n:]
        if cand in base:
            return cand
    return None


def _expand_class(cls: str, school_id: str | None) -> list[str]:
    """把类名展开成它覆盖的专业名列表（展开不出来返回空列表）。

    「英语类专业」在库里**没有** `core_major` 行（只有「英语」），
    所以展开靠两条腿：

      ① `core_major.name == X`（去掉「类」后）→ 该大类下所有 base_name
         「英语类」→「英语 / 英语(祖楠班) / 英语(少数民族班) / …」
      ② 该校 base_name 中**语义上属于该类**的复合名
         「英语类」→「商务英语」「应用英语」…

    ②只在**语种类**上启用 —— 「经济类」→「经济学」「国际经济与贸易」
    之类按字面包含展开会把「国际经济与贸易」也锁进「经济类」，
    那是过度扩张。语种类的复合名语义明确（商务英语确实是英语类专业）。

    展开不出来就**放弃**（返回空），绝不猜。
    """
    out: list[str] = []
    stem = cls[:-1] if cls.endswith("类") else cls
    members = _class_members().get(cls) or _class_members().get(stem)
    if members:
        out.extend(members)
    if _is_lang_stem(stem):
        # 语种类：补上该校自己的复合语种专业名
        out.extend(_school_majors_containing(stem, school_id))
    elif _LANG_CLASS_WORD.search(cls):
        # ★ 「外语类」这类**泛称**：库里没有对应专业名，
        #   展开成**该校自己的**外语类专业。
        #   绝不能用全库名单 —— 那会把全国所有英语专业都算进来。
        out.extend(_school_lang_majors(school_id))
    elif not members:
        return []
    seen: set[str] = set()
    return [x for x in out if not (x in seen or seen.add(x))]


def _is_lang_stem(stem: str) -> bool:
    """stem 是不是一个语种词（英语/日语/俄语/…）？"""
    return bool(re.fullmatch(r"[一-鿿]{2,4}", stem or "")) and \
        stem in _LANG_STEMS


# 语种词表（用于判定「X类」是不是语种类）
_LANG_STEMS = {
    "英语", "日语", "俄语", "德语", "法语", "韩语", "西班牙语", "阿拉伯语",
    "乌克兰语", "乌尔都语", "印地语", "老挝语", "波斯语", "波兰语",
    "葡萄牙语", "泰语", "朝鲜语", "蒙古语", "孟加拉语", "尼泊尔语",
    "匈牙利语", "希腊语", "希伯来语", "意大利语", "菲律宾语", "马来语",
    "缅甸语", "芬兰语", "越南语", "罗马尼亚语", "梵语", "豪萨语",
    "阿尔巴尼亚语", "波斯尼亚语", "塞尔维亚语", "摩尔多瓦语", "哈萨克语",
    "乌兹别克语", "吉尔吉斯语", "阿塞拜疆语", "亚美尼亚语", "格鲁吉亚语",
    "冰岛语", "丹麦语", "瑞典语", "挪威语", "荷兰语", "爱尔兰语",
    "威尔士语", "马耳他语", "爱沙尼亚语", "拉脱维亚语", "立陶宛语",
    "斯洛伐克语", "斯洛文尼亚语", "克罗地亚语", "保加利亚语", "土耳其语",
    "捷克语", "印度尼西亚语", "柬埔寨语", "白俄罗斯语", "斯瓦希里语",
}


def _school_majors_containing(stem: str, school_id: str | None) -> list[str]:
    """该校 base_name 中包含 stem 的专业名（用于「英语类」→ 商务英语 等）。"""
    if not school_id:
        return []
    con = sqlite3.connect(DB)
    rows = con.execute(
        "SELECT DISTINCT base_name FROM core_program "
        "WHERE school_id = ? AND base_name LIKE ? AND base_name IS NOT NULL",
        (school_id, f"%{stem}%")).fetchall()
    con.close()
    out = []
    for (bn,) in rows:
        if bn == stem or bn.endswith("类"):
            continue
        # 只收**语种复合名**（商务英语 / 应用英语 / 小学英语教育 …），
        # 不收「英语教育」这类师范专业（不是「英语类专业」的通常含义）
        if bn.startswith(stem) or bn.endswith(stem):
            out.append(bn)
    return out


def _verb_span(norm: str, m: re.Match) -> tuple[int, int]:
    """求出真正的**限制动词**的 (起点, 终点)。

    标记正则的匹配起点常常早于限制词（「只招收英语考生」起点在「只」），
    用匹配起点做作用域锚点会算错「专业」与限制词之间的距离。

    ★ 必须返回**起点**而不只是终点：
      作用域锚点要落在动词**之前**（left = norm[:vstart]），
      这样「英语专业」与「只招收」之间的间隙才是干净的连接文本，
      而不是把动词本身算进间隙里，导致间隙永远匹配不上填充词。

    ★★ 必须优先取**限制性动词**（「只招收/仅限/限定/要求为」），
      不能取最后一个任意动词：
        「…其他专业只招收外语语种为英语的考生」
        窗口里最后一个动词是「为」（在「语种为英语」里），
        取它 → left 把整个排除子句都圈进来 → 作用域变成校级。
        取「只招收」 → left 止于「其他专业只招收」之前 → 正确。

    ★★★ 「要求」类动词要把锚点**回退到「X专业」的末尾**：
        「英语专业要求考生的外语语种为英语」
        锚点若落在「要求」上 → left = 「…英语专业要求考生的」→
        「英语专业」被隔在动词后面，作用域就抓不到了。
        回退到「专业」末尾 → left = 「…英语专业」→ 正确。
    """
    lang_start = m.start(1)
    # ★ 窗口要够长：「英语专业要求考生的外语语种为英语」里，
    #   「要求」离语种词有 10 个字，24 字窗口刚好切掉它。
    lo = max(0, lang_start - 40)
    win = norm[lo:lang_start]
    vm = list(_VERB_HARD.finditer(win))
    if vm:
        v = vm[-1]
        vs, ve = lo + v.start(), lo + v.end()
        # 「X专业要求…」→ 锚点回退到「X专业」的末尾
        pm = None
        for pm in re.finditer(r"专业", norm[:vs]):
            pass
        if pm is not None and 0 <= vs - pm.end() <= 10:
            return pm.end(), ve
        return vs, ve
    vm = list(_VERB.finditer(win))
    if vm:
        return lo + vm[-1].start(), lo + vm[-1].end()
    return lang_start, lang_start


# --------------------------------------------------------------------------
# 标记正则
# --------------------------------------------------------------------------
_LANG_ONE = r"(?:英语|日语|俄语|德语|法语|韩语|西班牙语|其他语种)"
# 语种列表：每项后面**不能**跟「专业」——
# 「限英语，法语专业高考…」里的「法语」是专业名，不是第二个语种。
#
# ★ 列表分隔符**只能是顿号和「或」**，不能是逗号。
#   逗号在中文章程里是**分句**符：
#     「英语专业要求外语语种为英语，英语单科成绩不低于105分」
#   用逗号做分隔符会把「英语，英语」当成两个语种，
#   实测贵州师范大学、湖北理工学院都抽出过 `英语，英语` 这种垃圾值。
#   真实的语种列表全是顿号或「或」：
#     「限英语、日语」「俄语专业要求外语语种为俄语或英语」
_LANG_LIST = (_LANG_ONE + r"(?!专业)") + \
             r"(?:(?:\s*[、]|\s*或)\s*" + _LANG_ONE + r"(?!专业))*"

_LANG_MARKERS = [
    # 「外语语种限英语」「外语应试语种限英语、日语」「外语语种仅限英语」
    re.compile(r"(?:应试外语|高考外语|外语考试|外语语种|外语)[^。；]{0,4}语种[^。；]{0,8}?"
               r"(?<![不])(?:限|只招|仅限|限定|要求为)\s*(" + _LANG_LIST + r")"),
    # 「限英语语种考生报考」
    re.compile(r"(?<![不])(?:限|仅限|只限)\s*(" + _LANG_LIST + r")"
               r"\s*语种(?:考生)?(?:报考|填报)"),
    # 「只招收英语语种考生」
    re.compile(r"(?:只招收|仅招收|只招|仅招)\s*(" + _LANG_LIST + r")(?:语种)?\s*考生"),
    # 「要求考生的外语考试语种为英语」
    #
    # ★ 必须要求前面有**报考语境**，否则会吃掉教学表述：
    #   「学校公共外语语种为英语、日语」——「公共外语」在前，判成教学；
    #   「高考外语语种为日语的考生…可选择日语作为公共外语」——
    #   这里的「外语语种为日语」前面是「高考」，是真限制（英语类之外），
    #   但**作用域**判不出来时要放弃，不能提升成校级。
    re.compile(r"(?:高考|应试|报考|录取)?(?:外语|考试|应试)?语种(?:为|是)\s*(" + _LANG_LIST + r")"),
]

# 「外语」不是语种名，是泛称 —— 抽出来当限制值毫无意义（「限外语语种」）
_LANG_NOT_A_LANGUAGE = {"外语", "小语种", "语种"}

# 教学语种 ≠ 报考语种
#
# ★ 覆盖的表述（实测逐条核对）：
#   「各专业所学外语语种为英语」        —— 所学 = 教什么
#   「各专业教学使用外语语种为英语」    —— 教学
#   「入学后外语教学语种为英语」        —— 入学后
#   「公共外语课程统一为英语」          —— 公共外语
#   「录取时外语语种不限」              —— 明确的报考口径，**不是**教学语种
_TEACH_WORD = re.compile(
    r"教学|授课|公共外语|基础外语|只开设|外语课|外语课程|语言教学|"
    r"所学|所修|所习|现行所|入学后|入校后|开设的|供.{0,6}教学")

# ★ 「公共外语」是**教学科目**，不是报考语种：
#   「学校公共外语语种为英语、日语」→ 说的是开什么课
#   「高考外语语种为日语的考生进校后可选择日语作为公共外语」→ 更是明说
#
#   旧 `_TEACH_WORD` 里虽然有「公共外语」，但**检查窗口太短**（前 14 / 后 5 字），
#   而「公共外语语种为英语、日语」里「公共外语」离标记点最多 4 字 ——
#   实际能命中。真正漏的是**标记本身跨了两个语种**：
#   「外语语种为英语、日语」这个正则会把「英语、日语」一起吃掉，
#   而「日语」来自后半句的「公共外语」。
#   修法：标记只吃**第一个**语种词，后面的语种必须由「或/顿号」紧邻。
_TEACH_NEAR = re.compile(r"公共外语|基础外语|外语课程|外语课|教学|授课|入学后|入校后")

_GENDER_HARD = re.compile(r"(?:限招|只招|仅招|原则上只招|只招收|仅招收)\s*(男生|女生)")
_GENDER_RATIO = re.compile(
    r"(?:男生|女生)[^。；]{0,12}?(?:不超过|不得超过|不得多于|比例不高于|不高于)\s*(\d{1,3})\s*%")


def _is_teaching(match_text: str, before: str, after: str) -> bool:
    """这一处「语种」说的是**教学语言**还是**报考语种**？

    判据：教学标记词必须**紧邻**（前 14 字 / 后 5 字）。
    「录取时只招收外语语种为英语的考生」—— 后面虽有「公共外语只开设英语」，
    但离得远，且前面是「录取时」，不能判成教学语种。

    ★★ 「公共外语」必须在**标记之前**（同一个小句里）才算教学语种：
      「学校公共外语语种为英语、日语」
      标记正则吃的是「外语语种为英语、日语」，「公共」就在它前面 2 字 →
      必须判成教学语种，否则该校所有专业都被锁「英语、日语」。
      而「英语专业要求考生的外语语种为英语」里没有「公共」→ 是真限制。
    """
    if _TEACH_WORD.search(match_text):
        return True
    if _TEACH_NEAR.search(before[-24:]):
        return True
    if _TEACH_WORD.search(after[:5]):
        return True
    # ★ 后半句把「语种」解释成**入学后的课程** → 不是报考限制：
    #   「高考外语语种为日语的考生进校后可选择日语作为公共外语」
    #   这里「日语」是考生已有的语种，不是学校的要求 ——
    #   真正被限制的是「进校后选什么公共外语」。
    if _TEACH_TAIL.search(after):
        return True
    return False


# 标记之后若出现「进校后可选择…作为公共外语」→ 教学语境
_TEACH_TAIL = re.compile(r"进校后|入校后|入学后|可选择.{0,8}作为|作为公共外语|作为第一外语")


def _teaching_subject(norm: str, m: re.Match) -> str | None:
    """找出这个「语种」标记的**主语**（标记左侧最近的「X外语/语种」短语）。

    ★ 结构化判据，比固定窗口可靠：
      「学校公共外语语种为英语、日语」→ 主语 = 「公共外语」→ 教学语种
      「英语专业要求考生的外语语种为英语」→ 主语 = 「外语」→ 报考语种

    实现：
      ① 从标记起点**往左**找分句边界（，。；：等）
      ② 在边界与标记之间找**最靠右**的语种名词
      ③ 若标记**自身**以语种名词开头（「外语语种为X」），
         主语就是标记里的那个名词 + 它前面的修饰语
    """
    lo = 0
    for i in range(m.start() - 1, -1, -1):
        if norm[i] in "，。；：！？,.;:!?":
            lo = i + 1
            break
    seg = norm[lo:m.start()]
    # 标记自身就是语种名词开头（「外语语种为英语」）→ 主语在标记内
    own = _LANG_SUBJ_RE.match(m.group(0))
    if own:
        # 往前吞修饰语（标记内名词之前的那段）
        start = m.start()
        while start > 0:
            mm = _LANG_MOD_RE.search(norm, max(0, start - 4), start)
            if not mm:
                break
            start = mm.start()
        head = norm[start:m.start()]
        # ★ 若标记内只有「语种」这种中性词（「语种为英语」），
        #   主语得从**标记之前**找（seg 里可能有「外语学习」）：
        #   「其它专业的考生进校后外语学习的语种为英语」
        #   → seg = 「其它专业的考生进校后外语学习的」→ 主语 = 「外语学习」
        if not _TEACH_HINT.search(head):
            pre = None
            for sm in _LANG_SUBJ_RE.finditer(seg):
                pre = sm
            if pre is not None:
                pstart = pre.start()
                while pstart > 0:
                    mm = _LANG_MOD_RE.search(norm, max(0, pstart - 4), pstart)
                    if not mm:
                        break
                    pstart = mm.start()
                head = norm[pstart:pre.end()]
        full = (head + own.group(0)) if head else own.group(0)
        if _TEACH_HINT.search(head):
            return full
        return own.group(0)
    if not seg:
        return None
    found = None
    for sm in _LANG_SUBJ_RE.finditer(seg):
        found = sm
    if found is None:
        return None
    start = found.start()
    while start > 0:
        mm = _LANG_MOD_RE.search(norm, max(0, start - 4), start)
        if not mm:
            break
        start = mm.start()
    return norm[start:found.end()]


# 教学语境提示词（出现在「语种」名词之前 → 这一处是教学语种）
_TEACH_HINT = re.compile(r"公共|教学|学习|授课|开设|所学|所修|现行所|课程|基础外语")

# 语种名词前面的修饰语（逐个向左吞）
#
# ★ 必须含**教学动词**：「所学」「所修」「现行所」「学习」
#   「各专业所学外语语种为英语」→ 吞掉「所学」→ 主语 = 「所学外语语种」→ 教学语种
_LANG_MOD_RE = re.compile(
    r"(?:公共|基础|教学|课程|高考|应试|考试|第一|通识|"
    r"所学|所修|所习|现行所|学习)"
    r"(?:外语|语种|课)?$")
# 「外语语种为X」的主语候选（取**最靠右**的那个）
#
# ★ 必须含**教学动词**：「所学外语」「所修外语」「现行所」「外语学习」
#   —— 这些是「教什么」的标记。
_LANG_SUBJ_RE = re.compile(
    r"(?:公共外语|基础外语|教学外语|外语课程|外语课|课程外语|"
    r"所学外语|所修外语|现行所|外语学习|外语教学|"
    r"所修公共课外语|"
    r"高考外语|应试外语|外语考试语种|外语语种|外语|考试语种|语种)")

# 主语是这些 → **教学**语种，不是报考语种
#
# ★ 必须允许后缀「语种/考试」：
#   「学校公共外语语种为英语、日语」→ 主语 = 「公共外语语种」
#   用 `fullmatch` + 精确词表会漏掉「…语种」这种带后缀的形式。
#
# ★★ 还要覆盖「所学/所修/现行所/学习」这类**教学动词**：
#   「学校各专业所学外语语种为英语」
#   「我校各专业现行所修公共课外语语种为英语」
#   「所有专业新生进校后外语学习语种为英语」
#   这三种说的都是**教什么**，不是**报什么**。
_TEACH_SUBJ_RE = re.compile(
    r"(?:公共外语|基础外语|教学外语|外语课程|外语课|课程外语|"
    r"所学外语|所修外语|现行所|外语学习|外语教学|"
    r"学习语种|教学语种|学习外语|"
    r"所修公共课外语|所修外语|现行所修公共课)"
    r"(?:语种|考试)?$")


# 「外语语种为 X」的**报考**语境标记（这些词出现 → 是真限制）
_ADMIT_CTX = re.compile(r"高考|应试|报考|考生|录取|填报|语种(?:为|是)|限|招收|招收")


def _has_admit_context(before: str) -> bool:
    """标记之前有没有「报考语境」？"""
    return bool(_ADMIT_CTX.search(before[-16:]))


# 软化词：出现在限制语**之前** → 表述不是硬限制
_SOFT_BEFORE = re.compile(r"一般|通常|大多|倾向|建议|鼓励|约|基本|多")
# 限制语**之后**的对另一性别的建议（「只招男生，女生慎报」）不算软化
_SOFT_AFTER_OTHER = re.compile(r"^\s*[，,]?\s*[男女]性?生?\s*(?:慎报|慎选|慎重|谨慎)")


def _is_soft(sent: str, ms: int, me: int) -> bool:
    before = sent[max(0, ms - 30):ms]
    if _SOFT_BEFORE.search(before):
        return True
    after = sent[me:me + 16]
    if _SOFT_AFTER_OTHER.match(after):
        return False
    return bool(_SOFT_BEFORE.search(after))


def extract_scope_gates(sent: str, school_id: str | None = None) -> list[dict]:
    """从一句话里抽出**带作用域**的性别 / 语种约束。

    `school_id` 用于「外语类各专业」这种**类级**表述 ——
    它必须限定在该校自己的专业里，否则会把全国所有英语专业都算进来。

    返回 [{category, operator, value, scopes, level, raw_text, confidence}]：
        level='program' → 专业级，落 `charter_scoped_clause`（每专业一行）
        level='school'  → 校级，落 `charter_clause`(scope='all')
        operator='ratio' → 比例上限，**不是硬限制**，只留档不参与闸门
    """
    out: list[dict] = []
    seen: set[tuple] = set()
    # 全部在**去空格**的文本上匹配 —— 章程 HTML 里专业名常被拆开
    # （「外国 语言 文学类」），去掉空格才认得出。
    norm = re.sub(r"\s+", "", sent)

    def _emit(category: str, operator: str, value: str,
              scopes: list[str], level: str) -> None:
        key = (category, operator, value, level, tuple(sorted(scopes)))
        if key in seen:
            return
        seen.add(key)
        out.append({
            "category": category,
            "operator": operator,
            "value": value,
            "scopes": scopes,
            "level": level,
            "raw_text": sent[:300],
            "confidence": 0.9 if level == "program" else 0.8,
        })

    # ---------- 语种 ----------
    for rx in _LANG_MARKERS:
        for m in rx.finditer(norm):
            before = norm[max(0, m.start() - 24):m.start()]
            after = norm[m.end():m.end() + 8]
            if _is_teaching(m.group(0), before, after):
                continue
            # ★ 主语判据：标记的主语是「公共外语/基础外语/教学外语」→ 教学语种
            subj = _teaching_subject(norm, m)
            if subj and _TEACH_SUBJ_RE.fullmatch(subj):
                continue
            value = _normalize_lang_value(m.group(1))
            if not value:
                continue
            vs, _ve = _verb_span(norm, m)
            scopes, level = _resolve_scope(norm, vs, m.end(), school_id)
            if level is None:
                continue
            _emit("language", "restrict", value, scopes, level)

    # ---------- 性别硬限 ----------
    for m in _GENDER_HARD.finditer(norm):
        if _is_soft(norm, m.start(), m.end()):
            continue
        vs, _ve = _verb_span(norm, m)
        scopes, level = _resolve_scope(norm, vs, m.end(), school_id)
        if level is None:
            continue
        _emit("gender", "restrict", m.group(1), scopes, level)

    # ---------- 性别比例（不是硬限制，只留档） ----------
    for m in _GENDER_RATIO.finditer(norm):
        vs, _ve = _verb_span(norm, m)
        scopes, level = _resolve_scope(norm, vs, m.end(), school_id)
        if level is None:
            continue
        _emit("gender", "ratio", m.group(0)[:40], scopes, level)

    return out


def _normalize_lang_value(raw: str) -> str | None:
    """把抽到的语种串规范成「顿号分隔」的规范语种列表。

    · 拆掉顿号 / 「或」分隔符，去重
    · 丢掉「外语」这种泛称（「限外语语种」没有约束力）
    · 全空 → 返回 None（这一条不该落库）
    """
    parts = [p.strip() for p in re.split(r"[、,，]|\s+或\s*", raw or "")]
    out: list[str] = []
    for p in parts:
        if not p or p in _LANG_NOT_A_LANGUAGE:
            continue
        if p not in out:
            out.append(p)
    if not out:
        return None
    return "、".join(out)


if __name__ == "__main__":
    import sys
    sys.path.insert(0, str(ROOT / "etl"))
    from charter_extract import html_to_text, SENT_SPLIT_RE

    con = sqlite3.connect(DB)
    rows = con.execute(
        "SELECT charter_id, school_id, school_name, year, local_path FROM school_charter "
        "WHERE local_path IS NOT NULL ORDER BY charter_id").fetchall()
    con.close()
    n_sent = 0
    hits = 0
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
            gs = extract_scope_gates(s, sid)
            if not gs:
                continue
            hits += 1
            print(f"[{cid}] {name} {yr}")
            for g in gs:
                sc = g["scopes"] if len(g["scopes"]) <= 10 else g["scopes"][:10] + ["…"]
                print(f"    {g['category']}/{g['operator']}={g['value']} "
                      f"level={g['level']} scopes={sc} (n={len(g['scopes'])})")
            print(f"    >> {s[:200]}")
    print(f"\n扫描 {n_sent} 句，命中 {hits} 句")
