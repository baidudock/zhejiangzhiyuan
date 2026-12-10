"""G-19 候选指标 → employment_seed 生成器（不直接写业务库）。

从 data/employment/employment_report_candidates.json 中挑选可复核的指标，
生成 data/employment_report_seed.json，供 employment_import.py 合并导入。

筛选策略（宁缺毋滥）：
- 只收 2023 届及以后；
- 只收明确标签（毕业去向落实率 / 升学率 / 省内就业 / 月收入等）；
- 同一「学校×届别×指标×学历」只保留语境最强的一条；
- 来源按托管域名分级：edu.cn → official_school，其余 → media_quote。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
CANDIDATES = ROOT / "data" / "employment" / "employment_report_candidates.json"
OUT = ROOT / "data" / "employment_report_seed.json"

ACCEPT_LABELS = {
    # ★ 2026-12-09（G-19）：`毕业去向落实率` 与 `就业率` 是**两个不同口径**，
    #   必须分成两个指标码，否则同一列里混着宽窄两种定义，学校之间不可比。
    #   宽口径 = 毕业去向落实率（含升学/出国/灵活就业/待就业中已落实部分）
    #   窄口径 = 就业率（仅签约就业）
    #   实测旧版把两者都映射到 employment_rate：校级 115 行里 91 行是宽口径、
    #   只有 12 行是窄口径，两者数值差 1~3 个百分点但含义完全不同。
    "graduation_rate": {"毕业去向落实率", "去向落实率", "毕业去向落实比例",
                        "初次毕业去向落实率", "毕业去向率"},
    "employment_rate": {"就业率", "初次就业率", "总体就业率", "年终就业率"},
    "further_study_rate": {"升学率", "国内外升学率", "国内升学率", "境内升学率", "深造率", "继续深造比例"},
    "overseas_study_rate": {"出国(境)", "出国（境）", "出国出境", "境外升学", "出国留学", "海外升学"},
    "region_zhejiang_share": {"省内就业", "留浙就业", "在浙就业", "浙江省就业", "省内就业占比"},
    "avg_monthly_salary": {"平均月收入", "月均收入", "平均月起薪", "平均薪酬", "月收入"},
}


def source_type(url: str) -> str:
    host = urlparse(url).hostname or ""
    return "official_school" if host.endswith("edu.cn") else "media_quote"


# 标签 → 指标码 的反查表。以**原文标签**为唯一依据反推指标码。
LABEL_TO_CODE: dict[str, str] = {}
for _code, _labels in ACCEPT_LABELS.items():
    for _lb in _labels:
        LABEL_TO_CODE.setdefault(_lb, _code)


def resolve_code(c: dict) -> str | None:
    """按原文标签反推指标码，**不信候选自带的 metric_code**。

    候选 JSON 是早期抽取产物，把「毕业去向落实率」和「就业率」都写成了
    employment_rate。若沿用候选的 metric_code，那么即使 ACCEPT_LABELS 拆开了，
    `acceptable()` 也会因为 `label not in ACCEPT_LABELS['employment_rate']`
    把宽口径的 170 条全部丢掉——拆字典反而变成「删数据」。
    所以这里必须先按标签改码，再做可接受性判断。
    """
    return LABEL_TO_CODE.get(c.get("label") or "")


def acceptable(c: dict) -> bool:
    yr = c.get("grad_year")
    if not yr or yr < 2023:
        return False
    if c.get("label") not in ACCEPT_LABELS.get(c["metric_code"], set()):
        return False
    snip = c.get("snippet", "")
    if c["metric_code"] in ("employment_rate", "graduation_rate") and (
            "省内生源" in snip or "省外生源" in snip):
        return False
    if c["metric_code"] == "region_zhejiang_share" and ("省内生源" in snip or "省外生源" in snip):
        return False
    if c["metric_code"] == "overseas_study_rate" and "升学" not in snip and "留学" not in snip:
        return False
    return True


def score(c: dict) -> int:
    snip = c.get("snippet", "")
    s = 0
    if "学校" in snip:
        s += 3
    if "总体" in snip or "全校" in snip:
        s += 2
    if c.get("confidence") == "high":
        s += 1
    if "系为" in snip or ("学院" in snip and "学校" not in snip):
        s -= 3
    return s


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-year", type=int, default=2023)
    args = ap.parse_args()

    rows = json.loads(CANDIDATES.read_text(encoding="utf-8"))
    groups: dict[tuple, list[dict]] = defaultdict(list)
    skipped_no_label = 0
    for c in rows:
        code = resolve_code(c)
        if not code:
            skipped_no_label += 1
            continue
        c = {**c, "metric_code": code}
        if not acceptable(c) or c["grad_year"] < args.min_year:
            continue
        key = (c["school"], c["grad_year"], code, c["level_scope"])
        groups[key].append(c)

    sources: dict[str, dict] = {}
    metrics: list[dict] = []
    for key, items in sorted(groups.items()):
        best = sorted(items, key=lambda c: (score(c), -len(c["snippet"])), reverse=True)[0]
        url = best["source_url"]
        sid = "G19_" + hashlib.md5(url.encode("utf-8")).hexdigest()[:8]
        stype = source_type(url)
        sources[sid] = {
            "title": best["source_title"],
            "publisher": "高校就业质量年度报告（华禹索引，附件原文）",
            "date": None,
            "url": url,
            "type": stype,
        }
        metrics.append({
            "school": key[0],
            "metric_code": key[2],
            "grad_year": key[1],
            "level_scope": key[3],
            "value": best["value"],
            "unit": best["unit"],
            "source": sid,
            "confidence": "high" if stype == "official_school" else "medium",
            "note": f"[G-19] 原文标签「{best['label']}」：" + best["snippet"][:110],
        })

    OUT.write_text(json.dumps({
        "meta": {
            "version": "1.0",
            "compiled_at": "2026-12-06",
            "principle": "候选来自就业质量报告 PDF 原文；按学校×届别×指标×学历取语境最强的一条。",
        },
        "sources": sources,
        "employment_metrics": metrics,
        "occupation_salaries": [],
        "major_outlooks": [],
    }, ensure_ascii=False, indent=1), encoding="utf-8")

    from collections import Counter

    print("sources", len(sources), "metrics", len(metrics))
    print("by code", Counter(m["metric_code"] for m in metrics))
    print("by label", Counter(m["note"].split("」")[0].split("「")[-1] for m in metrics))
    print("by school", len(set(m["school"] for m in metrics)))
    print("无标签跳过", skipped_no_label)
    print("saved", OUT)


if __name__ == "__main__":
    raise SystemExit(main())
