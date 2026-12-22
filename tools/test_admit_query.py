#!/usr/bin/env python3
"""2025 一段本科查询工作台（服务端筛选 + 仅导出已选志愿）回归测试。

覆盖：
  1. 任何接口都不返回全量（单页 ≤50、offset 有上限、聚合 ≤100、联想 ≤20 且空输入不返回）；
  2. 筛选口径：院校精确优先、专业包含、城市去「市」、物化生可报、冲稳保分档、排序；
  3. 导出只接受 program_id 白名单（≤80），非法/缺失即 400，CSV 带 BOM；
  4. 页面不再内嵌全量数据（无 PAYLOAD、体积 < 60KB、走 /api/admit2025/*）；
  5. 路由清单里不存在「导出全表 / 导出筛选结果」类接口。
"""
from __future__ import annotations

import pathlib
import sys

from fastapi import HTTPException
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))
import admit_query as A  # noqa: E402
import main  # noqa: E402

PAGE = ROOT / "webapp" / "static" / "admit2025.html"
PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label}")


def main_test() -> None:
    A.clear_cache()
    meta = A.meta()
    ok(meta["units"] == 15402 and meta["schools"] == 1010,
       "口径固定：2025 一段本科 15,402 条 / 1,010 校")
    ok(meta["page_max"] == 50 and meta["export_max"] == 80, "meta 声明单页 ≤50、导出 ≤80")
    ok(set(meta.keys()) == {"year", "batch", "level", "units", "schools", "cities",
                            "prev_years", "page_max", "export_max", "policy"},
       "meta 只返回规模与口径，不含任何名称清单")

    r = A.rows()
    ok(r["total"] == 15402 and len(r["rows"]) == 30 and len(r["rows"]) < r["total"],
       "默认只返回 30 条，不返回全量")
    ok(A.rows(limit=999)["limit"] == 50 and len(A.rows(limit=999)["rows"]) == 50,
       "limit 超限被压到 50")
    try:
        A.rows(offset=A.OFFSET_MAX + 1)
    except ValueError:
        ok(True, "offset 超过上限被拒绝")
    else:
        ok(False, "offset 超过上限未拒绝")
    try:
        main.admit2025_rows(offset=A.OFFSET_MAX + 1, limit=30, my_rank=3000)
    except HTTPException as exc:
        ok(exc.status_code == 400, "路由对过深翻页返回 400")
    else:
        ok(False, "路由对过深翻页未返回 400")

    ok(A.rows(school="西安交通大学")["total"] == 27, "院校完整名精确匹配：西安交通大学 27 条")
    sub = A.rows(school="西安交通")
    ok(sub["total"] > 27 and any(x["school"] == "西安交通大学城市学院" for x in sub["rows"]),
       "院校部分名按包含匹配，可带出城市学院/工程学院")
    ok(A.rows(major="大数据")["total"] == 308, "专业「大数据」包含匹配 308 条")
    g = A.group(by="major", major="大数据", limit=A.GROUP_MAX)
    ok(g["total_groups"] == 54 and len(g["groups"]) == 54, "按专业汇总 54 组，下钻可定位")
    ok(A.rows(city="杭州")["total"] == A.rows(city="杭州市")["total"] > 0,
       "城市「杭州」与「杭州市」等价（去市后缀）")
    ok(A.rows(req="wlh")["total"] == 15063 and A.rows(req="free")["total"] == 7689,
       "选考：物化生可报 15,063 / 不提不限 7,689（空选考要求不被误排除）")
    ok(A.rows(req="wlh")["total"] < 15402, "物化生可报确实排除受限专业")
    t = {k: A.rows(tier=k, my_rank=3000)["total"] for k in ("冲", "稳", "保")}
    ok(t == {"冲": 124, "稳": 29, "保": 15249} and sum(t.values()) == 15402,
       "冲/稳/保按我的位次分档且三档互斥覆盖全量")
    ok(A.rows(tier="冲", my_rank=5000)["total"] > t["冲"], "我的位次变化会改变分档")
    ok(A.rows(sort="r25", direction="desc")["rows"][0]["r25"] == 276638, "位次降序排序生效")
    ok(A.rows(sort="r24", direction="desc")["rows"][0]["r24"] == 269035, "2024 位次降序（缺失排最后）")
    chg = A.rows(sort="chg", direction="desc", limit=5)["rows"]
    ok(chg[0]["school"] == "天津师范大学" and chg[0]["r25"] == 172393,
       "位次变化最大排序：top 为 2025 与最早往年差最大者")
    ok(all((x["r24"] is not None or x["r23"] is not None) for x in chg),
       "变化排序前几名都至少有两年数据")
    try:
        A.rows(sort="evil;drop")
    except ValueError:
        ok(True, "非法排序字段被拒绝")
    else:
        ok(False, "非法排序字段未拒绝")

    ok(A.suggest("school", "")["items"] == [], "联想：空输入不返回任何列表")
    sg = A.suggest("school", "西安交通")
    ok(0 < len(sg["items"]) <= A.SUGGEST_MAX and sg["items"][0] == "西安交通大学",
       "联想：前缀优先且条数受限")
    ok(len(A.suggest("major", "计算机", limit=999)["items"]) <= A.SUGGEST_MAX, "联想 limit 有上限")
    ok(A.suggest("city", "杭")["items"] == ["杭州"], "城市联想去「市」后缀")

    picked = A.rows(school="西安交通大学", limit=2)["rows"]
    ids = [x["program_id"] for x in picked]
    ex = A.export(ids)
    ok([x["program_id"] for x in ex] == ids, "导出只取白名单且保持顺序")
    csv_text = A.to_csv(ex)
    ok(csv_text.startswith("\ufeff") and csv_text.count("\r\n") == 3,
       "CSV 带 BOM，2 条志愿 = 表头 + 2 行")
    ok("西安交通大学" in csv_text and "2025位次" in csv_text, "CSV 含表头与院校名")
    for bad, label in (([], "空清单"), (["bogus"], "不存在的 program_id"),
                       ([f"p{i}" for i in range(81)], "超过 80 个")):
        try:
            A.export(bad)
        except ValueError:
            ok(True, f"导出拒绝：{label}")
        else:
            ok(False, f"导出未拒绝：{label}")

    client = TestClient(main.app)
    r1 = client.get("/api/admit2025/rows", params={"school": "西安交通大学", "limit": 5})
    ok(r1.status_code == 200 and r1.json()["total"] == 27 and len(r1.json()["rows"]) == 5,
       "GET /api/admit2025/rows 正常")
    r2 = client.get("/api/admit2025/group", params={"by": "school", "school": "西安交通大学"})
    ok(r2.status_code == 200 and r2.json()["groups"][0]["n"] == 27, "GET /api/admit2025/group 正常")
    r3 = client.get("/api/admit2025/suggest", params={"field": "school", "q": "西安交通"})
    ok(r3.status_code == 200 and r3.json()["items"], "GET /api/admit2025/suggest 正常")
    r4 = client.post("/api/admit2025/export", json={"program_ids": ids})
    ok(r4.status_code == 200 and "attachment" in r4.headers.get("content-disposition", "")
       and r4.text.startswith("\ufeff"), "POST /api/admit2025/export 返回附件 CSV")
    r5 = client.post("/api/admit2025/export", json={"program_ids": ["bogus"]})
    ok(r5.status_code == 400, "导出接口对非法 program_id 返回 400")
    r6 = client.get("/admit2025")
    ok(r6.status_code == 200 and "查询工作台" in r6.text, "GET /admit2025 页面可访问")

    routes = [getattr(rt, "path", "") for rt in main.app.routes]
    admit_routes = sorted(p for p in routes if p.startswith("/api/admit2025"))
    ok(admit_routes == ["/api/admit2025/export", "/api/admit2025/group",
                        "/api/admit2025/meta", "/api/admit2025/rows",
                        "/api/admit2025/suggest"],
       "查询接口只有 meta/suggest/rows/group/export 五个，无导出全表接口")
    ok("GET" not in [m for rt in main.app.routes
                     if getattr(rt, "path", "") == "/api/admit2025/export"
                     for m in getattr(rt, "methods", set())],
       "export 仅 POST，不能靠 GET 链接批量下载")

    html = PAGE.read_text(encoding="utf-8")
    ok(len(html.encode("utf-8")) < 60000, "页面体积 < 60KB（不再内嵌全量表）")
    ok("PAYLOAD" not in html and "15402" not in html, "页面不含内嵌数据")
    for token in ("const API='/api/admit2025'", "API+'/rows?", "API+'/group?",
                  "API+'/suggest?", "API+'/export'", "导出我的志愿清单", "我的志愿清单",
                  "不提供整表或筛选结果导出"):
        ok(token in html, f"页面包含 {token}")
    ok("导出 CSV" not in html.replace("导出 CSV 文本", ""), "页面不再有「导出 CSV」整表按钮")
    ok('id="btnChg"' in html and "位次变化最大" in html, "页面保留「位次变化最大」排序按钮")
    for token in ('id="vAi"', 'id="aiView"', "AI 辅助回答", "/api/parent/qa", "/api/info/ask"):
        ok(token in html, f"页面包含 AI 辅助选项：{token}")


if __name__ == "__main__":
    main_test()
    print(f"\nPASS {PASS} / FAIL {FAIL}")
    raise SystemExit(0 if FAIL == 0 else 1)
