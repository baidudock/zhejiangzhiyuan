#!/usr/bin/env python3
"""浙江省属本科高校「一流本科专业建设点」名单可得性探测（只读评估，不写库）。

背景（2026-12-31 核实）：
  * 浙江省教育厅未单独公开三批省级一流本科专业建设点完整名单（只有 2019 年浙江日报
    新闻口径 187 国家级 / 437 省级）；教育部通知附件按校分送，各校转发只保留本校行。
  * 因此浙江只能走「高校自公布」路径：逐校从教务处/本科院官网采集。
  * 本脚本复用 fcm_school_probe 的检索与页面判定逻辑，对浙江省 2026 年招生本科院校
    （剔除浙江大学[已由 P1 入库 36 条]、浙大医学院、北航杭州国际校园）做可得性评估，
    输出 verdict：file / table / list / news / none / blocked。

用法：
    python tools/fcm_zj_probe.py --limit 3
    python tools/fcm_zj_probe.py --all --resume
    python tools/fcm_zj_probe.py --schools 浙江工业大学,浙江工商大学
    python tools/fcm_zj_probe.py --reclassify
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from fcm_school_probe import probe_one, reclassify  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
OUT = ROOT / "data" / "registry" / "fcm_zj_probe.json"

# 已由其他路径覆盖或不单列：浙江大学（P1 已入库）、浙大医学院（同校）、北航杭州校园（部属校区）
SKIP = {"浙江大学", "浙江大学医学院", "北京航空航天大学(杭州国际校园)"}


def load_targets() -> list[dict]:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT DISTINCT s.name, s.website, s.authority, s.province_std, s.school_type, s.ownership "
        "FROM core_program p JOIN core_school s ON s.school_id=p.school_id "
        "WHERE p.year=2026 AND s.province_std='浙江省' AND s.level='本科'").fetchall()
    con.close()
    out: dict[str, dict] = {}
    for name, site, auth, prov, stype, own in rows:
        if name in SKIP or not site:
            continue
        dom = urlparse(site if "://" in site else "https://" + site).netloc.lower()
        dom = dom[4:] if dom.startswith("www.") else dom
        out[name] = {"school": name, "domain": dom, "authority": auth or "",
                     "province": prov, "school_type": stype or "", "ownership": own or "",
                     "group": "独立学院" if "独立学院" in (stype or "") else (own or "公办")}
    return [out[k] for k in sorted(out)]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--schools", default="")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--delay", type=float, default=4.0)
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--reclassify", action="store_true")
    args = ap.parse_args()

    if args.reclassify:
        data = json.loads(Path(args.out).read_text(encoding="utf-8"))
        for rec in data["schools"]:
            rec["verdict_before_reclassify"] = rec.get("verdict")
            rec["verdict"] = reclassify(rec)
        Path(args.out).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print("reclassify:", dict(Counter(r["verdict"] for r in data["schools"])))
        return 0

    targets = load_targets()
    if args.schools:
        want = [s.strip() for s in args.schools.split(",") if s.strip()]
        targets = [t for t in targets if t["school"] in want]
    elif args.limit:
        targets = targets[: args.limit]

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    major_names = {r[0] for r in con.execute(
        "SELECT DISTINCT name FROM core_major WHERE name IS NOT NULL AND length(name)>=2")}
    con.close()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, dict] = {}
    if args.resume and out_path.exists():
        try:
            old = json.loads(out_path.read_text(encoding="utf-8"))
            existing = {x["school"]: x for x in old.get("schools", [])}
        except Exception:  # noqa: BLE001
            existing = {}
        targets = [t for t in targets if t["school"] not in existing]
        print(f"resume: {len(existing)} 已有，待跑 {len(targets)}")

    todo = targets if args.all or args.schools or args.limit else targets
    for i, t in enumerate(todo, 1):
        rec = probe_one(t, major_names, args.delay)
        existing[t["school"]] = rec
        print(f"[{i}/{len(todo)}] {t['school']:<16} {rec['verdict']:<8} "
              f"pages={len(rec.get('pages', []))} own={rec.get('own_results', 0)}", flush=True)
        data = {"captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "purpose": "浙江省属本科高校一流本科专业建设点名单可得性评估（只读探测，不入库）",
                "universe": len(load_targets()),
                "schools": [existing[k] for k in sorted(existing)]}
        out_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    data = json.loads(out_path.read_text(encoding="utf-8"))
    print("verdict:", dict(Counter(r["verdict"] for r in data["schools"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
