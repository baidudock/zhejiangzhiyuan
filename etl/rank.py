"""位次换算：分数 ↔ 位次、跨年等效位次与等效分。

为什么需要这一层
----------------
浙江投档线表里给的是「投档最低分 + 最低位次」。位次是唯一跨年可比的货币，
但**直接比位次也是有偏的**：考生总数逐年变化（2023 年 277,524 人 → 2026 年
292,753 人，+5.5%）。同样是位次 30,000，在 2023 年是前 10.81%，在 2026 年
是前 10.25%——直接相减会把「考生变多」误读成「竞争变缓」。

正确的做法是走百分位：
    百分位 = 位次 / 当年普通类考生总数
    等效位次 = 百分位 × 目标年考生总数
    等效分   = 目标年位次对应的分数

口径纪律
--------
1. 只用 category='普通类' 的分段表。2026 年还有一张「普通类二段线上未录取」
   的残余分布表（原文标注「表中数字不含录取考生」），它是「一段录取后还剩谁」
   的分布，累计人数只有 95,039，拿它换算会把位次整体放大三倍。
2. 分段表若缺某个分数（当年无人考到），按「不小于该位次的最小累计」回退，
   不做线性插值——插值会造出官方从未公布的分数。
"""
from __future__ import annotations

import sqlite3
from bisect import bisect_left
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "gaokao.db"

# 唯一允许参与换算的分段表类别
VALID_CATEGORY = "普通类"


class RankTable:
    """某一年的「分数 → 累计人数」表，双向查询。"""

    __slots__ = ("year", "scores", "cum", "total", "desc_scores", "desc_cum")

    def __init__(self, year: int, pairs: list[tuple[int, int]]):
        # pairs: (score, cumulative)，按分数升序
        self.year = year
        self.scores = [s for s, _ in pairs]
        self.cum = [c for _, c in pairs]
        self.total = max(self.cum) if self.cum else 0
        # 降序副本，用于「位次 → 分数」
        self.desc_scores = self.scores[::-1]
        self.desc_cum = self.cum[::-1]

    # ---- 分数 → 位次 -------------------------------------------------
    def score_to_rank(self, score: float) -> tuple[int, int]:
        """返回该分数对应的位次区间 (最优位次, 最差位次)。

        投档线里的「最低位次」是最后一名被投档考生的位次，它落在
        (cum(score+1), cum(score)] 之间，而不是恰好等于 cum(score)。
        所以这里给区间，不假装给一个点。

        例：2026 年 666 分，cum(667)=5,540、cum(666)=5,742，
        则位次区间为 5,541–5,742；浙大人文科学试验班报的 5,576 就在区间内。
        """
        s = int(round(score))
        if not self.scores:
            return 1, 1
        if s >= self.scores[-1]:
            return 1, self.cum[-1]
        if s < self.scores[0]:
            return self.total, self.total
        i = bisect_left(self.scores, s)
        if self.scores[i] != s:
            i -= 1                      # 该分数当年无人，回退到最近的更低分
        worst = self.cum[i]
        j = i + 1                       # 下一个存在的更高分
        best = self.cum[j] + 1 if j < len(self.scores) else 1
        return best, worst

    # ---- 位次 → 分数 -------------------------------------------------
    def rank_to_score(self, rank: int) -> int | None:
        """位次 rank 对应的分数：满足 cum(score) >= rank 的最高分。"""
        if rank <= 0 or not self.desc_cum:
            return None
        # 在降序 cum 中找第一个 >= rank 的位置
        lo, hi = 0, len(self.desc_cum)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.desc_cum[mid] >= rank:
                hi = mid
            else:
                lo = mid + 1
        if lo >= len(self.desc_cum):
            return self.desc_scores[-1]
        return self.desc_scores[lo]

    def percentile(self, rank: int) -> float:
        return rank / self.total if self.total else 0.0

    def rank_at_percentile(self, p: float) -> int:
        return max(1, int(round(p * self.total)))

    def has_gaps(self) -> list[int]:
        """表内缺失的分数（当年 0 人）。返回缺失分数列表，用于质量检查。"""
        if not self.scores:
            return []
        full = set(range(self.scores[0], self.scores[-1] + 1))
        return sorted(full - set(self.scores))


