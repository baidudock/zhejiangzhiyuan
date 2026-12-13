#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""数据缺口公开页回归（只读）。

守的是**诚实性**，不是数据正确性：
  1. 计数自洽：隔离行数必须等于按原因聚合之和，且 `未存活 = 隔离 + 历史覆盖`。
  2. 不估算：接口里不得出现任何「估算值 / 反推值 / 均值填充」字段。
  3. 可回溯：每条缺口必须带 school_id、原因码、可替代路径。
  4. 原因归因：库内 `[QUARANTINED]` 行的 note 必须能命中原因字典，
     不允许出现「其他」兜底（那说明字典漏词，家长看到的就是「不知道为啥」）。
  5. 只读：跑完 DB 指纹不变。

用法：
    python tools/test_data_gaps.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "webapp"))
sys.path.insert(0, str(ROOT))

import gaps  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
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
        print(f"  FAIL  {msg}")


def _fp() -> tuple[int, int, int]:
    st = DB.stat()
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        n1 = con.execute("SELECT COUNT(*) FROM ref_major_employment").fetchone()[0]
        n2 = con.execute("SELECT COUNT(*) FROM ref_employment_metric").fetchone()[0]
        n3 = con.execute("SELECT COUNT(*) FROM ref_school_reputation").fetchone()[0]
    finally:
        con.close()
    return (st.st_mtime_ns, st.st_size, n1 + n2 + n3)


def check_summary() -> dict:
    print("=== 1. 总览计数自洽 ===")
    s = gaps.summary()
    e = s["employment"]

    # 专业级：总数 = 活跃 + 历史覆盖 + 隔离（分母必须分开，不能把版本冗余算成缺口）
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        q = con.execute(
            "SELECT COUNT(*) FROM ref_major_employment "
            "WHERE coalesce(note,'') LIKE '%[QUARANTINED]%'").fetchone()[0]
    finally:
        con.close()
    ok(e["major_total"] == e["major_live"] + e["major_retired"] + q,
       f"专业级总数 = 活跃 {e['major_live']} + 历史覆盖 {e['major_retired']} + 隔离 {q}"
       f"（总数 {e['major_total']}）")
    # 按原因聚合必须等于实际隔离行数（两张表合计）
    reason_sum = sum(r["rows"] for r in e["by_reason"])
    ok(reason_sum == e["school_gap"] + q,
       f"按原因聚合 {reason_sum} = 校级隔离 {e['school_gap']} + 专业级隔离 {q}")
    ok(e["school_total"] == e["school_live"] + e["school_gap"],
       f"校级总数 = 活跃 + 隔离（{e['school_total']}）")

    print("=== 2. 不估算 ===")
    # 政策声明里会**否定式**提到「不用校级总体率反推」，那是承诺不是字段；
    # 因此只检查数据字段部分（items / 计数），不检查 policy 文案。
    blob = repr({"items": s["items"], "employment": s["employment"],
                 "reputation": s["reputation"], "website": s["website"]})
    for bad in ("估算", "estimated", "interpolat", "反推", "均值填充", "imputed"):
        ok(bad not in blob, f"缺口数据不含估算类字段：{bad}")
    ok("不插值" in (s.get("policy") or ""), "总览显式声明「不插值」政策")

    print("=== 3. 可回溯 ===")
    items = s["items"]
    ok(bool(items), f"缺口明细非空（{len(items)} 行）")
    bad = [i for i in items
           if not i.get("school_id") or not i.get("reason_code")
           or not i.get("alternative") or not i.get("scope")]
    ok(not bad, f"每条缺口都有 school_id/原因/可替代路径/数据层（缺 {len(bad)} 条）")
    other = [i for i in items if i["reason_code"] == "OTHER"]
    ok(not other,
       f"没有落到「其他」兜底（{len(other)} 条：{[x['school_name'] for x in other[:5]]}）")

    print("=== 4. 原因字典覆盖 ===")
    cat = s["catalog"]
    ok(len(cat["reasons"]) >= 4, f"原因字典至少 4 类（实得 {len(cat['reasons'])}）")
    ok(bool(cat["reputation"]["detail"]), "社会评价缺口有独立说明")
    # 字典里每类都要有「可核验路径」，否则家长只知道缺、不知道怎么办
    no_alt = [x["code"] for x in cat["reasons"] if not x.get("alternative")]
    ok(not no_alt, f"每类原因都给可核验路径（缺 {no_alt}）")

    print("=== 5. 社会评价 / 官网缺口 ===")
    r = s["reputation"]
    ok(r["covered"] > 0 and r["gap"] >= 0, "社会评价覆盖与缺口都已给出")
    ok("不是「学校不好」" in r["note"], "社会评价缺口说明避免误导为「学校差」")
    ok(s["website"]["gap"] >= 0, "官网缺口计数存在")
    return s


def check_school(s: dict) -> None:
    print("=== 6. 单校明细 ===")
    items = s["items"]
    ok(bool(items), "有可测试的缺口学校")
    if not items:
        return
    sid = items[0]["school_id"]
    d = gaps.by_school(sid)
    ok(d.get("school_id") == sid, "单校明细返回对应 school_id")
    ok(len(d.get("employment") or []) == 2,
       "单校明细同时给「专业级」和「校级」两层")
    for layer in d.get("employment") or []:
        ok(layer["scope"] in ("专业级", "校级"), f"数据层标注合法（{layer['scope']}）")
        if layer["quarantined_rows"]:
            ok(layer["reason_label"] and layer["detail"],
               f"{layer['scope']} 隔离行有原因说明")
    # 有数据 + 有隔离并存时，两层必须分别报，不能合并成一个「有/无」
    ok(all("live_rows" in x for x in d["employment"]), "每层都报可用行数")

    print("=== 7. 不存在院校 ===")
    ok(gaps.by_school("NOT_A_SCHOOL").get("error"), "不存在的 school_id 返回 error 而非空表")


def main() -> int:
    before = _fp()
    s = check_summary()
    check_school(s)
    print("=== 8. 只读性 ===")
    after = _fp()
    ok(before == after, f"接口调用后 DB 未被写入（{before} -> {after}）")

    print(f"\nPASS {PASS} FAIL {FAIL}")
    if FAIL:
        for f in FAILS:
            print(" -", f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
