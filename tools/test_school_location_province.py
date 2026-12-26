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

    print(f"\nPASS {PASS} / FAIL {FAIL}")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
