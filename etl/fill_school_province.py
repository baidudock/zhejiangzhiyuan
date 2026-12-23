"""补齐 core_school / school_location 缺失省份的院校（2026-12-23）。

问题
----
`core_school` 有 101 所「SX 开头」的院校 province/city 全空，且
`school_location` 也没有它们的记录（很多是往年招生数据里出现的旧校名、
分校、民办高职、军校）。`volunteer_recommend._load_schools()` 原本用
`school_location` 兜底，但这些校连兜底都没有 → `_province_of()` 返回 ""，
**地域筛选会静默漏掉它们**。其中 22 所实际有招生单元（防灾科技学院 108 个、
东北大学秦皇岛分校 100 个、中国石油大学(北京)克拉玛依校区 78 个、
山东大学威海分校 73 个、海军军医大学 64 个……），影响是实打实的。

为什么不能猜
------------
项目铁律「不推测、不硬填」。所以每条补齐都必须有**可追溯依据**，
按可靠度分三层，命中即停：

  1. 招生章程正文地址（school_charter.local_path 的 HTML 正文）
     —— 例：海军军医大学章程「地址位上海市杨浦区翔殷路800号」。
  2. 别名 → 教育部高校名单：
     core_school_alias.alias = core_school.name
       → ref_moe_school_list.school_id（现行校）
       → ref_moe_school_list.province（教育部登记的**城市名**）
       → city_province.to_province()（行政区划口径反查省份）
     —— 覆盖 79 所旧校名，如「淮阴工学院」→ 淮阴师范学院? 不，是
        S4132011049（淮安市）→ 江苏；「嘉兴学院」→ 嘉兴市 → 浙江。
  3. 人工核实清单 VERIFIED（剩余 22 所）：每条附公开依据
     （校名自带地名 / 教育部名单 / 国防部与央广网 2025 军校组建公告 /
      学校官网），逐条可复核，绝不凭空猜。

写入口径（与库内既有口径一致，别搞两套）
------------------------------------------
  * core_school.province / city：存**城市名**（如「淮安市」「上海市」），
    与现有 core_school 的绝大多数行一致；`_norm_province` +
    `city_province.to_province` 会把它归一成省份。
  * school_location.province：存**省份**（如「江苏」「上海」「中国香港」），
    city 存城市名，raw 存可追溯依据 —— 地域筛选与家长端展示都读它。
  * 只补 province/city 为空的行，绝不覆盖已有值；幂等可重跑。

用法：
    python etl/fill_school_province.py            # 预演
    python etl/fill_school_province.py --apply    # 写入
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import city_province  # noqa: E402
from schema_guard import emergency_snapshot  # noqa: E402

DB = ROOT / "data" / "gaokao.db"

# 直辖市 / 特别行政区：教育部名单里直接是省份（不需城市反查）
_PROVINCE_NAMES = {
    "北京", "天津", "上海", "重庆", "河北", "山西", "内蒙古", "辽宁", "吉林",
    "黑龙江", "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南", "湖北",
    "湖南", "广东", "广西", "海南", "四川", "贵州", "云南", "西藏", "陕西",
    "甘肃", "青海", "宁夏", "新疆", "香港", "中国香港", "中国澳门", "中国台湾",
}

# ---------------------------------------------------------------------------
# 第 3 层：人工核实清单（前两层覆盖不到的 22 所）
#   school_id → (省份, 城市名, 依据)
#   依据全部来自公开权威信息 / 校名自带地名，逐条可复核。
# ---------------------------------------------------------------------------
VERIFIED: dict[str, tuple[str, str, str]] = {
    "SX00010": ("河北", "秦皇岛市", "校名含「秦皇岛」；教育部城市对照表：秦皇岛市属河北"),
    "SX00011": ("河北", "三河市", "防灾科技学院（应急管理部直属），校址河北廊坊三河市；与华北科技学院同址"),
    "SX00014": ("内蒙古", "包头市", "校名含「内蒙古」「包头」：内蒙古科技大学包头师范学院位于内蒙古包头"),
    "SX00033": ("山东", "威海市", "校名含「山东」「威海」：山东大学威海分校位于山东威海"),
    "SX00049": ("新疆", "克拉玛依市", "校名含「克拉玛依校区」；教育部城市对照表：克拉玛依市属新疆"),
    "SX00050": ("中国香港", "香港", "校名含「香港」：香港珠海学院位于中国香港"),
    "SX00051": ("上海", "上海市", "2025 招生章程正文：「地址位上海市杨浦区翔殷路800号」"),
    "SX00059": ("浙江", "金华市", "校名含「浙江」「金华职业技术学院教学点」；同校 SX00004 已录金华市"),
    "SX00060": ("北京", "北京市", "校名含「北京」：北京电子科技职业学院位于北京"),
    "SX00066": ("河北", "石家庄市", "校名含「河北」：河北中医学院（现河北中医药大学）位于河北石家庄"),
    "SX00081": ("安徽", "合肥市", "校名含「安徽」：安徽大学江淮学院位于安徽合肥"),
    "SX00082": ("福建", "福州市", "校名含「福建」：福建工程学院（现福建理工大学）位于福建福州"),
    "SX00110": ("浙江", "杭州市", "北京航空航天大学中法航空学院，校址浙江杭州余杭"),
    "SX00118": ("江西", "", "校名含「江西」：江西泰豪动漫职业学院（城市未确证，留空）"),
    "SX00119": ("贵州", "", "校名含「贵州」：贵州工商职业学院（城市未确证，留空）"),
    "SX00121": ("云南", "", "校名含「云南」：云南经贸外事职业学院（城市未确证，留空）"),
    "SX00123": ("吉林", "长春市", "校名含「长春」；教育部城市对照表：长春市属吉林"),
    "SX00124": ("黑龙江", "", "校名含「黑龙江」：黑龙江生物科技职业学院（城市未确证，留空）"),
    "SX00125": ("江苏", "苏州市", "校名含「苏州」；教育部城市对照表：苏州市属江苏"),
    "SX00126": ("安徽", "芜湖市", "学校官网：安徽机电职业技术学院坐落于安徽芜湖"),
    "SX90003": ("安徽", "合肥市",
                "国防部 2025-05-15 公告：陆军兵种大学以陆军装甲兵学院、陆军炮兵防空兵学院为基础组建，校本部位于安徽合肥"),
    "SX90016": ("重庆", "重庆市",
                "国防部/央广网 2025 公告：联勤保障部队工程大学以陆军勤务学院、陆军军事交通学院为基础组建，校本部驻重庆"),
}


def _to_province(city_or_prov: str) -> str:
    """教育部名单里的城市名 → 省份；已经是省份则原样返回。"""
    s = (city_or_prov or "").strip()
    if not s:
        return ""
    s2 = s[:-1] if s.endswith("市") and len(s) > 1 else s
    if s2 in _PROVINCE_NAMES or s in _PROVINCE_NAMES:
        return "中国香港" if s2 == "中国香港" or s == "中国香港" else s2
    p = city_province.to_province(s)
    if p:
        return "中国香港" if p == "香港" else p
    return ""


def _from_charter(con: sqlite3.Connection, sid: str) -> tuple[str, str, str] | None:
    """第 1 层：从招生章程 HTML 正文抽「地址」里的省份/城市。"""
    rows = con.execute(
        "SELECT local_path FROM school_charter WHERE school_id=? "
        "AND local_path IS NOT NULL ORDER BY year DESC", (sid,)).fetchall()
    for (path,) in rows:
        p = Path(path)
        if not p.is_absolute():
            p = ROOT / path
        if not p.exists():
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        text = re.sub(r"<[^>]+>", " ", text)
        text = re.sub(r"&nbsp;|\s+", " ", text)
        # 找「地址：/位于 XX省XX市」这类片段
        for m in re.finditer(r"(?:地址|坐落)[^。；]{0,40}", text):
            seg = m.group(0)
            pm = re.search(r"(北京|天津|上海|重庆|中国香港|[\u4e00-\u9fa5]{2,4}省)"
                           r"([\u4e00-\u9fa5]{2,6}市)?", seg)
            if not pm:
                continue
            raw_prov = pm.group(1)
            prov = _to_province(raw_prov)
            if not prov:
                continue
            city = (pm.group(2) or "").strip()
            return (prov, city, f"招生章程正文地址：{seg.strip()[:60]}")
    return None


def _from_moe_alias(con: sqlite3.Connection, sid: str, name: str
                    ) -> tuple[str, str, str] | None:
    """第 2 层：旧校名 → 别名 → 教育部高校名单 → 省份。"""
    rows = con.execute(
        """SELECT a.school_id, m.name, m.province
             FROM core_school_alias a
             JOIN ref_moe_school_list m ON m.school_id = a.school_id
            WHERE a.alias = ? AND m.province IS NOT NULL AND m.province <> ''""",
        (name,)).fetchall()
    # 可能同一别名对应多个现行校：取城市→省份能解析且一致的一条
    seen: set[str] = set()
    for aid, mname, mprov in rows:
        prov = _to_province(mprov)
        if not prov or prov in seen:
            continue
        seen.add(prov)
        if len(seen) > 1:
            return None                  # 多个省份冲突 → 不猜，交给第 3 层
        city = mprov if mprov.endswith("市") or mprov.endswith("地区") else ""
        return (prov, city,
                f"别名映射→教育部高校名单：{name}→{mname}（{mprov}）→{prov}")
    return None


def resolve(con: sqlite3.Connection, sid: str, name: str
            ) -> tuple[str, str, str] | None:
    """按可靠度依次尝试三层来源。"""
    hit = _from_charter(con, sid)
    if hit:
        return hit
    hit = _from_moe_alias(con, sid, name)
    if hit:
        return hit
    if sid in VERIFIED:
        return VERIFIED[sid]
    return None


def missing_schools(con: sqlite3.Connection) -> list[tuple[str, str]]:
    """缺省份的**活跃**院校（已归并院校不参与界面展示，补它反而触发 AW11）。"""
    return con.execute(
        """SELECT s.school_id, s.name
             FROM core_school s
            WHERE (s.province IS NULL OR s.province = '')
              AND (s.merged_into IS NULL OR s.merged_into = '')
              AND NOT EXISTS (
                  SELECT 1 FROM school_location l
                   WHERE l.school_id = s.school_id
                     AND l.province IS NOT NULL AND l.province <> '')
            ORDER BY s.school_id""").fetchall()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="补齐缺失省份院校的省市信息")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)

    con = sqlite3.connect(a.db)
    try:
        miss = missing_schools(con)
        print(f"待补齐：{len(miss)} 所（core_school 与 school_location 均无省份）")
        plans: list[tuple[str, str, str, str, str]] = []
        unresolved: list[tuple[str, str]] = []
        from collections import Counter
        by_src = Counter()
        for sid, name in miss:
            got = resolve(con, sid, name)
            if not got:
                unresolved.append((sid, name))
                continue
            prov, city, why = got
            # core_school.province 写城市名（与现有口径一致）；无城市则写省份名
            cs_prov = city or prov
            plans.append((sid, name, prov, city, cs_prov, why))
            by_src[why.split("：")[0]] += 1

        print("依据分布：", dict(by_src))
        print(f"可补齐 {len(plans)} / {len(miss)}，无法补齐 {len(unresolved)}")
        for sid, name in unresolved[:20]:
            print(f"  未解：{sid} {name}")

        if not a.apply:
            print("\n样例（前 12 条）：")
            for sid, name, prov, city, cs_prov, why in plans[:12]:
                print(f"  {sid} {name:<22} → {prov}/{city or '—'}  [{why}]")
            print("\n预演结束：--apply 才写库")
            return 0

        print(f"\n快照：{emergency_snapshot(Path(a.db), 'pre_fill_school_province')}")
        n_cs = n_loc = 0
        for sid, name, prov, city, cs_prov, why in plans:
            # 更新 core_school（只补空，不覆盖）
            cur = con.execute(
                "UPDATE core_school SET province=?, city=? "
                "WHERE school_id=? AND (province IS NULL OR province='')",
                (cs_prov, city or None, sid))
            n_cs += cur.rowcount
            # 更新或插入 school_location（保留现有行，只补 province 空的行）
            row = con.execute(
                "SELECT rowid FROM school_location WHERE school_id=? "
                "AND (province IS NULL OR province='') LIMIT 1", (sid,)).fetchone()
            if row:
                con.execute(
                    "UPDATE school_location SET province=?, city=COALESCE(city,?), "
                    "raw=? WHERE rowid=?", (prov, city or None, why, row[0]))
            else:
                exists = con.execute(
                    "SELECT 1 FROM school_location WHERE school_id=? "
                    "AND province IS NOT NULL AND province<>'' LIMIT 1", (sid,)).fetchone()
                if not exists:
                    con.execute(
                        "INSERT INTO school_location "
                        "(school_id, year, province, city, campus_name, raw) "
                        "VALUES (?,?,?,?,?,?)",
                        (sid, 2026, prov, city or None, None, why))
            n_loc += 1
        con.commit()

        left = missing_schools(con)
        print(f"写入：core_school 补 {n_cs} 行，school_location 补/建 {n_loc} 行")
        print(f"补齐后仍缺省份：{len(left)} 所")
        for sid, name in left[:20]:
            print(f"  {sid} {name}")
        return 0 if not left else 1
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
