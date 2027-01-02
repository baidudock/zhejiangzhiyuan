"""家长问答 ↔ 界面功能对账回归测试。只读。

运行：python tools/test_parent_qa_ui_map.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "webapp"))

from fastapi.testclient import TestClient  # noqa: E402

import main as web_main  # noqa: E402
import parent_ui_map as M  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}")


def main() -> int:
    rep = M.coverage_report(include_catalog=True)
    s = rep["summary"]
    ok(s["total"] == 101, f"对账台账覆盖全部 101 条标准问题（{s['total']}）")
    ok(rep["consistency_errors"] == [], f"题号/覆盖度/功能编号一致性自检通过：{rep['consistency_errors']}")
    ok(len(rep["rows"]) == 101, "逐题映射行与题库一一对应")
    ok(len(rep["function_catalog"]) == 19, f"登记 19 项真实界面功能（{len(rep['function_catalog'])}）")
    ok(s["by_coverage"] == {"direct": 29, "partial": 35, "qa_only": 32, "gap": 5},
       f"覆盖分布与声明一致：{s['by_coverage']}")
    q38 = next(r for r in rep["rows"] if r["id"] == "Q38")
    ok(q38["coverage"] == "direct" and "F12" in [f["id"] for f in q38["functions"]]
       and "院校层次" in q38["ui_operation"], "Q38 已落到录取查询院校层次筛选")
    ok(s["ui_operable"] == 64 and s["ui_operable_ratio"] > 0.63,
       f"有界面操作路径 64/101（{round(s['ui_operable_ratio'] * 100, 1)}%）")
    ok(set(s["by_category"]) == {"认识规则", "算账与风险", "选校选专业", "填志愿操作", "生活与去向", "平台使用"},
       "六大分类统计齐全")

    # 路由合法性：所有功能 URL 必须是已注册路由或首页视图锚点
    routes = {r.path for r in web_main.app.routes}
    idx_html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    views = {f"view-{v}" for v in (
        "generate", "history", "compare", "browse", "catalog", "analysis",
        "qa", "uimap", "report", "gaps", "line", "about")}
    for f in rep["function_catalog"]:
        url = f["url"]
        if url.startswith("/#"):
            ok(f"view-{url[2:]}" in views, f"功能 {f['id']} 锚点 {url} 对应真实视图")
        else:
            ok(url in routes, f"功能 {f['id']} 路由 {url} 已注册")

    # 关键题的界面可答性
    by_id = {r["id"]: r for r in rep["rows"]}
    for qid, cov, fid in [
        ("Q16", "direct", "F01"), ("Q17", "direct", "F01"),
        ("Q74", "direct", "F11"), ("Q75", "direct", "F11"), ("Q76", "direct", "F11"),
        ("Q87", "direct", "F04"), ("Q67", "direct", "F07"),
        ("Q92", "direct", "F06"), ("Q99", "direct", "F04"),
        ("Q107", "direct", "F17"), ("Q109", "direct", "F12"), ("Q110", "direct", "F09"),
        ("Q80", "gap", "F09"), ("Q91", "gap", "F07"), ("Q97", "gap", "F07"),
        ("Q103", "gap", "F07"), ("Q105", "gap", "F09"),
    ]:
        r = by_id[qid]
        ok(r["coverage"] == cov and any(f["id"] == fid for f in r["functions"]),
           f"{qid} 映射为 {cov} 且挂 {fid}")

    # 5 类 none 题必须如实标 gap，不伪装成界面可答
    ok({qid for qid, r in by_id.items() if r["coverage"] == "gap"}
       == {"Q80", "Q91", "Q97", "Q103", "Q105"}, "5 条库内无记录问题全部标 gap")

    # 建议补功能只写在建议列，不混入现有 functions
    gap_rows = [r for r in rep["rows"] if r["coverage"] == "gap"]
    ok(all(r["suggested_feature"] for r in gap_rows), "gap 条目均给出「建议补功能」方向")

    client = TestClient(web_main.app)
    res = client.get("/api/parent/qa-coverage")
    ok(res.status_code == 200, "/api/parent/qa-coverage 返回 200")
    d = res.json()
    ok(d["total_matched"] == 101 and not d["consistency_errors"], "接口返回全量且自检无异常")
    ok(len(d["function_catalog"]) == 19, "接口附完整界面功能清单")

    for params, expect in [
        ({"category": "平台使用"}, 10),
        ({"coverage": "direct"}, 29),
        ({"coverage": "gap"}, 5),
        ({"q": "分段线"}, 4),
        ({"q": "宿舍"}, 2),
    ]:
        r = client.get("/api/parent/qa-coverage", params=params).json()
        ok(r["total_matched"] == expect, f"接口筛选 {params} 命中 {expect} 条（实际 {r['total_matched']}）")

    cl = client.get("/api/meta/control-lines").json()
    ok(cl["total"] >= 17 and 2026 in cl["years"], f"历年分段线接口返回 {cl['total']} 行")
    lines26 = {(r["line_name"]): r["score"] for r in cl["rows"] if r["year"] == 2026}
    ok(lines26.get("一段线") == 494 and lines26.get("二段线") == 266 and lines26.get("特控线") == 594,
       f"2026 分段线真实数值 {lines26}")
    ok(all(r.get("article_url", "").startswith("https://www.zjzs.net/art/")
           for r in cl["rows"] if r["year"] >= 2021),
       "每行附浙江省教育考试院对应年份原文页")
    r21 = [r for r in cl["rows"] if r["year"] == 2021 and r["line_name"] == "二段线"]
    ok(len(r21) == 1 and "266" in r21[0]["note"] and "280" in r21[0]["note"],
       "2021 二段线差异在界面表内如实标注，未擅改活库")

    # 前端功能确实存在（不是只写在台账里）
    ok("id=\"view-uimap\"" in idx_html and "data-view=\"uimap\"" in idx_html,
       "首页有「问答↔功能」对账视图与入口")
    ok("$('#rank').oninput" in idx_html and "score-rank?year=" in idx_html,
       "首页按位次输入时实时换算对应分数（Q17 界面可答）")
    ok("loadControlLines()" in idx_html and "control-lines-rows" in idx_html,
       "首页数据说明视图展示历年分段线（Q74/Q75/Q76 界面可答）")
    ok("function askFromMap" in idx_html and "qaAsk(q)" in idx_html,
       "对账表「去提问」可直接带入标准问题")

    print(f"parent_qa_ui_map: PASS {PASS} FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
