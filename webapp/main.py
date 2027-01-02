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

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse, Response)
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
import parent_telemetry  # noqa: E402
import parent_ui_map  # noqa: E402
import llm_adapter  # noqa: E402
import parent_report as parent_report_mod  # noqa: E402
import catalog  # noqa: E402
import gaps  # noqa: E402
import line_units  # noqa: E402
import info_center as info_center_mod  # noqa: E402
import info_ai as info_ai_mod  # noqa: E402
import info_channels as info_channels_mod  # noqa: E402
import update_tracker as update_tracker_mod  # noqa: E402
import admit_query  # noqa: E402
import volunteer_recommend as recommend_mod  # noqa: E402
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
    use_ai: bool = Field(True, description="已配置模型时是否用 AI 组织表述（仍经后置校验）")


class AdmitExportRequest(BaseModel):
    """导出「我的志愿清单」：只接受已选定志愿的 program_id 白名单（≤80 个）。"""
    year: int | None = Field(None, description="主年份；缺省取最近一年")
    program_ids: list[str] = Field(..., min_length=1, max_length=admit_query.EXPORT_MAX)
    years: list[int] | None = Field(None, max_length=8,
                                    description="CSV 中要导出的位次列（降序）；缺省取主年份及全部往年")


class AdmitFilterParams:
    """查询工作台的筛选参数（rows / group / values 共用，列内 OR、列间 AND）。

    - 文本包含：school / major（完整名精确优先）；城市去「市」后缀；
    - 列筛选多选（精确）：school_in / major_in / city_in / req_in / school_tier_in；
    - 数值区间（闭区间）：rank_lo/rank_hi（默认主年份位次，rank_year 可指定往年列）、
      score_lo/score_hi、plan_lo/plan_hi（plan_min 为旧参数等价 plan_lo）、admit_lo/admit_hi；
    - req 模式 all / wlh / free；tier 冲 / 稳 / 保（按主年份位次与 my_rank 分档）。
    """

    def __init__(
        self,
        school: str | None = None, major: str | None = None,
        city: str | None = None, province: str | None = None, region: str | None = None,
        req: str = "all",
        rank_lo: int | None = Query(None, ge=1),
        rank_hi: int | None = Query(None, ge=1),
        score_lo: int | None = Query(None, ge=0, le=750),
        score_hi: int | None = Query(None, ge=0, le=750),
        plan_min: int | None = Query(None, ge=0, le=1000),
        plan_lo: int | None = Query(None, ge=0, le=1000),
        plan_hi: int | None = Query(None, ge=0, le=1000),
        admit_lo: int | None = Query(None, ge=0, le=1000),
        admit_hi: int | None = Query(None, ge=0, le=1000),
        tier: str | None = None,
        my_rank: int = Query(admit_query.DEFAULT_MY_RANK, ge=1, le=500000),
        year: int | None = Query(None, description="主年份；缺省取最近一年"),
        rank_year: int | None = Query(None, description="位次筛选作用的年份列；缺省为主年份"),
        rank_range: list[str] | None = Query(None, description="位次列区间筛选，可重复：年份:下限:上限"),
        school_in: list[str] | None = Query(None, description="院校多选（精确）"),
        major_in: list[str] | None = Query(None, description="专业多选（精确）"),
        city_in: list[str] | None = Query(None, description="城市多选（精确）"),
        province_in: list[str] | None = Query(None, description="省份多选（精确，支持浙江省/西藏等短名）"),
        region_in: list[str] | None = Query(None, description="大区多选（华东/西南等）"),
        req_in: list[str] | None = Query(None, description="选考要求多选（精确）"),
        school_tier: str | None = Query(None, description="院校层次单选：985 / 211 / 双一流 / 其他"),
        school_tier_in: list[str] | None = Query(None, description="院校层次多选（列内 OR）"),
    ) -> None:
        self.kwargs = dict(
            school=school, major=major, city=city, province=province, region=region, req=req,
            rank_lo=rank_lo, rank_hi=rank_hi, score_lo=score_lo, score_hi=score_hi,
            plan_min=plan_min, plan_lo=plan_lo, plan_hi=plan_hi,
            admit_lo=admit_lo, admit_hi=admit_hi,
            tier=tier, my_rank=my_rank, year=year, rank_year=rank_year,
            rank_range=rank_range,
            school_in=school_in, major_in=major_in, city_in=city_in, province_in=province_in,
            region_in=region_in, req_in=req_in,
            school_tier=school_tier, school_tier_in=school_tier_in,
        )

    def as_dict(self) -> dict[str, Any]:
        return dict(self.kwargs)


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


