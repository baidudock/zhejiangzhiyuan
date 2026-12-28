"""P0 数据地基构建：把多源原始数据重建为带 ID 体系的核心模型。

运行：python -m etl.build
产出：data/gaokao.db
"""
from __future__ import annotations

import difflib
import json
import sqlite3
from collections import defaultdict
from pathlib import Path

from . import sources
from .normalize import (
    _PAREN_TAIL, guess_ownership, guess_school_type, h8, level_from_code, make_lineage_key,
    make_program_id, normalize_major_key, normalize_school_key, split_major_name, to_halfwidth,
)

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "gaokao.db"
SCHEMA = ROOT / "data" / "schema.sql"

# 已核实的控制线（来源：浙江省教育考试院 / 省政府发布，人工录入并交叉比对）
CONTROL_LINES = {
    2021: {"一段线": 495, "二段线": 280},
    2022: {"一段线": 497, "二段线": 280, "特控线": 592},
    2023: {"一段线": 488, "二段线": 274, "特控线": 594},
    2024: {"一段线": 492, "二段线": 269, "特控线": 595},
    2025: {"一段线": 490, "二段线": 268, "特控线": 592},
    2026: {"一段线": 494, "二段线": 266, "特控线": 594},
}

SEG = {"一段": 1, "二段": 2, "提前批": 0, "征求": 3}

# 官方投档线源登记。全部为考试院原始 7 列 xls（学校代号/学校名称/专业代号/
# 专业名称/计划数/分数线/位次），因此可以走同一个读取器。
# 顺序即入库顺序，后面的批次会覆盖前面的同 (year, batch) —— 官方源必须排在
# 历史库之前，否则历史库里那份残缺子集会把官方全量顶掉。
PLAN_SOURCES = [
    (2022, "一段", "data/raw/plan/浙江省2022年普通高校招生普通类第一段平行投档分数线表.xls",
     "official_xls_2022",
     "https://www.zjzs.net/picture/0/plug-in/ueditor/jsp/upload/2022719/1658197940564065496.rar",
     "2022 普通类一段平行投档分数线（考试院 rar 内 xls）"),
    (2023, "一段", "data/raw/plan/zj2023_d1.xls", "official_xls_2023",
     "https://www.zjzs.net/picture/0/plug-in/ueditor/jsp/upload/2023719/1689731170158052765.xls",
     "2023 普通类一段平行投档分数线"),
    (2024, "一段", "data/raw/plan/zj2024_d1.xls", "official_xls_2024",
     "https://www.zjzs.net/art/2024/7/21/art_45_9899.html",
     "2024 普通类一段平行投档分数线"),
    # G-07：2021–2024 二段全部取考试院官方 xls。
    # 此前走 legacy_db，数值经逐条核对与官方表 100% 一致，但来源标签不可回溯。
    (2021, "二段", "data/raw/plan/zj2021_d2.xls", "official_xls_2021",
     "https://www.zjzs.net/art/2021/7/30/art_45_7190.html",
     "2021 普通类二段平行投档分数线"),
    (2022, "二段", "data/raw/plan/zj2022_d2.xls", "official_xls_2022",
     "https://www.zjzs.net/art/2022/7/28/art_155_7372.html",
     "2022 普通类二段平行投档分数线"),
    (2023, "二段", "data/raw/plan/zj2023_d2.xls", "official_xls_2023",
     "https://www.zjzs.net/art/2023/7/28/art_45_2335.html",
     "2023 普通类二段平行投档分数线"),
    (2024, "二段", "data/raw/plan/zj2024_d2.xls", "official_xls_2024",
     "https://www.zjzs.net/art/2024/7/30/art_45_10143.html",
     "2024 普通类二段平行投档分数线"),
    (2025, "二段", "data/raw/plan/zj2025_d2.xls", "official_xls_2025",
     "https://www.zjzs.net/art/2025/7/30/art_155_11489.html",
     "2025 普通类二段平行投档分数线"),
    (2026, "二段", "data/raw/plan/zj2026_d2.xls", "official_xls_2026",
     "https://www.zjzs.net/art/2026/7/30/art_155_12589.html",
     "2026 普通类二段平行投档分数线"),
]

# 一分一段（总分）。category 一律为「普通类」——位次换算只认这一类。
RANK_SOURCES = [
    (2023, "data/raw/plan/rank2023.pdf",
     "https://www.zjzs.net/picture/0/plug-in/ueditor/jsp/upload/2023626/1687749056838007557.pdf"),
    (2024, "data/raw/plan/rank2024.pdf", "https://www.zjzs.net/art/2024/6/26/art_155_9758.html"),
    (2025, "data/raw/plan/rank2025.pdf", "https://www.zjzs.net/attach/0/a5aea92c4e474db78c43d1a86934dd2e.pdf"),
]

