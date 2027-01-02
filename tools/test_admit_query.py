#!/usr/bin/env python3
"""历年录取数据查询（一段本科，服务端筛选 + 仅导出已选志愿）回归测试。

覆盖：
  1. 年份口径：默认主年份 = 库里最近一年（不写死），可切到其他年份；默认对照前两年，
     更早年份随 rows 一并返回但由前端决定是否展示列；
  2. 任何接口都不返回全量（单页 ≤50、offset 有上限、聚合 ≤100、联想 ≤20 且空输入不返回）；
  3. 筛选口径：院校精确优先、专业包含、城市去「市」、物化生可报、冲稳保分档、排序；
     Excel 式列筛选：values 去重取值（≤50、带计数、反映其它列筛选）、列内多选 OR、
     列间 AND、位次列区间（rank_range 可多列）、计划/录取区间；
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
import geo_region as G  # noqa: E402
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
                            "page_max", "export_max", "values_max", "school_tiers", "policy"},
       "meta 只返回规模与口径，不含任何名称清单")
    ok(meta["school_tiers"] == ["985", "211", "双一流", "其他"],
       "meta 声明院校层次四类枚举")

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
        main.admit_rows(f=main.AdmitFilterParams(), offset=A.OFFSET_MAX + 1, limit=30)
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

    # ---- Excel 式列筛选：去重取值 + 多选 + 数值条件 ----
    v = A.values("school", limit=5)
    ok(v["total"] == 1027 and v["shown"] == 5 and v["truncated"] is True
       and v["items"][0] == {"value": "海南大学", "n": 70},
       "values：院校 1,027 个取值，按命中条数降序，最多返回 limit 个")
    ok(len(A.values("school", limit=999)["items"]) == A.VALUES_MAX == 50,
       "values：limit 超限被压到 50（一次最多 50 个取值）")
    ok(A.values("major")["total"] == 2890 and A.values("city")["total"] == 223
       and A.values("req")["total"] == 21,
       "values：专业 2,890 / 城市 223 / 选考要求 21 个取值")
    ok(A.values("school", "西安交通")["items"] == [
        {"value": "西安交通大学", "n": 34},
        {"value": "西安交通大学城市学院", "n": 7},
        {"value": "西安交通工程学院", "n": 5}],
       "values：关键词缩小范围并带计数")
    ok(A.values("major", city="杭州")["total"] == 407,
       "values：计数反映其它列筛选后的结果（城市=杭州 → 407 个专业）")
    ok(A.values("city", "杭")["items"] == [{"value": "杭州", "n": 800}],
       "values：城市关键词去「市」后缀")
    for bad in ("bad", ""):
        try:
            A.values(bad)
        except ValueError:
            ok(True, f"values 拒绝非法 field：{bad!r}")
        else:
            ok(False, f"values 未拒绝非法 field：{bad!r}")

    ok(A.rows(school_in=["西安交通大学", "北京大学"])["total"] == 37
       and A.rows(school_in=["西安交通大学"])["total"] == 34,
       "列内多选（院校 OR）：西交+北大 37 条")
    ok(A.rows(school_in=["西安交通大学"], city_in=["西安"])["total"] == 34,
       "列间 AND：院校多选 + 城市多选同时满足")
    ok(A.rows(req_in=["不提科目要求"])["total"] == 4619,
       "选考要求可按原文多选（不提科目要求 4,619 条）")
    ok(A.rows(rank_range=["2025:100:500"])["total"] == 17
       and all(100 <= x["ranks"][2025] <= 500 for x in A.rows(rank_range=["2025:100:500"], limit=50)["rows"]),
       "往年位次列区间筛选：2025 位次 100–500 共 17 条且逐行满足")
    ok(A.rows(rank_range=["2026:1:100", "2025:1:100"])["total"] == 3,
       "多个位次列区间同时生效（2026 ≤100 且 2025 ≤100 → 3 条）")
    ok(A.rows(rank_range=["2026:1000:"])["total"] == 16331 and A.rows(rank_range=["2026::500"])["total"] == 31,
       "位次区间可只填一端（≥1000 / ≤500）")
    ok(A.rows(plan_lo=5)["total"] == 4730 and A.rows(plan_lo=2, plan_hi=3)["total"] == 8000,
       "计划数区间筛选（≥5 → 4,730；2–3 → 8,000）")
    ok(A.rows(admit_lo=1)["total"] == 0 and A.rows(year=2025, admit_lo=1)["total"] == 15340,
       "录取数筛选：2026 该列为空 → 0 条；2025 → 15,340 条")
    for bad, label in ((["bad"], "格式"), (["2019:1:5"], "越界年份"), (["2026:500:100"], "下限>上限")):
        try:
            A.rows(rank_range=bad)
        except ValueError:
            ok(True, f"rank_range 拒绝：{label}")
        else:
            ok(False, f"rank_range 未拒绝：{label}")
    try:
        A.rows(school_in=[str(i) for i in range(201)])
    except ValueError:
        ok(True, "单列多选超过 200 个被拒绝")
    else:
        ok(False, "单列多选超过 200 个未拒绝")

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
    rv = client.get("/api/admit/values", params={"field": "school", "limit": 5})
    ok(rv.status_code == 200 and rv.json()["total"] == 1027 and len(rv.json()["items"]) == 5,
       "GET /api/admit/values 返回去重取值与计数（最多 50 个）")
    rvb = client.get("/api/admit/values", params={"field": "bad"})
    ok(rvb.status_code == 400, "values 非法 field 返回 400")
    rvs = client.get("/api/admit/values", params=[("field", "major"), ("city", "杭州"), ("limit", 3)])
    ok(rvs.status_code == 200 and rvs.json()["total"] == 407 and len(rvs.json()["items"]) == 3,
       "values 支持携带其它列筛选条件")

    # ---- 省份（province）筛选：映射纯函数 + 集成不变量 + 路由 + 导出 ----
    ok(G.province_from_code("4133010335") == "浙江省"
       and G.province_from_code("4154010694") == "西藏自治区"
       and G.province_from_code("bad") is None,
       "moe_code 第 3–4 位区划码映射省份：浙江 33 / 西藏 54")
    ok(G.norm_province("浙江") == "浙江省" and G.norm_province("西藏") == "西藏自治区"
       and G.norm_province("广西") == "广西壮族自治区",
       "省份短名归一：浙江 / 西藏 / 广西")
    ok(G.province_for("SX00040", None) == "广东省"
       and G.province_for("SX00023", None) == "江苏省"
       and G.province_for("SX00012", None) == "河北省"
       and G.province_for("SX00029", None) == "境外"
       and G.province_for("S4133010335", "4133010335") == "浙江省"
       and G.province_for("UNKNOWN", None) == "未标注",
       "SX 特殊校区按办学地归省（哈工大深圳→广东、人大苏州→江苏、华电保定→河北、马来分校→境外）")

    vp = A.values("province", limit=50)
    ok(vp["total"] >= 25 and vp["truncated"] is False
       and all(v["value"] in G.ALL_PROVINCE_SET for v in vp["items"]),
       "values('province') 全部为标准省名且不超过 50 个上限（单页完整返回）")

    zj25 = A.rows(year=2025, province="浙江省", limit=50)
    zj25_short = A.rows(year=2025, province="浙江", limit=50)
    ok(zj25["total"] == zj25_short["total"] > 0
       and all(x["province"] == "浙江省" for x in zj25["rows"]),
       "按省份筛选浙江省（与短名「浙江」等价），返回行省份全为浙江省")

    xz25 = A.rows(year=2025, province="西藏自治区", limit=50)
    xz25_short = A.rows(year=2025, province="西藏", limit=50)
    ok(xz25["total"] == xz25_short["total"] > 0
       and all(x["province"] == "西藏自治区" and x["school"] == "西藏大学" for x in xz25["rows"]),
       "按省份筛选西藏（短名等价）：查出的全部为西藏大学")

    ok(A.rows(year=2025, province="未标注")["total"] == 0
       and A.rows(province="未标注")["total"] == 0,
       "2025/2026 一段本科院校省份 100% 归一，无「未标注」漏网")

    or_total = A.rows(year=2025, province_in=["浙江省", "西藏自治区"])["total"]
    ok(or_total == zj25["total"] + xz25["total"],
       "省份多选 province_in 列内 OR：浙江 + 西藏 = 两省各自之和")

    vcp = A.values("province", city="拉萨")
    ok(vcp["total"] == 1 and vcp["items"][0]["value"] == "西藏自治区",
       "values('province') 与其它列联动：城市=拉萨时省份取值只有西藏自治区")

    ok("省份" in A.csv_head([2025]) and ex and ex[0].get("province")
       and "省份" in A.to_csv(ex).split("\r\n")[0],
       "导出白名单记录带 province 字段，CSV 表头含「省份」")

    rp1 = client.get("/api/admit/rows", params={"year": 2025, "province": "西藏"})
    ok(rp1.status_code == 200 and rp1.json()["total"] == xz25["total"]
       and all(x["province"] == "西藏自治区" for x in rp1.json()["rows"]),
       "GET /api/admit/rows?province=西藏 路由与参数映射正常")
    rp2 = client.get("/api/admit/rows", params=[
        ("year", 2025), ("province_in", "浙江省"), ("province_in", "西藏自治区")])
    ok(rp2.status_code == 200 and rp2.json()["total"] == or_total,
       "GET /api/admit/rows 支持重复 province_in 多选")
    # 方案 B 入库断言：库内 province_std / region_std 已回填且 admit_query 优先读库内值
    import sqlite3 as _sqlite3
    _con = _sqlite3.connect(f"file:{ROOT / 'data' / 'gaokao.db'}?mode=ro", uri=True)
    _cols = {r[1] for r in _con.execute("PRAGMA table_info(core_school)")}
    _std_n = _con.execute(
        "SELECT COUNT(*) FROM core_school WHERE province_std IS NOT NULL AND region_std IS NOT NULL"
    ).fetchone()[0] if "province_std" in _cols else 0
    _un = _con.execute(
        "SELECT province_std, region_std FROM core_school WHERE school_id='SX00040'"
    ).fetchone() if "province_std" in _cols else None
    _con.close()
    ok({"province_std", "region_std"} <= _cols and _std_n == 3093 and _un == ("广东省", "华南"),
       f"活库 core_school.province_std/region_std 全量回填（非空 {_std_n} 行 = 3,093，含旧 SX/军校 108 所；哈工大深圳→广东省/华南）")
    rp3 = client.get("/api/admit/values", params={"field": "province", "limit": 50})
    ok(rp3.status_code == 200 and rp3.json()["total"] == vp["total"],
       "GET /api/admit/values?field=province 路由正常")
    html_prov = PAGE.read_text(encoding="utf-8")
    ok('id="province"' in html_prov and "PROV_LIST" in html_prov and "西藏自治区" in html_prov
       and "field:'province'" in html_prov and "label:'省份'" in html_prov,
       "页面含省份下拉（含西藏自治区）、省份列及表头列筛选入口")

    # ---- 大区（region）与省份/大区汇总视图 ----
    ok(G.region_for_province("浙江省") == "华东" and G.region_for_province("西藏自治区") == "西南"
       and G.region_for_province("北京市") == "华北" and G.region_for_province("境外") == "境外"
       and G.norm_region("西南地区") == "西南",
       "省份→大区映射：浙江→华东、西藏→西南、北京→华北、境外单列")
    vr = A.values("region", limit=50)
    ok(vr["total"] <= len(G.REGIONS) and not vr["truncated"]
       and all(v["value"] in G.REGIONS for v in vr["items"]),
       "values('region') 全部为标准大区且一次返回完整")
    sum_by_reg = sum(A.rows(year=2025, region_in=[r])["total"] for r in G.REGIONS)
    ok(sum_by_reg == A.rows(year=2025)["total"],
       "大区筛选互斥且完备：2025 各大区之和等于一段本科全量")
    xinan_ps = list(G.REGION_PROVINCES["西南"])
    ok(A.rows(year=2025, region="西南")["total"] == A.rows(year=2025, province_in=xinan_ps)["total"]
       and A.rows(year=2025, region="西南", province="西藏自治区")["total"] == xz25["total"],
       "大区与省份交叉一致：西南五省之和 = 西南大区，西南∩西藏 = 西藏")
    gr = A.group(year=2025, by="region", limit=100)
    ok(gr["total_groups"] <= len(G.REGIONS)
       and sum(g["n"] for g in gr["groups"]) == gr["total_rows"],
       "group(by='region') 大区聚合行数守恒")
    gp = A.group(year=2025, by="province", limit=100)
    ok(gp["total_groups"] <= 35 and sum(g["n"] for g in gp["groups"]) == gp["total_rows"],
       "group(by='province') 省份聚合行数守恒")
    ok("大区" in A.csv_head([2025]) and ex[0].get("region")
       and "大区" in A.to_csv(ex).split("\r\n")[0],
       "CSV 已选导出同时包含「大区」列")
    rr1 = client.get("/api/admit/rows", params={"year": 2025, "region": "西南地区"})
    ok(rr1.status_code == 200 and rr1.json()["total"] == A.rows(year=2025, region="西南")["total"]
       and all(x["region"] == "西南" for x in rr1.json()["rows"]),
       "GET /api/admit/rows?region=西南地区 路由与「地区」后缀归一正常")
    rr2 = client.get("/api/admit/group", params={"year": 2025, "by": "region"})
    ok(rr2.status_code == 200 and rr2.json()["by"] == "region" and rr2.json()["groups"],
       "GET /api/admit/group?by=region 路由正常")
    ok('id="region"' in html_prov and "REGION_LIST" in html_prov
       and "field:'region'" in html_prov and "label:'大区'" in html_prov
       and 'id="vProvince"' in html_prov and 'id="vRegion"' in html_prov
       and 'id="provinceView"' in html_prov and 'id="regionView"' in html_prov,
       "页面含大区下拉、大区列筛选与按省份/按大区汇总标签页")
    # 省份下拉 <optgroup> 按大区分组与联动断言
    import json as _json, re as _re
    m_rp = _re.search(r"const REGION_PROVS=(\{.*?\});", html_prov)
    rp = _json.loads(m_rp.group(1)) if m_rp else {}
    m_pl = _re.search(r"const PROV_LIST=(\[.*?\]);", html_prov)
    pl = _re.findall(r"'([^']+)'", m_pl.group(1)) if m_pl else []
    exp_rp = {r: list(ps) for r, ps in G.REGION_PROVINCES.items()}
    exp_rp["境外"] = ["境外"]
    ok(rp == exp_rp and set(rp.keys()) == set(G.REGIONS)
       and sorted(p for vs in rp.values() for p in vs) == sorted(pl),
       "REGION_PROVS 与后端 geo_region 大区映射一致且省份全集无漏无重")
    ok("<optgroup label=" in html_prov and "function renderProvinceOptions()" in html_prov
       and "function renderProvinceSelect(" in html_prov and "provRegionOf" in html_prov
       and "state.region=$('region').value;renderProvinceSelect();" in html_prov
       and "renderProvinceSelect('');" in html_prov,
       "省份下拉按大区 <optgroup> 分组，选大区联动重建下拉并清理冲突省份，重置筛选恢复全量分组")
    rmi = client.get("/api/admit/rows", params=[("school_in", "西安交通大学"),
                                                ("school_in", "北京大学")])
    ok(rmi.status_code == 200 and rmi.json()["total"] == 37, "rows 支持重复参数多选（school_in）")
    rrr = client.get("/api/admit/rows", params=[("rank_range", "2025:100:500")])
    ok(rrr.status_code == 200 and rrr.json()["total"] == 17, "rows 支持 rank_range 往年位次筛选")
    rrb = client.get("/api/admit/rows", params=[("rank_range", "bad")])
    ok(rrb.status_code == 400, "rank_range 格式错误返回 400")
    r6 = client.get("/admit")
    ok(r6.status_code == 200 and "历年录取数据查询" in r6.text, "GET /admit 页面可访问")
    r7 = client.get("/admit2025", follow_redirects=False)
    ok(r7.status_code in (301, 302, 307, 308) and r7.headers.get("location") == "/admit",
       "旧地址 /admit2025 跳转到 /admit")

    routes = [getattr(rt, "path", "") for rt in main.app.routes]
    admit_routes = sorted(p for p in routes if p.startswith("/api/admit"))
    ok(admit_routes == ["/api/admit/export", "/api/admit/group",
                        "/api/admit/meta", "/api/admit/rows",
                        "/api/admit/suggest", "/api/admit/values"],
       "查询接口只有 meta/suggest/values/rows/group/export 六个，无导出全表接口")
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
                  'id="yearSel"', 'id="prevBox"', "prev_available", "默认以<b>最近一年</b>",
                  'id="fxPop"', "fxbtn", "rank_range", "API+'/values?", "列筛选"):
        ok(token in html, f"页面包含 {token}")
    ok("导出 CSV" not in html.replace("导出 CSV 文本", ""), "页面不再有「导出 CSV」整表按钮")
    ok('id="btnChg"' in html and "位次变化最大" in html, "页面保留「位次变化最大」排序按钮")
    for token in ('id="vAi"', 'id="aiView"', "AI 辅助回答", "/api/parent/qa", "/api/info/ask"):
        ok(token in html, f"页面包含 AI 辅助选项：{token}")


def school_tier_test() -> None:
    """Q38：院校层次（985/211/双一流）筛选，主体院校口径与题库名单一致。"""
    client = TestClient(main.app)
    base = {"year": 2026, "province": "浙江省"}
    g985 = A.group(by="school", limit=100, **base, school_tier="985")
    r985 = A.rows(**base, school_tier="985")
    ok([x["name"] for x in g985["groups"]] == ["浙江大学"] and r985["total"] == 39,
       f"2026 浙江 985 主体院校只有浙江大学（{r985['total']} 条）")

    g211 = A.group(by="school", limit=100, **base, school_tier="211")
    r211 = A.rows(**base, school_tier="211")
    ok([x["name"] for x in g211["groups"]] == ["浙江大学", "宁波大学"],
       "211 严格按活库 core_school.is_211 呈现（宁波大学标记差异另列人工复核，不擅改库）")

    gdfc = A.group(by="school", limit=100, **base, school_tier="双一流")
    rdfc = A.rows(**base, school_tier="双一流")
    ok(sorted(x["name"] for x in gdfc["groups"]) == ["中国美术学院", "宁波大学", "浙江大学"],
       "2026 浙江双一流 3 所与 Q38 答案一致")

    roth = A.rows(**base, school_tier="其他")
    ok("浙江大学" not in {r["school"] for r in roth["rows"]}
       and "宁波大学" not in {r["school"] for r in roth["rows"]}
       and roth["total"] > 0,
       "「其他」= 无以上三项标记（含 SX 分校区/医学院临时口径行），互斥且完备")
    any_tier = A.rows(**base, school_tier_in=["985", "211", "双一流"])["total"]
    ok(any_tier + roth["total"] == A.rows(**base)["total"],
       "三类层次并集 + 其他 = 浙江全部命中条数（互斥完备）")

    rmulti = A.rows(**base, school_tier_in=["985", "双一流"], limit=50)
    ok(rmulti["total"] == rdfc["total"],
       "院校层次多选列内 OR（985 是双一流子集），且与省份筛选 AND 组合")
    ok(A.rows(school_tier_in=["211"], province="浙江省")["total"] == r211["total"],
       "school_tier_in 单选等价于 school_tier")

    vs = A.values("school_tier", **base)
    ok([v["value"] for v in vs["items"]] == ["985", "211", "双一流", "其他"]
       and all(v["n"] > 0 for v in vs["items"])
       and vs["items"][0]["n"] == r985["total"],
       "values(school_tier) 按固定四枚举返回当前筛选下命中计数")

    try:
        A.rows(school_tier="重点大学")
    except ValueError:
        ok(True, "非法院校层次值被拒绝")
    else:
        ok(False, "非法院校层次值被拒绝")

    bad = client.get("/api/admit/rows", params={"school_tier": "重点大学"})
    ok(bad.status_code == 400, "HTTP 接口非法院校层次返回 400")
    good = client.get("/api/admit/rows",
                      params=[("school_tier_in", "985"), ("school_tier_in", "双一流"),
                              ("province", "浙江省"), ("limit", "50")])
    ok(good.status_code == 200 and good.json()["total"] == rmulti["total"],
       "HTTP 接口支持重复参数 school_tier_in 多选")
    g = client.get("/api/admit/group", params={"by": "school", "school_tier": "双一流",
                                               "province": "浙江省"})
    ok(g.status_code == 200 and g.json()["total_groups"] == 3,
       "按院校汇总支持院校层次筛选（浙江双一流 3 所）")

    ex = A.export([r["program_id"] for r in r985["rows"][:2]])
    ok(all(r["school_tiers"] == ["985", "211", "双一流"] for r in ex),
       "导出记录带 school_tiers 字段")
    csv_text = A.to_csv(ex)
    ok("院校层次" in csv_text.split("\r\n")[0] and "985/211/双一流" in csv_text,
       "CSV 导出包含院校层次列")

    html = PAGE.read_text(encoding="utf-8")
    ok('id="schoolTier"' in html and "state.school_tier" in html
       and "school_tier_in" in html and "院校层次" in html
       and "按教育部核定主体院校口径" in html
       and "待复核差异" in html and "宁波大学" in html,
       "查询页提供院校层次下拉、列筛选、主体院校口径与宁波大学 is_211 待复核差异说明")


if __name__ == "__main__":
    main_test()
    school_tier_test()
    print(f"\nPASS {PASS} / FAIL {FAIL}")
    raise SystemExit(0 if FAIL == 0 else 1)
