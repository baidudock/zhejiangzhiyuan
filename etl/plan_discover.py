"""G-15 第一步：从章程提取浙江高校招生网，扫描并发现「浙江省招生计划」页面。

输出 data/charter/zj_plan_sources.json：
  [{school_id, school_name, site_url, plan_url, year, title, status}]

策略：
  1. 从章程 HTML 提取招生网 URL（已有 88/111 所）
  2. 访问招生网首页，找「招生计划」栏目链接
  3. 在栏目页找含「浙江/省内」+「招生计划/计划」的 2026 年条目
  4. 记录详情页 URL，交给 etl/plan_extract.py 解析

用法：
    python etl/plan_discover.py --limit 10     # 试跑
    python etl/plan_discover.py                # 全量 111 所
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
IDX = ROOT / "data" / "charter" / "charter_index.json"
HTML = ROOT / "data" / "charter" / "html"
OUT = ROOT / "data" / "charter" / "zj_plan_sources.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"

URL_RE = re.compile(r"https?://[^\s<'\"）)，,；;]{4,100}")
SITE_HINT_RE = re.compile(r"(?:招生网|本科招生|招生信息网|zsb|zs\.|zhaosheng)", re.I)
PLAN_LINK_RE = re.compile(r"href=[\"']([^\"']+)[\"'][^>]*>\s*([^<]{2,50})\s*<")


def fetch(url: str, timeout: int = 12) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")


def zj_schools() -> dict[str, str]:
    c = sqlite3.connect(DB)
    return {r[0]: r[1] for r in c.execute(
        "SELECT school_id,name FROM core_school WHERE moe_code LIKE '4133%' OR moe_code LIKE '4233%'")}


def extract_site(name: str, ident: int | None) -> str | None:
    if not ident:
        return None
    f = HTML / f"{ident}.html"
    if not f.exists():
        return None
    h = f.read_text(encoding="utf-8", errors="ignore")
    cands = []
    for m in SITE_HINT_RE.finditer(h):
        seg = h[max(0, m.start() - 120):m.start() + 200]
        for u in URL_RE.findall(seg):
            u = u.rstrip("./")
            if ".edu.cn" in u or "zsb." in u or "zs." in u:
                cands.append(u)
    # 优先带 zsb/zs/zhaosheng 的子域
    for u in cands:
        host = urllib.parse.urlparse(u).netloc.lower()
        if host.startswith(("zsb.", "zs.", "zhaosheng.", "zsw.")):
            return u
    return cands[0] if cands else None


def find_plan_page(site: str) -> tuple[str | None, str | None, str]:
    """返回 (栏目URL, 浙江计划详情页URL, 状态)"""
    try:
        h = fetch(site)
    except Exception as e:
        return None, None, f"site_failed:{type(e).__name__}"

    # 1) 找招生计划栏目
    plan_cols = []
    for href, text in PLAN_LINK_RE.findall(h):
        t = re.sub(r"\s+", "", text)
        if "招生计划" in t or ("计划" in t and "招生" in t):
            plan_cols.append(urllib.parse.urljoin(site, href))
    if not plan_cols:
        return None, None, "no_plan_column"

    # 2) 在栏目页（最多前 3 个）找浙江计划条目
    for col in plan_cols[:3]:
        try:
            ch = fetch(col)
        except Exception:
            continue
        for href, text in PLAN_LINK_RE.findall(ch):
            t = re.sub(r"\s+", "", text)
            if not any(k in t for k in ("浙江", "省内", "本省")):
                continue
            if not any(k in t for k in ("计划", "招生计划")):
                continue
            return col, urllib.parse.urljoin(col, href), "found"

    # 3) 栏目页没直接写"浙江"：可能按省份分栏，找年份+计划的条目再进详情页找浙江
    for col in plan_cols[:2]:
        try:
            ch = fetch(col)
        except Exception:
            continue
        for href, text in PLAN_LINK_RE.findall(ch):
            t = re.sub(r"\s+", "", text)
            if "2026" not in t or "计划" not in t:
                continue
            detail = urllib.parse.urljoin(col, href)
            try:
                dh = fetch(detail)
            except Exception:
                continue
            # 同一页面里出现浙江 + 表格
            if "浙江" in dh and "<table" in dh:
                return col, detail, "found_in_detail"
    return plan_cols[0], None, "plan_found_no_zj"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()

    idx = json.loads(IDX.read_text(encoding="utf-8"))
    name2id = {x["school_name"]: x["dxsbb_id"] for x in idx}
    schools = zj_schools()

    cached = []
    if OUT.exists() and not args.refresh:
        cached = json.loads(OUT.read_text(encoding="utf-8"))
    done = {x["school_id"]: x for x in cached}

    tasks = []
    for sid, name in schools.items():
        if sid in done and done[sid].get("status") in ("found", "found_in_detail"):
            continue
        tasks.append((sid, name, extract_site(name, name2id.get(name))))
    if args.limit:
        tasks = tasks[: args.limit]

    print(f"待探测 {len(tasks)} 所（已有有效来源 {len([x for x in done.values() if x.get('status') in ('found','found_in_detail')])}）")

    def work(t):
        sid, name, site = t
        if not site:
            return {"school_id": sid, "school_name": name, "site_url": None,
                    "plan_url": None, "status": "no_site_in_charter"}
        col, detail, status = find_plan_page(site)
        return {"school_id": sid, "school_name": name, "site_url": site,
                "column_url": col, "plan_url": detail, "status": status}

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        for fut in as_completed([ex.submit(work, t) for t in tasks]):
            r = fut.result()
            done[r["school_id"]] = r
            if r["status"] in ("found", "found_in_detail"):
                print(f"  FOUND {r['school_name']}: {r['plan_url']}", flush=True)

    out = sorted(done.values(), key=lambda x: x["school_name"])
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    stat = {}
    for x in out:
        stat[x["status"]] = stat.get(x["status"], 0) + 1
    print("saved", OUT, len(out))
    print("STAT", stat)


if __name__ == "__main__":
    main()
