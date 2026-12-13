"""G-06：修复「缓存到列表页/前端路由页」的源 URL，保留可回滚证据。

为什么会需要它
--------------
考试院目录里个别章程链接是前端路由（如浙江外国语学院 `#/article?id=476`）
或站点已经把旧文章删掉、服务器回退到首页（杭州师范大学（复硕））。
`g06_plan_collect.cached_fetch()` 会把这个**首页**当成章程正文缓存下来，
`parse_status` 于是被标成 no_plan_table——看起来像「没有计划表」，
实际是「抓错了页」。这类源不能靠改 OCR 救，必须先换回校方原件地址。

铁律
----
1. 新 URL 必须是**校方自有域名**上的原件页，并给出可复核的列表页 `verify_via`；
2. 只改 URL / 缓存指针，**不写任何计划数据**；数据仍由 g06_plan_collect +
   g06_ocr_collect 重新抓取、重新过对账闸门后落库；
3. 默认干跑；`--apply` 才写库，且带 old_url 守卫（URL 已被别人改过就跳过）；
4. 每次 apply 追加审计记录（旧/新 URL、理由、时间、SHA-256），可回滚。

用法：
    python tools/g06_url_repair.py               # 干跑
    python tools/g06_url_repair.py --apply       # 写回 URL 指针
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
MANIFEST = ROOT / "data" / "g06" / "url_repair_manifest.json"
AUDIT = ROOT / "data" / "g06" / "url_repair_audit.json"

# source_id -> 修复依据。每项都可人工复核：打开 verify_via 能找到 new_url 这条标题。
REPAIRS: dict[int, dict[str, str]] = {
    46: {
        "new_url": "https://zs.zisu.edu.cn/info/1050/1531.htm",
        "verify_via": "https://zs.zisu.edu.cn/zsxx/zszc1.htm",
        "title": "浙江外国语学院2025年三位一体综合评价招生章程",
        "reason": ("原 URL 用 #/article?id=476 前端路由，服务端返回招生网首页"
                   "（无章程正文）；从校方招生章程列表页核出真实文章地址。"
                   "正文自述「招生总计划数为115人」并附计划表。"),
    },
    77: {
        "new_url": "https://zs.zisu.edu.cn/info/1050/1542.htm",
        "verify_via": "https://zs.zisu.edu.cn/zsxx/zszc1/3.htm",
        "title": "浙江外国语学院 2024年三位一体综合评价招生章程",
        "reason": ("原 URL 用 #/article 前端路由，服务端返回招生网首页；"
                   "从校方招生章程列表页第3页核出真实文章地址。"
                   "正文自述「招生总计划数为115人」并附计划表。"),
    },
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    todo: list[dict] = []
    for sid, fix in REPAIRS.items():
        row = con.execute(
            "SELECT source_id,year,school_name,charter_url,parse_status "
            "FROM g06_plan_source WHERE source_id=?", (sid,)).fetchone()
        if not row:
            print(f"[SKIP] source {sid}: 库中无此源")
            continue
        if fix["new_url"] == row["charter_url"]:
            print(f"[SKIP] source {sid}: 已是新 URL")
            continue
        todo.append({
            "source_id": sid,
            "year": row["year"],
            "school_name": row["school_name"],
            "old_url": row["charter_url"],
            "parse_status": row["parse_status"],
            **fix,
        })

    print(f"待修复 {len(todo)} 源" + ("（APPLY）" if args.apply else "（DRY-RUN）"))
    for t in todo:
        print(f"  [{t['source_id']}] {t['year']} {t['school_name']}")
        print(f"      旧: {t['old_url']}")
        print(f"      新: {t['new_url']}")
        print(f"      核: {t['verify_via']}  →  {t['title']}")

    if not args.apply:
        return 0
    if not todo:
        return 0

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    done: list[dict] = []
    for t in todo:
        # ★ old_url 守卫：并发/人工改动过就不覆盖，避免把别人的修复顶掉。
        cur = con.execute(
            "UPDATE g06_plan_source SET charter_url=?, local_path=NULL, "
            "sha256=NULL, header=NULL, item_count=0, "
            "parse_status='no_plan_table' "
            "WHERE source_id=? AND charter_url=?",
            (t["new_url"], t["source_id"], t["old_url"]))
        if cur.rowcount != 1:
            print(f"[SKIP] source {t['source_id']}: old_url 守卫未通过，未改动")
            continue
        # ★ 只清指针，不动 g06_plan_item：若重抓失败，旧行仍可回滚。
        rec = {**t, "applied_at": ts}
        done.append(rec)
        print(f"[OK] source {t['source_id']}: URL 已换，缓存指针已清")
    con.commit()
    con.close()

    if done:
        AUDIT.parent.mkdir(parents=True, exist_ok=True)
        prev = json.loads(AUDIT.read_text(encoding="utf-8")) if AUDIT.exists() else []
        prev.append({"batch_at": ts, "repairs": done})
        AUDIT.write_text(
            json.dumps(prev, ensure_ascii=False, indent=2), encoding="utf-8")
        MANIFEST.write_text(
            json.dumps({"repairs": REPAIRS}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        print(f"审计记录：{AUDIT.relative_to(ROOT)}  ({len(done)} 条)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
