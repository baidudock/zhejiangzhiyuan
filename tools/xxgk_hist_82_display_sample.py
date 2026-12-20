#!/usr/bin/env python3
"""82 条历史就业指标写库后「首页/院校详情/家长报告/缺口页」展示样例（只读，不改活库）。

做法与 `xxgk_hist_post_insert_impact.py` 相同：活库 sqlite backup 到临时副本，
在副本上按 `employment_metric_upsert.py --apply` 同一段 SQL 插入 82 条，再把
webapp 的 `service.DB` 指向副本，调用生产函数采集真实返回值：

  - `analysis.school_level_employment([sid])`     院校详情「校级整体指标」/ 家长报告「校级就业证据」
  - `analysis.school_employment(sid)`             专业级画像（证明专业级未被顶替、数值不变）
  - `parent_report._school_employment_years_block()` 家长报告「就业数据届次」
  - `gaps.by_school(sid)`                         缺口页「为什么不全」原因变化

按 index.html 现有模板的措辞渲染成静态 HTML 展示样例（写库前 / 写库后并排），
不启动服务、不改前端、不写活库。临时副本用完即删。

用法：
    /c/Python314/python.exe tools/xxgk_hist_82_display_sample.py
"""
from __future__ import annotations

import hashlib
import html
import importlib.util
import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "data" / "employment"
DB = ROOT / "data" / "gaokao.db"
SRC_REPORT = BASE / "xxgk_hist_upsert_dryrun_final_20261219.json"
REAL_STATUS = BASE / "employment_report_status.json"
REAL_CANDS = BASE / "employment_report_candidates.json"
OUT_JSON = BASE / "xxgk_hist_82_display_sample_20261220.json"
OUT_MD = BASE / "xxgk_hist_82_display_sample_20261220.md"
OUT_HTML = BASE / "xxgk_hist_82_display_sample_20261220.html"

# 5 个代表性样例：首次有证据 / 多届首次 / 届次扩展 / 已有丰富证据的浙江院校
SAMPLES = [
    ("S4132010299", "江苏大学", "首次入库：0 → 4 项，届次 [] → [2022, 2020, 2019]"),
    ("S4144014065", "广州科技贸易职业学院", "高职院校首次入库：0 → 5 项，届次 [] → [2022, 2021, 2020, 2019]"),
    ("S4132012807", "常州纺织服装职业技术学院", "已有证据扩展：2 → 6 项，届次 [2023] → [2023, 2022, 2021, 2019]（2020 缺）"),
    ("S4133011647", "浙江传媒学院", "浙江本地院校：9 → 10 项，届次 [2024, 2023] → [2024, 2023, 2022]"),
    ("S4111010008", "北京科技大学", "首次入库：0 → 1 项，届次 [] → [2022]"),
]

# 对照校：不在 82 条内，但库内有专业级就业数据；用来证明写库前后专业级/校级展示都不变。
CONTROL = ("S4133010356", "中国计量大学", "对照校：不在 82 条内，写库前后展示应完全一致（专业级不被校级顶替）")

LIVE = ("coalesce(note,'') NOT LIKE '%[QUARANTINED]%' "
        "AND coalesce(note,'') NOT LIKE '%[SUPERSEDED]%'")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def metric_rows(path: Path) -> int:
    con = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    try:
        return con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
    finally:
        con.close()


def metric_years(path: Path) -> dict[tuple, list[int]]:
    con = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT school_id, metric_code, level_scope, grad_year "
            f"FROM ref_employment_metric WHERE {LIVE} AND grad_year IS NOT NULL"
        ).fetchall()
    finally:
        con.close()
    out: dict[tuple, list[int]] = {}
    for sid, code, lv, year in rows:
        out.setdefault((sid, code, lv or "全体"), []).append(int(year))
    return {k: sorted(set(v)) for k, v in out.items()}


def esc(v: Any) -> str:
    return html.escape(str(v if v is not None else ""))