# 二段线上未录取考生的残余分数段表。原文明示「表中数字不含录取考生」，
# 它是「剩下还有谁」的分布，不是全量位次表。存进库只为留证与做交叉校验，
# 任何位次换算都不得使用（见 etl/rank.py 的类别白名单）。
RANK_RESIDUAL = (2026, "data/raw/plan/rank2026_d2.pdf",
                 "https://www.zjzs.net/art/2026/7/24/art_155_12574.html",
                 "普通类二段线上未录取")

# 分校/学部后缀白名单（长词优先，避免「医学院」被「医学部」抢先）
_CHILD_SUFFIX = tuple(sorted((
    "医学部", "医学院", "校区", "分校", "威海", "深圳", "苏州", "秦皇岛", "珠海",
    "盘锦", "无锡", "沙河", "宣城", "克拉玛依", "烟台", "荣成", "张家港", "太仓",
    "青岛", "雄安", "研究生院",
), key=len, reverse=True))


def init_db(consent: bool = False) -> sqlite3.Connection:
    """全量重建地基库。危险操作：必须先快照、再显式确认。

    2026-12-05 事故复盘：本脚本曾无条件 unlink 现有 DB，且整份 schema
    会 DROP 章程/军警/就业/计划等所有模块表。现在加两道闸门：
      1. 必须带 --fresh 才允许重建；
      2. 重建前自动用 SQLite backup API 留快照。
    """
    if DB_PATH.exists() and not consent:
        raise RuntimeError(
            "build.py 会删除并重建 data/gaokao.db。拒绝无确认执行。"
            "先运行 python tools/db_snapshot.py create pre_build，"
            "再用 python -m etl.build --fresh 显式确认。"
        )
    if DB_PATH.exists():
        from .schema_guard import emergency_snapshot

        snap = emergency_snapshot(DB_PATH, "pre_build")
        print(f"全量重建前自动快照: {snap}")
        DB_PATH.unlink()
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA.read_text(encoding="utf-8"))
    con.commit()
    return con


# --------------------------------------------------------------------------
class SchoolResolver:
    """把任意来源的院校名解析为稳定的 school_id。"""

    def __init__(self, con: sqlite3.Connection):
        self.con = con
        self.by_key: dict[str, str] = {}
        self.names: list[tuple[str, str]] = []   # (normalized, school_id) 供前缀匹配
        # 增量补数场景（backfill_2021 等）库里已有 SX 编号：
        # seq 必须从 0 往后找真正空闲的号，否则新建院校会撞 SX00001 并抛 UNIQUE。
        # 全量 build 时 core_school 为空，行为与原来完全一致。
        self._occupied = {
            int(sid[2:]) for sid, in con.execute(
                "SELECT school_id FROM core_school WHERE school_id GLOB 'SX[0-9][0-9][0-9][0-9][0-9]'")
        }
        self.seq = 0
        self.created: list[dict] = []
        self._memo: dict[str, tuple[str, str]] = {}
        for sid, name in con.execute("SELECT school_id, name FROM core_school"):
            k = normalize_school_key(name)
            self.by_key.setdefault(k, sid)
            self.names.append((k, sid))
        self.names.sort(key=lambda x: -len(x[0]))

    def _create(self, key: str, raw: str, inherit: str | None = None) -> str:
        while True:
            self.seq += 1
            if self.seq not in self._occupied:
                break
        self._occupied.add(self.seq)
        sid = f"SX{self.seq:05d}"
        if inherit:
            row = self.con.execute(
                "SELECT province, city, level, school_type, ownership FROM core_school WHERE school_id=?",
                (inherit,)).fetchone()
            prov, city, lvl, stype, own = row if row else (None, None, "其他", "综合", "公办")
        else:
            prov, city, lvl, stype, own = None, None, "其他", guess_school_type(key), guess_ownership(key)
        self.con.execute(
            "INSERT INTO core_school(school_id, name, name_raw, province, city, level, school_type,"
            " ownership, match_status, in_zj) VALUES(?,?,?,?,?,?,?,?,'provisional',1)",
            (sid, key, raw, prov, city, lvl, stype, own))
        self.by_key[key] = sid
        self.names.append((key, sid))
        self.created.append({"school_id": sid, "raw": raw, "key": key})
        return sid

    def resolve(self, raw: str) -> tuple[str, str]:
        raw = to_halfwidth(raw).strip()
        hit = self._memo.get(raw)
        if hit:
            return hit
        key = normalize_school_key(raw)
        if key in self.by_key:
            res = (self.by_key[key], "matched")
            self._memo[raw] = res
            return res
        # 括号地点/教学点：华北电力大学(北京)、浙江师范大学(金华职业技术学院教学点)
        # 归入母体院校的省市，但仍是独立招生单元，绝不能合并
        m = _PAREN_TAIL.search(key)
        if m:
            parent_key = key[: m.start()].strip()
            if parent_key in self.by_key:
                sid = self._create(key, raw, inherit=self.by_key[parent_key])
                res = (sid, "provisional_child")
                self._memo[raw] = res
                return res
        # 分校/学部兜底：仅识别明确的后缀，绝不做宽松前缀匹配。
        # 反面教材：用「前缀匹配」会把「浙江大学城市学院」错配到「浙江大学」，
        # 进而让几十所独立学院的招生单元撞在一起，静默丢掉上万条记录。
        for suf in _CHILD_SUFFIX:
            if key.endswith(suf):
                parent = key[: -len(suf)].strip()
            elif key.endswith(f"({suf})"):
                parent = key[: -(len(suf) + 2)].strip()
            else:
                continue
            if parent in self.by_key:
                sid = self._create(key, raw, inherit=self.by_key[parent])
                res = (sid, "provisional_child")
                self._memo[raw] = res
                return res
        # 完全未知：建临时院校
        sid = self._create(key, raw)
        res = (sid, "unmatched")
        self._memo[raw] = res
        return res


