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
import line_units

LIVE = ("coalesce(note,'') NOT LIKE '%[QUARANTINED]%' "
        "AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'")

ROOT = service.ROOT

# 已按校方原件订正并读回的冲突：审计台账保留历史 verdict，这里只记「已订正」，
# 缺口页据此把它从「待核实」移到「已订正」，避免库内值=候选值却仍标待核实。
RESOLUTIONS = ROOT / "data" / "employment" / "pending_resolutions_20261217.json"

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
        "code": "NON_YE_YEAR",
        "match": "非年终",
        "label": "口径不合格（非年终/非总体），已隔离",
        "detail": ("该数值出自非年终快照（如截至 8 月 31 日 / 12 月 26 日）或非总体口径"
                   "（如单位就业率、初次就业率），按 G-19 口径不得当作校级年度总体"
                   "就业率，已隔离；不是数据不存在。"),
        "alternative": "校方就业质量报告的年终总体就业率（12 月 31 日口径）",
    },
    {
        "code": "DUPLICATE",
        "match": "重复回采",
        "label": "同表重复，已有正式行",
        "detail": "同一数值被重复采集过一次，已由另一条正式行覆盖，不影响可用性。",
        "alternative": "使用覆盖行（note 中 id）",
    },
    {
        "code": "LEVEL_MISMATCH",
        "match": "层次错配",
        "label": "学历层次口径错配，已隔离并另有覆盖行",
        "detail": ("该行数值对应的是全校全体、本科生、研究生或博士生等某一特定学历层次，"
                   "与所标注的指标口径不一致（如把考研与专升本合并算作升学率、"
                   "或把博士生就业率当作全校就业率）。按 G-19 口径主动隔离，"
                   "已有对应层次的正式行覆盖；不是数据不存在。"),
        "alternative": "note 中标注的覆盖行（同层次正式记录）／校方就业质量报告原件",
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

# 专业级「覆盖缺口」的原因字典（与上面的隔离原因**不同**）：
#   上面那张表解释「有行但被隔离」，这张表解释「本该有这一层，却一行都没有」。
#   分母是 2026 年在浙招生计划里的院校 × 专业，不是查到了多少行。
#   ★ 文案必须避免把「没数据」读成「就业差」——这是本项目最容易被误解的地方。
MAJOR_GAP_REASONS: list[dict[str, str]] = [
    {
        "code": "SOURCE_BLOCKED",
        "label": "校方原件取不到",
        "detail": ("该校报告曾在第三方聚合站出现过，我们逐校试过校方就业网、信息公开"
                   "栏目与招生就业处，遇到反爬、验证码或栏目下线；也有学校明示暂不公开。"
                   "按项目规则，没有校方原件就不启用该数字。"),
        "alternative": "校方就业质量报告原件／`docs/架构设计/40-人工过闸清单.md`",
    },
    {
        "code": "NO_GRANULARITY",
        "label": "原件只有校级总体，没有专业明细",
        "detail": ("该校的校级就业指标能核到，但报告里没有按专业拆开的落实率/薪酬表。"
                   "全校总体数不能顶替某个专业的数——两个专业的去向可以完全不同。"),
        "alternative": "校方报告原件对应表格页（人工读数须注明页码与表号）",
    },
    {
        "code": "NOT_COLLECTED",
        "label": "尚未取得该校报告原件",
        "detail": ("我们还没有拿到这一所学校可公开下载的就业质量报告，"
                   "因此没有任何专业级数值。这不代表该校就业情况好坏。"),
        "alternative": "校方就业质量报告原件（信息公开栏目）／校方就业网历史栏目",
    },
    {
        "code": "PARTIAL",
        "label": "部分专业有，其余未见明细",
        "detail": ("该校已有部分专业的数值，但报告没有覆盖 2026 年在浙招生的全部专业。"
                   "缺的那些专业留空，不用同校其他专业的数顶替。"),
        "alternative": "校方报告原件对应专业表／逐专业人工核对",
    },
]


# 人工过闸进度：与 terminal_reason 正交。
# terminal_reason 说的是「自动化为什么取不到」，manual_status 说的是「人做到哪一步」。
# 原件落地后不提前清 terminal_reason——站点阻断是事实，只有入库核验完成才算解决。
MANUAL_STATUS: list[dict[str, str]] = [
    {"code": "pending", "label": "待人工过闸",
     "detail": "自动化取不到原件，需要人在浏览器会话里下载后放入 reports/inbox。"},
    {"code": "dropped_in", "label": "原件已落地，待核验",
     "detail": "PDF 已由人工放进 inbox 并留 SHA-256；尚未核对报告、尚未入库。"},
    {"code": "abandoned", "label": "已放弃人工过闸",
     "detail": "人工确认取不到或不应取（如原件未公开），保留阻断结论不再重试。"},
]


# 历史届次批量抽取结案（status='autoclosed'，2026-12-24 结案）：
# 与当前 2026 届缺口、站点级 terminal_reason **严格正交**。它回答的是
# 「这批历史报告我们试过、为什么没有继续自动抽，并且已经结案不再挂起」，
# 不把已结案记录伪装成「当前待处理」，也不把历史届阻断写成当前阻断原因。
# 码表与 tools/status_hist_close.py: CLOSE_REASONS 一一对应（由测试双向核对）。
HISTORY_CLOSE_REASONS: list[dict[str, Any]] = [
    {"code": "captcha_gate", "label": "验证码拦截，未取正文",
     "detail": "下载页面或附件需验证码，按规则不绕过验证码，自动化未取得正文。",
     "alternative": "人工浏览器按页面规则正常完成验证并下载 PDF 放入 inbox"},
    {"code": "network_error", "label": "站点连接失败/超时",
     "detail": "校方站点多次连接失败或超时，自动化未取得正文。",
     "alternative": "人工浏览器换网络时段打开校方原页下载 PDF 放入 inbox"},
    {"code": "attachment_error", "label": "附件下载失败",
     "detail": "详情页存在但附件下载失败，自动化未取得正文。",
     "alternative": "人工浏览器下载附件 PDF 放入 inbox"},
    {"code": "image_pdf", "label": "扫描件 OCR 后仍无可用文本",
     "detail": "原件为扫描件/图片型 PDF，OCR 后仍无可用指标文本。",
     "alternative": "人工阅读原件核对清晰文字版是否另有发布"},
    {"code": "short_body", "label": "页面正文过短，无可用指标",
     "detail": "页面仅含标题/导航等少量文字，正文过短且未取到有效报告附件。",
     "alternative": "人工确认原页是否有未识别的附件链接"},
    {"code": "no_metric", "label": "已取得正文但未解析出符合口径的指标",
     "detail": "正文已取回，但报告未披露可用校级指标或抽取未命中指标句式。",
     "alternative": "人工查阅原件确认是否披露了口径字典内指标"},
    {"code": "gate_rejected", "label": "候选全部被口径闸门拒收",
     "detail": "抽取出了数值，但全部属于非年终快照、未标学历层次、分项/合计混写等口径问题，被闸门拒收。",
     "alternative": "不强行放行；仅在原件存在合规年终口径时人工核对入库"},
    {"code": "need_original", "label": "原标记需回原件核对",
     "detail": "原候选与库内或邻年不一致，结案时标记需回原件核对（部分后续已按裁决入库，见逐条标注）。",
     "alternative": "已裁决入库的看存活指标；其余以校方原件人工复核为准"},
]
HISTORY_CLOSE_MAP = {x["code"]: x for x in HISTORY_CLOSE_REASONS}

# status 中 status in (no_pdf_link, pdf_error, image_pdf) 的受阻行：
# 摘要里的 56 行不等于「56 个待人工补件的学校」，存在同校同届多链接重复、
# 已有 ok 行的旧链接残留、以及无 URL 空壳行。这里离线分桶、界面可筛可查，
# 不改 status 台账、不写库。
BLOCKED_BUCKETS: list[dict[str, str]] = [
    {"code": "HAS_OK_PEER", "label": "同校同届已有采集成功行（旧链接残留）",
     "detail": "同一学校同一届已有另一条 status=ok 的记录，本条只是另一条旧链接下载失败，无需重复人工下载。"},
    {"code": "HAS_LIVE_METRIC", "label": "同校同届库内已有校级指标",
     "detail": "本条对应链接下载失败，但该校该届已有存活校级指标入库（可能只是部分指标），不等于整届无数据。"},
    {"code": "NO_URL_PLACEHOLDER", "label": "无原件 URL 的占位行",
     "detail": "记录里 official_url / pdf_url 均为空（如历史「discovered 条目无 URL」占位），本条自身没有可供下载的入口。"},
    {"code": "MANUAL_BACKLOG", "label": "有入口但自动取不到（需人工判断补件）",
     "detail": "去重后仍无同校同届 ok/存活校级指标、且带官方或来源入口 URL 的记录。验证码/WAF 须人工浏览器按页面规则下载，或确认无公开报告后维持结案。"},
]
BLOCKED_BUCKET_MAP = {x["code"]: x for x in BLOCKED_BUCKETS}

BACKLOG_REVIEW = ROOT / "data" / "research" / "manual_backlog_review_20261225.json"


def quarantine_catalog() -> dict[str, Any]:
    """隔离原因字典（前端图例用）。"""
    return {"reasons": REASON_DICT, "reputation": REPUTATION_GAP,
            "major_gap": MAJOR_GAP_REASONS, "manual_status": MANUAL_STATUS,
            "history_close": HISTORY_CLOSE_REASONS,
            "blocked_bucket": BLOCKED_BUCKETS}


def _blocked_backlog(con) -> dict[str, Any]:
    """离线受阻报告台账：按「校×届是否已有数据 + 是否有 URL」分层（只读）。"""
    try:
        rows = json.loads((ROOT / "data" / "employment" /
                           "employment_report_status.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        rows = []
    names = {r["school_id"]: r["name"] for r in con.execute(
        "SELECT school_id, name FROM core_school").fetchall()}
    sid_by_name = {v: k for k, v in names.items()}
    live_cnt: dict[tuple[str, Any], int] = {}
    for sid, y, n in con.execute(
            f"SELECT school_id, grad_year, COUNT(*) FROM ref_employment_metric "
            f"WHERE {LIVE} AND grad_year IS NOT NULL GROUP BY school_id, grad_year").fetchall():
        if sid in names:
            live_cnt[(names[sid], y)] = n

    raw_blocked: list[tuple[int, dict[str, Any], str]] = []
    sy_status: dict[tuple[Any, Any], list[dict[str, Any]]] = {}
    for i, s in enumerate(rows):
        sy_status.setdefault((s.get("school"), s.get("grad_year")), []).append(s)
        if s.get("status") not in ("no_pdf_link", "pdf_error", "image_pdf"):
            continue
        blob = " ".join(str(s.get(k) or "") for k in
                        ("error", "dedup_note", "status", "note", "source_type"))
        if "captcha" in blob or "验证码" in blob or "412" in blob or "403" in blob:
            cat = "取不到（验证码/WAF）"
        elif any(k in blob for k in ("404", "SSL", "EOF", "502", "Tunnel", "timeout")):
            cat = "取不到（原件不可达）"
        elif s.get("status") == "image_pdf" or "图鉴" in blob or "一图" in blob:
            cat = "解析不出（图片型/需 OCR）"
        elif s.get("status") == "no_pdf_link":
            cat = "取不到（校方无 PDF 链接）"
        else:
            cat = "需回原件核对"
        raw_blocked.append((i, s, cat))

    sy_count: dict[tuple[Any, Any], int] = {}
    for _, s, _ in raw_blocked:
        k = (s.get("school"), s.get("grad_year"))
        sy_count[k] = sy_count.get(k, 0) + 1

    items: list[dict[str, Any]] = []
    for i, s, cat in raw_blocked:
        sch, y = s.get("school"), s.get("grad_year")
        k = (sch, y)
        url = s.get("official_url") or s.get("pdf_url") or ""
        peers = sy_status.get(k, [])
        ok_peer = next((p for p in peers if p.get("status") == "ok"), None)
        lc = live_cnt.get(k, 0)
        if ok_peer is not None:
            bcode = "HAS_OK_PEER"
        elif lc > 0:
            bcode = "HAS_LIVE_METRIC"
        elif not url:
            bcode = "NO_URL_PLACEHOLDER"
        else:
            bcode = "MANUAL_BACKLOG"
        ms = s.get("manual_status")
        manual_priority = bcode == "MANUAL_BACKLOG" and (bool(ms) or (isinstance(y, int) and y >= 2023))
        bmeta = BLOCKED_BUCKET_MAP[bcode]
        extra = ""
        if bcode == "HAS_OK_PEER":
            extra = f"同校同届已有 ok 行（URL：{ok_peer.get('official_url') or '—'}），无需因本条重复下载。"
        elif bcode == "HAS_LIVE_METRIC":
            extra = f"该校该届已有 {lc} 条存活校级指标在库。"
        elif bcode == "NO_URL_PLACEHOLDER":
            extra = str(s.get("error") or "本条未记录 official_url/pdf_url")
        if sy_count[k] > 1:
            extra += f"（同一校届共有 {sy_count[k]} 条受阻记录）"
        items.append({
            "status_index": i,
            "school_id": sid_by_name.get(sch),
            "school_name": sch,
            "grad_year": y,
            "status": s.get("status"),
            "category": cat,
            "bucket": bcode,
            "bucket_label": bmeta["label"],
            "detail": bmeta["detail"],
            "extra_note": extra.strip(),
            "official_url": url,
            "terminal_reason": s.get("terminal_reason"),
            "manual_status": ms,
            "manual_next": s.get("manual_next"),
            "live_school_metric_count": lc,
            "has_ok_peer": ok_peer is not None,
            "same_sy_blocked_rows": sy_count[k],
            "manual_priority": manual_priority,
        })

    bucket_order = [b["code"] for b in BLOCKED_BUCKETS]
    by_bucket = []
    for bc in bucket_order:
        sub = [x for x in items if x["bucket"] == bc]
        by_bucket.append({
            "code": bc, "label": BLOCKED_BUCKET_MAP[bc]["label"],
            "rows": len(sub),
            "unique_school_years": len({(x["school_name"], x["grad_year"]) for x in sub}),
            "schools": len({x["school_name"] for x in sub}),
        })
    by_cat: dict[str, int] = {}
    for x in items:
        by_cat[x["category"]] = by_cat.get(x["category"], 0) + 1

    try:
        review_doc = json.loads(BACKLOG_REVIEW.read_text(encoding="utf-8"))
        inbox_review = review_doc.get("inbox_review") or []
    except (OSError, json.JSONDecodeError):
        inbox_review = []

    uniq_sy = {(x["school_name"], x["grad_year"]) for x in items}
    note = ("本表把 status 台账里 status 为 no_pdf_link / pdf_error / image_pdf 的行按「是否已有成功行、"
            "库内是否已有校级指标、是否有入口 URL」离线分桶。多数重复行和占位行不需要人工重复下载；"
            "真正需人工浏览器补件的是「有入口但自动取不到」且非历史冻结优先的届次。"
            "本表只读展示、不改 status 台账；人工下载 PDF 请命名 <校名>_<届次>.pdf 放入 "
            "data/employment/reports/inbox/ 后走 etl/employment_manual_ingest.py（先 scan/plan 看放行，拍板后再入库）。")
    return {
        "total_rows": len(items),
        "unique_school_years": len(uniq_sy),
        "unique_schools": len({x["school_name"] for x in items}),
        "manual_priority_rows": sum(1 for x in items if x["manual_priority"]),
        "manual_priority_unique_school_years": len({(x["school_name"], x["grad_year"])
                                                    for x in items if x["manual_priority"]}),
        "by_bucket": by_bucket,
        "by_category": [{"category": c, "rows": n}
                        for c, n in sorted(by_cat.items(), key=lambda kv: -kv[1])],
        "items": items,
        "inbox_review": inbox_review,
        "note": note,
    }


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
                # 人工进度只在 status 里真有字段时才报；不凭阻断原因猜。
                "manual_status": r.get("manual_status"),
                "manual_next": r.get("manual_next"),
            })
    return out


# ---- 就业指标冲突「待核实」层 ----
# 审计结论「需回原件」：库内值与候选值不一致，且双方都不能直接采信（库内可能已隔离
# 或疑似伪值/层级错配，候选可能来自第三方转载或分项）。这类条目既不是可用数据，
# 也不是确定错误——必须如实标「待核实」，不采用任何一方作为结论。
CONFLICT_AUDIT = ROOT / "data" / "employment" / "conflict_audit_20261216.json"
PENDING_LABELS = {
    "graduation_rate": "毕业去向落实率",
    "employment_rate": "就业率",
    "further_study_rate": "境内升学率",
    "overseas_study_rate": "出国出境率",
    "avg_monthly_salary": "平均月收入",
    "region_zhejiang_share": "省内就业占比",
}


def _resolved_map() -> dict[int, dict[str, Any]]:
    """metric_id -> 已订正记录（历史审计清单不改，另立台账）。"""
    try:
        doc = json.loads(RESOLUTIONS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {int(x["metric_id"]): x for x in doc.get("items", [])
            if str(x.get("metric_id", "")).isdigit()}


def _resolved_verification(school_name: str | None = None) -> dict[str, Any]:
    """已订正冲突：给出库内新值与原文依据，不再算「待核实」。"""
    try:
        doc = json.loads(RESOLUTIONS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"total": 0, "items": [],
                "note": "当前没有已订正的历史冲突"}
    items = [dict(x) for x in doc.get("items", [])
             if not school_name or x.get("school") == school_name]
    return {
        "total": len(items),
        "items": items,
        "note": ("以下冲突已回到校方就业质量报告原件重判并按订正流程改库、读回验收；"
                 "订正只改数值与 note，不改来源。它们已不属于「待核实」，"
                 "原文依据与快照见台账。"),
    }


def _pending_verification(con, school_name: str | None = None) -> list[dict[str, Any]]:
    """读取审计清单里「需回原件」的冲突，按 (校, 届, 指标, 层次) 合并。

    已订正并读回的 metric_id 从 `_resolved_map()` 读入，整条冲突不再列为
    待核实；审计清单仍保留历史 verdict，供 BB87 与回溯使用。
    """
    try:
        doc = json.loads(CONFLICT_AUDIT.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    resolved = _resolved_map()
    sid_map = {r["name"]: r["school_id"] for r in con.execute(
        "SELECT school_id, name FROM core_school").fetchall()}
    grouped: dict[tuple, dict[str, Any]] = {}
    for r in doc.get("rows", []):
        if r.get("verdict") != "需回原件":
            continue
        _mids = [int(d.get("metric_id")) for d in (r.get("db_detail") or [])
                 if str(d.get("metric_id", "")).isdigit()]
        if _mids and all(m in resolved for m in _mids):
            continue
        school = r.get("school") or ""
        if school_name and school != school_name:
            continue
        key = (school, int(r.get("grad_year") or 0),
               r.get("metric_code") or "", r.get("level_scope") or "")
        it = grouped.setdefault(key, {
            "school_id": sid_map.get(school),
            "school_name": school,
            "grad_year": r.get("grad_year"),
            "metric_code": r.get("metric_code"),
            "metric_label": PENDING_LABELS.get(r.get("metric_code") or "",
                                               r.get("metric_code") or ""),
            "level_scope": r.get("level_scope") or "",
            "status": "pending_verification",
            "status_label": "待核实（库内值与候选不一致，均未采信）",
            "db_values": [],
            "candidate_values": [],
            "db_rows": [],
            "reason": r.get("reason") or "",
            "verify_path": "校方就业质量报告原件（信息公开栏目）",
        })
        cv = r.get("candidate_value")
        if cv is not None and float(cv) not in it["candidate_values"]:
            it["candidate_values"].append(float(cv))
        for d in (r.get("db_detail") or []):
            mid = d.get("metric_id")
            if not mid:
                continue
            row = con.execute(
                "SELECT value_num, coalesce(note,'') note, source_url "
                "FROM ref_employment_metric WHERE metric_id=?", (mid,)).fetchone()
            if not row:
                continue
            quarantined = "[QUARANTINED]" in row["note"]
            if not any(x["metric_id"] == mid for x in it["db_rows"]):
                it["db_rows"].append({
                    "metric_id": mid,
                    "value": row["value_num"],
                    "quarantined": quarantined,
                    "source_url": row["source_url"],
                })
            if float(row["value_num"]) not in it["db_values"]:
                it["db_values"].append(float(row["value_num"]))
    items = sorted(grouped.values(),
                   key=lambda x: (-int(x["grad_year"] or 0), x["school_name"]))
    for it in items:
        it["candidate_values"].sort()
    return items


# 同一所学校可能**部分届次已入库、部分届次取不到**（如滁州学院 2024 有
# 校方原件、2025 官网明示暂不公开）。只报一个 terminal_reason 会让家长
# 误以为该校完全没有就业数据，所以额外给一层「届次可用性」。
GRAD_YEAR_BANDS = ("2026", "2025", "2024", "2023")


def _history_closure(con, school_name: str | None = None) -> dict[str, Any]:
    """读取 status='autoclosed' 的历史结案记录（只读，不回填当前缺口归因）。

    - `covered_by_live`：该 (校, 届) 后续已有存活校级指标（例如 G-19 裁决回原件入库），
      避免把已补上的年份仍说成「无数据」。
    - 不写 `blocked`/`terminal_reason`，也不进 `_blocked_urls()`，因此不会把
      2019–2022 的结案理由误当成 2026 在浙招生的「原件取不到」原因。
    """
    try:
        rows = json.loads((ROOT / "data" / "employment" /
                           "employment_report_status.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        rows = []
    names = {r["school_id"]: r["name"] for r in con.execute(
        "SELECT school_id, name FROM core_school").fetchall()}
    sid_by_name = {v: k for k, v in names.items()}
    live_sy = set()
    for sid, y in con.execute(
            f"SELECT DISTINCT school_id, grad_year FROM ref_employment_metric "
            f"WHERE {LIVE} AND grad_year IS NOT NULL").fetchall():
        nm = names.get(sid)
        if nm:
            live_sy.add((nm, y))

    ac = [r for r in rows if r.get("status") == "autoclosed"
          and (not school_name or r.get("school") == school_name)]
    items: list[dict[str, Any]] = []
    by_reason: dict[str, dict[str, Any]] = {}
    scope_counts: dict[str, int] = {}
    for r in sorted(ac, key=lambda x: (-int(x.get("grad_year") or 0),
                                       str(x.get("school") or ""))):
        code = str(r.get("close_reason") or "")
        meta = HISTORY_CLOSE_MAP.get(code)
        y = r.get("grad_year")
        sch = str(r.get("school") or "")
        covered = (sch, y) in live_sy
        scope = str(r.get("close_scope") or "")
        scope_counts[scope] = scope_counts.get(scope, 0) + 1
        agg = by_reason.setdefault(code, {
            "code": code, "label": meta["label"] if meta else (code or "未标原因"),
            "rows": 0, "covered_by_live_rows": 0, "schools_set": set()})
        agg["rows"] += 1
        agg["schools_set"].add(sch)
        if covered:
            agg["covered_by_live_rows"] += 1
        items.append({
            "school_id": sid_by_name.get(sch),
            "school_name": sch,
            "grad_year": y,
            "title": r.get("title") or "",
            "close_reason": code,
            "close_reason_label": meta["label"] if meta else (code or "未标原因"),
            "close_note": r.get("close_note") or (meta["detail"] if meta else ""),
            "alternative": meta["alternative"] if meta else "校方就业质量报告原件",
            "close_scope": scope,
            "closed_at": r.get("closed_at") or "",
            "official_url": r.get("official_url") or r.get("pdf_url") or "",
            "covered_by_live": covered,
        })
    by_reason_list = []
    for v in sorted(by_reason.values(), key=lambda x: -x["rows"]):
        schools_n = len(v.pop("schools_set"))
        by_reason_list.append({**v, "schools": schools_n})

    note = ("2019–2022 历史届次批量抽取已于 2026-12-24 结案冻结（另有 2 条其它年份同批结案）："
            "以下报告曾进入队列，但因验证码/网络阻断、正文过短、未解析出指标或全部被口径闸门拒收"
            "等原因结案，不再挂在「待处理」里。结案记录不作为 2026 届缺口原因，"
            "不代表学校当前没有就业数据；人工浏览器合法下载原件放入 "
            "data/employment/reports/inbox/<校名>_<届次>.pdf 的通道仍保留。")
    return {
        "total_rows": len(items),
        "total_schools": len({x["school_name"] for x in items}),
        "close_scope_counts": scope_counts,
        "by_reason": by_reason_list,
        "items": items,
        "note": note,
    }


def _year_availability(con, school_id: str) -> list[dict[str, Any]]:
    """该校各届就业数据的可用性：能核到几届、哪几届被阻断、哪几届历史抽取已结案。"""
    try:
        rows = json.loads((ROOT / "data" / "employment" /
                           "employment_report_status.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        rows = []
    name = con.execute("SELECT name FROM core_school WHERE school_id=?",
                       (school_id,)).fetchone()
    if not name:
        return []
    sname = name[0]
    blocked_years = {r.get("grad_year"): r for r in rows
                     if r.get("school") == sname and r.get("terminal_reason")}
    ac_by_year: dict[Any, list[dict[str, Any]]] = {}
    for r in rows:
        if (r.get("school") == sname and r.get("status") == "autoclosed"
                and r.get("grad_year") is not None):
            ac_by_year.setdefault(r.get("grad_year"), []).append(r)
    live_years = {r[0] for r in con.execute(
        "SELECT DISTINCT grad_year FROM ref_employment_metric WHERE school_id=? "
        "AND grad_year IS NOT NULL", (school_id,)).fetchall()}
    live_years |= {r[0] for r in con.execute(
        "SELECT DISTINCT grad_year FROM ref_major_employment WHERE school_id=? "
        "AND grad_year IS NOT NULL "
        "AND coalesce(note,'') NOT LIKE '%[QUARANTINED]%' "
        "AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'", (school_id,)).fetchall()}
    out: list[dict[str, Any]] = []
    years = sorted({*live_years, *blocked_years.keys(), *ac_by_year.keys()}, reverse=True)
    for y in years:
        if y is None:
            continue
        b = blocked_years.get(y)
        acs = ac_by_year.get(y, [])
        reasons = sorted({str(a.get("close_reason") or "") for a in acs} - {""})
        labels = [HISTORY_CLOSE_MAP[c]["label"] for c in reasons if c in HISTORY_CLOSE_MAP]
        out.append({
            "grad_year": y,
            "available": y in live_years,
            # blocked / terminal_reason 仍然只认站点级当前阻断，autoclosed 不混入。
            "blocked": bool(b),
            "terminal_reason": (b or {}).get("terminal_reason"),
            "manual_status": (b or {}).get("manual_status"),
            "manual_next": (b or {}).get("manual_next"),
            "autoclosed": bool(acs),
            "autoclosed_count": len(acs),
            "close_reasons": reasons,
            "close_reason_labels": labels,
        })
    return out


def _major_coverage(con, blocked: dict[str, dict[str, Any]],
                    names: dict[str, str], limit: int) -> dict[str, Any]:
    """专业级覆盖缺口：分母是 2026 在浙招生计划，不是「查到了多少行」。

    为什么单独一层：
      上面 `summary()` 的 25 条只统计**被隔离的行**。但家长真正会问的是
      「我看到的这个专业为什么没有就业数据」——那一行可能压根没被采过，
      和「采过但口径不合格」完全是两回事。这里按 `core_program` 的
      2026 活跃招生单元列出所有「没有专业级数值」的院校，并按四种原因分开。

    铁律：
      - 不估算：只报「有/没有」，不填任何替代数值；
      - 不误导：原因文案明确写出「不代表就业情况好坏」；
      - 可回溯：每条都带 school_id、招生专业数、我们实际试过的入口。
    """
    # 分母：2026 年在浙招生的「院校 × 专业」组合
    prog_rows = con.execute(
        "SELECT school_id, COUNT(DISTINCT major_id) n FROM core_program "
        "WHERE year=2026 AND is_active=1 AND major_id IS NOT NULL "
        "GROUP BY school_id").fetchall()
    programs = {r["school_id"]: r["n"] for r in prog_rows}
    program_total = con.execute(
        "SELECT COUNT(*) FROM core_program WHERE year=2026 AND is_active=1").fetchone()[0]

    live_m = ("coalesce(m.note,'') NOT LIKE '%[QUARANTINED]%' "
              "AND coalesce(m.note,'') NOT LIKE '%[SUPERSEDED]%'")
    # 命中 = 该校该专业有**存活**的专业级数值（严格按 school_id + major_id）
    covered = {r["school_id"]: r["n"] for r in con.execute(
        f"SELECT m.school_id school_id, COUNT(DISTINCT m.major_id) n "
        f"FROM ref_major_employment m "
        f"JOIN core_program p ON p.school_id=m.school_id AND p.major_id=m.major_id "
        f"WHERE m.major_id IS NOT NULL AND p.year=2026 AND p.is_active=1 "
        f"AND {live_m} GROUP BY m.school_id").fetchall()}
    quarantined = {r[0] for r in con.execute(
        "SELECT DISTINCT school_id FROM ref_major_employment "
        "WHERE coalesce(note,'') LIKE '%[QUARANTINED]%'")}
    school_live = {r[0] for r in con.execute(
        f"SELECT DISTINCT school_id FROM ref_employment_metric WHERE {LIVE}")}
    verify = {r["school_id"]: {
        "website": r["website"], "admission": r["admission_url"],
        "career": r["career_url"],
    } for r in con.execute(
        "SELECT school_id, website, admission_url, career_url FROM core_school").fetchall()}

    meta = {x["code"]: x for x in MAJOR_GAP_REASONS}
    items: list[dict[str, Any]] = []
    by_reason: dict[str, dict[str, int]] = {}
    for sid, n in programs.items():
        cov = covered.get(sid, 0)
        missing = n - cov
        if missing <= 0:
            continue
        nm = names.get(sid, sid)
        att = blocked.get(nm)
        # 判定顺序要紧：已经有值的学校先说「部分覆盖」，不要被更早的阻断记录盖掉。
        # ★ 校级有值 + 某届被阻断 → 归「原件只有校级总体」而不是「原件取不到」：
        #   滁州学院 2024 届原件已入库（校级落实率），2025 届官网明示暂不公开。
        #   说成「原件取不到」会让家长误以为该校连校级数据都没有。
        if cov > 0:
            code = "PARTIAL"
        elif sid in school_live:
            code = "NO_GRANULARITY"
        elif att or sid in quarantined:
            code = "SOURCE_BLOCKED"
        else:
            code = "NOT_COLLECTED"
        m = meta[code]
        by_reason.setdefault(code, {"schools": 0, "pairs": 0})
        by_reason[code]["schools"] += 1
        by_reason[code]["pairs"] += missing
        items.append({
            "school_id": sid, "school_name": nm,
            "programs_2026": n, "covered_pairs": cov, "missing_pairs": missing,
            "reason_code": code, "reason_label": m["label"],
            "detail": m["detail"], "alternative": m["alternative"],
            # 只有 status 里真有终态记录才算「我们试过」，不拿校方官网假装尝试。
            "attempt": att,
            "verify_urls": verify.get(sid, {}),
        })
    items.sort(key=lambda x: (-x["missing_pairs"], x["school_name"]))
    total_pairs = sum(programs.values())
    total_missing = sum(x["missing_pairs"] for x in items)
    # 人工过闸中的学校缺口专业数通常很小，按数量排序会被前 200 名淹没；
    # 但家长最需要看到「待人工」，所以固定占位展示，不挤掉已有行。
    pinned = [x for x in items if (x.get("attempt") or {}).get("manual_status")]
    shown = items[:limit]
    have = {x["school_id"] for x in shown}
    for x in pinned:
        if x["school_id"] not in have:
            shown.append(x)
    return {
        "coverage": {
            "programs_2026": program_total,
            "schools_2026": len(programs),
            "pairs_2026": total_pairs,
            # 「有数据」与「全覆盖」不是一回事：19 所只有部分专业有数值。
            "covered_schools": len([s for s in programs if covered.get(s, 0) > 0]),
            "zero_coverage_schools": len([s for s in programs if not covered.get(s, 0)]),
            "schools_with_missing_pairs": len(items),
            "covered_pairs": sum(covered.values()),
            "gap_pairs": total_missing,
            "note": ("分母是 2026 年在浙招生且已入库的院校 × 专业组合。"
                     "「没有专业级数值」只说明我们没拿到该专业的原件，"
                     "不代表该校或该专业就业情况好坏；这里不填任何替代数值。"),
        },
        "by_reason": [
            {"code": c, "label": meta[c]["label"], **v}
            for c, v in sorted(by_reason.items(), key=lambda kv: -kv[1]["pairs"])
        ],
        "items": shown,
        "pinned_manual": len(pinned),
        "total_items": len(items),
    }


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

        # ---- 压线单元：位次未公布，不是漏数据，更不是可以补一个位次 ----
        # 与「就业缺口」正交，独立一层，避免把两类「不知道」混成一句话。
        line = line_units.summary(con, 2026)
        history_closure = _history_closure(con)

        items.sort(key=lambda x: (-x["missing_rows"], x["school_name"]))
        # 覆盖缺口是独立的一层：上面那张表讲「隔离了多少行」，这里讲
        # 「2026 在浙招生里，有多少院校×专业本该有专业级数值却没有」。
        major_gap = _major_coverage(con, blocked, names, limit)
        pending = _pending_verification(con)
        return {
            "generated_from": "data/gaokao.db（只读）",
            "policy": ("缺口一律显式列出，不插值、不用校级总体率反推专业值、"
                       "不把第三方聚合站数字当校方数据。"),
            "pending_verification": {
                "total": len(pending),
                "items": pending,
                "note": ("以下就业指标库内值与候选值不一致，且双方都不能直接采信"
                         "（可能来自第三方转载、分项或已隔离行）。它们既不是可用数据，"
                         "也不是确定错误：我们标为「待核实」，不采用任何一方作为结论，"
                         "也不进入家长报告与推荐引擎。"),
            },
            "resolved_verification": _resolved_verification(),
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
            "line_units": line,
            "history_closure": history_closure,
            "blocked_backlog": _blocked_backlog(con),
            "major_gap": major_gap,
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
                detail = "" if live else "我们还没有采集到该校该口径的报告原件。"
                if scope == "校级" and not live:
                    hc_n = _history_closure(con, s["name"])["total_rows"]
                    if hc_n:
                        detail += (f"另有 {hc_n} 条历史报告已进入批量抽取结案（不再挂在待处理队列），"
                                   "结案原因见下方「历史报告结案记录」。")
                out["employment"].append({
                    "scope": scope, "live_rows": live, "quarantined_rows": 0,
                    "reason_code": "OK" if live else "NONE",
                    "reason_label": "有数据" if live else "未收录",
                    "detail": detail,
                    "alternative": "校方就业质量报告原件",
                })
        # ---- 专业级覆盖：这所学校 2026 在浙招生的专业里，有几个能核到专业级数值 ----
        n_prog = con.execute(
            "SELECT COUNT(DISTINCT major_id) FROM core_program "
            "WHERE school_id=? AND year=2026 AND is_active=1 AND major_id IS NOT NULL",
            (school_id,)).fetchone()[0]
        live_m = ("coalesce(m.note,'') NOT LIKE '%[QUARANTINED]%' "
                  "AND coalesce(m.note,'') NOT LIKE '%[SUPERSEDED]%'")
        n_cov = con.execute(
            f"SELECT COUNT(DISTINCT m.major_id) FROM ref_major_employment m "
            f"JOIN core_program p ON p.school_id=m.school_id AND p.major_id=m.major_id "
            f"WHERE m.school_id=? AND p.year=2026 AND p.is_active=1 AND {live_m}",
            (school_id,)).fetchone()[0]
        att = _blocked_urls().get(s["name"])
        qn = con.execute(
            "SELECT COUNT(*) FROM ref_major_employment "
            "WHERE school_id=? AND coalesce(note,'') LIKE '%[QUARANTINED]%'",
            (school_id,)).fetchone()[0]
        if n_cov:
            code = "PARTIAL"
        elif any(x["scope"] == "校级" and x["live_rows"] for x in out["employment"]):
            code = "NO_GRANULARITY"
        elif att or qn:
            code = "SOURCE_BLOCKED"
        else:
            code = "NOT_COLLECTED"
        m = next(x for x in MAJOR_GAP_REASONS if x["code"] == code)
        out["major_coverage"] = {
            "programs_2026": n_prog, "covered_pairs": n_cov,
            "missing_pairs": max(0, n_prog - n_cov),
            "reason_code": code, "reason_label": m["label"],
            "detail": m["detail"], "alternative": m["alternative"],
            "attempt": att,
        }
        # 压线单元与就业缺口无关，独立成层：单校页要能回答
        # 「这所学校有些专业为什么搜不到、为什么进不了方案」。
        out["line_units"] = line_units.by_school(con, school_id, 2026)

        # 届次可用性：分清「哪几届有原件」「哪几届取不到」。
        # 滁州学院 2024 有校方原件入库、2025 官网明示暂不公开，
        # 只报一个 terminal_reason 会让家长以为该校没有任何就业数据。
        out["grad_years"] = _year_availability(con, school_id)
        out["history_closure"] = _history_closure(con, s["name"])

        # 待核实冲突：库内值与候选不一致、双方都不能直接采信（审计「需回原件」）。
        out["pending_verification"] = _pending_verification(con, s["name"])
        out["resolved_verification"] = _resolved_verification(s["name"])

        rep = con.execute(
            "SELECT provider, year, rank_no, source_url FROM ref_school_reputation "
            "WHERE school_id = ? ORDER BY year DESC", (school_id,)).fetchall()
        if rep:
            out["reputation"] = [dict(r) for r in rep]
        else:
            out["reputation_gap"] = REPUTATION_GAP
        out["attempt"] = att
        return out
    finally:
        con.close()