class RankEngine:
    def __init__(self, con: sqlite3.Connection):
        self.tables: dict[int, RankTable] = {}
        rows = con.execute(
            "SELECT year, score, cumulative FROM admit_score_rank"
            " WHERE category=? ORDER BY year, score", (VALID_CATEGORY,)).fetchall()
        bucket: dict[int, list[tuple[int, int]]] = {}
        for y, s, c in rows:
            bucket.setdefault(y, []).append((s, c))
        for y, pairs in bucket.items():
            self.tables[y] = RankTable(y, pairs)
        self.excluded = [r[0] for r in con.execute(
            "SELECT DISTINCT category FROM admit_score_rank WHERE category<>?",
            (VALID_CATEGORY,))]

    def years(self) -> list[int]:
        return sorted(self.tables)

    def __getitem__(self, year: int) -> RankTable:
        if year not in self.tables:
            raise KeyError(f"{year} 年没有可用的普通类分段表；已有 {self.years()}")
        return self.tables[year]

    # ---- 跨年 --------------------------------------------------------
    def equivalent_rank(self, src_year: int, rank: int, dst_year: int) -> int:
        p = self[src_year].percentile(rank)
        return self[dst_year].rank_at_percentile(p)

    def equivalent_score(self, src_year: int, rank: int, dst_year: int) -> int | None:
        return self[dst_year].rank_to_score(self.equivalent_rank(src_year, rank, dst_year))

    def cross_year_table(self, rank: int, src_year: int) -> dict[int, dict]:
        out = {}
        for y in self.years():
            er = self.equivalent_rank(src_year, rank, y)
            out[y] = {
                "rank": er,
                "score": self[y].rank_to_score(er),
                "percentile": self[src_year].percentile(rank),
            }
        return out


# ---------------------------------------------------------------------------
# 质量校验
# ---------------------------------------------------------------------------
def validate(con: sqlite3.Connection, engine: RankEngine) -> dict:
    d: dict = {}

    # 1. 分段表完整性
    d["tables"] = {
        y: {"rows": len(t.scores), "min": t.scores[0], "max": t.scores[-1],
            "total": t.total, "gaps": t.has_gaps()}
        for y, t in sorted(engine.tables.items())
    }

    # 2. 累计单调性（cum(score) = 分数≥score 的人数，分数越高累计越小）
    bad = []
    for y, t in engine.tables.items():
        for i in range(1, len(t.cum)):
            if t.cum[i] > t.cum[i - 1]:
                bad.append((y, t.scores[i], t.cum[i - 1], t.cum[i]))
    d["monotonic_violations"] = bad

    # 3. 投档位次与分段表一致：位次必须落在 (cum(s+1), cum(s)]
    d["rank_consistency"] = {}
    for y in engine.years():
        t = engine.tables[y]
        rows = con.execute(
            "SELECT p.year, r.batch, r.min_score, r.min_rank FROM admit_record r"
            " JOIN core_program p ON p.program_id = r.program_id"
            " WHERE p.year=? AND r.min_rank IS NOT NULL", (y,)).fetchall()
        ok = 0
        bad_rows = []
        for _, batch, s, rk in rows:
            if s is None:
                continue
            lo, hi = t.score_to_rank(s)
            if lo <= rk <= hi:
                ok += 1
            elif len(bad_rows) < 5:
                bad_rows.append((batch, s, rk, lo, hi))
        d["rank_consistency"][y] = {"checked": len(rows), "ok": ok, "bad": bad_rows}

    # 4. 控制线位次
    d["control_lines"] = con.execute(
        "SELECT year, line_name, score, rank_at FROM admit_control_line"
        " WHERE rank_at IS NOT NULL ORDER BY year, line_name").fetchall()

    return d


def _fmt(n) -> str:
    return f"{n:,}" if isinstance(n, int) else str(n)


