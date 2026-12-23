#!/usr/bin/env python3
"""106 条离线新候选的清洗 + 全量只读抽检（2026-12-22）。

铁律：
  - 不写业务库/指标库/真实 status/candidates；只写 data/research 下的只读报告。
  - 普通 GET，限速；不绕验证码/WAF/403；失败如实记录。
  - 先离线清洗（双页标记 + 标题污染修正），再全量抽检。
  - 抽检通过只是候选，是否入库仍需人工拍板 + 快照→干跑→apply→读回。

用法：
    python tools/info_cluster_spotcheck_20261222.py --clean-only
    python tools/info_cluster_spotcheck_20261222.py --fetch --delay 1.5
"""
from __future__ import annotations

import argparse
import json
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / "data" / "research" / "info_cluster_candidates_review_20261222.json"
CLEANED = ROOT / "data" / "research" / "info_cluster_candidates_cleaned_20261222.json"
OUT = ROOT / "data" / "research" / "info_cluster_spotcheck_20261222.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
CTX = ssl._create_unverified_context()
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
URL_IN_TITLE = re.compile(r"https?://\S+", re.I)
# 标题里被误抓进来的「发布日期戳」前缀。每个模式必须完整匹配一个带月/日的日期才剥离，
# 绝不单独匹配数字（否则会把 "2025届" 的 "20" 吃掉变成 "25届"，破坏届次核对）。
LEAD_SYMBOL = re.compile(r"^[\s•·●▪◾○◆]+")
NOISE_PREFIXES = [
    re.compile(r"^\d{1,2}\s+20\d{2}[-./]\d{1,2}\s*"),   # "04 2026.02 " / "26 2025-02 "
    re.compile(r"^\d{1,2}20\d{2}[-./]\d{1,2}\s*"),      # "312026-08 " / "102022-01 "
    re.compile(r"^20\d{2}年\d{1,2}月\d{1,2}日\s*"),      # "2021年01月08日"
    re.compile(r"^20\d{2}[-./]\d{1,2}[-./]\d{1,2}\s*"),  # "2026-01-15"
]
REPORT_KW = ("就业质量", "就业质量年度报告", "年度报告", "就业质量报告", "质量报告", "就业质量年报")


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def title_of(html: str) -> str:
    m = TITLE_RE.search(html or "")
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(1))).strip()[:160] if m else ""


def clean_title(title: str, school: str, grad_year: int) -> tuple[str, str]:
    """返回 (清洗后标题, 清洗说明)。只做保守清洗，不臆造。"""
    orig = str(title or "").strip()
    t = orig
    notes: list[str] = []
    # 去掉混入的第三方 URL
    urls = URL_IN_TITLE.findall(t)
    if urls:
        t = URL_IN_TITLE.sub("", t)
        notes.append(f"去第三方链接{len(urls)}处")
    # 去掉开头符号（无年份风险）
    t2 = LEAD_SYMBOL.sub("", t)
    if t2 != t and t2:
        t = t2
        notes.append("去开头符号")
    # 去掉开头「发布日期戳」：反复剥离，直到没有匹配的完整日期模式
    changed = True
    while changed:
        changed = False
        for pat in NOISE_PREFIXES:
            m = pat.match(t)
            if m and m.end() < len(t):
                t = t[m.end():].strip()
                notes.append("去发布日期戳")
                changed = True
                break
    # 去掉「阅读器安装提示」等明显正文尾巴
    for marker in ("如果您无法在线浏览", "为全面反映毕业生", "积极发挥就业状况", "查看详情"):
        if marker in t:
            t = t.split(marker)[0].strip()
            notes.append("去正文尾巴")
            break
    # 收敛到「届/年 + 就业质量...报告」的合理长度，但保留校名
    if len(t) > 60 and any(k in t for k in REPORT_KW):
        idx = min([t.find(k) for k in REPORT_KW if t.find(k) >= 0])
        head = t[:idx]
        # 保留校名前缀（若头部已有校名）
        core = re.sub(r"(学院|大学|学校|职业|技术|职业技术)$", "", school or "")
        keep = head if (core and core in head) else (school or "")
        tail_start = idx
        # 取到第一个「报告/年报/数据年报」结束
        for k in sorted(REPORT_KW, key=len, reverse=True):
            j = t.find(k, tail_start)
            if j >= 0:
                tail = t[j:j + len(k)]
                t = (keep + tail).strip() if keep else tail
                notes.append("收敛报告名")
                break
    t = re.sub(r"\s+", " ", t).strip()
    if t == orig:
        return t, ""
    return t, "; ".join(notes) or "规范化空白"


