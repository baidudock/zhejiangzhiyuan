"""把上海电力大学（学院）11 条官方正文页**新增**进索引层 employment_report_index.json。

背景：`employment_index_upgrade.py` 只能把**索引里已有**的 huaue 条目升级为官方，
不能新增条目。上海电力 2014–2024 届的 11 份就业报告此前压根不在索引层
（index 里 0 条），所以即使 status 里有官方正文页，审计的「索引层官方占比」
也看不到它们。

本工具与升级工具同一套证据规则：
  · official_url 主机必须合规（.edu.cn 结尾，或 official_urls.json 已核验的
    *.jysd.com 子域）——不合规一律拒收，宁可不加也不洗白；
  · 同一份报告只认领一次，不制造「同报告双条」；
  · 不猜 URL、不抓页面、不造指标：只用 status 里已经落地的字段。

用法：
  python tools/index_add_shiep_official_20261217.py          # 干跑
  python tools/index_add_shiep_official_20261217.py --apply
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "data" / "employment" / "employment_report_index.json"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
MANIFEST = ROOT / "data" / "employment" / "official_urls.json"

EDU = re.compile(r"\.edu\.cn$", re.I)
JYSD = re.compile(r"\.jysd\.com$", re.I)
TARGET = ("上海电力大学", "上海电力学院")


def host_of(url: str | None) -> str:
    if not url:
        return ""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def verified_jysd() -> set[str]:
    out: set[str] = set()
    if not MANIFEST.exists():
        return out
    for e in json.loads(MANIFEST.read_text(encoding="utf-8")):
        h = host_of(e.get("url"))
        if h:
            out.add(h)
    return out


def evidence_host(url: str | None, jysd_ok: set[str]) -> str:
    h = host_of(url)
    if not h:
        return ""
    if EDU.search(h):
        return h
    if JYSD.search(h) and h in jysd_ok:
        return h
    return ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    index = json.loads(INDEX.read_text(encoding="utf-8"))
    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    jysd_ok = verified_jysd()

    # 索引里已存在的 (校名, 届) —— 同一份报告不重复收录
    existing: set[tuple[str, int]] = set()
    for e in index:
        y = e.get("grad_year")
        if y is None:
            m = re.search(r"(20\d\d)\s*届", e.get("title") or "")
            y = int(m.group(1)) if m else None
        existing.add((e.get("school"), y))

    planned: list[dict] = []
    skipped: list[tuple[str, int, str]] = []
    for s in statuses:
        if s.get("school") not in TARGET:
            continue
        year = s.get("grad_year")
        if not year:
            continue
        if s.get("status") != "ok":
            skipped.append((s["school"], year, f"status={s.get('status')}（非 ok，不入索引）"))
            continue
        if (s["school"], year) in existing:
            skipped.append((s["school"], year, "索引层已有同校同年条目，不重复收录"))
            continue
        ou = s.get("official_url")
        host = evidence_host(ou, jysd_ok)
        if not host:
            pu = s.get("attachment_url") or s.get("pdf_url")
            host = evidence_host(pu, jysd_ok)
            if not host:
                skipped.append((s["school"], year, "官方正文页与附件主机均不合规"))
                continue
            planned.append({
                "school": s["school"], "title": s.get("title"), "url": pu,
                "date": s.get("date"), "index_source": "official_pdf",
                "evidence": f"status.attachment_url 主机 {host}",
            })
            continue
        planned.append({
            "school": s["school"], "title": s.get("title"), "url": ou,
            "date": s.get("date"), "index_source": "official",
            "evidence": f"status.official_url 主机 {host}",
        })

    print(f"索引现有 {len(index)} 条；拟新增 {len(planned)} 条")
    for p in planned:
        print(f"  [{p['index_source']:12s}] {p['school']} {p['date']} "
              f"{host_of(p['url'])}  {p['url'][:70]}")
    if skipped:
        print("\n不新增：")
        for s, y, why in skipped:
            print(f"  - {s} {y}：{why}")

    if not args.apply:
        print("\n（dry-run；加 --apply 写回）")
        return 0

    stamp = time.strftime("%Y%m%d_%H%M")
    bak = INDEX.with_suffix(f".json.bak_{stamp}")
    shutil.copy2(INDEX, bak)
    print(f"\n备份 → {bak.name}")
    index.extend(planned)
    INDEX.write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    from collections import Counter
    print(f"写入完成：索引 {len(index)} 条；来源分布 "
          f"{dict(Counter(e.get('index_source') for e in index))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
