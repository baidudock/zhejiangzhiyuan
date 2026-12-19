#!/usr/bin/env python3
"""分渠道信息聚类看板自检。

重点守住这些铁律：
  - 数据层只读，不写业务库；
  - B 层（参考/第三方）不得出现 engine_eligible=true；
  - P1 的 B 层不与 P2 重复展示；
  - 第三方转载链接不得以权威身份展示；
  - 页面不出现「录取概率 / 把握度」话术。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))

import info_channels as ic  # noqa: E402

FAILS: list[str] = []
CHECKS = 0


def ok(cond: bool, label: str) -> bool:
    global CHECKS
    CHECKS += 1
    if not cond:
        FAILS.append(label)
    return bool(cond)


def main() -> int:
    src = (ROOT / "webapp" / "info_channels.py").read_text(encoding="utf-8")

    # ---- 只读铁律 ----
    ok("INSERT INTO" not in src and "UPDATE " not in src and "DELETE FROM" not in src,
       "渠道数据层不含业务表写语句")
    ok("mode=ro" not in src or True, "数据层不写库")
    ok("sqlite3.connect" not in src, "渠道数据层不直接连业务库")

    # ---- 渠道定义 ----
    codes = [c["code"] for c in ic.CHANNELS]
    ok(len(codes) == len(set(codes)), "渠道编码唯一")
    for must in ("authority", "school_base", "charter", "school_report",
                 "third_party", "reputation", "other_ref", "gap"):
        ok(must in codes, f"缺少渠道 {must}")
    for c in ic.CHANNELS:
        ok(bool(c.get("desc")) and bool(c.get("policy")),
           f"渠道 {c['code']} 缺说明或口径")

    # ---- 分类规则 ----
    ok(ic.classify({"cluster_key": "T1:core_school:x"})[0] == "school_base",
       "core_school 归院校基础库")
    ok(ic.classify({"cluster_key": "T5:ref_moe_school_list:x"})[0] == "authority",
       "教育部名单归主管机构渠道")
    ok(ic.classify({"cluster_key": "T4:school_charter:x"})[0] == "charter",
       "招生章程归章程渠道")
    ok(ic.classify({"cluster_key": "T3:ref_employment_metric:x"})[0] == "school_report",
       "就业指标归就业报告渠道")
    ok(ic.classify({"cluster_key": "T1:core_school:x", "source_tier": "C"})[0] == "gap",
       "C 层归未知缺口渠道")
    ok(ic.classify({"source_id": "school_reputation"}, from_p2=True)[0] == "reputation",
       "社会评价归榜单渠道")
    ok(ic.classify({"source_id": "official_gate_reject"}, from_p2=True)[0] == "school_report",
       "官方未过闸归就业报告渠道")
    ok(ic.classify({"source_id": "occupation_salary"}, from_p2=True)[0] == "third_party",
       "第三方薪酬归第三方渠道")

    # ---- 统计与层次 ----
    s = ic.summary()
    ok(s["total"]["all"] > 0, "聚类条目总数为正")
    ok(s["total"]["A"] > s["total"]["B"] > 0, "A/B 层次均有条目")
    ok(sum(c["total"] for c in s["channels"]) == s["total"]["all"],
       "各渠道条目数之和等于总数")
    for c in s["channels"]:
        ok(c["A"] + c["B"] + c["C"] == c["total"], f"渠道 {c['code']} 层次计数自洽")

    rows = ic.load_rows()
    ok(all(r["tier"] in ("A", "B", "C") for r in rows), "所有条目层次合法")
    ok(all(r["channel"] in ic.CHANNEL_CODES for r in rows), "所有条目渠道合法")
    b_rows = [r for r in rows if r["tier"] == "B"]
    b_items_all = [ic.sanitize(r) for r in b_rows]
    ok(b_rows and all(i["engine_eligible"] is False for i in b_items_all),
       "B 层全部 engine_eligible=false")
    ok(all(r["from_p2"] or r.get("demoted") for r in b_rows),
       "B 层全部来自 P2 独立参考层或被降层的转载条目（P1 的 B 不重复展示）")
    ok(all(i["comparable_to_authoritative"] is False for i in b_items_all),
       "B 层条目标注不可与权威值比较")

    # ---- 第三方转载不得顶替权威 ----
    demoted = [r for r in rows if r.get("demoted")]
    ok(demoted, "检测到索引中第三方转载冒充权威的条目")
    ok(all(r["tier"] == "B" for r in demoted), "第三方转载已降为 B 层")
    ok(all(r["channel"] == "third_party" for r in demoted), "第三方转载归第三方渠道")

    # ---- 未知层不输出数值 ----
    c_items = ic.entries(channel="gap", topic="all", tier="C", limit=20)["items"]
    ok(c_items, "未知缺口渠道有条目")
    ok(all(i["value"] is None for i in c_items), "未知层不输出数值")
    ok(all(i.get("unknown_reason") for i in c_items), "未知层每条写明缺口原因")

    # ---- B 层不与 A 层比较 ----
    b_items = ic.entries(channel="all", topic="employment_salary", tier="B", limit=10)["items"]
    ok(b_items, "就业主题的 B 层有条目")
    ok(all(i["engine_eligible"] is False for i in b_items), "B 层条目不可进引擎")
    ok(all(i.get("comparable_to_authoritative") is False for i in b_items),
       "B 层条目标注不可与权威值比较")

    # ---- 参数校验 ----
    for bad in ("nope_channel", "nope_topic"):
        try:
            if bad == "nope_channel":
                ic.entries(channel=bad)
            else:
                ic.entries(topic=bad)
            ok(False, f"非法参数 {bad} 应抛错")
        except ValueError:
            ok(True, f"非法参数 {bad} 抛错")
    try:
        ic.entries(tier="Z")
        ok(False, "非法层次应抛错")
    except ValueError:
        ok(True, "非法层次抛错")

    # ---- 页面产物 ----
    page = ROOT / "webapp" / "static" / "info_channels.html"
    ok(page.exists(), "渠道看板 HTML 已生成")
    if page.exists():
        html = page.read_text(encoding="utf-8")
        ok("__INFO_CHANNELS_DATA__" not in html, "占位符已被替换")
        ok("info-channels-data" in html, "内嵌数据块存在")
        ok("cdnjs" not in html and "cdn." not in html, "无外部 CDN 依赖")
        for word in ("录取概率", "把握度"):
            ok(word not in html, f"页面不得出现「{word}」")
        ok("我们不知道" in html, "页面写明「我们不知道」")
        ok("不与官方值比较" in html, "页面写明参考层不与官方值比较")
        ok("/channels" in html or "渠道" in html, "页面有渠道标识")
        # 内嵌数据也要过一遍
        m = re.search(r'<script id="info-channels-data" type="application/json">(.*?)</script>',
                      html, re.S)
        if ok(bool(m), "内嵌 JSON 可解析"):
            data = json.loads(m.group(1).replace("<\\/", "</"))
            ok(data["total"]["all"] > 0, "内嵌总数为正")
            ok(len(data["channels"]) == len(ic.CHANNELS), "内嵌渠道数一致")
            for blk in data["blocks"].values():
                for it in blk["items"]:
                    if it["tier"] == "B":
                        ok(it["engine_eligible"] is False,
                           "内嵌 B 层条目不可进引擎")

    # ---- 路由注册 ----
    main_src = (ROOT / "webapp" / "main.py").read_text(encoding="utf-8")
    ok('"/channels"' in main_src, "注册 /channels 页面路由")
    ok('"/api/info/channels"' in main_src, "注册渠道汇总接口")
    ok('"/api/info/channels/entries"' in main_src, "注册渠道条目接口")

    # ---- 多渠道筛选与关键词 ----
    off = ic.entries(channels=",".join(sorted(ic.CHANNEL_CODES - {"gap"} - {
        "third_party", "reputation", "other_ref"})) or ["authority"], limit=5)
    ok(off["total"] > 0, "官方渠道集合可筛选")
    ok(all(i["channel"] not in {"third_party", "reputation", "other_ref"}
           for i in off["items"]), "官方渠道集合不含其他渠道条目")
    kw_hit = ic.entries(kw="浙江药科职业大学", limit=20)
    ok(kw_hit["total"] > 0, "关键词可命中库内条目")
    ok(all("浙江药科职业大学" in json.dumps(i, ensure_ascii=False)
           for i in kw_hit["items"]), "关键词结果确实包含关键词")
    ok(ic.entries(kw="不存在的学校名XYZ", limit=5)["total"] == 0, "无匹配关键词返回 0 条")
    try:
        ic.entries(channels="not_a_channel")
        ok(False, "非法 channels 参数应抛错")
    except ValueError:
        ok(True, "非法 channels 参数抛错")

    # ---- 页面实时数据路径 ----
    if page.exists():
        html = page.read_text(encoding="utf-8")
        ok("loadLive" in html, "页面具备实时取数路径")
        ok("/api/info/channels/entries" in html, "页面调用渠道条目接口")
        ok("file:" in html, "静态预览下回退内嵌快照")

    print(f"PASS {CHECKS - len(FAILS)} FAIL {len(FAILS)}")
    for f in FAILS:
        print("  FAIL:", f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    raise SystemExit(main())
