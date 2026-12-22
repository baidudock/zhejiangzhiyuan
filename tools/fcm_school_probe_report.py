#!/usr/bin/env python3
"""汇总 `data/registry/fcm_school_probe.json` 的可得性探测结果（只读）。

输出：
  1. verdict × 主管部门 交叉表；
  2. 各 verdict 的学校清单与最强证据（附件 / 表格行数 / 名单窗口命中）；
  3. 可选输出可直接粘进评估报告的 Markdown 明细（--md）。

「表格型」31 所按人工复核分为四档（见 TABLE_TIER）：
  full    全校累计/完整名单（含级别或年度列，可直接解析）
  year    单年/单批次名单（需逐年拼接）
  college 学院级局部名单（需多学院合并）
  draft   校内申报/初评公示（非最终认定名单，不可直接入库）

用法：
    python tools/fcm_school_probe_report.py            # 终端摘要
    python tools/fcm_school_probe_report.py --md out.md
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "data" / "registry" / "fcm_school_probe.json"
ORDER = ["file", "table", "list", "news", "none", "blocked"]
CN = {"file": "附件", "table": "表格", "list": "正文枚举", "news": "仅新闻",
      "none": "无结果", "blocked": "被拦截/待复核"}

TABLE_TIER = {
    "full": ["上海交通大学", "上海外国语大学", "上海财经大学", "东北大学", "中南民族大学",
             "中国地质大学(北京)", "中央财经大学", "北京交通大学", "北京航空航天大学",
             "华中农业大学", "华中师范大学", "华侨大学", "吉林大学", "同济大学",
             "武汉大学", "河北大学", "西安交通大学", "青海大学"],
    "year": ["中国石油大学(华东)", "中国矿业大学", "云南大学", "北京师范大学",
             "北京语言大学", "北方民族大学", "宁夏大学", "浙江大学"],
    "college": ["中国地质大学(武汉)", "武汉理工大学", "西北农林科技大学"],
    "draft": ["南京航空航天大学", "西安电子科技大学"],
}
TIER_CN = {"full": "全校累计/完整名单", "year": "单年/单批次名单",
           "college": "学院级局部名单", "draft": "校内申报/初评公示（不可入库）"}


def tier_of(school: str) -> str:
    for k, names in TABLE_TIER.items():
        if school in names:
            return k
    return "other"


LIST_OK = re.compile(r"(新增|获批|入选|增至|公布|名单|获评|获)")
LIST_NO = re.compile(r"(招生|专业介绍|概况|实验教学|中心|我院|首页|介绍)")


def evidence(s: dict) -> str:
    pages = [p for p in s.get("pages", []) if p.get("ok")]
    if s.get("file_links"):
        a = s["file_links"][0]
        return f"[{a['label'][:44]}]({a['href']})"
    tabs = [p for p in pages if p.get("table_major_rows", 0) >= 5
            and (p.get("mentions_national") or p.get("mentions_provincial")
                 or "一流本科专业建设点" in ((p.get("title") or "") + (p.get("snippet") or "")))]
    if s.get("verdict") == "list":
        qual = [p for p in pages if p.get("list_window_hits", 0) >= 10
                and LIST_OK.search(p.get("title") or "") and not LIST_NO.search(p.get("title") or "")]
        if qual:
            p = max(qual, key=lambda x: x.get("list_window_hits", 0))
            return f"正文枚举 ~{p['list_window_hits']} 专业 [{(p.get('title') or '')[:36]}]({p['url']})"
    if tabs:
        p = max(tabs, key=lambda x: x.get("table_major_rows", 0))
        return f"{p['table_major_rows']} 行表格 {p['url']}"
    lst = [p for p in pages if p.get("list_window_hits", 0) >= 10]
    if lst:
        p = max(lst, key=lambda x: x.get("list_window_hits", 0))
        return f"正文枚举 ~{p['list_window_hits']} 专业 {p['url']}"
    if pages:
        p = max(pages, key=lambda x: x.get("major_hits", 0))
        return f"{(p.get('title') or '')[:40]} {p['url']}"
    return ""


def table_row(s: dict) -> str:
    """表格型学校的 Markdown 行：学校 | 主管部门 | 行数 | 表头 | 级别列 | 链接"""
    tabs = [p for p in s["pages"] if p.get("ok") and p.get("table_major_rows", 0) >= 5]
    if not tabs:
        return f"| {s['school']} | {s['group']} | - | - | - | - |"
    p = max(tabs, key=lambda x: x.get("table_major_rows", 0))
    t = max(p.get("tables", [{}]), key=lambda x: x.get("major_rows", 0)) if p.get("tables") else {}
    hdr = "/".join(t.get("headers", [])[:5]).replace("|", "/")
    lv = t.get("level_counts") or {}
    lv_s = "、".join(f"{k}{v}" for k, v in lv.items()) or "无级别列"
    return (f"| {s['school']} | {s['group']} | {p['table_major_rows']} | {hdr} | "
            f"{lv_s} | [链接]({p['url']}) |")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(SRC))
    ap.add_argument("--md", default="")
    args = ap.parse_args()
    data = json.loads(Path(args.src).read_text(encoding="utf-8"))
    schools = data["schools"]
    verdict = Counter(s["verdict"] for s in schools)
    print(f"captured_at={data.get('captured_at')}  universe={data.get('universe')}  "
          f"probed={len(schools)}")
    print("verdict:", {k: verdict.get(k, 0) for k in ORDER if verdict.get(k)})

    cross: dict[str, Counter] = defaultdict(Counter)
    for s in schools:
        cross[s["group"]][s["verdict"]] += 1
    print("\n== 主管部门 × verdict ==")
    lines_md = ["| 主管部门 | 已探 | " + " | ".join(CN[k] for k in ORDER) + " |",
                "|---|---:|" + "---:|" * len(ORDER)]
    for g in sorted(cross, key=lambda x: -sum(cross[x].values())):
        c = cross[g]
        row = f"| {g} | {sum(c.values())} | " + " | ".join(str(c.get(k, 0)) for k in ORDER) + " |"
        print(row)
        lines_md.append(row)
    print("\n== 明细 ==")
    md = list(lines_md)
    for v in ORDER:
        sub = [s for s in schools if s["verdict"] == v]
        if not sub:
            continue
        print(f"\n--- {CN[v]} ({len(sub)}) ---")
        md.append("")
        md.append(f"### {CN[v]}（{len(sub)} 所）")
        md.append("")
        if v == "table":
            for k in ["full", "year", "college", "draft", "other"]:
                grp = sorted([s for s in sub if tier_of(s["school"]) == k],
                             key=lambda x: x["school"])
                if not grp:
                    continue
                print(f"  [{TIER_CN.get(k, k)}] {len(grp)} 所")
                md.append(f"**{TIER_CN.get(k, k)}（{len(grp)} 所）**")
                md.append("")
                md.append("| 学校 | 主管部门 | 行数 | 表头 | 级别统计 | 链接 |")
                md.append("|---|---|---:|---|---|---|")
                for s in grp:
                    row = table_row(s)
                    print("   ", row[:150])
                    md.append(row)
                md.append("")
        else:
            md.append("| 学校 | 主管部门 | 代表页面 |")
            md.append("|---|---|---|")
            for s in sorted(sub, key=lambda x: x["school"]):
                ev = evidence(s).replace("|", "/").replace("\n", " ")
                print(f"{s['verdict']:<7} {s['school']:<11} {s['group']:<12} {ev[:110]}")
                md.append(f"| {s['school']} | {s['group']} | {ev} |")
    if args.md:
        Path(args.md).write_text("\n".join(md) + "\n", encoding="utf-8")
        print("\nMarkdown 明细已写入:", args.md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
