#!/usr/bin/env python3
"""BB86：xxgk 二级栏目下钻的合成回归（不联网、不写库）。

钉住四个真实失效姿势：
1. 无年份的「毕业生就业质量年度报告」是栏目页，不能被当成报告；
2. 跨主域链接不能混进校方报告；
3. 首轮已有报告要标 `already_known`，重复链接只留一条；
4. 抓取失败原样记 `fetch_error`，不能静默变成「没有报告」。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import xxgk_second_hop as H  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", msg)


ROW = {
    "school_id": "S1", "school": "三亚学院",
    "website": "https://www.sanyau.edu.cn/",
    "xxgk_url": "https://www.sanyau.edu.cn/xxgk/",
    "xxgk_anchor": "信息公开", "xxgk_host": "www.sanyau.edu.cn",
    "status": "column_found",
    "columns": [
        {"url": "https://www.sanyau.edu.cn/xxgk/1385/list.htm", "text": "学生管理"},
        {"url": "https://www.sanyau.edu.cn/xxgk/1421/list.htm", "text": "本科教学质量报告"},
        {"url": "https://www.sanyau.edu.cn/xxgk/1435/list.htm", "text": "就业质量年度报告"},
        {"url": "https://www.sanyau.edu.cn/xxgk/1440/list.htm", "text": "就业质量年度报告"},
        {"url": "https://www.sanyau.edu.cn/xxgk/report.pdf", "text": "2023就业报告"},
        {"url": "https://www.sanyau.edu.cn/xxgk/", "text": "信息公开"},
    ],
}
COL_A = "https://www.sanyau.edu.cn/xxgk/1435/list.htm"
COL_B = "https://www.sanyau.edu.cn/xxgk/1440/list.htm"
COL_C = "https://www.sanyau.edu.cn/xxgk/1441/list.htm"
REP = "https://www.sanyau.edu.cn/xxgk/1501/list.htm"
KNOWN = "https://www.sanyau.edu.cn/xxgk/1499/list.htm"
HTML_A = (
    '<html><a href="/xxgk/1501/list.htm">2023届毕业生就业质量年度报告</a>'
    '<a href="/xxgk/1499/list.htm">2022届毕业生就业质量年度报告</a>'
    '<a href="/xxgk/1600/list.htm">毕业生就业质量年度报告</a>'
    '<a href="https://other.edu.cn/x/2023.htm">2023年就业质量报告</a>'
    '</html>')
HTML_B = (
    '<html><a href="/xxgk/1501/list.htm">2023届毕业生就业质量年度报告</a>'
    '<a href="/xxgk/1502/list.htm">2024届毕业生就业质量年度报告</a></html>')
HTML_C = (
    '<html><a href="/xxgk/1503/list.htm">上海交通大学2023年就业质量报告</a></html>')


def fake_fetch(url: str, timeout: int = 8) -> tuple[str, str]:
    if url == COL_A:
        return HTML_A, COL_A
    if url == COL_B:
        return HTML_B, COL_B
    if url == COL_C:
        return HTML_C, COL_C
    raise TimeoutError("synthetic timeout")


H.fetch_page = fake_fetch  # type: ignore[assignment]

# 1) 下钻目标排除 PDF / 首页自身 / 重复，优先「就业质量年度报告」
tg = H.drill_targets(ROW, max_columns=8)
ok(len(tg) == 4, f"下钻目标应排除PDF/首页/重复，得到 {len(tg)}")
ok(tg[0]["url"] == COL_A and tg[1]["url"] == COL_B,
   "「就业质量年度报告」子栏目应排在最前")
ok("本科教学质量报告" in [t["text"] for t in tg], "教学质量栏目也应下钻")

# 2) 端到端：无年份栏目页不当报告 / 跨主域排除 / 已知标记 / 去重 / 失败留证
res = H.drill_one(ROW, {KNOWN}, timeout=1)
urls = [r["url"] for r in res["reports"]]
ok(REP in urls, f"应发现 2023 校级报告，得到 {urls}")
ok(KNOWN in urls and next(r for r in res["reports"] if r["url"] == KNOWN)["already_known"],
   "首轮已有报告应标 already_known")
ok(not any("1600" in u for u in urls), "无年份「就业质量年度报告」栏目页不得当报告")
ok(not any("other.edu.cn" in u for u in urls), "跨主域链接不得混入")
ok(urls.count(REP) == 1, f"两个栏目里的同一报告须去重，得到 {urls.count(REP)}")
rep = next(r for r in res["reports"] if r["url"] == REP)
ok(rep["school_level"] and rep["grad_year"] == 2023, "报告须为校级且年份正确")
ok("栏目「就业质量年度报告」" in rep["proof"], "须留可复核的证明链")
ok(any(c["status"] == "fetch_error" and c["error"] for c in res["drill_columns"]),
   "抓取失败须原样记 fetch_error")
ok(res["status"] == "new_report_found" and res["report_count"] == 2,
   f"新增报告计数应为2（2023/2024），得到 {res['status']}/{res['report_count']}")
ok(sorted(res["coverage_years"]) == [2023, 2024], "新增年份应为 2023/2024")

# 3) 全部抓取失败不能伪装成「没有报告」
bad = {**ROW, "columns": [{"url": "https://www.sanyau.edu.cn/xxgk/9999/list.htm",
                          "text": "就业质量年度报告"}]}
res2 = H.drill_one(bad, set(), timeout=1)
ok(res2["status"] == "fetch_error" and not res2["reports"],
   f"全失败应记 fetch_error，得到 {res2['status']}")

# 4) 同主域但不同校：医学院不能收校本部报告
cross = {**ROW, "columns": [{"url": COL_C, "text": "就业质量年度报告"}]}
res3 = H.drill_one(cross, set(), timeout=1, school_names={"上海交通大学"})
ok(not res3["reports"] and any("其它学校" in d["reason"]
                               for d in res3["dropped"]),
   f"同主域跨校报告须拒收并留证，得到 {res3['reports']} / {res3['dropped']}")

# 5) 标题风险只标注不判定：长锚文本 / 学历层次限定
ok(H.title_note("锚" * 90, "三亚学院") is not None, "过长锚文本须标注待核对")
ok(H.title_note("2014届本科毕业生就业质量报告", "华中农业大学") is not None,
   "学历层次限定须标注待核对 level_scope")
ok(H.title_note("华中农业大学2014届毕业生就业质量年度报告", "华中农业大学") is None,
   "含本校名的普通标题不应误标注")

# 6) 入队桥接：已排队报告不重复入队；报告层证据链要带到 status
import sqlite3  # noqa: E402
import tempfile  # noqa: E402

import xxgk_employment_ingest as I  # noqa: E402

with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE core_school (school_id TEXT, name TEXT, "
                "name_raw TEXT, short_name TEXT, merged_into TEXT)")
    con.execute("INSERT INTO core_school VALUES (?,?,?,?,?)",
                ("S1", "三亚学院", None, None, None))
    con.execute("CREATE TABLE ref_employment_metric "
                "(school_id TEXT, grad_year INTEGER)")
    I.INDEX = td / "second_hop.json"
    I.STATUS = td / "status.json"
    I.INDEX.write_text(json.dumps({"rows": [{
        **ROW,
        "reports": [
            {**rep, "already_queued": False},
            {**rep, "url": "https://www.sanyau.edu.cn/xxgk/1599/list.htm",
             "already_queued": True, "grad_year": 2024},
        ],
    }]}, ensure_ascii=False), encoding="utf-8")
    I.STATUS.write_text("[]", encoding="utf-8")
    plan = I.build_plan(con, (2023, 2024), False)
    ok(len(plan["targets"]) == 1 and plan["targets"][0]["grad_year"] == 2023,
       f"已排队报告须跳过，得到 {plan['targets']}")
    t = plan["targets"][0]
    ok(t["xxgk_url"] == rep["drill_url"] and t["xxgk_proof"] == rep["proof"],
       "入队须保留二级下钻的证据链")
    con.close()

# 7) 只发现不写库：脚本不得 import sqlite3 / 执行 INSERT
src = (ROOT / "etl" / "xxgk_second_hop.py").read_text(encoding="utf-8")
ok("sqlite3" not in src and "INSERT" not in src and "UPDATE " not in src,
   "二级发现脚本不得写数据库")

# 8) 重试集：上次 fetch_error/error 的行 + 首轮重试后新出现的 column_found
prev = [
    {"school_id": "A", "status": "fetch_error"},
    {"school_id": "B", "status": "error"},
    {"school_id": "C", "status": "no_report"},
    {"school_id": "D", "status": "new_report_found"},
]
src = [
    {"school_id": "A", "status": "column_found"},
    {"school_id": "B", "status": "column_found"},
    {"school_id": "C", "status": "column_found"},
    {"school_id": "E", "status": "column_found"},
    {"school_id": "F", "status": "report_found"},
]
got = {r["school_id"] for r in H.retry_targets(prev, src)}
ok(got == {"A", "B", "E"},
   f"重试集应为错误行 + 新增 column_found（得到 {got}）")

print(f"PASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
