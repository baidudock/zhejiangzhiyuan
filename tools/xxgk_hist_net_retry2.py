#!/usr/bin/env python3
"""41 条下载失败的只读低频二次复测（用户选 1）。

复用 `tools/xxgk_hist_targeted_recover.py` 的失败队列与闸门：
  - 只测 retry_net 组里**仍无可用缓存文本**的记录；
  - 每条只按**原 URL** 请求一次（带 Referer），不再试 http/https 变体，
    不识别/不绕过验证码，不换第三方转载；超时 12s、间隔 1.2s；
  - 成功文本只写三层缓存 `data/employment/xxgk_recovered/<tag>.txt`；
  - **不写 status / candidates 清单 / DB**，新候选只在报告里单列，待拍板。

输出：`data/employment/xxgk_hist_net_retry2_20261219.json`
"""
from __future__ import annotations

import argparse
import collections
import hashlib
import importlib.util
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "data" / "employment"
STATUS = BASE / "employment_report_status.json"
CAND_JSON = BASE / "xxgk_hist_2019_2022_candidates_dryrun.json"
DB = ROOT / "data" / "gaokao.db"
OUT = BASE / "xxgk_hist_net_retry2_20261219.json"
DELAY2 = 1.2
TIMEOUT = 12


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# 二次人工口径复核：闸门已过，但仍要抓「学院级数据被标成全体」这类漏网。
SUBGROUP_NEAR = re.compile(r"([\u4e00-\u9fa5]{2,8}学院|[\u4e00-\u9fa5]{2,6}系所)")
WHOLE_HINT = re.compile(r"全校|全体毕业生|毕业生总体|全校毕业生")


def review_candidates(report: dict) -> None:
    flags = []
    for c in report.get("new_candidates_not_merged", []):
        snippet = c.get("snippet") or ""
        m = re.search(re.escape(str(c.get("value"))), snippet)
        ctx = snippet[max(0, m.start() - 100): m.end() + 100] if m else snippet[:200]
        hit = SUBGROUP_NEAR.search(ctx)
        if c.get("level_scope") == "全体" and hit and not WHOLE_HINT.search(ctx):
            flags.append({
                "school": c.get("school"), "grad_year": c.get("grad_year"),
                "metric_code": c.get("metric_code"), "value": c.get("value"),
                "matched": hit.group(0), "context": ctx,
                "reason": "价值邻近出现学院/系所子群，且无全校量词；疑似子群被误标全体，暂不采信",
            })
    report["manual_caliber_flags"] = flags
    report.setdefault("summary", {})["manual_flagged"] = len(flags)