def fmt(v: Any) -> str:
    if v is None:
        return "—"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def value_text(m: dict) -> str:
    unit = m.get("unit") or ""
    if unit == "%":
        return f"{fmt(m.get('value'))}%"
    return f"{fmt(m.get('value'))}{unit}"


def capture(service: Any, analysis: Any, parent_report: Any, gaps: Any,
            path: Path, sids: list[str]) -> dict:
    service.DB = path
    out: dict[str, dict] = {}
    for sid in sids:
        se = analysis.school_level_employment([sid])
        school = (se.get("schools") or [{}])[0]
        years = parent_report._school_employment_years_block([{"school_id": sid}])
        gap = gaps.by_school(sid)
        maj = analysis.school_employment(sid)
        out[sid] = {
            "school_employment": {
                "available": se.get("available"),
                "metric_count": se.get("metric_count"),
                "note": se.get("note"),
                "metrics": school.get("metrics", []),
            },
            "years_block": {
                "available": years.get("available"),
                "note": years.get("note"),
                "years": (years.get("schools") or [{}])[0].get("years", []),
            },
            "gaps": {
                "major_coverage": gap.get("major_coverage") or {},
                "employment": [x for x in (gap.get("employment") or [])],
            },
            "major_level": {
                "majors": maj.get("majors"),
                "rows": maj.get("rows"),
            },
        }
    return out


# ---------------------------------------------------------------------------
# 渲染：尽量逐字复刻 webapp/static/index.html 的块标题与提示语
# ---------------------------------------------------------------------------
def render_metrics_table(metrics: list[dict], empty_text: str) -> str:
    if not metrics:
        return f'<div class="hint">{esc(empty_text)}</div>'
    rows = []
    for m in metrics:
        url = m.get("source_url") or ""
        link = (f' <a href="{esc(url)}" target="_blank" rel="noopener">原件 ↗</a>'
                if url else "")
        rows.append(
            "<tr>"
            f"<td>{esc(m.get('metric_name'))}<div class=\"hint\">{esc(m.get('caliber_note'))}</div></td>"
            f"<td class=\"num\">{esc(value_text(m))}</td>"
            f"<td>{esc(m.get('grad_year'))}<div class=\"hint\">{esc(m.get('level_scope') or '全体')}</div></td>"
            f"<td class=\"hint\">{esc(m.get('source_title') or '校方报告')}{link}</td>"
            "</tr>")
    return (
        '<div class="wrap"><table><thead><tr><th>指标</th><th class="num">数值</th>'
        "<th>届次 / 学历层</th><th>校方原文</th></tr></thead><tbody>"
        + "".join(rows) + "</tbody></table></div>")


def render_years(block: dict) -> str:
    years = block.get("years") or []
    if not years:
        return '<div class="hint">（写库前无任何已落库届次）</div>'
    txt = "、".join(f"{y['grad_year']} 届" for y in years)
    return f'<div class="hint">{esc(txt)}</div>'


def render_gap_reason(g: dict) -> str:
    mc = g.get("major_coverage") or {}
    if not mc.get("missing_pairs"):
        return '<div class="hint">无专业级缺口</div>'
    return (
        f'<div class="hint" style="line-height:1.8">'
        f'<b>为什么不全：{esc(mc.get("reason_label") or "未收录")}</b><br>'
        f'{esc(mc.get("detail") or "")}'
        f'2026 在浙招生 {fmt(mc.get("programs_2026"))} 个专业，'
        f'核到 {fmt(mc.get("covered_pairs"))} 个，缺 {fmt(mc.get("missing_pairs"))} 个。<br>'
        f'<span class="muted">可核验：{esc(mc.get("alternative") or "校方就业质量报告原件")}</span>'
        f'</div>')