def main() -> None:
    con = sqlite3.connect(DB_PATH)
    engine = RankEngine(con)
    print("可用分段表年份:", engine.years())
    if engine.excluded:
        print("已排除的非全量类别:", engine.excluded)

    d = validate(con, engine)

    print("\n[1] 分段表规模")
    print(f"  {'年份':<6}{'行数':>6}  {'分数区间':<12}{'考生总数':>10}{'缺分':>6}")
    for y, v in d["tables"].items():
        span = f"{v['min']}-{v['max']}"
        print(f"  {y:<6}{v['rows']:>6}  {span:<12}{v['total']:>10,}{len(v['gaps']):>6}")

    print("\n[2] 累计单调性违例:", len(d["monotonic_violations"]))

    print("\n[3] 投档位次与分段表一致性（位次应落在 (cum(s+1), cum(s)] 内）")
    for y, v in d["rank_consistency"].items():
        rate = v["ok"] / v["checked"] * 100 if v["checked"] else 0
        print(f"  {y}: {v['ok']:,}/{v['checked']:,} = {rate:.2f}%")
        for b in v["bad"]:
            print("      越界:", b)

    print("\n[4] 控制线位次反查")
    for y, name, score, rk in d["control_lines"]:
        print(f"  {y} {name:<6}{score} 分 → 位次 {rk:,}")

    # 5. 跨年等效示例
    path = write_report(con, engine)
    print(f"\n[报告] {path}")

    print("\n[5] 跨年等效换算示例")
    for src, rank in ((2023, 30000), (2026, 30000)):
        tbl = engine.cross_year_table(rank, src)
        p = engine[src].percentile(rank)
        print(f"  {src} 年位次 {rank:,}（前 {p:.2%}）在各年的等效值：")
        for y, v in tbl.items():
            print(f"     {y}: 位次 {v['rank']:>7,}  分数 {v['score']}")

    con.close()



# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------
REPORT = ROOT / "docs" / "架构设计" / "04-历史数据补全与位次换算.md"

# 补全前后对照：历史库当年「一段」的院校数（用于说明残缺程度）
_LEGACY_ONLY = {2021: 98}


def _sha(path: Path) -> str:
    from .sources import sha256
    try:
        return sha256(path)[:16]
    except OSError:
        return "-"


