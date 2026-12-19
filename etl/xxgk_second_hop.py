#!/usr/bin/env python3
"""G-19：对 xxgk 首轮 `column_found` 的学校做**二级栏目下钻**。

首轮 `etl/xxgk_employment_discover.py` 链路：
  官网首页 → 信息公开 → xxgk 栏目页 → 就业/教学质量栏目（一跳）→ 报告链接。
首轮只下钻了 xxgk 页上前 4 个栏目，且把「毕业生就业质量年度报告」这类
**无年份锚文本**当栏目页记录；很多学校真正的报告在这个子栏目的下一页。
本脚本从首轮索引里 818 个 `column_found` 行出发，把已记录的栏目页再下钻一层，
收集带年份的校级报告链接，产出 `data/employment/xxgk_second_hop_index.json`。

★ 铁律（与首轮一致）：
  - **只发现、不写库、不下载报告、不写指标**；
  - 只跟随索引里真实存在的栏目链接，不猜 URL；
  - 只认同主域（栏目页最终 host 的主域），跨站链接一律不收；
  - 报告判定复用 `employment_report_discover.is_school_level`，无年份的
    「毕业生就业质量年度报告」是栏目页，不是报告本身；
  - `fetch_error` 是事实，原样记录，不重试轰炸、不绕验证码。

用法：
    python etl/xxgk_second_hop.py --dry-run --limit 10
    python etl/xxgk_second_hop.py --apply --pool 12 --timeout 8
    python etl/xxgk_second_hop.py --apply --only-school 三亚学院
"""
from __future__ import annotations

import argparse
import json
import re
import urllib.parse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "data" / "employment" / "xxgk_discovery_index.json"
OUT = ROOT / "data" / "employment" / "xxgk_second_hop_index.json"

from employment_report_discover import YEAR_RE, is_school_level  # noqa: E402
from xxgk_employment_discover import (  # noqa: E402
    extract_links, fetch_page, find_report_links, same_root,
)


def column_score(c: dict) -> int:
    """栏目下钻优先级：就业质量报告专栏 > 就业/毕业生 > 教学质量 > 公开目录。"""
    t = c.get("text") or ""
    sc = 0
    if "就业质量年度报告" in t:
        sc += 12
    elif "质量报告" in t:
        sc += 8
    if "就业" in t:
        sc += 4
    if "毕业生" in t:
        sc += 3
    if any(k in t for k in ("就业信息", "就业网", "就业创业", "就业指导",
                            "就业服务", "就业工作")):
        sc += 3
    if "教学质量" in t:
        sc += 2
    if any(k in t for k in ("公开目录", "公开清单", "信息公开事项", "学生管理")):
        sc -= 1
    return sc


def drill_targets(row: dict, max_columns: int = 8) -> list[dict]:
    """从首轮索引记录的栏目里挑本次要下钻的页；去重、排除 PDF 与首页自身。"""
    seen: set[str] = set()
    out: list[dict] = []
    xxgk = (row.get("xxgk_url") or "").split("#")[0]
    for c in row.get("columns") or []:
        url = (c.get("url") or "").split("#")[0]
        if not url.lower().startswith(("http://", "https://")):
            continue
        if url.lower().split("?")[0].endswith(".pdf") or url == xxgk or url in seen:
            continue
        seen.add(url)
        out.append({"url": url, "text": (c.get("text") or "")[:40],
                    "score": column_score(c)})
    out.sort(key=lambda x: x["score"], reverse=True)
    return out[:max_columns]


def known_report_urls(rows: list[dict]) -> set[str]:
    return {r["url"] for row in rows for r in (row.get("reports") or [])
            if r.get("url")}


def other_school_in_title(title: str, school: str,
                          names: set[str]) -> str | None:
    """同主域 ≠ 同一所学校：上海交通大学医学院不能收上海交通大学报告。

    首轮索引里 1716 个校名就是现成的对照集，不必读库；标题若完整含本校名
    则放行，否则只要出现另一个在册校名（或本校去掉校区后缀后的主名）就拒。
    通用标题「2023届毕业生就业质量年度报告」不含任何校名，仍按校级报告收。
    """
    if school and school in title:
        return None
    core = re.sub(r"[（(][^）)]*[）)]", "", school or "").strip()
    if core and core != school and core in title:
        return core
    for name in sorted(names, key=len, reverse=True):
        if name != school and len(name) >= 4 and name in title:
            return name
    return None


