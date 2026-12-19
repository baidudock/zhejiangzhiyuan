"""浙江高考志愿系统 · Web API。

对外提供三组能力：
  /api/plan/*     —— 生成与读取 80 志愿方案（核心）
  /api/reference/* —— 分数位次换算、招生单元详情、搜索
  /api/meta/*     —— 选项与数据概览

**概率与档位一律取引擎落库的快照**，API 不做任何重算。
前端展示的每一个数字都能在 vol_plan_slot 里找到对应行。

★★ 本模块的路由函数**一律是同步 `def`，不要改成 `async def`**（2026-12-10 修，踩坑 #80）。

这里没有任何真正的异步操作 —— 全是 sqlite3 同步 IO，而 sqlite3 没有
异步驱动。写成 `async def` 并不会让它变快，只会把整段同步 IO 塞进
事件循环，**独占唯一的那个 loop**：一次 `/api/plan/generate` 要跑 4.2 秒，
这 4.2 秒里别的请求（包括 `/api/health`）全部排队。实测并发时
`/api/health` 从 0.032s 劣化到 1.53s（48 倍），家长在页面上点「生成」
的同时另一个标签页就转圈。

FastAPI 对**同步** `def` 路由的处理是丢进 anyio 线程池（默认 40 个工人），
这才是正确姿势：事件循环只负责收发，慢活在线程里跑。
`service.connect()` 每次新开连接、无模块级共享连接，线程安全；
唯一要修的是 `volunteer_pool._combo_index_of_mask()` 的缓存
「先挂空字典再填充」竞态（已改为建好再整体赋值）。
"""
from __future__ import annotations

import json
import sys
import urllib.parse
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
# 顺序有意义：后 insert 的排在前面。webapp 必须压过 tools，
# 否则将来 tools/ 下出现同名模块（如 service.py）会静默顶掉真正的 service。
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "webapp"))

import service  # noqa: E402
import analysis  # noqa: E402
import parent_qa  # noqa: E402
import parent_report as parent_report_mod  # noqa: E402
import catalog  # noqa: E402
import gaps  # noqa: E402
import line_units  # noqa: E402
import info_center as info_center_mod  # noqa: E402
import info_ai as info_ai_mod  # noqa: E402
import info_channels as info_channels_mod  # noqa: E402
# ★ 必须用别名：本模块的路由函数就叫 plan_export，同名会把模块顶掉，
#   运行期表现为 AttributeError: 'function' object has no attribute 'fetch'。
#   旧代码把它 import 在函数体内（局部作用域）才侥幸没撞上。
import plan_export as exporter  # noqa: E402
from volunteer_pool import Profile  # noqa: E402

app = FastAPI(
    title="浙江高考志愿系统",
    description="80 志愿方案生成与查询（数据源：历年投档录取 + 章程风控 + 位次预测）",
    version="1.0.0",
)

STATIC = ROOT / "webapp" / "static"
if STATIC.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")


def _attachment(plan_id: str, ext: str) -> dict[str, str]:
    """构造 Content-Disposition 头。

    这里踩过一个坑：HTTP 头只能是 latin-1，而 plan_id 里带中文
    （web-2026-一段-34105-物理化学生物），直接塞进头里 starlette 会抛
    UnicodeEncodeError → 导出接口 500。

    正确做法是 RFC 5987：
      - filename 放一个纯 ASCII 的安全名（给老客户端兜底）
      - filename* 用 UTF-8 百分号编码（现代浏览器优先用这个）

    ★ 但这里曾经把**两件事做成了同一件**（2026-12-10 修）：
      旧代码 `quote(f"{safe}.{ext}")` 编码的是 safe —— 也就是那个
      已经把中文替换成 `_` 的兜底名。于是 filename* 里编码出来的是
      `web-2026-__-23000-______.csv`，RFC 5987 等于没生效，
      浏览器保存下来是一串下划线，家长认不出是哪个方案。
      filename 用 safe、filename* 必须用**原始 plan_id**，两者不能共用变量。
    """
    safe = "".join(ch if ch.isascii() and (ch.isalnum() or ch in "-_.") else "_"
                   for ch in plan_id) or "plan"
    quoted = urllib.parse.quote(f"{plan_id}.{ext}", safe="")
    return {
        "Content-Disposition": (
            f'attachment; filename="{safe}.{ext}"; '
            f"filename*=UTF-8''{quoted}"
        )
    }