# --------------------------------------------------------------------------
def load_moe_schools(con, resolver: SchoolResolver, path: Path):
    rows = sources.read_moe_schools(path)
    for r in rows:
        name = to_halfwidth(r["name"]).strip()
        sid = "S" + r["moe_code"]
        loc = r["location"]
        province = loc if loc.endswith(("省", "市", "自治区", "特别行政区")) else loc
        con.execute(
            "INSERT OR REPLACE INTO core_school(school_id, moe_code, name, name_raw, province, city,"
            " level, authority, school_type, ownership, in_zj, match_status)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,0,'matched')",
            (sid, r["moe_code"], name, name, province, loc, r["level"] or "其他",
             r["authority"], guess_school_type(name), guess_ownership(name, r["remark"])),
        )
        k = normalize_school_key(name)
        resolver.by_key.setdefault(k, sid)
    resolver.names = sorted(
        [(normalize_school_key(n), s) for n, s in con.execute("SELECT name, school_id FROM core_school")],
        key=lambda x: -len(x[0]))
    return len(rows)


def apply_tiers(con, path: Path):
    tiers = sources.read_tier_lists(path)
    def ids(names):
        out = []
        for n in names:
            k = normalize_school_key(n)
            row = con.execute("SELECT school_id FROM core_school WHERE name=?", (n,)).fetchone()
            if row:
                out.append(row[0])
        return out
    for sid in ids(tiers.get("985工程", set())):
        con.execute("UPDATE core_school SET is_985=1 WHERE school_id=?", (sid,))
    for sid in ids(tiers.get("211工程", set())):
        con.execute("UPDATE core_school SET is_211=1 WHERE school_id=?", (sid,))
    for sid in ids(tiers.get("一流大学建设高校", set())):
        con.execute("UPDATE core_school SET is_dfc=1, dfc_type='一流大学' WHERE school_id=?", (sid,))
    for sid in ids(tiers.get("一流学科建设高校", set())):
        con.execute("UPDATE core_school SET is_dfc=1, dfc_type=COALESCE(dfc_type,'一流学科') WHERE school_id=?", (sid,))
    return {k: len(v) for k, v in tiers.items()}


# --------------------------------------------------------------------------
def _program_type(name: str) -> str:
    for kw, t in (("中外合作", "中外合作"), ("定向", "定向"), ("地方专项", "地方专项"),
                  ("三位一体", "三位一体"), ("预科", "预科"), ("少数民族", "预科")):
        if kw in name:
            return t
    return "普通"


