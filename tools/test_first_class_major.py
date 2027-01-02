#!/usr/bin/env python3
"""一流本科专业建设点（教育部「双万计划」官方名单）回归。

守六件事：
  1. 省级附件解析：xlsx 两 sheet / pdf 通知附件，表头定位、条数锚点（省厅口径）必须对上，结构变了就拒收；
  2. 部属高校校方自公布解析（P1 18 所 HTML 表 + P2 25 所单年表/学院表/正文枚举
     + P3 5 所附件型 + P4 4 所正文锚点 + P5 4 所新闻内嵌名单图片判读）：
     表头定位、序号连续、级别/年度映射、条数锚点（校方公开总数 / 名单页序号 1..N /
     正文「N 个专业」/ 附件交叉校验 / 名单图片序号连续）必须对上，锚点不符整校拒收；
     仅总数无专业名清单或校网不可达者如实拒收、不推算；
  3. 落库表 CHECK / UNIQUE 约束：级别只能是 国家级/省级，匹配状态只能是 matched/unmatched；
  4. 校名/专业名两级精确命中：已挂 school_id/major_id 必须真实存在，未命中留 NULL；
  5. 专业名重名时的选取规则确定可复现（program_count 最大，再按 major_id 升序）；
  6. 4 所已转设独立学院只能 unmatched —— 绝不允许按前缀挂到母体高校上。
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "etl"))
import first_class_major_import as fcm  # noqa: E402
import first_class_major_school_import as fcms  # noqa: E402
import first_class_major_school_import_p2 as fcmp2  # noqa: E402
import first_class_major_school_import_p3 as fcmp3  # noqa: E402
import first_class_major_school_import_p4 as fcmp4  # noqa: E402
import first_class_major_school_import_p5 as fcmp5  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
RAW = ROOT / "data" / "raw" / "first_class_major"
ok_count = 0
fail_count = 0


def ok(cond: bool, msg: str) -> None:
    global ok_count, fail_count
    if cond:
        ok_count += 1
    else:
        fail_count += 1
        print("FAIL:", msg)


# ---- 1. 附件解析与条数锚点 ----
for src in fcm.SOURCES:
    path = RAW / src["file"]
    ok(path.exists(), f"附件存在：{src['file']}")
    if not path.exists():
        continue
    entries = fcm.parse_source(src)
    got = {lv: sum(1 for e in entries if e["level"] == lv) for lv in fcm.LEVELS}
    ok(got == src["expect"], f"{src['province']}{src['year']} 条数=锚点（{got} vs {src['expect']}）")
    ok(all(e["official_school_name"] and e["major_name"] for e in entries),
       f"{src['province']}{src['year']} 无空校名/专业名")
    ok(len({(e["official_school_name"], e["major_name"], e["level"]) for e in entries})
       == len(entries), f"{src['province']}{src['year']} 文件内无重复条目")

# 条数锚点必须真的会拦：把 expect 改大 1 条，解析必须拒收
bad_src = dict(fcm.SOURCES[0], expect={"国家级": 999, "省级": 253})
try:
    fcm.parse_xlsx(RAW / bad_src["file"], bad_src["expect"])
    ok(False, "锚点不符时必须拒收整份")
except SystemExit:
    ok(True, "锚点不符时拒收整份（不静默写入）")

# PDF 解析同样必须被锚点拦住（河北 2021 通知正文口径 110/239）
pdf_src = next(s for s in fcm.SOURCES if s.get("fmt") == "pdf")
bad_pdf = dict(pdf_src, expect={"国家级": 111, "省级": 239})
try:
    fcm.parse_pdf(RAW / bad_pdf["file"], bad_pdf["expect"])
    ok(False, "PDF 锚点不符时必须拒收整份")
except SystemExit:
    ok(True, "PDF 锚点不符时拒收整份（不静默写入）")

# 三年累计锚点
total = {"国家级": 0, "省级": 0}
for src in fcm.SOURCES:
    if src["province"] != "安徽省":
        continue
    e = fcm.parse_source(src)
    for x in e:
        total[x["level"]] += 1
ok(total == fcm.ANCHOR_TOTAL["安徽省"],
   f"安徽三年累计与省厅口径一致（{total}）")

# ---- 1b. 部属高校校方自公布（P1 18 所 HTML 表）解析与锚点 ----
school_total = {"国家级": 0, "省级": 0}
for spec in fcms.SCHOOLS:
    path = RAW / spec["file"]
    ok(path.exists(), f"原始页存在：{spec['file']}")
    if not path.exists():
        continue
    entries, _meta = fcms.parse_school(spec)
    exp_total = {lv: 0 for lv in fcm.LEVELS}
    for tspec in spec["tables"]:
        for lv, n in tspec["expect"].items():
            exp_total[lv] += n
    got = {lv: sum(1 for e in entries if e["level"] == lv) for lv in fcm.LEVELS}
    ok(got == exp_total, f"{spec['school']} 条数=校方口径（{got} vs {exp_total}）")
    ok(all(e["official_school_name"] and e["major_name"] for e in entries),
       f"{spec['school']} 无空校名/专业名")
    ok(len({(e["major_name"], e["level"], e["batch_year"]) for e in entries}) == len(entries),
       f"{spec['school']} 无重复条目")
    ok(all(e["batch_year"] in fcms.VALID_YEARS for e in entries),
       f"{spec['school']} 年度取值合法")
    for lv in fcm.LEVELS:
        school_total[lv] += got[lv]
ok(school_total == {"国家级": 691, "省级": 114},
   f"18 校合计 805 条 = 国家级 691 + 省级 114（实得 {school_total}）")

# 锚点必须真的会拦：把第一张表的 expect 改大 1，解析必须拒收
_s0 = dict(fcms.SCHOOLS[0])
_t0 = dict(_s0["tables"][0])
_lv0 = next(iter(_t0["expect"]))
_t0["expect"] = {_lv0: _t0["expect"][_lv0] + 1}
_s0["tables"] = [_t0]
try:
    fcms.parse_school(_s0)
    ok(False, "校方表锚点不符时必须拒收整校")
except SystemExit:
    ok(True, "校方表锚点不符时拒收整校（不静默写入）")

# 级别映射：北京市级 → 省级；校级不属双万计划（青海大学剔除 21 行）
_buaa = next(s for s in fcms.SCHOOLS if s["school"] == "北京航空航天大学")
_es, _ = fcms.parse_school(_buaa)
ok({e["level"] for e in _es} == {"国家级", "省级"},
   "北航「北京市级」归入省级")
_qhu = next(s for s in fcms.SCHOOLS if s["school"] == "青海大学")
_es, _m = fcms.parse_school(_qhu)
ok(len(_es) == 30 and _m["skipped_rows"] == 21,
   f"青海大学校级 21 行剔除（实得 {len(_es)} 条 / 剔除 {_m['skipped_rows']}）")

# ---- 1c. P2 校方单年表 / 学院表 / 正文枚举（25 所）----
_con_names = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
_major_names = sorted(fcms.load_major_index(_con_names), key=len, reverse=True)
_alias = fcms.load_school_alias(_con_names)
_con_names.close()
# 逐 claim 的锚点由 parse_table / text_claim 强制校验；跨 claim 去重后以来源登记为准。
_p2_reg = ROOT / "data" / "registry" / "first_class_major_school_sources_p2.json"
_p2_counts = ({s["school"]: s["counts"] for s in json.loads(_p2_reg.read_text(encoding="utf-8"))["schools"]}
              if _p2_reg.exists() else {})
p2_total = {"国家级": 0, "省级": 0}
for spec in fcmp2.SCHOOLS:
    path = RAW / spec["file"]
    ok(path.exists(), f"P2 原始页存在：{spec['file']}")
    if not path.exists():
        continue
    entries, _meta = fcmp2.parse_school(spec, _major_names)
    exp = {"国家级": 0, "省级": 0}
    if spec["school"] in _p2_counts:
        exp.update(_p2_counts[spec["school"]])
    else:
        for claim in spec["claims"]:
            if claim["kind"] == "table":
                for lv, n in claim["expect"].items():
                    exp[lv] += n
            else:
                exp[claim["level"]] += claim["expect"]
    got = {lv: sum(1 for e in entries if e["level"] == lv) for lv in fcmp2.LEVELS}
    ok(got == exp, f"P2 {spec['school']} 条数=校方口径（{got} vs {exp}）")
    ok(all(e["official_school_name"] == spec["school"] and e["major_name"] for e in entries),
       f"P2 {spec['school']} 无空校名/专业名")
    ok(len({(e["major_name"], e["level"], e["batch_year"]) for e in entries}) == len(entries),
       f"P2 {spec['school']} 无重复条目")
    ok(all(e["batch_year"] in fcmp2.VALID_YEARS for e in entries),
       f"P2 {spec['school']} 年度取值合法")
    ok(spec["school"] in _alias, f"P2 {spec['school']} 校名精确命中 core_school")
    for lv in p2_total:
        p2_total[lv] += got[lv]
ok(p2_total == {"国家级": 375, "省级": 122},
   f"P2 25 校合计 497 条 = 国家级 375 + 省级 122（实得 {p2_total}）")

# 正文枚举：最长优先、不重叠；院系名伪命中可剔除；锚点不符整校拒收
ok([e["major_name"] for e in fcmp2.text_claim(
       "前缀应用化学、化学。", dict(start="前缀", end="。", level="国家级", year=2019, expect=2),
       "测试校/claim0", ["化学", "应用化学"])] == ["应用化学", "化学"],
   "正文枚举最长优先且不重叠（应用化学不拆成化学）")
ok([e["major_name"] for e in fcmp2.text_claim(
       "前缀经济学院财政学。", dict(start="前缀", end="。", level="国家级", year=2019,
                                     expect=1, skip_dept=True),
       "测试校/claim0", ["经济学", "财政学"])] == ["财政学"],
   "院系名伪命中剔除（经济学院 ≠ 经济学）")
_s2 = next(s for s in fcmp2.SCHOOLS if s["school"] == "浙江大学")
_bad = dict(_s2["claims"][0], expect={"国家级": 37})
try:
    fcmp2.parse_school(dict(_s2, claims=[_bad]), _major_names)
    ok(False, "P2 正文/表格锚点不符时必须拒收整校")
except SystemExit:
    ok(True, "P2 锚点不符时拒收整校（不静默写入）")

# ---- 1d. P3 附件型 5 校（PDF/docx/zip/xlsx/HTML 汇总表）----
_p3_reg_path = ROOT / "data" / "registry" / "first_class_major_school_sources_p3.json"
_p3_reg = json.loads(_p3_reg_path.read_text(encoding="utf-8")) if _p3_reg_path.exists() else {}
_p3_counts = {s["school"]: s["counts"] for s in _p3_reg.get("schools", [])}
_exp_p3 = {
    "上海海关学院": {"国家级": 1, "省级": 2},
    "东北师范大学": {"国家级": 46, "省级": 12},
    "暨南大学": {"国家级": 52, "省级": 34},
    "江南大学": {"国家级": 37, "省级": 18},
    "海南大学": {"国家级": 45, "省级": 18},
}
p3_total = {"国家级": 0, "省级": 0}
for school, parser in fcmp3.PARSERS.items():
    for f in fcmp3.FILES[school]:
        ok((fcmp3.RAW / f).exists(), f"P3 原始附件存在：{f}")
    entries, meta = parser(_major_names)
    deduped = fcmp3.dedup(entries)
    got = {lv: sum(1 for e in deduped if e["level"] == lv) for lv in fcmp3.LEVELS}
    exp = _p3_counts.get(school, _exp_p3[school])
    ok(got == exp, f"P3 {school} 条数=校方口径（{got} vs {exp}）")
    ok(got == _exp_p3[school], f"P3 {school} 与硬编码锚点一致（防 registry 漂移）")
    ok(len(deduped) == len(entries), f"P3 {school} 无重复条目")
    ok(all(e["major_name"] in _major_names for e in deduped),
       f"P3 {school} 专业名 100% 精确命中 core_major")
    ok(all(e["batch_year"] in fcmp3.VALID_YEARS for e in deduped),
       f"P3 {school} 年度取值合法")
    ok(school in _alias, f"P3 {school} 校名精确命中 core_school")
    for lv in p3_total:
        p3_total[lv] += got[lv]
ok(p3_total == {"国家级": 181, "省级": 84},
   f"P3 5 校合计 265 条 = 国家级 181 + 省级 84（实得 {p3_total}）")
# 东北师大省级列错位：靠专业名命中选列，不能把学院名当专业
_ok = fcmp3.parse_nenu(_major_names)[0]
ok(all(e["major_name"] in {"学前教育", "哲学", "图书馆学", "行政管理", "人力资源管理",
                            "电子信息科学与技术", "地理信息科学", "国际政治", "市场营销",
                            "视觉传达设计", "武术与民族传统体育", "播音与主持艺术"}
       for e in _ok if e["level"] == "省级"),
   "东北师大省级行学院/专业列错位已按专业名命中纠正")
# 暨南组合行拆分：2021 国家级 21 与 zip 附件一致（parse_jinan 内部已强校验）
_jn = fcmp3.parse_jinan(_major_names)[0]
ok(sum(1 for e in _jn if e["batch_year"] == 2021 and e["level"] == "国家级") == 21,
   "暨南 2021 国家级 21 与 zip 附件1逐项相等")
# 江南品牌专业剔除：一流本科专业表恰 55 条（37 国 + 18 省），
# 同页 5 张江苏品牌专业表行数远多于此，55 锚点即证明未混入
_jn2 = fcmp3.parse_jiangnan(_major_names)[0]
ok(len(_jn2) == 55
   and sum(1 for e in _jn2 if e["level"] == "国家级") == 37
   and sum(1 for e in _jn2 if e["level"] == "省级") == 18,
   "江南只收一流本科专业 55 条（37 国 + 18 省），江苏品牌专业项目未混入")

# ---- 1e. P4 边界校 4 所正文锚点 + 2 所拒收 ----
_exp_p4 = {
    "中国民航大学": {"国家级": 6, "省级": 11},
    "中国矿业大学(北京)": {"国家级": 6, "省级": 4},
    "中央美术学院": {"国家级": 16, "省级": 6},
    "中国人民公安大学": {"国家级": 4, "省级": 3},
}
p4_total = {"国家级": 0, "省级": 0}
for spec in fcmp4.SCHOOLS:
    school = spec["school"]
    for pg in spec["pages"]:
        ok((fcmp4.RAW / pg["file"]).exists(), f"P4 原始页面存在：{pg['file']}")
    entries, _meta = fcmp4.parse_school(spec, _major_names)
    deduped = fcmp4.dedup(entries)
    got = {lv: sum(1 for e in deduped if e["level"] == lv) for lv in fcmp4.LEVELS}
    ok(got == _exp_p4[school], f"P4 {school} 条数=校方口径（{got} vs {_exp_p4[school]}）")
    ok(len(deduped) == len(entries), f"P4 {school} 无重复条目")
    ok(all(e["major_name"] in _major_names for e in deduped),
       f"P4 {school} 专业名 100% 精确命中 core_major")
    ok(all(e["batch_year"] in fcmp4.VALID_YEARS for e in deduped),
       f"P4 {school} 年度取值合法")
    ok(school in _alias, f"P4 {school} 校名精确命中 core_school")
    for lv in p4_total:
        p4_total[lv] += got[lv]
ok(p4_total == {"国家级": 32, "省级": 24},
   f"P4 4 校合计 56 条 = 国家级 32 + 省级 24（实得 {p4_total}）")
ok(len(fcmp4.REJECTED) == 2 and
   {r["school"] for r in fcmp4.REJECTED} == {"大连海事大学", "北京电子科技学院"},
   "P4 如实拒收 2 校（大连海事大学仅总数无名单、北京电子科技学院校网超时）")
# P4 正文锚点不符必须拒收整校
_bad4 = dict(fcmp4.SCHOOLS[0])
_bad4["pages"] = [dict(fcmp4.SCHOOLS[0]["pages"][0],
                       claims=[dict(start=r"(?=通信工程、飞行技术)", end=r"2个专业入选国家级",
                                    level="国家级", year=2020, expect=99)])]
try:
    fcmp4.parse_school(_bad4, _major_names)
    ok(False, "P4 正文锚点不符时必须拒收整校")
except SystemExit:
    ok(True, "P4 锚点不符时拒收整校（不静默写入）")

# ---- 1f. P5 R1 数量新闻试点 4 校（名单图片判读 + 序号连续 + 总数锚点）----
_exp_p5 = {
    "电子科技大学": {"国家级": 8, "省级": 9},
    "中央民族大学": {"国家级": 32, "省级": 19},
    "四川大学": {"国家级": 93, "省级": 0},
    "华东师范大学": {"国家级": 58, "省级": 0},
}
p5_total = {"国家级": 0, "省级": 0}
for spec in fcmp5.SCHOOLS:
    school = spec["school"]
    for img in spec["images"]:
        ok((fcmp5.RAW / img).exists(), f"P5 名单图片留档存在：{img}")
    fcmp5.check_seq(spec)
    ok(True, f"P5 {school} 序号连续校验通过")
    entries = spec["entries"]
    got = {lv: sum(1 for e in entries if e["level"] == lv) for lv in fcmp5.LEVELS}
    ok(got == _exp_p5[school], f"P5 {school} 条数=校方口径（{got} vs {_exp_p5[school]}）")
    ok(all(e["major_name"] in _major_names for e in entries),
       f"P5 {school} 专业名 100% 精确命中 core_major")
    ok(all(e["batch_year"] in fcmp5.VALID_YEARS for e in entries),
       f"P5 {school} 年度取值合法")
    ok(school in _alias, f"P5 {school} 校名精确命中 core_school")
    for lv in p5_total:
        p5_total[lv] += got[lv]
ok(p5_total == {"国家级": 191, "省级": 28},
   f"P5 4 校合计 219 条 = 国家级 191 + 省级 28（实得 {p5_total}）")
ok(len(fcmp5.REJECTED) == 2 and
   {r["school"] for r in fcmp5.REJECTED} == {"华东理工大学", "北京邮电大学"},
   "P5 如实拒收 2 校（华东理工仅总数无名单、北邮 412 反爬）")
# 中央民大剔除「省级重点」：不得把第 33 行民族学省级重点混入
ok(not any(e["major_name"] == "民族学" and e["level"] == "省级"
           for e in next(s for s in fcmp5.SCHOOLS if s["school"] == "中央民族大学")["entries"]),
   "P5 中央民大「省级重点」已剔除，不混入双万计划省级")

# ---- 2. 落库表约束 ----
con = sqlite3.connect(DB)
has = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                  "AND name='ref_first_class_major'").fetchone()
ok(bool(has), "ref_first_class_major 表存在")
if has:
    cols = {r[1] for r in con.execute("PRAGMA table_info(ref_first_class_major)")}
    ok({"official_school_name", "school_id", "major_name", "major_id", "level",
        "batch_year", "province", "match_status", "doc_no", "source_url"} <= cols,
       "关键列齐全")

    sid = con.execute("SELECT school_id FROM core_school LIMIT 1").fetchone()[0]
    for label, sql in [
        ("level 非法", "INSERT INTO ref_first_class_major "
                    "(official_school_name, major_name, level, batch_year, province, "
                    "match_status, doc_no, source_url) "
                    "VALUES ('测试校','测试专业','校级',2099,'测试省','unmatched','x','https://example.com')"),
        ("match_status 非法", "INSERT INTO ref_first_class_major "
                            "(official_school_name, major_name, level, batch_year, province, "
                            "match_status, doc_no, source_url) "
                            "VALUES ('测试校','测试专业','国家级',2099,'测试省','ok','x','https://example.com')"),
    ]:
        con.execute("SAVEPOINT t")
        try:
            con.execute(sql)
            ok(False, f"CHECK 必须拒绝 {label}")
        except sqlite3.IntegrityError:
            ok(True, f"CHECK 拒绝 {label}")
        finally:
            con.execute("ROLLBACK TO t")
            con.execute("RELEASE t")

    # 幂等键：同校同专业同级别同年不可重复
    con.execute("SAVEPOINT t")
    try:
        vals = ("测试校", "测试专业", "国家级", 2099, "测试省", "unmatched", "x", "https://example.com")
        ins = ("INSERT INTO ref_first_class_major "
               "(official_school_name, major_name, level, batch_year, province, "
               "match_status, doc_no, source_url) VALUES (?,?,?,?,?,?,?,?)")
        con.execute(ins, vals)
        con.execute(ins, vals)
        ok(False, "UNIQUE(校,专业,级别,年度) 必须拒绝重复")
    except sqlite3.IntegrityError:
        ok(True, "UNIQUE 键拒绝重复")
    finally:
        con.execute("ROLLBACK TO t")
        con.execute("RELEASE t")

    # ---- 3. 实际数据分布与引用完整性 ----
    ok(con.execute("SELECT COUNT(*) FROM ref_first_class_major").fetchone()[0] == 3809,
       "总行数 3809（省级附件 1899 + 高校自公布 1910）")
    kinds = dict(con.execute(
        "SELECT source_kind, COUNT(*) FROM ref_first_class_major GROUP BY 1").fetchall())
    ok(kinds == {"省级附件": 1899, "高校自公布": 1910},
       f"来源分类计数（{kinds}）")
    dist = {(y, l): n for y, l, n in con.execute(
        "SELECT batch_year, level, COUNT(*) FROM ref_first_class_major GROUP BY 1,2")}
    ok(dist == {(0, "国家级"): 143, (0, "省级"): 79,
                (2019, "国家级"): 722, (2019, "省级"): 795,
                (2020, "国家级"): 570, (2020, "省级"): 343,
                (2021, "国家级"): 634, (2021, "省级"): 523},
       f"年度×级别分布与锚点一致（{dist}）")
    prov_dist = {(y, l): n for y, l, n in con.execute(
        "SELECT batch_year, level, COUNT(*) FROM ref_first_class_major "
        "WHERE source_kind='省级附件' GROUP BY 1,2")}
    ok(prov_dist == {(2019, "国家级"): 247, (2019, "省级"): 731,
                     (2020, "国家级"): 110, (2020, "省级"): 222,
                     (2021, "国家级"): 208, (2021, "省级"): 381},
       f"省级附件年度×级别分布与官方附件一致（{prov_dist}）")
    ok(con.execute("SELECT COUNT(*) FROM ref_first_class_major "
                   "WHERE batch_year=0").fetchone()[0] == 222,
       "校方累计表未标注年度 222 条（batch_year=0，不推算）")
    ok(con.execute("SELECT COUNT(DISTINCT school_id) FROM ref_first_class_major "
                   "WHERE source_kind='高校自公布' AND school_id IS NOT NULL").fetchone()[0] == 58,
       "高校自公布命中 58 所高校（部属/部省合建 56：P1 18 + P2 25 + P3 5 + P4 4 + P5 4；"
       "浙江省属 ZJ 2：浙江工商大学 + 丽水学院）")
    # ZJ 专项：浙江工商大学（教育部通知分送 PDF 三份）+ 丽水学院（教务处两张表）
    zj = dict(con.execute(
        "SELECT official_school_name, COUNT(*) FROM ref_first_class_major "
        "WHERE province='浙江省' AND source_kind='高校自公布' GROUP BY 1").fetchall())
    ok(zj == {"浙江工商大学": 57, "丽水学院": 11},
       f"浙江校方自公布 2 校 68 条（{zj}）")
    zjgsu = dict(con.execute(
        "SELECT level, COUNT(*) FROM ref_first_class_major "
        "WHERE official_school_name='浙江工商大学' GROUP BY 1").fetchall())
    ok(zjgsu == {"国家级": 32, "省级": 25},
       f"浙江工商大学 国家级 32（累计口径）/ 省级 25（年度口径，现役 12）一致（{zjgsu}）")
    zjlsu = dict(con.execute(
        "SELECT level, COUNT(*) FROM ref_first_class_major "
        "WHERE official_school_name='丽水学院' GROUP BY 1").fetchall())
    ok(zjlsu == {"国家级": 2, "省级": 9},
       f"丽水学院 国家级 2 / 省级 9 与教务处两张表一致（{zjlsu}）")
    # 河北 2021：省属 93/227 + 河北大学（部省合建，名单直发本校）17/12 = 通知正文 110/239
    hb = con.execute(
        "SELECT level, COUNT(*) FROM ref_first_class_major WHERE province='河北省' "
        "AND batch_year=2021 GROUP BY 1").fetchall()
    ok(dict(hb) == {"国家级": 110, "省级": 239},
       f"河北 2021 合计 110/239 与冀教高函〔2022〕41号正文一致（{dict(hb)}）")
    ok(con.execute("SELECT COUNT(DISTINCT school_id) FROM ref_first_class_major "
                   "WHERE province='河北省' AND school_id IS NOT NULL").fetchone()[0] == 47,
       "河北 2021 命中 47 所高校")
    ok(con.execute("SELECT COUNT(*) FROM ref_first_class_major "
                   "WHERE province='河北省' AND major_id IS NULL").fetchone()[0] == 0,
       "河北 2021 专业名 100% 精确命中 core_major")
    # 山东 2019：教育部附件 1/2「（山东省）」页 157/478；省级 473（省属）+ 哈工大威海 5 = 478
    sd = con.execute(
        "SELECT level, COUNT(*) FROM ref_first_class_major WHERE province='山东省' "
        "AND batch_year=2019 GROUP BY 1").fetchall()
    ok(dict(sd) == {"国家级": 157, "省级": 478},
       f"山东 2019 合计 157/478 与教育部附件 1/2 原文一致（{dict(sd)}）")
    ok(con.execute("SELECT COUNT(DISTINCT school_id) FROM ref_first_class_major "
                   "WHERE province='山东省' AND school_id IS NOT NULL").fetchone()[0] == 56,
       "山东 2019 命中 56 所高校（59 个校名，3 个已转设独立学院旧名留 unmatched 不猜）")
    ok(con.execute("SELECT COUNT(*) FROM ref_first_class_major "
                   "WHERE province='山东省' AND major_id IS NULL").fetchone()[0] == 0,
       "山东 2019 专业名 100% 精确命中 core_major")
    ok(con.execute("SELECT COUNT(*) FROM ref_first_class_major "
                   "WHERE official_school_name='哈尔滨工业大学(威海)'").fetchone()[0] == 5,
       "哈工大威海 5 行按备注「威海校区」挂校区校名 SX00017，未挂到本部")
    ok(con.execute("SELECT COUNT(*) FROM ref_first_class_major "
                   "WHERE official_school_name='哈尔滨工业大学' AND batch_year=2019 "
                   "AND province='山东省'").fetchone()[0] == 0,
       "山东页不得出现本部「哈尔滨工业大学」行（避免校区专业错挂本部）")
    ok(con.execute(
        "SELECT COUNT(*) FROM ref_first_class_major f "
        "LEFT JOIN core_school s ON s.school_id=f.school_id "
        "WHERE f.school_id IS NOT NULL AND s.school_id IS NULL").fetchone()[0] == 0,
       "已挂 school_id 全部真实存在")
    ok(con.execute(
        "SELECT COUNT(*) FROM ref_first_class_major f "
        "LEFT JOIN core_major m ON m.major_id=f.major_id "
        "WHERE f.major_id IS NOT NULL AND m.major_id IS NULL").fetchone()[0] == 0,
       "已挂 major_id 全部真实存在")
    ok(con.execute(
        "SELECT COUNT(*) FROM ref_first_class_major "
        "WHERE (match_status='matched' AND school_id IS NULL) "
        "OR (match_status='unmatched' AND school_id IS NOT NULL)").fetchone()[0] == 0,
       "match_status 与 school_id 一致")
    ok(con.execute("SELECT COUNT(DISTINCT school_id) FROM ref_first_class_major "
                   "WHERE province='安徽省' AND school_id IS NOT NULL").fetchone()[0] == 44,
       "安徽命中 44 所省属本科高校（与省厅口径一致）")
    ok(con.execute("SELECT COUNT(DISTINCT school_id) FROM ref_first_class_major "
                   "WHERE school_id IS NOT NULL").fetchone()[0] == 204,
       "合计命中 204 所高校（省级附件 147 + 校方自公布 58，河北大学在两条路径中交叉去重）")
    ok(con.execute("SELECT COUNT(*) FROM ref_first_class_major "
                   "WHERE official_school_name IN "
                   "('大连海事大学','北京电子科技学院','华东理工大学','北京邮电大学')").fetchone()[0] == 0,
       "P4/P5 拒收的 4 校库内无行（缺就是缺、不推算）")
    hbu = dict(con.execute(
        "SELECT source_kind, COUNT(*) FROM ref_first_class_major "
        "WHERE official_school_name='河北大学' GROUP BY 1").fetchall())
    ok(hbu == {"省级附件": 29, "高校自公布": 24},
       f"河北大学：2021 年 17/12 来自省级附件 + 2019/2020 国家级 24 来自校方页（{hbu}）")
    ok(con.execute("SELECT COUNT(*) FROM ref_first_class_major "
                   "WHERE major_id IS NULL").fetchone()[0] == 0,
       "专业名 100% 精确命中 core_major")

    # ---- 4. 专业重名选取规则 ----
    row = con.execute(
        "SELECT major_id FROM ref_first_class_major WHERE major_name='计算机科学与技术' "
        "AND school_id IS NOT NULL LIMIT 1").fetchone()
    if row:
        expect_mid = con.execute(
            "SELECT major_id FROM core_major WHERE name='计算机科学与技术' "
            "ORDER BY coalesce(program_count,0) DESC, major_id ASC LIMIT 1").fetchone()[0]
        ok(row[0] == expect_mid,
           f"重名专业取 program_count 最大者（{row[0]} vs {expect_mid}）")

    # ---- 5. 转设独立学院只能 unmatched ----
    unmatched = {r[0] for r in con.execute(
        "SELECT DISTINCT official_school_name FROM ref_first_class_major "
        "WHERE match_status='unmatched'")}
    ok(unmatched == {"安徽农业大学经济技术学院", "安徽建筑大学城市建设学院",
                     "安徽财经大学商学院", "淮北师范大学信息学院",
                     "中国石油大学胜利学院", "烟台大学文经学院", "青岛理工大学琴岛学院"},
       f"未命中校名恰为 7 所转设独立学院旧名（实得 {sorted(unmatched)}）")
    # 绝不能挂到母体高校：未命中行 school_id 必须为 NULL
    ok(con.execute(
        "SELECT COUNT(*) FROM ref_first_class_major "
        "WHERE match_status='unmatched' AND school_id IS NOT NULL").fetchone()[0] == 0,
       "独立学院未命中行 school_id 为 NULL（不按前缀挂母体）")
con.close()

print(f"test_first_class_major: PASS {ok_count} / FAIL {fail_count}")
sys.exit(1 if fail_count else 0)
