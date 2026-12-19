#!/usr/bin/env python3
"""xxgk 发现索引 → 就业报告抽取队列（只入 status，不写库）。

承接 `etl/xxgk_employment_discover.py`：把 2023/2024 届仍缺校级就业指标的
在浙招生院校挑出来，按「同校同届只选一条最优链接」写入
`employment_report_status.json`（status='discovered'），随后交给既有
`employment_discovered_extract.py` 取回/抽取/口径闸门，再由
`employment_metric_upsert.py` 只增不改入库。

筛选口径：
  - 报告链接为校级（school_level=True）且标题年份在目标届次（默认 2023,2024）；
  - 该校该届在 `ref_employment_metric` 尚无任何校级指标（缺口）；
  - 该校该届在 status 中尚无 `ok` 记录（避免重复劳动）；
  - 默认只收 `*.edu.cn` 主机（权威白名单直接覆盖）；非 edu.cn 校方自有域
    记入 `pending_non_edu`，待域名核验/登记后再入队，不混入本批。

用法：
  python etl/xxgk_employment_ingest.py plan
  python etl/xxgk_employment_ingest.py enqueue --apply
  python etl/xxgk_employment_ingest.py enqueue --apply --limit 10
  # 二级下钻索引（字段 proof/drill_url 在报告层）：
  python etl/xxgk_employment_ingest.py plan --index data/employment/xxgk_second_hop_index.json
  python etl/xxgk_employment_ingest.py enqueue --apply \
      --index data/employment/xxgk_second_hop_index.json \
      --plan data/employment/xxgk_second_hop_ingest_plan.json
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import urllib.parse
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
INDEX = ROOT / "data" / "employment" / "xxgk_discovery_index.json"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
PLAN = ROOT / "data" / "employment" / "xxgk_ingest_plan.json"
DEFAULT_YEARS = (2023, 2024)


def load_school_maps(con) -> tuple[dict[str, str], dict[str, str]]:
    """返回 (校名/别名 → canonical_id, canonical_id → 校名)。

    ★ 2026-12-17：并入 `core_school_alias`（更名旧称 → 现行院校）。
      此前只读 core_school，status 层里的旧校名（如「上海电力学院」）匹配不上，
      抽取到的候选会因校名不符而被丢弃。
    """
    from school_alias_index import build_school_name_index, canonical_school_id

    rows = con.execute(
        "SELECT school_id, name, name_raw, short_name, merged_into FROM core_school"
    ).fetchall()
    parent = {r["school_id"]: (r["merged_into"] or None) for r in rows}

    def canon(sid: str) -> str:
        seen = set()
        while sid in parent and parent[sid] and sid not in seen:
            seen.add(sid)
            sid = parent[sid]
        return sid

    id2name: dict[str, str] = {}
    for r in rows:
        c = canon(r["school_id"])
        id2name[c] = r["name"]
    name2id = build_school_name_index(con)
    return name2id, id2name


def link_score(x: dict) -> int:
    """同校同届多条链接时选最像「正式校级年度报告」的一条。"""
    t = x.get("title") or ""
    s = 0
    if "就业质量" in t:
        s += 4
    if "年度报告" in t:
        s += 3
    if "毕业生" in t:
        s += 2
    if "本专" in t:
        s -= 2
    if "本科" in t:
        s += 1
    if "专科" in t:
        s -= 1
    if "调研" in t or "通知" in t:
        s -= 5
    if x.get("is_pdf"):
        s += 1
    return s


def build_plan(con, years: tuple[int, ...], include_non_edu: bool,
               limit: int = 0, index: Path | None = None) -> dict:
    name2id, id2name = load_school_maps(con)
    src = index or INDEX
    idx = json.loads(src.read_text(encoding="utf-8"))["rows"]
    statuses = json.loads(STATUS.read_text(encoding="utf-8")) if STATUS.exists() else []

    have_metric = {(r[0], r[1]) for r in con.execute(
        "SELECT DISTINCT school_id, grad_year FROM ref_employment_metric")}
    ok_pairs = set()
    existing_urls = set()
    for s in statuses:
        for k in ("official_url", "pdf_url"):
            if s.get(k):
                existing_urls.add(s[k])
        if s.get("status") == "ok":
            sid = name2id.get((s.get("school") or "").strip())
            ok_pairs.add((sid, s.get("grad_year")))

    groups: dict[tuple[str, int], list[tuple[dict, dict]]] = defaultdict(list)
    for r in idx:
        sid = name2id.get((r.get("school") or "").strip()) or r.get("school_id")
        for x in r.get("reports", []):
            if not x.get("school_level"):
                continue
            gy = x.get("grad_year")
            if gy not in years:
                continue
            # 二级索引里已排队的 URL 不重复入队
            if x.get("already_queued") or x.get("already_known"):
                continue
            groups[(sid, gy)].append((x, r))

    targets: list[dict] = []
    skipped: dict[str, list] = defaultdict(list)
    for (sid, gy), items in sorted(groups.items()):
        school = id2name.get(sid) or items[0][1].get("school")
        if (sid, gy) in have_metric:
            skipped["已有校级指标"].append((school, gy))
            continue
        if (sid, gy) in ok_pairs:
            skipped["status已ok"].append((school, gy))
            continue
        # 去重后按分数选一条
        best_x, best_r = sorted(
            items, key=lambda ir: (-link_score(ir[0]), len(ir[0].get("title") or ""),
                                   ir[0].get("url") or ""))[0]
        host = (urllib.parse.urlparse(best_x["url"]).hostname or "").lower()
        is_edu = host.endswith(".edu.cn")
        if not is_edu and not include_non_edu:
            skipped["非edu.cn待域名核验"].append(
                {"school": school, "grad_year": gy, "host": host,
                 "title": best_x["title"], "url": best_x["url"]})
            continue
        if best_x["url"] in existing_urls:
            skipped["status已有同URL"].append((school, gy))
            continue
        # 二级索引把下钻链和完整证据放在报告层；首轮索引放在行层。
        drill_url = best_x.get("drill_url") or best_r.get("xxgk_url")
        proof = best_x.get("proof") or best_r.get("proof")
        targets.append({
            "school_id": sid, "school": school, "grad_year": gy,
            "host": host, "title": best_x["title"], "url": best_x["url"],
            "is_pdf": bool(best_x.get("is_pdf")),
            "xxgk_url": drill_url, "xxgk_proof": proof,
            "title_note": best_x.get("title_note"),
            "index_source": "xxgk_second_hop" if best_x.get("drill_url") else "xxgk_first_hop",
            "link_score": link_score(best_x),
        })

    if limit:
        targets = targets[:limit]
    return {"years": list(years), "targets": targets,
            "skipped": {k: v for k, v in skipped.items()}}


def cmd_plan(years, include_non_edu, limit, index: Path | None) -> int:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    plan = build_plan(con, years, include_non_edu, limit, index)
    con.close()
    t = plan["targets"]
    print(f"入队目标 {len(t)} 条（届次 {list(years)}）")
    print("  按年份", dict(Counter(x["grad_year"] for x in t)))
    print("  按主机类型", dict(Counter(
        "edu.cn" if x["host"].endswith(".edu.cn") else "other" for x in t)))
    for k, v in plan["skipped"].items():
        print(f"  跳过·{k}: {len(v)}")
    for x in t[:12]:
        print(f"  {x['grad_year']} {x['school'][:18]:20s} {x['host']:28s} "
              f"{x['title'][:34]}")
    return 0


def cmd_enqueue(years, include_non_edu, limit, index: Path | None,
                plan_path: Path | None) -> int:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    plan = build_plan(con, years, include_non_edu, limit, index)
    con.close()
    targets = plan["targets"]
    if not targets:
        print("无入队目标")
        return 0
    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    stamp = time.strftime("%Y%m%d_%H%M")
    bak = STATUS.with_name(f"employment_report_status.json.bak_{stamp}")
    bak.write_text(STATUS.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"status 备份 → {bak.name}")

    for x in targets:
        statuses.append({
            "school": x["school"], "title": x["title"],
            "grad_year": x["grad_year"], "status": "discovered",
            "source_type": "xxgk_discover",
            "official_url": x["url"],
            "pdf_url": x["url"] if x["is_pdf"] else None,
            "index_url": x["xxgk_url"] or x["url"],
            "xxgk_url": x["xxgk_url"], "xxgk_proof": x["xxgk_proof"],
            "found_by": ("xxgk_second_hop.py"
                         if x["index_source"] == "xxgk_second_hop"
                         else "xxgk_employment_discover.py"),
            "title_note": x.get("title_note"),
            "dedup_note": "信息公开网 xxgk 发现，待抽取过闸",
        })
    STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    out = plan_path or PLAN
    out.write_text(json.dumps({
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "index": str(index or INDEX), "years": plan["years"],
        "targets": targets, "skipped": plan["skipped"],
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"已入队 {len(targets)} 条 → status 现有 {len(statuses)} 条；"
          f"计划 {out.name}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("plan", "enqueue"))
    ap.add_argument("--years", default=",".join(map(str, DEFAULT_YEARS)))
    ap.add_argument("--include-non-edu", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--index", type=Path, default=None,
                    help="发现索引路径，默认首轮 xxgk_discovery_index.json")
    ap.add_argument("--plan", type=Path, default=None,
                    help="入队计划输出路径，默认 xxgk_ingest_plan.json")
    args = ap.parse_args()
    years = tuple(int(y) for y in args.years.split(",") if y.strip())
    if args.cmd == "plan":
        return cmd_plan(years, args.include_non_edu, args.limit, args.index)
    if not args.apply:
        ap.error("enqueue 需要 --apply")
    return cmd_enqueue(years, args.include_non_edu, args.limit,
                       args.index, args.plan)


if __name__ == "__main__":
    raise SystemExit(main())
