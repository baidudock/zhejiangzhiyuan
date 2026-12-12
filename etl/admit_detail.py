"""G-03：把《投档及专业录取情况》三册的内容落库。

运行：python -m etl.admit_detail
前置：data/gaokao.db 已由 etl.build 建好

本模块对 admit_record 做的是 **UPDATE** 而非 INSERT：主键数据（投档最低分、
位次、计划数）仍以考试院 xls 为准，这里只补三样 xls 里没有的东西：
  · avg_score     该专业全部录取考生的总分均值
  · min_score_s2 / min_rank_s2   二段续投的分数与位次
  · core_program.duration        学制
以及一项口径核对：
  · admit_count   书上的「录取人数」栏 = 执行计划数，不是实际报到人数

为什么必须核对口径：如果误当成「实际录取人数」，用
`admit_count < plan_count` 算退档人数会得出「所有专业都在退档」的荒唐结论。
书第 5 页考生须知原文写得很清楚：「『录取人数』（即执行计划数）」。
真正的退档风险只能靠「投档数 > 计划数」按投档比例反推，见 05 报告。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path

from . import sources
from .normalize import normalize_school_key, to_halfwidth

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "gaokao.db"

BOOKS = [
    (2023, "data/raw/plan/rec2023_new.pdf",
     "https://www.zjzs.net/art/2026/6/22/art_155_12417.html"),
    (2024, "data/raw/plan/rec2024_new.pdf",
     "https://www.zjzs.net/art/2026/6/22/art_155_12417.html"),
    (2025, "data/raw/plan/rec2025_new.pdf",
     "https://www.zjzs.net/art/2026/6/22/art_155_12417.html"),
]


# --------------------------------------------------------------------------
def _merged_targets(con: sqlite3.Connection) -> dict[str, str]:
    """已归并院校 → 最终现行院校（G-03e）。

    `core_school.merged_into` 指向现行记录；可能存在多跳，这里解析到终点。
    旧库没有该列时返回空字典。
    """
    try:
        rows = con.execute(
            "SELECT school_id, merged_into FROM core_school"
            " WHERE merged_into IS NOT NULL AND merged_into <> ''").fetchall()
    except sqlite3.Error:
        return {}
    nxt = {a: b for a, b in rows}
    out: dict[str, str] = {}
    for start in nxt:
        cur, seen, hops = start, {start}, 0
        while cur in nxt and hops < 5:
            cur = nxt[cur]
            hops += 1
            if cur in seen:
                break
            seen.add(cur)
        out[start] = cur
    return out


def _load_school_map(con: sqlite3.Connection) -> dict[str, list[str]]:
    """院校规范键 → school_id 列表（同键多 ID 时保留全部，交给消歧逻辑）。

    已归并的记录**不作为解析目标**：它的招生单元已经全部迁走，
    再命中它只会得到 0 个候选、整行被丢弃（G-03e 的成因）。
    旧校名由 core_school_alias 指向现行记录，走 alias 分支。
    """
    m: dict[str, list[str]] = defaultdict(list)
    merged = _merged_targets(con)
    for sid, name in con.execute("SELECT school_id, name FROM core_school"):
        if sid in merged:
            continue
        m[normalize_school_key(name)].append(sid)
    return m


def _load_code_map(con: sqlite3.Connection) -> dict[str, str]:
    """浙江省院校代码 → school_id。

    这是最可靠的一把钥匙：书上的「院校代号」与 core_school.zj_code 同源，
    不受院校简称、更名、书年份差异影响。中国地质大学(北京/武汉)、
    中国石油大学(北京/华东/克拉玛依) 这类在书上只印简称的，靠名称永远
    歧义，靠代码一行就定死。

    已归并院校的代码改指现行记录，否则代号会解析到没有历史单元的那条。
    """
    m: dict[str, str] = {}
    merged = _merged_targets(con)
    for sid, code in con.execute(
            "SELECT school_id, zj_code FROM core_school WHERE zj_code IS NOT NULL"):
        m[str(code).strip()] = merged.get(sid, sid)
    return m


def _load_alias_map(con: sqlite3.Connection) -> dict[str, str]:
    """更名前的旧校名规范键 → school_id。"""
    m: dict[str, str] = {}
    try:
        for alias, sid in con.execute("SELECT alias, school_id FROM core_school_alias"):
            if alias and sid:
                m[normalize_school_key(alias)] = sid
    except sqlite3.OperationalError:
        pass
    return m


def _place_ok(place: str | None, sids: list[str], con: sqlite3.Connection) -> list[str]:
    """用书上印的「地点」在多个同名候选中筛。

    书上的 place 形如 `北京)(北京`、`华东)(山东·青岛`、`武汉)(湖北·武汉`，
    是「校区括号 + 省市」被排版粘连的结果；按 `(` 切碎取片段，
    片段里出现候选院校的 province 或 city 即视为命中。
    只做**筛选**不做**排序**：宁可筛成 0 个（回退到别的策略）也不猜。
    """
    if not place or len(sids) < 2:
        return sids
    frags = [f.strip() for f in place.replace(")", "(").split("(") if f.strip()]
    keep = []
    for sid in sids:
        row = con.execute("SELECT province, city FROM core_school WHERE school_id=?",
                          (sid,)).fetchone()
        if not row:
            continue
        prov, city = row[0] or "", row[1] or ""
        prov_key = prov.rstrip("省市自治区")
        city_key = city.rstrip("市")
        if any((prov_key and prov_key in f) or (city_key and city_key in f) for f in frags):
            keep.append(sid)
    return keep


def _pick_school(cands: list[str], year: int, con: sqlite3.Connection,
                 place: str | None = None) -> str | None:
    """同一年份同一校名只应有一个 school_id；多个时优先该年真正招过生的那个。

    `place` 是书上印的地点，用于在同名候选（中国地质大学/中国石油大学）中筛。
    """
    if not cands:
        return None
    if len(cands) > 1 and place:
        cands = _place_ok(place, cands, con)
        if not cands:
            return None
    if len(cands) == 1:
        return cands[0]
    hit = con.execute(
        "SELECT school_id, COUNT(*) c FROM core_program WHERE year=? AND school_id IN (%s)"
        " GROUP BY school_id ORDER BY c DESC" % ",".join("?" * len(cands)),
        (year, *cands)).fetchall()
    return hit[0][0] if hit else cands[0]


def _match_program(con: sqlite3.Connection, year: int, school_id: str, major: str,
                   cache: dict) -> list[tuple[str, str | None]]:
    """在 core_program 里按 院校+年份+招生专业全名 找招生单元，返回全部候选。

    关键：**不能只取第一条**。同一所院校同一年会因「选考科目要求不同」把
    同名专业拆成多个招生单元（3 个专业代号），xls 里是 3 行，分数各不相同。
    这里返回全部候选，由调用方用「书上的选考科目要求」消歧；
    消歧不了就全部跳过，宁可少一条也不猜错——错配会把两段分数线混成一条，
    进而污染整个位次换算。
    """
    key = (year, school_id, major)
    if key in cache:
        return cache[key]
    rows = con.execute(
        "SELECT program_id, enroll_name FROM core_program WHERE year=? AND school_id=?",
        (year, school_id)).fetchall()
    exact = [(pid, nm) for pid, nm in rows if nm == major]
    if not exact:
        norm = to_halfwidth(major).replace(" ", "")
        exact = [(pid, nm) for pid, nm in rows
                 if to_halfwidth(nm or "").replace(" ", "") == norm]
    cache[key] = exact
    return exact


def _disambiguate(con, year, cands, r):
    """多个候选取一个。返回 (program_id|None, admit_record 行|None)。

    目标批次直接取 `r["batch"]`（sources 已按章节判定为 提前批/一段/二段）。
    这一步不能省——同一专业会在提前批和平行批各投一次，分数差很多：
    2023 东北师大「汉语言文学(师范)」提前批 663/6957、平行批 660/8109，
    2023 浙师大「小学教育(师范)」提前批 643/16867、平行批 598/54449。
    拿提前批的 643 去对平行批的 643 能对上，就说明我们在比错的东西。

    两条通道的 record 空间是**互斥**的：
      · 平行批（一段/二段）——xls 有记录，本函数负责挑出对的那一条去 UPDATE
      · 提前批——xls 从来没有，库里必然查不到，只能新建一条

    **不能把查询限定在 `batch=r["batch"]`**。反例（2023 江西科技学院「学前教育」）：
    书上同名两行，本科 537/121581 录 5 人、专科 413/235786 录 36 人；
    库内是两个 program，本科在 batch='一段'、专科在 batch='二段'。
    若按 r["batch"]（两行都是 '一段'，因为都有 s1 位次）去查，
    第二行只看到本科那一条，就把 537 覆写成 413。
    正确做法是跨段位取全部候选记录，用分数对齐——分数本身就是
    区分本科/专科的最强信号（差 100 分以上），比段位标签可靠。

    消歧优先级（越靠前越可信）：
      1. 候选只一个 → 直接用
      2. 按 (min_score, min_rank) 与书上完全一致的唯一匹配
      3. 按 min_rank 一致（分数可能因同分处理±1）
      4. 按 min_score 一致的唯一匹配
      5. 只有一个候选有投档记录 → 用它
      6. 都不成 → 放弃，计入 ambiguous

    第 6 条是刻意的：有些同名单元（如浙江广厦「建筑设计」）在 xls 里
    根本一行都没有分数，任何启发式都会猜错。少一条不影响结论，
    错一条会让两个招生单元的分数线混成一条。

    提前批特例：该批次里一个 record 都不会有，`len(pids) > 1` 时也无法
    用分数对齐（既无历史分可比，就没有消歧依据）。此时唯一安全的做法是
    **只接受单一候选**，多候选一律跳过——宁可少一批提前批数据，
    也不能把 A 专业的提前批分数挂到 B 专业名下。代价是提前批覆盖不完整，
    已在 G-06 登记为「提前批缺失」，不重复计。
    """
    pids = [c[0] for c in cands]
    ph = ",".join("?" * len(pids))
    # 跨段位查询：同一年同一 program 在同批次最多一条（uq_record），
    # 但一段/二段是两条不同记录，必须都拿出来参与对齐。
    recs = con.execute(
        "SELECT record_id, program_id, min_score, min_rank, plan_count, batch"
        f" FROM admit_record WHERE year=? AND program_id IN ({ph})",
        (year, *pids)).fetchall()
    by_pid = {x[1]: (x[0], x[2], x[3], x[4], x[5]) for x in recs}

    # 提前批：库里必无记录，多候选无依据可消歧
    if r["batch"] == "提前批":
        if len(pids) == 1:
            return pids[0], None
        return None, None

    if len(pids) == 1:
        return pids[0], by_pid.get(pids[0])
    if not by_pid:
        return None, None

    sc, rk = r["s1_min"], r["s1_rank"]
    if sc is None:
        # 只参加二段投档的行（值个数=6 的那类）：改用二段分数对齐
        sc, rk = r["s2_min"], r["s2_rank"]
    if sc is not None:
        hit = [p for p, v in by_pid.items()
               if v[1] == sc and (rk is None or v[2] == rk)]
        if len(hit) == 1:
            return hit[0], by_pid[hit[0]]
        if rk is not None:
            hit = [p for p, v in by_pid.items() if v[2] == rk]
            if len(hit) == 1:
                return hit[0], by_pid[hit[0]]
        hit = [p for p, v in by_pid.items() if v[1] == sc]
        if len(hit) == 1:
            return hit[0], by_pid[hit[0]]
    with_rec = [p for p, v in by_pid.items() if v[1] is not None]
    if len(with_rec) == 1:
        return with_rec[0], by_pid[with_rec[0]]
    return None, None


def _resolve_school(r: dict, cmap: dict[str, str], smap: dict[str, list[str]],
                    amap: dict[str, str], con, year: int) -> tuple[str | None, str]:
    """把书上的一行院校信息解析成 school_id。返回 (school_id|None, 命中方式)。

    三级依次尝试，越靠前越可靠：
      1. code    院校代号 == core_school.zj_code        —— 唯一、跨年稳定
      2. name    校名规范化后精确命中（多候选时用地点筛）
      3. alias   命中 core_school_alias 里的更名旧称
    失败才算未匹配。之所以不把「名称模糊匹配」放进来：编辑距离法会把
    「浙江师范大学」错配到「浙江师范大学行知学院」，错配的后果是两所
    学校的分数线被合并，比缺失严重得多。
    """
    code = (r.get("school_code") or "").strip()
    if code and code in cmap:
        return cmap[code], "code"

    key = normalize_school_key(r["school_name"])
    sid = _pick_school(smap.get(key, []), year, con, r.get("school_place"))
    if sid:
        return sid, "name"

    sid = amap.get(key)
    if sid:
        return sid, "alias"
    return None, "miss"


def twin_seg2_exists(con, year: int, pid: str, s1_score: int | None,
                     s1_rank: int | None) -> bool:
    """库里是否已有与 s1 完全同值的二段记录。

    ★ G-03f：一段投档分若与同年同专业的二段投档分完全相同，说明这列其实是
    二段值被 sources 误记成 s1（一段），**绝不能据此新建一段记录**。
    一个招生单元一年只可能有一个批次的投档线；两批都有值时数值必不同。
    实测 2023–2025 有 13,735 条属于这种，其中 69 条分数高于一段线，
    光靠段线守不住，必须有这道同值守卫。
    `min_rank IS ?` 是 SQLite 的 NULL 安全比较，位次为空也能正确对齐。
    """
    return con.execute(
        "SELECT 1 FROM admit_record WHERE year=? AND program_id=? "
        "AND batch='二段' AND min_score=? AND min_rank IS ?",
        (year, pid, s1_score, s1_rank)).fetchone() is not None


def _write_split_batch(con, year: int, pid: str, r: dict) -> int:
    """把「一段+二段同印一行」的分数分别写进各自的记录。

    背景：一段投档未满时，剩余计划会转入二段续投。书上的表格对这类专业
    **只印一行**，一段最低分/位次 与 二段最低分/位次 并排给出：
      温州医科大学 临床药学 一段 596/55972、二段 580/75732（2025）
    而考试院 xls 里这是**两条独立记录**（batch 不同）。

    旧逻辑「选一条记录写全」会二选一，必然丢一半信息；批次守卫又把这类
    整行丢掉（2025 有 146 行）。这里按值分写：
      · min_score/min_rank ← 一段值，写进 batch='一段'（没有则新建）
      · min_score_s2/min_rank_s2 ← 二段值，追加到 batch='二段'

    返回写入的条数（0 表示这条行没有可利用的分数）。
    """
    s1s, s1r = r.get("s1_min"), r.get("s1_rank")
    s2s, s2r = r.get("s2_min"), r.get("s2_rank")
    if s1s is None and s2s is None:
        return 0
    n = 0

    if s1s is not None:
        cur = con.execute(
            "SELECT record_id FROM admit_record WHERE year=? AND program_id=? AND batch='一段'",
            (year, pid)).fetchone()
        if cur:
            con.execute("UPDATE admit_record SET min_score=?, min_rank=?, is_full=?"
                        " WHERE record_id=?",
                        (s1s, s1r, 1 if s1r is not None else 0, cur[0]))
            n += 1
        else:
            # ★ G-03f 同值守卫：若库里已有**二段**记录与 s1 完全同值，
            #   这一列就是二段值被 sources 误记成 s1（一段），不能新建一段行。
            #   实测 2023–2025 有 13,735 条属于这种；它们的分数多在 445–476，
            #   远低于当年一段线，但仍有 69 条高于一段线，光靠段线守不住。
            #   一个招生单元一年只可能有一个批次的投档线；两批都有值时数值必不同。
            if twin_seg2_exists(con, year, pid, s1s, s1r):
                n += 1  # 视作已处理：信息无损，二段行本来就带着同值
            else:
                con.execute(
                    "INSERT OR IGNORE INTO admit_record(year, program_id, batch, segment,"
                    " min_score, min_rank, plan_count, admit_count, is_full, avg_score,"
                    " source, confidence, verified)"
                    " VALUES(?,?,'一段',1,?,?,?,?,?,?,'official_pdf',0.95,0)",
                    (year, pid, s1s, s1r, r.get("admit"), r.get("admit"),
                     1 if s1r is not None else 0, r.get("avg_score")))
                n += 1

    if s2s is not None:
        con.execute(
            "UPDATE admit_record SET min_score_s2=?, min_rank_s2=?, avg_score=COALESCE(?,avg_score)"
            " WHERE year=? AND program_id=? AND batch='二段'",
            (s2s, s2r, r.get("avg_score"), year, pid))
        n += 1
    return n


# --------------------------------------------------------------------------
def main():
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA journal_mode=WAL")
    # 先补列（老库可能没有）
    cols = {r[1] for r in con.execute("PRAGMA table_info(admit_record)")}
    for c, t in (("avg_score", "INTEGER"), ("min_score_s2", "INTEGER"),
                 ("min_rank_s2", "INTEGER")):
        if c not in cols:
            con.execute(f"ALTER TABLE admit_record ADD COLUMN {c} {t}")
            print(f"  + admit_record.{c}")

    smap = _load_school_map(con)
    cmap = _load_code_map(con)
    amap = _load_alias_map(con)
    print(f"  院校名索引 {len(smap)} 键 / 院校代码 {len(cmap)} / 更名别名 {len(amap)}")
    all_stats = {}
    totals = Counter()
    src_cnt: Counter = Counter()

    for year, rel, url in BOOKS:
        path = ROOT / rel
        print(f"\n=== {year} {path.name}")
        rows, st = sources.read_admit_detail_pdf(path, year)
        print("  解析:", st)
        prog_cache: dict = {}
        matched = unmatched = ambiguous = 0
        upd = ins = split = 0
        miss_school: Counter = Counter()
        miss_major: Counter = Counter()
        diff = []            # (pid, 书分, 库分, 书位次, 库位次)
        admit_diff = []      # (pid, 书录取数, 库计划数)
        admit_diff_sum = Counter()

        for r in rows:
            sid, how = _resolve_school(r, cmap, smap, amap, con, year)
            if sid is None:
                unmatched += 1
                miss_school[r["school_name"]] += 1
                continue
            src_cnt[how] += 1
            cands = _match_program(con, year, sid, r["major_name"], prog_cache)
            if not cands:
                unmatched += 1
                miss_major[f'{r["school_name"]}/{r["major_name"]}'] += 1
                continue

            # --- 消歧：同校同年同名的多个招生单元，靠分数/位次对齐 ---
            chosen, lib_row = _disambiguate(con, year, cands, r)
            if chosen is None:
                ambiguous += 1
                continue
            matched += 1
            pid = chosen

            if lib_row:
                rid, lib_score, lib_rank, lib_plan, lib_batch = lib_row
                # 批次守卫：选中记录的批次必须与书上这一行的批次一致。
                if lib_batch != r["batch"]:
                    # 典型场景：一段没投满、剩余计划转二段续投。
                    # 书上印成一行（s1 与 s2 并列），xls 里却是两条独立记录
                    # ——一段 596/55972、二段 580/75732（温州医科大学 临床药学 2025）。
                    # 此时选中的是二段那条，但本行携带的是一段的分数。
                    # 正确做法不是丢弃，而是把一段值写进一段记录（没有就新建），
                    # 二段值留给二段记录。见 _write_split_batch。
                    n_split = _write_split_batch(con, year, pid, r)
                    if n_split:
                        split += n_split
                        matched += 1
                    else:
                        ambiguous += 1
                    continue
                if lib_score is not None and r["s1_min"] is not None \
                        and lib_score != r["s1_min"]:
                    diff.append((pid, r["s1_min"], lib_score, r["s1_rank"], lib_rank))
                con.execute(
                    "UPDATE admit_record SET avg_score=?, min_score_s2=?, min_rank_s2=?,"
                    " admit_count=? WHERE record_id=?",
                    (r["avg_score"], r["s2_min"], r["s2_rank"], r["admit"], rid))
                upd += 1
                if r["s1_min"] is not None and lib_plan is not None and r["admit"] is not None:
                    if r["admit"] != lib_plan:
                        admit_diff.append((pid, r["admit"], lib_plan))
                        admit_diff_sum["more" if r["admit"] > lib_plan else "less"] += 1
            else:
                # xls 里没有这条（提前批、征求志愿、只招二段的专科），用书补一条
                #
                # 提前批的两个字段必须留空，不能拿别的值顶：
                #   · segment    —— 提前批不是分段投档，段位无意义
                #   · plan_count —— 书上提前批章节只有「录取人数」一列，没有计划数；
                #                   旧代码把它也写成 r["admit"]，等于伪造了计划数
                #                   （G-06 排查时发现 406 条全是 计划数=录取数）
                is_pre = r["batch"] == "提前批"
                con.execute(
                    "INSERT OR IGNORE INTO admit_record(year, program_id, batch, segment,"
                    " min_score, min_rank, plan_count, admit_count, is_full, avg_score,"
                    " min_score_s2, min_rank_s2, source, confidence, verified)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'official_pdf',0.95,0)",
                    (year, pid, r["batch"],
                     None if is_pre else (1 if r["batch"] == "一段" else 2),
                     r["s1_min"] or r["s2_min"], r["s1_rank"] or r["s2_rank"],
                     None if is_pre else r["admit"], r["admit"],
                     1 if r["s1_rank"] else 0,
                     r["avg_score"], r["s2_min"], r["s2_rank"]))
                ins += 1

            if r["duration"]:
                con.execute("UPDATE core_program SET duration=? WHERE program_id=?",
                            (r["duration"], pid))

        con.commit()
        print(f"  匹配 {matched} / 歧义跳过 {ambiguous} / 未匹配 {unmatched}")
        print(f"  admit_record 更新 {upd} 条，新增 {ins} 条，一段/二段分写 {split} 条")
        print(f"  投档分不一致 {len(diff)} 条")
        print(f"  录取数≠计划数 {len(admit_diff)} 条 (多 {admit_diff_sum['more']}"
              f" / 少 {admit_diff_sum['less']})")
        if miss_school:
            print("  未匹配院校 Top5:", miss_school.most_common(5))
        if miss_major:
            print("  未匹配专业 Top5:", miss_major.most_common(5))
        if diff[:3]:
            print("  分数差异样例:", diff[:3])

        all_stats[year] = {
            "parse": st, "matched": matched, "ambiguous": ambiguous, "unmatched": unmatched,
            "updated": upd, "inserted": ins, "split_batch": split,
            "score_mismatch": len(diff), "admit_mismatch": len(admit_diff),
            "admit_more": admit_diff_sum["more"], "admit_less": admit_diff_sum["less"],
            "miss_school_top": miss_school.most_common(10),
            "miss_major_top": miss_major.most_common(10),
            "diff_sample": diff[:20], "admit_diff_sample": admit_diff[:20],
        }
        totals["matched"] += matched
        totals["unmatched"] += unmatched
        totals["ambiguous"] += ambiguous
        totals["updated"] += upd
        totals["inserted"] += ins
        totals["split"] += split

        con.execute(
            "INSERT OR REPLACE INTO ops_import_batch(batch_id, source_file, source_url,"
            " file_sha256, dataset, year, rows_total, rows_ok, rows_rejected, note)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (f"B20-rec{year}", rel, url, sources.sha256(path), "record_detail", year,
             st["lines"], matched, unmatched + ambiguous,
             "投档及专业录取情况（平均分/学制/二段续投/录取人数）"))

    con.commit()
    print("\n汇总:", dict(totals))
    print("院校命中方式:", dict(src_cnt))
    out = ROOT / "data" / "admit_detail_stats.json"
    json.dump(all_stats, open(out, "w"), ensure_ascii=False, indent=2)
    print("明细写入", out)
    _overview(con)
    con.close()


def _overview(con):
    print("\n=== 覆盖概览")
    for row in con.execute(
            "SELECT year, COUNT(*) n,"
            " SUM(avg_score IS NOT NULL) avg_ok,"
            " SUM(min_rank_s2 IS NOT NULL) s2_ok"
            " FROM admit_record GROUP BY year ORDER BY year"):
        print(f"  {row[0]}: 记录 {row[1]:>6}  有平均分 {row[2]:>6}  有二段位次 {row[3]:>5}")
    n_dur = con.execute("SELECT COUNT(*) FROM core_program WHERE duration IS NOT NULL").fetchone()[0]
    n_all = con.execute("SELECT COUNT(*) FROM core_program").fetchone()[0]
    print(f"  core_program 有学制: {n_dur}/{n_all}")


if __name__ == "__main__":
    sys.exit(main())
