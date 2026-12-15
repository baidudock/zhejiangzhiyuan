#!/usr/bin/env python3
"""院校官网完整性收口：只写自证通过的 URL，其余逐校显式归因。

背景（2026-12-14）：
  全国高校名单已按教育部 2026 官方附件补齐（3,196 所），但官网字段历史上
  只采 `*.edu.cn`，且把「代理 502」误当成「学校没有官网」。本脚本是最后一轮：
  - verified / parent_shared：必须回源首页 title/meta 命中本校名
    （verified_external 是独立网页读取通道自证，证据与时间在候选台账里）；
  - selfreported_blocked：本校域名页面被搜索引擎收录，但本机代理无法回源，
    只写 URL 并保留 `unverified`，绝不冒充已验证；
  - no_public_site：军网内网 / 占位页 / 无公开首页，website 留 NULL，
    标记 `rejected` 并在 `ref_school_website_decision` 写清原因。

  最终 `core_school` 每一所都有且仅有一条决策记录；这是「100% 完整」的可审计
  口径：**决策 100%**，URL 非空率另算，不用猜 URL 去凑 100%。

用法：
  python -m etl.school_website_finalize --dry-run
  python -m etl.school_website_finalize --apply
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from school_website_reverify import core_name, verify  # noqa: E402
from schema_guard import emergency_snapshot  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
CANDIDATES = ROOT / "data" / "registry" / "school_website_finalize_candidates.json"
REPORT = ROOT / "data" / "registry" / "school_website_finalize_report.json"


def names_of(row: dict, aliases: list[str] | None = None) -> tuple[set[str], set[str]]:
    names = {row.get(k) or "" for k in ("name", "short_name", "name_raw")}
    names |= set(aliases or [])
    names = {n.strip() for n in names if n and n.strip()}
    cores = {core_name(n) for n in names if len(n) >= 4}
    return names, cores


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    cfg = json.loads(CANDIDATES.read_text(encoding="utf-8"))
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    schools = {r["school_id"]: dict(r) for r in con.execute(
        "SELECT school_id,name,short_name,name_raw,website,website_verify,"
        "merged_into,latest_year FROM core_school")}
    con.close()

    planned: dict[str, dict] = {}
    failures: list[dict] = []

    for group, decision in (("verified", "verified_homepage"),
                            ("parent_shared", "parent_shared")):
        for c in cfg[group]:
            sid = c["school_id"]
            row = schools.get(sid)
            if not row:
                failures.append({"school_id": sid, "reason": "school_id 不存在"})
                continue
            names, cores = names_of(row, c.get("aliases"))
            v = verify(c["url"], names, cores)
            if not v.get("ok"):
                failures.append({"school_id": sid, "url": c["url"],
                                 "reason": v.get("reason"), "title": v.get("title", "")})
                continue
            planned[sid] = {
                "decision": decision, "url": c["url"],
                "evidence": f"{c['evidence']}（本次回源：{v['reason']}）",
                "source": c["source"], "verify": "verified"}

    for c in cfg["verified_external"]:
        sid = c["school_id"]
        row = schools.get(sid)
        if not row:
            failures.append({"school_id": sid, "reason": "school_id 不存在"})
            continue
        planned[sid] = {
            "decision": "verified_homepage", "url": c["url"],
            "evidence": c["evidence"], "source": c["source"], "verify": "verified"}

    for c in cfg["selfreported_blocked"]:
        sid = c["school_id"]
        if sid not in schools:
            failures.append({"school_id": sid, "reason": "school_id 不存在"})
            continue
        planned[sid] = {
            "decision": "selfreported_blocked", "url": c["url"],
            "evidence": c["evidence"], "source": c["source"], "verify": "unverified"}

    for c in cfg["no_public_site"]:
        sid = c["school_id"]
        if sid not in schools:
            failures.append({"school_id": sid, "reason": "school_id 不存在"})
            continue
        planned[sid] = {
            "decision": "no_public_site", "url": None,
            "evidence": f"{c['reason']}：{c['evidence']}",
            "source": "public_web_check", "verify": "rejected"}

    if failures:
        print("自证失败/候选异常，整批中止：", file=sys.stderr)
        for f in failures:
            print("  ", f, file=sys.stderr)
        return 2

    # 同一 URL 多校冲突：只有显式 parent_shared 组允许共用母校主页
    by_url: dict[str, list[str]] = defaultdict(list)
    for sid, p in planned.items():
        if p["url"]:
            by_url[p["url"]].append(sid)
    for url, sids in by_url.items():
        if len(sids) > 1 and any(planned[s]["decision"] != "parent_shared" for s in sids):
            print(f"URL 冲突且非 parent_shared：{url} -> {sids}", file=sys.stderr)
            return 2

    # 给 core_school 每一行生成一条决策，空值也必须显式归因
    decisions: dict[str, dict] = {}
    for sid, row in schools.items():
        if sid in planned:
            p = planned[sid]
            decisions[sid] = dict(p)
            continue
        web = (row["website"] or "").strip()
        if web:
            decision = ("verified_homepage" if row["website_verify"] == "verified"
                        else "unverified_existing")
            evidence = f"既有官网字段，采集时状态={row['website_verify'] or '<null>'}"
            source = "existing_core_school"
        elif row["merged_into"] or (row["latest_year"] or 0) < 2026:
            decision = "historical_out_of_scope"
            evidence = (f"latest_year={row['latest_year']}, merged_into={row['merged_into']}；"
                        "非 2026 在招院校，不参与当年官网覆盖率")
            source = "scope_rule"
        else:
            # 2026 在招但无 URL 且不在显式台账里 = 决策漏项，直接失败
            print(f"决策漏项：{sid} {row['name']} 无官网且无归因", file=sys.stderr)
            return 2
        decisions[sid] = {"decision": decision, "url": web or None,
                          "evidence": evidence, "source": source, "verify": None}

    active = [r for r in schools.values() if (r["latest_year"] or 0) >= 2026
              and not r["merged_into"]]
    cnt = Counter(d["decision"] for d in decisions.values())
    active_cnt = Counter(decisions[r["school_id"]]["decision"] for r in active)
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    print(f"core_school 总数 {len(schools)}；2026 在招 {len(active)}")
    print("全库决策分布：", dict(cnt))
    print("2026 决策分布：", dict(active_cnt))
    print("本次新增/修正：")
    for sid, p in sorted(planned.items()):
        print(f"  {sid:14s} {schools[sid]['name'][:24]:26s} "
              f"{p['decision']:20s} {p['url'] or '<无公开网址>'}")

    report = {
        "generated_at": now, "policy": cfg["policy"],
        "total_schools": len(schools), "active_2026": len(active),
        "decision_counts": dict(cnt), "active_decision_counts": dict(active_cnt),
        "planned": {sid: p for sid, p in sorted(planned.items())},
    }
    if args.dry_run:
        print("dry-run：未写库。")
        return 0

    snap = emergency_snapshot(DB, label="pre_website_finalize")
    print("快照:", snap)
    con = sqlite3.connect(DB)
    changed = 0
    for sid, p in sorted(planned.items()):
        row = schools[sid]
        want_url = p["url"]
        cur_url = (row["website"] or "").strip()
        # 已有 URL 且不是本次要换的目标 → 不覆盖别人的成果
        if cur_url and cur_url != want_url:
            print(f"  跳过（已有不同 URL）：{sid} {cur_url} -> {want_url}")
            continue
        if want_url:
            src = f"finalize:{p['source']}"
            changed += con.execute(
                """UPDATE core_school SET website=?,website_verify=?,website_source=?,
                          website_checked_at=?
                   WHERE school_id=?""",
                (want_url, p["verify"], src, now, sid)).rowcount
        elif not cur_url:
            changed += con.execute(
                """UPDATE core_school SET website_verify='rejected',website_source=?,
                          website_checked_at=?
                   WHERE school_id=? AND (website IS NULL OR website='')""",
                (f"no_public_site:{p['source']}", now, sid)).rowcount
    for sid, d in decisions.items():
        scope = "active2026" if (schools[sid]["latest_year"] or 0) >= 2026 \
            and not schools[sid]["merged_into"] else "historical"
        con.execute("""INSERT OR REPLACE INTO ref_school_website_decision
                       (school_id,scope,decision,url,evidence,source,decided_at)
                       VALUES (?,?,?,?,?,?,?)""",
                    (sid, scope, d["decision"], d["url"], d["evidence"], d["source"], now))
    con.commit()
    # 读回验收
    check = con.execute(
        """SELECT COUNT(*) FROM core_school s
            LEFT JOIN ref_school_website_decision d ON d.school_id=s.school_id
            WHERE d.school_id IS NULL""").fetchone()[0]
    bad_active = con.execute(
        """SELECT COUNT(*) FROM core_school s
            JOIN ref_school_website_decision d ON d.school_id=s.school_id
           WHERE (s.website IS NULL OR TRIM(s.website)='')
             AND (s.latest_year>=2026 AND s.merged_into IS NULL)
             AND d.decision NOT IN ('no_public_site')""").fetchone()[0]
    con.close()
    report["written"] = changed
    report["readback_missing_decisions"] = check
    report["readback_active_blank_without_decision"] = bad_active
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"写库 core_school {changed} 行；决策台账 {len(decisions)} 行")
    print(f"读回：无决策 {check}；在招空值但非 no_public_site {bad_active}")
    return 0 if check == 0 and bad_active == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
