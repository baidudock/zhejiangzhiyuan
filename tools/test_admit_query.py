#!/usr/bin/env python3
"""历年录取数据查询（一段本科，服务端筛选 + 仅导出已选志愿）回归测试。

覆盖：
  1. 年份口径：默认主年份 = 库里最近一年（不写死），可切到其他年份；默认对照前两年，
     更早年份随 rows 一并返回但由前端决定是否展示列；
  2. 任何接口都不返回全量（单页 ≤50、offset 有上限、聚合 ≤100、联想 ≤20 且空输入不返回）；
  3. 筛选口径：院校精确优先、专业包含、城市去「市」、物化生可报、冲稳保分档、排序；
  4. 导出只接受 program_id 白名单（≤80），按年份取数，非法/缺失/跨年即 400，CSV 带 BOM；
  5. 页面不再内嵌全量数据（无 PAYLOAD、体积 < 60KB、走 /api/admit/*），旧地址 /admit2025 302；
  6. 路由清单里不存在「导出全表 / 导出筛选结果」类接口。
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

PAGE = ROOT / "webapp" / "static" / "admit_history.html"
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
    ok(meta["default_year"] == max(meta["years"]) == 2026 and meta["years"] == [2026, 2025, 2024, 2023, 2022, 2021],
       "主年份默认取最近一年 2026，可用年份 2021–2026 降序")
    ok(meta["year"] == 2026 and meta["units"] == 16382 and meta["schools"] == 1027,
       "默认口径：2026 一段本科 16,382 条 / 1,027 校")
    ok(meta["prev_years"] == [2025, 2024] and meta["prev_available"] == [2025, 2024, 2023, 2022, 2021],
       "默认对照前两年 2025/2024，更早年份可继续勾选")
    ok(set(meta["by_year"]) == {str(y) for y in meta["years"]}
       and all(set(v) == {"units", "schools", "cities"} for v in meta["by_year"].values()),
       "meta.by_year 只有每年规模计数，不含任何名称清单")
    ok(meta["page_max"] == 50 and meta["export_max"] == 80, "meta 声明单页 ≤50、导出 ≤80")
    ok(set(meta.keys()) == {"year", "default_year", "years", "prev_years", "prev_available",
                            "by_year", "batch", "level", "units", "schools", "cities",
                            "page_max", "export_max", "policy"},
       "meta 只返回规模与口径，不含任何名称清单")

    m25 = A.meta(2025)
    ok(m25["year"] == 2025 and m25["units"] == 15402 and m25["schools"] == 1010
       and m25["prev_years"] == [2024, 2023] and m25["default_year"] == 2026,
       "meta(year=2025) 可查指定年份规模，默认年份仍是最近一年")
    try:
        A.meta(2019)
    except ValueError:
        ok(True, "不支持的年份被拒绝")
    else:
        ok(False, "不支持的年份未拒绝")

    r = A.rows()
    ok(r["year"] == 2026 and r["years"] == [2026, 2025, 2024, 2023, 2022, 2021],
       "rows 返回主年份 2026 与全部对照年份")
    ok(r["total"] == 16382 and len(r["rows"]) == 30 and len(r["rows"]) < r["total"],
       "默认只返回 30 条，不返回全量")
    ok(set(r["rows"][0]["ranks"]) == set(r["years"]), "每行位次覆盖主年份及全部往年")
    ok(A.rows(limit=999)["limit"] == 50 and len(A.rows(limit=999)["rows"]) == 50,
       "limit 超限被压到 50")
    ok(A.rows(year=2025)["total"] == 15402 and A.rows(year=2025)["years"] == [2025, 2024, 2023, 2022, 2021],
       "切到 2025 年：15,402 条，只对照更早年份")
    try:
        A.rows(offset=A.OFFSET_MAX + 1)
    except ValueError:
        ok(True, "offset 超过上限被拒绝")
    else:
        ok(False, "offset 超过上限未拒绝")
    try:
        main.admit_rows(offset=A.OFFSET_MAX + 1, limit=30, my_rank=3000)
    except HTTPException as exc:
        ok(exc.status_code == 400, "路由对过深翻页返回 400")
    else:
        ok(False, "路由对过深翻页未返回 400")

    ok(A.rows(school="西安交通大学")["total"] == 34, "2026 院校完整名精确匹配：西安交通大学 34 条")
    sub = A.rows(school="西安交通", limit=50)
    ok(sub["total"] == 46 and any(x["school"] == "西安交通大学城市学院" for x in sub["rows"]),
       "院校部分名按包含匹配，可带出城市学院/工程学院")
    ok(A.rows(year=2025, school="西安交通大学")["total"] == 27, "同条件切到 2025 年：27 条")
    ok(A.rows(major="大数据")["total"] == 360, "2026 专业「大数据」包含匹配 360 条")
    g = A.group(by="major", major="大数据", limit=A.GROUP_MAX)
    ok(g["total_groups"] == 64 and len(g["groups"]) == 64 and g["year"] == 2026,
       "按专业汇总 64 组，下钻可定位")
    ok(A.rows(city="杭州")["total"] == A.rows(city="杭州市")["total"] > 0,
       "城市「杭州」与「杭州市」等价（去市后缀）")
    ok(A.rows(req="wlh")["total"] == 16038 and A.rows(req="free")["total"] == 8410,
       "选考：物化生可报 16,038 / 不提不限 8,410（空选考要求不被误排除）")
    ok(A.rows(req="wlh")["total"] < 16382, "物化生可报确实排除受限专业")
    t = {k: A.rows(tier=k, my_rank=3000)["total"] for k in ("冲", "稳", "保")}
    ok(t == {"冲": 133, "稳": 30, "保": 16219} and sum(t.values()) == 16382,
       "冲/稳/保按我的位次分档且三档互斥覆盖全量")
    ok(A.rows(tier="冲", my_rank=5000)["total"] > t["冲"], "我的位次变化会改变分档")
    ok(A.rows(sort="r2026", direction="desc")["rows"][0]["ranks"][2026] == 184596,
       "主年份位次降序排序生效（sort=r2026）")
    ok(A.rows(sort="r2025", direction="desc")["rows"][0]["ranks"][2025] == 267499,
       "往年位次降序（缺失排最后）")
    ok(A.rows(sort="r2021", direction="desc", limit=2)["rows"][0]["ranks"][2021] == 160384,
       "最早年份位次也可排序（sort=r2021）")
    chg = A.rows(sort="chg", direction="desc", limit=5)["rows"]
    ok(chg[0]["school"] == "沈阳建筑大学" and chg[0]["ranks"][2026] == 176820,
       "位次变化最大排序：top 为主年份与最早可得往年差最大者")
    ok(all(any(v is not None for y, v in x["ranks"].items() if y != 2026) for x in chg),
       "变化排序前几名都至少有往年数据")
    for bad in ("evil;drop", "r2019", "r25"):
        try:
            A.rows(sort=bad)
        except ValueError:
            ok(True, f"非法/越界排序字段被拒绝：{bad}")
        else:
            ok(False, f"非法排序字段未拒绝：{bad}")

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
    head = csv_text.split("\r\n")[0].lstrip("\ufeff").split(",")
    ok(head[:7] == ["序号", "2026位次", "2025位次", "2024位次", "2023位次", "2022位次", "2021位次"],
       "CSV 表头按年份动态生成（主年份 + 全部往年）")
    ok("西安交通大学" in csv_text and "2026位次" in csv_text, "CSV 含表头与院校名")
    head2 = A.to_csv(ex, [2026, 2025]).split("\r\n")[0].lstrip("\ufeff").split(",")
    ok(head2[:3] == ["序号", "2026位次", "2025位次"], "导出可只带指定年份列（主年份 + 2025）")
    for bad, label in (([], "空清单"), (["bogus"], "不存在的 program_id"),
                       ([f"p{i}" for i in range(81)], "超过 80 个")):
        try:
            A.export(bad)
        except ValueError:
            ok(True, f"导出拒绝：{label}")
        else:
            ok(False, f"导出未拒绝：{label}")
    try:
        A.export(ids, year=2025)
    except ValueError:
        ok(True, "跨年 program_id 导出被拒绝（2026 的志愿按 2025 取数）")
    else:
        ok(False, "跨年导出未拒绝")

    client = TestClient(main.app)
    r1 = client.get("/api/admit/rows", params={"school": "西安交通大学", "limit": 5})
    ok(r1.status_code == 200 and r1.json()["total"] == 34 and len(r1.json()["rows"]) == 5
       and r1.json()["year"] == 2026, "GET /api/admit/rows 默认最近一年")
    r1b = client.get("/api/admit/rows", params={"year": 2025, "school": "西安交通大学"})
    ok(r1b.status_code == 200 and r1b.json()["total"] == 27, "GET /api/admit/rows?year=2025 可切年")
    r1c = client.get("/api/admit/rows", params={"year": 2019})
    ok(r1c.status_code == 400, "不支持的年份返回 400")
    r2 = client.get("/api/admit/group", params={"by": "school", "school": "西安交通大学"})
    ok(r2.status_code == 200 and r2.json()["groups"][0]["n"] == 34, "GET /api/admit/group 正常")
    r3 = client.get("/api/admit/suggest", params={"field": "school", "q": "西安交通"})
    ok(r3.status_code == 200 and r3.json()["items"], "GET /api/admit/suggest 正常")
    r3b = client.get("/api/admit/meta", params={"year": 2025})
    ok(r3b.status_code == 200 and r3b.json()["units"] == 15402, "GET /api/admit/meta?year=2025 正常")
    r4 = client.post("/api/admit/export", json={"program_ids": ids, "year": 2026})
    ok(r4.status_code == 200 and "attachment" in r4.headers.get("content-disposition", "")
       and r4.text.startswith("\ufeff"), "POST /api/admit/export 返回附件 CSV")
    r4b = client.post("/api/admit/export", json={"program_ids": ids, "year": 2026,
                                                "years": [2026, 2025]})
    ok(r4b.status_code == 200 and "2026位次,2025位次,最低分" in r4b.text
       and "2024位次" not in r4b.text, "导出按 years 指定列")
    r4c = client.post("/api/admit/export", json={"program_ids": ids, "year": 2026,
                                                "years": [2019]})
    ok(r4c.status_code == 400, "导出列年份越界返回 400")
    r5 = client.post("/api/admit/export", json={"program_ids": ["bogus"]})
    ok(r5.status_code == 400, "导出接口对非法 program_id 返回 400")
    r6 = client.get("/admit")
    ok(r6.status_code == 200 and "历年录取数据查询" in r6.text, "GET /admit 页面可访问")
    r7 = client.get("/admit2025", follow_redirects=False)
    ok(r7.status_code in (301, 302, 307, 308) and r7.headers.get("location") == "/admit",
       "旧地址 /admit2025 跳转到 /admit")

    routes = [getattr(rt, "path", "") for rt in main.app.routes]
    admit_routes = sorted(p for p in routes if p.startswith("/api/admit"))
    ok(admit_routes == ["/api/admit/export", "/api/admit/group",
                        "/api/admit/meta", "/api/admit/rows",
                        "/api/admit/suggest"],
       "查询接口只有 meta/suggest/rows/group/export 五个，无导出全表接口")
    ok(not any(p.startswith("/api/admit2025") for p in routes),
       "旧 /api/admit2025/* 已下线（不留重复面）")
    ok("GET" not in [m for rt in main.app.routes
                     if getattr(rt, "path", "") == "/api/admit/export"
                     for m in getattr(rt, "methods", set())],
       "export 仅 POST，不能靠 GET 链接批量下载")

    html = PAGE.read_text(encoding="utf-8")
    ok(len(html.encode("utf-8")) < 60000, "页面体积 < 60KB（不再内嵌全量表）")
    ok("PAYLOAD" not in html and "16382" not in html and "15402" not in html,
       "页面不含内嵌数据")
    ok("2025 查询工作台" not in html and "admit2025" not in html,
       "页面不再自称「2025 查询工作台」")
    for token in ("const API='/api/admit'", "API+'/rows?", "API+'/group?",
                  "API+'/suggest?", "API+'/export'", "导出我的志愿清单", "我的志愿清单",
                  "不提供整表或筛选结果导出", "历年录取数据查询",
                  'id="yearSel"', 'id="prevBox"', "prev_available", "默认以<b>最近一年</b>"):
        ok(token in html, f"页面包含 {token}")
    ok("导出 CSV" not in html.replace("导出 CSV 文本", ""), "页面不再有「导出 CSV」整表按钮")
    ok('id="btnChg"' in html and "位次变化最大" in html, "页面保留「位次变化最大」排序按钮")
    for token in ('id="vAi"', 'id="aiView"', "AI 辅助回答", "/api/parent/qa", "/api/info/ask"):
        ok(token in html, f"页面包含 AI 辅助选项：{token}")


if __name__ == "__main__":
    main_test()
    print(f"\nPASS {PASS} / FAIL {FAIL}")
    raise SystemExit(0 if FAIL == 0 else 1)