@app.get("/settings/model", response_class=HTMLResponse)
def model_settings_page() -> HTMLResponse:
    """统一模型接口设置页：选厂商 → 填 API Key → 保存并测试。"""
    page = STATIC / "model_settings.html"
    if not page.exists():
        return HTMLResponse("<h1>模型设置页缺失：webapp/static/model_settings.html</h1>",
                            status_code=500)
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
    """P4：确定性工具取数 + 后置校验；已配置模型时与家长问答同源走 get_adapter()。"""
    model = llm_adapter.get_adapter() if req.use_ai else None
    return info_ai_mod.answer_question(req.question, limit=req.limit, model=model)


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


@app.get("/updates", response_class=HTMLResponse)
def update_tracker_page() -> HTMLResponse:
    """方案 A 更新追踪：新一届报告与年度公告的发现/过闸/待拍板清单。"""
    page = STATIC / "update_tracker.html"
    if not page.exists():
        return HTMLResponse("<h1>更新追踪页未生成：webapp/static/update_tracker.html</h1>",
                            status_code=500)
    return HTMLResponse(
        page.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/api/updates/summary")
def update_tracker_summary() -> dict[str, Any]:
    return update_tracker_mod.summary()


@app.get("/api/updates/entries")
def update_tracker_entries(line: str = "all", state: str = "all",
                           year: int | None = Query(None),
                           q: str | None = Query(None, max_length=120),
                           limit: int = Query(20, ge=1, le=100),
                           offset: int = Query(0, ge=0)) -> dict[str, Any]:
    return update_tracker_mod.entries(line=line, state=state, year=year,
                                      q=q, limit=limit, offset=offset)


@app.post("/api/updates/ask")
def update_tracker_ask(req: InfoAskRequest) -> dict[str, Any]:
    """确定性台账检索 + 解释；与人工筛选并列，标明 AI 能力边界。"""
    return update_tracker_mod.ask(req.question, limit=req.limit)


# --------------------------------------------------------------------------
# 历年录取数据查询（一段本科，服务端筛选；不向前端下发全量数据）
#   主年份默认取最近一年（不写死年份），默认展示主年份 + 前两年位次，
#   更早年份由用户按需勾选；旧地址 /admit2025 302 到 /admit。
# --------------------------------------------------------------------------
@app.get("/admit", response_class=HTMLResponse)
def admit_page() -> HTMLResponse:
    """查询工作台页面：纯壳子，数据走 /api/admit/*，HTML 里不内嵌全量表。"""
    page = STATIC / "admit_history.html"
    if not page.exists():
        return HTMLResponse("<h1>查询页面未生成：webapp/static/admit_history.html</h1>",
                            status_code=500)
    return HTMLResponse(
        page.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/admit2025")
def admit2025_redirect() -> RedirectResponse:
    """旧地址（2025 查询工作台）永久跳转到 /admit，旧书签不 404。"""
    return RedirectResponse("/admit", status_code=302)


@app.get("/api/admit/meta")
def admit_meta(year: int | None = Query(None, description="主年份；缺省取最近一年")):
    """只返回规模数字与口径，不返回任何名称清单。"""
    try:
        return admit_query.meta(year=year)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/admit/suggest")
def admit_suggest(field: str = "school", q: str = "",
                  limit: int = Query(admit_query.SUGGEST_DEFAULT, ge=1,
                                     le=admit_query.SUGGEST_MAX),
                  year: int | None = Query(None, description="主年份；缺省取最近一年")) -> dict[str, Any]:
    """输入联想：空输入不返回列表，最多 20 个候选。"""
    try:
        return admit_query.suggest(field, q, limit=limit, year=year)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/admit/values")
def admit_values(f: AdmitFilterParams = Depends(), field: str = "school",
                 q: str = "",
                 limit: int = Query(admit_query.VALUES_DEFAULT, ge=1,
                                    le=admit_query.VALUES_MAX)) -> dict[str, Any]:
    """列筛选下拉的去重取值（value + 计数，最多 50 个）；filters 为当前其它列的筛选条件。"""
    try:
        return admit_query.values(field, q, limit=limit, **f.as_dict())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/admit/rows")
def admit_rows(f: AdmitFilterParams = Depends(), sort: str | None = None,
               dir: str = "asc",
               limit: int = Query(admit_query.PAGE_DEFAULT, ge=1,
                                  le=admit_query.PAGE_MAX),
               offset: int = Query(0, ge=0)) -> dict[str, Any]:
    """按条件取一页明细（单页 ≤50 条）+ 命中集合统计。"""
    try:
        return admit_query.rows(
            **f.as_dict(), sort=sort, direction=dir, limit=limit, offset=offset)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/admit/group")
def admit_group(f: AdmitFilterParams = Depends(), by: str = "school",
                limit: int = Query(admit_query.GROUP_DEFAULT, ge=1,
                                   le=admit_query.GROUP_MAX),
                offset: int = Query(0, ge=0)) -> dict[str, Any]:
    """按院校 / 专业汇总（只返回聚合值，最多 100 组）。"""
    try:
        return admit_query.group(
            **f.as_dict(), by=by, limit=limit, offset=offset)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/admit/export")
def admit_export(req: AdmitExportRequest) -> Response:
    """只导出「我的志愿清单」里已选定的志愿（≤80 个）；不存在导出全表的接口。"""
    try:
        items = admit_query.export(req.program_ids, year=req.year)
        years = req.years
        if years is not None:
            allowed = sorted(items[0].get("ranks", {}).keys(), reverse=True) if items else []
            bad = [y for y in years if y not in allowed]
            if bad:
                raise ValueError(f"导出列年份不在该主年份的对照范围内：{bad}")
            years = sorted(set(years), reverse=True)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    headers = _attachment("我的志愿清单", "csv")
    headers["Cache-Control"] = "no-store"
    return Response(
        content=admit_query.to_csv(items, years).encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers=headers,
    )


# --------------------------------------------------------------------------
# AI 辅助推荐：需求描述 → 80 志愿推荐表（按 兴趣优先级 / 学校档次 / 专业前景 排序）
# --------------------------------------------------------------------------
class RecommendRequest(BaseModel):
    """自然语言描述（text）与结构化字段二选一或叠加；显式字段优先于解析结果。"""
    text: str | None = Field(None, max_length=500)
    rank: int | None = Field(None, ge=1, le=500000)
    subjects: list[str] | None = Field(None, max_length=7)
    gender: str | None = Field(None, max_length=4)
    interests: list[str] | None = Field(None, max_length=5)
    provinces: list[str] | None = Field(None, max_length=34)
    cities: list[str] | None = Field(None, max_length=40)
    # 档位配额（冲/稳/保）——用户可在界面直接调整，合计建议 80
    quota: dict[str, int] | None = None
    # 配额预设 key（quota 未显式给出时按预设填充）
    quota_preset: str | None = Field(None, max_length=32)
    # 档位判定系数（高级项，不填则用引擎默认）
    max_safe_ratio: float | None = Field(None, ge=1.0, le=20.0)
    chase_floor: float | None = Field(None, ge=1.0, le=100.0)
    # 是否同时返回 S0–S3 补充稳保包（默认返回，供前端即时预览采纳）
    include_supplement: bool = True


def _recommend_conditions(req: RecommendRequest) -> tuple[dict[str, Any], dict[str, Any]]:
    """把 text + 显式字段合并成 recommend() 的条件；缺项给出可读报错。"""
    parsed = recommend_mod.parse_description(req.text or "")
    cond: dict[str, Any] = {
        "rank": req.rank if req.rank is not None else parsed.get("rank"),
        "subjects": list(req.subjects) if req.subjects else list(parsed.get("subjects") or []),
        "gender": req.gender if req.gender is not None else parsed.get("gender"),
        "interests": list(req.interests) if req.interests else list(parsed.get("interests") or []),
        "provinces": list(req.provinces) if req.provinces is not None else list(parsed.get("provinces") or []),
        "cities": list(req.cities) if req.cities is not None else list(parsed.get("cities") or []),
    }
    if not cond["rank"]:
        raise ValueError("没有识别到位次：请填写全省位次（例如 5800）")
    if not cond["subjects"]:
        raise ValueError("没有识别到选考科目：请选择 3 门选考科目")
    if not cond["interests"]:
        raise ValueError("没有识别到兴趣专业：请至少选择一个兴趣方向")
    return cond, parsed


def _recommend_quota(req: RecommendRequest) -> dict[str, int] | None:
    """界面可调的档位配额：支持预设 key 或自定义冲/稳/保，合计必须为 80。"""
    if not req.quota and req.quota_preset:
        presets = {p["key"]: p["quota"] for p in recommend_mod.QUOTA_PRESETS}
        if req.quota_preset not in presets:
            raise ValueError(f"未知配额预设：{req.quota_preset}")
        return {t: int(presets[req.quota_preset][t]) for t in ("冲", "稳", "保")}
    if not req.quota:
        return None
    q = {t: int(req.quota.get(t, 0)) for t in ("冲", "稳", "保")}
    if any(v < 0 for v in q.values()):
        raise ValueError("档位配额不能为负数")
    if sum(q.values()) != 80:
        raise ValueError(f"档位配额合计应为 80（当前 {sum(q.values())}）：冲+稳+保=80")
    return q


@app.get("/recommend", response_class=HTMLResponse)
def recommend_page() -> HTMLResponse:
    """AI 辅助推荐页面：输入一句需求描述 → 生成并排序 80 志愿推荐表。"""
    page = STATIC / "recommend.html"
    if not page.exists():
        return HTMLResponse("<h1>推荐页未生成：webapp/static/recommend.html</h1>",
                            status_code=500)
    return HTMLResponse(
        page.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store, must-revalidate"},
    )


@app.get("/api/recommend/meta")
def recommend_meta() -> dict[str, Any]:
    """页面可选项与排序口径（权重、兴趣族名额、地域预设、全量省市、档位配额）。"""
    con = service.connect()
    try:
        regions_full = recommend_mod.region_index(con)
        plan_gap = recommend_mod.plan_gap_schools(con)
    finally:
        con.close()
    return {
        "interests": [f.label for f in recommend_mod.FAMILIES],
        "family_labels": {f.key: f.label for f in recommend_mod.FAMILIES},
        "subjects": ["物理", "化学", "生物", "思想政治", "历史", "地理", "技术"],
        "regions": [
            {"key": k, "label": recommend_mod.REGION_LABELS[k],
             "provinces": list(v["provinces"]), "cities": list(v["cities"])}
            for k, v in recommend_mod.REGION_PRESETS.items()
        ],
        # 全量省 → 城市（含学校数），供界面「按省/按市直接选」
        "regions_full": regions_full,
        # 2025 有录取但 2026 官方计划未投放的院校，供候选不足时如实点名说明
        "plan_gap": plan_gap,
        "weights": recommend_mod.WEIGHTS,
        "family_quota": recommend_mod.FAMILY_QUOTA,
        "family_weight": recommend_mod.FAMILY_WEIGHT,
        "safe_per_family": recommend_mod.SAFE_PER_FAMILY,
        "tail_safe": recommend_mod.TAIL_SAFE,
        "proxy_band": recommend_mod.PROXY_BAND,
        "default_quota": recommend_mod.DEFAULT_QUOTA,
        "max_per_school": recommend_mod.MAX_PER_SCHOOL,
        "max_safe_ratio": recommend_mod.MAX_SAFE_RATIO,
        "chase_floor": recommend_mod.CHASE_FLOOR,
        "quota_presets": [dict(p, quota=dict(p["quota"])) for p in recommend_mod.QUOTA_PRESETS],
        "supplement_meta": recommend_mod.SUPP_META,
        "admission_thresholds": {
            "non_chong_red": recommend_mod.RED_LINE_NON_CHONG,
            "nonproxy_bao_red": recommend_mod.RED_LINE_NONPROXY_BAO,
            "non_chong_yellow": recommend_mod.YELLOW_LINE_NON_CHONG,
            "nonproxy_bao_yellow": recommend_mod.YELLOW_LINE_NONPROXY_BAO,
        },
        "steady_patch": {"span_trigger": recommend_mod.STEADY_SPAN_TRIGGER,
                         "down_extend": recommend_mod.STEADY_DOWN_EXTEND},
        "example": ("2026年考生，物理化学技术，全省位次5800左右，女生，"
                    "对计算机、大数据、人工智能、互联网金融、临床医学感兴趣（已按兴趣排序），"
                    "不想离家太远，北京西安成都广州可以考虑。"),
    }


@app.post("/api/recommend/parse")
def recommend_parse(req: RecommendRequest) -> dict[str, Any]:
    """只解析描述、不生成方案：返回抽到的条件，供页面回填表单。"""
    return recommend_mod.parse_description(req.text or "")


@app.post("/api/recommend")
def recommend_generate(req: RecommendRequest) -> dict[str, Any]:
    """生成 80 志愿推荐表（档内按综合分排序，整体保持冲→稳→保梯度）。"""
    try:
        cond, parsed = _recommend_conditions(req)
        quota = _recommend_quota(req)
        con = service.connect()
        try:
            out = recommend_mod.recommend(
                con, rank=cond["rank"], subjects=cond["subjects"],
                gender=cond["gender"], interests=cond["interests"],
                provinces=cond["provinces"], cities=cond["cities"],
                quota=quota,
                max_safe_ratio=req.max_safe_ratio,
                chase_floor=req.chase_floor,
                include_supplement=req.include_supplement)
        finally:
            con.close()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    out["parsed"] = parsed
    out["conditions"] = cond
    out["quota_preset"] = req.quota_preset
    return out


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


@app.get("/api/meta/control-lines")
def meta_control_lines(year: int | None = Query(None)) -> dict[str, Any]:
    """浙江普通类历年分段线（一段/二段/特控线），附考试院对应年份原文页。"""
    con = service.connect()
    try:
        sql = ("SELECT year, line_name, score, rank_at, source FROM admit_control_line "
               "WHERE category='普通类'")
        args: list[Any] = []
        if year is not None:
            sql += " AND year=?"
            args.append(year)
        sql += (" ORDER BY year DESC, CASE line_name "
                "WHEN '一段线' THEN 1 WHEN '二段线' THEN 2 ELSE 3 END")
        rows = [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()
    import parent_cite as _cite
    years = sorted({r["year"] for r in rows}, reverse=True)
    urls = {y: (_cite.ref_control_line(y) or {}).get("source_url") for y in years}
    for r in rows:
        r["article_url"] = urls.get(r["year"])
        r["note"] = ("2021 二段线原文 266 分、活库 280 分，差异列人工复核，未擅改活库"
                     if r["year"] == 2021 and r["line_name"] == "二段线" else "")
    return {"total": len(rows), "years": years, "rows": rows}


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
# 统一模型接口（参考 ccswitch）：选厂商 → 填 API Key → 保存即用
# 密钥只写本机 data/local/llm_config.json，接口只返回掩码，绝不回传明文。
# --------------------------------------------------------------------------
class LlmConfigRequest(BaseModel):
    provider: str
    api_key: str = ""
    model: str = ""
    base_url: str = ""
    timeout: float | None = None
    proxy: str | None = None


class LlmTestRequest(BaseModel):
    provider: str | None = None
    api_key: str = ""
    model: str = ""
    base_url: str = ""
    timeout: float | None = None


class LlmModelsRequest(BaseModel):
    provider: str | None = None
    api_key: str = ""
    base_url: str = ""
    timeout: float | None = None
    proxy: str | None = None


@app.get("/api/llm/providers")
def llm_providers() -> dict[str, Any]:
    """主流厂商预设（地址/默认模型/申请密钥入口）+ 当前配置状态（脱敏）。"""
    return {"providers": llm_adapter.provider_list(), "status": llm_adapter.status()}


@app.get("/api/llm/config")
def llm_get_config() -> dict[str, Any]:
    """当前模型配置状态（密钥仅返回掩码）。"""
    return llm_adapter.status()


@app.post("/api/llm/config")
def llm_save_config(req: LlmConfigRequest) -> dict[str, Any]:
    """保存模型配置：只填 API Key 即可，地址与模型自动取厂商预设。"""
    try:
        st = llm_adapter.save_config(req.provider, req.api_key, req.model,
                                     req.base_url, req.timeout, req.proxy)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "status": st}


@app.get("/api/llm/proxy")
def llm_proxy() -> dict[str, Any]:
    """自动识别当前 VPN/代理设置（环境变量 / Windows 系统代理 / 本机常见代理端口）。"""
    return {"detected": llm_adapter.detect_proxy(),
            "effective": llm_adapter.resolve_proxy(),
            "setting": llm_adapter.status().get("proxy", "")}


@app.post("/api/llm/test")
def llm_test(req: LlmTestRequest) -> dict[str, Any]:
    """测试连通性：不改配置、不抛 500，返回 ok/message/latency_ms。"""
    return llm_adapter.test_connection(req.provider, req.api_key, req.model,
                                       req.base_url, req.timeout)


@app.post("/api/llm/models")
def llm_list_models(req: LlmModelsRequest) -> dict[str, Any]:
    """自动获取厂商可用模型列表（GET {base_url}/models），供界面下拉选择。"""
    return llm_adapter.list_models(req.provider, req.api_key, req.base_url,
                                   req.timeout, req.proxy)


@app.delete("/api/llm/config")
def llm_clear_config() -> dict[str, Any]:
    """清除本机保存的模型配置（不影响环境变量）。"""
    return {"ok": True, "status": llm_adapter.clear_config()}


# --------------------------------------------------------------------------
# 家长问答 / 提交前清单（只读，不重算引擎档位）
# --------------------------------------------------------------------------
class QaRequest(BaseModel):
    question: str
    plan_id: str | None = None
    use_ai: bool = True


@app.post("/api/parent/qa")
def parent_qa_answer(req: QaRequest) -> dict[str, Any]:
    """家长自然语言问题 → 先结论后依据的可核对回答。

    AI 只作表述层：统一走 llm_adapter.get_adapter()（界面保存的配置优先，其次
    旧环境变量）；未配置模型时自动降级为确定性模板；两者都只引用库内/权威证据。
    """
    model = llm_adapter.get_adapter() if req.use_ai else None
    try:
        out = parent_qa.answer(req.question, req.plan_id, use_ai=req.use_ai, model=model)
    except Exception as exc:  # noqa: BLE001
        # 兜底：问答链路任何异常都不应让界面只显示报错；返回降级回答 + 建议
        import parent_qa as _pq
        out = {"question": req.question, "answer": _pq.FALLBACK,
               "sources": [_pq.ZJZS], "matched": False, "source_kind": "none",
               "matched_by": "general", "citations": _pq._citations_from_sources([_pq.ZJZS]),
               "suggestions": _pq._suggest(req.question or ""),
               "model_note": f"问答服务异常（{type(exc).__name__}），已降级"}
    # P3-8 频次埋点：只记未收录 / 通用参考，写盘失败绝不影响问答返回
    ev = parent_telemetry.record(out)
    if ev:
        out["tracked"] = True
    return out


@app.get("/api/parent/questions")
def parent_questions() -> dict[str, Any]:
    """已收录标准问题（按分类），供界面下拉选择与关键词引导。"""
    out = parent_qa.questions()
    out["ai"] = llm_adapter.status()
    return out


@app.get("/api/parent/qa-coverage")
def parent_qa_coverage(category: str | None = None,
                       coverage: str | None = None,
                       q: str | None = Query(default=None, max_length=120)) -> dict[str, Any]:
    """101 条家长问题 ↔ 界面功能对账：按分类/覆盖方式/关键词查询可操作的界面入口。"""
    return parent_ui_map.coverage_report(
        category=category or "", coverage=coverage or "", q=q or "",
        include_catalog=True)


@app.get("/api/parent/unmatched-stats")
def parent_unmatched_stats(days: int | None = Query(default=30, ge=1, le=3650),
                           week: str | None = None, limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
    """未收录问题频次统计（按归一化问句聚簇，供界面查询与每周补题库）。"""
    return parent_telemetry.summarize(days=days, week=week, limit=limit)


@app.get("/api/parent/unmatched-ledger")
def parent_unmatched_ledger(week: str | None = None,
                            save: bool = Query(default=False)) -> dict[str, Any]:
    """P3-8 候选台账：问题 → 数据字段 → 来源 → 回答模板（后三列留空待人工核定）。

    `save=1` 时同时落一份周报审计 JSON 到 data/audit/（仅统计与候选台账，不导出完整库）。
    """
    wk = week or parent_telemetry._iso_week(parent_telemetry._local_now().date())
    reviews = parent_telemetry.load_reviews()
    if save:
        rep = parent_telemetry.write_weekly_report(week=wk, reviews=reviews)
        out = rep["candidate_ledger"]
        out["saved"] = str((parent_telemetry.AUDIT_DIR / f"parent_qa_weekly_{wk}.json")
                           .relative_to(ROOT)).replace("\\", "/")
        return out
    summary = parent_telemetry.summarize(week=wk)
    return parent_telemetry.template_candidates(summary, week=wk, reviews=reviews)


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


# --------------------------------------------------------------------------
# 数据正确性与功能逻辑检测门禁（只读展示 verify_all.py 的最近一次报告）
# --------------------------------------------------------------------------
@app.get("/verify", response_class=HTMLResponse)
def verify_page() -> HTMLResponse:
    """检测策略与结果查询页：纯壳子，数据走 /api/verify/report，不内嵌全量。"""
    page = STATIC / "verify.html"
    if not page.exists():
        return HTMLResponse("<h1>检测页面未生成：webapp/static/verify.html</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/api/verify/report")
def verify_report() -> dict[str, Any]:
    """只读返回统一门禁最近一次的结构化报告（不触发检测、不写库）。"""
    report = ROOT / "data" / "audit" / "verify_all_latest.json"
    if not report.exists():
        return {"error": "尚无检测报告，请先在本地运行统一门禁。",
                "hint": "python tools/verify_all.py --tier core",
                "guardrails": {
                    "ci": ".github/workflows/validate.yml 每次 push/PR 跑 --tier ci（不含活库）",
                    "schedule": "本地每日 08:00 定时跑 --tier core（需自备 data/gaokao.db）",
                }}
    try:
        return json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"error": f"报告读取失败：{exc}"}


@app.get("/api/verify/docs-stale")
def verify_docs_stale(cls: str | None = None,
                      keyword: str | None = None) -> dict[str, Any]:
    """只读返回跨文档过期数字巡检台账，支持按类别/关键字筛选（不写库、不触发重扫）。"""
    p = ROOT / "data" / "audit" / "docs_stale_numbers_20261228.json"
    if not p.exists():
        return {"error": "尚无跨文档数字巡检报告。",
                "hint": "参见 data/audit/docs_stale_numbers_20261228.md"}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"error": f"巡检报告读取失败：{exc}"}
    items: list[dict[str, Any]] = []
    for a in data.get("class_a_current_stale", []):
        items.append({
            "cls": "A", "cls_label": "当前态过期", "id": a.get("id", ""),
            "file": a.get("file", ""), "line": str(a.get("line") or a.get("lines") or ""),
            "stale": a.get("stale", ""), "current": a.get("current", ""),
            "priority": a.get("priority", ""),
            "status": a.get("status", "OPEN"), "resolution": a.get("resolution", ""),
            "note": "建议同步到现行口径",
        })
    for b in data.get("class_b_inline_note", []):
        items.append({
            "cls": "B", "cls_label": "段内加注", "id": b.get("id", ""),
            "file": b.get("file", ""), "line": str(b.get("line") or b.get("lines") or ""),
            "stale": b.get("stale", ""), "current": b.get("current", ""),
            "priority": b.get("priority", ""),
            "status": b.get("status", "OPEN"), "resolution": b.get("resolution", ""),
            "note": "正文保留制定时数字，建议加现行指针",
        })
    for c in data.get("class_c_historical_keep", []):
        items.append({
            "cls": "C", "cls_label": "历史快照", "id": "", "file": str(c),
            "line": "", "stale": str(c), "current": "当时事实，判定保留",
            "priority": "", "status": "KEPT", "resolution": "不回改历史流水与阶段验收记录",
            "note": "不回改历史流水与阶段验收记录",
        })
    # 逐条同步守卫的最新只读核对结论（由 tools/test_docs_stale_sync.py 产出，
    # 已接入 verify_all.py --tier core/full 的 L2 对齐守卫；不触发重扫、不写库）
    guard_check: dict[str, Any] = {}
    gp = ROOT / "data" / "audit" / "docs_stale_sync_check.json"
    if gp.is_file():
        try:
            guard_check = json.loads(gp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            guard_check = {}
    guard_by_id = {g.get("id"): g.get("check", "") for g in guard_check.get("items", [])
                   if g.get("id")}
    for it in items:
        it["guard"] = guard_by_id.get(it["id"], "NOT_CHECKED" if it["cls"] != "C" else "KEPT")
    if cls:
        want = cls.upper()[:1]
        items = [x for x in items if x["cls"] == want]
    if keyword:
        kw = keyword.strip().lower()
        items = [x for x in items if kw in " ".join(
            str(x[k]) for k in ("id", "file", "line", "stale", "current", "note")
        ).lower()]
    gc = guard_check.get("counts") or {}
    return {
        "generated_at": data.get("generated_at"),
        "report": "data/audit/docs_stale_numbers_20261228.md",
        "live_baseline": data.get("live_baseline", {}),
        "guard_check": {
            "gate": guard_check.get("gate", "NOT_RUN"),
            "checked_at": guard_check.get("checked_at"),
            "guard": guard_check.get("guard", "tools/test_docs_stale_sync.py"),
            "entries": gc.get("entries", 0),
            "baseline_entries": gc.get("baseline_entries", 0),
            "rules": gc.get("rules", 0), "live_rules": gc.get("live_rules", 0),
            "errors": gc.get("errors", 0),
            "synthetic": f"{gc.get('synthetic_caught', 0)}/{gc.get('synthetic_total', 0)}",
        },
        "baseline_check": {
            "gate": guard_check.get("gate", "NOT_RUN"),
            "baseline": guard_check.get("baseline", ""),
            "items": guard_check.get("baseline_items", []),
        },
        "counts": {k: sum(1 for x in items if x["cls"] == k) for k in ("A", "B", "C")},
        "total": len(items),
        "items": items,
    }


# --------------------------------------------------------------------------
# G-19 未决三项拍板裁决（只读展示结构化口径裁决台账）
# --------------------------------------------------------------------------
@app.get("/g19", response_class=HTMLResponse)
def g19_page() -> HTMLResponse:
    """G-19 口径裁决查询页：纯壳子，数据走 /api/g19/decisions，不内嵌全量。"""
    page = STATIC / "g19.html"
    if not page.exists():
        return HTMLResponse("<h1>裁决页面未生成：webapp/static/g19.html</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store, must-revalidate"})


@app.get("/api/g19/decisions")
def g19_decisions() -> dict[str, Any]:
    """只读返回 G-19 未决三项的结构化口径裁决结论（不写库、不触发重抽）。"""
    p = ROOT / "data" / "employment" / "g19_pending_decisions_20261224.json"
    if not p.exists():
        return {"error": "尚无裁决台账。"}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"error": f"裁决台账读取失败：{exc}"}
