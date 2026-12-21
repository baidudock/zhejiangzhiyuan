#!/usr/bin/env python3
"""一流本科专业建设点（教育部「双万计划」官方名单）回归。

守五件事：
  1. 附件解析：xlsx 两 sheet / pdf 通知附件，表头定位、条数锚点（省厅口径）必须对上，结构变了就拒收；
  2. 落库表 CHECK / UNIQUE 约束：级别只能是 国家级/省级，匹配状态只能是 matched/unmatched；
  3. 校名/专业名两级精确命中：已挂 school_id/major_id 必须真实存在，未命中留 NULL；
  4. 专业名重名时的选取规则确定可复现（program_count 最大，再按 major_id 升序）；
  5. 4 所已转设独立学院只能 unmatched —— 绝不允许按前缀挂到母体高校上。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "etl"))
import first_class_major_import as fcm  # noqa: E402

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
    ok(con.execute("SELECT COUNT(*) FROM ref_first_class_major").fetchone()[0] == 1264,
       "总行数 1264")
    dist = {(y, l): n for y, l, n in con.execute(
        "SELECT batch_year, level, COUNT(*) FROM ref_first_class_major GROUP BY 1,2")}
    ok(dist == {(2019, "国家级"): 90, (2019, "省级"): 253,
                (2020, "国家级"): 110, (2020, "省级"): 222,
                (2021, "国家级"): 208, (2021, "省级"): 381},
       f"年度×级别分布与官方附件一致（{dist}）")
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
                   "WHERE school_id IS NOT NULL").fetchone()[0] == 91,
       "两省合计命中 91 所高校（44 + 47）")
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
                     "安徽财经大学商学院", "淮北师范大学信息学院"},
       f"未命中校名恰为 4 所转设独立学院（实得 {sorted(unmatched)}）")
    # 绝不能挂到母体高校：未命中行 school_id 必须为 NULL
    ok(con.execute(
        "SELECT COUNT(*) FROM ref_first_class_major "
        "WHERE match_status='unmatched' AND school_id IS NOT NULL").fetchone()[0] == 0,
       "独立学院未命中行 school_id 为 NULL（不按前缀挂母体）")
con.close()

print(f"test_first_class_major: PASS {ok_count} / FAIL {fail_count}")
sys.exit(1 if fail_count else 0)