class Loader:
    def __init__(self, con, resolver):
        self.con = con
        self.resolver = resolver
        self.prog_cache: dict[tuple[int, str], str] = {}
        self.collision: dict[tuple[int, str], int] = defaultdict(int)
        self.stats = defaultdict(int)
        self.quarantine: list[tuple] = []
        self.batch_id = ""
        self.school_level = dict(con.execute("SELECT school_id, level FROM core_school"))

    def _program(self, year: int, school_id: str, major_name: str, major_code: str,
                 tag: str = "") -> tuple[str, str, str]:
        base, direction = split_major_name(major_name)
        lvl = level_from_code(major_code)
        lineage = make_lineage_key(school_id, base, direction, lvl, tag)
        k = (year, lineage)
        if k in self.prog_cache:
            return self.prog_cache[k], lineage, base
        pid = make_program_id(year, lineage)
        n = self.collision[k]
        if n:
            pid = f"{pid}-{n}"
        self.collision[k] += 1
        self.prog_cache[k] = pid

        enroll_level = "专科" if (lvl == "Z" or self.school_level.get(school_id) == "专科") else "本科"
        mid = "M" + h8(normalize_major_key(base))
        self.con.execute(
            "INSERT OR IGNORE INTO core_major(major_id, name, name_raw, first_year, last_year)"
            " VALUES(?,?,?,?,?)", (mid, normalize_major_key(base), base, year, year))
        self.con.execute(
            "INSERT OR IGNORE INTO core_program(program_id, lineage_key, year, school_id, major_id,"
            " enroll_name, base_name, direction, program_type, enroll_level, variant_tag, plan_total)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
            (pid, lineage, year, school_id, mid, major_name, base, direction,
             _program_type(major_name), enroll_level, tag or None))
        return pid, lineage, base

    def ingest(self, rows, year: int, batch: str, source: str, confidence: float,
               verified: int, school_attr: dict | None = None):
        seg = SEG.get(batch, 0)
        n_ok = 0

        # 预扫描：同一 (院校, 专业名, 方向, 层次) 出现多个专业代号时，
        # 说明该专业在不同选考科目要求下被拆成多个招生单元，必须分别建单元。
        # 例：浙师大「理科试验班类」代号 2/3/4 三行，分数 642/636/616。
        groups: dict[tuple, set] = defaultdict(set)
        prep = []
        for r in rows:
            sid, status = self.resolver.resolve(r["school_name"])
            base, direction = split_major_name(r["major_name"])
            code = str(r.get("major_code", "")).strip()
            lvl = level_from_code(code)
            groups[(sid, base, direction, lvl)].add(code)
            prep.append((sid, status, base, direction, lvl, code))
        multi = {k for k, v in groups.items() if len(v) > 1}
        self.stats["variant_groups"] += len(multi)

        for r, (sid, status, base, direction, lvl, code) in zip(rows, prep):
            score, rank, plan = r.get("score"), r.get("rank"), r.get("plan")
            if status == "unmatched":
                self.stats["school_unmatched"] += 1

            if score is None or score == 0:
                self.quarantine.append((self.batch_id, "Q-01", year, json.dumps(r, ensure_ascii=False),
                                        "投档分为空或为 0"))
                self.stats["reject_score"] += 1
                continue
            if not (100 <= score <= 750):
                self.quarantine.append((self.batch_id, "Q-04", year, json.dumps(r, ensure_ascii=False),
                                        f"投档分越界: {score}"))
                self.stats["reject_score"] += 1
                continue
            if rank is not None and rank <= 0:
                rank = None

            tag = f"#{code}" if (sid, base, direction, lvl) in multi else ""
            pid, _, _ = self._program(year, sid, r["major_name"], code, tag)
            is_full = 0 if rank is None else 1

            try:
                self.con.execute(
                    "INSERT INTO admit_record(year, program_id, batch, segment, min_score, min_rank,"
                    " plan_count, is_full, source, confidence, verified) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (year, pid, batch, seg, score, rank, plan, is_full, source, confidence, verified))
            except sqlite3.IntegrityError:
                self.quarantine.append((self.batch_id, "Q-03", year, json.dumps(r, ensure_ascii=False),
                                        "重复记录 (year, program_id, batch)"))
                self.stats["reject_dup"] += 1
                continue

            self.con.execute(
                "INSERT OR IGNORE INTO admit_plan(plan_id, year, program_id, batch, segment,"
                " plan_count, source, confidence) VALUES(?,?,?,?,?,?,?,?)",
                (f"{pid}-{batch}", year, pid, batch, seg, plan, source, confidence))
            n_ok += 1
        self.stats[f"{year}_{batch}"] = n_ok
        return n_ok

    def enrich_schools(self, attr_rows):
        """用 2025 合并版里的 主管部门/所在地/办学层次/备注 补全院校属性。"""
        for r in attr_rows:
            sid, _ = self.resolver.resolve(r["school_name"])
            sets, vals = [], []
            if r.get("location"):
                sets += ["city=?", "province=?"]
                vals += [r["location"], r["location"]]
            if r.get("level") in ("本科", "专科"):
                sets.append("level=?")
                vals.append(r["level"])
            if r.get("authority"):
                sets.append("authority=?")
                vals.append(r["authority"])
            rm = r.get("remark", "")
            if "985" in rm:
                sets.append("is_985=1")
            if "211" in rm:
                sets.append("is_211=1")
            if "双一流" in rm:
                sets.append("is_dfc=1")
            if sets:
                vals.append(sid)
                self.con.execute(f"UPDATE core_school SET {', '.join(sets)} WHERE school_id=?", vals)


# --------------------------------------------------------------------------
def load_score_rank(con, path: Path, year: int, category: str = "普通类"):
    rows = sources.read_score_rank_pdf(path, year)
    con.executemany(
        "INSERT OR REPLACE INTO admit_score_rank(year, category, score, count_at_score,"
        " cumulative, source, confidence) VALUES(?,?,?,?,?,?,?)",
        [(year, category, r["score"], r["count"], r["cumulative"],
          "official_pdf", 1.0) for r in rows])
    return len(rows)


def load_control_lines(con):
    n = 0
    for year, lines in CONTROL_LINES.items():
        for name, score in lines.items():
            # 必须限定 category='普通类'：2026 年还存了一张「二段线上未录取」
            # 的残余分布表，同分不同累计，不加限定会静默取到错的那张。
            row = con.execute(
                "SELECT cumulative FROM admit_score_rank"
                " WHERE year=? AND category='普通类' AND score=?", (year, score)).fetchone()
            con.execute(
                "INSERT OR REPLACE INTO admit_control_line(year, category, line_name, score,"
                " rank_at, source) VALUES(?,?,?,?,?,?)",
                (year, "普通类", name, score, row[0] if row else None,
                 "官方公布(人工录入,已交叉核对)"))
            n += 1
    return n


def cross_check_score_rank(con) -> list[tuple]:
    """分数与位次互检：位次必须落在 (cum(score+1), cum(score)] 内。

    官方投档线表偶有 (分数, 位次) 不自洽的行——2023 年有 6 行，位次比该分数
    对应的区间差约 2–3 千名。这类行不丢：位次是推荐引擎实际使用的量，分数
    只用于展示，所以保留记录、登记异常，让下游知道这一行的分数不可信。
    """
    from .rank import RankEngine

    eng = RankEngine(con)
    out = []
    for y in eng.years():
        t = eng.tables[y]
        rows = con.execute(
            "SELECT r.record_id, p.year, r.batch, s.name, p.enroll_name, r.min_score, r.min_rank"
            " FROM admit_record r JOIN core_program p ON p.program_id=r.program_id"
            " JOIN core_school s ON s.school_id=p.school_id"
            " WHERE p.year=? AND r.min_rank IS NOT NULL AND r.min_score IS NOT NULL", (y,)).fetchall()
        for rid, _y, batch, school, major, score, rank in rows:
            lo, hi = t.score_to_rank(score)
            if not (lo <= rank <= hi):
                out.append((f"Q-05-{y}", "Q-05", y,
                            json.dumps({"school_name": school, "major_name": major,
                                        "batch": batch, "score": score, "rank": rank,
                                        "expected": [lo, hi]}, ensure_ascii=False),
                            f"分数与位次不自洽：{score} 分应为位次 {lo:,}–{hi:,}，实为 {rank:,}"))
    return out


_STEM_TOKENS = ("职业技术大学", "职业技术学院", "高等专科学校", "职业学院",
                "专科学校", "大学", "学院", "师范", "文理")

# 办学类型词：目标校的类型词必须是源校类型词的子集，否则不是更名而是两所学校。
# 反例：合肥学院 → 合肥师范学院（合肥学院实际更名为合肥大学）；
#       重庆科技学院 → 重庆科技职业学院（实际更名为重庆科技大学）。
_TYPE_TOKENS = ("师范", "医科", "医药", "医学", "理工", "财经", "政法", "艺术", "体育",
                "外语", "民族", "职业", "农林", "农业", "工业", "建筑", "交通", "铁道",
                "水利", "电力", "邮电", "电子", "航空", "航天", "海事", "海洋", "矿业",
                "石油", "化工", "地质", "冶金", "纺织", "轻工", "机械", "信息", "科技")


def _type_tokens(name: str) -> set[str]:
    return {t for t in _TYPE_TOKENS if t in name}


def _stem(name: str) -> str:
    s = name
    for t in _STEM_TOKENS:
        if s.endswith(t) and len(s) > len(t) + 1:
            s = s[: -len(t)]
            break
    for t in _STEM_TOKENS:
        if s.endswith(t) and len(s) > len(t) + 1:
            s = s[: -len(t)]
            break
    return s


def merge_renames(con) -> list[dict]:
    """合并「院校更名 / 升格」造成的重复院校。

    安全边界（缺一不可）：
      1. 待合并院校必须是 provisional（未命中教育部现行名录），且名称不含括号地点
      2. 两校招生年份必须完全不重叠（更名不可能同年并存）
      3. 词干（剥离 大学/学院/职业技术/师范/文理）必须一致
      4. 同词干多候选时，取名称相似度最高者
    每一次合并都写入 core_school_alias 与 ops_data_issue，可审计、可回滚。
    """
    prov = con.execute("""
        SELECT s.school_id, s.name, MIN(p.year), MAX(p.year), COUNT(*)
        FROM core_school s JOIN core_program p ON p.school_id = s.school_id
        WHERE s.match_status = 'provisional' AND s.name NOT LIKE '%(%' AND s.name NOT LIKE '%（%'
        GROUP BY s.school_id""").fetchall()
    tgt = con.execute("""
        SELECT s.school_id, s.name, MIN(p.year), MAX(p.year)
        FROM core_school s JOIN core_program p ON p.school_id = s.school_id
        WHERE s.match_status = 'matched'
        GROUP BY s.school_id""").fetchall()

    plans = []
    for sid, name, y0, y1, n in prov:
        st = _stem(name)
        best, best_r = None, 0.0
        for tid, tname, t0, t1 in tgt:
            if not (t0 > y1 or y0 > t1):
                continue                       # 年份重叠，不可能是更名
            if _stem(tname) != st:
                continue
            if not _type_tokens(tname) <= _type_tokens(name):
                continue                       # 类型词不同，是两所学校而非更名
            r = difflib.SequenceMatcher(None, name, tname).ratio()
            if r > best_r:
                best, best_r = (tid, tname), r
        if best and best_r >= 0.40:
            plans.append({"old_id": sid, "old": name, "new_id": best[0], "new": best[1],
                          "ratio": round(best_r, 3), "records": n, "years": f"{y0}-{y1}"})

    # 改 program_id 会同时波及 record/plan 子表，必须在关闭外键的窗口内完成，
    # 否则父子指针在语句之间必然短暂失配。
    con.commit()
    con.execute("PRAGMA foreign_keys = OFF")

    done, skipped = [], []
    for p in plans:
        progs = con.execute(
            "SELECT program_id, year, base_name, direction, enroll_level, variant_tag"
            " FROM core_program WHERE school_id=?", (p["old_id"],)).fetchall()
        ok_all = True
        for pid, year, base, direction, lvl, tag in progs:
            lk2 = make_lineage_key(p["new_id"], base, direction,
                                   "Z" if lvl == "专科" else "B", tag or "")
            pid2 = f"{year}-{lk2}"
            if con.execute("SELECT 1 FROM core_program WHERE program_id=?", (pid2,)).fetchone():
                ok_all = False
                break
        if not ok_all:
            skipped.append(p)
            continue
        for pid, year, base, direction, lvl, tag in progs:
            lk2 = make_lineage_key(p["new_id"], base, direction,
                                   "Z" if lvl == "专科" else "B", tag or "")
            pid2 = f"{year}-{lk2}"
            con.execute("UPDATE core_program SET program_id=?, lineage_key=?, school_id=?"
                        " WHERE program_id=?", (pid2, lk2, p["new_id"], pid))
            con.execute("UPDATE admit_record SET program_id=? WHERE program_id=?", (pid2, pid))
            for plan_id, batch in con.execute(
                    "SELECT plan_id, batch FROM admit_plan WHERE program_id=?", (pid,)).fetchall():
                con.execute("UPDATE admit_plan SET program_id=?, plan_id=? WHERE plan_id=?",
                            (pid2, f"{pid2}-{batch}", plan_id))
        con.execute("INSERT OR REPLACE INTO core_school_alias(alias, school_id, alias_type, source)"
                    " VALUES(?,?,'rename','auto_stem')", (p["old"], p["new_id"]))
        con.execute("DELETE FROM core_school WHERE school_id=?", (p["old_id"],))
        con.execute(
            "INSERT OR REPLACE INTO ops_data_issue(issue_id, severity, domain, entity, year,"
            " rule_code, description, impact, suggestion, status)"
            " VALUES(?,?,?,?,?,?,?,?,?,'open')",
            (f"I-RENAME-{p['old_id']}", "medium", "school", p["old"], None, "Q-10",
             f"疑似更名：{p['old']} → {p['new']}（相似度 {p['ratio']}，年份 {p['years']}）",
             f"已自动合并 {p['records']} 条招生单元；若判断错误将导致跨年趋势错位",
             "请人工核对教育部批复文件确认后，将 status 置为 fixed"))
        done.append(p)

    con.commit()
    con.execute("PRAGMA foreign_keys = ON")
    return done, skipped


def finalize(con):
    # 先聚合再回填。不要用相关子查询逐行扫描——3000 所院校 × 6 万招生单元
    # 的相关子查询会退化成上亿次行扫描，直接把构建拖到超时。
    con.execute("DROP TABLE IF EXISTS _agg_school")
    con.execute("""CREATE TEMP TABLE _agg_school AS
        SELECT school_id, COUNT(*) AS c, MIN(year) AS fy, MAX(year) AS ly
        FROM core_program GROUP BY school_id""")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS _ix_agg_s ON _agg_school(school_id)")
    con.execute("""UPDATE core_school SET
        in_zj      = CASE WHEN _agg_school.school_id IS NULL THEN 0 ELSE 1 END,
        first_year = _agg_school.fy,
        latest_year= _agg_school.ly
        FROM (SELECT school_id, fy, ly FROM _agg_school) AS _agg_school
        WHERE _agg_school.school_id = core_school.school_id""")

    con.execute("DROP TABLE IF EXISTS _agg_major")
    con.execute("""CREATE TEMP TABLE _agg_major AS
        SELECT major_id, COUNT(*) AS c, MIN(year) AS fy, MAX(year) AS ly
        FROM core_program GROUP BY major_id""")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS _ix_agg_m ON _agg_major(major_id)")
    con.execute("""UPDATE core_major SET
        first_year    = _agg_major.fy,
        last_year     = _agg_major.ly,
        program_count = _agg_major.c
        FROM (SELECT major_id, fy, ly, c FROM _agg_major) AS _agg_major
        WHERE _agg_major.major_id = core_major.major_id""")

    con.execute("DROP TABLE IF EXISTS _agg_plan")
    con.execute("""CREATE TEMP TABLE _agg_plan AS
        SELECT program_id, SUM(plan_count) AS s FROM admit_plan GROUP BY program_id""")
    con.execute("CREATE UNIQUE INDEX IF NOT EXISTS _ix_agg_p ON _agg_plan(program_id)")
    con.execute("""UPDATE core_program SET plan_total = COALESCE(_agg_plan.s, 0)
        FROM (SELECT program_id, s FROM _agg_plan) AS _agg_plan
        WHERE _agg_plan.program_id = core_program.program_id""")
    con.commit()


def register_batch(con, batch_id, path, dataset, year, total, ok, rej, url=None, note=None):
    con.execute(
        "INSERT OR REPLACE INTO ops_import_batch(batch_id, source_file, source_url, file_sha256,"
        " dataset, year, rows_total, rows_ok, rows_rejected, note) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (batch_id, str(path.relative_to(ROOT)) if path else None, url,
         sources.sha256(path) if path and path.exists() else None,
         dataset, year, total, ok, rej, note))


