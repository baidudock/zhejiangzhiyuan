#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""跨文档过期数字 A/B 类「已同步」+ 现行口径基线逐条核对（只读）——L2 对齐守卫。

守的是什么
----------
两份只读台账共用同一套 `window(required/forbidden)` + 合成漂移自检引擎：
  * `data/audit/docs_stale_numbers_20261228.json`（A 类 5 条 / B 类 1 条）：
    记录一次跨 60 篇架构文档 + README 的只读巡检结果，其中：
  * A 类（5 条）：当前态过期，已同步到现行口径（SYNCED）；
  * B 类（1 条）：制定时原文保留、段首已加现行指针（NOTED）；
  * C 类（4 条）：历史快照，判定保留（KEPT）。

A/B 类的同步结论此前只是台账文字，没有机器守卫：后续会话若把 `BB01–BB98d`
改回 `BB01–BB78`、把 `metric 520 行` 改回 `420 行`，或删掉 §3.3 的「制定时」
指针，没有任何断言会拦住。本脚本把每条 A/B 的核对规则以机器可读的 `check`
字段挂进台账，逐条只读核对目标文档的对应行/段：

  1. 台账 A/B 条目必须有 `status ∈ {SYNCED, NOTED}` 与非空 `check.windows`；
  2. 每个窗口必须能定位（行号越界、内容/标题锚点消失一律判失败，杜绝守卫空跑）；
     优先用内容锚点 `match` / 章节锚点 `start`，抗并行工作线造成的行号漂移；
  3. 窗口内 `required` 必须全部出现、`forbidden` 必须全部不出现；
  4. **现行口径基线**（`data/audit/current_baseline_guard_20261228.json`，BL-01–BL-08）：
     把同一套窗口规则推广到文档 41 §6.1 与文档 42 的关键数字与口径速记，
     并对可重算项用只读 SQL 与活库实测双重核对（文档改旧或活库变了却没同步文档都会被抓）；
     沿用 BB95 的 `RUNTIME_GROW_TABLES` 例外，不对三张 vol 运行期表做精确相等断言。
  5. **合成漂移自检**（反脆弱）：对每条 required 删改、每条 forbidden 注入、
     每条 live 期望值改坏，校验器必须报出错误；「只会通过」等于没有守卫。

只读保证：只读台账 JSON、`docs/架构设计/*.md` 与只读模式打开 `data/gaokao.db`；
唯一可能写的是 `data/audit/docs_stale_sync_check.json`（审计结论，供 /verify 界面消费），
绝不修改业务库或任何业务表。

用法
----
    python tools/test_docs_stale_sync.py
    python tools/test_docs_stale_sync.py --ledger data/audit/docs_stale_numbers_20261228.json
    python tools/test_docs_stale_sync.py --baseline data/audit/current_baseline_guard_20261228.json
    python tools/test_docs_stale_sync.py --no-report
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LEDGER = ROOT / "data" / "audit" / "docs_stale_numbers_20261228.json"
DEFAULT_BASELINE = ROOT / "data" / "audit" / "current_baseline_guard_20261228.json"
DB = ROOT / "data" / "gaokao.db"
DEFAULT_REPORT = ROOT / "data" / "audit" / "docs_stale_sync_check.json"
_RE_HEADING = re.compile(r"^#{1,6}\s")


