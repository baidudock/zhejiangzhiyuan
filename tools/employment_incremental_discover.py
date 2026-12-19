#!/usr/bin/env python3
"""P1b：就业报告的增量渠道再发现（只读、离线、不写库、不绕行）。

重挖本地已有的官方发现索引与阻断台账，输出：
  - 尚未入队的同年校方报告线索（全部带原件 URL）
  - 4.3 节六条官方渠道在现有数据里的覆盖情况
  - 阻断记录按「取不到 / 解析不出 / 需人工补件」分类的台账

**不做**：不抓旧死链、不绕验证码/403、不把 huaue/eol 当权威源、
不写 status/candidates/指标库、不自动过闸或 upsert。

用法：
    python tools/employment_incremental_discover.py
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
import urllib.parse
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import blocked_link_rediscover as B  # noqa: E402
from employment_report_discover import ALT_DOMAINS  # noqa: E402

BASE = ROOT / "data" / "employment"
STATUS = BASE / "employment_report_status.json"
OUT = BASE / "incremental_discovery_20261217.json"
INDEX = BASE / "employment_report_index.json"
SOURCES = BASE / "official_report_sources.json"
AUTH = ROOT / "data" / "registry" / "authority_sources.csv"

THIRD_PARTY = ("huaue.com", "eol.cn", "wenku.baidu", "baijiahao", "mp.weixin.qq.com")

CHANNELS = {
    "ncss_topic": "NCSS 全国本科毕业生就业质量报告专题",
    "zjzs": "浙江省教育考试院 / 省厅通报",
    "school_site": "校方官网信息公开 / 就业网",
    "school_wechat": "校方官微历史文章",
    "quality_report": "本科教学质量报告 / 职业教育质量年度报告",
    "manual_supplement": "阻断原件人工补件（线下）",
}


def load(p: Path) -> Any:
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None


def host(u: str | None) -> str:
    return (urllib.parse.urlparse(u or "").hostname or "").lower()


def is_official_school_url(u: str | None) -> bool:
    h = host(u)
    if not h or any(k in h for k in THIRD_PARTY):
        return False
    if h.endswith(".edu.cn"):
        return True
    return any(h == d or h.endswith("." + d) for d in ALT_DOMAINS)


def norm(u: str | None) -> str:
    return B.norm(u)


def iter_index_reports() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    idx1 = load(BASE / "xxgk_discovery_index.json") or {}
    for r in idx1.get("rows", []):
        for x in (r.get("reports") or []):
            out.append({"school": r.get("school"), **x, "via": "xxgk_discovery"})
    idx2 = load(BASE / "xxgk_second_hop_index.json") or {}
    for r in idx2.get("rows", []):
        for x in (r.get("reports") or []):
            out.append({"school": r.get("school"), **x, "via": "xxgk_second_hop"})
    for name in ("blocked_relink_index.json", "blocked_relink_deep_index.json",
                 "blocked_relink_deep_with_url_index.json"):
        d = load(BASE / name) or {}
        for r in d.get("rows", []):
            for x in (r.get("new_links") or []):
                out.append({"school": r.get("school"), **x,
                            "via": name.removesuffix(".json")})
    return out


def channel_coverage(statuses: list[dict[str, Any]], reports: list[dict[str, Any]]) -> dict[str, int]:
    ncss = sum(1 for r in reports if "ncss" in str(r.get("url", "")).lower())
    zjzs = sum(1 for s in statuses
               if "zjzs" in str(s.get("found_by") or s.get("source") or "").lower()
               or "zjzs.net" in str(s.get("index_url") or "").lower())
    school = sum(1 for s in statuses
                 if is_official_school_url(s.get("official_url") or s.get("pdf_url")))
    wechat = sum(1 for s in statuses
                 if "mp.weixin" in str(s.get("official_url") or s.get("pdf_url") or ""))
    quality = sum(1 for r in reports
                  if ("教学质量报告" in str(r.get("title") or "")
                      or "职业教育质量年度报告" in str(r.get("title") or ""))
                  and "就业质量" not in str(r.get("title") or ""))
    return {"ncss_topic": ncss, "zjzs": zjzs, "school_site": school,
            "school_wechat": wechat, "quality_report": quality,
            "manual_supplement": 0}


def blocked_ledger(statuses: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for i, s in enumerate(statuses):
        if s.get("status") not in ("no_pdf_link", "pdf_error", "image_pdf"):
            continue
        blob = " ".join(str(s.get(k) or "") for k in
                        ("error", "dedup_note", "status", "note", "source_type"))
        if "captcha" in blob or "验证码" in blob or "412" in blob or "403" in blob:
            kind = "取不到（验证码/WAF）"
        elif any(k in blob for k in ("404", "SSL", "EOF", "502", "Tunnel", "timeout")):
            kind = "取不到（原件不可达）"
        elif s.get("status") == "image_pdf" or "图鉴" in blob or "一图" in blob:
            kind = "解析不出（图片型/需 OCR）"
        elif s.get("status") == "no_pdf_link":
            kind = "取不到（校方无 PDF 链接）"
        else:
            kind = "需回原件核对"
        rows.append({"status_index": i, "school": s.get("school"),
                     "grad_year": s.get("grad_year"), "status": s.get("status"),
                     "category": kind,
                     "evidence": blob.strip()[:220] or "无明细，保持诚实缺口"})
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--check-only", action="store_true")
    args = ap.parse_args()

    statuses = load(STATUS) or []
    known = set()
    for s in statuses:
        for k in ("official_url", "pdf_url", "index_url"):
            if s.get(k):
                known.add(norm(s[k]))
    for r in (load(INDEX) or []):
        if r.get("url"):
            known.add(norm(r["url"]))

    reports = iter_index_reports()
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in reports:
        u = norm(r.get("url"))
        title = str(r.get("title") or "")
        y = r.get("grad_year")
        if not u or u in seen or u in known:
            continue
        if not isinstance(y, int) or y < 2021:
            continue
        if not is_official_school_url(u):
            continue  # 第三方转载/官微不当权威原件
        if r.get("school_level") is False:
            continue
        if not B.looks_like_report(title):
            continue
        seen.add(u)
        candidates.append({"school": r.get("school"), "grad_year": y,
                           "title": title, "url": u, "via": r.get("via"),
                           "school_level": r.get("school_level", True)})

    ledger = blocked_ledger(statuses)
    cov = channel_coverage(statuses, reports)
    doc = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "policy": ("只读离线再发现：不重抓旧死链、不绕验证码/403、"
                   "huaue/eol 不当权威源、不写 status/candidates/指标库；"
                   "候选需抽检通过并经人工拍板后才可抽取过闸"),
        "summary": {
            "status_rows": len(statuses),
            "index_report_links": len(reports),
            "new_candidates": len(candidates),
            "candidate_schools": len({c["school"] for c in candidates}),
            "blocked_rows": len(ledger),
            "blocked_by_category": dict(Counter(r["category"] for r in ledger)),
            "channel_coverage": cov,
        },
        "channel_names": CHANNELS,
        "candidates": sorted(candidates, key=lambda x: (x["school"] or "", x["grad_year"])),
        "blocked_ledger": ledger,
    }
    print(json.dumps(doc["summary"], ensure_ascii=False))
    if not args.check_only:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n",
                            encoding="utf-8")
        print(f"台账写入 {args.out.relative_to(ROOT)}（未写 status/指标库）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
