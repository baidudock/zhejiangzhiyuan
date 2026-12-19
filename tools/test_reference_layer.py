#!/usr/bin/env python3
"""P2 自检：B 层独立来源的物理隔离、元数据完整与禁止进引擎。"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import info_cluster_contract as C  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("  FAIL", name)


index_path = ROOT / "data" / "research" / "b_layer_index.json"
registry_path = ROOT / "data" / "research" / "b_layer_sources.json"
ok(index_path.exists(), "B 层索引已生成")
ok(registry_path.exists(), "B 层来源清单已生成")
if not index_path.exists():
    print(f"\nPASS {PASS} FAIL {FAIL}")
    raise SystemExit(1)

doc = json.loads(index_path.read_text(encoding="utf-8"))
registry = json.loads(registry_path.read_text(encoding="utf-8"))
entries = doc.get("entries", [])
ok(len(entries) > 4000, f"B 层条目 {len(entries)} > 4000")
ok(doc["summary"]["invalid"] == 0, "无契约校验失败条目")
ok(set(doc["summary"]["by_tier"]) if "by_tier" in doc["summary"] else True,
   "汇总可含分层统计")

errs = []
for e in entries:
    errs.extend(C.validate_record(e))
ok(not errs, f"每条都过 P0 契约校验（失败 {len(errs)}）")
ok(all(e["source_tier"] == "B" for e in entries), "全部落 B 层")
ok(all(e["display_state"] == "reference" for e in entries), "展示态统一 reference")
ok(all(e["engine_eligible"] is False for e in entries), "全部 engine_eligible=false")
ok(all(e["reference_only"] is True for e in entries), "全部 reference_only=true")
ok(all(e["non_authoritative"] is True for e in entries), "全部 non_authoritative=true")
ok(all(e["comparable_to_authoritative"] is False for e in entries), "全部不可与 A 层比较")
ok(all(str(e.get("collection_method") or "").strip() for e in entries), "每条有采集/接入方式")
ok(all(str(e.get("collected_at") or "").strip() for e in entries), "每条有接入时间")
ok(all(str(e.get("sample_note") or "").strip() for e in entries), "每条有样本量说明")
ok(all(str(e.get("display_policy") or "").strip() for e in entries), "每条有展示策略")
ok(all(str(e.get("source_id") or "").strip() for e in entries), "每条有来源 ID")
ok(all(isinstance(e.get("sample_n"), int) or e.get("sample_n") is None for e in entries),
   "sample_n 只能是整数或 NULL")
ok(all(("未披露" in e.get("sample_note", "")) or ("不适用" in e.get("sample_note", ""))
       for e in entries if e.get("sample_n") is None),
   "样本量为空时必须明写未披露或不适用")

by_source = Counter(e["source_id"] for e in entries)
ok(by_source.get("official_gate_reject", 0) > 1000,
   f"官方未过闸条目 {by_source.get('official_gate_reject', 0)} > 1000")
ok(by_source.get("school_reputation", 0) >= 3000,
   f"D 级社会评价 {by_source.get('school_reputation', 0)} >= 3000")
ok(by_source.get("major_outlook", 0) > 0, "专业→职业定性整理已接入")
ok(by_source.get("occupation_salary", 0) == 11, "第三方薪酬 11 条已接入")

gate = [e for e in entries if e["source_id"] == "official_gate_reject"]
ok(all("未过口径闸门" in e["note"] for e in gate), "官方未过闸条目写明闸门原因")
ok(all(e["collection_method"] == "official_gate_reject_log" for e in gate),
   "官方未过闸条目标注来源日志")

rep = [e for e in entries if e["source_id"] == "school_reputation"]
ok(all("D 级民间榜单" in e["note"] for e in rep), "D 级榜单写明层级")
ok(all(e["display_policy"] == "trend_only_no_cross_school" for e in rep),
   "D 级榜单限制为同校趋势")

sal = [e for e in entries if e["source_id"] == "occupation_salary"]
ok(all("非官方调研" in e["note"] for e in sal), "第三方薪酬写明非官方调研")
ok(all(e["source_type"] == "third_party" for e in sal), "第三方薪酬来源性质正确")
ok(all(e.get("unit") == "元/月" for e in sal), "第三方薪酬单位统一元/月")
ok(all(isinstance(e.get("reference_value"), (int, float)) for e in sal),
   "第三方薪酬有可核验数值但只作参考")

outlook = [e for e in entries if e["source_id"] == "major_outlook"]
ok(all("不是就业率" in e["note"] for e in outlook), "定性整理明确不是就业率")
ok(all(e.get("reference_value") is None for e in outlook), "定性整理不给数值")

ok(all(x["entries"] > 0 for x in registry["sources"]
       if x["source_id"] != "survey"), "非空来源都在清单里有计数")
ok(any(x["source_id"] == "survey" and x["entries"] == 0 for x in registry["sources"]),
   "问卷来源未编造数据，当前为空")

src = (ROOT / "tools" / "reference_layer_build.py").read_text(encoding="utf-8")
ok("mode=ro" in src, "构建器只读打开业务库")
ok("INSERT INTO" not in src and "UPDATE " not in src and "DELETE FROM" not in src,
   "构建器不含业务表写语句")

engine_src = (ROOT / "etl" / "volunteer_engine.py").read_text(encoding="utf-8")
report_src = (ROOT / "webapp" / "parent_report.py").read_text(encoding="utf-8")
ok("b_layer_index" not in engine_src and "b_layer_index" not in report_src,
   "方案引擎与家长报告未引用 B 层索引")

# 有问卷文件时必须被标记为非官方调研；用一个临时目录验证适配器，不写真实来源。
spec = importlib.util.spec_from_file_location(
    "reference_layer_build_test", ROOT / "tools" / "reference_layer_build.py")
mod = importlib.util.module_from_spec(spec)
sys.modules["reference_layer_build_test"] = mod
spec.loader.exec_module(mod)

tmp = ROOT / "data" / "research" / ".test_survey_tmp"
tmp.mkdir(parents=True, exist_ok=True)
sample = {
    "school": "测试大学",
    "grad_year": 2026,
    "title": "测试问卷",
    "sample_n": 120,
    "collected_at": "2026-12-10",
    "collection_method": "survey_form",
    "item": {"question": "专业满意度", "value": 78.5, "unit": "%"},
}
sample_path = tmp / "sample.json"
sample_path.write_text(json.dumps(sample, ensure_ascii=False), encoding="utf-8")
con = sqlite3.connect(f"file:{(ROOT / 'data' / 'gaokao.db').resolve()}?mode=ro", uri=True)
try:
    built = mod.build(con, ROOT / "data" / "employment" / "employment_discovered_gate_log.json",
                      tmp, "2026-12-17T13:50:00+08:00")
finally:
    con.close()
survey_entries = [e for e in built["entries"] if e["source_id"] == "survey"]
ok(len(survey_entries) == 1, "问卷适配器可读取样本文件")
ok(survey_entries and all("非官方调研" in e["note"] for e in survey_entries),
   "问卷写明非官方调研")
ok(survey_entries and all(e["sample_n"] == 120 for e in survey_entries),
   "问卷样本量被保留")
sample_path.unlink()
try:
    tmp.rmdir()
except OSError:
    pass

print(f"\nPASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
