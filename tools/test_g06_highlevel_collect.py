"""G-06 高水平大学三位一体采集器回归测试。

守三件事：
  1. 官网页面的「数字被 <span> 切开」「正文藏在转义 JS 串里」不会漏抽；
  2. 只给总量/专业组的学校不会造出专业级行；
  3. 14 个官方源（本地缓存）全部可解析且总量自洽。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import g06_highlevel_collect as h  # noqa: E402

PASS = 0
FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", name)


# 1. 西湖大学 2025 措辞「招生不超过15人」
items, info, status = h.parse_single_capped(
    "2025年我校在浙江省“三位一体”综合评价招生不超过15人。"
    "录取时均统一录取在生物科学专业。选考科目必须包含物理和化学。"
)
ok(status == "ok" and len(items) == 1 and items[0]["plan_count"] == 15,
   "westlake 2025 招生不超过15人")
ok(items and items[0]["subject_req"] == "物理和化学", "westlake subject_req")

# 2. 西湖大学 2026 措辞「招生计划不超过20人」且数字被空白切开
items, info, status = h.parse_single_capped(
    "2026 年 我 校 在浙江省 综合评价招生计划不超过 2 0 人 。"
    "录取时均统一录取在生物科学专业。"
)
ok(status == "ok" and len(items) == 1 and items[0]["plan_count"] == 20,
   "westlake 2026 招生计划不超过20人")

# 3. 只有总量，不能造专业行
items, info, status = h.parse_total_only(
    "二、招生计划及专业 招生计划为 205 名，具体专业（类）计划、选考科目要求等详见报名平台。"
)
ok(status == "ok" and not items and info and info["plan_total"] == 205,
   "fudan total_only no fabricated rows")

# 4. 上交专业组总量：数字带空格、组名带空格
items, info, status = h.parse_group_total(
    "2026 年我校在浙江省综合评价招生的计划总数预计不少于 295名，"
    "校本部理科组不少于244名，校本部文科组不少于11名，医学理科组不少于40名，专业详细信息见报名平台。"
)
ok(status == "ok" and not items and info and info["plan_total"] == 295,
   "sjtu group_total 295")
detail = (info or {}).get("group_detail", "")
ok(all(x in detail for x in ("校本部理科组244名", "校本部文科组11名", "医学理科组40名")),
   "sjtu group detail")
groups = [int(x) for x in re.findall(r"(\d+)名", detail)]
ok(sum(groups) <= 295, "sjtu group counts <= total")

# 5. 国科大 2024：简章给总人数 39 但没给分专业人数
ucas24 = (
    "2024 年国科大计划在浙江省通过 “ 三位一体 ” 方式招收 39 人。"
    "招生专业为：数学与应用数学、物理学、化学、天文学、生物科学、环境科学。"
    "各专业招生计划数及相应要求以国科大招生信息网公布为准。"
)
items, info, status = h.parse_majors_no_count(ucas24)
ok(status == "ok" and not items and info and info["plan_total"] == 39,
   "ucas 2024 total 39")
ok(info and len(info["group_detail"].split("、")) == 6, "ucas 2024 major list")
ok("各专业招生计划数" not in (info or {}).get("group_detail", ""),
   "ucas major list cut before footnote")

# 6. 国科大 2026：没有总人数也不能编
ucas26 = (
    "招生专业为：数学与应用数学、物理学、电子信息工程、电子信息工程（集成电路）、人工智能。"
    "各专业招生计划数及相应要求以国科大招生信息网为准。"
)
items, info, status = h.parse_majors_no_count(ucas26)
ok(status == "ok" and not items and info and info["plan_total"] is None,
   "ucas 2026 no invented total")

# 7. 转义 JS 串还原
s = '<p style=\\"x\\">2025 招生不超过 1 5 人<\\/p>'
decoded = h._js_unescape(s)
ok('<p style="x">' in decoded and "</p>" in decoded, "js unescape")
plain = h.plain_text(s, js_escaped=True)
ok("1 5 人" in plain and "15人" in h.compact(plain), "plain_text from js")

# 8. 西湖大学缓存页（真实官方页面）必须抽出 15/20
cat = json.loads((ROOT / "data" / "g06" / "highlevel_sources.json").read_text(encoding="utf-8"))
for year, want in ((2025, 15), (2026, 20)):
    src = next(x for x in cat["sources"] if x["year"] == year and x["school_name"] == "西湖大学")
    _, text, _, _ = h.load_source(src, year, False)
    got = h.parse_single_capped(text)
    ok(got[2] == "ok" and got[0] and got[0][0]["plan_count"] == want,
       f"westlake real page {year}")

# 9. 上交官方 JSON 接口缓存必须抽出 295 与三个专业组
for year in (2024, 2025, 2026):
    src = next(x for x in cat["sources"] if x["year"] == year and x["school_name"] == "上海交通大学")
    _, text, _, _ = h.load_source(src, year, False)
    got = h.parse_group_total(text)
    ok(got[2] == "ok" and got[1] and got[1]["plan_total"] == 295, f"sjtu real page {year}")
    ok(len(re.findall(r"组\d+名", got[1]["group_detail"])) == 3, f"sjtu 3 groups {year}")

# 10. 目录完整性
ok(len(cat["sources"]) == 14, "catalog 14 sources")
ok(all(x.get("year") and x.get("school_name") and x.get("plan_kind") and x.get("charter_url")
       for x in cat["sources"]), "catalog required fields")
ok(all(x["plan_kind"] in h.PARSERS for x in cat["sources"]), "catalog parser kinds")

# 11. 全部 14 源用本地缓存跑通，且不产生负计划数
stat = {"ok": 0, "items": 0, "school": 0}
for src in cat["sources"]:
    html_text, text, _, _ = h.load_source(src, src["year"], False)
    if src["plan_kind"] == "by_major":
        items, info, status = h.parse_by_major(html_text)
    else:
        items, info, status = h.PARSERS[src["plan_kind"]](text)
    stat["ok" if status == "ok" else "no_table"] += 1
    stat["items"] += len(items)
    stat["school"] += 1 if info is not None and not items else 0
    ok(all(isinstance(x["plan_count"], int) and x["plan_count"] > 0 for x in items),
       f"{src['year']} {src['school_name']} positive counts")
ok(stat["ok"] == 14, "all 14 sources ok")
ok(stat["items"] == 213 and stat["school"] == 9, f"totals items={stat['items']} school={stat['school']}")

# 12. 浙大三个年度都是 70/70/71 个分专业计划
for year, want in ((2024, 70), (2025, 70), (2026, 71)):
    src = next(x for x in cat["sources"] if x["year"] == year and x["school_name"] == "浙江大学")
    html_text, _, _, _ = h.load_source(src, year, False)
    items, _, status = h.parse_by_major(html_text)
    ok(status == "ok" and len(items) == want, f"zju {year} {want} majors")
    ok(all(x.get("subject_req") for x in items), f"zju {year} subject_req present")

print(f"PASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