# --------------------------------------------------------------------------
# 请求 / 响应模型
# --------------------------------------------------------------------------
class PlanRequest(BaseModel):
    """生成方案的请求。

    分数与位次二选一：给 score 就按一分一段表换算位次；
    两个都给时以 rank 为准（位次是引擎真正吃的口径）。
    """
    year: int = Field(2026, ge=2021, le=2030, description="目标年度")
    segment: str = Field("一段", description="一段 / 二段")
    score: int | None = Field(None, ge=0, le=750, description="高考总分")
    rank: int | None = Field(None, ge=1, le=500000, description="全省位次（优先于分数）")
    subjects: list[str] = Field(default_factory=list, description="选考三门")
    physical: dict[str, Any] = Field(default_factory=dict, description="体检条件键值")
    prefer_majors: list[str] = Field(default_factory=list)
    avoid_majors: list[str] = Field(default_factory=list)
    prefer_schools: list[str] = Field(default_factory=list)
    avoid_schools: list[str] = Field(default_factory=list)
    levels: list[str] = Field(default_factory=lambda: ["本科"])
    plan_id: str | None = Field(None, description="自定义方案 ID（缺省自动生成）")


class PhysicalOption(BaseModel):
    key: str
    label: str
    value: float | None = None


class InfoAskRequest(BaseModel):
    question: str = Field(..., min_length=2, max_length=200, description="家长/考生提问")
    limit: int = Field(5, ge=1, le=20, description="最多返回多少条结构化证据")