def load_ledger(path: Path) -> tuple[dict, list[dict]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = []
    for cls, key in (("A", "class_a_current_stale"), ("B", "class_b_inline_note")):
        for item in data.get(key, []):
            entries.append({"cls": cls, **item})
    return data, entries


def read_lines(rel_path: str, cache: dict[str, list[str]]) -> list[str]:
    if rel_path not in cache:
        p = ROOT / rel_path
        if not p.is_file():
            raise ValueError(f"目标文档不存在：{rel_path}")
        cache[rel_path] = p.read_text(encoding="utf-8").splitlines()
    return cache[rel_path]


def resolve_window(lines: list[str], spec: dict) -> tuple[str, str]:
    """按 line(s) 或 start[/end] 锚点定位窗口，返回 (文本, 可读标签)。"""
    if "line" in spec or "lines" in spec:
        raw = spec.get("lines") if "lines" in spec else spec.get("line")
        nums = [int(x.strip()) for x in str(raw).split(",") if x.strip()]
        if not nums:
            raise ValueError("窗口行号为空")
        picked = []
        for n in nums:
            if n < 1 or n > len(lines):
                raise ValueError(f"行号 {n} 越界（文档共 {len(lines)} 行）")
            picked.append(lines[n - 1])
        return "\n".join(picked), "行 " + ",".join(str(n) for n in nums)
    if "match" in spec:
        # 按内容锚点定位单行：抗并行工作线造成的行号漂移
        key = spec["match"]
        idx = next((i for i, ln in enumerate(lines) if key in ln), None)
        if idx is None:
            raise ValueError(f"找不到内容锚点：{key}")
        return lines[idx], f"锚点「{key}」(行 {idx + 1})"
    start = spec.get("start")
    if not start:
        raise ValueError("窗口缺少 line/lines/start 定位方式")
    begin = next((i for i, ln in enumerate(lines) if start in ln), None)
    if begin is None:
        raise ValueError(f"找不到起始锚点：{start}")
    end_key = spec.get("end")
    stop = len(lines)
    for i in range(begin + 1, len(lines)):
        ln = lines[i]
        if (end_key and end_key in ln) or _RE_HEADING.match(ln):
            stop = i
            break
    return "\n".join(lines[begin:stop]), f"§「{start}」({begin + 1}-{stop} 行)"


def verify_window(window: dict, text: str) -> list[str]:
    """核心判定函数：required 必现、forbidden 必不现（合成自检也复用）。"""
    errs: list[str] = []
    for r in window.get("required", []):
        if r not in text:
            errs.append(f"缺少现行表述「{r}」")
    for f in window.get("forbidden", []):
        if f in text:
            errs.append(f"回退为过期表述「{f}」")
    return errs


def verify_entry(entry: dict, cache: dict[str, list[str]]) -> tuple[list[str], int, int]:
    eid = entry.get("id", "?")
    errs: list[str] = []
    status = entry.get("status")
    if status not in ("SYNCED", "NOTED"):
        errs.append(f"{eid} 台账状态为 {status}，不是 SYNCED/NOTED")
    windows = (entry.get("check") or {}).get("windows") or []
    if not windows:
        errs.append(f"{eid} 缺少机器可读的 check.windows 核对规则")
        return errs, 0, 0
    try:
        lines = read_lines(entry["file"], cache)
    except (KeyError, ValueError) as exc:
        return [f"{eid} {exc}"], len(windows), sum(
            len(w.get("required", [])) + len(w.get("forbidden", [])) for w in windows)
    rule_count = 0
    for w in windows:
        rule_count += len(w.get("required", [])) + len(w.get("forbidden", []))
        try:
            text, label = resolve_window(lines, w)
        except ValueError as exc:
            errs.append(f"{eid} 定位失败：{exc}")
            continue
        for msg in verify_window(w, text):
            errs.append(f"{eid} {entry['file']} {label}：{msg}")
    return errs, len(windows), rule_count


def norm_val(v):
    """SQL 返回 17315.0 与台账 17315 等价；整数浮点归一。"""
    return int(v) if isinstance(v, float) and v.is_integer() else v


def check_live_value(qname: str, expect, actual) -> list[str]:
    """活库只读实测值与台账基线比对（合成自检复用）。"""
    if norm_val(actual) != norm_val(expect):
        return [f"活库实测 {qname}={norm_val(actual)}，台账基线写 {norm_val(expect)}"]
    return []


def load_baseline(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def open_ro() -> sqlite3.Connection | None:
    if not DB.is_file():
        return None
    return sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)


def verify_baseline(bdata: dict, cache: dict[str, list[str]],
                    con: sqlite3.Connection | None) -> tuple[list[str], list[dict], int, int, int]:
    """核对现行口径基线：窗口文本断言 + 活库只读实测双重校验。"""
    queries = bdata.get("live_queries") or {}
    errs: list[str] = []
    per_item: list[dict] = []
    win_total = rule_total = live_total = 0
    for chk in bdata.get("checks") or []:
        cid = chk.get("id", "?")
        es: list[str] = []
        w = chk.get("window") or {}
        if not w:
            es.append(f"{cid} 缺少 window 定位")
        else:
            win_total += 1
            rule_total += len(w.get("required", [])) + len(w.get("forbidden", []))
            try:
                lines = read_lines(chk["file"], cache)
                text, label = resolve_window(lines, w)
                for msg in verify_window(w, text):
                    es.append(f"{cid} {chk['file']} {label}：{msg}")
            except (KeyError, ValueError) as exc:
                es.append(f"{cid} {exc}")
        for qname, expect in (chk.get("live") or {}).items():
            live_total += 1
            sql = queries.get(qname)
            if not sql:
                es.append(f"{cid} 未定义的活库查询：{qname}")
                continue
            if con is None:
                es.append(f"{cid} 活库不存在，无法核对 {qname}")
                continue
            try:
                actual = con.execute(sql).fetchone()[0]
            except sqlite3.Error as exc:
                es.append(f"{cid} 活库查询 {qname} 失败：{exc}")
                continue
            es.extend(f"{cid} {msg}" for msg in check_live_value(qname, expect, actual))
        errs.extend(es)
        per_item.append({
            "id": cid, "label": chk.get("label", ""), "file": chk.get("file", ""),
            "live_rules": len(chk.get("live") or {}),
            "check": "PASS" if not es else "FAIL", "errors": es,
        })
    return errs, per_item, win_total, rule_total, live_total


def synthetic_self_test(entries: list[dict], cache: dict[str, list[str]],
                        baseline: dict | None = None,
                        con: sqlite3.Connection | None = None) -> tuple[int, int, list[str]]:
    """把每条规则逐一改坏，断言校验器必须能抓（守卫必须能抓不能只过）。"""
    total = caught = 0
    failures: list[str] = []
    all_entries = list(entries)
    if baseline:
        for chk in baseline.get("checks") or []:
            all_entries.append({
                "id": chk.get("id", "?"), "file": chk.get("file", ""),
                "check": {"windows": [chk["window"]]} if chk.get("window") else {},
            })
    for entry in all_entries:
        eid = entry.get("id", "?")
        try:
            lines = read_lines(entry["file"], cache)
        except (KeyError, ValueError):
            continue
        for w in (entry.get("check") or {}).get("windows") or []:
            try:
                text, label = resolve_window(lines, w)
            except ValueError:
                continue
            for req in w.get("required", []):
                total += 1
                if req in text:
                    bad = verify_window({"required": [req]}, text.replace(req, "⟨DRIFT⟩", 1))
                    if bad:
                        caught += 1
                    else:
                        failures.append(f"合成漂移未被抓：{eid} {label} 删除「{req}」")
                else:
                    failures.append(f"合成漂移样本不存在：{eid} {label}「{req}」")
            for forb in w.get("forbidden", []):
                total += 1
                bad = verify_window({"forbidden": [forb]}, text + "\n" + forb)
                if bad:
                    caught += 1
                else:
                    failures.append(f"合成漂移未被抓：{eid} {label} 注入「{forb}」")
    if baseline and con is not None:
        queries = baseline.get("live_queries") or {}
        for chk in baseline.get("checks") or []:
            cid = chk.get("id", "?")
            for qname, expect in (chk.get("live") or {}).items():
                total += 1
                sql = queries.get(qname)
                if not sql:
                    failures.append(f"合成漂移样本未定义查询：{cid} {qname}")
                    continue
                try:
                    actual = con.execute(sql).fetchone()[0]
                except sqlite3.Error as exc:
                    failures.append(f"合成漂移样本查询失败：{cid} {qname} {exc}")
                    continue
                if check_live_value(qname, f"{expect}__DRIFT__", actual):
                    caught += 1
                else:
                    failures.append(f"合成漂移未被抓：{cid} {qname} 改坏期望值")
    return total, caught, failures


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="A/B 类文档同步逐条核对（只读）")
    ap.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    ap.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    ap.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    ap.add_argument("--no-report", action="store_true")
    args = ap.parse_args(argv)

    data, entries = load_ledger(args.ledger)
    if not entries:
        print("- FAIL 台账无 A/B 条目，核对无法进行")
        print("FAIL 1")
        return 1
    if not args.baseline.is_file():
        print(f"- FAIL 现行口径基线台账不存在：{args.baseline}")
        print("FAIL 1")
        return 1
    bdata = load_baseline(args.baseline)
    if not bdata.get("checks"):
        print("- FAIL 现行口径基线台账无 checks 条目")
        print("FAIL 1")
        return 1
    cache: dict[str, list[str]] = {}
    errs: list[str] = []
    per_item: list[dict] = []
    win_total = rule_total = 0
    for entry in entries:
        es, wc, rc = verify_entry(entry, cache)
        errs.extend(es)
        win_total += wc
        rule_total += rc
        per_item.append({
            "cls": entry.get("cls"), "id": entry.get("id"),
            "file": entry.get("file"), "status": entry.get("status"),
            "windows": wc, "rules": rc,
            "check": "PASS" if not es else "FAIL",
            "errors": es,
        })
    con = open_ro()
    try:
        b_errs, b_items, b_win, b_rule, b_live = verify_baseline(bdata, cache, con)
        errs.extend(b_errs)
        total, caught, syn_errs = synthetic_self_test(entries, cache, bdata, con)
        errs.extend(syn_errs)
    finally:
        if con is not None:
            con.close()

    for e in errs:
        print("- FAIL " + e)
    win_total += b_win
    rule_total += b_rule
    n_pass = (len(entries) - sum(1 for x in per_item if x["check"] == "FAIL")) + \
             (len(b_items) - sum(1 for x in b_items if x["check"] == "FAIL"))
    print(f"逐条核对 {len(entries)} 条（A/B）+ {len(b_items)} 条（现行口径基线）｜"
          f"窗口 {win_total}｜文本规则 {rule_total}｜活库实测 {b_live}｜"
          f"合成漂移自检 {caught}/{total} 可抓")
    print(f"PASS {n_pass} / FAIL {len(errs)}")
    if not args.no_report:
        report = {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "ledger": str(args.ledger.relative_to(ROOT)).replace("\\", "/"),
            "baseline": str(args.baseline.relative_to(ROOT)).replace("\\", "/"),
            "guard": "tools/test_docs_stale_sync.py",
            "db_written": False,
            "counts": {
                "entries": len(entries), "baseline_entries": len(b_items),
                "windows": win_total, "rules": rule_total, "live_rules": b_live,
                "errors": len(errs), "synthetic_total": total, "synthetic_caught": caught,
            },
            "gate": "PASS" if not errs else "FAIL",
            "items": per_item,
            "baseline_items": b_items,
        }
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if not errs else 1


if __name__ == "__main__":
    sys.exit(main())
