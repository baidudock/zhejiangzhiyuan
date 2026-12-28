#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""`school_location` 省份抽取与回填口径回归测试（纯函数 + 内存库，不写活库）。

守住 2026-12-26 修掉的四类真实 bug：
  1. 路名里的省份字串被误抽为省（「贺兰山西路」→山西、「菱湖南路」→湖南、
     「中山西路」→山西、「长江西路」→江西、「宁夏路」→宁夏）；
  2. 无后缀裸省（「宁夏银川」「校址浙江杭州」）因缺「省/自治区」后缀漏配，
     退而命中路名或校名前缀；
  3. 校名前缀省份压过真实校址（「北京航空航天大学…校址浙江杭州」曾抽成北京）；
  4. `school_location_backfill` 把 `core_school.province`（城市名「北京市」「杭州市」）
     原样写进 `school_location.province`（应存省份短名「北京」「浙江」）。
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "etl"))

from etl.school_fee_range import extract_location  # noqa: E402
from etl import city_province  # noqa: E402
import school_location_backfill as backfill  # noqa: E402
import school_location_province_fix_apply as fix_apply  # noqa: E402
import school_location_class_c_fix_apply as c_fix  # noqa: E402
import school_location_city_fill_apply as city_fix  # noqa: E402
from audit_school_location_fix_dryrun import build_plan  # noqa: E402

PASS = 0
FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {label}")
    else:
        FAIL += 1
        print(f"  FAIL  {label}")