# --------------------------------------------------------------------------
# 页面
# --------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    page = STATIC / "index.html"
    if not page.exists():
        return HTMLResponse("<h1>前端文件缺失：webapp/static/index.html</h1>", status_code=500)
    # 家长端是零构建单文件 SPA，页面本身就是全部代码。
    # 不加 no-store 的话，浏览器会把旧版 index.html 缓存住，
    # 家长看到的界面和后端实际口径可能对不上 —— 这类「看着正常但内容是旧的」
    # 是最难排查的一类故障，必须从响应头层面掐掉。
    return HTMLResponse(
        page.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/info", response_class=HTMLResponse)
def info_center_page() -> HTMLResponse:
    """P3 信息中心原型：五主题 × A/B/C 三层，独立于家长一页纸。"""
    page = STATIC / "info_center.html"
    if not page.exists():
        return HTMLResponse("<h1>信息中心原型未生成：webapp/static/info_center.html</h1>",
                            status_code=500)
    return HTMLResponse(
        page.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/api/info/topics")
def info_center_topics() -> dict[str, Any]:
    """五个主题在 A/B/C 三层的条目数。"""
    return info_center_mod.topics_summary()


@app.get("/api/info/entries")
def info_center_entries(topic: str, tier: str,
                        limit: int = Query(12, ge=1, le=50),
                        offset: int = Query(0, ge=0)) -> dict[str, Any]:
    """按主题/层次取只读条目；B 层来自独立参考层索引。"""
    try:
        return info_center_mod.entries(topic, tier, limit=limit, offset=offset)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/info/ask")
def info_ask(req: InfoAskRequest) -> dict[str, Any]:
    """P4：确定性工具取数 + 后置校验；默认不调用外部模型。"""
    return info_ai_mod.answer_question(req.question, limit=req.limit)


@app.get("/channels", response_class=HTMLResponse)
def info_channels_page() -> HTMLResponse:
    """分渠道信息聚类看板：官方渠道 / 其他渠道 / 未知缺口。"""
    page = STATIC / "info_channels.html"
    if not page.exists():
        return HTMLResponse("<h1>渠道看板未生成：webapp/static/info_channels.html</h1>",
                            status_code=500)
    return HTMLResponse(
        page.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/api/info/channels")
def info_channels_summary() -> dict[str, Any]:
    """各渠道的条目数与层次分布。"""
    return info_channels_mod.summary()


@app.get("/api/info/channels/entries")
def info_channels_entries(channel: str = "all", topic: str = "all",
                          tier: str | None = None,
                          limit: int = Query(12, ge=1, le=200),
                          offset: int = Query(0, ge=0),
                          kw: str | None = Query(None, max_length=80),
                          channels: str | None = Query(None, max_length=300)) -> dict[str, Any]:
    """按渠道/主题/层次/关键词取只读条目。"""
    try:
        return info_channels_mod.entries(channel=channel, topic=topic, tier=tier,
                                         limit=limit, offset=offset, kw=kw,
                                         channels=channels)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# --------------------------------------------------------------------------
# 元数据
# --------------------------------------------------------------------------
@app.get("/api/meta/options")
def meta_options() -> dict[str, Any]:
    """前端表单的可选项。"""
    return {
        "years": [2026, 2025, 2024, 2023, 2022, 2021],
        "segments": ["一段", "二段"],
        "subjects": service.SUBJECT_OPTIONS,
        "physical": service.PHYSICAL_OPTIONS,
        "levels": ["本科", "高职（专科）", "本科预科"],
    }


@app.get("/api/meta/stats")
def meta_stats() -> dict[str, Any]:
    """数据资产概览。"""
    return service.data_stats()


# --------------------------------------------------------------------------
# 参考查询
# --------------------------------------------------------------------------
@app.get("/api/reference/score-rank")
def score_rank(year: int = 2026, score: int | None = None,
                     rank: int | None = None) -> dict[str, Any]:
    """分数 ↔ 位次换算（用一分一段表）。"""
    con = service.connect()
    try:
        if score is not None:
            return service.score_to_rank(con, year, score)
        if rank is not None:
            return service.rank_to_score(con, year, rank)
        raise HTTPException(status_code=400, detail="需要 score 或 rank 其中之一")
    finally:
        con.close()


@app.get("/api/reference/program/{program_id}")
def program_detail(program_id: str, batch: str | None = None,
                   year: int | None = None) -> dict[str, Any]:
    """招生单元详情：历年投档线 + 章程风控 + 位次预测 + 就业画像。"""
    detail = service.program_detail(program_id, batch=batch, year=year)
    if detail is None:
        raise HTTPException(status_code=404, detail="招生单元不存在")
    return detail


@app.get("/api/reference/search")
def search(keyword: str, year: int = 2026, batch: str = "一段",
                 limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
    """按院校名 / 专业名搜索招生单元。"""
    rows = service.search_programs(keyword, year=year, batch=batch, limit=limit)
    return {"keyword": keyword, "total": len(rows), "results": rows}


# --------------------------------------------------------------------------
# 数据分析（analysis_toolkit 的 L1+L2；只读，不重算引擎档位）
# --------------------------------------------------------------------------
@app.get("/api/analysis/schools")
def analysis_schools(keyword: str,
                     limit: int = Query(20, ge=1, le=100)) -> dict[str, Any]:
    """按校名检索 school_id，供分析页选择学校。"""
    return analysis.search_schools(keyword, limit)


@app.get("/api/analysis/rank-deviation")
def analysis_rank_deviation(
        year: int = 2025, baseline_year: int = 2024,
        threshold: int = Query(3000, ge=0, le=100000),
        batch: str | None = None,
        limit: int = Query(100, ge=1, le=500)) -> dict[str, Any]:
    """近两年投档位次偏差扫描：`|本年 - 基准年| >= 阈值` 的招生血缘。"""
    try:
        return analysis.rank_deviation_scan(
            year=year, baseline_year=baseline_year, threshold=threshold,
            batch=batch, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/analysis/group")
def analysis_group(
        dim: str = "category", year: int = 2025, baseline_year: int = 2024,
        batch: str = "一段", level: str | None = None,
        min_samples: int = Query(20, ge=1, le=5000),
        limit: int = Query(100, ge=1, le=200)) -> dict[str, Any]:
    """按学科门类 / 专业类聚合位次与计划（同批次配对，给样本量与分母）。"""
    try:
        return analysis.group_analysis(
            dim=dim, year=year, baseline_year=baseline_year, batch=batch,
            level=level, min_samples=min_samples, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/analysis/school/{school_id}/employment")
def analysis_school_employment(school_id: str,
                               grad_year: int | None = None) -> dict[str, Any]:
    """某校各专业的就业画像汇总（只取存活、同指标取最新届最大样本）。

    同响应附 `school_metrics`：校级整体指标，带届次/学历层/原件链接，
    与专业级就业严格分层，不互相顶替。
    """
    result = analysis.school_employment(school_id, grad_year)
    result["school_metrics"] = analysis.school_level_employment([school_id])
    return result


@app.get("/api/analysis/school/{school_id}/major-trend")
def analysis_school_major_trend(school_id: str, major: str) -> dict[str, Any]:
    """某校某专业的逐年投档位次趋势。"""
    return analysis.school_major_trend(school_id, major)


@app.get("/api/analysis/program/{program_id}/trend")
def analysis_program_trend(program_id: str) -> dict[str, Any]:
    """某招生单元的同血缘历年投档位次趋势。"""
    return analysis.rank_trend(program_id)


# --------------------------------------------------------------------------
# 数据缺口公开页（只读，不估算、不隐藏、可回溯）
# --------------------------------------------------------------------------
@app.get("/api/gaps/summary")
def gaps_summary(limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
    """全库缺口总览：按原因聚合 + 按学校明细。"""
    return gaps.summary(limit)


@app.get("/api/gaps/school/{school_id}")
def gaps_school(school_id: str) -> dict[str, Any]:
    """单校缺口明细：为什么这所学校的某项数据是空的。"""
    return gaps.by_school(school_id)


# --------------------------------------------------------------------------
# 压线单元（投档分=批次线、位次未公布）：显式展示，不估算、不进方案
# --------------------------------------------------------------------------
@app.get("/api/line-units/summary")
def line_units_summary(year: int = 2026) -> dict[str, Any]:
    """按批次统计压线单元。"""
    con = service.connect()
    try:
        return line_units.summary(con, year)
    finally:
        con.close()


@app.get("/api/line-units/list")
def line_units_list(
        year: int = 2026, batch: str = "一段",
        school_id: str | None = None, keyword: str | None = None,
        limit: int = Query(200, ge=1, le=1000),
        offset: int = Query(0, ge=0)) -> dict[str, Any]:
    """压线单元清单，可按院校/专业名筛选。"""
    con = service.connect()
    try:
        try:
            return line_units.units(
                con, year=year, batch=batch, school_id=school_id,
                keyword=keyword, limit=limit, offset=offset)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        con.close()


@app.get("/api/line-units/school/{school_id}")
def line_units_school(school_id: str, year: int = 2026) -> dict[str, Any]:
    """单校压线单元：为何有些专业搜不到、也进不了方案。"""
    con = service.connect()
    try:
        return line_units.by_school(con, school_id, year)
    finally:
        con.close()


# --------------------------------------------------------------------------
# 官方专业目录检索（只读，不重算引擎档位）
# --------------------------------------------------------------------------
@app.get("/api/catalog/search")
def catalog_search(keyword: str,
                   limit: int = Query(20, ge=1, le=100)) -> dict[str, Any]:
    """按专业名/代码/门类检索教育部 2026 本科专业目录。"""
    return catalog.search(keyword, limit)


# --------------------------------------------------------------------------
# 家长问答 / 提交前清单（只读，不重算引擎档位）
# --------------------------------------------------------------------------
class QaRequest(BaseModel):
    question: str
    plan_id: str | None = None


@app.post("/api/parent/qa")
def parent_qa_answer(req: QaRequest) -> dict[str, Any]:
    """家长自然语言问题 → 先结论后依据的可核对回答。"""
    return parent_qa.answer(req.question, req.plan_id)


@app.get("/api/parent/checklist/{plan_id}")
def parent_checklist(plan_id: str) -> dict[str, Any]:
    """提交前逐项核对清单，只读方案落库快照。"""
    return parent_qa.final_checklist(plan_id)


@app.get("/api/parent/cards")
def parent_cards(plan_id: str | None = None) -> dict[str, Any]:
    """24 问风险卡片；给 plan_id 时把 check 类问题挂上具体槽位号。

    注意：这是**字面量路由**，必须排在 `/api/parent/report/{plan_id}` 之类
    动态路由之前，否则 "cards" 会被当成 plan_id 吞掉（本项目踩过的坑）。
    """
    return parent_report_mod.risk_cards(plan_id)


@app.get("/api/parent/report/{plan_id}")
def parent_report(plan_id: str) -> dict[str, Any]:
    """家长端一页纸报告：结论 → 风险 → 依据 → 待办。

    只读 `vol_plan_slot` 落库快照，不重算档位/位次/概率。
    口径：统一「相对把握度」，全文不出现「录取概率」表述。
    """
    return parent_report_mod.one_page_report(plan_id)


# --------------------------------------------------------------------------
# 方案
# --------------------------------------------------------------------------
@app.post("/api/plan/generate")
def generate_plan(req: PlanRequest) -> dict[str, Any]:
    """生成 80 志愿方案并落库。

    分数会先按一分一段表换算成位次 —— 引擎吃的是位次口径
    （位次越小越好，跨年可比；分数不可比）。
    """
    if req.segment not in ("一段", "二段"):
        raise HTTPException(status_code=400, detail="段位只能是「一段」或「二段」")

    con = service.connect()
    try:
        rank = req.rank
        notes: list[str] = []
        if rank is None and req.score is not None:
            conv = service.score_to_rank(con, req.year, req.score)
            if conv.get("rank") is None:
                raise HTTPException(status_code=400,
                                    detail=conv.get("message") or "无法换算位次")
            rank = conv["rank"]
            if conv.get("message"):
                notes.append(conv["message"])
        if rank is None:
            raise HTTPException(status_code=400, detail="需要提供分数或位次")

        subjects = [s.strip() for s in req.subjects if s.strip()]
        if len(subjects) != 3:
            raise HTTPException(status_code=400, detail="必须提供 3 门选考科目")

        profile = Profile(
            year=req.year,
            segment=req.segment,
            score=req.score,
            rank_c=rank,
            subjects=tuple(subjects),
            physical=dict(req.physical or {}),
            prefer_majors=tuple(req.prefer_majors or ()),
            avoid_majors=tuple(req.avoid_majors or ()),
            prefer_schools=tuple(req.prefer_schools or ()),
            avoid_schools=tuple(req.avoid_schools or ()),
            levels=tuple(req.levels or ("本科",)),
        )
    finally:
        con.close()

    head = service.build_and_save(profile, plan_id=req.plan_id)
    if not head:
        raise HTTPException(status_code=500, detail="方案生成失败")
    if notes:
        head["notes"] = notes
    return head


@app.get("/api/plan/list")
def plan_list(limit: int = Query(50, ge=1, le=200)) -> dict[str, Any]:
    rows = service.list_plans(limit=limit)
    return {"total": len(rows), "plans": rows}


# ⚠️ 路由顺序：/api/plan/compare 必须声明在 /api/plan/{plan_id} **之前**。
# 否则 "compare" 会被当成 plan_id 吃掉，请求永远打到详情接口，
# 而且不报 404 —— 家长看到的是「方案不存在：compare」，找不到原因。
@app.get("/api/plan/compare")
def plan_compare(a: str, b: str) -> dict[str, Any]:
    """对比两个方案：差异清单 + 归因 + 共用槽位的数值/标注漂移。

    归因是**真跑一遍对方候选池**得出的（见 service.compare_plans 顶部注释），
    不是根据条件差异推断 —— 实测按条件推断会把 98% 的差异解释错。
    """
    return service.compare_plans(a, b)


@app.get("/api/plan/{plan_id}")
def plan_detail(plan_id: str) -> dict[str, Any]:
    """方案详情 = 概要 + 全部槽位。"""
    head = service.plan_overview(plan_id)
    if head is None:
        raise HTTPException(status_code=404, detail="方案不存在")
    slots = service.plan_slots(plan_id)
    return {"plan": head, "slots": slots}


@app.get("/api/plan/{plan_id}/gates")
def plan_gates(plan_id: str) -> dict[str, Any]:
    """方案的闸门台账：每个原因码挡掉了多少招生单元（含样例）。

    回答的是家长最常问的那句「为什么这所学校不在我的方案里」。
    """
    ledger = service.gate_ledger(plan_id)
    if ledger is None:
        raise HTTPException(status_code=404, detail="方案不存在")
    return ledger


@app.get("/api/plan/{plan_id}/export")
def plan_export(plan_id: str, fmt: str = Query("csv", pattern="^(csv|md|json)$")):
    """导出方案。

    CSV / MD 的渲染复用 tools/plan_export.py 的纯文本版本，
    保证「网页看到的」与「下载下来的文件」是同一套格式化逻辑，
    不会出现两套口径。
    """
    con = service.connect()
    try:
        (head, rows), prof = exporter.fetch(con, plan_id)
    finally:
        con.close()

    if fmt == "json":
        payload = {"plan": head, "profile": prof, "slots": rows}
        return Response(
            json.dumps(payload, ensure_ascii=False, indent=2),
            media_type="application/json; charset=utf-8",
            headers=_attachment(plan_id, "json"),
        )

    if fmt == "csv":
        # 带 BOM，Excel 双击不乱码
        body = "﻿" + exporter.to_csv_text(head, rows)
        media = "text/csv; charset=utf-8"
        ext = "csv"
    else:
        body = exporter.to_md_text(head, rows, prof)
        media = "text/markdown; charset=utf-8"
        ext = "md"

    return Response(body, media_type=media, headers=_attachment(plan_id, ext))


@app.get("/api/health")
def health() -> dict[str, Any]:
    """存活检查 + 数据规模自检。"""
    return {"ok": True, "stats": service.data_stats()}