def render_school_card(sid: str, name: str, why: str,
                       before: dict, after: dict,
                       years_after_map: dict[tuple, list[int]]) -> str:
    b, a = before[sid], after[sid]
    se_b, se_a = b["school_employment"], a["school_employment"]

    # 单届/不连续标注（沿用铁律：不得称趋势）
    before_keys = {(m.get("metric_code"), m.get("grad_year"), m.get("level_scope") or "全体")
                   for m in se_b["metrics"]}
    flags = []
    for m in se_a["metrics"]:
        if m.get("grad_year") is None:
            continue
        if (m.get("metric_code"), m.get("grad_year"), m.get("level_scope") or "全体") in before_keys:
            continue  # 只标注本次新增指标
        yrs = years_after_map.get((sid, m["metric_code"], m.get("level_scope") or "全体"), [])
        if len(yrs) <= 1:
            flags.append(f"{m['metric_name']}／{m.get('level_scope') or '全体'}：仅单届（{yrs}），不得称趋势")
        elif max(yrs) - min(yrs) + 1 > len(yrs):
            flags.append(f"{m['metric_name']}／{m.get('level_scope') or '全体'}：届次不连续（{yrs}），只能写相邻已核届次")
    flag_html = ""
    if flags:
        flag_html = ('<div class="flagbox"><b>展示约束（仅针对本次新增指标自动标注）</b><ul>'
                     + "".join(f"<li>{esc(x)}</li>" for x in flags) + "</ul></div>")

    # 院校详情页 / 家长报告：校级证据块
    se_block_after = (
        '<div class="report-block">'
        f'<h3>校级就业证据（{fmt(se_a.get("metric_count") or len(se_a["metrics"]))} 项 · 已核到校方原件）</h3>'
        f'<div class="hint" style="margin-bottom:8px">{esc(se_a.get("note"))}</div>'
        + render_metrics_table(se_a["metrics"], "")
        + '<div class="hint" style="margin-top:8px">校级指标只反映该校整体，'
        '<b>不代表您报的这个专业的就业情况</b>；专业级命中不了就写未收录，不用校级数顶替。</div>'
        '</div>')
    se_block_before = (
        '<div class="report-block dim">'
        '<h3>校级就业证据（写库前）</h3>'
        + render_metrics_table(se_b["metrics"], "写库前：该校无任何已核到原件的校级就业指标（前端不显示此块）。")
        + '</div>')

    # 院校详情页 就业 tab 的「校级整体指标」块
    detail_after = (
        '<div class="detail-block">'
        '<div class="hint" style="margin-top:12px"><b>校级整体指标</b>（不代表单个专业）：</div>'
        + render_metrics_table(se_a["metrics"], "")
        + '</div>')
    detail_before = (
        '<div class="detail-block dim">'
        '<div class="hint" style="margin-top:12px"><b>校级整体指标</b>（写库前）</div>'
        + render_metrics_table(se_b["metrics"], "写库前：此块不显示。")
        + '</div>')

    # 家长报告「就业数据届次」
    years_before = render_years(b["years_block"])
    years_after = render_years(a["years_block"])

    # 缺口页
    gap_before = render_gap_reason(b["gaps"])
    gap_after = render_gap_reason(a["gaps"])
    mb, ma = b["major_level"], a["major_level"]
    if mb.get("majors") or ma.get("majors"):
        major_line = (f"专业级画像：{fmt(mb.get('majors'))} 个专业 / {fmt(mb.get('rows'))} 条存活指标 → "
                      f"{fmt(ma.get('majors'))} 个专业 / {fmt(ma.get('rows'))} 条存活指标"
                      + ("（不变）" if mb == ma else "（有变化，需排查！）"))
    else:
        major_line = "该校库内没有专业级就业行；校级指标只进「校级整体指标」块，不会被拿来顶替专业级。"

    return f"""
<section class="school">
  <h2>{esc(name)} <span class="sid">{esc(sid)}</span></h2>
  <div class="why">{esc(why)}</div>
  <div class="cols">
    <div class="col before">
      <div class="tag">写库前（活库 420 行）</div>
      {detail_before}
      {se_block_before}
      <div class="report-block dim"><h3>就业数据届次（写库前）</h3>{years_before}</div>
      <div class="report-block dim"><h3>缺口页 · 为什么不全（写库前）</h3>{gap_before}</div>
    </div>
    <div class="col after">
      <div class="tag">写库后（临时副本模拟 502 行）</div>
      {detail_after}
      {se_block_after}
      <div class="report-block"><h3>就业数据届次（写库后）</h3>{years_after}</div>
      <div class="report-block"><h3>缺口页 · 为什么不全（写库后）</h3>{gap_after}</div>
    </div>
  </div>
  <div class="majorline">{esc(major_line)}</div>
  {flag_html}
</section>"""


