"""G-06 网络失败源恢复回归：官方证据、总量对账、行序校验、落库结果。"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import g06_plan_collect as G  # noqa: E402
import g06_verified_source_import as V  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {msg}")
    else:
        FAIL += 1
        print(f"  FAIL  {msg}")


M = json.loads((ROOT / "data" / "g06" / "verified_recovery_2026.json")
               .read_text(encoding="utf-8"))
BY_SCHOOL = {e["school"]: e for e in M["entries"]}

print("=== 1. 清单自洽：只收三源，合计等于官方总量 ===")
ok(len(M["entries"]) == 3, "恢复清单正好三源（计量的 412 + 两校 502）")
for e in M["entries"]:
    counts = [int(r["plan_count"]) for r in e["rows"]]
    ok(all(c > 0 for c in counts), f"{e['school']} 计划数全为正")
    ok(sum(counts) == int(e["official_total"]),
       f"{e['school']} {len(counts)} 行合计 {sum(counts)} = 官方 {e['official_total']}")
    ok(all(set(r) >= {"major_name", "plan_count", "tuition", "subject_req"}
           for r in e["rows"]), f"{e['school']} 每行字段完整")

print("=== 2. 证据锚点解析器 ===")
flat = V.compact("学校2026年\\x3cp\\x3e总计划数30名\\x3c/p\\x3e")
ok("2026" in flat and "总计划数30名" in flat and "<p>" not in flat,
   "微信 HTML 的 \\xNN 转义与实体可压成可检索纯文本")
ok(V.norm_name("临床医学（5+3一体化）") == "临床医学一体化",
   "专业名归一只留汉字，抗 OCR 数字/括号误差")
good, why = V.names_in_order("小学教育师范知识产权新闻学电子商务护理学",
                             [{"major_name": "小学教育（师范）"},
                              {"major_name": "知识产权"},
                              {"major_name": "护理学"}])
ok(good, why or "专业名按行序出现即通过")
good, why = V.names_in_order("护理学小学教育师范知识产权新闻学",
                             [{"major_name": "小学教育（师范）"},
                              {"major_name": "护理学"}])
ok(not good, "行序倒置被拒收")

print("=== 3. 浏览器正文逐格校验（不能改一格） ===")
raw, err = V.verify_browser_text(BY_SCHOOL["中国计量大学"])
ok(err == "", f"中国计量大学浏览器正文 28 行逐格一致：{err}")
bad = json.loads(json.dumps(BY_SCHOOL["中国计量大学"]))
bad["rows"][0]["plan_count"] = 6
_, err = V.verify_browser_text(bad)
ok("第 1 行" in err, "篡改一格计划数立即被拒")
bad = json.loads(json.dumps(BY_SCHOOL["中国计量大学"]))
bad["rows"][2]["major_name"] = "机械设计制造及其自动化（错误）"
_, err = V.verify_browser_text(bad)
ok("第 3 行" in err, "篡改专业名立即被拒")

print("=== 4. 替代链接已固化，目录不会回退到死链 ===")
for school, marker in [
    ("浙江工商大学", "news.zjgsu.edu.cn"),
    ("温州医科大学", "info/3149/17142.htm"),
    ("湖州师范大学", "mp.weixin.qq.com"),
    ("杭州医学院", "mp.weixin.qq.com"),
]:
    ok(any(marker in u for (y, n), u in G.URL_OVERRIDES.items()
           if y == 2026 and n == school), f"{school} URL_OVERRIDES 已固化")
cat = json.loads((ROOT / "data" / "g06" / "topic_sources_2026.json")
                 .read_text(encoding="utf-8"))
cat_map = {x["school_name"]: x["charter_url"] for x in cat["sources"]}
ok("swyt.zjgsu.edu.cn" not in cat_map["浙江工商大学"], "浙工商目录不再指向死链")
ok("info/1144/8243.htm" not in cat_map["温州医科大学"], "温医大目录不再指向落地页")
ok("zsw.zjhu.edu.cn" not in cat_map["湖州师范大学"], "湖师大目录不再指向 502 页")
ok("swyt.hmc.edu.cn" not in cat_map["杭州医学院"], "杭医目录不再指向 502 页")

print("=== 5. 落库结果：3 源 / 43 行 / 545 人 ===")
con = sqlite3.connect(ROOT / "data" / "gaokao.db")
con.row_factory = sqlite3.Row
expected = {"中国计量大学": (28, 280), "湖州师范大学": (13, 235),
            "杭州医学院": (2, 30)}
for school, (n, total) in expected.items():
    r = con.execute("SELECT * FROM g06_plan_source WHERE year=2026 AND school_name=?",
                    (school,)).fetchone()
    ok(r is not None and r["parse_status"] == "ok", f"{school} 已落库且状态 ok")
    ok(r is not None and r["item_count"] == n, f"{school} item_count={n}")
    got_n, got_total = con.execute(
        "SELECT count(*), sum(plan_count) FROM g06_plan_item WHERE source_id=?",
        (r["source_id"],)).fetchone()
    ok(got_n == n and got_total == total,
       f"{school} 明细 {got_n} 行 / {got_total} 人")
ok(sum(v[1] for v in expected.values()) == 545, "三源合计 545 人")
ok(con.execute("SELECT count(*) FROM g06_plan_source").fetchone()[0] == 98,
   "g06_plan_source 95 → 98")
# ★ 用下界而不是精确值：本断言守的是「三源回收没有把明细冲掉」，
#   不是全库条目快照。后续每回收一个失败源（嘉兴南湖学院 +15 等）
#   都会让精确值失效，那属于正常增长，不该误报为回归。
_n_items = con.execute("SELECT count(*) FROM g06_plan_item").fetchone()[0]
ok(_n_items >= 1177, f"g06_plan_item 下限 1177（实测 {_n_items}，三源回收未冲掉明细）")
ok(con.execute("SELECT count(*) FROM g06_plan_item WHERE plan_count<=0").fetchone()[0] == 0,
   "BB59 正向计划数仍成立")
con.close()

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
