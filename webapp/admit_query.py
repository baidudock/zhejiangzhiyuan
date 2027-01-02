"""历年录取数据查询（一段本科）：服务端筛选 + 分页 + 聚合（只读）。

定位（2026-12-25 更名）：
  原「2025 查询工作台」把口径写死在 2025 年，每年都要改名、改代码。
  现改为「历年录取数据查询」：
    - 主年份自动取库里最近一年（当前 2026），不写死；
    - 默认展示主年份 + 前两个年份的位次列，更早年份由用户按需勾选增加；
    - 主年份可在可用年份（2021–2026）之间切换，口径始终是「一段 · 本科」。

背景（2026-12-22）：
  早先的「查询工作台」把 2025 一段本科全部记录内嵌进 HTML（约 765KB），
  任何人打开页面或看源码就能拿到整张表，「导出 CSV」也变成整表下载。
  用户明确要求：
    1. 界面只做查询与选定，数据按条件从服务端取，不把全表下发给前端；
    2. 导出只导出「我的志愿清单」里已选定的志愿（≤80 条），不导出筛选结果全表。

铁律：
  1. 任何接口都不返回全量：rows 单页 ≤ PAGE_MAX 且 offset 有上限，聚合 ≤ GROUP_MAX 组，
     联想 ≤ SUGGEST_MAX 条且空输入不返回列表；不存在「导出全部 / 导出筛选结果」接口。
  2. 导出接口只接受 program_id 白名单（≤ EXPORT_MAX），逐个回库取数，不信任前端字段。
  3. 跨年位次仍按 lineage_key 同血缘关联；查不到就是 None（界面显示「—」），
     不补数、不推测。专业拆分/改名导致血缘断开是事实，不能硬填大类线。
  4. 口径固定：一段、本科（含普通/中外合作/预科/定向，不含专科）；主年份默认最近一年。

实现说明（2026-12-22 / 2026-12-25）：
  跨年血缘用 SQL LEFT JOIN 两遍 `v_program_line` 时，带 ORDER BY 的分页查询会
  退化到 20 秒以上（视图嵌套 + 无合适索引）。因此改为进程内只读快照：
  按库文件 mtime 失效，按主年份分别载入单元与其全部往年血缘位次（约 0.3 秒），
  之后的筛选/排序/分页/聚合都在内存里完成（单次约 10–20ms）。
  快照只在服务端内存，不改变「前端拿不到全量」的约束。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

try:
    import geo_region
except ImportError:  # 兼容以包形式 import webapp.admit_query
    from webapp import geo_region  # type: ignore

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

BATCH = "一段"
LEVEL = "本科"
DEFAULT_PREV_COUNT = 2     # 默认展示：主年份 + 前 2 个年份（共 3 列位次）

PAGE_DEFAULT = 30
PAGE_MAX = 50
OFFSET_MAX = 2000          # 翻页上限：约 66 页，防止把整表一页页拉完
GROUP_DEFAULT = 30
GROUP_MAX = 100
SUGGEST_DEFAULT = 10
SUGGEST_MAX = 20
VALUES_DEFAULT = 30        # 列筛选下拉：一次最多取多少个去重值
VALUES_MAX = 50
EXPORT_MAX = 80
MAX_IN_VALUES = 200        # 单列多选最多 200 个取值
DEFAULT_MY_RANK = 3000
STABLE_BAND = 1.2          # 稳 = 我的位次 ~ 我的位次×1.2；保 = 高于该上限

REQ_MODES = ("all", "wlh", "free")
TIERS = ("冲", "稳", "保")
# 院校层次按教育部核定主体院校口径（core_school.is_985/is_211/is_dfc）；
# 「其他」= 无以上三项标记，保证四类互斥且完备（与题库 Q38 名单口径一致）。
SCHOOL_TIER_VALUES = ("985", "211", "双一流", "其他")
VALUE_FIELDS = ("school", "major", "city", "province", "region", "req", "school_tier")

# 非年份列的排序字段；年份列排序键为 "r<年份>"（如 r2026）
STATIC_SORTS = ("chg", "score", "plan", "admit", "school", "major")

POLICY = (
    "数据由服务端按条件查询、分页返回，页面不内嵌全量数据；"
    "主年份默认取最近一年，可切换其他年份；默认展示主年份与前两年位次，"
    "更早年份可按需勾选增加；"
    "单页最多 50 条、汇总最多 100 组、列筛选下拉每次最多 50 个取值；"
    "不提供整表或筛选结果全量导出，导出仅针对「我的志愿清单」中已选定的志愿（最多 80 个）；"
    "院校层次按教育部核定主体院校口径（分校区/医学院等临时口径行不单独计入 985/211/双一流）。"
)

_CACHE: dict[str, Any] = {"sig": None, "info": None, "by_year": {}}


def _ro() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def clear_cache() -> None:
    """测试或数据更新后强制重载快照。"""
    _CACHE.update(sig=None, info=None, by_year={})


def _sig() -> tuple[int, int]:
    st = DB.stat()
    return (st.st_mtime_ns, st.st_size)


def _norm_city(v: str | None) -> str:
    """展示与筛选统一去掉末尾的「市」：杭州市 → 杭州。"""
    v = (v or "").strip()
    return v[:-1] if v.endswith("市") and len(v) > 1 else v


def _years_info() -> dict[str, Any]:
    """可用年份与每年规模（只含计数，不含任何名称清单），按库文件 mtime 失效。"""
    sig = _sig()
    if _CACHE["sig"] != sig or _CACHE["info"] is None:
        _CACHE.update(sig=sig, info=None, by_year={})
        con = _ro()
        try:
            rows = con.execute(
                """SELECT a.year AS year, COUNT(*) AS units,
                          COUNT(DISTINCT a.school_id) AS schools,
                          COUNT(DISTINCT CASE WHEN COALESCE(s.city, '') <> '' THEN s.city END) AS cities
                   FROM v_program_line a
                   JOIN core_school s ON s.school_id = a.school_id
                   WHERE a.batch = ? AND a.enroll_level = ?
                   GROUP BY a.year HAVING COUNT(*) > 0
                   ORDER BY a.year DESC""", (BATCH, LEVEL)).fetchall()
        finally:
            con.close()
        by_year = {int(r["year"]): {"units": int(r["units"]),
                                    "schools": int(r["schools"]),
                                    "cities": int(r["cities"])} for r in rows}
        years = sorted(by_year, reverse=True)
        if not years:
            raise RuntimeError("库中没有可用的「一段 · 本科」年份数据")
        _CACHE["info"] = {"years": years, "by_year": by_year, "default_year": years[0]}
    return _CACHE["info"]


def default_year() -> int:
    """最近一年（默认主年份）。"""
    return _years_info()["default_year"]


def _resolve(year: int | str | None) -> tuple[int, dict[str, Any]]:
    info = _years_info()
    if year is None or str(year).strip() == "":
        return info["default_year"], info
    try:
        y = int(year)
    except (TypeError, ValueError):
        raise ValueError("年份必须是整数") from None
    if y not in info["by_year"]:
        avail = info["years"]
        raise ValueError(f"不支持的年份：{y}（可用 {min(avail)}–{max(avail)}）")
    return y, info


def _school_tiers(r: sqlite3.Row) -> list[str]:
    """院校层次标签：只认教育部核定主体院校（moe_code 且 match_status=matched）。

    分校区、医学院等 SX 临时口径行不单独贴 985/211/双一流标签，
    与题库 Q38「不含医学院、分校区等重复口径」一致；这些行的录取数据仍可按院校名查到。
    """
    if not (r["moe_code"] and r["match_status"] == "matched"):
        return []
    return [t for t, flag in (("985", r["is_985"]), ("211", r["is_211"]),
                              ("双一流", r["is_dfc"])) if flag]


def _load(year: int) -> dict[str, Any]:
    """某主年份的只读快照：当年单元 + 全部往年同血缘位次（按库文件 mtime 失效）。"""
    info = _years_info()
    if _CACHE["sig"] != _sig():
        clear_cache()
        info = _years_info()
    cached = _CACHE["by_year"].get(year)
    if cached is not None:
        return cached

    prev_years = [y for y in info["years"] if y < year]
    con = _ro()
    try:
        has_std = "province_std" in {
            r[1] for r in con.execute("PRAGMA table_info(core_school)")}
        prov_cols = ("s.province_std AS province_std, s.region_std AS region_std,"
                     if has_std else "NULL AS province_std, NULL AS region_std,")
        base = con.execute(
            f"""SELECT a.program_id, a.school_id, s.name AS school, s.moe_code AS moe_code,
                      {prov_cols}
                      a.enroll_name AS major,
                      COALESCE(s.city, '') AS city, COALESCE(rq.req_text, '') AS req,
                      a.min_rank AS r_main, a.min_score AS score, a.plan_count AS plan,
                      a.admit_count AS admit, a.lineage_key AS lineage_key,
                      COALESCE(s.is_985, 0) AS is_985, COALESCE(s.is_211, 0) AS is_211,
                      COALESCE(s.is_dfc, 0) AS is_dfc, s.moe_code AS moe_code,
                      COALESCE(s.match_status, '') AS match_status
               FROM v_program_line a
               JOIN core_school s ON s.school_id = a.school_id
               LEFT JOIN core_subject_req rq ON rq.req_id = a.subject_req_id
               WHERE a.year = ? AND a.batch = ? AND a.enroll_level = ?""",
            (year, BATCH, LEVEL)).fetchall()
        prev: dict[int, dict[str, int]] = {}
        for y in prev_years:
            prev[y] = {
                r["lineage_key"]: int(r["min_rank"])
                for r in con.execute(
                    """SELECT lineage_key, min_rank FROM v_program_line
                       WHERE year = ? AND batch = ? AND enroll_level = ?
                         AND min_rank IS NOT NULL""", (y, BATCH, LEVEL)).fetchall()
            }
    finally:
        con.close()

    items: list[dict[str, Any]] = []
    for r in base:
        # 方案 B 入库后优先读 core_school.province_std / region_std（未归省存 NULL 的行回退口径计算）；
        # 原 core_school.province 历史存城市名，不直接当省份用。
        prov = r["province_std"] or geo_region.province_for(r["school_id"], r["moe_code"])
        reg = r["region_std"] or geo_region.region_for_province(prov)
        lk = r["lineage_key"]
        ranks: dict[int, int | None] = {year: r["r_main"]}
        for y in prev_years:
            ranks[y] = prev[y].get(lk)
        items.append({
            "program_id": r["program_id"],
            "school_id": r["school_id"],
            "school": r["school"],
            "major": r["major"],
            "province": prov,
            "region": reg,
            "city": _norm_city(r["city"]),
            "req": r["req"] or "",
            "ranks": ranks,
            "score": r["score"],
            "plan": r["plan"],
            "admit": r["admit"],
            "school_tiers": _school_tiers(r),
        })

    data = {
        "year": year,
        "years": [year] + prev_years,
        "items": items,
        "by_program": {it["program_id"]: it for it in items},
        "schools": sorted({it["school"] for it in items}),
        "majors": sorted({it["major"] for it in items}),
        "provinces": sorted({it["province"] for it in items if it["province"]}),
        "regions": [r for r in geo_region.REGIONS if any(it["region"] == r for it in items)],
        "cities": sorted({it["city"] for it in items if it["city"]}),
        "school_set": {it["school"] for it in items},
        "major_set": {it["major"] for it in items},
        "units": len(items),
        "school_count": len({it["school_id"] for it in items}),
        "city_count": len({it["city"] for it in items if it["city"]}),
    }
    _CACHE["by_year"][year] = data
    return data


def _public(it: dict[str, Any], years: list[int]) -> dict[str, Any]:
    return {
        "program_id": it["program_id"],
        "school": it["school"],
        "major": it["major"],
        "province": it["province"],
        "region": it["region"],
        "city": it["city"],
        "req": it["req"],
        "ranks": {y: it["ranks"].get(y) for y in years},
        "score": it["score"],
        "plan": it["plan"],
        "admit": it["admit"],
        "school_tiers": list(it["school_tiers"]),
    }


def _req_ok(req: str, mode: str) -> bool:
    """物化生考生：要求历史/政治/地理（且未写「任选」）的专业不可报。"""
    if mode == "wlh":
        if any(k in req for k in ("历史", "政治", "地理")) and "选考" in req and "任" not in req:
            return False
        return True
    if mode == "free":
        return (req == "" or "不提" in req or "不限" in req)
    return True


def _clean_in(values: Any, label: str) -> set[str]:
    """列筛选的多选值：去空去重，最多 MAX_IN_VALUES 个。"""
    if values is None:
        return set()
    if isinstance(values, str):
        values = [values]
    out: set[str] = set()
    for v in values:
        s = str(v).strip()
        if s:
            out.add(s)
    if len(out) > MAX_IN_VALUES:
        raise ValueError(f"{label} 筛选最多 {MAX_IN_VALUES} 个取值，当前 {len(out)} 个")
    return out


def _range(lo: Any, hi: Any, label: str) -> tuple[int | None, int | None]:
    lo = None if lo in (None, "") else int(lo)
    hi = None if hi in (None, "") else int(hi)
    if lo is not None and hi is not None and lo > hi:
        raise ValueError(f"{label}区间下限不能大于上限")
    return lo, hi


def _filtered(data: dict[str, Any], *, school: str | None = None,
              major: str | None = None,               city: str | None = None,
              province: str | None = None, region: str | None = None,
              req: str | None = None, rank_lo: int | None = None,
              rank_hi: int | None = None, score_lo: int | None = None,
              score_hi: int | None = None, plan_min: int | None = None,
              tier: str | None = None, my_rank: int | None = None,
              school_in: Any = None, major_in: Any = None,
              city_in: Any = None, province_in: Any = None, region_in: Any = None,
              req_in: Any = None,
              rank_year: int | str | None = None,
              rank_range: Any = None,
              plan_lo: int | None = None, plan_hi: int | None = None,
              admit_lo: int | None = None, admit_hi: int | None = None,
              school_tier: str | None = None, school_tier_in: Any = None,
              ) -> list[dict[str, Any]]:
    """所有筛选条件按「列内 OR、列间 AND」组合（与 Excel 自动筛选一致）。

    - school/major 为文本包含（完整名精确）；school_in/major_in/city_in/req_in 为多选精确；
    - rank_lo/rank_hi 默认作用在主年份位次上，rank_year 可指定某一往年列；
    - plan_min 为「计划数 ≥」的旧参数，等价于 plan_lo。
    """
    main = data["year"]
    school = (school or "").strip()
    major = (major or "").strip()
    city = _norm_city(city)
    province = geo_region.norm_province(province)
    region = geo_region.norm_region(region)
    req = (req or "all").strip()
    if req not in REQ_MODES:
        raise ValueError("选考要求只支持 all / wlh / free")
    rank_lo, rank_hi = _range(rank_lo, rank_hi, "位次")
    score_lo, score_hi = _range(score_lo, score_hi, "分数")
    if plan_min not in (None, "") and plan_lo in (None, ""):
        plan_lo = int(plan_min)
    plan_lo, plan_hi = _range(plan_lo, plan_hi, "计划数")
    admit_lo, admit_hi = _range(admit_lo, admit_hi, "录取数")
    if rank_year in (None, ""):
        ry = main
    else:
        try:
            ry = int(rank_year)
        except (TypeError, ValueError):
            raise ValueError("rank_year 必须是整数") from None
        if ry not in data["years"]:
            raise ValueError(f"位次筛选年份 {ry} 不在当前对照年份内（{data['years']}）")
    school_set = _clean_in(school_in, "院校")
    major_set = _clean_in(major_in, "专业")
    city_set = {_norm_city(v) for v in _clean_in(city_in, "城市")}
    prov_set = {geo_region.norm_province(v) for v in _clean_in(province_in, "省份")}
    reg_set = {geo_region.norm_region(v) for v in _clean_in(region_in, "大区")}
    req_set = _clean_in(req_in, "选考要求")
    tier_set = _clean_in(school_tier_in, "院校层次")
    if school_tier not in (None, ""):
        tier_set.add(str(school_tier).strip())
    bad_tiers = tier_set - set(SCHOOL_TIER_VALUES)
    if bad_tiers:
        raise ValueError("院校层次只支持 " + " / ".join(SCHOOL_TIER_VALUES)
                         + f"（不合法：{'、'.join(sorted(bad_tiers))}）")
    prov_exact = bool(province) and province in geo_region.ALL_PROVINCE_SET
    # 位次列区间筛选：可重复，格式「年份:下限:上限」（任一端可留空），可同时筛多个年份列
    rr: dict[int, tuple[int | None, int | None]] = {}
    if rank_range not in (None, ""):
        specs = [rank_range] if isinstance(rank_range, str) else list(rank_range)
        for spec in specs:
            parts = str(spec).split(":")
            if len(parts) != 3:
                raise ValueError("rank_range 格式应为「年份:下限:上限」，如 2026:100:500")
            try:
                yy = int(parts[0])
            except ValueError:
                raise ValueError(f"rank_range 年份不合法：{spec}") from None
            if yy not in data["years"]:
                raise ValueError(f"位次筛选年份 {yy} 不在当前对照年份内（{data['years']}）")
            rlo, rhi = _range(parts[1].strip() or None, parts[2].strip() or None, f"{yy} 位次")
            if rlo is None and rhi is None:
                continue
            rr[yy] = (rlo, rhi)
    tier = (tier or "").strip()
    if tier in ("", "all"):
        tier = ""
    elif tier not in TIERS:
        raise ValueError("档位只支持 冲 / 稳 / 保")
    base_rank = int(my_rank or DEFAULT_MY_RANK)
    if base_rank < 1:
        raise ValueError("我的位次必须是正整数")
    stable_hi = int(round(base_rank * STABLE_BAND))

    school_exact = bool(school) and school in data["school_set"]
    major_exact = bool(major) and major in data["major_set"]

    out = []
    for it in data["items"]:
        r_main = it["ranks"].get(main)
        if school:
            if school_exact:
                if it["school"] != school:
                    continue
            elif school not in it["school"]:
                continue
        if major:
            if major_exact:
                if it["major"] != major:
                    continue
            elif major not in it["major"]:
                continue
        if city and it["city"] != city:
            continue
        if province:
            if prov_exact:
                if it["province"] != province:
                    continue
            elif province not in it["province"]:
                continue
        if region and it["region"] != region:
            continue
        if req != "all" and not _req_ok(it["req"], req):
            continue
        if school_set and it["school"] not in school_set:
            continue
        if major_set and it["major"] not in major_set:
            continue
        if city_set and it["city"] not in city_set:
            continue
        if prov_set and it["province"] not in prov_set:
            continue
        if reg_set and it["region"] not in reg_set:
            continue
        if req_set and (it["req"] or "") not in req_set:
            continue
        if tier_set:
            tags = set(it["school_tiers"]) if it["school_tiers"] else {"其他"}
            if not (tags & tier_set):
                continue
        if rank_lo is not None or rank_hi is not None:
            rv = it["ranks"].get(ry)
            if rv is None:
                continue
            if rank_lo is not None and rv < rank_lo:
                continue
            if rank_hi is not None and rv > rank_hi:
                continue
        bad_rank = False
        for yy, (rlo, rhi) in rr.items():
            rv = it["ranks"].get(yy)
            if rv is None or (rlo is not None and rv < rlo) or (rhi is not None and rv > rhi):
                bad_rank = True
                break
        if bad_rank:
            continue
        if score_lo is not None and (it["score"] is None or it["score"] < score_lo):
            continue
        if score_hi is not None and (it["score"] is None or it["score"] > score_hi):
            continue
        if plan_lo is not None and (it["plan"] is None or it["plan"] < plan_lo):
            continue
        if plan_hi is not None and (it["plan"] is None or it["plan"] > plan_hi):
            continue
        if admit_lo is not None and (it["admit"] is None or it["admit"] < admit_lo):
            continue
        if admit_hi is not None and (it["admit"] is None or it["admit"] > admit_hi):
            continue
        if tier == "冲" and not (r_main is not None and r_main < base_rank):
            continue
        if tier == "稳" and not (r_main is not None and base_rank <= r_main <= stable_hi):
            continue
        if tier == "保" and not (r_main is not None and r_main > stable_hi):
            continue
        out.append(it)
    return out


def _median(nums: list[int]) -> int | None:
    if not nums:
        return None
    s = sorted(nums)
    m = len(s) // 2
    if len(s) % 2:
        return int(s[m])
    return int(round((s[m - 1] + s[m]) / 2))


def _sort_value(it: dict[str, Any], sort: str, data: dict[str, Any]) -> Any:
    if sort == "chg":
        # 位次变化：主年份与「最早可得的往年」之差的绝对值；没有往年数据则为 None
        main = data["year"]
        base = None
        for y in sorted(data["years"]):
            if y == main:
                continue
            v = it["ranks"].get(y)
            if v is not None:
                base = v
                break
        m = it["ranks"].get(main)
        return abs(m - base) if (base is not None and m is not None) else None
    if sort.startswith("r") and sort[1:].isdigit():
        return it["ranks"].get(int(sort[1:]))
    return it[sort]


def _check_sort(sort: str, data: dict[str, Any]) -> str:
    if sort in STATIC_SORTS:
        return sort
    if sort.startswith("r") and sort[1:].isdigit():
        y = int(sort[1:])
        if y in data["years"]:
            return sort
        raise ValueError(f"排序年份 {y} 不在当前对照年份内（{data['years']}）")
    raise ValueError(f"不支持的排序字段：{sort}")


def rows(*, year: int | str | None = None, sort: str | None = None,
         direction: str = "asc", limit: int = PAGE_DEFAULT, offset: int = 0,
         **filters: Any) -> dict[str, Any]:
    """按条件取一页明细（单页 ≤ PAGE_MAX），并给出命中集合的统计量。"""
    limit = max(1, min(int(limit or PAGE_DEFAULT), PAGE_MAX))
    offset = int(offset or 0)
    if offset < 0:
        offset = 0
    if offset > OFFSET_MAX:
        raise ValueError(f"翻页过深：offset 上限 {OFFSET_MAX}，请用院校/专业/位次等条件缩小范围")
    desc = str(direction or "asc").lower() in ("desc", "down", "-1")

    main, _ = _resolve(year)
    data = _load(main)
    sort = _check_sort(sort or f"r{main}", data)

    matched = _filtered(data, **filters)
    n = len(matched)
    ranks = [it["ranks"][main] for it in matched if it["ranks"].get(main) is not None]
    scores = [it["score"] for it in matched if it["score"] is not None]
    plans = [it["plan"] for it in matched if it["plan"] is not None]

    def sort_key(it: dict[str, Any]) -> tuple:
        v = _sort_value(it, sort, data)
        null_last = v is None
        if desc:
            # None 永远排最后：先按是否为空，再按值降序（字符串取反需另行处理）
            if isinstance(v, str):
                return (null_last, tuple(-ord(c) for c in v), it["program_id"])
            return (null_last, -(v or 0), it["program_id"])
        if isinstance(v, str):
            return (null_last, v, it["program_id"])
        return (null_last, v if v is not None else 0, it["program_id"])

    ordered = sorted(matched, key=sort_key)
    page = ordered[offset:offset + limit]
    return {
        "year": main, "years": data["years"], "batch": BATCH, "level": LEVEL,
        "total": n, "limit": limit, "offset": offset,
        "sort": sort, "direction": "desc" if desc else "asc",
        "stats": {
            "median_rank": _median(ranks),
            "min_rank": min(ranks) if ranks else None,
            "max_rank": max(ranks) if ranks else None,
            "avg_score": round(sum(scores) / len(scores), 1) if scores else None,
            "plan_sum": int(sum(plans)) if plans else 0,
        },
        "rows": [_public(it, data["years"]) for it in page],
    }


def group(*, year: int | str | None = None, by: str = "school",
          limit: int = GROUP_DEFAULT, offset: int = 0, **filters: Any) -> dict[str, Any]:
    """按院校 / 专业 / 省份 / 大区分组汇总（只返回聚合值，最多 GROUP_MAX 组）。"""
    if by not in ("school", "major", "province", "region"):
        raise ValueError("by 只支持 school / major / province / region")
    limit = max(1, min(int(limit or GROUP_DEFAULT), GROUP_MAX))
    offset = max(0, int(offset or 0))
    main, _ = _resolve(year)
    data = _load(main)
    matched = _filtered(data, **filters)

    buckets: dict[str, list[dict[str, Any]]] = {}
    for it in matched:
        buckets.setdefault(it[by], []).append(it)

    out = []
    for name, vs in buckets.items():
        ranks = [v["ranks"][main] for v in vs if v["ranks"].get(main) is not None]
        scores = [v["score"] for v in vs if v["score"] is not None]
        plans = [v["plan"] for v in vs if v["plan"] is not None]
        out.append({
            "name": name,
            "n": len(vs),
            "min_rank": min(ranks) if ranks else None,
            "max_rank": max(ranks) if ranks else None,
            "median_rank": _median(ranks),
            "avg_score": round(sum(scores) / len(scores), 1) if scores else None,
            "plan_sum": int(sum(plans)) if plans else 0,
        })
    out.sort(key=lambda x: (x["median_rank"] is None, x["median_rank"] or 0, x["name"]))
    return {
        "year": main, "by": by, "total_groups": len(out), "limit": limit, "offset": offset,
        "total_rows": len(matched), "groups": out[offset:offset + limit],
    }


def suggest(field: str, q: str | None, limit: int = SUGGEST_DEFAULT,
            year: int | str | None = None) -> dict[str, Any]:
    """输入联想：只在输入了关键词时返回最多 SUGGEST_MAX 个候选，空输入不返回列表。"""
    q = (q or "").strip()
    limit = max(1, min(int(limit or SUGGEST_DEFAULT), SUGGEST_MAX))
    if not q:
        return {"field": field, "q": "", "items": []}
    main, _ = _resolve(year)
    data = _load(main)
    pool = {"school": data["schools"], "major": data["majors"], "city": data["cities"],
            "province": data["provinces"], "region": list(data["regions"])}.get(field)
    if pool is None:
        raise ValueError("field 只支持 " + " / ".join(("school", "major", "city", "province", "region")))
    qn = _norm_city(q) if field == "city" else q
    hits = [v for v in pool if qn in v]
    hits.sort(key=lambda v: (0 if v.startswith(qn) else 1, len(v), v))
    return {"field": field, "q": q, "items": hits[:limit]}


def values(field: str, q: str | None = None, year: int | str | None = None,
           limit: int = VALUES_DEFAULT, **filters: Any) -> dict[str, Any]:
    """列筛选下拉的去重取值（Excel 式勾选列表）：返回 value + 命中条数，最多 VALUES_MAX 个。

    - 只返回聚合后的取值与计数，不返回整表；一次最多 50 个，可输入关键词 q 缩小；
    - filters 为当前其它列的筛选条件，所以下拉里看到的计数就是「在当前筛选结果中」的条数
      （与 Excel 自动筛选一致；调用方应去掉本列自身的筛选条件）。
    """
    if field not in VALUE_FIELDS:
        raise ValueError("field 只支持 " + " / ".join(VALUE_FIELDS))
    limit = max(1, min(int(limit or VALUES_DEFAULT), VALUES_MAX))
    q = (q or "").strip()
    main, _ = _resolve(year)
    data = _load(main)
    matched = _filtered(data, **filters)
    qn = _norm_city(q) if field == "city" else q
    if field == "school_tier":
        # 四类是固定枚举，按固定顺序给出当前筛选结果中的命中条数
        counts = {t: 0 for t in SCHOOL_TIER_VALUES}
        for it in matched:
            tags = it["school_tiers"] or ["其他"]
            for t in tags:
                counts[t] = counts.get(t, 0) + 1
        ordered = [(t, n) for t, n in counts.items() if n and (not qn or qn in t)]
    else:
        counts = {}
        for it in matched:
            v = it.get(field) or ""
            if not v:
                continue
            if qn and qn not in v:
                continue
            counts[v] = counts.get(v, 0) + 1
        ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    items = [{"value": v, "n": n} for v, n in ordered[:limit]]
    return {
        "field": field, "year": main, "q": q,
        "total": len(ordered) if field == "school_tier" else len(counts),
        "shown": len(items), "limit": limit,
        "truncated": (len(ordered) if field == "school_tier" else len(counts)) > len(items),
        "items": items,
    }


def meta(year: int | str | None = None) -> dict[str, Any]:
    """只返回规模数字与口径，不返回任何名称清单。"""
    info = _years_info()
    y, _ = _resolve(year)
    cur = info["by_year"][y]
    prev_avail = [v for v in info["years"] if v < y]
    return {
        "year": y,
        "default_year": info["default_year"],
        "years": info["years"],
        "prev_years": prev_avail[:DEFAULT_PREV_COUNT],
        "prev_available": prev_avail,
        "by_year": {str(k): dict(v) for k, v in info["by_year"].items()},
        "batch": BATCH, "level": LEVEL,
        "units": cur["units"], "schools": cur["schools"], "cities": cur["cities"],
        "page_max": PAGE_MAX, "export_max": EXPORT_MAX,
        "values_max": VALUES_MAX, "school_tiers": list(SCHOOL_TIER_VALUES),
        "policy": POLICY,
    }


def export(program_ids: list[str], year: int | str | None = None) -> list[dict[str, Any]]:
    """按白名单（已选定志愿的 program_id）取数，保持传入顺序；不合法即拒绝。"""
    ids: list[str] = []
    for pid in program_ids or []:
        pid = str(pid).strip()
        if pid and pid not in ids:
            ids.append(pid)
    if not ids:
        raise ValueError("没有选定任何志愿，无法导出")
    if len(ids) > EXPORT_MAX:
        raise ValueError(f"最多导出 {EXPORT_MAX} 个志愿，当前 {len(ids)} 个")
    main, _ = _resolve(year)
    data = _load(main)
    by_id = data["by_program"]
    missing = [i for i in ids if i not in by_id]
    if missing:
        raise ValueError(
            f"有 {len(missing)} 个志愿不在 {main} 年一段本科数据中（可能已失效），请从清单删除后重试")
    return [_public(by_id[i], data["years"]) for i in ids]


def csv_head(years: list[int]) -> list[str]:
    return ["序号"] + [f"{y}位次" for y in years] + [
        "最低分", "院校", "院校层次", "专业", "计划数", "录取数", "省份", "大区", "城市", "选考要求"]


def _csv_cell(v: Any) -> str:
    return '"' + str("" if v is None else v).replace('"', '""') + '"'


def to_csv(items: list[dict[str, Any]], years: list[int] | None = None) -> str:
    """把已选定志愿渲染成带 BOM 的 CSV 文本（Excel 直接打开不乱码）。

    years 为要导出的位次列（降序）；缺省取第一条记录的全部位次年份。
    """
    if not items:
        raise ValueError("没有可导出的记录")
    if not years:
        years = sorted(items[0].get("ranks", {}).keys(), reverse=True)
    lines = [",".join(csv_head(years))]
    for i, r in enumerate(items, 1):
        ranks = r.get("ranks", {})
        vals: list[Any] = [i] + [ranks.get(y) for y in years] + [
            r.get("score"), r.get("school"), "/".join(r.get("school_tiers") or []) or "—",
            r.get("major"), r.get("plan"), r.get("admit"),
            r.get("province"), r.get("region"), r.get("city"), r.get("req"),
        ]
        lines.append(",".join(_csv_cell(v) for v in vals))
    return "\ufeff" + "\r\n".join(lines) + "\r\n"