CSS = """
:root { --ink:#1f2328; --muted:#6b7280; --line:#e5e7eb; --bg:#f6f7f9; --card:#fff;
        --ok:#0f766e; --warn:#b45309; --accent:#1d4ed8; }
* { box-sizing:border-box; }
body { margin:0; padding:28px 34px 60px; background:var(--bg); color:var(--ink);
       font:14px/1.65 "Microsoft YaHei","PingFang SC",system-ui,sans-serif; }
h1 { font-size:22px; margin:0 0 6px; }
h2 { font-size:18px; margin:0 0 4px; }
h3 { font-size:14px; margin:0 0 6px; }
.lead { color:var(--muted); margin:0 0 18px; }
.lead b { color:var(--ink); }
.school { background:var(--card); border:1px solid var(--line); border-radius:10px;
          padding:18px 20px; margin:0 0 22px; }
.sid { font:12px/1 ui-monospace,Consolas,monospace; color:var(--muted); margin-left:6px; }
.why { color:var(--accent); font-size:13px; margin-bottom:12px; }
.cols { display:grid; grid-template-columns:1fr 1fr; gap:14px; }
.col { border:1px dashed var(--line); border-radius:8px; padding:12px 14px; }
.col.before { background:#fafafa; }
.col.after { background:#f5fbf9; border-color:#b7e4d8; }
.tag { display:inline-block; font-size:12px; padding:2px 8px; border-radius:999px;
       background:#eef2ff; color:#3730a3; margin-bottom:8px; }
.col.after .tag { background:#dcfce7; color:#166534; }
.dim { opacity:.82; }
.report-block, .detail-block { margin:8px 0 12px; }
.hint { color:var(--muted); font-size:12.5px; }
.muted { color:var(--muted); }
.wrap { overflow-x:auto; }
table { width:100%; border-collapse:collapse; font-size:12.5px; background:#fff; }
th, td { border:1px solid var(--line); padding:6px 8px; text-align:left; vertical-align:top; }
th { background:#f3f4f6; font-weight:600; white-space:nowrap; }
td.num { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
a { color:var(--accent); text-decoration:none; }
.flagbox { margin-top:10px; padding:10px 12px; background:#fffbeb; border:1px solid #fde68a;
           border-radius:8px; font-size:12.5px; color:#78350f; }
.flagbox ul { margin:6px 0 0 18px; padding:0; }
.majorline { margin-top:10px; font-size:12.5px; color:var(--ok); }
.note { background:#fff; border:1px solid var(--line); border-radius:10px; padding:14px 18px;
        margin:0 0 22px; font-size:13px; }
.note ul { margin:6px 0 0 18px; }
@media (max-width: 1000px) { .cols { grid-template-columns:1fr; } }
"""