# --------------------------------------------------------------------------
def main():
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--fresh", action="store_true",
                    help="确认删除并全量重建 data/gaokao.db（会先自动快照）")
    args = ap.parse_args()
    con = init_db(consent=args.fresh)
    resolver = SchoolResolver(con)

    # 1. 院校主数据
    moe_path = ROOT / "data" / "raw" / "school_lists" / "全国普通高等学校名单.xls"
    n_moe = load_moe_schools(con, resolver, moe_path)
    register_batch(con, "B01-moe", moe_path, "school", 2026, n_moe, n_moe, 0,
                   note="教育部全国普通高等学校名单（截至2026-06-17）")

    # 2. 层次标注
    tier_path = ROOT / "data" / "raw" / "school_lists" / "高校层次名单.xlsx"
    tier_stat = apply_tiers(con, tier_path)
    register_batch(con, "B02-tier", tier_path, "ref", None,
                   sum(tier_stat.values()), sum(tier_stat.values()), 0,
                   note=f"985/211/双一流 标注: {tier_stat}")

    L = Loader(con, resolver)
    covered: set[tuple[int, str]] = set()

    # 3. 2025 合并版（一段全量 + 院校属性）
    p2025 = ROOT / "data" / "raw" / "2025" / "浙江省2025年普通高校招生普通类第一段平行投档分数线表（合并版）.xlsx"
    rows25 = sources.read_2025_merged(p2025)
    L.enrich_schools(rows25)
    L.batch_id = "B03-zj2025-1"
    ok25 = L.ingest(rows25, 2025, "一段", "official_xlsx_2025", 1.0, 1)
    covered.add((2025, "一段"))
    register_batch(con, L.batch_id, p2025, "record", 2025, len(rows25), ok25, len(rows25) - ok25,
                   note="2025 普通类一段平行投档分数线（合并版，含主管部门/所在地/层次）")

    # 4. 官方历史投档线（2022–2024 一段、2025–2026 二段）
    for y, b, rel, tag, url, note in PLAN_SOURCES:
        p = ROOT / rel
        rows = sources.read_zj_tdx_xls(p)
        L.batch_id = f"B1{tag[-4:]}-{b}"
        ok = L.ingest(rows, y, b, tag, 1.0, 1)
        covered.add((y, b))
        register_batch(con, L.batch_id, p, "record", y, len(rows), ok, len(rows) - ok,
                       url=url, note=note)

    # 5. 2026 一段（官方原始 xls）
    p2026 = ROOT / "data" / "raw" / "2026" / "浙江省2026年普通高校招生普通类第一段平行投档分数线表.xls"
    rows26 = sources.read_zj_tdx_xls(p2026)
    L.batch_id = "B05-zj2026-1"
    ok26 = L.ingest(rows26, 2026, "一段", "official_xls_2026", 1.0, 1)
    covered.add((2026, "一段"))
    # 用最新一年的省内招生代号回填 zj_code（仅作对照，跨年可变）
    zj = {}
    for r in rows26:
        sid, _ = L.resolver.resolve(r["school_name"])
        zj.setdefault(sid, r["school_code"])
    con.executemany("UPDATE core_school SET zj_code=? WHERE school_id=?", [(c, s) for s, c in zj.items()])
    register_batch(con, L.batch_id, p2026, "record", 2026, len(rows26), ok26, len(rows26) - ok26,
                   url="https://www.zjzs.net/attach/0/22238acf41fe4b17b534e4c1f258846d.xls",
                   note="2026 普通类一段平行投档分数线（考试院原始 xls）")

    # 6. 历史库补剩余年份/批次。
    #    官方源已覆盖的 (year, batch) 一律跳过——历史库 2021/2023/2024 的「一段」
    #    只有浙江省内约 100 所院校，是残缺子集，混进来会让趋势分析系统性偏向省内高校。
    legacy_path = ROOT / "universities.db"
    if not legacy_path.exists():
        legacy_path = ROOT.parent / "zhejiangzhiyuan_archive" / "legacy_assets" / "2026-12-28" / "universities.db"
    legacy = sources.read_legacy_db(legacy_path)
    groups = defaultdict(list)
    for r in legacy:
        if (r["year"], r["batch"]) in covered:
            continue
        groups[(r["year"], r["batch"])].append(r)
    for (y, b), rs in sorted(groups.items()):
        L.batch_id = f"B04-legacy-{y}-{b}"
        ok = L.ingest(rs, y, b, "legacy_db", 0.8 if b == "一段" else 0.75, 0)
        register_batch(con, L.batch_id, legacy_path, "record", y, len(rs), ok, len(rs) - ok,
                       note=f"历史库 {y} {b}，来源文件未留存，血缘不完整")

    # 7. 一分一段
    prank = ROOT / "data" / "raw" / "2026" / "浙江省2026年普通高校招生成绩分数段表(总分).pdf"
    n_rank = load_score_rank(con, prank, 2026)
    register_batch(con, "B06-rank2026", prank, "score_rank", 2026, n_rank, n_rank, 0,
                   url="https://www.zjzs.net/attach/0/2af4db3ba885492fa7a607469eb75800.pdf",
                   note="2026 成绩分数段表（总分）")
    for y, rel, url in RANK_SOURCES:
        p = ROOT / rel
        n = load_score_rank(con, p, y)
        register_batch(con, f"B06-rank{y}", p, "score_rank", y, n, n, 0, url=url,
                       note=f"{y} 成绩分数段表（总分）")
    ry, rel, url, cat = RANK_RESIDUAL
    p = ROOT / rel
    n = load_score_rank(con, p, ry, cat)
    register_batch(con, f"B08-rank{ry}-d2", p, "score_rank", ry, n, n, 0, url=url,
                   note=f"{ry} 二段线上未录取考生分数段表（残余分布，禁止用于位次换算）")

    # 8. 控制线
    n_cl = load_control_lines(con)
    register_batch(con, "B07-control", None, "ref", None, n_cl, n_cl, 0,
                   note="2021-2026 普通类分段线/特控线，人工录入并交叉核对")

    # 9. 分数×位次互检（依赖一分一段，必须放在第 7 步之后）
    q05 = cross_check_score_rank(con)
    if q05:
        con.executemany(
            "INSERT INTO qc_quarantine(batch_id, rule_code, year, payload, reason) VALUES(?,?,?,?,?)",
            q05)
        print(f"  分数×位次不自洽: {len(q05)} 行（已登记，记录保留）")

    # 10. 院校更名合并（必须在 finalize 之前，否则统计口径不对）
    done, skipped = merge_renames(con)

    # 11. 隔离区 + 收尾
    con.executemany(
        "INSERT INTO qc_quarantine(batch_id, rule_code, year, payload, reason) VALUES(?,?,?,?,?)",
        L.quarantine)
    finalize(con)
    con.commit()

    print("=" * 66)
    print(f"DB: {DB_PATH}")
    for t in ("core_school", "core_school_alias", "core_major", "core_program",
              "admit_plan", "admit_record", "admit_score_rank", "admit_control_line"):
        print(f"  {t:<22}{con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]:>8}")
    print(f"  {'qc_quarantine':<22}{len(L.quarantine):>8}")
    print(f"  更名合并: 成功 {len(done)} 所 / 跳过 {len(skipped)} 所")
    for p in done:
        print(f"    {p['old']} → {p['new']}  ({p['records']} 单元, {p['years']}, r={p['ratio']})")
    for p in skipped:
        print(f"    [跳过] {p['old']} → {p['new']}  存在 program_id 冲突")
    print(f"  拒绝行原因分布: {dict((k, v) for k, v in L.stats.items() if k.startswith('reject'))}")
    con.close()


if __name__ == "__main__":
    main()
