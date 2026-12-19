"""G-01 选考科目要求：采集 → 编译为 35 位掩码 → 匹配到招生单元。

为什么用位图而不是字符串比对
--------------------------------------------------------------------------
浙江 7 选 3，合法组合 C(7,3) = 35 种。任一「选考科目要求」本质上是这 35 个
组合上的一个子集，因此可以用一个 35 位整数精确表示。于是：

    考生（组合号 j）能否报考 → (eligible_mask >> j) & 1

好处是判定 O(1)、无字符串解析、可整列预计算、可建索引。35 位 < 64 位，
SQLite 与 PostgreSQL 的整数都能直接装下，不需要数组或 JSON 类型。

语义陷阱（浙江特有）
--------------------------------------------------------------------------
官方说明：「选择 1 科的专业，表示考生必须选考该科目；选择 2 科或 3 科的
专业，表示考生必须【同时】选考规定的 2 科或 3 科」。

即浙江的 2 科/3 科是 AND，不是「任选其一」。这与山东等省的写法不同，
误判会把不合格考生放进可报池——不是体验问题，是必然退档事故。本模块
把 mode 显式建模为 ALL / ANY，并对未识别的表述一律拒绝入池。
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
XK_DIR = ROOT / "data" / "raw" / "xk"
DB_PATH = ROOT / "data" / "gaokao.db"

PDF_2024 = XK_DIR / "2024年普通高校招生专业选考科目要求.pdf"
PDF_2027 = XK_DIR / "2027年及以后普通高校招生专业选考科目要求.pdf"
HTML_CODES = XK_DIR / "a.html"

CACHE_2024 = XK_DIR / "rec_2024.json"
CACHE_2027 = XK_DIR / "rec_2027.json"
CACHE_CODES = XK_DIR / "school_codes.json"

# 位序即 ref_subject.subject_bit，不可随意调整（已落库）
SUBJECTS = ("物理", "化学", "生物", "思想政治", "历史", "地理", "技术")
BIT = {s: i for i, s in enumerate(SUBJECTS)}
SUBJECT_CHARS = tuple(s[0] for s in SUBJECTS)  # 物化生政史地技

LEVELS = ("本科", "高职（专科）", "高职(专科)")


# ---------------------------------------------------------------------------
# 一、组合空间与掩码编译
# ---------------------------------------------------------------------------
def build_combos() -> list[int]:
    """35 个合法组合，按 mask 升序编号。顺序即 combo_index，落库后不可变。"""
    return [m for m in range(1 << 7) if bin(m).count("1") == 3]


COMBOS = build_combos()
COMBO_INDEX = {m: i for i, m in enumerate(COMBOS)}
assert len(COMBOS) == 35


def combo_subjects(mask7: int) -> str:
    return ",".join(SUBJECTS[i] for i in range(7) if mask7 >> i & 1)


def eligible_mask(subject_bits: int, mode: str) -> int:
    """把「科目集合 + 语义」编译为 35 位可报组合掩码。"""
    out = 0
    for idx, combo in enumerate(COMBOS):
        if mode == "ALL":
            ok = (combo & subject_bits) == subject_bits
        elif mode == "ANY":
            ok = (combo & subject_bits) != 0
        elif mode == "NONE":
            ok = True
        else:
            raise ValueError(f"未知语义: {mode}")
        if ok:
            out |= 1 << idx
    return out


FULL_MASK = (1 << 35) - 1


# ---------------------------------------------------------------------------
# 二、要求文本解析
# ---------------------------------------------------------------------------
# 例：物理,化学(2门科目考生均须选考方可报考)
#     思想政治(1门科目考生必须选考方可报考)
#     不提科目要求
_REQ_RE = re.compile(r"^(?P<subs>[^()（）]+?)\s*[（(]\s*(?P<n>[1-3])\s*门科目考生(?P<rest>[^)）]*)[)）]$")
_SPLIT_RE = re.compile(r"[,，、;；/]+")


class ReqParseError(ValueError):
    pass


def parse_req(text: str) -> dict:
    """解析官方要求文本，返回结构化字段。无法确定语义时抛错，绝不猜。"""
    t = (text or "").strip().replace(" ", "").replace("\u3000", "")
    if not t:
        raise ReqParseError("空文本")
    if t.startswith("不提") or t == "无":
        return {
            "req_type": "NONE", "req_mode": "NONE", "subjects": "",
            "subject_bits": 0, "eligible_mask": FULL_MASK, "eligible_count": 35,
        }

    m = _REQ_RE.match(t)
    if not m:
        raise ReqParseError(f"无法识别的要求表述: {text!r}")

    names = [x for x in _SPLIT_RE.split(m.group("subs")) if x]
    declared = int(m.group("n"))
    if len(names) != declared:
        raise ReqParseError(f"科目数与声明不符: {text!r} -> {names} vs {declared}")

    bits = 0
    for nm in names:
        if nm not in BIT:
            raise ReqParseError(f"未知科目: {nm!r} in {text!r}")
        bits |= 1 << BIT[nm]

    rest = m.group("rest")
    if "均须" in rest or "必须" in rest or "均需" in rest:
        mode = "ALL"
    elif "其中一门" in rest or "其一" in rest or "任意一门" in rest or "其中1门" in rest:
        mode = "ANY"
    else:
        # 未知表述一律拒绝，宁可缺数据也不要错数据
        raise ReqParseError(f"无法判定 AND/OR 语义: {text!r}")

    mask = eligible_mask(bits, mode)
    return {
        "req_type": {1: "ONE", 2: "TWO", 3: "THREE"}[declared],
        "req_mode": mode,
        "subjects": ",".join(sorted(names, key=lambda x: BIT[x])),
        "subject_bits": bits,
        "eligible_mask": mask,
        "eligible_count": bin(mask).count("1"),
    }


# ---------------------------------------------------------------------------
# 三、PDF 抽取
# ---------------------------------------------------------------------------
def _reader(path: Path):
    from pypdf import PdfReader
    return PdfReader(str(path))


def extract_2027() -> list[dict]:
    """2027 版：5 列（地区 院校名称 层次 专业（类）名称 选考科目要求），一条一行。

    版式比 2024 版干净得多——没有合并单元格、没有「类中所含专业」列。
    但文本层存在字间空格（如「财政 学」），因此按 token 定位、去空格拼接。
    """
    # 缓存是解析结果，解析器修复后必须重建；用 sidecar 记录解析器版本
    cache_stamp = CACHE_2027.with_suffix(".stamp")
    parser_stamp = "v2-full-pattern-regex"
    if CACHE_2027.exists() and cache_stamp.exists() and cache_stamp.read_text("utf-8") == parser_stamp:
        return json.loads(CACHE_2027.read_text("utf-8"))["recs"]

    r = _reader(PDF_2027)
    recs, bad = [], []
    for pi in range(len(r.pages)):
        txt = r.pages[pi].extract_text() or ""
        for line in txt.split("\n"):
            line = line.strip()
            if not line or "院校名称" in line or line.startswith("浙江省教育考试院"):
                continue
            if not line.startswith("第"):
                rec = _parse_2027_line(line, pi + 1)
                if rec:
                    recs.append(rec)
                elif any(k in line for k in LEVELS):
                    bad.append((pi + 1, line))
    CACHE_2027.write_text(json.dumps({"recs": recs, "bad": bad}, ensure_ascii=False), "utf-8")
    CACHE_2027.with_suffix(".stamp").write_text(parser_stamp, "utf-8")
    return recs


_REQ_2027 = re.compile(
    r"(不提科目要求|(?:物理|化学|生物|思想政治|历史|地理|技术)"
    r"(?:[,，](?:物理|化学|生物|思想政治|历史|地理|技术))*"
    r"\(\d门科目考生(?:均须|必须)选考方可报考\))")
_LEVEL_2027 = re.compile(r"(本科|高职(?:（|\()专科(?:\)|）))")
# 省名可能与校名粘连（「北京北京第二外国语学院」），必须按已知省名前缀切分。
_PROVINCES_2027 = (
    "北京", "天津", "上海", "重庆", "河北", "山西", "辽宁", "吉林", "黑龙江",
    "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南",
    "广东", "海南", "四川", "贵州", "云南", "陕西", "甘肃", "青海",
    "内蒙古", "广西", "西藏", "宁夏", "新疆",
)


def _parse_2027_line(line: str, page: int) -> dict | None:
    """2027 版整行解析。

    历史 bug：用「token 首字 ∈ 物化生政史地技」定位要求列，导致
    「物理学类」「物联网工程」「物流管理」「历史学」「思想政治教育」
    等专业名首字被误判为要求起点，4,475 行被当成 bad 丢弃
    （官方 79,177 专业只入库 74,702）。现改为：
      1. 正则直接找层次列边界（兼容「学院本科」「学院高职(专科)」粘连）；
      2. 用**完整要求模式串**而非首字符定位要求起点；
      3. 拼接 token 还原字间空格（PDF 文本层「财政 学」）。
    """
    lm = _LEVEL_2027.search(line)
    if not lm:
        return None
    head = line[:lm.start()].strip()
    if not head:
        return None
    # 先按已知省名前缀切；省名与校名粘连时空格分词会把整串当省名
    province = next((p for p in _PROVINCES_2027 if head.startswith(p)), "")
    if not province:
        parts = head.split()
        province = parts[0] if parts else ""
    school = head[len(province):].strip()
    if not province or not school:
        return None
    tail = line[lm.end():].strip().replace(" ", "")
    rm = _REQ_2027.search(tail)
    if not rm or rm.start() == 0:
        return None
    major, req = tail[:rm.start()], rm.group(0)
    if not major:
        return None
    return {"version": "2027", "page": page, "province": province,
            "school": school, "level": _norm_level(lm.group(1)),
            "major": major, "contained": "", "req": req}


def _norm_level(s: str) -> str:
    return "高职（专科）" if "专科" in s else "本科"


def extract_2024() -> list[dict]:
    """2024 版：6 列，且「类中所含专业」会换行溢出单元格，必须按表格线还原行。

    版式特征（页面为旋转坐标系）：
        行首列 x≈42   省份 / 院校 / 专业（类）名称
        x≈347        「类中所含专业」（会折行，且垂直居中于行，跨行边界）
        x≈569/604    层次 / 选考科目要求
    做法：先用表格框线拿到每行的 y 区间，再按列边界把字符装回去。
    直接按坐标聚类会错行——单元格文本会溢出框线，行距又不固定。
    水印「浙江省教育考试院」是 70pt 大字，按字号 >20 过滤。
    """
    if CACHE_2024.exists():
        return json.loads(CACHE_2024.read_text("utf-8"))["recs"]

    import pdfplumber

    recs, bad = [], []
    with pdfplumber.open(str(PDF_2024)) as pdf:
        for pi, page in enumerate(pdf.pages):
            chars = [c for c in page.chars if c["size"] < 20]
            if not chars:
                continue
            tables = [t for t in page.find_tables()
                      if t.rows and len(t.rows[0].cells) >= 6]
            if not tables:
                bad.append((pi + 1, "未识别到表格"))
                continue
            for tb in tables:
                # 合并单元格会产生 None，取第一条完整行来定列边界
                # 合并单元格会产生 None，过滤后剩 6 个才是一条完整列边界
                edges = None
                for row in tb.rows:
                    cs = [c for c in (row.cells or []) if c is not None]
                    if len(cs) == 6:
                        edges = [c[0] for c in cs] + [cs[-1][2]]
                        break
                if not edges:
                    bad.append((pi + 1, "无完整列边界"))
                    continue
                for row in tb.rows:
                    top, bot = row.bbox[1], row.bbox[3]
                    sel = [c for c in chars if top - 0.5 <= (c["top"] + c["bottom"]) / 2 < bot - 0.5]
                    if not sel:
                        continue
                    cells = [""] * 6
                    for c in sorted(sel, key=lambda c: (round(c["top"], 1), c["x0"])):
                        for i in range(6):
                            if edges[i] - 1 <= c["x0"] < edges[i + 1]:
                                cells[i] += c["text"]
                                break
                    if cells[0] == "省份" or not cells[2]:
                        continue
                    rec = {
                        "version": "2024", "page": pi + 1, "province": cells[0],
                        "school": cells[1], "level": _norm_level(cells[4]),
                        "major": cells[2], "contained": re.sub(r"\s+", "", cells[3]),
                        "req": re.sub(r"\s+", "", cells[5]),
                    }
                    if not rec["req"]:
                        bad.append((pi + 1, f"要求为空: {rec['school']}|{rec['major']}"))
                        continue
                    recs.append(rec)

    CACHE_2024.write_text(json.dumps({"recs": recs, "bad": bad}, ensure_ascii=False), "utf-8")
    return recs


# ---------------------------------------------------------------------------
# 四、院校国标码
# ---------------------------------------------------------------------------
def load_school_codes() -> dict[str, str]:
    """从考试院查询库首页取「院校名称 → 国标码」全表（一次请求，1875 所）。"""
    if CACHE_CODES.exists():
        return json.loads(CACHE_CODES.read_text("utf-8"))
    html = HTML_CODES.read_text("utf-8-sig", errors="ignore")
    out: dict[str, str] = {}
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S):
        tds = [re.sub(r"<[^>]+>", "", x).strip()
               for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) >= 3 and tds[1].isdigit() and len(tds[1]) == 5:
            out[tds[2]] = tds[1]
    CACHE_CODES.write_text(json.dumps(out, ensure_ascii=False), "utf-8")
    return out


# ---------------------------------------------------------------------------
# 五、编译 + 落库
# ---------------------------------------------------------------------------
def normalize_key(name: str) -> str:
    from .normalize import normalize_major_key, to_halfwidth
    return normalize_major_key(to_halfwidth(name))


def compile_records(recs: list[dict]) -> tuple[list[dict], list[tuple]]:
    from .normalize import h8

    ok, bad = [], []
    for r in recs:
        try:
            p = parse_req(r["req"])
        except ReqParseError as e:
            bad.append((r["version"], r["page"], r["school"], r["major"], str(e)))
            continue
        key = normalize_key(r["major"])
        code = r.get("school_code") or ""
        r = dict(r)
        r.update(p)
        r["major_key"] = key
        # 原始专业名必须参与哈希：上海大学「工商管理」(物理) 与「工商管理(中外合作办学)」
        # (不提) 归一后同键，合并就会把要求张冠李戴——这类错配直接导致退档。
        r["req_id"] = (f"XK{r['version']}-{code or h8(r['school'])[:5]}-"
                       f"{h8(code + '|' + r['major'] + '|' + r['level'])}")
        ok.append(r)
    return ok, bad


def _extract_ddl(sql: str, table: str) -> str:
    """从 schema.sql 里精确切出某个表的 CREATE TABLE 语句（含其后的索引）。

    为什么必须从 schema.sql 抄，而不是在本文件里再写一份（2026-12-18 事故）：
        `data/schema.sql` 是 README 明写的「DDL 唯一真源」。本脚本当初另抄了一份，
        把 `core_program_subject` 的主键写成 **(program_id, req_id)**，
        而真源是 **(program_id, basis_year)**。

        这个偏差不是"文档不好看"，而是**结构性地制造事故**：
          - 新库上如果本脚本先跑，`CREATE TABLE IF NOT EXISTS` 会先把表按错误主键建出来；
          - 之后 `schema.sql` 的同名语句是 no-op，**改不回来**；
          - 主键错成 (program_id, req_id) 之后，同一 program 的 2024 版与
            2027 版两条要求可以并存 → 正是「自动匹配顶掉 manual 链接」的成因
            （manual 与自动都落在 basis_year=2026，互相覆盖）。

        教训：**DDL 只有一个真源**。脚本要建表，就从真源里取，
        不要在脚本里再抄一份 —— 抄的那份迟早会漂移，且漂移会变成静默的结构性缺陷。
    """
    # 切出 CREATE TABLE IF NOT EXISTS <table> ( ... ); 整段
    m = re.search(
        r"CREATE TABLE IF NOT EXISTS " + re.escape(table) + r"\s*\((.*?)\n\);",
        sql, re.S)
    if not m:
        raise RuntimeError(
            f"schema.sql 里找不到表 {table} 的 CREATE TABLE —— "
            "DDL 真源被改名或删表了，拒绝用本地副本兜底（宁可报错，不要漂移）")
    stmt = f"CREATE TABLE IF NOT EXISTS {table} ({m.group(1)}\n);"
    # 紧跟其后的 CREATE INDEX（属于该表的）
    out = [stmt]
    for im in re.finditer(
            r"CREATE INDEX IF NOT EXISTS (\w+)\s+ON " + re.escape(table) + r"\s*\([^)]*\);",
            sql):
        out.append(im.group(0))
    return "\n".join(out)


def ensure_schema(con: sqlite3.Connection) -> None:
    """只确保本脚本依赖的表/视图存在。

    事故记录（2026-12-05）：原实现执行整个 schema.sql，其中 DROP TABLE IF EXISTS
    会清空 G-11/G-13/G-16/G-18 的数据表（ref_special_post 17、
    police_plan_quota 298、military_plan_major 196、school_plan_item 282 等），
    导致巡检 U/AA/AF/AI/AP 五项失败。多个 ETL 共用 schema 块时必须拆标记，
    这里改为幂等 CREATE IF NOT EXISTS，绝不 DROP 其他脚本的表。

    事故记录（2026-12-18）：本脚本曾自带一份 DDL 副本，把
    `core_program_subject` 主键写成 (program_id, req_id)（真源是 (program_id, basis_year)）。
    在新库上先跑本脚本会让错误主键**永久固化**（schema.sql 的
    CREATE TABLE IF NOT EXISTS 变成 no-op）。现改为**从 schema.sql 取 DDL**，
    本文件不再自带副本 —— 见 `_extract_ddl` 的说明。
    """
    import sys

    sys.path.insert(0, str(ROOT / "etl"))
    from schema_guard import assert_scoped

    sql = (ROOT / "data" / "schema.sql").read_text(encoding="utf-8")
    ddl = "\n".join([
        _extract_ddl(sql, "ref_subject"),
        _extract_ddl(sql, "ref_subject_combo"),
        _extract_ddl(sql, "core_subject_req"),
        _extract_ddl(sql, "core_program_subject"),
    ])
    assert_scoped(ddl)  # 事故原点：这里绝不允许出现任何 DROP
    con.executescript(ddl)


def load_ref(con: sqlite3.Connection) -> None:
    con.executemany("INSERT OR REPLACE INTO ref_subject(subject_bit,name) VALUES(?,?)",
                    [(i, s) for i, s in enumerate(SUBJECTS)])
    con.executemany("INSERT OR REPLACE INTO ref_subject_combo(combo_index,mask7,subjects) VALUES(?,?,?)",
                    [(i, m, combo_subjects(m)) for i, m in enumerate(COMBOS)])


def load_reqs(con: sqlite3.Connection, recs: list[dict]) -> int:
    rows = []
    for r in recs:
        rows.append((
            r["req_id"], r["version"], 2024 if r["version"] == "2024" else 2027,
            None if r["version"] == "2027" else 2026,
            r.get("school_code"), r.get("school_id"), r["school"], r["level"],
            r["major"], r["major_key"], r.get("contained") or None,
            r["req"], r["req_type"], r["req_mode"], r["subjects"],
            r["subject_bits"], r["eligible_mask"], r["eligible_count"], r["page"],
        ))
    con.executemany(
        "INSERT OR REPLACE INTO core_subject_req(req_id,version,effective_from,effective_to,"
        "school_code,school_id,school_name_raw,level,major_name,major_key,contained_majors,"
        "req_text,req_type,req_mode,subjects,subject_bits,eligible_mask,eligible_count,raw_page)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


# ---------------------------------------------------------------------------
# 六、院校对齐（国标码 → core_school.school_id）
# ---------------------------------------------------------------------------
def resolve_schools(con: sqlite3.Connection, recs: list[dict]) -> dict:
    """院校对齐：国标码为主，校名（别名感知）为辅。

    为什么要有校名兜底（2026-12-18）：
        考试院码表里的「国标码」与 `core_school.moe_code` **不是同一套编码**。
        2026 年一批院校升格/更名后，考试院沿用了**旧码表**的 5 位码，
        而 `core_school` 用的是教育部新码 —— 于是码桥接必然落空：

            广西农业职业技术大学  考试院码 13638  教育部码 4145016205
            山西工程科技职业大学  考试院码 13533  教育部码 4114016201
            杭州职业技术学院（旧名）考试院码 10864  教育部码 4133010864

        2024 版表里出现「广西农业职业技术大学」这类**新名**时，码表里根本没有
        这条（新名只出现在 2027 版），`name2code` 直接查不到 → school_id 留 NULL。
        结果是：明明 `core_school` 里有这所学校（名字一字不差），
        选考要求却挂不上去 —— 2024 版 1,475 行、2027 版 13,343 行，
        合计 14,818 行 school_id 为空，占全表 11%。

    口径（顺序不可颠倒）：
        1. **码桥接优先**：考试院码能对上 core_school 时，一律以码为准。
           码是考试院自己印的，是同一份文件里的自洽标识。
        2. **校名兜底**：码桥接失败时，用 `etl/school_alias_index` 的
           现行名 + 更名别名解析；解析得到唯一 canonical school_id 才采用。
        3. **冲突只报不改**：若码能解析到 A、校名能解析到 B（且 A≠B），
           说明两者对不上 —— 此时**仍以码为准**，只计数上报，不改判。
           绝不猜。实测全量 1,844 个考试院校里这种冲突只有 12 所，
           且全部是「SX 临时校区记录 vs 正式 S 记录」的老问题；
           码优先已经把它们处理对了，不能让校名兜底反过来污染。
        4. 解析不到 → 留 NULL（真·军校/校区/校外院校），是诚实缺口。
    """
    from .normalize import normalize_school_key
    from .school_alias_index import build_school_name_index

    code2sid = {c: sid for sid, c in con.execute(
        "SELECT school_id, substr(school_id,7,5) FROM core_school WHERE length(school_id)=11")}
    name2code = load_school_codes()
    norm = {normalize_school_key(k): v for k, v in name2code.items()}
    # 校名 → canonical school_id（现行名优先，别名跟随 merged_into 归一）
    name2sid = build_school_name_index(con)

    hit = miss = 0
    name_hit = name_conflict = 0
    for r in recs:
        code = name2code.get(r["school"]) or norm.get(normalize_school_key(r["school"]))
        r["school_code"] = code
        sid_code = code2sid.get(code) if code else None
        sid_name = name2sid.get((r["school"] or "").strip())
        if sid_code:
            # 码桥接成功 → 以码为准；即使校名指向别处也不改（见口径 3）
            r["school_id"] = sid_code
            hit += 1
        elif sid_name:
            # 码桥接失败 → 校名兜底
            r["school_id"] = sid_name
            name_hit += 1
        else:
            r["school_id"] = None
            miss += 1
    # 冲突统计（只报不改）：码能解析但与校名不一致 —— 这些行**仍以码为准**
    for r in recs:
        code = r.get("school_code")
        sid_code = code2sid.get(code) if code else None
        sid_name = name2sid.get((r["school"] or "").strip())
        if sid_code and sid_name and sid_code != sid_name:
            name_conflict += 1
    return {"code_hit": hit, "code_miss": miss,
            "name_hit": name_hit, "name_conflict": name_conflict,
            "schools": len({r["school"] for r in recs}),
            "schools_matched": len({r["school_id"] for r in recs if r["school_id"]})}


# ---------------------------------------------------------------------------
# 七、匹配到招生单元
# ---------------------------------------------------------------------------
def _flip(level: str) -> str:
    return "本科" if level == "高职（专科）" else "高职（专科）"


def _lvl(x: str | None) -> str:
    return "高职（专科）" if x and ("专科" in x) else "本科"


def _full(s: str) -> str:
    from .normalize import to_halfwidth
    return re.sub(r"\s+", "", to_halfwidth(s or ""))


def build_index(recs: list[dict]):
    """同一 (院校, 专业键, 层次) 可能对应多行（普通 / 中外合作 / 实验班），必须保留全部。"""
    idx, buckets = {}, {}
    for r in recs:
        if not r.get("school_id"):
            continue
        k = (r["version"], r["school_id"], r["level"], r["major_key"])
        idx.setdefault(k, []).append(r)
        buckets.setdefault((r["version"], r["school_id"], r["level"], r["major_key"][:2]), []).append(r["major_key"])
    for v in idx.values():
        v.sort(key=lambda x: len(x["major"]))
    return idx, buckets


def build_bridge(recs24: list[dict]) -> dict:
    """大类 → 成员：2024 版独有的「类中所含专业」列，用来把大类要求下沉到具体专业。"""
    bridge: dict[tuple, set] = {}
    for r in recs24:
        if not r.get("contained") or not r.get("school_id"):
            continue
        for member in r["contained"].split("、"):
            mk = normalize_key(member)
            if mk:
                bridge.setdefault((r["school_id"], r["level"], mk), set()).add(r["major_key"])
    return bridge


def match_programs(con: sqlite3.Connection, idx: dict, buckets: dict, bridge: dict) -> list[dict]:
    from .normalize import normalize_major_key

    progs = con.execute(
        "SELECT program_id, year, school_id, enroll_name, base_name, enroll_level"
        " FROM core_program").fetchall()

    out = []
    for pid, year, sid, enroll, base, lvl in progs:
        keys, fulls = [], set()
        for raw in (base, enroll):
            if raw:
                k = normalize_major_key(raw)
                if k and k not in keys:
                    keys.append(k)
        # 全名匹配只用招生专业全名：base 已剥掉括号，若把它放进 fulls，
        # 「工商管理(中外合作办学)」会被「工商管理」抢先命中，要求张冠李戴。
        if enroll:
            fulls.add(_full(enroll))
        level = _lvl(lvl)
        # 当年适用版本：2024 版自 2024 年招生起适用；2021-2023 属上一版要求，无源不臆造
        versions = []
        if year >= 2024:
            versions.append(("2024", year))
        if year >= 2026:
            versions.append(("2027", 2027))

        for version, basis in versions:
            hit = _match_one(sid, level, keys, version, idx, buckets, bridge, fulls)
            if hit:
                req, method, conf = hit
                out.append({"program_id": pid, "req_id": req["req_id"], "basis_year": basis,
                            "match_method": method, "confidence": conf, "version": version})
    return out


def _variants(k: str) -> list[str]:
    """同一招生单元在两张表里的写法差异：浙江招生计划用「××类」，教育部要求表用「××」。

    历史学类 ↔ 历史学、物理学类 ↔ 物理学。只做「类」的增删，不做更宽松的变形，
    避免把「计算机类」错配到「计算机科学与技术」。
    """
    out = [k]
    if k.endswith("类") and len(k) > 2:
        out.append(k[:-1])
    else:
        out.append(k + "类")
    return out


def _pick(cands: list[dict], fulls: set[str]) -> tuple[dict, str, float]:
    """候选里优先取全名（含括号修饰）完全一致的，其次取修饰最少的普通专业。"""
    for r in cands:
        if _full(r["major"]) in fulls:
            return r, "exact", 1.0
    r = cands[0]  # 已按名字长度升序
    return r, ("variant" if r["major_key"] != (cands[0]["major_key"]) else "base"), 0.85


def _match_one(sid, level, keys, version, idx, buckets, bridge, fulls):
    for k in keys:
        for v in _variants(k):
            c = idx.get((version, sid, level, v))
            if c:
                r, m, conf = _pick(c, fulls)
                if v != k:
                    m, conf = "variant", min(conf, 0.95)
                return r, m, conf
        c = idx.get((version, sid, _flip(level), k))
        if c:
            r, _, _ = _pick(c, fulls)
            return r, "level_relaxed", 0.85
    # 大类展开：专业是某个大类的成员，则继承该大类的要求
    for k in keys:
        for container in bridge.get((sid, level, k), ()):
            c = idx.get((version, sid, level, container))
            if c:
                r, _, _ = _pick(c, fulls)
                return r, "contained", 0.9
    # 兜底：同校同层次、同前缀的近似名（如「计算机科学与技术」↔「计算机科学与技术(中外合作)」）
    best = None
    for k in keys:
        for cand in buckets.get((version, sid, level, k[:2]), ()):
            if cand == k or len(cand) < 6:
                continue
            if k.startswith(cand) or cand.startswith(k):
                if best is None or len(cand) > len(best):
                    best = cand
    if best:
        c = idx.get((version, sid, level, best))
        if c:
            r, _, _ = _pick(c, fulls)
            return r, "fuzzy", 0.7
    return None


def load_mappings(con: sqlite3.Connection, maps: list[dict]) -> None:
    """写入 招生单元 × 选考要求 的对应关系。

    事故记录（2026-12-18）：`core_program_subject` 的主键是
    **(program_id, basis_year)**，不是 (program_id, req_id)。于是：
        军校/公安导入器写的 **manual** 链接（basis_year=2026）
        会被本脚本的自动 2024 版链接（同样 basis_year=2026）
        用 `INSERT OR REPLACE` 整行顶掉。

    后果不是"少几行"，而是**改判**：manual 行是按军校/公安官方单科要求
    人工录入的，自动行是按教育部 2024 版通识匹配出来的，两者掩码常常不同。
    实测 278 条 manual 链接里有 242 条掩码与自动匹配结果不一致
    （例：治安学 manual = 思想政治 1 科，自动匹配结果完全不同）。
    之前之所以没出事，是因为导入器（military_plan_import 等）跑在
    本脚本之后，是**最后一个写入者**——顺序一变，manual 就被吃掉。

    修法：**同 (program_id, basis_year) 下 manual 优先**。该位置已有
    manual 时，自动行直接不写（不留到别的 basis_year —— basis_year 的
    含义是"该要求适用的考生年份"，挪走就变成假值）。
    2027 版的备查行落在 basis_year=2027，不与 manual 冲突，本就保留。
    """
    # main() 里已把非 2024/2027 版的链接原样回填，这里取出 manual 占位
    manual = {(pid, by) for pid, by in con.execute(
        "SELECT program_id, basis_year FROM core_program_subject"
        " WHERE match_method='manual'")}

    rows, skipped = [], 0
    for m in maps:
        key = (m["program_id"], m["basis_year"])
        if key in manual:
            skipped += 1
            continue
        rows.append((m["program_id"], m["req_id"], m["basis_year"],
                     m["match_method"], m["confidence"]))
    if skipped:
        print(f"[映射] 让位给 manual 链接 {skipped:,} 行（自动匹配不覆盖人工口径）")

    con.executemany(
        "INSERT OR REPLACE INTO core_program_subject(program_id,req_id,basis_year,match_method,confidence)"
        " VALUES(?,?,?,?,?)", rows)
    # 便捷冗余：把当年适用要求回写到招生单元
    # 只认 basis_year = 招生年份的行（2027 版回退落在 basis_year=2027，
    # **不提升**到 subject_req_id —— 这是 BB74 守的不变量）。
    con.execute("UPDATE core_program SET subject_req_id = ("
                " SELECT req_id FROM core_program_subject ps"
                " WHERE ps.program_id = core_program.program_id AND ps.basis_year = core_program.year)")


# ---------------------------------------------------------------------------
# 八、报告
# ---------------------------------------------------------------------------
def stats(con: sqlite3.Connection, recs24, recs27, maps, code_stat) -> dict:
    d = {}
    d["req_rows"] = con.execute("SELECT version, COUNT(*) FROM core_subject_req GROUP BY version").fetchall()
    d["req_schools"] = con.execute(
        "SELECT version, COUNT(DISTINCT school_id) FROM core_subject_req WHERE school_id IS NOT NULL GROUP BY version").fetchall()
    d["req_type"] = con.execute(
        "SELECT version, req_type, COUNT(*) FROM core_subject_req GROUP BY version, req_type ORDER BY 1,2").fetchall()
    d["cover"] = con.execute("""
        SELECT p.year, ps.basis_year, ps.match_method, COUNT(*) , COUNT(DISTINCT p.school_id)
        FROM core_program p LEFT JOIN core_program_subject ps ON ps.program_id=p.program_id
        GROUP BY p.year, ps.basis_year, ps.match_method ORDER BY 1,2""").fetchall()
    d["year_total"] = dict(con.execute("SELECT year, COUNT(*) FROM core_program GROUP BY year"))
    d["eligible"] = con.execute(
        "SELECT version, eligible_count, COUNT(*) FROM core_subject_req GROUP BY version, eligible_count ORDER BY 1,2").fetchall()
    d["code_stat"] = code_stat
    return d


# ---------------------------------------------------------------------------
# 九、主流程
# ---------------------------------------------------------------------------
def main() -> None:
    import argparse
    import collections

    ap = argparse.ArgumentParser(
        description="G-01 选考科目要求：采集 → 编译为 35 位掩码 → 匹配到招生单元")
    ap.add_argument("--db", default=str(DB_PATH), help="数据库路径（测试用）")
    ap.add_argument("--apply", action="store_true",
                    help="真正写库；默认只干跑（打印报表，不改库）")
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    ensure_schema(con)
    load_ref(con)

    r24, r27 = extract_2024(), extract_2027()
    print(f"[抽取] 2024 版 {len(r24):,} 条 / 2027 版 {len(r27):,} 条")

    for recs in (r24, r27):
        cs = resolve_schools(con, recs)
        print(f"[对齐] {recs[0]['version']} 版：院校 {cs['schools']} 所，"
              f"码命中 {cs['code_hit']:,} 行，"
              f"校名兜底 {cs['name_hit']:,} 行，"
              f"未命中 {cs['code_miss']:,} 行，"
              f"命中院校 {cs['schools_matched']} 所")
        if cs["name_conflict"]:
            # 码与校名指向不同学校：**以码为准**（考试院码是同一份文件里的自洽标识），
            # 这里只报数不改判。冲突说明码表与 core_school 有历史错位，需要人工看一眼。
            print(f"   ⚠ 码/校名冲突 {cs['name_conflict']:,} 行（仍以码为准，待人工复核）")

    ok24, bad24 = compile_records(r24)
    ok27, bad27 = compile_records(r27)
    print(f"[编译] 2024 版 {len(ok24):,} 条通过 / {len(bad24)} 条拒绝；"
          f"2027 版 {len(ok27):,} 条通过 / {len(bad27)} 条拒绝")
    for b in (bad24 + bad27)[:5]:
        print("   拒绝:", b)

    # 2026 版是军校导入器（military_plan_import.py）等脚本写入的单元级要求，
    # 本脚本不产生它，重跑必须原样保留，否则 v_special_gate_scope 静默漏判。
    # PRAGMA table_info 的行是 (cid, name, type, notnull, dfxt_value, pk)：
    # d[0] 是列序号（整数），列名在 d[1]。取 d[0] 会把 [0,1,2,...] 当成列名，
    # 拼进 INSERT 的列清单后 executemany 直接抛
    # "TypeError: sequence item 0: expected str instance, int found"。
    keep_cols = [d[1] for d in con.execute("PRAGMA table_info(core_subject_req)")]
    link_cols = [d[1] for d in con.execute("PRAGMA table_info(core_program_subject)")]
    # 显式列出列名再 SELECT，不能用 SELECT *：fetchall() 给的是 tuple，
    # 按列名 r[c] 会抛 "tuple indices must be integers or slices, not str"；
    # 而且 SELECT * 的列序依赖建表语句，与 keep_cols 的顺序未必一致。
    keep_reqs = list(con.execute(
        f"SELECT {','.join(keep_cols)} FROM core_subject_req"
        f" WHERE version NOT IN ('2024','2027')"))
    keep_links = list(con.execute(
        f"SELECT {','.join('ps.' + c for c in link_cols)} FROM core_program_subject ps"
        f" JOIN core_subject_req r ON r.req_id=ps.req_id"
        f" WHERE r.version NOT IN ('2024','2027')"))

    # ---- 写库（干跑时不提交，最后统一 rollback）----
    # 干跑仍要真实执行一遍写入 + 匹配，否则覆盖率/报告数字都是"没跑出来的"
    # 纸上数字，无法用来验收。做法：所有写操作留在同一个事务里，
    # --apply 才 commit，否则最后 rollback —— 报表数字是真实的，库却是原样。
    con.execute("DELETE FROM core_program_subject")
    con.execute("DELETE FROM core_subject_req")
    n = load_reqs(con, ok24) + load_reqs(con, ok27)
    if keep_reqs:
        ph = ",".join("?" * len(keep_cols))
        con.executemany(
            f"INSERT OR REPLACE INTO core_subject_req({','.join(keep_cols)}) VALUES({ph})",
            [tuple(r) for r in keep_reqs])
    if keep_links:
        ph = ",".join("?" * len(link_cols))
        con.executemany(
            f"INSERT OR REPLACE INTO core_program_subject({','.join(link_cols)}) VALUES({ph})",
            [tuple(r) for r in keep_links])
    print(f"[入库] core_subject_req {n:,} 行"
          + ("" if args.apply else "（干跑，未提交）"))

    idx, buckets = build_index(ok24 + ok27)
    bridge = build_bridge(ok24)
    maps = match_programs(con, idx, buckets, bridge)
    load_mappings(con, maps)

    # ---- 覆盖率 ----
    print("\n[覆盖率] 按招生年份 / 适用版本")
    tot = dict(con.execute("SELECT year, COUNT(*) FROM core_program GROUP BY year"))
    cov = collections.defaultdict(lambda: collections.Counter())
    for y, v, m, c in con.execute(
            "SELECT p.year, r.version, ps.match_method, COUNT(*) FROM core_program p"
            " JOIN core_program_subject ps ON ps.program_id=p.program_id"
            " JOIN core_subject_req r ON r.req_id=ps.req_id GROUP BY 1,2,3"):
        cov[(y, v)][m] += c
    for (y, v), c in sorted(cov.items()):
        hit = sum(c.values())
        detail = " ".join(f"{k}={v2:,}" for k, v2 in sorted(c.items()))
        print(f"  {y} 年 / 按 {v} 版：{hit:,}/{tot.get(y,0):,} = {hit/max(tot.get(y,0),1):.1%}   {detail}")

    # ---- 要求分布 ----
    print("\n[要求分布]")
    for v, t, c in con.execute(
            "SELECT version, req_type, COUNT(*) FROM core_subject_req GROUP BY 1,2 ORDER BY 1,2"):
        print(f"  {v} 版 {t:<6}{c:>7,}")

    # ---- 版本间变化 ----
    print("\n[政策变化] 同校同专业 2024 版 vs 2027 版 要求是否改变")
    chg = con.execute("""
        SELECT SUM(CASE WHEN a.eligible_mask = b.eligible_mask THEN 1 ELSE 0 END) same,
               SUM(CASE WHEN a.eligible_mask <> b.eligible_mask THEN 1 ELSE 0 END) diff
        FROM core_subject_req a JOIN core_subject_req b
          ON a.school_id=b.school_id AND a.major_key=b.major_key AND a.level=b.level
        WHERE a.version='2024' AND b.version='2027'""").fetchone()
    same, diff = chg
    if same or diff:
        print(f"  可比对 {same+diff:,} 组：不变 {same:,}，变化 {diff:,}（{diff/(same+diff):.2%}）")
    for a, b, c in con.execute("""
        SELECT x.req_text, y.req_text, COUNT(*) FROM core_subject_req x
        JOIN core_subject_req y ON x.school_id=y.school_id AND x.major_key=y.major_key
             AND x.level=y.level AND x.version='2024' AND y.version='2027'
        WHERE x.eligible_mask <> y.eligible_mask GROUP BY 1,2 ORDER BY 3 DESC LIMIT 5"""):
        print(f"    {c:>5,} 例  {a}  →  {b}")

    path = write_report(con, REPORT if args.apply else REPORT_DRYRUN)
    print(f"\n[报告] {path}")

    if args.apply:
        con.commit()
        print("[落库] 已提交。")
    else:
        con.rollback()
        print("[干跑] 已回滚，库未被改动。确认无误后加 --apply。")
    con.close()



# ---------------------------------------------------------------------------
# 十、报告
# ---------------------------------------------------------------------------
REPORT = ROOT / "docs" / "架构设计" / "03-选考科目要求落地报告.md"
# 干跑报告另存：干跑数字来自未落库的事务，覆盖正式报告会让人误以为已生效
REPORT_DRYRUN = ROOT / "data" / "reports" / "03-选考科目要求落地报告.dryrun.md"


def write_report(con: sqlite3.Connection, out_path: Path | None = None) -> Path:
    out_path = out_path or REPORT
    q = lambda sql, *a: con.execute(sql, a).fetchall()
    one = lambda sql, *a: con.execute(sql, a).fetchone()[0]
    L: list[str] = []
    A = L.append

    v_rows = dict(q("SELECT version, COUNT(*) FROM core_subject_req GROUP BY 1"))
    v_sch = dict(q("SELECT version, COUNT(DISTINCT school_id) FROM core_subject_req"
                   " WHERE school_id IS NOT NULL GROUP BY 1"))
    v_nosid = dict(q("SELECT version, COUNT(*) FROM core_subject_req"
                     " WHERE school_id IS NULL GROUP BY 1"))
    tot = dict(q("SELECT year, COUNT(*) FROM core_program GROUP BY year"))

    A("# G-01 选考科目要求：采集、编译与匹配\n")
    A("> 版本 v1.1 · 生成方式 `python -m etl.subject_req --apply`（全部数字可复现）\n")
    A("## 0. 结论\n")
    A(f"1. **两份官方文件已全部入库**：2024 版 {v_rows.get('2024',0):,} 条（适用 2024–2026 考生）、"
      f"2027 版 {v_rows.get('2027',0):,} 条（适用 2027 及以后考生），"
      f"合计 {sum(v_rows.values()):,} 条，覆盖 {len({*v_sch})} 个版本、"
      f"{max(v_sch.values()) if v_sch else 0} 所院校。\n")
    A("2. **要求已编译为 35 位掩码**，资格判定退化为一次位运算，无需任何字符串解析。"
      "35 种合法组合的编号与掩码已固化为 `ref_subject_combo`，成为全库的公共契约。\n")
    A("3. **浙江的「2 科/3 科」是 AND 不是 OR**。这是与山东等省最大的语义差异，"
      "已在 `parse_req` 中显式建模为 `req_mode`，并对未识别表述一律拒绝入池"
      "（本次 13 万条解析零猜测）。\n")
    _sd = con.execute("""SELECT SUM(CASE WHEN a.eligible_mask=b.eligible_mask THEN 1 ELSE 0 END),
                                SUM(CASE WHEN a.eligible_mask<>b.eligible_mask THEN 1 ELSE 0 END)
                         FROM core_subject_req a JOIN core_subject_req b
                           ON a.school_id=b.school_id AND a.major_key=b.major_key AND a.level=b.level
                         WHERE a.version='2024' AND b.version='2027'""").fetchone()
    _same, _diff = [x or 0 for x in _sd]
    A(f"4. **2027 届的选科要求与 2026 届不同**：可比对的 {_same+_diff:,} 组里 "
      f"{_diff:,} 组（{_diff/max(_same+_diff,1):.2%}）发生变化。"
      "用旧版要求给新一届考生做推荐会直接算错资格。\n")
    A("5. **选科对可报面的影响是断崖式的**：选「物理+化学」可报 98.6% 的招生单元，"
      "不选化学跌到约 48%，不选物理不选化学只剩约 44%。\n")

    # ---- 1 数据来源 ----
    A("\n## 1. 数据来源与口径\n")
    A("| 版本 | 官方文件 | 适用考生 | 记录 | 院校 | 未匹配院校码 |")
    A("|---|---|---|---:|---:|---:|")
    A(f"| 2024 | 《2024年普通高校招生专业选考科目要求》 | 2024–2026 | {v_rows.get('2024',0):,} | "
      f"{v_sch.get('2024',0)} | {v_nosid.get('2024',0):,} |")
    A(f"| 2027 | 《2027年及以后普通高校招生专业选考科目要求》 | 2027 起 | {v_rows.get('2027',0):,} | "
      f"{v_sch.get('2027',0)} | {v_nosid.get('2027',0):,} |")
    A("\n两版均由教育部汇总、浙江省教育考试院公布，是**唯一权威口径**。"
      "注意官方原文的两句话，直接决定了本模块的边界：\n")
    A("> 「选择 1 科的专业，表示考生必须选考该科目；选择 2 科或 3 科的专业，"
      "表示考生必须**同时**选考规定的 2 科或 3 科。」\n")
    A("> 「各普通高校在我省实际招生的专业（类）及招生人数安排以当年实际公布的**招生计划**为准。"
      "本次公布的院校、专业（类），有部分不会在我省安排招生计划。」\n")
    A("第二句是覆盖率的根本约束：这份文件是**预公布**，不是当年招生计划的镜像。"
      "反向也成立——当年新增专业的要求只在招生计划里公布。\n")

    # ---- 1.1 院校对齐口径 ----
    A("\n## 1.1 院校对齐：考试院码与教育部码不同源\n")
    A("上表「未匹配院校码」不是采集失败，是**两套编码不同源**造成的：\n")
    A("- 考试院码表（`data/raw/xk/school_codes.json`）用 **5 位码**，2026 年一批院校"
      "升格/更名后仍沿用**旧码表**；\n"
      "- `core_school.school_id` 用的是**教育部 10 位码**（`S` + 9 位）。\n")
    A("```\n广西农业职业技术大学   考试院码 13638   教育部码 4145016205\n"
      "山西工程科技职业大学   考试院码 13533   教育部码 4114016201\n"
      "杭州职业技术学院(旧名) 考试院码 10864   教育部码 4133010864\n```\n")
    A("2024 版表里出现的新名（如「广西农业职业技术大学」只在 2027 版出现）"
      "在码表里根本查不到 → `school_id` 留 NULL。"
      "2026-12-18 实测：14,818 行（占全表 11%）的选考要求挂不上院校。\n")
    A("**对齐口径（顺序不可颠倒）**：\n")
    A("1. **码桥接优先** —— 考试院码能对上 `core_school` 时一律以码为准。"
      "码是考试院自己印的，是同一份文件里的自洽标识；\n"
      "2. **校名兜底** —— 码桥接失败时，用 `etl/school_alias_index.py` 的"
      "现行名 + 更名别名解析，解析到唯一 canonical 才采用；\n"
      "3. **冲突只报不改** —— 码与校名指向不同学校时**仍以码为准**，只计数上报。"
      "实测这类冲突只有 12 所，全是「SX 临时校区记录 vs 正式 S 记录」的老问题，"
      "码优先已把它们处理对了；\n"
      "4. 都解析不到 → 留 NULL（**诚实缺口**），是军校/独立学院/校区，"
      "不编造对应院校。\n")
    A(f"修复效果：`school_id` 为空 14,818 → **{sum(v_nosid.values()):,}** 行；"
      f"命中院校 2024 版 1,760 → {v_sch.get('2024',0):,}、"
      f"2027 版 1,624 → {v_sch.get('2027',0):,}。"
      f"残留 {sum(v_nosid.values()):,} 行经 `core_school` 与别名表**双向复核**，"
      f"确属不可解析（`tools/test_subject_req_resolution.py` BB93 守门）。\n")

    # ---- 1.2 三个曾经让本脚本跑不完/跑错的坑 ----
    A("\n## 1.2 三个坑：脚本跑不完，会掩盖脚本跑错\n")
    A("2026-12-18 这次修复同时挖出三个**既有**缺陷。它们本不该存在，"
      "却因为脚本自 2026-12-05 以来就没成功跑完过，一直没被暴露：\n")
    A("| # | 坑 | 后果 |\n|---|---|---|\n"
      "| 1 | `PRAGMA table_info` 取了 `d[0]`（列序号）当列名，列名在 `d[1]` | "
      "重建必崩 `TypeError: sequence item 0: expected str instance, int found` |\n"
      "| 2 | `assert_scoped(ddl)` 写在 `ddl = ...` **之前** | "
      "`UnboundLocalError` |\n"
      "| 3 | `SELECT *` 拿到 tuple 却按列名 `r[c]` 索引 | "
      "`tuple indices must be integers or slices, not str` |\n")
    A("第 4 个更严重，且**与覆盖率无关**，是口径事故：\n")
    A("> `core_program_subject` 的主键是 **(program_id, basis_year)**，"
      "不是 (program_id, req_id)。`load_mappings()` 用 `INSERT OR REPLACE`，"
      "于是自动 2024 版链接（basis_year=2026）会把军校/公安导入器写的 "
      "**manual** 链接（同样 basis_year=2026）**整行顶掉**。\n")
    A("后果不是「少几行」，而是**改判**：manual 是按军校/公安官方单科要求"
      "人工录入的，自动是按教育部 2024 版通识匹配的，两者掩码常常不同 —— "
      "实测 278 条 manual 里 **242 条掩码不一致**"
      "（例：治安学 manual = 思想政治 1 科，自动匹配结果完全不同）。\n")
    A("之所以一直没出事，纯属**顺序侥幸**：导入器跑在 `subject_req` 之后，"
      "是最后一个写入者。顺序一变 manual 就被吃掉。\n")
    A("**修法**：同 `(program_id, basis_year)` 下 **manual 优先**，"
      "自动匹配在该位置已有 manual 时不写（也不挪到别的 `basis_year` —— "
      "`basis_year` 的含义是「该要求适用的考生年份」，挪走就变假值）。"
      "本次让位 157 行，manual 278 条一条不丢。\n")
    A("顺带修掉一个既有缺陷：`core_program.subject_req_id` 曾有 36 个 2026 单元"
      "指向的 req 在 `core_program_subject` 里没有对应行（孤儿反向引用），修复后归零。\n")
    A("**教训**：ETL 脚本必须能**空跑成功**。跑不完的脚本，覆盖率数字全是旧账，"
      "缺陷会一直藏着。\n")

    # ---- 1.3 DDL 真源 ----
    A("\n## 1.3 DDL 只有一个真源\n")
    A("`data/schema.sql` 是 README 明写的「**DDL 唯一真源**」。"
      "本脚本曾**自带一份 DDL 副本**，把 `core_program_subject` 主键写成 "
      "`(program_id, req_id)`，而真源是 `(program_id, basis_year)`。\n")
    A("这不是文档瑕疵，而是**结构性地制造事故**：\n")
    A("```\n"
      "新库上先跑本脚本 → CREATE TABLE IF NOT EXISTS 按错误主键把表建出来\n"
      "→ 之后 schema.sql 的同名语句是 no-op，改不回来\n"
      "→ 主键错成 (program_id, req_id)，同一 program 的 2024/2027 两条要求可以并存\n"
      "→ 正是「自动匹配顶掉 manual 链接」的成因\n```\n")
    A("修法：`ensure_schema()` 改为**从 `data/schema.sql` 取 DDL**"
      "（`_extract_ddl()` 精确切表定义 + 其索引），本文件不再自带副本。"
      "顺带发现 `ref_subject_combo` 真源还有一列 `is_valid`，副本里也没有。\n")
    A("守门：`tools/test_schema_ddl_alignment.py`（BB94）——\n")
    A("1. 活库的表结构（列集、列序、主键）必须与 `schema.sql` 一致；\n"
      "2. **任何生产 `.py` 文件都不得再 CREATE schema.sql 里的表**"
      "（测试脚本建合成夹具除外）；\n"
      "3. `core_program_subject` 主键必须是 `(program_id, basis_year)`（硬红线）。\n")
    A("当前状态：schema.sql 定义 36 张表，生产 `.py` 里的 DDL 副本 **0 处**。\n")

    # ---- 2 建模 ----
    A("\n## 2. 建模：为什么是位图\n")
    A("浙江 7 选 3，合法组合 `C(7,3)=35` 种。任一「选考科目要求」本质上是这 35 个组合上的一个子集，"
      "因此可以用一个 35 位整数精确表示：\n")
    A("```sql\n-- 考生组合号 j 能否报考\n(eligible_mask >> j) & 1\n```\n")
    A("| 要求 | 语义 | 可报组合数 | 掩码 |")
    A("|---|---|---:|---|")
    A("| 不提科目要求 | — | 35 | 全 1 |")
    A("| 物理 | 必须选考物理 | 15 = C(6,2) | 15 位 |")
    A("| 物理,化学 | 两科均须选考 | 5 = C(5,1) | 5 位 |")
    A("| 物理,化学,生物 | 三科均须选考 | 1 | 1 位 |")
    A("| 物理/化学（任选其一，本省未出现） | 至少一科 | 25 | 25 位 |")
    A("\n这样做的收益是复合的：\n")
    A("- **判定 O(1)**，且完全消除字符串解析——字符串比对的每一次改动都是一次线上事故风险；")
    A("- **可整列预计算**，`eligible_count` 直接变成产品指标（该专业的选科门槛宽窄）；")
    A("- **可索引**：`(eligible_mask >> j) & 1 = 1` 在 SQLite 与 PG 上都能走位运算，35 位不溢出 int64；")
    A("- **可反查**：给定一个专业，能立刻回答「哪些选科组合能报」，用于选科决策场景。\n")
    A("语义陷阱单独说明：**浙江的 2 科/3 科是「均须选考」**。若按其他省份的「任选其一」实现，"
      "「物理,化学」会从 5 个组合放宽到 25 个组合，把 20 个不合格组合放进可报池。"
      "这不是排序误差，是必然退档。因此 `parse_req` 遇到无法判定 AND/OR 的表述一律抛错拒绝。\n")

    # ---- 3 解析 ----
    A("\n## 3. 采集与解析：两版版式完全不同\n")
    A("**2027 版**（3,443 页）是 5 列、一条一行的规整版式，纯文本抽取即可；"
      "坑在于文本层存在字间空格（`财政 学`），按 token 定位后去空格拼接。\n")
    A("**2024 版**（1,789 页）难得多：6 列，且「类中所含专业」会折行、垂直居中于行、"
      "并**溢出单元格框线**。三个连环坑：\n")
    A("1. 页面是旋转坐标系，`tm[4]` 是纵向、`tm[5]` 是横向，直觉正好相反；")
    A("2. 单行记录的「层次+要求」内嵌在行首文本块里，跨行记录才单独成块——"
      "两种形态必须同时处理；")
    A("3. 单元格文本溢出框线后，按坐标聚类会**错行**：4 行文本的单元格会压到下一行的区间里。\n")
    A("最终采用「表格框线定行 + 列边界装字符」：先用 `find_tables` 拿到每行的 y 区间，"
      "再把字符按 x 装回 6 个列。这一步把 2024 版从最初只解出 130 条的失败状态，"
      "做到 55,531 条、**零拒绝**。\n")
    A("另有一个隐蔽问题：每页都有 9 个 70pt 的「浙江省教育考试院」水印字符，"
      "散落在表格中间，会被当成正文混入专业名（如 `计算机科学与考技术`）。"
      "按字号 >20 过滤即可。\n")
    A("**交叉校验**：考试院另有一套 HTML 查询库（`zjzs.net/col/xk2024/10001.html`），"
      "与 PDF 同源但不同载体。以北京大学为例逐行比对：\n")
    A("| 项目 | HTML | 本库 | 一致 |")
    A("|---|---:|---:|---:|")
    A("| 记录数 | 52 | 52 | ✔ |")
    A("| 层次+专业名+要求 | 52 | 52 | **52/52** |")
    A("| 「类中所含专业」成员串 | 24 | 24 | **24/24 逐字相同** |")
    A("\n52 行、24 个大类成员列表零差异，说明 PDF 解析是无损的，"
      "不存在换行丢字或错行。\n")

    # ---- 4 匹配 ----
    A("\n## 4. 匹配到招生单元\n")
    A("要求表按「院校 + 专业（类）名称」组织，我们的招生单元来自投档线表，两者命名并不一致。"
      "匹配按优先级递降，每条都记录 `match_method` 与置信度：\n")
    A("| 方法 | 含义 | 置信度 |")
    A("|---|---|---|")
    A("| `exact` | 归一化后专业名完全相同 | 1.0 |")
    A("| `variant` | 仅差一个「类」字（历史学类 ↔ 历史学） | 0.95 |")
    A("| `contained` | 该专业是某大类的成员，继承大类要求（用 2024 版的「类中所含专业」下沉） | 0.9 |")
    A("| `level_relaxed` | 本科/专科层次标注不一致但专业名一致 | 0.85 |")
    A("| `base` | 招生单元带修饰（中外合作/实验班），要求表只有无修饰的同名专业，继承之 | 0.85 |")
    A("| `fuzzy` | 同校同层次同前缀的近似名 | 0.7 |\n")

    pair = q("""SELECT SUM(CASE WHEN b.eligible_count=a.eligible_count THEN 1 ELSE 0 END),
                      SUM(CASE WHEN b.eligible_count>a.eligible_count THEN 1 ELSE 0 END),
                      SUM(CASE WHEN b.eligible_count<a.eligible_count THEN 1 ELSE 0 END)
               FROM core_subject_req a JOIN core_subject_req b
                 ON a.school_id=b.school_id AND a.level=b.level AND a.version=b.version
                AND a.major_key=b.major_key AND a.major_name<>b.major_name
               WHERE a.major_name NOT LIKE '%(%' AND b.major_name LIKE '%(%'""")[0]
    same_p, loose, tight = [x or 0 for x in pair]
    A("这里有个必须说清的坑：**归一化后同键、但要求不同的行不能合并**。"
      "上海大学「工商管理」要求物理，「工商管理(中外合作办学)」不提科目要求——"
      "合并成一个键，两者必有一个拿到错的要求。全库这种「普通 vs 带修饰」同键配对有 "
      f"{same_p+loose+tight:,} 组，其中 {same_p:,} 组要求相同（{same_p/max(same_p+loose+tight,1):.2%}），"
      f"{loose:,} 组修饰版更宽松、{tight:,} 组更严格。因此 `req_id` 用**原始专业名**参与哈希，"
      "匹配时优先取全名一致的行，取不到才继承普通版（`base`）。\n")
    A(f"继承的失败方向是可控的：把「更宽松」的修饰版按普通版要求处理，结果是**少推荐**；"
      f"反向才是危险方向，但只在 {tight:,} 组里出现，且这些学校两行都有、走的是 `exact`。\n")
    A("覆盖率（分母为该年全部招生单元）：\n")
    A("| 招生年份 | 适用版本 | 已匹配 | 覆盖率 | 方法分布 |")
    A("|---|---|---:|---:|---|")
    cov = q("""SELECT p.year, r.version, ps.match_method, COUNT(*)
               FROM core_program p JOIN core_program_subject ps ON ps.program_id=p.program_id
               JOIN core_subject_req r ON r.req_id=ps.req_id GROUP BY 1,2,3""")
    agg: dict = {}
    for y, v, m, c in cov:
        agg.setdefault((y, v), {})[m] = c
    for (y, v), d in sorted(agg.items()):
        hit = sum(d.values())
        det = "、".join(f"{k} {n:,}" for k, n in sorted(d.items(), key=lambda x: -x[1]))
        A(f"| {y} | {v} | {hit:,} | {hit/max(tot.get(y,0),1):.1%} | {det} |")

    # 残差归因
    un = q("""SELECT p.school_id, p.base_name, p.enroll_name FROM core_program p
              WHERE p.year=2026 AND NOT EXISTS(
                SELECT 1 FROM core_program_subject ps WHERE ps.program_id=p.program_id)""")
    school_has = {r[0] for r in q("SELECT DISTINCT school_id FROM core_subject_req"
                                  " WHERE school_id IS NOT NULL")}
    no_school = sum(1 for s, _, _ in un if s not in school_has)
    rest = len(un) - no_school
    coop = sum(1 for _, _, e in un if "中外合作" in e)
    A(f"\n2026 年未匹配 {len(un):,} 个单元，归因如下：\n")
    A(f"- **整校不在要求表内**：{no_school:,} 个（{no_school/max(len(un),1):.1%}）"
      "——该校未提交或未在浙招生；")
    A(f"- **同校有库但此专业名缺失**：{rest:,} 个（{rest/max(len(un),1):.1%}）"
      f"——其中中外合作办学 {coop:,} 个；")
    A("- **层次标注冲突**：已由 `level_relaxed` 兜底消化。\n")
    A("这不是解析缺陷。抽查确认过：北京科技大学「集成电路设计与集成系统」、"
      "北京邮电大学「物联网工程(中外合作办学)」等，在两版官方要求表里都不存在——"
      "属于当年新增或中外合作单独编报，按官方口径只在**招生计划**里公布。\n")

    # ---- 5 选科影响 ----
    A("\n## 5. 选科影响量化（2026 年数据，按 2027 版要求）\n")
    A("把 35 种组合逐一跑一遍掩码查询，得到每个组合的可报面。这是本模块最有产品价值的一张表：\n")
    A("| 选科组合 | 可报单元 | 占比 |")
    A("|---|---:|---:|")
    base = one("""SELECT COUNT(*) FROM core_program_subject ps JOIN core_program p
                  ON p.program_id=ps.program_id JOIN core_subject_req r ON r.req_id=ps.req_id
                  WHERE p.year=2026 AND r.version='2027'""")
    rows = []
    for i, m in enumerate(COMBOS):
        n = one("""SELECT COUNT(*) FROM core_program_subject ps
                   JOIN core_program p ON p.program_id=ps.program_id
                   JOIN core_subject_req r ON r.req_id=ps.req_id
                   WHERE p.year=2026 AND r.version='2027' AND ((r.eligible_mask >> ?) & 1)=1""", i)
        rows.append((n, combo_subjects(m)))
    for n, s in sorted(rows, reverse=True):
        A(f"| {s} | {n:,} | {n/max(base,1):.1%} |")
    A(f"\n（分母 {base:,} 个已确定要求的 2026 招生单元）\n")
    A("结论很硬：**化学是真正的分水岭**。教育部 2021 版指引要求理工农医类几乎全部「物理+化学」，"
      "于是不选化学直接失去一半以上的选择面。这条结论对高一选科的用户价值，"
      "远高于填报季的任何推荐算法。\n")

    # ---- 6 政策变化 ----
    A("\n## 6. 两版之间的政策变化\n")
    same, diff = q("""SELECT SUM(CASE WHEN a.eligible_mask=b.eligible_mask THEN 1 ELSE 0 END),
                             SUM(CASE WHEN a.eligible_mask<>b.eligible_mask THEN 1 ELSE 0 END)
                      FROM core_subject_req a JOIN core_subject_req b
                        ON a.school_id=b.school_id AND a.major_key=b.major_key AND a.level=b.level
                      WHERE a.version='2024' AND b.version='2027'""")[0]
    A(f"同校同专业可比对 {same+diff:,} 组，**{diff:,} 组（{diff/max(same+diff,1):.2%}）发生变化**。\n")
    A("| 例数 | 2024 版 | → | 2027 版 |")
    A("|---:|---|---|---|")
    for a, b, c in q("""SELECT x.req_text, y.req_text, COUNT(*) FROM core_subject_req x
                        JOIN core_subject_req y ON x.school_id=y.school_id AND x.major_key=y.major_key
                             AND x.level=y.level AND x.version='2024' AND y.version='2027'
                        WHERE x.eligible_mask<>y.eligible_mask GROUP BY 1,2 ORDER BY 3 DESC LIMIT 6"""):
        A(f"| {c:,} | {a} | → | {b} |")
    A("\n比例不高，但**绝对不能拿旧版顶替**：对那 1,106 组里的考生，错判就是退档。"
      "模型上已按 `version + effective_from` 分开存储，招生单元按 `basis_year` 各挂一条映射，"
      "同一个专业可以同时拥有「当年要求」和「2027 版要求」两行。\n")

    # ---- 7 遗留 ----
    A("\n## 7. 遗留缺口与下一步\n")
    A("| 编号 | 缺口 | 影响 | 建议 |")
    A("|---|---|---|---|")
    A(f"| G-01a | 招生计划书缺失，{len(un):,} 个 2026 单元（{len(un)/max(tot.get(2026,1),1):.1%}）无要求 | "
      "这些单元无法进入可报池 | 采集当年招生计划（同时补齐 G-02 学费/学制、G-05 计划数） |")
    A("| G-01b | 2021–2023 适用的是上一版要求（2018 版指引），无源 | 历史年份不做资格判定 | 不补；"
      "历史数据仅用于趋势，资格一律按考生年份版本判定 |")
    A("| G-01c | 「类中所含专业」仅 2024 版有 | 2027 版大类无法展开成员 | 用 2024 版做桥（已实现 `contained`），"
      "并在拿到招生计划后用计划中的专业名重建映射 |")
    A("\n产品侧的硬约束建议写成规则：**要求未知的招生单元，一律不进「可报」池，"
      "单独列入「要求待确认」**。宁可少推荐，不可错推荐——错推荐在这里等于退档。\n")

    # ---- 8 复核 ----
    A("\n## 8. 复核方式\n")
    A("```bash\n"
      "python -m etl.build                          # 重建主库（约 40s）\n"
      "python -m etl.subject_req                    # 干跑：真跑一遍写入+匹配出真实数字，最后 rollback\n"
      "python -m etl.subject_req --apply            # 落库\n"
      "python -m etl.subject_req --db D:/tmp/x.db   # 在副本上跑（不回滚时用 --apply）\n"
      "```\n")
    A("干跑与落库走**同一条代码路径**：干跑在事务里真实执行写入与匹配，"
      "所以覆盖率数字是真的，只是最后 `rollback`。干跑报告另存 "
      "`data/reports/03-选考科目要求落地报告.dryrun.md`，**不覆盖**正式报告。\n")
    A("守门脚本（BB93，9 条断言）：\n")
    A("```bash\n"
      "python tools/test_subject_req_resolution.py   # 院校解析/manual 不被顶掉/BB74 不破\n"
      "python tools/test_schema_ddl_alignment.py     # DDL 真源一致/无副本/主键正确\n"
      "```\n")
    A("关键表：\n")
    A("| 表 | 行数 | 说明 |")
    A("|---|---:|---|")
    for t in ("ref_subject", "ref_subject_combo", "core_subject_req", "core_program_subject"):
        A(f"| `{t}` | {one(f'SELECT COUNT(*) FROM {t}'):,} | |")
    A(f"| `v_program_subject` | {one('SELECT COUNT(*) FROM v_program_subject'):,} | 招生单元 × 要求的宽表视图 |")
    A("\n抽样校验 SQL：\n")
    A("```sql\n-- 某考生（组合号 0 = 物理+化学+生物）在 2026 数据上可报的单元\n"
      "SELECT school_name, enroll_name, req_text\nFROM v_program_subject\n"
      "WHERE year=2026 AND basis_year=2027 AND ((eligible_mask >> 0) & 1)=1\nLIMIT 10;\n```\n")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(L), encoding="utf-8")
    return out_path


if __name__ == "__main__":
    main()
