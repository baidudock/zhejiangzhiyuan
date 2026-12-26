#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""方案 B（院校省份字段入库治理）只读 dry-run 审计工具（2026-12-26）。

铁律：
  - 只读打开活库（mode=ro），绝不执行 INSERT/UPDATE/DELETE/DDL，也不建快照、不改文档 42；
  - 运行前后校验 `data/gaokao.db` 的 SHA-256，确认活库字节级未变；
  - 只产出治理清单报告（Markdown + JSON），所有写库动作留待方案 B 拍板后走受保护流程。

用法：
  python tools/audit_school_province_dryrun.py --out output/province_governance_dryrun.md
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))
sys.path.insert(0, str(ROOT / "etl"))
import geo_region as G  # noqa: E402
from city_province import to_province as city_to_prov  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
STD_PROVINCES = set(G.PROVINCE_BY_CODE.values())


def clean_prov_std(school_id, moe_code, city, raw_prov):
    """全表治理目标省名：moe_code 区划码 / SX 表优先，缺失时用仓库 city_province 反查城市。"""
    v = G.province_for(school_id, moe_code)
    if v != G.UNKNOWN_PROVINCE:
        return v
    for cand in (city, raw_prov):
        p = city_to_prov(cand)
        if p:
            return G.norm_province(p)
    return G.UNKNOWN_PROVINCE


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def ro_conn() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def audit_col(con: sqlite3.Connection, table: str, std_of_row) -> dict:
    rows = con.execute(f"SELECT * FROM {table}").fetchall()
    n_total = len(rows)
    distinct = {r["province"] for r in rows}
    n_null = sum(1 for r in rows if r["province"] is None or not str(r["province"]).strip())
    n_std = sum(1 for r in rows if r["province"] in STD_PROVINCES)
    changes = []
    for r in rows:
        target = std_of_row(r)
        if r["province"] != target:
            changes.append((r["school_id"] if "school_id" in r.keys() else r["moe_code"],
                            r["name"], r["province"], target))
    return {
        "table": table,
        "total": n_total,
        "distinct_values": len(distinct),
        "null_or_empty": n_null,
        "already_standard_fullname": n_std,
        "would_change": len(changes),
        "samples": changes[:20],
        "top_dirty": Counter(r["province"] for r in rows).most_common(10),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="院校省份字段治理 dry-run（只读，不写库）")
    ap.add_argument("--out", default=str(ROOT / "output" / "province_governance_dryrun.md"),
                    help="Markdown 报告输出路径")
    ap.add_argument("--json-out", default="", help="JSON 明细输出路径（缺省与 --out 同名 .json）")
    args = ap.parse_args()

    sha_before = sha256(DB)
    con = ro_conn()
    try:
        cs = audit_col(con, "core_school",
                       lambda r: clean_prov_std(r["school_id"], r["moe_code"],
                                                r["city"], r["province"]))
        moe = audit_col(con, "ref_moe_school_list",
                        lambda r: G.province_from_code(r["moe_code"]) or "未标注")

        n_same_city = con.execute(
            "SELECT count(*) FROM core_school WHERE province IS NOT NULL AND province=city"
        ).fetchone()[0]

        # 办学省参考：用干净的 core_school.city 经 city_province 反查（school_location.province
        # 存在把路名中字串误抽为省份的噪声，如「贺兰山西路→山西」「菱湖南路→湖南」，不作主依据）。
        loc_norm = Counter()
        diff_owner_vs_site = []
        for r in con.execute("SELECT school_id, name, moe_code, city, province FROM core_school"):
            owner = clean_prov_std(r["school_id"], r["moe_code"], r["city"], r["province"])
            city_prov = G.norm_province(city_to_prov(r["city"]) or "")
            if city_prov:
                loc_norm["city_mappable"] += 1
                if city_prov != owner:
                    diff_owner_vs_site.append({
                        "school_id": r["school_id"], "name": r["name"],
                        "owner_province": owner, "site_province": city_prov,
                        "main_city": r["city"],
                    })
            else:
                loc_norm["city_unmappable"] += 1

        # 顺带统计 school_location.province 与自身地址 raw 开头省名的不符规模（路名污染证据）
        loc_rows = con.execute(
            """SELECT l.school_id, l.province AS loc_prov, l.raw
               FROM school_location l
               JOIN (SELECT school_id, max(year) AS my FROM school_location GROUP BY school_id) m
                 ON m.school_id=l.school_id AND m.my=l.year"""
        ).fetchall()
        loc_seen = set()
        loc_prov_pollution = 0
        for r in loc_rows:
            if r["school_id"] in loc_seen:
                continue
            loc_seen.add(r["school_id"])
            lp = G.norm_province(r["loc_prov"])
            raw = (r["raw"] or "").strip()
            if lp in G.ALL_PROVINCE_SET and raw:
                for short_k, full_v in sorted(G.PROVINCE_ALIASES.items(), key=lambda kv: -len(kv[0])):
                    if raw.startswith(short_k):
                        if full_v != lp:
                            loc_prov_pollution += 1
                        break

        # 覆盖一段本科全部年份的省份覆盖情况
        cov = con.execute(
            """SELECT count(DISTINCT s.school_id) AS schools
               FROM v_program_line v JOIN core_school s ON s.school_id=v.school_id
               WHERE v.batch='一段' AND v.enroll_level='本科'"""
        ).fetchone()["schools"]
        unmapped: list[dict] = []
        for r in con.execute(
                """SELECT DISTINCT s.school_id, s.moe_code, s.name, s.city, s.province
                   FROM v_program_line v JOIN core_school s ON s.school_id=v.school_id
                   WHERE v.batch='一段' AND v.enroll_level='本科'"""):
            if clean_prov_std(r["school_id"], r["moe_code"], r["city"], r["province"]) == G.UNKNOWN_PROVINCE:
                unmapped.append({"school_id": r["school_id"], "moe_code": r["moe_code"], "name": r["name"]})
        cs_unmapped_all = con.execute("SELECT school_id, moe_code, name, city, province FROM core_school").fetchall()
        cs_unmapped_list = [
            {"school_id": r["school_id"], "moe_code": r["moe_code"], "name": r["name"]}
            for r in cs_unmapped_all
            if clean_prov_std(r["school_id"], r["moe_code"], r["city"], r["province"]) == G.UNKNOWN_PROVINCE
        ]

        sx_list = []
        for r in con.execute(
                "SELECT school_id, name, province, city FROM core_school WHERE school_id LIKE 'SX%'"):
            sid = r["school_id"]
            sx_list.append({
                "school_id": sid, "name": r["name"], "db_province": r["province"],
                "db_city": r["city"],
                "std_province": clean_prov_std(sid, None, r["city"], r["province"]),
                "in_special_map": sid in G.SPECIAL_SCHOOL_PROVINCE,
            })
        sx_list.sort(key=lambda x: x["school_id"])
        sx_unmapped_all = [x for x in sx_list if not x["in_special_map"]]

        # 静态影响面：代码中引用 .province / province 列的位置（排除 geo_region 自身与迁移说明）
        ref_files = []
        for sub in ("webapp", "etl", "tools"):
            for p in sorted((ROOT / sub).glob("*.py")):
                if p.name in ("geo_region.py", "audit_school_province_dryrun.py"):
                    continue
                try:
                    lines = p.read_text(encoding="utf-8", errors="ignore").splitlines()
                except OSError:
                    continue
                hits = [f"{i}: {ln.strip()[:110]}" for i, ln in enumerate(lines, 1)
                        if ("s.province" in ln or "m.province" in ln
                            or "core_school" in ln and "province" in ln)]
                if hits:
                    ref_files.append({"file": str(p.relative_to(ROOT)).replace("\\", "/"),
                                      "hits": hits[:8], "hit_count": len(hits)})
    finally:
        con.close()

    sha_after = sha256(DB)
    assert sha_before == sha_after, "活库 SHA-256 发生变化！审计未保持只读！"

    result = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "db_sha256": sha_after,
        "db_unchanged": sha_before == sha_after,
        "core_school_audit": cs,
        "ref_moe_school_list_audit": moe,
        "core_school_province_eq_city_rows": n_same_city,
        "school_location_mapping": loc_norm,
        "school_location_province_suspect_pollution": loc_prov_pollution,
        "owner_vs_site_diff_count": len(diff_owner_vs_site),
        "owner_vs_site_diff": diff_owner_vs_site,
        "yiduan_benke_distinct_schools": cov,
        "yiduan_benke_unmapped": unmapped,
        "core_school_all_unmapped": cs_unmapped_list,
        "special_school_map_size": len(G.SPECIAL_SCHOOL_PROVINCE),
        "sx_unmapped_all": sx_unmapped_all,
        "code_reference_files": ref_files,
    }

    out_md = Path(args.out)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_json = Path(args.json_out) if args.json_out else out_md.with_suffix(".json")
    out_json.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    L: list[str] = []
    L.append("# 方案 B 院校省份字段治理清单（只读 dry-run）")
    L.append("")
    L.append(f"- 生成时间：{result['generated_at']} · 工具：`tools/audit_school_province_dryrun.py`")
    L.append(f"- **只读证明**：活库 `data/gaokao.db` SHA-256 前后一致（`{sha_after[:16]}…`），未做任何写库/DDL。")
    L.append("- 标准省份映射真源：`webapp/geo_region.py`（与当前线上「历年录取数据查询」省份筛选完全同一套规则）。")
    L.append("")
    L.append("## 1. 结论与推荐路径")
    L.append("")
    L.append("> 相关既有资产（本次核查发现，复用而非重复造轮子）：`etl/city_province.py::to_province`（民政部 347 城市→省反查表）、"
             "`etl/volunteer_recommend.py`（推荐模块早已注明「core_school.province 存的其实是城市，靠城市反查省份」）。")
    L.append("")
    L.append(f"1. `core_school.province` 当前 **{cs['total']}** 行中只有 **{cs['already_standard_fullname']}** 行是标准省全称（主要是直辖市），"
             f"有 **{cs['null_or_empty']}** 行为 NULL/空，唯一取值高达 **{cs['distinct_values']}** 个；"
             f"另有 **{n_same_city}** 行 `province == city`（与 `city` 列完全同值）。直接拿它当省份筛选必错。")
    L.append(f"2. `ref_moe_school_list.province`（{moe['total']} 行）同样如此：标准省全称仅 **{moe['already_standard_fullname']}** 行，"
             f"空值 **{moe['null_or_empty']}** 行，取值 **{moe['distinct_values']}** 个——列名是 province，实际大量装的是所在地市。")
    L.append(f"3. 当前线上「历年录取数据查询」用 `moe_code` 区划码 + 33 所一段本科 SX 办学地表，覆盖一段本科全部年份 "
             f"**{cov}** 所院校（未识别 **{len(unmapped)}** 所）。若方案 B 推广到全表 `core_school`（含军校 SX9xxxx 等），"
             f"叠加仓库现有 `etl/city_province.py` 城市反查兜底后，全表未识别降至 **{len(cs_unmapped_list)}** 所。")
    L.append(f"4. 用 `core_school.city` 反查办学省与归属省对比，**归属省≠办学城市所在省共 {len(diff_owner_vs_site)} 所**（见 §4，多为跨省市分校/校区）："
             f"方案 B 入库前需确认按「归属省」还是「办学省」。另发现 `school_location.province` 存在把路名（如「贺兰山西路」「菱湖南路」）中省份字串误抽为省份的问题，已单列为附加治理项。")
    L.append("5. **推荐方案 B 入库方式（不破坏旧语义）**：不要直接覆盖 `core_school.province`（旧查询把城市放在这列里），"
             "而是新增干净列 `province_std`（标准省全称）+ `region_std`（大区），并在 `data/schema.sql`、文档 02/42、BB94 守卫同步登记；"
             "或者新建 `ref_province` 维表（区划码、标准名、大区）+ `core_school.province_std` 外键。原 `province` 保留为历史兼容列并改名注释「历史存城市名」。")
    L.append("")
    L.append("## 2. 各表 `province` 列 dry-run 影响统计")
    L.append("")
    L.append("| 表 | 总行数 | 唯一 province 值 | NULL/空 | 已是标准省全称 | 若按标准映射重写将变更行数 |")
    L.append("|---|---:|---:|---:|---:|---:|")
    for a in (cs, moe):
        L.append(f"| `{a['table']}` | {a['total']} | {a['distinct_values']} | {a['null_or_empty']} | "
                 f"{a['already_standard_fullname']} | {a['would_change']} |")
    L.append("")
    L.append("### `core_school.province` 高频脏值示例（前 10）")
    L.append("")
    L.append("、".join(f"`{k}`({n})" if k is not None else f"NULL({n})" for k, n in cs["top_dirty"]))
    L.append("")
    L.append("## 3. `SX` 特殊校区映射清单（办学地口径，当前 33 所已全量映射）")
    L.append("")
    L.append(f"- 查询层显式映射表规模：{len(G.SPECIAL_SCHOOL_PROVINCE)} 所（覆盖一段本科全部 33 所 SX）；"
             f"活库全表共有 `SX…` 院校 **{len(sx_list)}** 所（其余多为军校 `SX9xxxx` 等提前批/非一段院校），"
             f"叠加 `city_province` 城市兜底后仍有 **{len(sx_unmapped_all)}** 所未识别。")
    L.append("- 需要特别注意的「原 city/province 写本部、实际办学在异地」校区（已在查询层修正）：")
    L.append("")
    L.append("| school_id | 校名 | 原 province/city | 映射办学省 |")
    L.append("|---|---|---|---|")
    fixed_n = 0
    for x in sx_list:
        note_diff = (x["db_city"] and x["std_province"] not in x["db_city"]
                     and x["std_province"] not in ("西藏自治区",) and x["school_id"] in G.SPECIAL_SCHOOL_PROVINCE
                     and any(k in x["name"] for k in ("杭州", "威海", "深圳", "苏州", "保定", "克拉玛依")))
        if note_diff:
            fixed_n += 1
            L.append(f"| {x['school_id']} | {x['name']} | {x['db_province'] or 'NULL'} / {x['db_city'] or 'NULL'} | **{x['std_province']}** |")
    L.append("")
    L.append("## 4. 「院校归属省 ≠ 主城市所在省」院校清单（供拍板口径）")
    L.append("")
    L.append("对比口径：归属省 = `moe_code` 区划码 / SX 表 / 城市兜底；办学省参考 = `core_school.city` 经 `etl/city_province.py` 反查"
             f"（全表 {loc_norm['city_mappable']} 所可反查、{loc_norm['city_unmappable']} 所 city 缺失或不在表内）。"
             f"两者不一致共 **{len(diff_owner_vs_site)}** 所：")
    L.append("")
    if diff_owner_vs_site:
        L.append("| 校名 | 归属省 | 主城市所在省 | 主城市（`core_school.city`） |")
        L.append("|---|---|---|---|")
        for d in sorted(diff_owner_vs_site, key=lambda x: (x["owner_province"], x["name"])):
            L.append(f"| {d['name']} | {d['owner_province']} | {d['site_province']} | {d['main_city'] or '—'} |")
    else:
        L.append("（未发现差异）")
    L.append("")
    L.append(f"### 附：`school_location.province` 抽取污染提示（地址开头省名与 province 矛盾者 {loc_prov_pollution} 所）")
    L.append("")
    L.append("地址原件中道路名含省份字样（如「贺兰山西路」「菱湖南路」「中山西路」「嘉陵江西路」「园湖北路」），被抽取器截成「山西/湖南/江西/湖北」；"
             "且部分行 `city` 为 NULL。方案 B 若同时治理 `school_location`，建议按地址开头省名 + 城市白名单重新抽取，不沿用当前 `province` 列。")
    L.append("")
    L.append("## 5. 代码静态引用扫描（若直接改 `core_school.province` 需评估的文件）")
    L.append("")
    L.append(f"在 `webapp/`、`etl/`、`tools/` 顶层 `.py` 中扫描到相关引用文件 **{len(ref_files)}** 个：")
    L.append("")
    for rf in ref_files:
        L.append(f"- `{rf['file']}`（命中 {rf['hit_count']} 行）：如 `{rf['hits'][0]}`")
    L.append("")
    L.append("> 说明：新上的「历年录取数据查询」使用 `geo_region` 内存映射 + `s.city` 城市列，**不读** `core_school.province`，因此不受该列清洗影响。")
    L.append("")
    L.append("## 6. 方案 B 正式入库前置清单（未执行，供后续拍板）")
    L.append("")
    L.append("- [ ] 拍板 `province_std` 口径：默认「院校代码归属省」，特殊跨省份校区是否按办学省覆盖（见 §3/§4 清单）。")
    L.append("- [ ] 在 `data/schema.sql` 与活库同步新增 `province_std` / `region_std` 列（或 `ref_province` 维表），走 DDL 守卫流程（BB94）。")
    L.append("- [ ] 受保护写库 7 步：`db_snapshot.py` 快照 → `--dry-run` 出 diff → `--check` 预检 → `--apply` → 回读 → 同步文档 02/42 表说明（行数不变，无需改行数）→ 失败自动回滚。")
    L.append("- [ ] 写库后在另一个独立窗口跑 `--tier core` 全量门禁，避免并发写库造成文档/活库瞬时不一致误报。")
    L.append("")

    out_md.write_text("\n".join(L), encoding="utf-8")
    print(f"只读 dry-run 完成：core_school 将变更 {cs['would_change']}/{cs['total']} 行，"
          f"一段本科未映射院校 {len(unmapped)}，归属省≠办学省 {len(diff_owner_vs_site)} 所，"
          f"活库未变={result['db_unchanged']}")
    print(f"报告：{out_md}")
    print(f"JSON：{out_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
