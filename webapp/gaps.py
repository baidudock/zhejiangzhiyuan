"""数据缺口公开页：把「我们缺什么、为什么缺」讲清楚（只读）。

动机：项目里最容易被误解的不是数据，而是**空值**。家长看到某校没有就业指标，
会默认「这学校就业差」或「系统坏了」。实际情况是：要么校方原件被反爬挡住，
要么原件只有图表粒度，要么该指标口径不合格被主动隔离。这三件事必须分开说，
并且一律给出「可替代的核验路径」——而不是编一个数字出来。

三条铁律（违反即事故）：
  1. **不估算**：缺口就是缺口，禁止用校级总体率反推专业值、禁止用相邻年份插值。
  2. **不隐藏**：`[QUARANTINED]` 行要能被家长看到「这里被隔离过」，而不是悄悄消失。
  3. **可回溯**：每条缺口都要带 school_id、原因、以及我们试过什么（尝试过的入口）。

对外入口：
  `summary()`                       -> dict  全库缺口总览（按类型/按学校聚合）
  `by_school(school_id)`            -> dict  单校缺口明细 + 可替代核验路径
  `quarantine_catalog()`            -> dict  隔离原因字典（前端展示用）
"""
from __future__ import annotations

import json
from typing import Any

import service

LIVE = ("coalesce(note,'') NOT LIKE '%[QUARANTINED]%' "
        "AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'")

ROOT = service.ROOT

# 隔离原因字典：note 里的短语 -> (代码, 家长可读说明, 是否有可替代路径)
# 2026-12-12 P0/P1 之后，库内 `[QUARANTINED]` 只剩 huaue 原件阻断一类；
# 其余三类保留在字典里，是为了 note 被误改/历史快照回放时仍能正确归因，
# 且 `_reason_of()` 的匹配顺序决定归因，不能让「口径」这类宽词抢在前面。
REASON_DICT: list[dict[str, str]] = [
    {
        "code": "SOURCE_BLOCKED",
        "match": "huaue.com",
        "label": "校方原件取不到",
        "detail": ("该数据最初来自第三方聚合站，我们已逐校尝试校方就业网、信息公开页与"
                   "招生就业处栏目，均未能取得可公开下载的原件（站点反爬、栏目下线、"
                   "或主机不可达）。按项目规则，没有校方原件就不启用该数字。"),
        "alternative": "校方就业质量报告原件（信息公开栏目）／校方就业网历史栏目",
    },
    {
        "code": "NO_GRANULARITY",
        "match": "原件无粒度",
        "label": "原件只有图表或总体叙述",
        "detail": ("校方报告确实发布了该数据，但只以图表、或只给全校总体一段话，"
                   "没有专业级明细。图表无法稳定读数，总体值不能拆分到专业。"),
        "alternative": "报告原件对应图表页（人工读数须注明页码与图号）",
    },
    {
        "code": "CALIBER_REJECTED",
        "match": "口径修正",
        "label": "口径不合格，已隔离并重解析",
        "detail": ("该行抽取时把「毕业去向分布」的某一列当成了落实率，或把不同层次的"
                   "数据混在一起。按 G-19 口径主动隔离，不是数据不存在。"),
        "alternative": "已按官方报告列序重解析并补入正确行（见 note 中覆盖 id）",
    },
    {
        "code": "DUPLICATE",
        "match": "重复回采",
        "label": "同表重复，已有正式行",
        "detail": "同一数值被重复采集过一次，已由另一条正式行覆盖，不影响可用性。",
        "alternative": "使用覆盖行（note 中 id）",
    },
]

REPUTATION_GAP = {
    "code": "NOT_RANKED",
    "label": "榜单本身未收录",
    "detail": ("软科 / 校友会只收录参加排名的院校（多为公办本科与部分职业本科）。"
               "独立学院、2024 年后新设院校、多数高职专科通常不在榜内。"
               "这不是「学校不好」，是「榜单没排」。"),
    "alternative": "学科评估／国家一流本科专业／校方就业质量报告原件",
}


def quarantine_catalog() -> dict[str, Any]:
    """隔离原因字典（前端图例用）。"""
    return {"reasons": REASON_DICT, "reputation": REPUTATION_GAP}