def original_error(body: str) -> str:
    m = re.search(r"下载失败\s+([A-Za-z]+)(?:\s+\(([^)]+)\))?", body)
    if not m:
        return "unknown"
    return m.group(1) + (f"({m.group(2)})" if m.group(2) else "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--review-only", action="store_true",
                    help="只给已有报告补口径复核标记，不联网、不重跑")
    args = ap.parse_args()
    if args.review_only:
        d = json.loads(OUT.read_text(encoding="utf-8"))
        review_candidates(d)
        OUT.write_text(json.dumps(d, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print("口径复核标记", d["summary"]["manual_flagged"], "条；未联网")
        for f in d["manual_caliber_flags"]:
            print(f"  {f['school']} {f['grad_year']} {f['metric_code']} {f['value']} "
                  f"← {f['matched']}")
        return 0

    status_sha = sha(STATUS)
    cand_sha = sha(CAND_JSON)
    db_sha = sha(DB)

    hr = load_module("hist_recover_retry2", ROOT / "tools" / "xxgk_hist_targeted_recover.py")
    orig_get = hr.get

    def bounded_get(url: str, referer: str = "", timeout: int = TIMEOUT):
        return orig_get(url, referer=referer, timeout=timeout)

    hr.get = bounded_get  # fetch_text 内部调用，统一 12s 超时

    tg = hr.targets()
    items = tg["retry_net"]
    print(f"retry_net 原队列 {len(items)} 条；低频间隔 {DELAY2}s / 超时 {TIMEOUT}s", flush=True)

    rows = []
    new_candidates = []
    for n, (idx, rec, body) in enumerate(items, 1):
        url = rec.get("pdf_url") or rec.get("official_url") or ""
        tag = hr.safe_name(f"{rec['school']}_{rec.get('grad_year')}")
        tp = hr.RECOVERED / f"{tag}.txt"
        domain = urlparse(url).netloc if url else "(no_url)"
        err0 = original_error(body)

        if tp.exists() and len(re.sub(r"\s+", "", tp.read_text(encoding="utf-8"))) >= hr.MIN_TEXT:
            rows.append({"idx": idx, "school": rec["school"], "grad_year": rec.get("grad_year"),
                         "domain": domain, "original_error": err0,
                         "new_state": "cached_ok", "text_chars": 0, "kept": 0})
            print(f"[{n}/{len(items)}] {rec['school']} {rec.get('grad_year')} 缓存已有文本，跳过",
                  flush=True)
            continue

        if not url:
            rows.append({"idx": idx, "school": rec["school"], "grad_year": rec.get("grad_year"),
                         "domain": domain, "original_error": err0,
                         "new_state": "no_url", "text_chars": 0, "kept": 0})
            continue

        if n > 1:
            time.sleep(DELAY2)
        state = ""
        text = None
        try:
            text, state = hr.fetch_text(url, url)
        except Exception as exc:  # noqa: BLE001
            state = f"error:{type(exc).__name__}"

        chars = len(re.sub(r"\s+", "", text)) if text else 0
        kept, dropped = [], 0
        if text and state == "ok":
            tp.parent.mkdir(parents=True, exist_ok=True)
            tp.write_text(text, encoding="utf-8")
            kept, dropped = hr.gate_text(text, rec, url)
            new_candidates.extend(hr.norm_c(c, rec, "retry_net2") for c in kept)
        rows.append({
            "idx": idx, "school": rec["school"], "grad_year": rec.get("grad_year"),
            "domain": domain, "original_error": err0, "new_state": state,
            "text_chars": chars, "kept": len(kept), "dropped": dropped,
            "url": url,
        })
        print(f"[{n}/{len(items)}] {rec['school']} {rec.get('grad_year')} "
              f"{domain} {err0} -> {state} ({chars}字, 过闸{len(kept)})", flush=True)

    by_domain = collections.Counter(r["domain"] for r in rows)
    by_error0 = collections.Counter(r["original_error"] for r in rows)
    by_state = collections.Counter(r["new_state"] for r in rows)
    cross = collections.Counter((r["domain"], r["new_state"]) for r in rows)

    report = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "scope": "retry_net 组只读低频二次复测（原 URL 单次重试，不变体/不绕验证码/不写库）",
        "read_only": True,
        "db_written": False,
        "status_written": False,
        "candidates_json_written": False,
        "policy": {
            "attempts_per_url": 1,
            "no_variants": True,
            "no_captcha_solve_or_bypass": True,
            "no_third_party_substitute": True,
            "delay_seconds": DELAY2,
            "timeout_seconds": TIMEOUT,
        },
        "summary": {
            "queue": len(items),
            "cached_skipped": by_state["cached_ok"],
            "attempted": len(items) - by_state["cached_ok"] - by_state["no_url"],
            "new_text_recovered": sum(1 for r in rows if r["new_state"] == "ok"),
            "new_candidates": len(new_candidates),
            "by_domain": dict(by_domain.most_common()),
            "by_original_error": dict(by_error0.most_common()),
            "by_new_state": dict(by_state.most_common()),
            "domain_state_cross": {f"{d}|{s}": c for (d, s), c in cross.most_common()},
        },
        "rows": rows,
        "new_candidates_not_merged": new_candidates,
        "integrity": {
            "status_sha_before": status_sha, "status_sha_after": sha(STATUS),
            "candidates_sha_before": cand_sha, "candidates_sha_after": sha(CAND_JSON),
            "db_sha_before": db_sha, "db_sha_after": sha(DB),
        },
    }
    review_candidates(report)
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    s = report["summary"]
    print("\n== 二次复测汇总 ==")
    print("队列", s["queue"], "缓存跳过", s["cached_skipped"], "实重试", s["attempted"])
    print("新恢复文本", s["new_text_recovered"], "新候选（未并入清单）", s["new_candidates"])
    print("按新终态:", s["by_new_state"])
    print("按原错误:", s["by_original_error"])
    print("按域名:", s["by_domain"])
    ok = all(report["integrity"][k + "_before"] == report["integrity"][k + "_after"]
             for k in ("status_sha", "candidates_sha", "db_sha"))
    print("只读校验:", "通过" if ok else "失败")
    print("报告:", OUT.relative_to(ROOT))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