def main() -> int:
    # 1. 路名污染：开头无合法省名时，路名里的省份字串绝不落 province
    for raw, bad_p in [
        ("安庆市菱湖南路 128 号", "湖南"),
        ("合肥市蜀山区长江西路888号", "江西"),
        ("青岛市市南区宁夏路308号", "宁夏"),
        ("镇江市学府路301号(校本部)，中山西路63号（中山校区）", "山西"),
        ("三门峡市崤山西路42号", "山西"),
        ("岳阳市南湖新区赶山西路28号", "山西"),
        ("石家庄市桥西区中山西路901号（西王校区）", "山西"),
        ("郑州市郑东新区龙子湖北路22号", "湖北"),
    ]:
        prov, city, _, _ = extract_location(raw)
        ok(prov != bad_p and prov is None, f"路名不误抽省：{raw[:22]}… → province={prov!r}（非 {bad_p}）")

    # 2. 无后缀裸省 + 后接本市城市：正确识别省并提到市，不被后段路名带偏
    prov, city, _, _ = extract_location("宁夏银川市西夏区贺兰山西路489号")
    ok(prov == "宁夏" and city == "银川市", f"宁夏银川+贺兰山西路 → {prov}/{city}（原误抽山西/city 丢空）")
    prov, city, _, _ = extract_location("宁夏回族自治区银川市西夏区贺兰山西路686号")
    ok(prov == "宁夏" and city == "银川市", f"宁夏回族自治区全称+贺兰山西路 → {prov}/{city}")

    # 3. 城市内的省名路名不影响正确省、市（后缀匹配或前缀城市校验优先）
    for raw, ep, ec in [
        ("浙江省杭州市西湖区中山西路1号", "浙江", "杭州市"),
        ("安徽省芜湖市镜湖区中山西路88号", "安徽", "芜湖市"),
        ("新疆乌鲁木齐市北京中路449号", "新疆", "乌鲁木齐市"),
        ("新疆昌吉市北京北路77号", "新疆", "昌吉市"),
    ]:
        p, c, _, _ = extract_location(raw)
        ok(p == ep and c == ec, f"真省+省名路名：{raw[:16]}… → {p}/{c}（期望 {ep}/{ec}）")

    # 4. 校名前缀省份 vs 真实校址
    p, _, _, _ = extract_location("北京航空航天大学中法航空学院，校址浙江杭州余杭")
    ok(p == "浙江", f"校名「北京」不压校址「浙江」：province={p!r}")
    p, _, _, _ = extract_location("山东科技职业大学招生就业处邮政编码：261053联系电话：0536-8187758")
    ok(p is None, f"纯校名+招生就业处无地址省，不把校名「山东」当省：province={p!r}")

    # 5. 常规标准地址不回归
    for raw, ep in [
        ("河北农业大学（河北省保定市）", "河北"),
        ("广西壮族自治区南宁市大学东路101号", "广西"),
        ("北京市海淀区中关村大街", "北京"),
        ("上海浦东新区张江路", "上海"),
        ("江苏省南京市浦口区石佛三宫48号", "江苏"),
        ("西藏自治区拉萨市城关区", "西藏"),
    ]:
        p, c, _, _ = extract_location(raw)
        ok(p == ep, f"常规地址 {raw[:12]}… → 省={p!r} 市={c!r}")

    # 6. city_province 裸省消歧纯函数
    ok(city_province.starts_with_city_of("浙江", "杭州市滨江区")
       and not city_province.starts_with_city_of("山西", "路489号")
       and not city_province.starts_with_city_of("广西", "路12号"),
       "starts_with_city_of 只认本省城市前缀")

    # 7. backfill 写入 school_location.province 必须是省份短名，不能是城市名
    con = sqlite3.connect(":memory:")
    con.executescript(
        """
        CREATE TABLE core_school (school_id TEXT PRIMARY KEY, name TEXT, province TEXT, city TEXT, province_std TEXT);
        CREATE TABLE core_program (program_id TEXT PRIMARY KEY, school_id TEXT, year INTEGER);
        CREATE TABLE school_location (school_id TEXT, year INTEGER, province TEXT, city TEXT, campus_name TEXT, raw TEXT);
        INSERT INTO core_school VALUES ('S1', '浙江大学城市学院测试', '杭州市', '杭州市', '浙江省');
        INSERT INTO core_school VALUES ('S2', '北京测试学院', '北京市', '北京市', '北京市');
        INSERT INTO core_school VALUES ('S3', '无省有市测试校', NULL, '拉萨市', '西藏自治区');
        INSERT INTO core_school VALUES ('S4', '哈工大威海类办学省优先校', '哈尔滨市', '哈尔滨市', '山东省');
        INSERT INTO core_program VALUES ('P4', 'S4', 2026);
        INSERT INTO core_program VALUES ('P1', 'S1', 2026), ('P2', 'S2', 2026), ('P3', 'S3', 2026);
        """
    )
    plan = backfill.plan(con, 2026)
    provs = {r["school_id"]: r["province"] for r in plan["todo"]}
    ok(provs.get("S1") == "浙江" and provs.get("S2") == "北京"
       and provs.get("S3") == "西藏" and provs.get("S4") == "山东",
       f"school_location_backfill 省份短名化且 province_std 办学省优先：{provs}")
    con.close()

    # 8. 城市抽取清洗：自治州/地区残留、正文「由上海市」误匹配、省名前缀、港澳市即省
    p, c, _, _ = extract_location(
        "金河 校区：新疆巴音郭楞蒙古自治州库尔勒经济技术开发区金河路360号 "
        "鸿雁 校区： 新疆巴音郭楞蒙古自治州 库尔勒市鸿雁新区 北京 路89号")
    ok(p == "新疆" and c == "库尔勒市", f"自治州后城市不残留「州」：{p}/{c}（期望 新疆/库尔勒市）")
    p, c, _, _ = extract_location(
        "新疆喀什地区莎车县浦东大道38号 （八）学院基本概况：喀什理工职业技术学院是经自治区人民政府批复、"
        "教育部备案，由 上海 市全方位对口帮扶援建的公办全日制普通高")
    ok(p == "新疆" and c == "喀什地区", f"正文「由上海市」不当城市，用地区兜底：{p}/{c}（期望 新疆/喀什地区）")
    p, c, _, _ = extract_location("新疆伊宁市解放西路448号 邮编：835000")
    ok(c == "伊宁市", f"城市不夹带省名前缀：city={c!r}（期望 伊宁市）")
    p, c, _, _ = extract_location("校名含「香港」：香港珠海学院位于中国香港")
    ok(p == "香港" and c == "香港", f"港澳「市即省」：{p}/{c}（期望 香港/香港）")

    # 9. 定向写库脚本：只动 A+B、C 类原样；旧值不匹配（并发改动）拒绝更新
    def mini_db():
        c2 = sqlite3.connect(":memory:")
        c2.executescript(
            """
            CREATE TABLE core_school (school_id TEXT PRIMARY KEY, name TEXT, province_std TEXT);
            CREATE TABLE school_location (school_id TEXT, year INTEGER, province TEXT, city TEXT,
                                          campus_name TEXT, raw TEXT, PRIMARY KEY (school_id, year));
            INSERT INTO core_school VALUES ('SA', '天津测试校', '天津市');
            INSERT INTO core_school VALUES ('SB', '北京测试校', '北京市');
            INSERT INTO core_school VALUES ('SC', '浙江人工核定校', '浙江省');
            INSERT INTO school_location VALUES
              ('SA', 2026, '河北', NULL, NULL,
               '学院共有5个校区：河东区真理道27号(主校区）、 河北 区幸福道39号'),
              ('SB', 2026, '北京市', '北京市', NULL, '校级校址（教育部学校标识码名录，未区分校区）'),
              ('SC', 2026, '浙江', '金华市', NULL, '校名含「浙江」「金华职业技术学院教学点」；同校 SX00004 已录金华市');
            """
        )
        return c2

    c2 = mini_db()
    plan2 = build_plan(c2)
    ok(len(plan2["cat_a_high"]) == 1 and len(plan2["cat_b"]) == 1 and len(plan2["cat_a_review"]) == 1,
       f"迷你库计划分类：A={len(plan2['cat_a_high'])} B={len(plan2['cat_b'])} C={len(plan2['cat_a_review'])}")
    c2.execute("BEGIN IMMEDIATE")
    bad2 = fix_apply.apply(c2, plan2)
    c2.commit()
    rows2 = {r[0]: (r[1], r[2]) for r in c2.execute("SELECT school_id, province, city FROM school_location")}
    ok(not bad2 and rows2["SA"] == ("天津", "天津") and rows2["SB"] == ("北京", "北京市")
       and rows2["SC"] == ("浙江", "金华市"),
       f"定向 UPDATE 只改 A+B、C 类原样：{rows2}")
    ok(not fix_apply.non_short_province_rows(c2), "写后省份全部为短名")
    c2.close()

    c3 = mini_db()
    plan3 = build_plan(c3)
    c3.execute("UPDATE school_location SET province='山西' WHERE school_id='SA'")  # 模拟并发改动
    c3.commit()
    c3.execute("BEGIN IMMEDIATE")
    bad3 = fix_apply.apply(c3, plan3)
    c3.rollback()
    ok(bool(bad3) and c3.execute("SELECT province FROM school_location WHERE school_id='SB'").fetchone()[0] == '北京市',
       f"旧值不匹配拒绝更新并整体回滚：{bad3[:1]}")
    c3.close()

    # 10. C 类待复核行逐条核对后的定向补全：只挑「原省正确仅缺 city / 省空+city 带前缀」，
    #     排除「福州地区」这类非行政区地名与保留行（原值正确、新抽取为空）
    plan_c = {"cat_a_review": [
        {"school_id": "S1", "year": 2026, "old_province": "吉林", "old_city": None,
         "new_province": None, "new_city": "长春市", "truth_short": "吉林", "raw": ""},
        {"school_id": "S2", "year": 2026, "old_province": "福建", "old_city": None,
         "new_province": "福建", "new_city": "福州地区", "truth_short": "福建", "raw": ""},
        {"school_id": "S3", "year": 2026, "old_province": "北京", "old_city": "北京",
         "new_province": None, "new_city": None, "truth_short": "北京", "raw": ""},
        {"school_id": "S4", "year": 2026, "old_province": None, "old_city": "州阿图什市",
         "new_province": None, "new_city": "阿图什市", "truth_short": "新疆", "raw": ""},
        {"school_id": "S5", "year": 2026, "old_province": "上海", "old_city": None,
         "new_province": "上海", "new_city": "上海", "truth_short": "上海", "raw": ""},
    ]}
    fixes = c_fix.select_c_fix(plan_c)
    kinds = {f["school_id"]: (f["fix_province"], f["fix_city"], f["fix_kind"]) for f in fixes}
    ok(set(kinds) == {"S1", "S4", "S5"} and kinds["S1"] == ("吉林", "长春市", "city")
       and kinds["S4"] == ("新疆", "阿图什市", "province+city")
       and kinds["S5"] == ("上海", "上海", "city"),
       f"C 类只挑可补全行、排除「福州地区」与保留行：{kinds}")

    c4 = sqlite3.connect(":memory:")
    c4.executescript(
        """
        CREATE TABLE school_location (school_id TEXT, year INTEGER, province TEXT, city TEXT,
                                      campus_name TEXT, raw TEXT, PRIMARY KEY (school_id, year));
        INSERT INTO school_location VALUES ('S1', 2026, '吉林', NULL, NULL, '长春市自由大路695号');
        INSERT INTO school_location VALUES ('S2', 2026, '福建', NULL, NULL, '福建省福州地区大学新校区溪源宫路2号');
        INSERT INTO school_location VALUES ('S4', 2026, NULL, '州阿图什市', NULL, '克孜勒苏柯尔克孜自治州阿图什市轻工业园');
        """
    )
    fixes4 = [f for f in fixes if f["school_id"] in ("S1", "S4")]
    keep_keys = {("S1", 2026), ("S4", 2026)}
    fp_before = c_fix.keep_fingerprint(c4, keep_keys)
    c4.execute("BEGIN IMMEDIATE")
    bad4 = c_fix.apply(c4, fixes4)
    c4.commit()
    rows4 = {r[0]: (r[1], r[2]) for r in c4.execute("SELECT school_id, province, city FROM school_location")}
    ok(not bad4 and rows4["S1"] == ("吉林", "长春市") and rows4["S4"] == ("新疆", "阿图什市")
       and rows4["S2"] == ("福建", None),
       f"C 类定向补全只动目标行、保留行原样：{rows4}")
    ok(c_fix.keep_fingerprint(c4, keep_keys) == fp_before, "保留行指纹写前写后一致")
    c4.execute("UPDATE school_location SET city='福州市' WHERE school_id='S2'")
    c4.commit()
    ok(c_fix.keep_fingerprint(c4, keep_keys) != fp_before, "非目标行变化会改变保留行指纹（可被校验捕获）")
    c4.execute("BEGIN IMMEDIATE")
    bad5 = c_fix.apply(c4, fixes4)  # 已应用过，旧值不再匹配 → 拒绝
    c4.rollback()
    ok(bool(bad5), f"旧值不匹配时拒绝重复更新：{bad5[:1]}")
    c4.close()

    # 11. C 类缺 city 12 行受保护补全：只 UPDATE city、旧值乐观并发、其余行指纹不变、人工留空行不动
    c5 = sqlite3.connect(":memory:")
    c5.executescript(
        """
        CREATE TABLE school_location (school_id TEXT, year INTEGER, province TEXT, city TEXT,
                                      campus_name TEXT, raw TEXT, PRIMARY KEY (school_id, year));
        INSERT INTO school_location VALUES ('A', 2026, '河北', NULL, NULL, 'raw-a');
        INSERT INTO school_location VALUES ('B', 2026, '新疆', NULL, NULL, 'raw-b');
        INSERT INTO school_location VALUES ('K', 2026, '江西', NULL, NULL, '校名含「江西」：城市未确证，留空');
        """
    )
    fixes6 = [
        {"school_id": "A", "year": 2026, "province": "河北", "city": "廊坊市"},
        {"school_id": "B", "year": 2026, "province": "新疆", "city": "巴音郭楞蒙古自治州"},
    ]
    keys6 = {("A", 2026), ("B", 2026)}
    fp6 = city_fix.keep_fingerprint(c5, keys6)
    c5.execute("BEGIN IMMEDIATE")
    bad6 = city_fix.apply(c5, fixes6)
    c5.commit()
    rows6 = {r[0]: (r[1], r[2]) for r in c5.execute("SELECT school_id, province, city FROM school_location")}
    ok(not bad6 and rows6["A"] == ("河北", "廊坊市") and rows6["B"] == ("新疆", "巴音郭楞蒙古自治州")
       and rows6["K"] == ("江西", None),
       f"C 类缺 city 只补目标行 city、人工留空行保持 NULL：{rows6}")
    ok(city_fix.keep_fingerprint(c5, keys6) == fp6, "其余行（含人工留空行）指纹写前写后一致")
    c5.execute("BEGIN IMMEDIATE")
    bad7 = city_fix.apply(c5, fixes6)  # 已应用过，city 不再为 NULL → 拒绝
    c5.rollback()
    ok(bool(bad7), f"city 已非空时拒绝重复更新：{bad7[:1]}")
    c5.execute("UPDATE school_location SET province='湖南' WHERE school_id='A'")
    c5.commit()
    c5.execute("BEGIN IMMEDIATE")
    bad8 = city_fix.apply(c5, [{"school_id": "A", "year": 2026, "province": "河北", "city": "长沙市"}])
    c5.rollback()
    ok(bool(bad8), f"省份不匹配时拒绝更新（乐观并发）：{bad8[:1]}")
    ok(len(city_fix.EXPECTED_FIX) == 11 and len(set(city_fix.EXPECTED_FIX)) == 11
       and all(c.endswith(("市", "地区")) and len(c) <= 6 for *_, c in city_fix.EXPECTED_FIX),
       "拍板清单 11 行无重复且 city 均满足 BB37（地级市/地区、≤6 字）")
    c5.close()

    # 活库只读：待补行（0 或 11）与拍板清单一致；5 行保留留空（4 SX + 1 自治州 BB37）city 仍为 NULL
    live = sqlite3.connect(f"file:{city_fix.DB}?mode=ro", uri=True)
    try:
        pending = city_fix.select_fixes(live)
        pset = {(x["school_id"], x["year"], x["province"], x["city"]) for x in pending}
        exp = set(city_fix.EXPECTED_FIX)
        ok(pset <= exp and (not pset or pset == exp),
           f"活库待补 city 行 ⊆ 拍板清单（当前 {len(pset)} 行）")
        kept = live.execute(
            "SELECT COUNT(*) FROM school_location WHERE school_id IN "
            "('SX00118','SX00119','SX00121','SX00124','S4165013094') AND city IS NOT NULL"
        ).fetchone()[0]
        ok(kept == 0, f"5 行保留留空行（4 SX + S4165013094 自治州名）city 仍为 NULL：{kept} 行被写")
        bb37 = live.execute(
            "SELECT COUNT(*) FROM school_location WHERE city IS NOT NULL AND (city = '' "
            "OR city LIKE '%省%' OR city LIKE '%治区%' OR city LIKE '%自治%' "
            "OR city LIKE '%示范%' OR city LIKE '%位于%' OR length(city) > 6)"
        ).fetchone()[0]
        ok(bb37 == 0, f"活库 school_location.city 无 BB37 违规值：{bb37} 行")
    finally:
        live.close()

    print(f"\nPASS {PASS} / FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
