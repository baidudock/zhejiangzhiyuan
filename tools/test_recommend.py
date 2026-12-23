#!/usr/bin/env python3
"""AI 辅助推荐（需求描述 → 80 志愿推荐表）回归测试。

覆盖：
  1. 描述解析：位次 / 选考（含「物化技」缩写）/ 性别 / 兴趣顺序 / 地域；
  2. 兴趣族归类：大类试验班按括号关键词、法学(计算机双学位)等辅修名不误收；
  3. 推荐结果：80 个、冲8/稳34/保38（2026-12-22 调参）、地域与兴趣硬约束、公办非中外合作、
     无重复、综合分 = 三项之和、档位与 tier_of 一致、保档末位 8 个为安全垫；
  4. 防泄漏：往年列 rank25/24/23 只取 2025/2024/2023 真实投档位次（与库逐条一致），
     目标年 2026 的预测 ≠ 2025 实际（不存在拿结果当预测的年份错位）；
  5. 代理预测：无往年血缘的一致性，2025 无此血缘的单元如实留空并标注「无往年历史」；
  5. 缺项报错 / API 400 / 页面不内嵌数据、体积 < 60KB、走 /api/recommend。
"""
from __future__ import annotations

import pathlib
import sqlite3
import sys

from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT / "webapp"))
sys.path.insert(0, str(ROOT / "tools"))
import volunteer_recommend as R  # noqa: E402
import main  # noqa: E402

