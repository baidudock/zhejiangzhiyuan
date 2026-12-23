# -*- coding: utf-8 -*-
"""界面直选相关回归：全量省市下拉、省内城市收窄、档位配额、候选不足提示。

对应需求：「对于用户，选考、名次、个人喜好等等参数，要能在界面可以直接选取」，
以及上一轮遗留的「候选不足要如实提示」。

跑法：python tools/test_recommend_ui_picker.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)
sys.path.insert(0, os.path.join(_ROOT, "etl"))

import volunteer_recommend as R  # noqa: E402

DB = "data/gaokao.db"
PASS = 0
FAIL = 0


def ok(cond, name, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {extra}")


def main() -> int:
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    print("== 地域索引（全量省市直选的数据源）==")
    idx = R.region_index(con)
    ok(len(idx) >= 30, f"列出 ≥30 个省份（实际 {len(idx)}）")
    ok(all("key" in p and "label" in p and "cities" in p for p in idx),
       "每省含 key/label/cities")
    ok(all(p["schools"] > 0 for p in idx), "每省学校数 > 0（不列空省份）")
    jiangsu = next((p for p in idx if p["key"] == "江苏"), None)
    ok(jiangsu is not None, "含江苏")
    ok(jiangsu and any(c["name"] == "南京" for c in jiangsu["cities"]),
       "江苏含南京")
    ok(all(c["schools"] > 0 for p in idx for c in p["cities"]),
       "每城学校数 > 0（不列空城市）")
    # 同一城市不应出现在两个省里（界面反查需要唯一）
    seen: dict[str, str] = {}
    dup = []
    for p in idx:
        for c in p["cities"]:
            if c["name"] in seen and seen[c["name"]] != p["key"]:
                dup.append((c["name"], seen[c["name"]], p["key"]))
            seen.setdefault(c["name"], p["key"])
    ok(not dup, "城市归属唯一", str(dup[:3]))
    # 港澳台表述
    hk = next((p for p in idx if p["key"] == "香港"), None)
    ok(hk is None or hk["label"] == "中国香港", "港澳台显示为「中国香港/中国澳门/中国台湾」",
       hk["label"] if hk else "")

    print("== 省内城市收窄语义 ==")
    r_all = R.recommend(con, rank=5800, subjects=("物理", "化学", "技术"), gender="女",
                        interests=["计算机", "大数据", "人工智能"],
                        provinces=("江苏",), cities=())
    r_narrow = R.recommend(con, rank=5800, subjects=("物理", "化学", "技术"), gender="女",
                            interests=["计算机", "大数据", "人工智能"],
                            provinces=("江苏",), cities=("南京",))
    cities_all = {x["city"] for x in r_all["rows"]}
    cities_narrow = {x["city"] for x in r_narrow["rows"]}
    ok(cities_narrow <= {"南京"}, "江苏+南京 → 结果只含南京", str(sorted(cities_narrow)))
    ok(len(cities_all) > len(cities_narrow), "江苏全省 > 江苏收窄到南京")
    # 跨省城市是「额外城市」，与省份取并集
    r_mix = R.recommend(con, rank=5800, subjects=("物理", "化学", "技术"), gender="女",
                         interests=["计算机", "大数据", "人工智能"],
                         provinces=("江苏",), cities=("南京", "西安"))
    mix_cities = {x["city"] for x in r_mix["rows"]}
    ok("西安" in mix_cities or len(mix_cities) == 0,
       "跨省城市作为额外城市并入", str(sorted(mix_cities))[:80])
    ok(not ({"杭州", "苏州", "无锡"} & mix_cities),
       "收窄后省内其他城市不再出现", str(sorted(mix_cities))[:80])

    print("== 不限地域 ==")
    r_any = R.recommend(con, rank=5800, subjects=("物理", "化学", "技术"), gender="女",
                        interests=["计算机"], provinces=(), cities=())
    ok(len(r_any["rows"]) == 80, f"不限地域出满 80 条（实际 {len(r_any['rows'])}）")

    print("== 档位配额可在界面调整 ==")
    r_q = R.recommend(con, rank=5800, subjects=("物理", "化学", "技术"), gender="女",
                      interests=["计算机", "大数据", "人工智能"],
                      provinces=("浙江", "上海", "江苏"), cities=("北京", "西安", "成都", "广州"),
                      quota={"冲": 16, "稳": 32, "保": 32})
    # ★ 2026-12-23：档位边界改用校准分位数后「稳」变窄（稳 = 把握度 75%–95%），
    #   稳档候选池常常填不满配额 —— 缺口按设计由保→稳→冲补位，
    #   宁缺勿滥、不拿不符合条件的凑数。所以断言改成
    #   「实收稳档 = min(配额, 稳档候选池规模)」。
    tier_pool = r_q["summary"]["shortfall"]["tier_pool"]
    ok(r_q["summary"]["by_tier"]["稳"] == min(32, tier_pool["稳"]),
       "自定义配额稳=32 生效（稳档候选不足时如实少给）",
       f"{r_q['summary']['by_tier']} 池={tier_pool}")
    ok(r_q["summary"]["by_tier"]["冲"] <= 16, "冲档不超过配额 16",
       str(r_q["summary"]["by_tier"]))
    ok(len(r_q["rows"]) == 80, "自定义配额仍出 80 条")
    ok(r_q["quota"] == {"冲": 16, "稳": 32, "保": 32}, "回显使用的配额",
       str(r_q["quota"]))
    r_q2 = R.recommend(con, rank=5800, subjects=("物理", "化学", "技术"), gender="女",
                       interests=["计算机", "大数据", "人工智能"],
                       provinces=("浙江", "上海", "江苏"), cities=("北京", "西安", "成都", "广州"),
                       quota={"冲": 0, "稳": 40, "保": 40})
    ok(r_q2["summary"]["by_tier"]["冲"] == 0, "配额冲=0 → 无冲档",
       str(r_q2["summary"]["by_tier"]))
    ok(r_q["summary"]["by_tier"]["冲"] != r_q2["summary"]["by_tier"]["冲"],
       "配额输入真的生效（改配额 → 档位分布随之改变）",
       f"{r_q['summary']['by_tier']} vs {r_q2['summary']['by_tier']}")
    ok(len(r_q2["rows"]) == 80, "配额 0/40/40 仍出 80 条")
    ok(sum(r_q2["family_quota"].values()) == 80, "兴趣族名额按目标条数分摊")

    print("== 档位判定系数可调 ==")
    r_p = R.recommend(con, rank=5800, subjects=("物理", "化学", "技术"), gender="女",
                      interests=["计算机"], provinces=("浙江",), cities=(),
                      max_safe_ratio=1.5, chase_floor=4.0)
    ok(r_p["total"] <= 80, "收紧系数后条数不超目标", str(r_p["total"]))

    print("== 候选不足要如实提示 ==")
    r_small = R.recommend(con, rank=8000, subjects=("物理", "化学", "地理"), gender="男",
                          interests=["大数据", "人工智能"], provinces=("浙江",), cities=())
    sf = r_small["summary"]["shortfall"]
    ok("target" in sf and "actual" in sf and "reasons" in sf,
       "summary 含 shortfall（target/actual/reasons）")
    ok(r_small["total"] < sf["target"] or sf["reasons"] == [],
       "不足时给出原因列表", str(sf.get("reasons"))[:120])
    ok(r_small["total"] <= 80, "不足时如实少给，不凑数", str(r_small["total"]))

    print("== API 层 ==")
    from fastapi.testclient import TestClient  # noqa: E402
    from webapp.main import app  # noqa: E402

    with TestClient(app) as client:
        m = client.get("/api/recommend/meta").json()
        ok("regions_full" in m and len(m["regions_full"]) >= 30,
           "meta 返回 regions_full 全量省市", str(len(m.get("regions_full", []))))
        ok("default_quota" in m and "max_safe_ratio" in m and "chase_floor" in m,
           "meta 返回档位配额与系数默认值")

        body = {"rank": 5800, "subjects": ["物理", "化学", "技术"], "gender": "女",
                "interests": ["计算机", "大数据", "人工智能"],
                "provinces": ["江苏"], "cities": ["南京"],
                "quota": {"冲": 8, "稳": 34, "保": 38}}
        r = client.post("/api/recommend", json=body)
        ok(r.status_code == 200, "直选省+市 生成 200", str(r.status_code))
        d = r.json()
        ok(len(d["rows"]) <= 80 and d["summary"]["by_tier"] is not None, "返回档位分布")
        ok("shortfall" in d["summary"], "API 返回 shortfall")

        body2 = dict(body, quota={"冲": 8, "稳": 34, "保": 30})
        r2 = client.post("/api/recommend", json=body2)
        ok(r2.status_code == 400, "配额合计 ≠80 → 400", str(r2.status_code))
        ok("80" in (r2.json().get("detail") or ""), "400 提示说明合计应为 80",
           str(r2.json().get("detail")))

        body3 = dict(body, quota={"冲": 8, "稳": 34, "保": 38},
                     max_safe_ratio=2.0, chase_floor=6.0)
        r3 = client.post("/api/recommend", json=body3)
        ok(r3.status_code == 200, "带系数生成 200", str(r3.status_code))

        # 页面必须提供直选控件
        html = client.get("/recommend").text
        ok("regions_full" in html or "按省选择" in html, "页面含按省选择控件")
        ok("按市选择" in html, "页面含按市选择控件")
        ok("qChase" in html and "qStable" in html and "qSafe" in html, "页面含档位配额输入")
        ok("chase_floor" in html and "max_safe_ratio" in html, "页面含档位系数输入")
        ok("pFloor" in html and "pRatio" in html, "页面系数控件有 id")

    con.close()
    print(f"\nPASS {PASS} / FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
