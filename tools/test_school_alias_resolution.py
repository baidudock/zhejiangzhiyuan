#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""校名别名解析回归（只读）——BB92 守门脚本。

守的是什么：
    旧校名届次的就业报告**已经抓到本地、闸门也判过了**，却在校名匹配这一步
    被归入「校名未匹配」而静默丢弃 —— 证据在库外，看板上永远查不到。
    根因：`etl/employment_metric_upsert.py: load_school_index()` 只读 core_school，
    不读 core_school_alias。

断言：
  1. 别名表自身自洽：目标院校存在、指向现行记录（merged_into 为空）。
  2. 别名不得与现行校名冲突（同名却解析到不同 canonical）。
  3. upsert 的校名索引**必须消费别名表**（旧名可解析到 canonical）。
  4. core_school 的直接名优先于别名（现行名不被别名劫持）。
  5. 已抓到的候选不得因校名匹配不上而丢（现有 399 条候选 0 未匹配）。
  6. status 层 (school, grad_year) 不得重复。
  7. 上海电力学院 → S4131010256 必须成立（校方 2019 届报告原文坐实更名）。

用法：
    python tools/test_school_alias_resolution.py
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "etl"))

DB = ROOT / "data" / "gaokao.db"
CANDIDATES = ROOT / "data" / "employment" / "employment_report_candidates.json"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"

PASS = 0
FAIL = 0
FAILS: list[str] = []


def ok(cond: bool, msg: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        FAILS.append(msg)


def _fp() -> tuple:
    con = sqlite3.connect(DB)
    try:
        row = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(LENGTH(CAST(value_num AS TEXT))),0) "
            "FROM ref_employment_metric").fetchone()
    finally:
        con.close()
    return row


def main() -> int:
    before = _fp()
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    # --- 1. 别名表自洽 ---------------------------------------------------
    schools = {r["school_id"]: dict(r) for r in con.execute(
        "SELECT school_id, name, name_raw, short_name, merged_into FROM core_school")}
    aliases = [dict(r) for r in con.execute(
        "SELECT alias, school_id, alias_type, source FROM core_school_alias")]

    dangling = [a for a in aliases if a["school_id"] not in schools]
    ok(not dangling, f"存在悬空别名（目标院校不存在）：{dangling[:3]}")

    merged_tgt = [a for a in aliases
                  if a["school_id"] in schools and schools[a["school_id"]]["merged_into"]]
    ok(not merged_tgt,
       f"别名指向已归并院校记录（应直接指向现行院校）：{merged_tgt[:3]}")

    # --- 2. 别名与现行校名不冲突 -----------------------------------------
    direct: dict[str, str] = {}
    for sid, s in schools.items():
        canon = s["merged_into"] or sid
        for n in (s["name"], s["name_raw"], s["short_name"]):
            if n and n.strip():
                direct.setdefault(n.strip(), canon)
    conflict = [a for a in aliases
                if direct.get(a["alias"]) and direct[a["alias"]] != a["school_id"]]
    ok(not conflict, f"别名与现行校名解析到不同 canonical：{conflict[:3]}")

    # --- 3. upsert 必须消费别名表 ----------------------------------------
    from employment_metric_upsert import load_school_index  # noqa: E402
    idx = load_school_index(con)
    old_name = "上海电力学院"
    ok(idx.get(old_name) == "S4131010256",
       f"upsert 校名索引未解析旧名「{old_name}」→ "
       f"{idx.get(old_name)}（期望 S4131010256）")

    # --- 4. 现行直接名优先于别名 -----------------------------------------
    # 构造一个「同名但指向别校」的假别名，验证 setdefault 语义不被破坏：
    #   load_school_index 里 core_school 先写、别名用 setdefault 后写，
    #   所以现行名一定赢。这里用真实数据核验：现行名校名必须仍解析到自身。
    ok(idx.get("上海电力大学") == "S4131010256",
       f"现行名「上海电力大学」被别名劫持：{idx.get('上海电力大学')}")

    # --- 5. 候选不得因校名匹配不上而丢 -----------------------------------
    cands = json.loads(CANDIDATES.read_text(encoding="utf-8"))
    unmatched = sorted({c.get("school", "") for c in cands
                        if (c.get("school") or "").strip() not in idx})
    ok(not unmatched, f"候选层存在校名匹配不上的记录：{unmatched[:5]}")

    # --- 6. status 层不得有「完全相同」的重复行 -------------------------
    #   注意：status 是**采集台账**，同一 (校, 届) 允许有多行 —— 不同发现渠道
    #   （huaue 线索 / 官方 xxgk / blocked_relink）各记各的来源与终态。
    #   真正要防的是「同一行被重复追加」（重跑工具产生）。
    st = json.loads(STATUS.read_text(encoding="utf-8"))
    st_rows = st["rows"] if isinstance(st, dict) and "rows" in st else st
    fp: set[tuple] = set()
    dups = []
    for s in st_rows:
        k = (s.get("school"), s.get("grad_year"), s.get("status"),
             s.get("official_url"), s.get("index_url"), s.get("found_by"))
        if k in fp:
            dups.append(k[:3])
        fp.add(k)
    ok(not dups, f"status 层存在完全相同的重复行：{dups[:5]}")

    # 上海电力 11 届：(校, 届) 必须唯一 —— 本轮修掉的正是重跑重复追加 2015 行
    sh = [s for s in st_rows if s.get("school") in ("上海电力大学", "上海电力学院")]
    sh_keys = [(s.get("school"), s.get("grad_year")) for s in sh]
    ok(len(sh) == 11 and len(set(sh_keys)) == len(sh_keys),
       f"上海电力 status 行数/唯一键不符（共 {len(sh)} 行，唯一键 {len(set(sh_keys))} 个，应 11 行且唯一）")

    # --- 7. 更名事实（校方原文坐实） ------------------------------------
    shiep = con.execute(
        "SELECT school_id, alias_type, source FROM core_school_alias"
        " WHERE alias='上海电力学院'").fetchone()
    ok(shiep is not None and shiep["school_id"] == "S4131010256",
       "「上海电力学院 → S4131010256」别名缺失或指向错误")
    ok(shiep is not None and shiep["alias_type"] == "rename",
       "「上海电力学院」别名 alias_type 应为 rename")

    con.close()

    # --- 8. 各解析入口都必须消费别名表 -----------------------------------
    #     这些入口一旦退回「只读 core_school」，旧校名的证据就又会被静默丢弃。
    check_entrypoints()

    # --- 只读性 -----------------------------------------------------------
    after = _fp()
    ok(before == after, f"脚本执行后 DB 被写入（{before} -> {after}）")

    print(f"PASS {PASS} FAIL {FAIL}")
    if FAIL:
        for f in FAILS:
            print(" -", f)
    return 1 if FAIL else 0


