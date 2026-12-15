"""G-23c/G-23r 校级体检限制的结构化抽取（章程原文 → school_physical_rule）。

为什么需要
----------
国标 `ref_physical_rule` 只有教学〔2003〕3号的 20 条。各校章程里还有自己的
专业清单，例如：

    石家庄铁道大学 2026：「色觉异常Ⅱ度不予录取的专业包括视觉传达设计、
    环境设计、应用物理学、无机非金属材料工程、交通运输等专业。」

这些此前只躺在 `charter_clause.raw_text` 里。`tools/physical_gate.judge()`
只读国标规则，**校级限制一条都没进结构化判定** —— 属于漏报。

精度优先（踩坑 #55 / #61）
--------------------------
宁可漏报，绝不误杀。本抽取器有三道闸门：

  1. 必须有**明确的否定限制词**（不予录取/不招收/不能录取/不得报考/限报…）。
     「不宜报考」是 advice，不是 block，**不收**。
  2. 必须能定位**枚举引导**（「专业：…」「包括…」「有…」）。
  3. 抽出的每个 token 必须在 `core_program`（全年份）里**真实出现过**。
     这一步自动挡掉「体检费140元」「按指导意见执行」这类被误标成 physical
     的噪音 —— 实测 4,085 条 restrict 里确实混着这些。

抽取精度实测（探针，不改库）：948 条「色觉 + 否定」条款 →
588 条有 token → 368 条 token 命中真实专业名 → 310 条含 ≥2 个专业。

G-23r（非色觉）精度优先同上
---------------------------
台账里的「身高 219 / 乙肝 183 / 视力 134」是**关键词命中数**，不是限制数：
乙肝条款里绝大多数只是引用《关于规范入学就业体检项目维护乙肝表面抗原
携带者权利的通知》，并不构成报考限制。本抽取器只收三种直接结构：

  * `乙肝表面抗原携带者 … 不予录取` + 真实专业名 → block；
  * `身高 … 不符合不予录取` + 真实专业名 + 男/女阈值 → block/warn；
  * `裸眼视力低于 4.8/5.0 … 不予录取` + 真实专业名 → block/warn。

「原则上不予录取」记作 warn（advice），不做硬阻断（踩坑 #61）。

用法：
    python etl/school_physical_rule.py            # 预演
    python etl/school_physical_rule.py --apply    # 写库
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from schema_guard import assert_scoped, segment  # noqa: E402

DB = ROOT / "data" / "gaokao.db"

# 只收「明确不能报」的说法。不宜报考/谨慎报考属于 advice，不能做成 block。
NEG = re.compile(r"不予录取|不招收|不能录取|不得录取|不得报考|限报|不录取")
INTRO = re.compile(r"[：:]([^：:。；]{4,500})|(?:包括|有)([^。；]{4,500})")
STOP = re.compile(r"原则上|建议|应当|须|考生|体检|按照|执行|的考生|者|[。；;]")
SPLIT = re.compile(r"[、,，；;]|以及|和")
JUNK = re.compile(r"\d|元|费|条|款|规定|意见|学校|学院|我校|体检|专业目录|招生章程")
REQUIRE = re.compile(r"要求|须|需满足|应符合")

# G-23r：非色觉校级限制。只收「明确否定 + 真实专业名 + 可判定阈值」的组合。
# 章程里大量「乙肝」字样只是引用《关于规范入学就业体检项目维护乙肝表面抗原
# 携带者权利的通知》，不是限制 —— 必须要求「表面抗原携带者 … 不予录取」这种
# 直接结构，且专业名要能在 core_program 里找到。
HEIGHT_MALE = re.compile(
    r"男(?:生)?(?:身高)?(?:要求)?[:：]?\s*([0-9]+(?:\.[0-9]+)?)\s*(米|m|厘米|cm)"
    r"(?:\s*[-—~至]\s*([0-9]+(?:\.[0-9]+)?)\s*(米|m|厘米|cm))?", re.I)
HEIGHT_FEMALE = re.compile(
    r"女(?:生)?(?:身高)?(?:要求)?[:：]?\s*([0-9]+(?:\.[0-9]+)?)\s*(米|m|厘米|cm)"
    r"(?:\s*[-—~至]\s*([0-9]+(?:\.[0-9]+)?)\s*(米|m|厘米|cm))?", re.I)
VISION_LOW = re.compile(r"(?:裸眼视力|视力)[^。；]{0,12}?低于\s*([45]\.[0-9])")


def condition_keys(text: str) -> list[str]:
    """判断条款针对哪个体检条件。返回 0~3 个 condition_key。"""
    weak = bool(re.search(r"色弱|轻度色觉异常", text))
    blind = bool(re.search(r"色觉异常\s*I{1,2}度|色觉异常\s*Ⅱ度|色盲", text))
    recog = bool(re.search(r"不能准确识别.{0,30}颜色", text))
    # 「除同轻度色觉异常外，还包括…」→ 这段枚举是**追加**清单，
    # 只属于当前主条件，不能反推给被排除的那个条件。
    additional = bool(re.search(r"除同|除上述|除.{0,24}外|还包括", text))
    if recog:
        return ["color_recognition"]
    if additional:
        if blind:
            return ["color_blind"]
        if weak:
            return ["color_weak"]
    out = []
    if weak:
        out.append("color_weak")
    if blind:
        out.append("color_blind")
    return out


def _valid_major(tok: str, valid_names: set[str], valid_classes: set[str]) -> bool:
    tok = re.sub(r"专业$", "", tok.strip("的了等及与和（）()[]【】 "))
    if not (2 <= len(tok) <= 20) or JUNK.search(tok):
        return False
    return tok in valid_names or tok in valid_classes or any(tok in n for n in valid_names)


# ★ 引号（中英文双/单引号 + 书名号式直角引号）里的专业名。
#   章程写法：「“产品设计”和“材料成型及控制工程”专业不招收…」
#   不剥引号 → _valid_major 查不到 → 整条漏抽（湖北/电子科大等 7 校实测）。
_QUOTE_STRIP = "“”‘’\"'`「」『』《》〈〉"
_QUOTED = re.compile(r"[“\"「『]([^”\"」』]{2,24})[”\"」』]")


def _clean_major(tok: str) -> str:
    tok = tok.strip("的了等及与和（）()[]【】 ：:，,。；;" + _QUOTE_STRIP)
    tok = re.sub(r"^(?:我校|学校)", "", tok)
    # 「（1）智慧健康养老服务与管理专业」的**全角序号**要在 strip 之后单独剥：
    # strip() 遇到「1」就停，残留的「1）」会让整格专业名查不到。
    tok = re.sub(r"^(?:[（(]\s*\d+\s*[）)]\s*)+", "", tok)
    # strip() 先剥掉左括号就停在「1」上，所以还要处理残留的「1）」
    tok = re.sub(r"^\d+\s*[）)]\s*", "", tok)
    tok = re.sub(r"^[\d\.、,，：:]+", "", tok)
    tok = re.sub(r"专业$", "", tok)
    return tok[:20]


# ★ 引号前置式的**排除**与**软建议**信号。
#   命中这些就不能把引号里的专业名当成硬限制：
#     「除“X”专业，其他专业均不招收…」→ X 是**豁免**专业，不是受限专业（河南护理）；
#     「谨慎报考“X”专业」→ 只是 advice（四川应用技术）。
#   两者都是「抓到引号里的专业名就塞进 major_list」这种粗暴做法会翻车的地方。
# 「除X外，还包括“Y”专业」是**追加**清单，Y 受限；不能因为句首有「除」就放过。
# 判据：从「除」到引号之间若出现「外」，说明已越过豁免段 → 不跳过。
_QUOTED_EXCLUDE = re.compile(r"除(?![^。；]{0,40}外)[^。；]{0,40}$")
_ADVICE_NEAR = re.compile(r"(?:谨慎|慎重|慎报|建议|不宜)[^。；]{0,8}$")


def extract_quoted_majors(text: str, valid_names: set[str],
                          valid_classes: set[str]) -> list[str]:
    """抽「“X”和“Y”专业…」这种引号前置式的专业清单。

    只在**明确否定**（NEG）的前提下收；排除式与建议式直接放弃。
    「不准入」和「建议别报」在体检里是两种结论，混成 block 会误杀。
    """
    if not NEG.search(text):
        return []
    found: list[str] = []
    for m in _QUOTED.finditer(text):
        before = text[max(0, m.start() - 40):m.start()]
        # 排除式：引号前 40 字内出现「除」且中间没有句号/分号 → 是豁免专业
        if _QUOTED_EXCLUDE.search(before):
            continue
        # 建议式：引号前紧贴「谨慎/慎报/建议」→ 只是提示，不是硬限
        if _ADVICE_NEAR.search(before):
            continue
        tok = _clean_major(m.group(1))
        if _valid_major(tok, valid_names, valid_classes) and tok not in found:
            found.append(tok)
    return found


def extract_majors(text: str, valid_names: set[str], valid_classes: set[str]) -> list[str]:
    """抽枚举清单，并用真实专业名校验每个 token。

    两条路径：①「…专业有：A、B、C」冒号/包括/有引导（原有）；
    ②「“A”和“B”专业不予录取」引号前置（G-23s，2026-12-08 补）。
    两者都按**真实专业名**校验，且引号路径额外排除「除X外」与「谨慎报X」。
    """
    found: list[str] = []
    for pair in INTRO.findall(text):
        chunk = next((p for p in pair if p), "")
        chunk = STOP.split(chunk)[0]
        if not chunk:
            continue
        for tok in SPLIT.split(chunk):
            tok = _clean_major(tok)
            if _valid_major(tok, valid_names, valid_classes) and tok not in found:
                found.append(tok)
    for tok in extract_quoted_majors(text, valid_names, valid_classes):
        if tok not in found:
            found.append(tok)
    return found


def _height_majors(text: str, anchor: int, names: set[str], classes: set[str]) -> list[str]:
    """身高条款没有「专业：…」引导，专业名在「身高」之前的「X专业」里。"""
    out: list[str] = []
    for m in re.finditer(r"([^，。；：]{2,40}?)专业", text[:anchor]):
        raw = m.group(1)
        # 「第十四条体检及部分专业的特殊要求1.报考表演（服装表演）」：
        # 只取最后一个「报考」之后的部分，剥掉章节序号。
        raw = raw.rsplit("报考", 1)[-1]
        raw = re.sub(r"^[\d\.、,，]+", "", raw)
        for part in SPLIT.split(raw):
            tok = _clean_major(part)
            if _valid_major(tok, names, classes) and tok not in out:
                out.append(tok)
    return out


# G-11e：言语/听力/嗅觉类硬限制。只认**明确否定**（不招收/不予录取/不得报考…），
# 「不宜就读」是国家标准的 advice 措辞，已在 ref_physical_rule 里，不重复入库。
_SPEECH_WORDS = re.compile(r"口吃|发音系统疾病|发音障碍|嗅觉迟钝|言语障碍")
_HEARING_WORDS = re.compile(r"影响听力|听力障碍|听力异常")


def _before_majors(text: str, anchor: int, names: set[str],
                   classes: set[str], window: int = 60) -> list[str]:
    """找障碍词**之前**的「X专业」—— G-11e 条款的语序是「英语专业不招收…」。

    `extract_majors()` 只认「…专业有：A、B」枚举与引号前置，覆盖不了这种
    专业在条件前面的写法。这里复用 `_height_majors` 的「位置向左看」思路，
    并用真实专业名校验，**一个都认不出就返回空**（宁可漏报，绝不误杀）。
    """
    out: list[str] = []
    start = max(0, anchor - window)
    # ★ 不能从固定窗口中间直接开切：实测「增材制造技术」被截成「材制造技术」、
    #   「城市轨道交通运营管理」被截成「市轨道交通运营管理」，截出来的
    #   残缺名靠 `any(tok in n)` 的子串兜底仍会被判有效 → 落成一条永远匹配不到
    #   真专业的死规则（G-23t 抽检 10 条里 4 条中招）。
    #   窗口起点先向前对齐到最近句读边界，宁可少看一句，不从专名中间下刀。
    boundary = max(text.rfind(ch, start, anchor) for ch in "。；;")
    if boundary > start:
        start = boundary + 1
    left = text[start:anchor]
    # 捕获上限原来是 30 字：一段 15 个专业用「、」连写时整段 100+ 字，
    # 正则只能咬住最后 30 字 → 第一个专业必被截头（「生物制药技术」→「物制药技术」）。
    # 放宽到 240 字，逐项交给 SPLIT + _valid_major 校验。
    for m in re.finditer(r"([^，。；：]{2,240}?)专业", left):
        raw = m.group(1).rsplit("报考", 1)[-1]
        raw = re.sub(r"^[\d\.、,，]+", "", raw)
        for part in SPLIT.split(raw):
            tok = _clean_major(part)
            if _valid_major(tok, names, classes) and tok not in out:
                out.append(tok)
    return out


# ★ G-23t（2026-12-13）：正向**要求式**色觉限制。
#   章程里最常见的写法不是「色盲不予录取」，而是「X专业报考条件：无色盲色弱」
#   「护理和学前教育专业要求体检无色盲、色弱」「报读A、B专业的考生…无色盲色弱」。
#   旧抽取器的 `keys = condition_keys(text) if has_neg else []` 要求**必须有否定词**，
#   这类正向要求一条都进不来 —— 实测 207 条此类条款涉及 185 校，
#   其中 174 校完全没有结构化规则（色盲考生在这些校的专业上被静默放行）。
#
#   为什么只认「有明确专业名」的：裸的「五官端正，无斜视，无色盲色弱」是全校
#   一般体检要求，把它做成全校硬限会把所有专业都降级（误杀），不符合「宁可漏，
#   绝不误杀」。`_before_majors()` 一个专业名都认不出就返回空，这里直接放弃。
_POS_COLOR = re.compile(
    r"无色盲|无色弱|无色觉|不得有(?:色盲|色弱|色觉)|不能准确识别.{0,30}颜色"
)


def positive_color_rules(text: str, names: set[str],
                         classes: set[str]) -> list[dict]:
    """正向要求式色觉限制：专业名在条件**前面**，没有否定词。

    只在 `has_neg == False` 时调用 —— 有否定词的走 G-23c 老路径，避免重复落库。
    """
    m = _POS_COLOR.search(text)
    if not m or NEG.search(text):
        return []
    # 正向要求式的枚举清单可能很长（实测 13 个专业/120+ 字），60 字窗口
    # 会把清单头部截掉；这里放宽到 240 字，起点仍由 _before_majors 对齐句读。
    majors = _before_majors(text, m.start(), names, classes, window=240)
    if not majors:
        return []
    if re.search(r"不能准确识别.{0,30}颜色", text):
        keys = ["color_recognition"]
    else:
        keys = []
        if "色盲" in text:
            keys.append("color_blind")
        if "色弱" in text:
            keys.append("color_weak")
    return [{"key": k, "severity": "major", "majors": majors} for k in keys]


def _hepa_majors(text: str, names: set[str], classes: set[str]) -> list[str]:
    """找「表面抗原携带者」前后最近的专业名。

    章程写法有两种：「学前教育专业对…携带者不予录取」与
    「…携带者，我校烹饪工艺与营养专业不予录取」。用正则一次性捕获会
    贪婪到章节标题（如「第二十三条各」），所以按出现位置向左右各看 60 字，
    取最近的「X专业」并用真实专业名校验。
    """
    out: list[str] = []
    for m in re.finditer("表面抗原携带者", text):
        left = text[max(0, m.start() - 60):m.start()]
        matches = list(re.finditer(r"([^，。；：]{2,20})专业", left))
        if matches:
            tok = _clean_major(matches[-1].group(1))
            if _valid_major(tok, names, classes) and tok not in out:
                out.append(tok)
        right = text[m.end():m.end() + 60]
        mm = re.search(r"([^，。；：]{2,20})专业", right)
        if mm:
            tok = _clean_major(mm.group(1))
            if _valid_major(tok, names, classes) and tok not in out:
                out.append(tok)
    return out


def _cm(value: str, unit: str) -> float:
    n = float(value)
    return n * 100.0 if unit.lower() in ("米", "m") else n


def noncolor_rules(text: str, names: set[str], classes: set[str],
                   has_neg: bool = True) -> list[dict]:
    """G-23r：只抽能落到现有体检条件键上的校级非色觉限制。

    返回 [{key, severity, majors, threshold_min, threshold_max}]。
    「原则上不予录取」进 warn，不做 block（踩坑 #61：放宽表述不能当硬限）。
    """
    out: list[dict] = []
    # 没有明确否定词、只有「要求身高…」这种正面要求时，只给 warn 不给 block。
    # 它仍是有价值的信息，但不能把「要求」当成「不符合就一定退档」。
    soft = "原则上" in text or not has_neg
    severity = "advice" if soft else "major"

    # --- 身高：男/女分别存，阈值统一用厘米 ---
    for rx, key in ((HEIGHT_MALE, "height_male"), (HEIGHT_FEMALE, "height_female")):
        m = rx.search(text)
        if not m:
            continue
        majors = _height_majors(text, m.start(), names, classes)
        if not majors:
            continue
        lo = _cm(m.group(1), m.group(2))
        hi = _cm(m.group(3), m.group(4)) if m.group(3) and m.group(4) else None
        out.append({"key": key, "severity": severity, "majors": majors,
                    "threshold_min": lo, "threshold_max": hi})

    # --- 裸眼视力：阈值 4.8 / 5.0 与国标 condition_key 对齐 ---
    m = VISION_LOW.search(text)
    if m:
        v = float(m.group(1))
        key = "naked_eye_48" if v <= 4.8 else "naked_eye_50"
        majors = extract_majors(text, names, classes)
        if majors:
            out.append({"key": key, "severity": severity, "majors": majors,
                        "threshold_min": v, "threshold_max": None})

    # --- 乙肝表面抗原携带者：必须直接说出携带者 + 不予录取 ---
    if has_neg and "表面抗原携带者" in text:
        majors = _hepa_majors(text, names, classes)
        if majors:
            out.append({"key": "hepatitis_surface_antigen", "severity": "major",
                        "majors": majors, "threshold_min": None, "threshold_max": None})

    # --- G-11e：口吃/发音/听力/嗅觉/言语障碍的校级硬限 ---
    #    语言类障碍在国标 III-8（speech_facial）、听力类在 III-7（hearing_loss），
    #    都是 advice。学校若明确写「不招收」，就是校级加严 → major。
    #    ★ 必须能绑定到本校真实专业才落库：认不出专业就是「判不出作用域」，
    #      按铁律不落任何硬约束（宁可漏报，绝不误杀）。
    if has_neg:
        seen: set[tuple[str, tuple[str, ...]]] = set()
        for words, key in ((_SPEECH_WORDS, "speech_facial"),
                           (_HEARING_WORDS, "hearing_loss")):
            for m in words.finditer(text):
                majors = extract_majors(text, names, classes)
                if not majors:
                    majors = _before_majors(text, m.start(), names, classes)
                if not majors:
                    continue
                sig = (key, tuple(majors))
                if sig in seen:
                    continue
                seen.add(sig)
                out.append({"key": key, "severity": "major", "majors": majors,
                            "threshold_min": None, "threshold_max": None})
    return out


def build_rows(con: sqlite3.Connection) -> tuple[list[tuple], dict]:
    # 用全年份专业名校验：老章程里的专业可能 2026 已停招，但仍应算真实专业。
    names: set[str] = set()
    for r in con.execute("SELECT DISTINCT enroll_name, base_name FROM core_program"):
        for v in r:
            if v:
                names.add(re.sub(r"\s+", "", v))
    classes = {n[:-1] for n in names if n.endswith("类")}

    rows, stat = [], {}
    q = """SELECT cc.clause_id, sc.school_id, sc.school_name, sc.year, cc.value
             FROM charter_clause cc
             JOIN school_charter sc ON sc.charter_id = cc.charter_id
            WHERE cc.category='physical' AND cc.operator='restrict'"""
    for clause_id, school_id, _sname, year, value in con.execute(q):
        text = re.sub(r"\s+", "", str(value or ""))
        has_neg = bool(NEG.search(text))

        # G-23c：色觉专项清单（已有口径，不动）
        keys = condition_keys(text) if has_neg else []
        if keys:
            stat["色觉否定"] = stat.get("色觉否定", 0) + 1
            majors = extract_majors(text, names, classes)
            if majors:
                stat["抽出真实专业"] = stat.get("抽出真实专业", 0) + 1
                for key in keys:
                    rows.append((f"S-{school_id}-{key}-{clause_id}", school_id, int(year),
                                 key, "major", "|".join(majors), None, None,
                                 int(clause_id), str(value), "charter"))

        # G-23t：正向要求式色觉限制（无色盲色弱，专业名在条件前）。
        #   ★ 必须在下面的 `continue` **之前**：这类条款没有否定词，
        #     走到那里会被整条跳过。
        if not has_neg:
            for r in positive_color_rules(text, names, classes):
                stat[f"G23t-{r['key']}"] = stat.get(f"G23t-{r['key']}", 0) + 1
                rows.append((f"S-{school_id}-{r['key']}-{clause_id}", school_id, int(year),
                             r["key"], r["severity"], "|".join(r["majors"]),
                             None, None, int(clause_id), str(value), "charter"))

        # G-23r：非色觉专项（身高/视力/乙肝表面抗原）
        if not (has_neg or REQUIRE.search(text)):
            continue
        for r in noncolor_rules(text, names, classes, has_neg):
            stat[f"G23r-{r['key']}"] = stat.get(f"G23r-{r['key']}", 0) + 1
            rows.append((f"S-{school_id}-{r['key']}-{clause_id}", school_id, int(year),
                         r["key"], r["severity"], "|".join(r["majors"]),
                         r["threshold_min"], r["threshold_max"],
                         int(clause_id), str(value), "charter"))
    return rows, stat


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="G-23c 校级体检限制结构化抽取")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)

    con = sqlite3.connect(a.db)
    try:
        ddl = segment("G23C")
        assert_scoped(ddl, allowed=set())
        rows, stat = build_rows(con)
        print("抽取统计:", stat)
        print(f"生成规则 {len(rows)} 条，覆盖学校 "
              f"{len({r[1] for r in rows})} 所")

        if not a.apply:
            print("预演：--apply 才写库")
            return 0

        con.executescript(ddl)
        # 老库字段升级：CREATE IF NOT EXISTS 不会给已存在的表补列。
        cols = {r[1] for r in con.execute("PRAGMA table_info(school_physical_rule)")}
        if "threshold_min" not in cols:
            con.execute("ALTER TABLE school_physical_rule ADD COLUMN threshold_min REAL")
        if "threshold_max" not in cols:
            con.execute("ALTER TABLE school_physical_rule ADD COLUMN threshold_max REAL")
        con.commit()
        con.execute("DELETE FROM school_physical_rule")
        con.executemany(
            """INSERT INTO school_physical_rule
               (rule_id,school_id,charter_year,condition_key,severity,
                major_list,threshold_min,threshold_max,clause_id,raw_text,source)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""", rows)
        con.commit()
        print("已写库:", con.execute("SELECT COUNT(*) FROM school_physical_rule").fetchone()[0])
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