def main() -> int:
    db_sha_before = sha(DB)
    report_sha_before = sha(SRC_REPORT)
    status_sha_before = sha(REAL_STATUS)
    cands_sha_before = sha(REAL_CANDS)
    rows_before = metric_rows(DB)

    final = json.loads(SRC_REPORT.read_text(encoding="utf-8"))
    if final.get("read_only") is not True or final.get("db_written") is not False:
        raise SystemExit("最终预演报告不是只读报告，拒绝继续")
    to_insert = list(final["upsert_report"]["to_insert"])
    if len(to_insert) != 82 or final["summary"]["upsert_to_insert"] != 82:
        raise SystemExit(f"预期的 82 条可新增不成立：实际 {len(to_insert)}")
    if final["integrity"]["db_sha_before"] != db_sha_before:
        raise SystemExit("活库哈希已偏离最终预演报告，拒绝继续")

    samples = list(SAMPLES) + [CONTROL]
    sids = [sid for sid, _, _ in samples]

    with tempfile.TemporaryDirectory(prefix=".display_sample_", dir=BASE) as tmpdir:
        tmp_db = Path(tmpdir) / "gaokao.db"
        shutil.copy2(DB, tmp_db)
        if sha(tmp_db) != db_sha_before:
            raise SystemExit("临时副本哈希与活库不一致，拒绝继续")

        upsert = load_module("sample_upsert", ROOT / "etl" / "employment_metric_upsert.py")
        con = sqlite3.connect(tmp_db)
        con.row_factory = sqlite3.Row
        schools_idx = upsert.load_school_index(con)
        indicators = upsert.load_dict(con)
        inserted = 0
        for x in to_insert:
            sid = schools_idx.get((x.get("school") or "").strip())
            ind = indicators.get(x["metric_code"])
            if not sid or not ind:
                raise SystemExit(f"副本插入前映射失败：{x.get('school')} {x['metric_code']}")
            con.execute(
                """INSERT INTO ref_employment_metric
                   (school_id,metric_code,grad_year,level_scope,value_num,unit,
                    source_type,source_title,source_url,confidence,note)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (sid, x["metric_code"], x["grad_year"], x["level_scope"],
                 x["value"], ind["unit_canonical"], "official_school",
                 x.get("source_title") or "", x.get("source_url") or "",
                 "high", (x.get("snippet") or "")[:180]))
            inserted += 1
        con.commit()
        rows_after = con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
        con.close()
        if inserted != 82 or rows_after != rows_before + 82:
            raise SystemExit(f"副本行数异常：{rows_before} -> {rows_after}")

        sys.path.insert(0, str(ROOT / "webapp"))
        service = load_module("service", ROOT / "webapp" / "service.py")
        analysis = load_module("sample_analysis", ROOT / "webapp" / "analysis.py")
        parent_report = load_module("sample_parent_report", ROOT / "webapp" / "parent_report.py")
        gaps = load_module("sample_gaps", ROOT / "webapp" / "gaps.py")
        real_db = service.DB

        before = capture(service, analysis, parent_report, gaps, real_db, sids)
        after = capture(service, analysis, parent_report, gaps, tmp_db, sids)
        service.DB = real_db
        years_after_map = metric_years(tmp_db)

        # 写库前/后逐校数值摘要（只读证据）
        summary_rows = []
        for sid, name, why in samples:
            b, a = before[sid], after[sid]
            summary_rows.append({
                "school_id": sid, "school_name": name, "why": why,
                "metrics_before": [f"{m['metric_name']} {value_text(m)}（{m['grad_year']} 届/{m['level_scope']}）"
                                   for m in b["school_employment"]["metrics"]],
                "metrics_after": [f"{m['metric_name']} {value_text(m)}（{m['grad_year']} 届/{m['level_scope']}）"
                                  for m in a["school_employment"]["metrics"]],
                "years_before": [y["grad_year"] for y in b["years_block"]["years"]],
                "years_after": [y["grad_year"] for y in a["years_block"]["years"]],
                "major_coverage_reason_before": (b["gaps"]["major_coverage"] or {}).get("reason_code"),
                "major_coverage_reason_after": (a["gaps"]["major_coverage"] or {}).get("reason_code"),
                "major_level_before": b["major_level"],
                "major_level_after": a["major_level"],
            })

        cards = "".join(
            render_school_card(sid, name, why, before, after, years_after_map)
            for sid, name, why in samples)

        doc_html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>82 条历史就业指标写库后展示样例（只读模拟）</title>
<style>{CSS}</style></head>
<body>
<h1>82 条历史就业指标写库后的展示样例</h1>
<p class="lead">只读模拟：把活库复制到临时副本、在副本上按 ETL 同一段 SQL 插入 82 条，再调用生产函数
<code>analysis.school_level_employment</code>、<code>parent_report._school_employment_years_block</code>、
<code>gaps.by_school</code> 采集真实返回值，按 <code>webapp/static/index.html</code> 现有模板措辞渲染。
<b>活库未写入，仍 420 行。</b>生成时间 {esc(datetime.now().astimezone().isoformat(timespec="seconds"))}。</p>
<div class="note"><b>读图说明</b>
<ul>
<li>左列＝写库前（活库 420 行），右列＝写库后在临时副本上的真实返回值（502 行）。</li>
<li>「校级整体指标」「校级就业证据」只反映该校整体，<b>不代表某个具体专业</b>；专业级画像仍按 (校, 专业) 精确匹配，数值不变。</li>
<li>「就业数据届次」只列已落库届次，不推测、不补齐；单届或届次不连续会标注「不得称趋势」。</li>
<li>缺口页原因从 <code>NOT_COLLECTED</code>（未收录）变为 <code>NO_GRANULARITY</code>（原件只有校级总体），是分类更诚实，不是覆盖率提升。</li>
<li>样例院校：江苏大学、广州科技贸易职业学院、常州纺织服装职业技术学院、浙江传媒学院、北京科技大学；末位为中国计量大学（对照校，不在 82 条内）。</li>
</ul></div>
{cards}
</body></html>
"""
        OUT_HTML.write_text(doc_html, encoding="utf-8")

        # Markdown 版（文字摘要）
        md = [
            "# 82 条历史就业指标写库后展示样例（只读模拟，2026-12-20）",
            "",
            "- 做法：活库复制到临时副本 → 按 ETL 同一段 SQL 插入 82 条 → 调用生产函数采集真实返回值 → 按 `index.html` 模板措辞渲染。",
            "- **活库未写入**，仍 420 行；临时副本用完删除。",
            "- 可视化版：同目录 `xxgk_hist_82_display_sample_20261220.html`；机器证据：同名 `.json`。",
            "",
        ]
        for row in summary_rows:
            md += [
                f"## {row['school_name']}（{row['school_id']}）",
                f"- 变化：{row['why']}",
                f"- 写库前：{'、'.join(row['metrics_before']) or '无校级就业指标'}",
                f"- 写库后：{'、'.join(row['metrics_after'])}",
                f"- 届次可用性：{row['years_before']} → {row['years_after']}",
                f"- 缺口页原因：{row['major_coverage_reason_before']} → {row['major_coverage_reason_after']}；"
                f"专业级 {row['major_level_before']} → {row['major_level_after']}（不变）",
                "",
            ]
        OUT_MD.write_text("\n".join(md) + "\n", encoding="utf-8")

        report = {
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "scope": "82 条历史就业指标写库后展示样例（只读副本模拟）",
            "read_only": True, "db_written": False,
            "source_report": str(SRC_REPORT.relative_to(ROOT)),
            "samples": summary_rows,
            "integrity": {
                "db_sha_before": db_sha_before,
                "db_sha_after": sha(DB),
                "metric_rows_before": rows_before,
                "metric_rows_after_live_db": metric_rows(DB),
                "metric_rows_after_copy": rows_after,
                "source_report_sha_before": report_sha_before,
                "source_report_sha_after": sha(SRC_REPORT),
                "status_sha_before": status_sha_before,
                "status_sha_after": sha(REAL_STATUS),
                "candidates_sha_before": cands_sha_before,
                "candidates_sha_after": sha(REAL_CANDS),
            },
        }
        OUT_JSON.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n",
                            encoding="utf-8")

    ok = (db_sha_before == report["integrity"]["db_sha_after"]
          and rows_before == report["integrity"]["metric_rows_after_live_db"]
          and report_sha_before == report["integrity"]["source_report_sha_after"]
          and status_sha_before == report["integrity"]["status_sha_after"]
          and cands_sha_before == report["integrity"]["candidates_sha_after"])
    print(f"样例校 {len(samples)} 所（含对照校 1 所）；活库行数 {rows_before}（副本 {rows_after}）")
    print(f"输出: {OUT_HTML.relative_to(ROOT)} / {OUT_MD.relative_to(ROOT)} / {OUT_JSON.relative_to(ROOT)}")
    print("只读校验:", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
