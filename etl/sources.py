"""原始数据源读取器。每个函数只负责「把文件变成 dict 列表」，不做任何业务判断。"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import unicodedata
from collections import Counter
from pathlib import Path

import xlrd
import openpyxl
from pypdf import PdfReader

from .normalize import strip_school_suffix, to_halfwidth

ROOT = Path(__file__).resolve().parent.parent


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------- 教育部名录
def read_moe_schools(path: Path) -> list[dict]:
    """全国普通高等学校名单：序号/学校名称/学校标识码/主管部门/所在地/办学层次/备注"""
    wb = xlrd.open_workbook(str(path))
    sh = wb.sheet_by_index(0)
    out = []
    for i in range(sh.nrows):
        name = str(sh.cell_value(i, 1)).strip()
        code = str(sh.cell_value(i, 2)).strip()
        if not name or not re.fullmatch(r"\d{6,}\.?\d*", code):
            continue  # 省份分组行、标题行
        code = code.split(".")[0]
        out.append({
            "name": name,
            "moe_code": code,
            "authority": str(sh.cell_value(i, 3)).strip(),
            "location": str(sh.cell_value(i, 4)).strip(),
            "level": str(sh.cell_value(i, 5)).strip(),
            "remark": str(sh.cell_value(i, 6)).strip(),
        })
    return out


# ---------------------------------------------------------------- 层次名单
def read_tier_lists(path: Path) -> dict[str, set[str]]:
    """高校层次名单.xlsx：985工程 / 211工程 / 一流大学建设高校 / 一流学科建设高校"""
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    out: dict[str, set[str]] = {}
    for ws in wb.worksheets:
        names = set()
        for row in ws.iter_rows(min_row=2, values_only=True):
            if row and row[0]:
                names.add(to_halfwidth(str(row[0])).strip())
        out[ws.title] = names
    wb.close()
    return out


# ---------------------------------------------------------------- 2026 投档线
def read_zj_tdx_xls(path: Path) -> list[dict]:
    """浙江省普通高校招生普通类第X段平行投档分数线表.xls
    列：学校代号 / 学校名称 / 专业代号 / 专业名称 / 计划数 / 分数线 / 位次
    """
    wb = xlrd.open_workbook(str(path))
    sh = wb.sheet_by_index(0)
    out = []
    for i in range(1, sh.nrows):
        school = str(sh.cell_value(i, 1)).strip()
        major = str(sh.cell_value(i, 3)).strip()
        if not school or not major or school.startswith("注"):
            continue
        out.append({
            "school_code": str(sh.cell_value(i, 0)).strip(),
            "school_name": school,
            "major_code": str(sh.cell_value(i, 2)).strip(),
            "major_name": major,
            "plan": _num(sh.cell_value(i, 4)),
            "score": _num(sh.cell_value(i, 5)),
            "rank": _num(sh.cell_value(i, 6)),
        })
    return out


# ---------------------------------------------------------------- 2025 合并版
def read_2025_merged(path: Path) -> list[dict]:
    """合并版 xlsx，比 2026 的 xls 多出 主管部门/所在地/办学层次/备注 四列。"""
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb["Sheet1"]
    out = []
    for row in ws.iter_rows(min_row=2, values_only=True):
        if not row or len(row) < 11:
            continue
        school, major = row[1], row[7]
        if not school or not major:
            continue
        out.append({
            "school_code": str(row[0] or "").strip(),
            "school_name": str(school).strip(),
            "authority": str(row[2] or "").strip(),
            "location": str(row[3] or "").strip(),
            "level": str(row[4] or "").strip(),
            "remark": str(row[5] or "").strip(),
            "major_code": str(row[6] or "").strip(),
            "major_name": str(major).strip(),
            "plan": _num(row[8]),
            "score": _num(row[9]),
            "rank": _num(row[10]),
        })
    wb.close()
    return out


# ---------------------------------------------------------------- 历史库
def read_legacy_db(path: Path) -> list[dict]:
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        "SELECT year, batch, school_code, school_name, major_code, major_name,"
        " enrollment_plan, score_line, rank_position FROM admission_records"
    ).fetchall()
    con.close()
    return [{
        "year": int(r["year"]),
        "batch": r["batch"],
        "school_code": (r["school_code"] or "").strip(),
        "school_name": (r["school_name"] or "").strip(),
        "major_code": (r["major_code"] or "").strip(),
        "major_name": (r["major_name"] or "").strip(),
        "plan": _num(r["enrollment_plan"]),
        "score": _num(r["score_line"]),
        "rank": _num(r["rank_position"]),
    } for r in rows]


# ---------------------------------------------------------------- 一分一段 PDF
# 最高分段有两种官方排版：
#   2023–2026: "693↑ 392"        ← 只有累计人数，无单分人数
#   2021:      "687↑ 331 331"    ← 分数↑ + 人数 + 累计人数（三列）
# 原先只认两列，2021 的最高分段被整行丢弃，位次顶端少 331 人。
_UP3 = re.compile(r"^(\d{3})\s*[↑]\s+(\d+)\s+(\d+)$")
_UP2 = re.compile(r"^(\d{3})\s*[↑]\s*(\d+)$")
_TRIPLE = re.compile(r"^(\d{3})\s+(\d+)\s+(\d+)$")


def read_score_rank_pdf(path: Path, year: int) -> list[dict]:
    """成绩分数段表 PDF：总分 / 人数 / 累计人数。最高分段形如 '693↑ 392'（无单分人数）。"""
    reader = PdfReader(str(path))
    out, seen = [], set()
    for page in reader.pages:
        for line in (page.extract_text() or "").splitlines():
            line = line.strip()
            m = _UP3.match(line)
            if m:
                score, cnt, cum = (int(g) for g in m.groups())
                if score not in seen:
                    seen.add(score)
                    out.append({"year": year, "score": score, "count": cnt, "cumulative": cum})
                continue
            m = _UP2.match(line)
            if m:
                score, cum = int(m.group(1)), int(m.group(2))
                if score not in seen:
                    seen.add(score)
                    out.append({"year": year, "score": score, "count": None, "cumulative": cum})
                continue
            m = _TRIPLE.match(line)
            if m:
                score, cnt, cum = (int(g) for g in m.groups())
                if 100 <= score <= 750 and score not in seen:
                    seen.add(score)
                    out.append({"year": year, "score": score, "count": cnt, "cumulative": cum})
    out.sort(key=lambda r: -r["score"])
    return out


def read_score_rank_doc_txt(path: Path, year: int) -> list[dict]:
    """Word 导出的成绩分数段表：表格按单元格逐行展开，每 3 行一组。

    2022 官方源是 .doc（学信网转载考试院原件），本机用 Word COM 转 txt
    后形如::

        分数 / 人数 / 累计人数 / 687↑ / 301 / 301 / 686 / 50 / 351 ...

    页眉标题等非数字行直接跳过，数字行按三元组消费。
    """
    text = path.read_text(encoding="utf-8-sig", errors="ignore")
    cells = []
    for line in text.splitlines():
        s = line.strip().lstrip("\ufeff")
        if re.fullmatch(r"\d{2,3}↑?", s) or re.fullmatch(r"\d+", s):
            cells.append(s)
    out, seen = [], set()
    i = 0
    while i + 2 < len(cells):
        s, cnt_s, cum_s = cells[i], cells[i + 1], cells[i + 2]
        m = re.fullmatch(r"(\d{2,3})(↑?)", s)
        if not m or not cnt_s.isdigit() or not cum_s.isdigit():
            i += 1
            continue
        score = int(m.group(1))
        if not (100 <= score <= 750):
            i += 1
            continue
        if score not in seen:
            seen.add(score)
            out.append({"year": year, "score": score,
                        "count": int(cnt_s), "cumulative": int(cum_s)})
        i += 3
    out.sort(key=lambda r: -r["score"])
    return out


def _num(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v) if float(v) == int(v) else float(v)
    s = str(v).strip()
    if not s:
        return None
    try:
        f = float(s)
        return int(f) if f == int(f) else f
    except ValueError:
        return None


# ================================================================
# 《浙江省普通高校招生投档及专业录取情况》PDF 读取器
# ================================================================
#
# 这套书 2023/2024/2025 三册是本项目最关键的补充数据源：官方 xls 只公布
# 「计划数 + 投档最低分 + 位次」，而这本书额外给出 **平均分** 与 **学制**，
# 并且把一段、二段两次投档放在同一行。
#
# 但这本书没有「录取人数」，它的「录取人数」栏按第 5 页考生须知原文是
# 「即执行计划数」——这是全项目最重要的口径修正，见 docs/架构设计/05。
#
# 引擎选择（实测三档，差 30 倍）：
#   pdfplumber  每页 4~7 秒，且必须自己按字符坐标切列（1176 页 ≈ 1.5 小时）
#   pypdf       每页 1.3 秒，值已按列排好，但长专业名会被折成两行
#   pypdfium2   每页 0.044 秒，值与列对齐更好，长名也不折行   ← 采用
# 表格框线在文本层重建时保留了列序，所以坐标切列在这里是纯粹的浪费。

# 表头栏位文字（逐字竖排打印，靠它判断「本页属于哪类表」）
_HDR_SEL = "选考科目"
_HDR_KIND = "科类(方向)"        # 艺术类独有


def _pdfium_lines(path: Path):
    """逐页取文本行，返回 (页码, 原文行)。用 pypdfium2，快一个量级。"""
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(str(path))
    try:
        for i in range(len(pdf)):
            tp = pdf[i].get_textpage()
            for line in tp.get_text_range().split("\r\n"):
                if line.strip():
                    yield i + 1, line
    finally:
        pdf.close()


# 院校行：`0004 浙江师范大学(浙江·金华)`；2024 册有断行，代码与校名分两行
_SCHOOL_LINE = re.compile(r"^(\d{4})\s+(\S.*)$")
_SCHOOL_CODE_ONLY = re.compile(r"^(\d{4})$")
_SCHOOL_TAIL = re.compile(r"^(.*?)\((.*?)\)$")

# 数值行尾部：一串空格分隔的整数
_TAIL_NUMS = re.compile(r"^(.+?)\s+((?:\d+\s+)*\d+)$")

# 页眉/页脚/表头噪声（NFKC 后）
_NOISE = (
    "院校代码", "名称、所在地", "选考科目", "范围要求", "一段", "二段",
    "录取", "人数", "学制", "平均", "最低", "位次", "年浙江省", "浙江省普通高校",
    "科类(", "综合", "分)",
)


def _is_noise(s: str) -> bool:
    if not s or len(s) > 40:
        return False
    return any(k in s for k in _NOISE)


def _section_of(line: str) -> str | None:
    """页眉/页脚里识别章节；返回 None 表示本行不改变章节。

    关键词必须写宽。这里曾经只认「普通类平行投档」四个字连写，而实际页眉
    印的是「普通类平行志愿投档录取情况」——少一个「志愿」，匹配失败，
    `section` 于是**继续沿用上一章**的「提前」。后果是平行投档章节开头几页
    （院校代码最小的浙大 0001、浙工大 0003、浙师大 0004、宁大 0005、
    中国美院 0007）被整片标成提前批，再经 `_disambiguate` 的「提前批库里
    必无记录」分支走 INSERT，在库里多出 396 条与一段完全同分同位次的
    假提前批记录（G-06 排查发现，见 `etl/fix_pre_batch_dup.py`）。

    教训：章节判定的容错方向要偏「宁可认不出也不认错」——认不出只是少一批
    数据，认错会静默生成重复记录。所以下面同时要求「普通类」在场，
    避免正文里偶然出现的「提前」「平行」字样翻转章节。
    """
    if "录取情况" not in line:
        return None
    if "艺术类" in line:
        return "艺术"
    if "体育类" in line:
        return "体育"
    if "普通类" not in line:
        return None
    if "提前" in line:
        return "提前"
    if "平行" in line:
        return "平行"
    return None


def read_admit_detail_pdf(path: Path, year: int) -> tuple[list[dict], dict]:
    """解析单册《投档及专业录取情况》，只取普通类章节。

    返回 (rows, stats)。rows 每条形如::

        {'page': 13, 'school_code': '0004', 'school_name': '浙江师范大学',
         'school_place': '浙江·金华', 'major_name': '理科试验班类(数学)',
         'subject_raw': '物理 & 化学', 'admit': 39, 'duration': 4,
         'avg_score': 637, 's1_min': 630, 's1_rank': 23215,
         's2_min': None, 's2_rank': None, 'batch': '一段', 'section': '平行'}

    艺术类/体育类整章跳过：位次带科类前缀（B-00020 之类）且分数是综合分，
    与普通类不可比，混进来会污染位次换算。
    """
    stats = Counter()
    rows: list[dict] = []
    cur_school: dict | None = None
    pending_code: str | None = None   # 2024 册的「代码独占一行」
    pending_major: str | None = None  # 专业名折行的前半截，等下一行拼合
    section = ""                      # 本页表种：提前 / 平行
    prev: str | None = None           # 上一行文本，判断选择性继承选考栏
    year_found = None

    for pgno, raw in _pdfium_lines(path):
        line = unicodedata.normalize("NFKC", raw).strip()
        if not line:
            continue
        stats["lines"] += 1

        sec = _section_of(line)
        if sec:
            section = sec
            pending_major = None
            if sec in ("艺术", "体育"):
                stats[f"skip_{sec}"] += 1
            continue
        if section in ("艺术", "体育"):
            continue

        # 年份自检：确认解析的是对的那一册
        if year_found is None:
            m = re.search(r"(20\d{2})\s*年浙江省普通高校招生", line)
            if m:
                year_found = int(m.group(1))

        if _is_noise(line):
            continue

        # 页眉表头碎片：丢弃。必须在折行拼合之前拦，否则会被攒进 pending_major
        if _is_header_frag(line):
            stats["header_frag"] = stats.get("header_frag", 0) + 1
            continue

        # --- 院校行（4 位代码 + 校名 + 所在地） ---
        m = _SCHOOL_LINE.match(line)
        if m and not _TAIL_NUMS.match(line):
            code, rest = m.group(1), m.group(2)
            name, place = rest, ""
            t = _SCHOOL_TAIL.match(rest)
            if t:
                name, place = t.group(1).strip(), t.group(2).strip()
            cur_school = {"school_code": code, "school_name": name, "school_place": place}
            pending_code = None
            pending_major = None      # 换校了，丢弃未拼合的残片
            prev = line
            continue
        m = _SCHOOL_CODE_ONLY.match(line)
        if m:
            pending_code = m.group(1)
            prev = line
            continue

        # 折行拼合：真正的专业名在前几行，本行只有尾巴。
        # 必须在**解析前**拼好，否则 `_parse_value_row` 会先把
        # `物理 & 化学` 当专业名切走，拼出来就是 `…给排水工程师)物理&`。
        if pending_major:
            # 拼接后才剥离表头残字：`学`+`机械设计…` → `机械设计…`。
            # 只在拼接路径剥，正常行不碰，否则会把 `学前教育` 剥成 `前教育`。
            line = _strip_header_prefix(_tidy_name(pending_major)) + line
            pending_major = None

        parsed = _parse_value_row(line, cur_school)
        if parsed is None:
            # 校名在代码行的下一行（2024 册断行）
            if pending_code and len(line) <= 40 and not line[0].isdigit():
                name, place = line, ""
                t = _SCHOOL_TAIL.match(line)
                if t:
                    name, place = t.group(1).strip(), t.group(2).strip()
                cur_school = {"school_code": pending_code, "school_name": name,
                              "school_place": place}
                pending_code = None
                stats["school_broken"] += 1
            else:
                # 专业名折行：这一行没有数字，是下一行专业名的前半截
                # 例）`建筑环境与能源应用工程(全国人防通风空调与给排水工`
                #     `程师)`
                #     `物理 & 化学 1 4 613 613 038222`
                if line and not line[0].isdigit() and len(line) <= 60 \
                        and not _TAIL_NUMS.match(line):
                    # 孤立的 `学` 是「学制」被拆行的首字，不是专业名的一部分。
                    # 它一旦进 pending_major 就会拼出 `学轮机工程`。
                    # 这里直接丢弃：真实的、以「学」开头的专业名（学前教育）
                    # 不会单独占一行且后面紧跟半个专业名。
                    if line != "学":
                        pending_major = (pending_major or "") + line
                    stats["major_wrap"] = stats.get("major_wrap", 0) + 1
                    prev = line
                    continue
                stats["unparsed"] += 1
                if stats["unparsed"] <= 30:
                    stats.setdefault("_samples", []).append((pgno, line))
            prev = line
            continue

        if parsed.get("_bad"):
            stats["bad_nums"] += 1
            prev = line
            continue
        if cur_school is None:
            stats["orphan"] += 1
            prev = line
            continue

        # 选考栏为空时继承上一行（同院校连续同要求时书上会省略）
        if not parsed["subject_raw"] and prev:
            pv = _parse_value_row(prev, cur_school)
            if pv and pv.get("subject_raw"):
                parsed["subject_raw"] = pv["subject_raw"]

        rows.append({"page": pgno, "section": section, **parsed})
        prev = line

    if year_found and year_found != year:
        raise ValueError(f"{path.name}: 期望 {year} 年，实际解析到 {year_found} 年")

    seg1_line = SEG1_LINE.get(year)

    # 批次判定：**章节优先**，段位兜底。
    #
    # `batch` 的取值域是 一段/二段/提前批/征求（见 schema.sql 的 admit_plan 注释），
    # 提前批与平行批是互斥的招生通道，必须分开存：同一专业会在两条通道各投一次，
    # 分数差极大（2023 浙师大小学教育 提前 643/16867 vs 平行 598/54449）。
    # 早先这里只按「有没有一段位次」推断，把提前批也标成了一段，
    # 结果提前批的分数覆盖掉平行批的记录，是数据损坏的直接来源。
    #
    # ★ G-03f 段线守卫：`_parse_value_row` 遇到「只印一列分数」的行时把这列
    #   记为 s1（一段）。但对只招二段的专业（专科、二段线附近的院校），
    #   这一列其实是**二段投档分**，书上根本没有一段列。一段投档分不可能
    #   低于一段线；低于就把值移回 s2，并按二段处理。
    #   实测 2023–2025 的 14,516 条假一段里，14,447 条低于当年一段线。
    for r in rows:
        if r["section"] == "提前":
            r["batch"] = "提前批"
            continue
        if demote_seg1_below_line(r, seg1_line):
            stats["seg1_to_seg2"] = stats.get("seg1_to_seg2", 0) + 1
        r["batch"] = "一段" if (r["s1_rank"] is not None or r["s1_min"] is not None) else "二段"
    out = dict(stats)
    out.pop("_samples", None)
    out["year"] = year
    out["rows"] = len(rows)
    return rows, out


# 学制列的非常规写法。绝大多数行学制是纯数字（4、3、3+2），
# 但长学制医学专业印的是 `八年医` / `九年医` / `七年医`（末尾带一个「医」字）。
# 这类行的原文形如：
#   医学试验班(竺可桢学院巴德年医学班) 物理 & 化学 29 八年医 688 685 858
# 因为 _TAIL_NUMS 只认整数，会把 `…物理 & 化学 29 八年医` 整段当头部，
# 再被专业名/选考切分正则切成专业名 `物理&`、选考 `化学`，彻底错位。
# 解决：先把学制词从行里抠出来，剩下的再按纯数字处理。
_YEAR_WORD = re.compile(r"\s+([七八九]年医|[一二三四五六七八九十\d]+\s*年制?)\s+")


_CN_NUM = {"一": 1, "二": 2, "三": 3, "四": 4,
           "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _dur_to_int(word: str) -> int | None:
    """`八年医`→8、`五年制`→5、`4年`→4、`3年制`→3。"""
    m = re.search(r"[一二三四五六七八九]|\d+", word)
    if not m:
        return None
    tok = m.group(0)
    return _CN_NUM.get(tok) or int(tok)


# 页眉表头的碎片。PDF 文本层把横排表头按列拆成了「一列一段」的残行，
# 每页顶部都会重印一次：
#   名称、所在地 / 选考科目 / 范围要求 / 录 取 人 数 / 学 制 / 平 均 分 /
#   最 低 分 / 位 次
# 单字碎片（`录`、`取`、`人`、`数` ……）会被折行拼合逻辑当成专业名的前半截
# 攒起来，最终产出 `录取人数学制平均分最低分位次最低分位次政治学、…`
# 这类脏行（三册共 850 行）。必须在这里直接丢弃。
_HEADER_WORDS = {
    "名称、所在地", "选考科目", "范围要求", "选考科目范围要求",
    "录取人数", "学制", "平均分", "最低分", "位次", "专业名称", "院校名称",
    "一段", "二段", "最低分位次", "最低分位次最低分位次",
}
# 只收「单独成行时绝不可能是专业名」的字：录/取/人/数/制/平/均/分/最/低/位/次
# 刻意**排除** 学、名、称、所、在、地、选、考、科、目、范、围、要、求
# ——它们能组成「数学」「地名」等真实专业名片段。
_HEADER_CHARS = set("录取人数制平均分最低位次")


def _is_header_frag(line: str) -> bool:
    """是否是页眉表头的碎片（整词或单字）。

    判据要保守：宁可漏拦几个碎片（会被拼合逻辑接成怪名，只是少一条数据），
    也不能把真实专业名的前半截丢掉（会让整条专业错位）。
    `数学` 这种由 `数`+`学` 组成的词就是反例，所以 `学` 不在字集里。
    漏掉的 `学` 由 `_strip_header_prefix` 在拼合后兜底剥掉。
    """
    if line in _HEADER_WORDS:
        return True
    if len(line) <= 3 and line and all(ch in _HEADER_CHARS for ch in line):
        return True
    return False


# 表头残渣的前缀。跨页表头拆行后 `学`（学制首字）会单独成行被攒进
# pending_major，拼出 `学机械设计制造及其自动化`。只剥这一个字：
# 它是唯一「几乎不会作为专业名首字、却又是表头词首字」的字。
# `最/低/位/次/平/均/分` 等其他表头字已在 _is_header_frag 里拦住。
_HEADER_PREFIX = re.compile(r"^学(?=.)")


def _strip_header_prefix(name: str) -> str:
    """剥掉专业名开头粘连的表头残字。剥完必须还剩 ≥2 字，否则不动。"""
    if not name:
        return name
    m = _HEADER_PREFIX.match(name)
    if m and len(name) - m.end() >= 2:
        return name[m.end():]
    return name


# 分数与位次的判别：浙江高考总分 750，专科最低投档也有 260+；位次可能低到 100 上下
# （浙大临床医学 5+3 一年才录十几人，最低位次 907）。因此单看数值大小在
# 750~1000 这一段会重叠，不能用「>=1000 才算位次」。
#
# 实际可用的判据是位置约束：尾部序列里，位次只能出现在分数的**后面**，
# 且同一行不会有两个连续位次。下面 _assign_tail 用状态机保证这一点：
# 分数之后若还有一个分数，前一个分数就当「位次为空的段分」处理，不会错判。
_SCORE_MAX = 750

# 一段线，必须与 build.CONTROL_LINES 一致。sources 不能反向 import build
# （build 已经 import 了本模块），所以在这里保留一份，并由单测守住一致性。
SEG1_LINE = {2023: 488, 2024: 492, 2025: 490}


def demote_seg1_below_line(row: dict, seg1_line: int | None) -> bool:
    """若行内唯一的分数低于一段线，把它从 s1 移到 s2 并改判二段。

    `_assign_tail` 遇到「只印一列分数」的行时把这列记为 s1（一段）。
    但对只招二段的专业（专科、二段线附近的院校），书上根本没有一段列，
    这一列其实是**二段投档分**。一段投档分不可能低于一段线；低于就说明
    段位判错了。实测 2023–2025 的 14,516 条假一段里，14,447 条低于当年一段线。

    只处理 s2 为空的行：s1/s2 并列的行是「一段未满转二段续投」，s1 为真一段。

    返回是否发生了降级（供调用方计数）。
    """
    s1 = row.get("s1_min")
    if (seg1_line is None or s1 is None or s1 >= seg1_line
            or row.get("s2_min") is not None):
        return False
    row["s2_min"] = s1
    row["s2_rank"] = row.get("s1_rank")
    row["s1_min"] = None
    row["s1_rank"] = None
    return True


def _assign_tail(d: dict, nums: list[int], has_duration: bool) -> None:
    """把尾部数字串按语义装进 录取数/学制/平均分/一段分/一段位次/二段分/二段位次。

    列顺序固定为：录取 [学制] 平均 一段分 一段位次 二段分 二段位次，
    其中任意一格为空则整格不打印，这是错位的根源。

    判据不是「数值大小」（位次可能小到 907），而是**位置与配对**：
      1. 第一个数字是录取数；有学制列时第二个是学制
      2. 之后按「分数 → 紧随其后的那个数才是位次」配对。
         一条记录的尾部只会是
             平均 [一段分 [一段位次]] [二段分 [二段位次]]
         所以读到一个分数后：
           · 下一个也是 <=750 → 当前这个分数所在的段「位次为空」，
             下一个分数进入下一段
           · 下一个 >750 → 它就是当前分数的位次
    """
    if not nums:
        return
    rest = list(nums)
    d["admit"] = rest.pop(0)
    if has_duration and rest:
        d["duration"] = rest.pop(0)
    if not rest:
        return

    # 平均分可能整列缺席，此时只剩「一段分」一项。
    # 平均分永远与至少一个段分同时出现，所以在「只有一个数且没有后续」时，
    # 这个数是段分而非平均分。
    if len(rest) == 1:
        d["s1_min"] = rest[0]
        d["s1_rank"] = None
        return

    d["avg_score"] = rest.pop(0)

    stage = 1                     # 当前解析的是哪一段
    pending_score = None          # 已读到但还没等到位次的分数
    for v in rest:
        if pending_score is None:
            pending_score = v
            continue
        if v <= _SCORE_MAX:
            # 连续两个分数：前一个是「本段投档分但位次为空」，后一个进入下一段
            d[f"s{stage}_min"] = pending_score
            d[f"s{stage}_rank"] = None
            stage = 2 if stage == 1 else stage
            pending_score = v
        else:                     # 位次
            d[f"s{stage}_min"] = pending_score
            d[f"s{stage}_rank"] = v
            pending_score = None
            stage = 2 if stage == 1 else stage
    if pending_score is not None:
        d[f"s{stage}_min"] = pending_score
        d[f"s{stage}_rank"] = None


def _parse_value_row(line: str, school: dict | None):
    """`理科试验班类(数学) 物理 & 化学 39 4 637 630 23215`

    尾部整数序列的语义（按列从左到右，缺列时整列不打印）：

    ==== ====================================================
    个数 含义
    ==== ====================================================
      8  录取数/学制/平均分/一段分/一段位次/二段分/二段位次
      7  上述 8 格缺一格：最常见是「一段位次空」（未投满），
         也可能是「学制空」。不能靠个数分辨，按数值语义判
      6  缺两格，如「一段分+一段位次都空」（一段完全未投出）
      5  录取数/学制/平均分/一段分/一段位次
      4  录取数/学制/平均分/一段分  ← 投档人数未满，位次栏空
      3  录取数/学制/一段分
      2  录取数/学制
    ==== ====================================================

    关键教训：**列缺席时数字个数仍然接近满额**，所以不能按「数了几个数」来定语义。
    2023 年 `国际金融 不限 60 3 494 488 486 176545` 是 7 个数，实为
    「一段分 488 / 一段位次空 / 二段分 486 / 二段位次 176545」，
    旧代码按「7 个数=全齐」硬映射，把 486 当位次、176545 当二段分，错位 4,018 条。
    """
    # 学制词的两种位置：
    #   a) 「录取数 八年医 平均分…」——录取数之后紧跟
    #   b) 「录取数 4年 平均分…」——带「年/年制」后缀
    dur_word = None
    work = line
    mw = _YEAR_WORD.search(work)
    if mw:
        dur_word = mw.group(1).replace(" ", "")
        work = work[:mw.start()] + " " + work[mw.end():]
    elif re.search(r"\s([七八九])年医\s", work):
        # 兜底：无前导空格边界时（行尾相接）再试一次
        mw = re.search(r"([七八九]年医)", work)
        if mw:
            dur_word = mw.group(1)
            work = work[:mw.start()] + " " + work[mw.end():]

    m = _TAIL_NUMS.match(work)
    if not m:
        return None
    head, nums = m.group(1).strip(), [int(x) for x in m.group(2).split()]
    if not (2 <= len(nums) <= 7):
        return {"_bad": True}
    if school is None:
        return None

    # 头部：专业名 + 选考要求。要求是「不限」或科目词组。
    # 折行拼合后可能出现 `…工程师)物理&`（原行内没有空格分隔），
    # 所以先尝试「以选考词结尾、且前面紧贴右括号」的切分。
    mm = re.match(r"^(.*?[)）\]])\s*(不限|物理\s*&\s*化学|物理\s*&\s*生物|"
                  r"化学\s*&\s*生物|物理|化学|生物|思想政治|历史|地理|技术)$", head)
    if not mm:
        mm = re.match(r"^(.*?)\s+(不限|[^ ]+(?:\s*[/&]\s*[^ ]+)*)$", head)
    if mm:
        major, subj = mm.group(1).strip(), mm.group(2).strip()
    else:
        major, subj = head, ""

    d = {"major_name": _tidy_name(major),
         "subject_raw": subj.replace(" ", ""),
         "school_code": school["school_code"], "school_name": school["school_name"],
         "school_place": school["school_place"],
         "admit": None, "duration": None, "avg_score": None,
         "s1_min": None, "s1_rank": None, "s2_min": None, "s2_rank": None}
    # 学制是数字时正常吃；是「八年医」这类词时已在上方剥离，
    # 这一列在 nums 里就不存在了，has_duration 要相应传 False。
    _assign_tail(d, nums, has_duration=(dur_word is None))
    if dur_word:
        d["duration"] = _dur_to_int(dur_word)

    return d


def _tidy_name(s: str) -> str:
    """压平专业名里的排版空格（`计 算 机 类` → `计算机类`）。"""
    if not s:
        return ""
    s = re.sub(r"([\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", r"\1", s)
    return re.sub(r"\s+", "", s)



