#!/usr/bin/env python3
"""NCSS 发现清单 → 校方原件回源（只做发现与取回，口径闸门一律复用）。

背景：教育部学生服务与素质发展中心的就业质量报告专题页（ncss.cn）汇总了
2023 / 2024 两届**本科院校**的报告入口。它只是发现入口；原件必须回校方
站点取。本脚本按发现清单里已探测为可访问、且域名可信（edu.cn 或官网自证）
的条目，常规请求抓取校方页面上的 PDF，落到 reports/inbox 供人工过闸流程
使用，**不直接写库**。

铁律：
  1. 不绕行：只用常规 HTTP 请求；遇 WAF/验证码/超时即记录终态，不改 UA 伪造、
     不破验证码、不换代理。
  2. 只认校方域：edu.cn 直接接受；非 edu.cn 必须在 `ref_school_website_decision`
     里有官网实际链到的证据，否则跳过。
  3. 不覆盖：已 ok 的报告不动；已存在的 inbox 文件不重复下载。
  4. 不造数：本脚本不抽取、不入库，只把原件放到 inbox 并写台账。

用法：
    python etl/ncss_source_ingest.py plan              # 只列将要做什么
    python etl/ncss_source_ingest.py fetch             # 下载原件到 inbox
    python etl/ncss_source_ingest.py fetch --limit 10
    python etl/ncss_source_ingest.py report            # 打印统计
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

DB = ROOT / "data" / "gaokao.db"
INDEX = ROOT / "data" / "employment" / "ncss_discovery_index.json"
INBOX = ROOT / "data" / "employment" / "reports" / "inbox"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
LEDGER = ROOT / "data" / "employment" / "manual_ingest_ledger.json"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
MAX_BYTES = 60 * 1024 * 1024
CAPTCHA_RE = re.compile(r"验证码|滑动验证|captcha|geetest|安全验证", re.I)


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch(url: str, timeout: int = 40) -> tuple[int, str, str, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.headers.get("Content-Type", ""), r.url, r.read()


def load_index() -> list[dict]:
    data = json.loads(INDEX.read_text(encoding="utf-8"))
    return data["rows"]


def usable(rows: list[dict]) -> list[dict]:
    """可用回源条目：可访问 + 有 PDF + 域名可信 + 在浙招生。"""
    out = []
    for r in rows:
        if r.get("reason") not in ("has_pdf", "direct_pdf"):
            continue
        if r.get("proof") not in ("edu_cn", "self_proof"):
            continue
        if not r.get("in_zj_2026"):
            continue
        out.append(r)
    return out


def existing_ok() -> set[tuple[str, int]]:
    """已经采集成功（ok）的「校名 × 届次」，不重复回源。"""
    if not STATUS.exists():
        return set()
    rows = json.loads(STATUS.read_text(encoding="utf-8"))
    return {(r.get("school"), r.get("grad_year")) for r in rows
            if r.get("status") == "ok"}


def pdf_targets(r: dict) -> list[str]:
    """该条目的 PDF 候选：直链 PDF，或页面上解析出的附件。"""
    if r.get("reason") == "direct_pdf":
        return [r["url"]]
    return list(r.get("pdf_urls") or [])


def fetch_one(r: dict) -> dict:
    out = {"school": r["school"], "year": r["year"], "entry": r["url"],
           "checked_at": datetime.now().isoformat(timespec="seconds")}
    targets = pdf_targets(r)
    if not targets:
        out["result"] = "no_pdf_target"
        return out
    last_err = ""
    for t in targets:
        try:
            status, ctype, final, body = fetch(t)
        except urllib.error.HTTPError as e:
            last_err = f"http_{e.code}"
            continue
        except Exception as e:  # noqa: BLE001
            last_err = type(e).__name__
            continue
        if status != 200 or not body:
            last_err = f"http_{status}"
            continue
        is_pdf = body[:5] == b"%PDF-" or "pdf" in ctype.lower()
        if not is_pdf:
            html = body.decode("utf-8", "replace")
            if CAPTCHA_RE.search(html):
                out["result"] = "captcha_gate"
                out["url"] = t
                return out
            out["result"] = "not_pdf"
            out["url"] = t
            return out
        if len(body) > MAX_BYTES:
            out["result"] = "too_large"
            out["url"] = t
            return out
        INBOX.mkdir(parents=True, exist_ok=True)
        dst = INBOX / f"{r['school']}_{r['year']}.pdf"
        if dst.exists() and dst.stat().st_size > 0:
            out["result"] = "already_present"
            out["path"] = str(dst)
            return out
        dst.write_bytes(body)
        out.update(result="downloaded", path=str(dst), size=len(body),
                   sha256=sha256(dst), url=t, entry_final=final)
        return out
    out["result"] = last_err or "fetch_failed"
    return out


def cmd_plan() -> int:
    rows = usable(load_index())
    ok = existing_ok()
    todo = [r for r in rows if (r["school"], r["year"]) not in ok]
    print(f"可用候选 {len(rows)}，已 ok 跳过 {len(rows) - len(todo)}，待回源 {len(todo)}")
    for r in todo:
        print(f"  {r['year']} {r['school']:20s} {r['host']:32s} "
              f"pdf={r.get('pdf_count')} proof={r.get('proof')}")
    return 0


def cmd_fetch(limit: int) -> int:
    rows = usable(load_index())
    ok = existing_ok()
    todo = [r for r in rows if (r["school"], r["year"]) not in ok]
    if limit:
        todo = todo[:limit]
    ledger = json.loads(LEDGER.read_text(encoding="utf-8")) if LEDGER.exists() else []
    for i, r in enumerate(todo, 1):
        res = fetch_one(r)
        ledger.append({"school": res["school"], "grad_year": res["year"],
                       "action": "ncss_source_fetch", "entry": res["entry"],
                       "result": res["result"], "url": res.get("url"),
                       "path": res.get("path"), "sha256": res.get("sha256"),
                       "note": "NCSS 专题页发现→校方页面常规请求取回，未绕行"})
        print(f"[{i}/{len(todo)}] {res['year']} {res['school']}: {res['result']}"
              + (f" ({res.get('size', 0) // 1024}KB)" if res.get("size") else ""))
        time.sleep(0.2)
    LEDGER.write_text(json.dumps(ledger, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    print(f"台账已写入 {LEDGER}")
    return 0


def cmd_report() -> int:
    rows = usable(load_index())
    c = Counter(r["year"] for r in rows)
    print("可用回源候选", len(rows), dict(c))
    p = Counter(r["province"] for r in rows)
    print("按省", p.most_common())
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("plan", "fetch", "report"))
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    if args.cmd == "plan":
        return cmd_plan()
    if args.cmd == "fetch":
        return cmd_fetch(args.limit)
    return cmd_report()


if __name__ == "__main__":
    raise SystemExit(main())