def mark_dup_groups(cands: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    g: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    for c in cands:
        g[(c["school"], c["grad_year"])].append(c)
    dup = {}
    for (school, year), rows in g.items():
        if len(rows) > 1:
            key = f"{school}|{year}"
            dup[key] = rows
            for i, r in enumerate(rows, 1):
                r["dup_group"] = key
                r["dup_member"] = i
    return dup


def clean_stage() -> int:
    doc = json.loads(LEDGER.read_text(encoding="utf-8"))
    cands = doc["candidates"]
    dup = mark_dup_groups(cands)
    clean_notes: list[dict[str, Any]] = []
    for c in cands:
        new_title, note = clean_title(c["title"], c["school"], c["grad_year"])
        if note:
            clean_notes.append({"school": c["school"], "grad_year": c["grad_year"],
                                "old": c["title"], "new": new_title, "note": note,
                                "url": c["url"]})
            c["title_raw"] = c["title"]
            c["title"] = new_title
            c["title_cleaned"] = True
    out = {
        "generated_at": now(),
        "source": str(LEDGER.relative_to(ROOT)),
        "policy": "离线清洗：双页标记 + 标题保守修正；未联网、未写业务库/指标库。",
        "summary": {
            "total_candidates": len(cands),
            "dup_groups": len(dup),
            "dup_candidates": sum(len(v) for v in dup.values()),
            "cleaned_titles": len(clean_notes),
            "candidate_schools": len({c["school"] for c in cands}),
        },
        "dup_groups": {k: [{"url": r["url"], "title": r["title"]} for r in v]
                       for k, v in dup.items()},
        "clean_notes": clean_notes,
        "candidates": cands,
    }
    CLEANED.write_text(json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(out["summary"], ensure_ascii=False))
    print("清洗标题：")
    for n in clean_notes:
        print(f"  {n['school']} {n['grad_year']} [{n['note']}]")
        print(f"    旧: {n['old'][:100]}")
        print(f"    新: {n['new'][:100]}")
    print("双页组：")
    for k, v in dup.items():
        print(f"  {k}: {len(v)} 条")
    print("报告:", CLEANED.relative_to(ROOT))
    return 0


def simple_get(url: str, timeout: int = 15) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept": "text/html,application/xhtml+xml,application/pdf,*/*;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        raw = r.read(400_000)
        return {"status": r.status, "final_url": r.geturl(),
                "content_type": (r.headers.get("Content-Type") or "").lower(),
                "html": raw.decode("utf-8", "ignore") if b"<html" in raw[:4000].lower()
                        or b"<!doctype" in raw[:4000].lower() else "",
                "bytes": len(raw)}


def fetch_bounded(url: str, attempts: int = 3, backoff: float = 2.0) -> dict[str, Any]:
    last = ""
    for i in range(attempts):
        try:
            return simple_get(url)
        except urllib.error.HTTPError as e:
            # 403/404/412 等如实记录，不绕行、不重试
            return {"status": e.code, "final_url": url, "content_type": "",
                    "html": "", "bytes": 0, "error": f"HTTP {e.code}（不绕行）"}
        except urllib.error.URLError as e:
            reason = e.reason
            last = f"URLError: {reason}"
            if isinstance(reason, socket.gaierror):
                break
            if i + 1 < attempts:
                time.sleep(backoff)
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
            break
    return {"status": None, "final_url": url, "content_type": "",
            "html": "", "bytes": 0, "error": last[:160]}


def fetch_stage(delay: float, limit: int, only_years: set[int] | None) -> int:
    doc = json.loads(CLEANED.read_text(encoding="utf-8"))
    cands = doc["candidates"]
    picked = [c for c in cands if (not only_years or c["grad_year"] in only_years)]
    if limit > 0:
        picked = picked[:limit]
    rows: list[dict[str, Any]] = []
    print(f"全量抽检 {len(picked)} 条（delay={delay}s，不绕 WAF/验证码）", flush=True)
    for i, c in enumerate(picked, 1):
        r = fetch_bounded(c["url"])
        page_title = title_of(r.get("html") or "")
        blob = f"{c['title']} {page_title}"
        school = (c["school"] or "").strip()
        core = re.sub(r"(学院|大学|学校|职业|技术|职业技术)$", "", school)
        title_ok = bool(core and core in blob) or bool(page_title and school in page_title)
        year_ok = str(c["grad_year"]) in blob or str(c["grad_year"] + 1) in blob
        is_pdf = "application/pdf" in (r.get("content_type") or "") or \
                 c["url"].lower().split("?")[0].endswith(".pdf")
        if r.get("status") == 200 and title_ok and year_ok:
            verdict = "pass_pdf" if is_pdf else "pass_html"
        elif r.get("status") == 200:
            verdict = "review_title_or_year"
        elif r.get("status"):
            verdict = "blocked"
        else:
            verdict = "fetch_error"
        rows.append({
            "school": school, "grad_year": c["grad_year"], "title": c["title"],
            "url": c["url"], "via": c.get("via"),
            "dup_group": c.get("dup_group", ""), "dup_member": c.get("dup_member", 0),
            "http_status": r.get("status"), "content_type": r.get("content_type", ""),
            "final_url": r.get("final_url", c["url"]), "page_title": page_title,
            "bytes": r.get("bytes", 0), "is_pdf": is_pdf,
            "title_ok": title_ok, "year_ok": year_ok, "verdict": verdict,
            "error": r.get("error", ""),
        })
        flag = "P" if verdict.startswith("pass") else ("R" if verdict.startswith("review") else "X")
        print(f"[{i:3d}/{len(picked)}] {flag} {str(r.get('status')):>4} "
              f"{c['grad_year']} {school[:12]:14s} {verdict:20s} {page_title[:40]}", flush=True)
        if i < len(picked):
            time.sleep(delay)

    summary = {
        "sampled": len(rows),
        "by_verdict": dict(Counter(r["verdict"] for r in rows)),
        "by_year": dict(sorted(Counter(r["grad_year"] for r in rows).items())),
        "by_http": dict(sorted(Counter(str(r["http_status"]) for r in rows).items())),
        "policy": "只读抽检：普通 GET、限速；不绕验证码/WAF/403；不写 status/candidates/指标库；过闸需人工拍板。",
    }
    OUT.write_text(json.dumps({
        "generated_at": now(), "source": str(CLEANED.relative_to(ROOT)),
        "summary": summary, "rows": rows}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    print("报告:", OUT.relative_to(ROOT))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--clean-only", action="store_true")
    ap.add_argument("--fetch", action="store_true")
    ap.add_argument("--delay", type=float, default=1.5)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--years", default="", help="逗号分隔，仅抽检指定届次")
    args = ap.parse_args()
    if args.clean_only:
        return clean_stage()
    if args.fetch:
        years = {int(y) for y in args.years.split(",") if y.strip()} or None
        return fetch_stage(args.delay, args.limit, years)
    print("请指定 --clean-only 或 --fetch")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