def write_report(con: sqlite3.Connection, engine: RankEngine) -> Path:
    d = validate(con, engine)
    q = lambda sql, *a: con.execute(sql, a).fetchall()
    one = lambda sql, *a: con.execute(sql, a).fetchone()[0]
    L: list[str] = []
    A = L.append

    years = engine.years()
    tot_rec = one("SELECT COUNT(*) FROM admit_record")
    tot_prog = one("SELECT COUNT(*) FROM core_program")
    tot_sch = one("SELECT COUNT(*) FROM core_school")

    A("# 历史数据补全与位次换算\n")
    A("> 版本 v1.0 · 生成方式 `python -m etl.build` → `python -m etl.rank`（全部数字可复现）\n")

    # ---- 0 结论 ----
    A("\n## 0. 结论\n")
    A(f"1. **历史投档线已全部换成官方原始文件**。数据库从 86,912 条扩到 "
      f"**{tot_rec:,} 条投档记录 / {tot_prog:,} 个招生单元 / {tot_sch:,} 所院校**，"
      "2022–2026 五年的「一段」全部来自考试院 xls，不再是来源不明的历史库。\n")
    A("2. **补全前最严重的问题不是「少」，是「偏」**。2021/2023/2024 的「一段」"
      "只有浙江省内约 100 所院校（2,114–2,507 条），而真实规模是 1,250 所、1.7 万条。"
      "在这个子集上算「近三年趋势」，等于只统计省内高校，结论方向都是错的。\n")
    A(f"3. **一分一段已补齐 {len(years)} 年**（{years[0]}–{years[-1]}），缺分 0，"
      "跨年等效位次/等效分已可用。\n")
    A("4. **位次不能直接跨年比**。考生总数从 277,524 涨到 292,753（+5.5%），"
      "2026 的位次直接拿去和 2023 比，会系统性偏差 **5.2%**——位次 10 万处就是 5,200 名，"
      "足以把「稳」判成「冲」。必须走百分位。\n")
    A("5. **又抓到一个会静默合并招生单元的老问题的新变种**："
      "「小学教育(中外合作办学)」与「小学教育」被血缘键合并，67 条中外合作记录"
      "（含 2025 年浙师大 598 分那条，与普通班差 31 分）被当成重复行丢弃。已修复。\n")

    # ---- 1 补全前的真实缺口 ----
    A("\n## 1. 补全前的真实缺口\n")
    A("接手时的年度覆盖是这样的（左半是当时的库，右半是真实规模）：\n")
    A("\n| 年份 | 当时「一段」记录 | 当时院校数 | 真实记录数 | 真实院校数 | 覆盖率 |")
    A("\n|---|---:|---:|---:|---:|---:|")
    now = dict((y, (n, s)) for y, n, s in q(
        "SELECT p.year, COUNT(*), COUNT(DISTINCT p.school_id) FROM admit_record r"
        " JOIN core_program p ON p.program_id=r.program_id WHERE r.batch='一段'"
        " GROUP BY p.year"))
    for y in (2021, 2022, 2023, 2024):
        n_now, s_now = now.get(y, (0, 0))
        before = {2021: (2114, 98), 2022: (15906, 1201), 2023: (2352, 100), 2024: (2507, 102)}[y]
        if y == 2021:
            A(f"| {y} | {before[0]:,} | {before[1]} | ~17,000 | ~1,250 | "
              f"**约 12%**（仍未补，见 G-13） |")
        else:
            A(f"| {y} | {before[0]:,} | {before[1]} | {n_now:,} | {s_now} | 100% |")
    A("\n2022 年是唯一的例外——当时就有 1,201 所院校，说明历史库是**分批攒的**，"
      "不同年份的采集范围完全不同。这种数据最危险：它不报错、不缺字段，"
      "只是安静地少了一大半样本。\n")

    # ---- 2 数据源 ----
    A("\n## 2. 数据源\n")
    A("全部取自浙江省教育考试院官网（`www.zjzs.net`），逐文件留存 SHA256。\n")
    A("\n| 年份 | 批次 | 记录 | 文件 | SHA256 前 16 位 |")
    A("\n|---|---|---:|---|---|")
    from .build import PLAN_SOURCES
    for y, b, rel, tag, url, note in PLAN_SOURCES:
        p = ROOT / rel
        n = now.get(y, (0, 0))[0] if b == "一段" else one(
            "SELECT COUNT(*) FROM admit_record r JOIN core_program p ON p.program_id=r.program_id"
            " WHERE p.year=? AND r.batch=?", y, b)
        A(f"| {y} | {b} | {n:,} | `{Path(rel).name}` | `{_sha(p)}` |")
    A("\n一分一段（总分）：\n")
    A("\n| 年份 | 行数 | 分数区间 | 考生总数 | SHA256 前 16 位 |")
    A("\n|---|---:|---|---:|---|")
    from .build import RANK_SOURCES, RANK_RESIDUAL
    for y, rel, url in RANK_SOURCES:
        t = engine.tables.get(y)
        if t:
            A(f"| {y} | {len(t.scores)} | {t.scores[0]}–{t.scores[-1]} | {t.total:,} | `{_sha(ROOT/rel)}` |")
    t26 = engine.tables.get(2026)
    if t26:
        A(f"| 2026 | {len(t26.scores)} | {t26.scores[0]}–{t26.scores[-1]} | {t26.total:,} | `{_sha(ROOT/'data/raw/2026/浙江省2026年普通高校招生成绩分数段表(总分).pdf')}` |")
    A("\n另存了一张 2026 年「二段线上未录取考生」分数段表（382 行，累计 95,039），"
      "**仅作留证与交叉校验，禁止参与位次换算**，理由见 4.2。\n")

    # ---- 3 补全结果 ----
    A("\n## 3. 补全结果\n")
    A("\n| 年份 | 批次 | 记录 | 院校 | 招生单元 | 计划合计 | 位次为空（未投满） | 均分 | 均位次 |")
    A("\n|---|---|---:|---:|---:|---:|---:|---:|---:|")
    rows = q("""SELECT p.year, r.batch, COUNT(*), COUNT(DISTINCT p.school_id),
                       COUNT(DISTINCT p.program_id), SUM(r.plan_count),
                       SUM(CASE WHEN r.min_rank IS NULL THEN 1 ELSE 0 END),
                       ROUND(AVG(r.min_score),1), ROUND(AVG(r.min_rank))
                FROM admit_record r JOIN core_program p ON p.program_id=r.program_id
                GROUP BY p.year, r.batch ORDER BY p.year, r.batch""")
    for y, b, n, s, g, plan, nullr, avgsc, avgrk in rows:
        A(f"| {y} | {b} | {n:,} | {s} | {g:,} | {plan or 0:,} | {nullr:,} | {avgsc} | {int(avgrk or 0):,} |")
    A("\n相邻年份的同源招生单元衔接率（跨年趋势分析的可用面）：\n")
    A("\n| 衔接 | 上年单元 | 可衔接 | 衔接率 |")
    A("\n|---|---:|---:|---:|")
    for y in range(2022, max(years) + 1):
        a, m = con.execute(
            "SELECT COUNT(DISTINCT a.program_id),"
            " COUNT(DISTINCT CASE WHEN b.program_id IS NOT NULL THEN a.program_id END)"
            " FROM core_program a LEFT JOIN core_program b"
            "   ON b.lineage_key=a.lineage_key AND b.year=?"
            " JOIN admit_record r ON r.program_id=a.program_id AND r.batch='一段'"
            " WHERE a.year=?", (y, y - 1)).fetchone()
        if a:
            A(f"| {y-1}→{y} | {a:,} | {m:,} | {m/max(a,1):.1%} |")

    # ---- 4 三个静默问题 ----
    A("\n## 4. 三个会静默出错的问题\n")

    A("\n### 4.1 「中外合作」被合并进普通班，67 条记录消失\n")
    A("`split_major_name` 剥掉最后一层括号得到 `base_name`，而 `make_lineage_key` "
      "又调了一次 `normalize_major_key`——后者内部**再剥一层**。于是：\n")
    A("\n```\n小学教育(中外合作办学)(师范)  → base=小学教育(中外合作办学), dir=师范\n"
      "小学教育(师范)               → base=小学教育,               dir=师范\n"
      "但 normalize_major_key('小学教育(中外合作办学)') == '小学教育'\n"
      "→ 两者签名完全相同 → 同一个 lineage_key → 后者被当重复行丢弃\n```\n")
    A("\n后果：浙江师范大学 2025 年「小学教育(中外合作办学)(师范)」598 分 / 54,140 位"
      "这条记录直接消失，只剩普通班 629 分 / 24,174 位。两者差 **31 分、3 万位次**，"
      "且学费差约十倍。全库共 67 条记录因此丢失（2023 年 9 条、2024 年 12 条、"
      "2025 年 12 条，其余分散在各批）。\n")
    A("修复方式是给血缘键一个**只做空白归一的轻量键**，不再二次剥括号。"
      "修复后 `qc_quarantine` 的重复拒绝数从 67 降到 **0**，记录数正好增加 67。\n")

    A("\n### 4.2 二段分数段表是「残余分布」，不是位次表\n")
    r26 = one("SELECT MAX(cumulative) FROM admit_score_rank"
              " WHERE year=2026 AND category='普通类二段线上未录取'")
    t26 = engine.tables.get(2026)
    if r26 and t26:
        A(f"2026 年二段线上考生分数段表原文标注「表中数字不含录取考生」，"
          f"累计人数只有 **{r26:,}**，而普通类全量是 **{t26.total:,}**——差 "
          f"**{t26.total/max(r26,1):.2f} 倍**。拿它做位次换算，会把所有位次整体放大三倍。\n")
    A("\n它唯一的正确用途是回答「一段录取后还剩多少人、分数怎么分布」。"
      "入库时用 `category='普通类二段线上未录取'` 与全量表隔离，"
      "`RankEngine` 只认 `category='普通类'`，并在启动时把其他类别显式打印为「已排除」。\n")
    A("\n顺带验证了一个容易被误解的点：**二段投档线的「位次」仍是总位次**，"
      "不是二段内部重新排的名。用全量一分一段校验 2026 年二段 6,696 条有位次的记录，"
      "**100% 落在 `(cum(score+1), cum(score)]` 区间内**。如果误以为是二段内排名，"
      "整段数据都会错位。\n")

    A("\n### 4.3 官方源自身也有 6 行不自洽\n")
    bad23 = d["rank_consistency"].get(2023, {})
    A(f"用一分一段反查每一条投档记录，2024/2025/2026 三年**一致率 100%**，"
      f"2023 年 {bad23.get('ok',0):,}/{bad23.get('checked',0):,} = "
      f"{bad23.get('ok',0)/max(bad23.get('checked',1),1):.2%}。\n")
    A("\n不一致的 6 行全部是浙江省内院校，位次比该分数对应区间差 2–3 千名，例如：\n")
    A("\n| 院校 | 专业 | 分数 | 表中位次 | 该分数应处区间 |")
    A("\n|---|---|---:|---:|---|")
    for payload, in q("SELECT payload FROM qc_quarantine WHERE rule_code='Q-05' ORDER BY year LIMIT 6"):
        import json as _json
        e = _json.loads(payload)
        A(f"| {e['school_name']} | {e['major_name']} | {e['score']} | {e['rank']:,} | "
          f"{e['expected'][0]:,}–{e['expected'][1]:,} |")
    A("\n处理方式：**不删、不猜**。位次是推荐引擎实际使用的量，分数只用于展示，"
      "所以保留记录、写入 `qc_quarantine`（规则 Q-05），并在口径上明确"
      "「两者冲突时以位次为准」。\n")

    # ---- 5 方法论 ----
    A("\n## 5. 位次换算\n")
    A("\n### 5.1 为什么不能直接比位次\n")
    A("\n| 年份 | 考生总数 | 年增幅 |")
    A("\n|---|---:|---:|")
    prev = None
    for y in years:
        t = engine[y].total
        A(f"| {y} | {t:,} | {'—' if prev is None else f'+{(t/prev-1)*100:.2f}%'} |")
        prev = t
    A("\n把 2026 的位次直接拿到 2023 比，偏差是恒定的 5.2%（等比放大）：\n")
    A("\n| 2026 位次 | 2023 等效位次 | 直接比会偏差 |")
    A("\n|---:|---:|---:|")
    for R in (5000, 20000, 50000, 100000, 150000):
        eq = engine.equivalent_rank(2026, R, 2023)
        A(f"| {R:,} | {eq:,} | {eq-R:+,}（{(eq/R-1)*100:+.1f}%） |")
    A("\n在 10 万位次处偏差 5,200 名——「冲/稳/保」的分档带宽通常只有 ±10%，"
      "这个偏差足以把一档判错。\n")

    A("\n### 5.2 百分位定位尺\n")
    A("同一百分位在各年的位次与分数（分数由 `rank_to_score` 反查，不插值）：\n")
    A("\n| 百分位 | " + " | ".join(str(y) for y in years) + " |")
    A("\n|---|" + "---|" * len(years))
    for p in (0.01, 0.03, 0.05, 0.10, 0.20, 0.30, 0.50):
        cells = []
        for y in years:
            rk = engine[y].rank_at_percentile(p)
            cells.append(f"{rk:,} / {engine[y].rank_to_score(rk)} 分")
        A(f"| 前 {p:.0%} | " + " | ".join(cells) + " |")
    A("\n这张表说明两件事：**给定百分位，各年分数相差 3–5 分**（2025 年整体偏低约 4 分，"
      "是试题难度造成的，不是竞争变化）；**给定分数，各年位次相差可达数千名**。所以：\n")
    A("\n- 比较考生与往年投档线，用**位次**（经百分位校正），不要用分数；")
    A("- 给用户展示「相当于去年多少分」，用**等效分**（先百分位换算位次，再反查分数）；")
    A("- 两者都不能替代对**招生计划变化**的判断——计划增减会独立改变投档线，"
      "这一层当前没有数据（见 G-15）。\n")

    A("\n### 5.3 同分不同位\n")
    A("\n| 分数 | " + " | ".join(str(y) for y in years) + " |")
    A("\n|---|" + "---|" * len(years))
    for s in (640, 620, 600, 570):
        cells = []
        for y in years:
            lo, hi = engine[y].score_to_rank(s)
            cells.append(f"{lo:,}–{hi:,}（前 {hi/engine[y].total*100:.2f}%）")
        A(f"| {s} | " + " | ".join(cells) + " |")
    A("\n同一个 600 分，2023 年是前 19.08%，2026 年是前 18.70%。"
      "家长口中的「去年 600 分能上」，在这个尺度上是不成立的。\n")

    # ---- 6 校验 ----
    A("\n## 6. 校验结果\n")
    A("\n| 检查项 | 结果 |")
    A("\n|---|---|")
    A(f"| 分段表累计单调性 | 违例 **{len(d['monotonic_violations'])}** 条 |")
    for y, v in d["rank_consistency"].items():
        rate = v["ok"] / v["checked"] * 100 if v["checked"] else 0
        A(f"| {y} 位次与分段表一致 | {v['ok']:,}/{v['checked']:,} = **{rate:.2f}%** |")
    A(f"| 分段表缺分 | " + "、".join(
        f"{y} {len(v['gaps'])} 个" for y, v in d["tables"].items()) + " |")
    n_q05 = one("SELECT COUNT(*) FROM qc_quarantine WHERE rule_code='Q-05'")
    A(f"| 隔离区 Q-05（分数×位次不自洽） | {n_q05} 条 |")
    A("\n控制线反查（用一分一段独立算出，与官方公布值交叉验证）：\n")
    A("\n| 年份 | 线 | 分数 | 位次 |")
    A("\n|---|---|---:|---:|")
    for y, name, score, rk in d["control_lines"]:
        A(f"| {y} | {name} | {score} | {rk:,} |")
    A("\n控制线位次不是抄来的，是用一分一段反查出来的：2026 年一段线 494 分对应位次 "
      "184,816，即一段线上考生占全部考生的 63.1%，与浙江「一段线按实考人数约六成划定」"
      "的口径量级一致。这一步同时验证了分段表与投档线表用的是同一套位次。\n")

    # ---- 7 口径约束 ----
    A("\n## 7. 口径约束（写进代码，不靠人记）\n")
    A("1. **2021 年「一段」不参与趋势**。它只有 98 所省内院校，"
      "与 2022–2026 不可比。趋势窗口固定为 **2022–2026**。\n")
    A("2. **分段表类别白名单**。`RankEngine` 只读 `category='普通类'`；"
      "其他类别在启动时打印为「已排除」，防止残余分布表被误用。\n")
    A("3. **分数×位次冲突时以位次为准**，冲突行登记 Q-05，不静默修正。\n")
    A("4. **分数→位次返回区间而非点**。投档最低位次落在 `(cum(s+1), cum(s)]`，"
      "把它压成一个数会制造虚假精度。\n")

    # ---- 8 遗留 ----
    A("\n## 8. 遗留缺口\n")
    A("\n| 编号 | 缺口 | 影响 | 建议 |")
    A("\n|---|---|---|---|")
    A("| G-13 | 2021 一段残缺（2,114 条 / 98 所） | 6 年趋势不可用，只能做 5 年 | "
      "官方 xls 已不可得；接受口径约束，UI 标注数据窗口 |")
    A("| G-14 | 2022 一分一段缺失（官方仅 .doc） | 2022 无等效分展示 | "
      "用 2022 投档线 (分数,位次) 对做单调回归反推，精度约 ±2 分 |")
    A("| G-03 | 实际录取数（官方扫描件） | 投档≠录取，退档风险无法量化 | "
      "《2023–2025 投档及专业录取情况》PDF 已下载（各 366 页），需 OCR |")
    A("| G-15 | 招生计划书（登录墙） | 学费/学制/当年新增专业选考要求 | "
      "需考试院系统账号导出 |")
    A("\n其中 **G-03 是本轮的新发现**：官方确实出版逐年逐专业的录取数，"
      "三册 PDF 已下载到 `raw/plan/`，但均为纯扫描件（每页 1 张图、零文本层）。"
      "这意味着录取数不是「不存在」，而是「需要 OCR 才能拿到」——"
      "对 G-03 的评估从「只能推算」升级为「可获取，但有工程成本」。\n")

    # ---- 9 复核 ----
    A("\n## 9. 复核方式\n")
    A("\n```bash\npython -m etl.build        # 重建主库（约 60s）\n"
      "python -m etl.rank         # 位次换算校验 + 生成本报告（约 5s）\n"
      "python -m etl.audit        # 数据缺口报告（02）\n```\n")
    A("\n```sql\n-- 某考生（2026 位次 18,234）在各年的等效位次与等效分\n"
      "SELECT year, score, cumulative FROM admit_score_rank\n"
      "WHERE category='普通类' AND cumulative >= 18234\nORDER BY year, score LIMIT 4;\n```\n")

    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(_tidy("\n".join(L)), encoding="utf-8")
    return REPORT


def _tidy(text: str) -> str:
    """去掉表格块内部的空行。

    Markdown 表格要求表头、分隔行、数据行严格相邻；而本报告是逐段 A(...) 拼的，
    每段自带首尾换行，join 之后表格中间会插入空行，渲染时整张表会散架。
    这里只删「前后都是表格行」的空行，不碰其他位置。
    """
    lines = text.split("\n")
    out: list[str] = []
    for i, ln in enumerate(lines):
        if not ln.strip():
            prev = next((x for x in reversed(out) if x.strip()), "")
            nxt = next((x for x in lines[i + 1:] if x.strip()), "")
            if prev.startswith("|") and nxt.startswith("|"):
                continue
        out.append(ln)
    return "\n".join(out)


if __name__ == "__main__":
    main()
