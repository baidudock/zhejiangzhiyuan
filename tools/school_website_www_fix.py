#!/usr/bin/env python3
"""订正 4 条校方官网 URL 的主机名（裸域不解析 / 域名少写字母）。

## 背景（2026-12-17 实测，链接变更监控 6 条 fetch_blocked 的根因之一）

* `wmu.edu.cn`、`wzpt.edu.cn` 裸域 DNS `getaddrinfo failed`；`www.<apex>` 正常解析，
  证书 SAN 为 `*.wmu.edu.cn` / `*.wzpt.edu.cn` —— 同主域的主机名规范化，不是猜 URL。
* 浙江工商大学库里存 `https://zjsu.edu.cn/`，该主机证书 `CN=*.zjgsu.edu.cn`
  （curl 报 SEC_E_WRONG_PRINCIPAL）；`https://www.zjgsu.edu.cn/` 返回 200、
  标题「浙江工商大学」——域名少写一个 g。
* 温州职业技术大学（S4133010864，2026 在招本科）沿用同站 `https://wzpt.edu.cn/`，
  同批订正。

## 只动三处，口径不变

1. `core_school.website` 换主机名；`website_source` 追加 `|www-normalized` 留痕；
   `website_checked_at` 记本次核验时间。
2. `ref_school_website_decision.url` 同步为订正后 URL、`evidence` 记录证据、
   `decided_at` 更新；`decision`/`scope`/`website_verify` 一律不动
   （BB78 的决策闭环口径不受影响）。
3. 只在当前值等于预期旧值时更新（幂等，重跑跳过）。

Usage:
    python tools/school_website_www_fix.py            # 预演
    python tools/school_website_www_fix.py --apply    # 快照后写库
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from db_snapshot import create as create_snapshot  # noqa: E402

DB = ROOT / "data" / "gaokao.db"
ROLLBACK = ROOT / "data" / "registry" / "school_website_www_fix.json"
SNAPSHOT_LABEL = "pre_school_website_www_fix"
SOURCE_TAG = "|www-normalized"

FIXES: list[dict[str, str]] = [
    {
        "school_id": "S4133010353", "name": "浙江工商大学",
        "old": "https://zjsu.edu.cn/", "new": "https://www.zjgsu.edu.cn/",
        "evidence": "域名少写 g：zjsu.edu.cn 证书 CN=*.zjgsu.edu.cn（名不匹配）；"
                    "www.zjgsu.edu.cn 200 且标题「浙江工商大学」",
    },
    {
        "school_id": "S4133013284", "name": "温州医科大学仁济学院",
        "old": "https://wmu.edu.cn/", "new": "https://www.wmu.edu.cn/",
        "evidence": "裸域 wmu.edu.cn DNS 不解析；www.wmu.edu.cn 正常、"
                    "证书 SAN=*.wmu.edu.cn、首页标题「温州医科大学」",
    },
    {
        "school_id": "SX00035", "name": "温州职业技术学院",
        "old": "https://wzpt.edu.cn/", "new": "https://www.wzpt.edu.cn/",
        "evidence": "裸域 wzpt.edu.cn DNS 不解析；www.wzpt.edu.cn 正常、"
                    "证书 CN=*.wzpt.edu.cn、首页标题「温州职业技术学院」",
    },
    {
        "school_id": "S4133010864", "name": "温州职业技术大学",
        "old": "https://wzpt.edu.cn/", "new": "https://www.wzpt.edu.cn/",
        "evidence": "升格后沿用同站，与 SX00035 同批做裸域→www 主机名规范化",
    },
]


def plan(con: sqlite3.Connection) -> dict[str, Any]:
    con.row_factory = sqlite3.Row
    todo, skip = [], []
    for f in FIXES:
        s = con.execute("SELECT school_id, name, website, website_source,"
                        " website_verify FROM core_school WHERE school_id=?",
                        (f["school_id"],)).fetchone()
        if not s:
            skip.append({**f, "why": "core_school 无此行"})
            continue
        if s["name"] != f["name"]:
            skip.append({**f, "why": f"校名不符（现 {s['name']}）"})
            continue
        if (s["website"] or "") == f["new"]:
            skip.append({**f, "why": "已是目标 URL（幂等跳过）"})
            continue
        if (s["website"] or "") != f["old"]:
            skip.append({**f, "why": f"当前 URL 非预期旧值（{s['website']!r}）"})
            continue
        d = con.execute("SELECT decision, url FROM ref_school_website_decision"
                        " WHERE school_id=?", (f["school_id"],)).fetchone()
        todo.append({**f, "decision": d["decision"] if d else None,
                     "decision_url": d["url"] if d else None,
                     "website_source": s["website_source"],
                     "website_verify": s["website_verify"]})
    return {"todo": todo, "skip": skip}


def summarise(p: dict[str, Any]) -> str:
    lines = [f"可订正 {len(p['todo'])} 条 / 跳过 {len(p['skip'])} 条"]
    for t in p["todo"]:
        lines.append(f"  {t['school_id']} {t['name']}: {t['old']} -> {t['new']}"
                     f"（决策 {t['decision']}，verify={t['website_verify']}）")
    for s in p["skip"]:
        lines.append(f"  SKIP {s['school_id']} {s['name']}: {s['why']}")
    return "\n".join(lines)


def apply(p: dict[str, Any]) -> dict[str, Any]:
    if not p["todo"]:
        return {"applied_at": datetime.now().isoformat(timespec="seconds"),
                "snapshot_label": None, "updated_core_school": 0,
                "updated_decision": 0, "rows": []}
    create_snapshot(SNAPSHOT_LABEL)
    now = datetime.now().isoformat(timespec="seconds")
    con = sqlite3.connect(DB)
    n_school = n_dec = 0
    try:
        con.execute("BEGIN IMMEDIATE")
        for t in p["todo"]:
            src = (t["website_source"] or "")
            if SOURCE_TAG not in src:
                src = (src + SOURCE_TAG) if src else "www-normalized"
            cur = con.execute(
                "UPDATE core_school SET website=?, website_source=?,"
                " website_checked_at=? WHERE school_id=? AND website=?",
                (t["new"], src, now, t["school_id"], t["old"]))
            n_school += cur.rowcount
            if t["decision"] is not None:
                cur = con.execute(
                    "UPDATE ref_school_website_decision SET url=?, evidence=?,"
                    " decided_at=? WHERE school_id=? AND url=?",
                    (t["new"], t["evidence"], now, t["school_id"], t["old"]))
                n_dec += cur.rowcount
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    payload = {
        "applied_at": now,
        "snapshot_label": SNAPSHOT_LABEL,
        "updated_core_school": n_school,
        "updated_decision": n_dec,
        "rollback": ("回滚：按本文件 rows 的 old 值 UPDATE 回 core_school.website 与 "
                     "ref_school_website_decision.url；或恢复 snapshot_label 指向的快照。"),
        "rows": p["todo"],
    }
    ROLLBACK.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    return payload


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写库（默认只预演）")
    ap.add_argument("--db", default=str(DB), help="只给负向测试用")
    args = ap.parse_args()

    con = sqlite3.connect(f"file:{Path(args.db).resolve()}?mode=ro", uri=True)
    try:
        p = plan(con)
    finally:
        con.close()
    print(summarise(p))
    if not args.apply:
        print("\n预演结束。加 --apply 写库。")
        return 0
    payload = apply(p)
    print(f"\n已更新 core_school {payload['updated_core_school']} 行 /"
          f" 决策台账 {payload['updated_decision']} 行")
    print(f"回滚侧车：{ROLLBACK.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
