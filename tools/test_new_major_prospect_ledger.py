"""新增专业「权威原件可核验性」台账回归测试。

守的是一条容易被绕过的话术边界：**没有招生单元、没有原件布点证据的专业，
不许在报告里出现录取线、把握度或"培养/就业方向"的描述。**
台账因此必须：
  1. 224 个新增专业全覆盖，一个不漏、一个不多；
  2. 每个专业都带 evidence_tier 与 program_units（当前全为 0）；
  3. 「新专业」标记只认原件备注，A 层专业必须能在原件里找到同一代码同一名称；
  4. 名称与代码冲突必须显式列出（医疗器械与装备工程 140011TK vs 101015TK）；
  5. 浙江布点只认原件学校名，不靠专业名推断。
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
LEDGER = ROOT / "data" / "registry" / "new_major_prospect_ledger.json"
IMPORT = ROOT / "data" / "registry" / "major_catalog_2026_import.json"
APPROVAL = ROOT / "data" / "raw" / "catalogs" / "moe_ug_2024_approval_results.pdf"

spec = importlib.util.spec_from_file_location(
    "nml", ROOT / "tools" / "new_major_prospect_ledger.py")
nml = importlib.util.module_from_spec(spec)
sys.modules["nml"] = nml
spec.loader.exec_module(nml)

PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print(f"  FAIL  {label}")


def main() -> int:
    d = json.loads(LEDGER.read_text(encoding="utf-8"))
    cat = json.loads(IMPORT.read_text(encoding="utf-8"))
    new = {r["code"]: r["name"] for r in cat["rows"] if r["status"] == "inserted"}

    ok(d["total_new_majors"] == len(new) == 224, "台账覆盖 224 个新增专业")
    ok({e["code"] for e in d["entries"]} == set(new), "专业代码集合与目录导入台账一致")
    ok(all(e["name"] == new[e["code"]] for e in d["entries"]), "代码与名称一一对应")

    tiers = {"A_first_batch", "B_listed", "C_code_conflict", "D_name_only", "E_absent"}
    ok(all(e["evidence_tier"] in tiers for e in d["entries"]), "分层取值合法")
    ok(sum(d["tier_counts"].values()) == 224, "分层计数合计等于 224")
    ok(all(e["program_units"] == 0 for e in d["entries"]),
       "当前无任何新增专业挂上招生单元（若变化须同步改前端口径）")
    ok(d["with_program_units"] == 0, "汇总口径与明细一致")

    # A 层必须在原件里能证明：同代码 + 同名称 + 备注新专业
    rows = nml.parse_approval_rows(APPROVAL)
    key = {(r["code"], r["major"]) for r in rows if r["note"] == "新专业"}
    a = [e for e in d["entries"] if e["evidence_tier"] == "A_first_batch"]
    ok(len(a) == 7, "A 层为 7 个（原件备注新专业且代码名称双匹配）")
    ok(all((e["code"], e["name"]) in key for e in a), "A 层每条都能在原件中定位")

    # 代码冲突必须显式
    conflicts = {c["code"]: c for c in d["code_conflicts"]}
    ok("140011TK" in conflicts, "医疗器械与装备工程 的代码冲突被记录")
    ok(conflicts.get("140011TK", {}).get("name_only_codes") == ["101015TK"],
       "冲突记录给出原件里的实际代码")
    ok(any(e["evidence_tier"] == "D_name_only" and e["code"] == "140011TK"
           for e in d["entries"]), "仅名称命中的专业不得升级为布点证据")

    # 浙江布点只认原件学校名
    zj = [e for e in d["entries"] if e["zj_schools"]]
    ok(d["zj_covered"] == len(zj) == 2, "浙江布点可证 2 个")
    ok({e["name"] for e in zj} == {"体能训练", "足球运动"}, "浙江布点为体能训练/足球运动")
    ok(all(set(e["zj_schools"]) <= set(nml.ZJ_SCHOOLS) for e in zj), "浙江校名取自白名单")

    # 原件解析规模不漂移
    ok(d["approval_rows_parsed"] == len(rows) == 1995, "备案审批原件解析出 1995 个代码行")
    ok(sum(1 for r in rows if r["note"] == "新专业") == 24, "原件新专业标记 24 行")

    # 政策声明必须写死禁止项
    for kw in ("不写培养目标", "不认代码 T/K 后缀", "无招生单元"):
        ok(kw in d["policy"], f"政策声明包含：{kw}")

    print(f"{'FAIL' if FAIL else 'PASS'} new_major_prospect_ledger：{PASS} PASS / {FAIL} FAIL")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
