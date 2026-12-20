#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""只读延迟基线压测（ADR-005 触发门）——不改业务库。

目的
----
`01` D5 承诺 15,000 QPS / P99 ≤ 400 ms，但从未有压测数据支撑。
ADR-005 决策 2 定的触发门第一条是「只读压测显示 P99 超过 400 ms
且无法用索引/查询改写解决」。本脚本建立该触发门的**当前基线**。

铁律
----
1. 只压测**纯只读**函数：`build_plan`（纯计算不落库）、`data_stats`、
   `search_programs`、`analysis.*`、`gaps.*`。
2. 绝不调用 `build_and_save` / `save_plan` / 任何 `--apply`；
   脚本结束前后对 `data/gaokao.db` 做 SHA-256 对比，不一致即判失败。
3. 测的是**函数层延迟**（不含 HTTP 框架与网络），这是容量的下限估计；
   若要测端到端，另立脚本，且仍需保持只读。

用法
----
    python tools/perf_baseline.py                    # 默认每操作 30 轮
    python tools/perf_baseline.py --rounds 50 --json data/perf/baseline_20261219.json
    python tools/perf_baseline.py --concurrency 4    # 加测并发层

输出：终端表格 + 可选 JSON（不写 data/ 业务库，只写报告产物）。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import sqlite3
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))            # etl 是包：from etl.volunteer_plan import ...
sys.path.insert(0, str(ROOT / "webapp")) # service / analysis / gaps 是顶层模块
DB = ROOT / "data" / "gaokao.db"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def percentile(sorted_vals: list[float], q: float) -> float:
    """线性插值分位数（q in [0,1]）。"""
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = q * (len(sorted_vals) - 1)
    lo = int(idx)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = idx - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def measure(fn: Callable[[], Any], rounds: int, warmup: int = 3) -> dict[str, Any]:
    for _ in range(warmup):
        fn()
    samples: list[float] = []
    for _ in range(rounds):
        t0 = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t0) * 1000)  # ms
    s = sorted(samples)
    return {
        "rounds": rounds,
        "min_ms": round(s[0], 2),
        "p50_ms": round(percentile(s, 0.50), 2),
        "p95_ms": round(percentile(s, 0.95), 2),
        "p99_ms": round(percentile(s, 0.99), 2),
        "max_ms": round(s[-1], 2),
        "mean_ms": round(statistics.mean(s), 2),
        "throughput_qps": round(1000 / statistics.mean(s), 2) if statistics.mean(s) else 0,
    }


def make_tasks(con: sqlite3.Connection) -> dict[str, Callable[[], Any]]:
    """全部只读。con 为共享只读连接（函数层压测，线程安全由调用方控制）。"""
    import service
    import analysis
    import gaps
    from etl.volunteer_plan import build_plan
    from etl.volunteer_pool import Profile

    profile = Profile(year=2026, segment="一段", rank_c=23000,
                      subjects=("物理", "化学", "生物"), levels=("本科",))

    # service 的函数各自开连接；build_plan 用传入的只读 con
    return {
        "plan_generate_core": lambda: build_plan(con, profile),
        "meta_stats": lambda: service.data_stats(),
        "reference_search": lambda: service.search_programs("浙江", 2026, "一段", 50),
        "analysis_rank_deviation": lambda: analysis.rank_deviation_scan(2025, 2024, 3000, None, 100),
        "analysis_group": lambda: analysis.group_analysis("category", 2025, 2024, "一段", None, 20, 100),
        "gaps_summary": lambda: gaps.summary(200),
    }


def concurrency_probe(fn_factory: Callable[[], Callable[[], Any]],
                      workers: int, total: int) -> dict[str, Any]:
    """并发延迟：验证同步函数在线程池下的行为（踩坑 #80）。

    fn_factory 在每个任务里调用，返回该线程专属的只读闭包——
    SQLite 连接默认 check_same_thread=True，不能跨线程共享。
    """
    lat: list[float] = []
    errors = 0
    first_error = ""

    def one() -> None:
        nonlocal errors, first_error
        t0 = time.perf_counter()
        try:
            fn_factory()()
        except Exception as e:  # noqa: BLE001
            errors += 1
            if not first_error:
                first_error = f"{type(e).__name__}: {e}"
        lat.append((time.perf_counter() - t0) * 1000)

    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        list(ex.map(lambda _: one(), range(total)))
    wall = time.perf_counter() - t0
    s = sorted(lat)
    return {
        "workers": workers, "total": total, "errors": errors,
        "first_error": first_error,
        "wall_s": round(wall, 2),
        "p50_ms": round(percentile(s, 0.50), 2),
        "p95_ms": round(percentile(s, 0.95), 2),
        "p99_ms": round(percentile(s, 0.99), 2),
        "effective_qps": round(total / wall, 2) if wall else 0,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="ADR-005 只读延迟基线压测")
    ap.add_argument("--rounds", type=int, default=30, help="每操作轮数")
    ap.add_argument("--concurrency", type=int, default=0, help="并发探针工人数量（0=不测）")
    ap.add_argument("--json", type=str, default="", help="报告 JSON 产物路径（不写业务库）")
    args = ap.parse_args()

    before = sha256(DB)
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row

    print(f"=== ADR-005 只读延迟基线（每操作 {args.rounds} 轮 + 3 轮预热）===")
    print(f"DB: {DB.name}  SHA-256(before)={before[:16]}…")
    results: dict[str, Any] = {}
    try:
        tasks = make_tasks(con)
        for name, fn in tasks.items():
            r = measure(fn, args.rounds)
            results[name] = r
            flag = "⚠ 超 400ms" if r["p99_ms"] > 400 else "✓ 低于 400ms"
            print(f"  {name:26} p50={r['p50_ms']:8.2f}ms  p95={r['p95_ms']:8.2f}ms  "
                  f"p99={r['p99_ms']:8.2f}ms  {r['throughput_qps']:7.2f} qps  {flag}")

        if args.concurrency:
            print(f"\n=== 并发探针（{args.concurrency} 工人 × plan_generate_core）===")
            from etl.volunteer_plan import build_plan
            from etl.volunteer_pool import Profile

            def per_thread_fn() -> Callable[[], Any]:
                c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
                p = Profile(year=2026, segment="一段", rank_c=23000,
                            subjects=("物理", "化学", "生物"), levels=("本科",))
                return lambda: build_plan(c, p)  # 连接在线程内创建、线程内使用

            probe = concurrency_probe(per_thread_fn, args.concurrency,
                                      args.concurrency * 3)
            results["_concurrency"] = probe
            print(f"  workers={probe['workers']} total={probe['total']} errors={probe['errors']} "
                  f"wall={probe['wall_s']}s p99={probe['p99_ms']}ms qps={probe['effective_qps']}")
            if probe["first_error"]:
                print(f"  first_error: {probe['first_error']}")
    finally:
        con.close()

    after = sha256(DB)
    ok_ro = before == after
    print(f"\n只读校验：SHA-256(after)={after[:16]}…  {'一致 ✓' if ok_ro else '不一致 ✗ 业务库被改动！'}")
    results["_meta"] = {
        "db_sha256_before": before, "db_sha256_after": after,
        "read_only": ok_ro, "rounds": args.rounds,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }

    if args.json:
        p = Path(args.json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"报告已写：{p}")

    return 0 if ok_ro else 1


if __name__ == "__main__":
    sys.exit(main())
