"""2025 一段本科招生单元查询：服务端筛选 + 分页 + 聚合（只读）。

背景（2026-12-22）：
  早先的「查询工作台」把 2025 一段本科全部 15,402 条记录内嵌进 HTML（约 765KB），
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
  4. 口径固定：2025 年、一段、本科（含普通/中外合作/预科/定向，不含专科）。

实现说明（2026-12-22）：
  跨年血缘用 SQL LEFT JOIN 两遍 `v_program_line` 时，带 ORDER BY 的分页查询会
  退化到 20 秒以上（视图嵌套 + 无合适索引）。因此改为进程内只读快照：
  按库文件 mtime 失效，一次性载入 2025 单元与 2024/2023 血缘位次（约 0.3 秒），
  之后的筛选/排序/分页/聚合都在内存里完成（单次约 10–20ms）。
  快照只在服务端内存，不改变「前端拿不到全量」的约束。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"

YEAR = 2025
BATCH = "一段"
LEVEL = "本科"
PREV_YEARS = (2024, 2023)

PAGE_DEFAULT = 30
PAGE_MAX = 50
OFFSET_MAX = 2000          # 翻页上限：约 66 页，防止把整表一页页拉完
GROUP_DEFAULT = 30
GROUP_MAX = 100
SUGGEST_DEFAULT = 10
SUGGEST_MAX = 20
EXPORT_MAX = 80
DEFAULT_MY_RANK = 3000
STABLE_BAND = 1.2          # 稳 = 我的位次 ~ 我的位次×1.2；保 = 高于该上限

REQ_MODES = ("all", "wlh", "free")
TIERS = ("冲", "稳", "保")

SORT_KEYS = ("r25", "r24", "r23", "chg", "score", "plan", "admit", "school", "major")

POLICY = (
    "数据由服务端按条件查询、分页返回，页面不内嵌全量数据；"
    "单页最多 50 条、汇总最多 100 组；不提供整表或筛选结果全量导出，"
    "导出仅针对「我的志愿清单」中已选定的志愿（最多 80 个）。"
)

_ROW_FIELDS = ("program_id", "school", "major", "city", "req",
               "r25", "r24", "r23", "score", "plan", "admit")

_CACHE: dict[str, Any] = {"sig": None, "data": None}


def _ro() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def clear_cache() -> None:
    """测试或数据更新后强制重载快照。"""
    _CACHE["sig"] = None
    _CACHE["data"] = None


def _norm_city(v: str | None) -> str:
    """展示与筛选统一去掉末尾的「市」：杭州市 → 杭州。"""
    v = (v or "").strip()
    return v[:-1] if v.endswith("市") and len(v) > 1 else v


def _load() -> dict[str, Any]:
    """按库文件 mtime 失效的只读快照。"""
    st = DB.stat()
    sig = (st.st_mtime_ns, st.st_size)
    if _CACHE["sig"] == sig and _CACHE["data"] is not None:
        return _CACHE["data"]

    con = _ro()
    try:
        base = con.execute(
            """SELECT a.program_id, a.school_id, s.name AS school, a.enroll_name AS major,
                      COALESCE(s.city, '') AS city, COALESCE(rq.req_text, '') AS req,
                      a.min_rank AS r25, a.min_score AS score, a.plan_count AS plan,
                      a.admit_count AS admit, a.lineage_key AS lineage_key
               FROM v_program_line a
               JOIN core_school s ON s.school_id = a.school_id
               LEFT JOIN core_subject_req rq ON rq.req_id = a.subject_req_id
               WHERE a.year = ? AND a.batch = ? AND a.enroll_level = ?""",
            (YEAR, BATCH, LEVEL)).fetchall()
        prev: dict[int, dict[str, int]] = {}
        for y in PREV_YEARS:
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
        lk = r["lineage_key"]
        items.append({
            "program_id": r["program_id"],
            "school_id": r["school_id"],
            "school": r["school"],
            "major": r["major"],
            "city": _norm_city(r["city"]),
            "req": r["req"] or "",
            "r25": r["r25"],
            "r24": prev[2024].get(lk),
            "r23": prev[2023].get(lk),
            "score": r["score"],
            "plan": r["plan"],
            "admit": r["admit"],
        })

    data = {
        "items": items,
        "by_program": {it["program_id"]: it for it in items},
        "schools": sorted({it["school"] for it in items}),
        "majors": sorted({it["major"] for it in items}),
        "cities": sorted({it["city"] for it in items if it["city"]}),
        "school_set": {it["school"] for it in items},
        "major_set": {it["major"] for it in items},
        "units": len(items),
        "school_count": len({it["school_id"] for it in items}),
        "city_count": len({it["city"] for it in items if it["city"]}),
    }
    _CACHE.update(sig=sig, data=data)
    return data


def _public(it: dict[str, Any]) -> dict[str, Any]:
    return {k: it[k] for k in _ROW_FIELDS}


def _req_ok(req: str, mode: str) -> bool:
    """物化生考生：要求历史/政治/地理（且未写「任选」）的专业不可报。"""
    if mode == "wlh":
        if any(k in req for k in ("历史", "政治", "地理")) and "选考" in req and "任" not in req:
            return False
        return True
    if mode == "free":
        return (req == "" or "不提" in req or "不限" in req)
    return True


def _filtered(data: dict[str, Any], *, school: str | None = None,
              major: str | None = None, city: str | None = None,
              req: str | None = None, rank_lo: int | None = None,
              rank_hi: int | None = None, score_lo: int | None = None,
              score_hi: int | None = None, plan_min: int | None = None,
              tier: str | None = None, my_rank: int | None = None) -> list[dict[str, Any]]:
    school = (school or "").strip()
    major = (major or "").strip()
    city = _norm_city(city)
    req = (req or "all").strip()
    if req not in REQ_MODES:
        raise ValueError("选考要求只支持 all / wlh / free")
    for lo, hi, label in ((rank_lo, rank_hi, "位次"), (score_lo, score_hi, "分数")):
        if lo is not None and hi is not None and lo > hi:
            raise ValueError(f"{label}区间下限不能大于上限")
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
        if req != "all" and not _req_ok(it["req"], req):
            continue
        if rank_lo is not None and it["r25"] < rank_lo:
            continue
        if rank_hi is not None and it["r25"] > rank_hi:
            continue
        if score_lo is not None and (it["score"] is None or it["score"] < score_lo):
            continue
        if score_hi is not None and (it["score"] is None or it["score"] > score_hi):
            continue
        if plan_min is not None and int(plan_min) > 0 and (it["plan"] or 0) < plan_min:
            continue
        if tier == "冲" and not it["r25"] < base_rank:
            continue
        if tier == "稳" and not base_rank <= it["r25"] <= stable_hi:
            continue
        if tier == "保" and not it["r25"] > stable_hi:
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


def rows(*, sort: str = "r25", direction: str = "asc",
         limit: int = PAGE_DEFAULT, offset: int = 0, **filters: Any) -> dict[str, Any]:
    """按条件取一页明细（单页 ≤ PAGE_MAX），并给出命中集合的统计量。"""
    limit = max(1, min(int(limit or PAGE_DEFAULT), PAGE_MAX))
    offset = int(offset or 0)
    if offset < 0:
        offset = 0
    if offset > OFFSET_MAX:
        raise ValueError(f"翻页过深：offset 上限 {OFFSET_MAX}，请用院校/专业/位次等条件缩小范围")
    if sort not in SORT_KEYS:
        raise ValueError(f"不支持的排序字段：{sort}")
    desc = str(direction or "asc").lower() in ("desc", "down", "-1")

    data = _load()
    matched = _filtered(data, **filters)
    n = len(matched)
    ranks = [it["r25"] for it in matched if it["r25"] is not None]
    scores = [it["score"] for it in matched if it["score"] is not None]
    plans = [it["plan"] for it in matched if it["plan"] is not None]

    def sort_key(it: dict[str, Any]) -> tuple:
        if sort == "chg":
            # 位次变化：2025 与「最早可得的往年」之差的绝对值；没有往年数据排最后
            base = it["r23"] if it["r23"] is not None else it["r24"]
            v = abs(it["r25"] - base) if base is not None else None
        else:
            v = it[sort]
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
        "year": YEAR, "batch": BATCH, "level": LEVEL,
        "total": n, "limit": limit, "offset": offset,
        "sort": sort, "direction": "desc" if desc else "asc",
        "stats": {
            "median_rank": _median(ranks),
            "min_rank": min(ranks) if ranks else None,
            "max_rank": max(ranks) if ranks else None,
            "avg_score": round(sum(scores) / len(scores), 1) if scores else None,
            "plan_sum": int(sum(plans)) if plans else 0,
        },
        "rows": [_public(it) for it in page],
    }


def group(*, by: str = "school", limit: int = GROUP_DEFAULT, offset: int = 0,
          **filters: Any) -> dict[str, Any]:
    """按院校 / 专业分组汇总（只返回聚合值，最多 GROUP_MAX 组）。"""
    if by not in ("school", "major"):
        raise ValueError("by 只支持 school / major")
    limit = max(1, min(int(limit or GROUP_DEFAULT), GROUP_MAX))
    offset = max(0, int(offset or 0))
    data = _load()
    matched = _filtered(data, **filters)

    buckets: dict[str, list[dict[str, Any]]] = {}
    for it in matched:
        buckets.setdefault(it[by], []).append(it)

    out = []
    for name, vs in buckets.items():
        ranks = [v["r25"] for v in vs if v["r25"] is not None]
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
        "by": by, "total_groups": len(out), "limit": limit, "offset": offset,
        "total_rows": len(matched), "groups": out[offset:offset + limit],
    }


def suggest(field: str, q: str | None, limit: int = SUGGEST_DEFAULT) -> dict[str, Any]:
    """输入联想：只在输入了关键词时返回最多 SUGGEST_MAX 个候选，空输入不返回列表。"""
    q = (q or "").strip()
    limit = max(1, min(int(limit or SUGGEST_DEFAULT), SUGGEST_MAX))
    if not q:
        return {"field": field, "q": "", "items": []}
    data = _load()
    pool = {"school": data["schools"], "major": data["majors"], "city": data["cities"]}.get(field)
    if pool is None:
        raise ValueError("field 只支持 school / major / city")
    qn = _norm_city(q) if field == "city" else q
    hits = [v for v in pool if qn in v]
    hits.sort(key=lambda v: (0 if v.startswith(qn) else 1, len(v), v))
    return {"field": field, "q": q, "items": hits[:limit]}


def meta() -> dict[str, Any]:
    """只返回规模数字与口径，不返回任何名称清单。"""
    data = _load()
    return {
        "year": YEAR, "batch": BATCH, "level": LEVEL,
        "units": data["units"], "schools": data["school_count"], "cities": data["city_count"],
        "prev_years": list(PREV_YEARS),
        "page_max": PAGE_MAX, "export_max": EXPORT_MAX, "policy": POLICY,
    }


def export(program_ids: list[str]) -> list[dict[str, Any]]:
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
    data = _load()
    by_id = data["by_program"]
    missing = [i for i in ids if i not in by_id]
    if missing:
        raise ValueError(f"有 {len(missing)} 个志愿不在 2025 一段本科数据中（可能已失效），请从清单删除后重试")
    return [_public(by_id[i]) for i in ids]


CSV_HEAD = ["序号", "2025位次", "2024位次", "2023位次", "最低分", "院校", "专业",
            "计划数", "录取数", "城市", "选考要求"]


def _csv_cell(v: Any) -> str:
    return '"' + str("" if v is None else v).replace('"', '""') + '"'


def to_csv(items: list[dict[str, Any]]) -> str:
    """把已选定志愿渲染成带 BOM 的 CSV 文本（Excel 直接打开不乱码）。"""
    lines = [",".join(CSV_HEAD)]
    for i, r in enumerate(items, 1):
        lines.append(",".join(_csv_cell(v) for v in (
            i, r.get("r25"), r.get("r24"), r.get("r23"), r.get("score"),
            r.get("school"), r.get("major"), r.get("plan"), r.get("admit"),
            r.get("city"), r.get("req"),
        )))
    return "\ufeff" + "\r\n".join(lines) + "\r\n"