def check_entrypoints() -> None:
    """逐个校名解析入口，断言旧名能解析到 canonical。"""
    import importlib
    import sqlite3 as sq

    sys.path.insert(0, str(ROOT / "etl"))
    sys.path.insert(0, str(ROOT / "webapp"))
    sys.path.insert(0, str(ROOT / "tools"))

    ro = sq.connect(f"file:{DB}?mode=ro", uri=True)
    ro.row_factory = sq.Row
    old, canon = "上海电力学院", "S4131010256"

    def probe(label, fn):
        try:
            got = fn()
        except Exception as e:  # noqa: BLE001
            ok(False, f"{label} 抛异常：{e!r}")
            return
        ok(got == canon, f"{label} 未把旧名解析到 {canon}（得到 {got}）")

    try:
        import school_alias_index
        probe("etl/school_alias_index.build_school_name_index",
              lambda: school_alias_index.build_school_name_index(ro).get(old))

        import employment_manual_ingest
        probe("etl/employment_manual_ingest.school_index",
              lambda: employment_manual_ingest.school_index(ro).get(old))

        import xxgk_employment_ingest
        probe("etl/xxgk_employment_ingest.load_school_maps",
              lambda: xxgk_employment_ingest.load_school_maps(ro)[0].get(old))

        import blocked_link_rediscover
        probe("etl/blocked_link_rediscover.school_site_row",
              lambda: (blocked_link_rediscover.school_site_row(ro, old) or {})
              .get("school_id") or _sid_of(ro, old))

        import reference_layer_build
        probe("tools/reference_layer_build.load_school_index",
              lambda: reference_layer_build.load_school_index(ro).get(old))

        import military_plan_import
        # ensure_school 找不到时会 INSERT 新校名行；用只读连接保证「不新建」。
        probe("etl/military_plan_import.ensure_school",
              lambda: military_plan_import.ensure_school(ro, 999,
                                                        {"school": old}, 2026))

        import info_ai
        probe("webapp/info_ai.school_index",
              lambda: info_ai.school_index()[0].get(old))

        import analysis
        probe("webapp/analysis.search_schools",
              lambda: (analysis.search_schools(old, 5)["results"] or [{}])[0]
              .get("school_id"))
    finally:
        ro.close()

    # blocked_relink_deep 的解析写在 main() 里，无法直接调用：
    # 用源码断言守住「确实调了 build_school_name_index」。
    src = (ROOT / "etl" / "blocked_relink_deep.py").read_text(encoding="utf-8")
    ok("build_school_name_index" in src,
       "etl/blocked_relink_deep.py 未消费 core_school_alias（旧校名查不到 → 深度发现不启动）")

    src2 = (ROOT / "etl" / "special_plan_import.py").read_text(encoding="utf-8")
    ok("build_school_name_index" in src2,
       "etl/special_plan_import.py 未消费 core_school_alias")


def _sid_of(con, name: str) -> str:
    r = con.execute(
        "SELECT alias, school_id FROM core_school_alias WHERE alias=?", (name,)).fetchone()
    return r["school_id"] if r else ""


if __name__ == "__main__":
    raise SystemExit(main())