def _reason_of(note: str) -> str:
    n = note or ""
    for r in REASON_DICT:
        if r["match"] in n:
            return r["code"]
    return "OTHER"


def _blocked_urls() -> dict[str, dict[str, Any]]:
    """从就业报告状态表里取「站点级阻断」的学校，供缺口页展示尝试记录。"""
    path = ROOT / "data" / "employment" / "employment_report_status.json"
    out: dict[str, dict[str, Any]] = {}
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return out
    for r in rows:
        reason = r.get("terminal_reason")
        if reason in ("waf_403", "captcha_gate", "not_public", "dead_link_404"):
            out.setdefault(r.get("school") or "", {
                "terminal_reason": reason,
                "official_url": r.get("official_url"),
                "title": r.get("title"),
                "grad_year": r.get("grad_year"),
            })
    return out


def summary(limit: int = 200) -> dict[str, Any]:
    """全库缺口总览：按类型给行数，按学校给明细。"""
    con = service.connect()
    try:
        # ---- 专业级就业 ----
        major_total = con.execute(
            "SELECT COUNT(*) FROM ref_major_employment").fetchone()[0]
        major_live = con.execute(
            f"SELECT COUNT(*) FROM ref_major_employment WHERE {LIVE}").fetchone()[0]
        major_q = con.execute(
            "SELECT school_id, count(*) n, group_concat(DISTINCT coalesce(note,'')) notes "
            "FROM ref_major_employment WHERE coalesce(note,'') LIKE '%[QUARANTINED]%' "
            "GROUP BY school_id ORDER BY n DESC").fetchall()

        # ---- 校级就业 ----
        school_total = con.execute(
            "SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
        school_live = con.execute(
            f"SELECT COUNT(*) FROM ref_employment_metric WHERE {LIVE}").fetchone()[0]
        school_q = con.execute(
            "SELECT school_id, count(*) n, group_concat(DISTINCT coalesce(note,'')) notes "
            "FROM ref_employment_metric WHERE coalesce(note,'') LIKE '%[QUARANTINED]%' "
            "GROUP BY school_id ORDER BY n DESC").fetchall()

        blocked = _blocked_urls()
        names = {r["school_id"]: r["name"] for r in con.execute(
            "SELECT school_id, name FROM core_school").fetchall()}

        items: list[dict[str, Any]] = []
        reason_rows: dict[str, int] = {}
        for table, rows in (("专业级", major_q), ("校级", school_q)):
            for r in rows:
                code = _reason_of(r["notes"])
                reason_rows[code] = reason_rows.get(code, 0) + r["n"]
                nm = names.get(r["school_id"], r["school_id"])
                items.append({
                    "school_id": r["school_id"],
                    "school_name": nm,
                    "scope": table,
                    "missing_rows": r["n"],
                    "reason_code": code,
                    "reason_label": next((x["label"] for x in REASON_DICT
                                          if x["code"] == code), "其他"),
                    "alternative": next((x["alternative"] for x in REASON_DICT
                                         if x["code"] == code), ""),
                    "attempt": blocked.get(nm),
                })

        # ---- 社会评价缺口 ----
        rep_gap = con.execute(
            """SELECT COUNT(*) FROM core_school s
                WHERE s.in_zj = 1 AND s.level = '本科'
                  AND NOT EXISTS (SELECT 1 FROM ref_school_reputation r
                                   WHERE r.school_id = s.school_id)""").fetchone()[0]
        rep_cov = con.execute(
            """SELECT COUNT(*) FROM core_school s
                WHERE s.in_zj = 1 AND s.level = '本科'
                  AND EXISTS (SELECT 1 FROM ref_school_reputation r
                               WHERE r.school_id = s.school_id)""").fetchone()[0]

        # ---- 院校官网缺口 ----
        site_gap = con.execute(
            """SELECT COUNT(*) FROM core_school
                WHERE in_zj = 1 AND level = '本科'
                  AND (website IS NULL OR trim(website) = '')""").fetchone()[0]

        items.sort(key=lambda x: (-x["missing_rows"], x["school_name"]))
        return {
            "generated_from": "data/gaokao.db（只读）",
            "policy": ("缺口一律显式列出，不插值、不用校级总体率反推专业值、"
                       "不把第三方聚合站数字当校方数据。"),
            "employment": {
                "major_total": major_total,
                "major_live": major_live,
                "major_gap": major_total - major_live,
                "major_retired": con.execute(
                    "SELECT COUNT(*) FROM ref_major_employment "
                    "WHERE coalesce(note,'') LIKE '%[SUPERSEDED]%'").fetchone()[0],
                "school_total": school_total,
                "school_live": school_live,
                "school_gap": school_total - school_live,
                "by_reason": [{"code": c,
                               "label": next((x["label"] for x in REASON_DICT
                                              if x["code"] == c), "其他"),
                               "rows": n}
                              for c, n in sorted(reason_rows.items(),
                                                 key=lambda kv: -kv[1])],
                # 分母必须分开报：`major_total - major_live` 里有 1541 行是
                # 历史版本被新行覆盖（[SUPERSEDED]），那是版本冗余不是缺口。
                "major_gap_note": ("「未存活」= 隔离缺口 + 历史版本覆盖；"
                                   "只有隔离部分才算缺口，历史版本不影响可用性。"),
            },
            "reputation": {"covered": rep_cov, "gap": rep_gap,
                           "note": REPUTATION_GAP["detail"]},
            "website": {"gap": site_gap,
                        "note": "无官网地址的院校无法回源核验章程与招生信息。"},
            "items": items[:limit],
            "total_items": len(items),
            "catalog": quarantine_catalog(),
        }
    finally:
        con.close()


def by_school(school_id: str) -> dict[str, Any]:
    """单校缺口明细：家长在院校详情页点「这所学校的就业数据为什么没有」时用。"""
    con = service.connect()
    try:
        s = con.execute(
            "SELECT school_id, name, level, in_zj, website, admission_url, career_url "
            "FROM core_school WHERE school_id = ?", (school_id,)).fetchone()
        if not s:
            return {"error": "院校不存在"}
        out: dict[str, Any] = {
            "school_id": s["school_id"], "school_name": s["name"],
            "level": s["level"], "in_zj": bool(s["in_zj"]),
            "sites": {"website": s["website"], "admission": s["admission_url"],
                      "career": s["career_url"]},
            "employment": [], "reputation": [], "policy": summary.__doc__,
        }
        # 两张表的行主键不同名：ref_major_employment.id / ref_employment_metric.metric_id
        for scope, table, pk in (("专业级", "ref_major_employment", "id"),
                                 ("校级", "ref_employment_metric", "metric_id")):
            live = con.execute(
                f"SELECT COUNT(*) FROM {table} WHERE school_id = ? AND {LIVE}",
                (school_id,)).fetchone()[0]
            q = con.execute(
                f"SELECT {pk} AS id, coalesce(note,'') note FROM {table} "
                "WHERE school_id = ? AND coalesce(note,'') LIKE '%[QUARANTINED]%'",
                (school_id,)).fetchall()
            if q:
                code = _reason_of(q[0]["note"])
                meta = next((x for x in REASON_DICT if x["code"] == code), None)
                out["employment"].append({
                    "scope": scope, "live_rows": live, "quarantined_rows": len(q),
                    "reason_code": code,
                    "reason_label": meta["label"] if meta else "其他",
                    "detail": meta["detail"] if meta else "",
                    "alternative": meta["alternative"] if meta else "",
                })
            else:
                out["employment"].append({
                    "scope": scope, "live_rows": live, "quarantined_rows": 0,
                    "reason_code": "OK" if live else "NONE",
                    "reason_label": "有数据" if live else "未收录",
                    "detail": "" if live else "我们还没有采集到该校该口径的报告原件。",
                    "alternative": "校方就业质量报告原件",
                })
        rep = con.execute(
            "SELECT provider, year, rank_no, source_url FROM ref_school_reputation "
            "WHERE school_id = ? ORDER BY year DESC", (school_id,)).fetchall()
        if rep:
            out["reputation"] = [dict(r) for r in rep]
        else:
            out["reputation_gap"] = REPUTATION_GAP
        blocked = _blocked_urls()
        out["attempt"] = blocked.get(s["name"])
        return out
    finally:
        con.close()