def title_note(title: str, school: str) -> str | None:
    """只标注不判定：锚文本过长/带学历层次限定的候选，回采前需人工核对。"""
    if len(title) > 80:
        return "锚文本过长（含正文残片），回采前核对标题与届次"
    if any(k in title for k in ("本科生", "本科毕业", "专科生", "专科毕业",
                                "研究生")) and school not in title:
        return "标题带学历层次限定，入库前核对 level_scope"
    return None


def drill_one(row: dict, known: set[str], timeout: int = 8,
              max_columns: int = 8, school_names: set[str] | None = None) -> dict:
    """逐栏目下钻一层；只收带年份的校级报告链接，失败按事实记录。"""
    school = row.get("school") or ""
    res = {
        "school_id": row.get("school_id"), "school": school,
        "website": row.get("website"), "xxgk_url": row.get("xxgk_url"),
        "xxgk_anchor": row.get("xxgk_anchor"),
        "xxgk_host": row.get("xxgk_host"),
        "drill_columns": [], "reports": [], "dropped": [],
        "status": "no_target",
    }
    targets = drill_targets(row, max_columns)
    if not targets:
        return res

    found: dict[str, dict] = {}
    for c in targets:
        rec = {"url": c["url"], "text": c["text"], "status": "ok", "error": None}
        try:
            html, final = fetch_page(c["url"], timeout)
        except Exception as e:  # noqa: BLE001
            rec["status"] = "fetch_error"
            rec["error"] = f"{type(e).__name__}: {e}"[:160]
            res["drill_columns"].append(rec)
            continue
        host = (urllib.parse.urlparse(final).hostname or "").lower()
        if not same_root(host, row.get("xxgk_host") or ""):
            rec["status"] = "cross_root"
            res["drill_columns"].append(rec)
            continue
        links = extract_links(html, final)
        for rep in find_report_links(links, school, host):
            other = other_school_in_title(rep["title"], school,
                                          school_names or set())
            if other:
                res["dropped"].append({**rep, "reason": f"其它学校报告（{other}）"})
                continue
            key = rep["url"]
            if key not in found or (rep["school_level"] and
                                    not found[key]["school_level"]):
                found[key] = {
                    **rep, "drill_url": c["url"], "drill_text": c["text"],
                    "already_known": key in known,
                    "title_note": title_note(rep["title"], school),
                    "proof": (f"官网首页「{row.get('xxgk_anchor') or ''}」→"
                              f"{row.get('xxgk_url')} → 栏目「{c['text']}」→"
                              f"{c['url']} → 报告「{rep['title']}」"),
                }
        res["drill_columns"].append(rec)

    reports = sorted(
        found.values(),
        key=lambda x: (x["school_level"], not x["already_known"],
                       x.get("grad_year") or 0), reverse=True)[:20]
    res["reports"] = reports
    fresh = [r for r in reports if r["school_level"] and not r["already_known"]]
    unverified = [r for r in reports if r["school_level"] is False]
    if fresh:
        res["status"] = "new_report_found"
    elif unverified:
        res["status"] = "report_unverified"
    elif any(r["school_level"] for r in reports):
        res["status"] = "known_only"
    elif any(c["status"] == "fetch_error" for c in res["drill_columns"]):
        res["status"] = "fetch_error"
    else:
        res["status"] = "no_report"
    res["report_count"] = len(fresh)
    res["coverage_years"] = sorted({r["grad_year"] for r in fresh
                                    if r.get("grad_year")})
    return res


