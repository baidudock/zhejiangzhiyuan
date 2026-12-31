#!/usr/bin/env python3
"""低频「链接变更」监控：为失败终态记录发现新校方原件并过闸（不自动写 DB）。

流程（每次运行）：
  1. 调 blocked_link_rediscover.py --apply --enqueue：只找「新校方原件」，
     不重抓旧死链（含 http→https/:443 变体）、不绕 WAF/验证码；有新链接才
     追加 status='discovered'（只加行，不改指标库）。
  2. 对本次新入队的 discovered 记录走同一抽取+口径闸门（employment_discovered_extract）。
  3. 对过闸候选做 upsert 干跑，输出报告；**绝不 --apply 写库**（写库需人工拍板）。
  4. 追加运行台账 blocked_relink_monitor_runs.json（只读检查，不改 DB）。

用法：
  python tools/blocked_relink_monitor.py            # 正常跑
  python tools/blocked_relink_monitor.py --dry-run  # 只发现，不入队不抽取
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "data" / "employment"
STATUS = BASE / "employment_report_status.json"
CANDIDATES = BASE / "employment_report_candidates.json"
INDEX = BASE / "blocked_relink_index.json"
DRYRUN = BASE / "blocked_relink_monitor_dryrun.json"
RUNS = BASE / "blocked_relink_monitor_runs.json"
MONITOR_FOUND_BY = "blocked_link_rediscover.py"


def newly_discovered(statuses: list[dict]) -> list[dict]:
    """本次新入队、尚待抽取的链接变更 discovered 记录。"""
    return [s for s in statuses
            if s.get("status") == "discovered"
            and s.get("found_by") == MONITOR_FOUND_BY]


def filter_candidates(cands: list[dict], urls: set[str]) -> list[dict]:
    """只保留来源 URL 属于本次新链接的候选，避免把历史候选混进干跑。"""
    norm = lambda u: (u or "").split("#")[0].strip()
    return [c for c in cands if norm(c.get("source_url")) in urls]


def run(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True,
                          timeout=timeout, cwd=str(ROOT))


def pick_python() -> str:
    """选带 fitz 的解释器；默认 3.13 缺 fitz，会令 PDF 抽取全记 pdf_error。"""
    cands = [sys.executable, r"C:\Python314\python.exe"]
    for exe in cands:
        if not Path(exe).exists():
            continue
        try:
            p = subprocess.run([exe, "-c", "import fitz"],
                               capture_output=True, timeout=30)
            if p.returncode == 0:
                return exe
        except Exception:  # noqa: BLE001
            continue
    return sys.executable


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="只跑发现，不入队、不抽取、不写任何文件")
    ap.add_argument("--delay", type=float, default=2.0)
    ap.add_argument("--timeout", type=int, default=10)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--discover-timeout", type=int, default=10800,
                    help="发现步骤子进程上限（秒）；低速抓取按 2 秒/页，"
                         "57 条记录实测约 1 小时 40 分（2400 秒会在发现阶段被强杀"
                         "且无任何产出），默认 10800 秒留足余量")
    args = ap.parse_args()

    py = pick_python()
    # 1) 发现 + 入队（--enqueue 只追加 discovered 行）
    disc_cmd = [py, str(ROOT / "etl" / "blocked_link_rediscover.py"),
                "--apply", "--enqueue", "--delay", str(args.delay),
                "--timeout", str(args.timeout)]
    if args.dry_run:
        disc_cmd = [py, str(ROOT / "etl" / "blocked_link_rediscover.py"),
                    "--dry-run", "--delay", str(args.delay),
                    "--timeout", str(args.timeout)]
    if args.limit:
        disc_cmd += ["--limit", str(args.limit)]
    p = run(disc_cmd, timeout=args.discover_timeout)
    print(p.stdout.strip()[-400:])
    if p.returncode != 0:
        print(p.stderr.strip()[-400:])
        return p.returncode
    if args.dry_run:
        print("dry-run：只发现，未入队、未写任何文件。")
        return 0

    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    fresh = newly_discovered(statuses)
    urls = {(s.get("official_url") or s.get("pdf_url") or "").split("#")[0].strip()
            for s in fresh}
    schools = sorted({s["school"] for s in fresh if s.get("school")})
    result = {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "newly_enqueued": len(fresh),
        "schools": schools,
        "extracted_kept": 0,
        "extracted_dropped": 0,
        "dryrun_to_insert": 0,
        "db_writes": 0,
        "note": "监控只发现/入队/过闸/干跑，不自动写 DB",
    }
    if fresh and schools:
        # 2) 抽取 + 口径闸门（不写指标库；只更新 status/candidates 的抽取状态）
        ext_cmd = [py, str(ROOT / "etl" / "employment_discovered_extract.py"),
                   "--apply", "--school", ",".join(schools),
                   "--delay", str(args.delay), "--skip-ocr"]
        pe = run(ext_cmd, timeout=900)
        print(pe.stdout.strip()[-300:])
        if pe.returncode != 0:
            print(pe.stderr.strip()[-300:])
            return pe.returncode
        statuses = json.loads(STATUS.read_text(encoding="utf-8"))
        # 统计本次新链接的过闸结果
        kept = sum(int(s.get("gate_kept") or 0) for s in statuses
                   if s.get("found_by") == MONITOR_FOUND_BY
                   and (s.get("official_url") or "").split("#")[0].strip() in urls)
        dropped = sum(int(s.get("gate_dropped") or 0) for s in statuses
                      if s.get("found_by") == MONITOR_FOUND_BY
                      and (s.get("official_url") or "").split("#")[0].strip() in urls)
        result["extracted_kept"] = kept
        result["extracted_dropped"] = dropped

        # 3) 过闸候选 upsert 干跑（绝不 --apply）
        if kept and CANDIDATES.exists():
            cands = json.loads(CANDIDATES.read_text(encoding="utf-8"))
            sel = filter_candidates(cands, urls)
            if sel:
                tmp = BASE / "blocked_relink_monitor_candidates.json"
                tmp.write_text(json.dumps(sel, ensure_ascii=False, indent=1),
                               encoding="utf-8")
                up = run([py, str(ROOT / "etl" / "employment_metric_upsert.py"),
                          "--candidates", str(tmp), "--report", str(DRYRUN)], timeout=300)
                print(up.stdout.strip()[-300:])
                if DRYRUN.exists():
                    rep = json.loads(DRYRUN.read_text(encoding="utf-8"))
                    result["dryrun_to_insert"] = len(rep.get("to_insert", []))
                    result["dryrun_conflicts"] = len(rep.get("conflicts", []))

    # 4) 追加运行台账（append-only）
    runs = json.loads(RUNS.read_text(encoding="utf-8")) if RUNS.exists() else []
    runs.append(result)
    RUNS.write_text(json.dumps(runs, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