PAGE = ROOT / "webapp" / "static" / "recommend.html"
DB = ROOT / "data" / "gaokao.db"
DESC = ("2026年考生，物理化学技术，全省位次5800左右，女生，对计算机、大数据、人工智能、"
        "互联网金融、临床医学感兴趣（已经按兴趣排序），不想离家太远，北京西安成都广州可以考虑。")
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
    # ---------- 1. 描述解析 ----------
    p = R.parse_description(DESC)
    ok(p["rank"] == 5800, "解析位次 5800")
    ok(p["subjects"] == ["物理", "化学", "技术"], "解析选考：物理化学技术（连写缩写）")
    ok(p["gender"] == "女", "解析性别：女")
    ok(p["interests"] == ["计算机", "大数据", "人工智能", "互联网金融", "临床医学"],
       "解析兴趣并保留优先级顺序")
    ok(set(p["provinces"]) == {"浙江", "上海", "江苏"}, "「不想离家太远」→ 长三角三省")
    ok(set(p["cities"]) == {"北京", "西安", "成都", "广州"}, "解析四个可考虑城市")
    p2 = R.parse_description("位次 12000，物化生，男生，喜欢人工智能和计算机，想去南京和上海")
    ok(p2["rank"] == 12000 and p2["gender"] == "男", "另一组：位次/性别")
    ok(p2["subjects"] == ["物理", "化学", "生物"], "另一组：物化生")
    ok(p2["interests"] == ["人工智能", "计算机"], "另一组：兴趣顺序按出现先后")
    ok("南京" in p2["cities"] and "上海" in p2["cities"], "另一组：城市解析")

    # ---------- 2. 兴趣族归类 ----------
    cm = R.classify_major
    ok(cm("计算机科学与技术(至诚班)").key == "cs", "计算机科学与技术(至诚班) → 计算机")
    ok(cm("工科试验班(计算机)").key == "cs", "工科试验班(计算机) → 计算机")
    ok(cm("软件工程").key == "cs", "软件工程 → 计算机")
    ok(cm("网络空间安全(卓越人才培养试验班)").key == "cs", "网络空间安全 → 计算机")
    ok(cm("数据科学与大数据技术").key == "bigdata", "数据科学与大数据技术 → 大数据")
    ok(cm("理科试验班(商务大数据分析双学士学位项目)").key == "bigdata",
       "试验班(…大数据…) → 大数据")
    ok(cm("人工智能(拔尖班)").key == "ai", "人工智能 → 人工智能")
    ok(cm("金融科技(北航计算机联培)").key == "fintech", "金融科技 → 互联网金融")
    ok(cm("临床医学(5+3一体化)").key == "med", "临床医学(5+3一体化) → 临床医学")
    ok(cm("法学(法学、计算机双学士学位项目)") is None, "法学(计算机双学位) 不误收")
    ok(cm("保险学(智能精算与大数据)") is None, "保险学(…大数据) 不误收")
    ok(cm("海关管理(海关与大数据应用拔尖人才实验班)") is None, "海关管理(…大数据) 不误收")
    ok(cm("中西医临床医学(华佗班)") is None, "中西医临床医学 不误收")
    ok(cm("数学类(大数据与智能决策)") is None, "数学类(…大数据) 不误收")

    # ---------- 3. 推荐结果 ----------
    R.clear_cache()
    con = sqlite3.connect(str(DB))
    con.row_factory = sqlite3.Row
    res = R.recommend(con, rank=5800, subjects=("物理", "化学", "技术"), gender="女",
                      interests=["计算机", "大数据", "人工智能", "互联网金融", "临床医学"],
                      provinces=R.NEAR_PROVINCES, cities=R.FAR_CITIES)
    rows = res["rows"]
    ok(res["total"] == 80 and len(rows) == 80, "推荐表 80 条")
    # ★ 档位配额仍是 冲8/稳34/保38（2026-12-23 配额扫描确认它在新口径下仍最优：
    #   命中号均值 7.3，旧口径 7.4，1 人前移 0 人变差；把冲调到 10/12/15/20
    #   命中号一律变晚 7.8→11.1）。但**实收条数**由候选池决定：
    #   档位边界改用校准分位数后，「稳」变窄（稳 = 把握度 75%–95%），
    #   位次 5800 的整池 15,709 个单元里只有 92 个落在稳档，
    #   再叠加兴趣族 + 地域过滤后只剩 10 个 → 稳档配额填不满，
    #   缺口按既定规则由保档补足（8/10/62）。
    #   这不是 bug：新口径下被标成「稳」但其实只有五成把握的单元，
    #   正确地变成了「保」或「冲」。
    by_tier = res["summary"]["by_tier"]
    ok(res.get("quota") == {"冲": 8, "稳": 34, "保": 38},
       f"档位配额目标 = {res.get('quota')}")
    ok(by_tier["冲"] == 8 and by_tier["稳"] == 10 and by_tier["保"] == 62,
       f"实收档位 = 冲{by_tier['冲']}/稳{by_tier['稳']}/保{by_tier['保']}"
       "（稳档候选不足，缺口由保档补足）")
    ok(by_tier["稳"] <= 34 and by_tier["保"] >= 38 and sum(by_tier.values()) == 80,
       "实收不超过配额、保档吸收缺口、合计 80")
    ok([r["no"] for r in rows] == list(range(1, 81)), "序号 1..80 连续")
    ok(len({r["program_id"] for r in rows}) == 80, "80 个 program_id 互不重复")
    order = [r["tier"] for r in rows]
    ok(order == ["冲"] * by_tier["冲"] + ["稳"] * by_tier["稳"] + ["保"] * by_tier["保"],
       "整体保持 冲→稳→保 梯度")
    ok(all(r["score_total"] == round(r["score_interest"] + r["score_school"] + r["score_prospect"], 2)
           for r in rows), "综合分 = 兴趣分 + 学校档次分 + 专业前景分")
    ok(all(0 <= r["prob_pct"] <= 100 for r in rows), "相对把握度 0–100%")
    ok(all(r["family"] in res["interests"] for r in rows), "所有志愿都在勾选的兴趣族内")
    ok(all(r["interest_rank"] == res["interests"].index(r["family"]) + 1 for r in rows),
       "兴趣优先级与勾选顺序一致")
    ok(all(r["province"] in R.NEAR_PROVINCES or r["city"] in R.FAR_CITIES for r in rows),
       "所有志愿都在允许地域内（长三角 + 北京/西安/成都/广州）")
    ok(all(r["school_tier"] in ("985", "双一流", "普通公办") for r in rows), "学校层次标注合法")
    ok(all(r["family_key"] != "fintech" or "金融科技" in r["major"] or "互联网金融" in r["major"]
           for r in rows), "互联网金融族只收金融科技/互联网金融专业")
    ok(all("中外合作" not in (r["major"] or "") for r in rows), "不含中外合作办学专业")
    ok(all(r["hard_risk"] is False or r["tier"] != "保" or r["no"] <= 72 for r in rows),
       "保档末位 8 个安全垫无硬风险")
    tail = rows[-8:]
    head = rows[48:72]
    ok(all(tail[i]["safety"] >= tail[i + 1]["safety"] for i in range(7)),
       "保档末位 8 个按安全度（min(预测,2025实际)）降序")
    ok(min(r["safety"] for r in tail) >= min(r["safety"] for r in head),
       "安全垫最弱的一个也不弱于保档前段已有的安全单元")
    ok(all(r["hard_risk"] is False and not (r["proxy"] and not r["rank25"]) for r in tail),
       "安全垫 8 个均无硬风险、且不是「无往年历史」的代理预测单元")
    ok(all(r["safety"] >= 12000 for r in tail), "安全垫至少是预测/往年位次 ≥12000 的单元")
    ok(all((r["forecast_src"] == "引擎预测") == (not r["proxy"]) for r in rows)
       and all(r["forecast_src"] != "引擎预测" for r in rows if r["proxy"]),
       "代理预测单元均单独标注口径（不混称「引擎预测」）")

    # ---------- 4. 防泄漏：往年列只取目标年之前 ----------
    ok(R.PREV_YEARS == (2025, 2024, 2023) and R.YEAR == 2026,
       "目标年 2026，往年基准年 = 2025/2024/2023（不含目标年自己）")
    ok(all(r["pred"] != r["rank25"] for r in rows if r["rank25"] is not None),
       "2026 预测位次 ≠ 2025 实际位次（无「预测与历史精确吻合」的数据泄漏）")
    cur = con.cursor()
    mism = none_db = 0
    for r in rows:
        lk = cur.execute("SELECT lineage_key FROM core_program WHERE program_id=?",
                         (r["program_id"],)).fetchone()
        lk = lk["lineage_key"] if lk else None
        for yr, col in ((2025, "rank25"), (2024, "rank24"), (2023, "rank23")):
            v = None
            if lk:
                q = cur.execute(
                    "SELECT min_rank FROM v_program_line WHERE lineage_key=? AND year=? "
                    "AND batch=? AND enroll_level='本科' AND min_rank IS NOT NULL LIMIT 1",
                    (lk, yr, R.BATCH)).fetchone()
                v = q["min_rank"] if q else None
            if (r[col] if v is None else int(v)) != (r[col] if r[col] is not None else None):
                # 血缘下可能多条，取 min 校验：只要表中值存在于该血缘该年的 min_rank 集合即可
                qs = {x["min_rank"] for x in cur.execute(
                    "SELECT min_rank FROM v_program_line WHERE lineage_key=? AND year=? "
                    "AND batch=? AND enroll_level='本科' AND min_rank IS NOT NULL",
                    (lk, yr, R.BATCH)).fetchall()} if lk else set()
                if (r[col] in qs) if r[col] is not None else (not qs):
                    continue
                mism += 1
            if v is None and r[col] is None:
                none_db += 1
    ok(mism == 0, "rank25/24/23 与库中该血缘 2025/2024/2023 实际投档位次逐条一致（缺失即 None）")
    ok(none_db > 0 and any(r["rank25"] is None for r in rows),
       "库中无往年数据的单元如实留空（页面显示「—」，不硬填）")
    ok(all(r["pred"] != r["rank25"] for r in rows if r["proxy"] and r["rank25"]),
       "代理单元若用往年位次校正，预测亦不与之相等（±15% 带宽）")

    # 档位与 tier_of 一致。
    # ★ 2026-12-23：档位边界改用**校准边界**（tier_lo / tier_hi），
    #   不再用预测波动带（band_lo / band_hi）—— 后者是「真实线可能落在哪」，
    #   前者才是「我能不能录」。
    from volunteer_engine import Forecast, tier_of
    bad = 0
    bad_q = 0
    for r in rows:
        pred = r["pred"]
        if not pred:
            continue
        # 校准系数可由边界反解（tier_lo = pred × q_safe，恒等式）
        q_safe = r["tier_lo"] / pred
        q_steady = r["tier_hi"] / pred
        f = Forecast(lineage_key="", target_year=2026, pred_rank=pred,
                     band_lo=r["band_lo"], band_hi=r["band_hi"], adj_ranks=[],
                     hist_years=0, volatility=0.0, volatility_source="", method="t",
                     q_safe=q_safe, q_steady=q_steady)
        if tier_of(5800, f) != r["tier"]:
            bad += 1
        # 非代理行的校准系数必须等于全局校准工件（防止有人私自改边界）
        if not r["proxy"] and (abs(q_safe - 0.8419) > 2e-3
                               or abs(q_steady - 0.9424) > 2e-3):
            bad_q += 1
    ok(bad == 0, "每一行的档位都能由校准档位边界复算出来（无人工改档）")
    ok(bad_q == 0, "非代理行的档位边界系数 = 全局校准工件（0.842 / 0.942）")

    # 兴趣族名额：五个全选时 计算机44 / 大数据12 / 人工智能10 / 互联网金融4 / 临床10
    fq = res["family_quota"]
    ok(fq == {"cs": 44, "bigdata": 12, "ai": 10, "fintech": 4, "med": 10},
       "兴趣族名额 = 44/12/10/4/10（合计 80）")
    ok(sum(res["summary"]["by_family"].values()) == 80, "各族实收合计 80")
    # ★ 族实收也随档位结构变化：新口径下「冲档配额 8」成为约束 ——
    #   族内能进的冲档候选变少，大数据/人工智能/临床的配额填不满，
    #   缺口按既定规则转给名额最多的计算机族。
    by_fam = res["summary"]["by_family"]
    ok(by_fam["互联网金融"] == 2 and by_fam["计算机"] == 56,
       f"互联网金融候选只有 2 个 → 缺口转给计算机族（{by_fam}）")
    ok(by_fam["临床医学"] == 7,
       f"临床医学实收 7 个（冲档配额占位后其余名额不足，如实少给：{by_fam}）")

    # 代理预测（无往年血缘的新单元）：西交 网络空间安全 2025 年无此招生单元，
    # 不能再拿 2026 实际（4851）当 2025 历史去「校正」——应如实标注无往年历史
    xj = [r for r in rows if r["school"] == "西安交通大学" and r["major"] == "网络空间安全"]
    ok(all(r["proxy"] and r["rank25"] is None and "无往年历史" in r["forecast_src"] for r in xj),
       "西交 网络空间安全：2025 无此血缘 → rank25 为空，标注「代理预测（无往年历史）」")
    ok(all(r["safety"] == (min(r["pred"], r["rank25"]) if r["rank25"] else r["pred"]) for r in rows),
       "safety = min(预测位次, 最近一年实际位次)；无往年历史时 = 预测位次")

    # ---------- 4. 边界与子集 ----------
    zj = R.recommend(con, rank=5800, subjects=("物理", "化学", "技术"), gender="女",
                     interests=["计算机", "临床医学"], provinces=("浙江",), cities=())
    ok(all(r["province"] == "浙江" for r in zj["rows"]), "只选浙江 → 全部在浙江")
    ok(zj["total"] <= 80 and zj["total"] > 0, "候选不足时如实少给（不硬凑）")
    ai_only = R.recommend(con, rank=5800, subjects=("物理", "化学", "技术"), gender="女",
                          interests=["人工智能"], provinces=R.NEAR_PROVINCES, cities=R.FAR_CITIES)
    ok(all(r["family"] == "人工智能" for r in ai_only["rows"]) and ai_only["total"] > 0,
       "只选人工智能 → 全部是人工智能族")
    ok(len({r["tier"] for r in ai_only["rows"]}) >= 2, "单一兴趣也能分出档位")

    def bad_call(**kw):
        try:
            R.recommend(con, **kw)
            return False
        except ValueError:
            return True
    base = dict(rank=5800, subjects=("物理", "化学", "技术"), gender="女",
                interests=["计算机"], provinces=R.NEAR_PROVINCES, cities=R.FAR_CITIES)
    ok(bad_call(**{**base, "rank": 0}), "位次 0 → ValueError")
    ok(bad_call(**{**base, "subjects": ()}), "缺少选考 → ValueError")
    ok(bad_call(**{**base, "interests": ["不存在专业"]}), "未知兴趣 → ValueError")
    con.close()

    # ---------- 5. API 与页面 ----------
    client = TestClient(main.app)
    r = client.post("/api/recommend", json={"text": DESC})
    ok(r.status_code == 200, "POST /api/recommend (text) 200")
    d = r.json()
    ok(d["total"] == 80 and d["rank"] == 5800 and d["parsed"]["interests"][0] == "计算机",
       "API 从描述解析并生成 80 条")
    ok(d["conditions"]["subjects"] == ["物理", "化学", "技术"], "API 回显解析后的条件")
    r = client.post("/api/recommend", json={"rank": 5800, "subjects": ["物理", "化学", "技术"],
                                            "gender": "女", "interests": ["人工智能"],
                                            "provinces": ["浙江"], "cities": []})
    ok(r.status_code == 200 and all(x["family"] == "人工智能" for x in r.json()["rows"]),
       "POST /api/recommend (结构化字段) 200")
    ok(client.post("/api/recommend", json={"text": "你好"}).status_code == 400,
       "无法识别条件 → 400")
    ok(client.post("/api/recommend", json={"rank": 5800, "subjects": ["物理"], "interests": []}).status_code == 400,
       "缺少兴趣 → 400")
    ok(client.post("/api/recommend", json={"rank": 0, "subjects": ["物理"], "interests": ["计算机"]}).status_code == 422,
       "位次 0 → 422 校验")
    m = client.get("/api/recommend/meta").json()
    ok(len(m["interests"]) == 5 and len(m["regions"]) == 5 and m["tail_safe"] == 8,
       "meta 返回 5 个兴趣族 / 5 个地域 / 安全垫 8")
    ok(client.post("/api/recommend/parse", json={"text": DESC}).json()["rank"] == 5800,
       "POST /api/recommend/parse 只解析不生成")
    pg = client.get("/recommend")
    ok(pg.status_code == 200 and "AI 辅助推荐" in pg.text, "GET /recommend 200")
    html = PAGE.read_text(encoding="utf-8")
    ok(len(html.encode("utf-8")) < 60 * 1024, f"页面体积 < 60KB（实际 {len(html.encode('utf-8'))//1024}KB）")
    ok("const API='/api/recommend'" in html and "API+'/meta'" in html and "API+'/parse'" in html,
       "页面只调服务端 API，不内嵌数据")
    ok("15402" not in html and "15771" not in html and "PAYLOAD" not in html,
       "页面不含全量数据常量")
    ok('id="desc"' in html and 'id="btnGen"' in html and 'id="btnCsv"' in html,
       "页面含描述输入 / 生成 / 导出按钮")
    ok("相对把握度" in html and "不是录取概率" in html, "页面口径：相对把握度不是录取概率")
    # ★ 2026-12-23：与任务 2 校准口径对齐（区分预测波动带 / 档位边界）
    ok("<th>预测波动带</th>" in html and "<th>档位边界</th>" in html,
       "推荐页表头区分「预测波动带」与「档位边界」")
    ok("fmtBand(x.tier_lo,x.tier_hi)" in html and "fmtBand(x.band_lo,x.band_hi)" in html,
       "推荐页行渲染分别展示档位边界与预测波动带")
    ok("'预测波动带下限','预测波动带上限','档位边界下限','档位边界上限'" in html
       and "x.tier_lo,x.tier_hi" in html,
       "导出 CSV 含预测波动带与档位边界四列，且无旧「预测下限/上限」列名")
    ok("'预测下限'" not in html and "预测带宽" not in html and "沿用引擎预测带宽" not in html,
       "已清除旧 band 口径文案")
    ok("校准档位边界" in html and "0.842" in html and "0.942" in html,
       "档位说明写明校准边界系数")
    # 候选不足时如实点名「2025 有录取、2026 官方未投放计划」院校
    ok("gapNote()" in html and "META.plan_gap" in html and "官方平行投档计划未投放" in html,
       "提示条含 2026 官方未投放计划说明，可点名具体院校")
    paths = {getattr(rt, "path", "") for rt in main.app.routes}
    ok("/api/recommend/meta" in paths, "meta 路由已注册（供界面查询 plan_gap）")
    ok("/recommend" in paths and "/api/recommend" in paths and "/api/recommend/meta" in paths,
       "路由已注册")
    ok(all(p not in paths for p in ("/api/recommend/all", "/api/recommend/export/all")),
       "不存在导出全量推荐/全量数据的接口")


if __name__ == "__main__":
    main_test()
    print(f"\nPASS {PASS} / FAIL {FAIL}")
    sys.exit(1 if FAIL else 0)