def retry_targets(prev_rows: list[dict], src_rows: list[dict]) -> list[dict]:
    """二级下钻的重试集：上次 fetch_error/error 的行 + 首轮重试后新出现的 column_found。"""
    retry_ids = {r["school_id"] for r in prev_rows
                 if r.get("status") in ("fetch_error", "error")}
    have = {r["school_id"] for r in prev_rows}
    new_cols = {r["school_id"] for r in src_rows
                if r.get("status") == "column_found" and r["school_id"] not in have}
    want = retry_ids | new_cols
    return [r for r in src_rows if r.get("school_id") in want]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(SRC))
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only-school", default="")
    ap.add_argument("--pool", type=int, default=10)
    ap.add_argument("--timeout", type=int, default=8)
    ap.add_argument("--max-columns", type=int, default=8)
    ap.add_argument("--retry-errors", action="store_true",
                    help="只重跑既有二级索引里 fetch_error/error 的行 + 新增 column_found")
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    src = json.loads(Path(args.src).read_text(encoding="utf-8"))
    all_rows = src.get("rows", [])
    known = known_report_urls(all_rows)
    school_names = {r["school"] for r in all_rows if r.get("school")}
    out_path = Path(args.out)
    prev_rows: list[dict] = []
    if args.retry_errors and out_path.exists():
        prev_rows = json.loads(out_path.read_text(encoding="utf-8")).get("rows", [])
    if args.retry_errors:
        todo = retry_targets(prev_rows, all_rows)
        keep_rows = [r for r in prev_rows
                     if r.get("school_id") not in {t["school_id"] for t in todo}]
        print(f"重试二级下钻 {len(todo)} 校（既有索引 {len(prev_rows)} 行，pool={args.pool}）")
    else:
        todo = [r for r in all_rows if r.get("status") == "column_found"]
        keep_rows = []
    if args.only_school:
        todo = [r for r in todo if r.get("school") == args.only_school]
    if args.limit:
        todo = todo[:args.limit]
    print(f"首轮 column_found {sum(1 for r in all_rows if r.get('status') == 'column_found')} 校；"
          f"本次下钻 {len(todo)} 校（pool={args.pool}）")

    rows: list[dict] = []
    with ThreadPoolExecutor(max_workers=args.pool) as p:
        futs = {p.submit(drill_one, r, known, args.timeout,
                         args.max_columns, school_names): r for r in todo}
        done = 0
        for f in futs:
            done += 1
            try:
                rows.append(f.result())
            except Exception as e:  # noqa: BLE001
                r = futs[f]
                rows.append({"school_id": r.get("school_id"),
                             "school": r.get("school"),
                             "status": "error", "error": f"{type(e).__name__}: {e}"[:160],
                             "reports": [], "drill_columns": []})
            if done % 50 == 0:
                print(f"  进度 {done}/{len(todo)}")

    rows = keep_rows + rows
    rows.sort(key=lambda r: r.get("school") or "")
    # 已有抽取队列/候选里的链接不算「可回采」，但仍保留在索引里供复核
    queued: set[str] = set()
    sp = ROOT / "data" / "employment" / "employment_report_status.json"
    cp = ROOT / "data" / "employment" / "employment_report_candidates.json"
    if sp.exists():
        for s in json.loads(sp.read_text(encoding="utf-8")):
            for k in ("official_url", "pdf_url", "index_url", "attachment_url"):
                if s.get(k):
                    queued.add(s[k])
    if cp.exists():
        queued |= {c["source_url"] for c in
                   json.loads(cp.read_text(encoding="utf-8")) if c.get("source_url")}
    for r in rows:
        for rep in r.get("reports") or []:
            rep["already_queued"] = rep["url"] in queued
    counts = Counter(r["status"] for r in rows)
    fresh = [rep for r in rows for rep in r["reports"]
             if rep["school_level"] and not rep["already_known"]]
    ycount = Counter(rep.get("grad_year") for rep in fresh)
    queued_n = sum(1 for rep in fresh if rep.get("already_queued"))
    print("状态分布:", dict(counts))
    print(f"新增校级报告候选 {len(fresh)} 条（已排队待去重 {queued_n}）；"
          f"届次分布 {dict(sorted(ycount.items(), key=lambda x: (x[0] is None, x[0])))}")

    if args.apply:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "source_index": str(Path(args.src).relative_to(ROOT)),
            "policy": "只发现不写库；只跟随索引里的真实栏目链接；同主域；复用 is_school_level",
            "summary": dict(counts), "new_report_count": len(fresh),
            "already_queued_count": queued_n,
            "new_report_years": {str(k): v for k, v in ycount.items() if k},
            "rows": rows,
        }, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"已写入 {out}（{len(rows)} 行）")
    else:
        for r in rows[:10]:
            for rep in [x for x in r["reports"]
                        if x["school_level"] and not x["already_known"]][:2]:
                print(f"  {r['school'][:14]:16s} {rep['title'][:34]:36s} {rep['url'][:60]}")
        print("dry-run：未写文件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
