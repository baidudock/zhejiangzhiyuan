"""G-11 章程条款**本地缓存重抽**（不联网）。

用途：抽取逻辑（charter_scope_gate / charter_subject_gate / RULES）变更后，
      用 data/charter/html/ 下已缓存的原件重新跑一遍抽取并覆盖落库。
      绝不下载 —— 原件已在本地，网络只会在 main() 里出现。

与 charter_extract.main() 的区别：
  * main() 会为缺失的页面发起下载；本脚本缺页面就跳过并计入 skip。
  * main() 会顺带 INSERT/UPDATE school_charter 元信息；本脚本只重写
    charter_clause / charter_scoped_clause 两张条款表，**不动** school_charter
    （school_id / match_type / text_len 与抽取逻辑无关，没必要重算）。

用法：
    python etl/reextract_charters.py            # 试跑，只统计不写库
    python etl/reextract_charters.py --apply    # 真正覆盖落库
    python etl/reextract_charters.py --apply --year 2026
    python etl/reextract_charters.py --apply --limit 20 --verbose
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from charter_extract import (  # noqa: E402
    DB,
    ROOT,
    build_matcher,
    clean_school_name,
    ensure_schema,
    extract_clauses,
    extract_scoped_clauses,
    html_to_text,
)

# ★ 图片型章程的 OCR 正文（`etl/charter_ocr.py` 落盘）。
#   HTML 里只有导语，正文在扫描图里 —— 只读 HTML 重抽会把 OCR 抽出的条款
#   删成 0 条，而 `parse_status` 仍是 'ok'，库看着正常、内容却空了。
#   实测：第一次重抽就把 54188/83105 的 10 条条款清成 0 条。
#   有 OCR 正文且比 HTML 正文长时**优先用它**，与文本章程口径一致。
OCR_DIR = ROOT / "data" / "charter" / "ocr"


def charter_text(fp: Path, source_id: str) -> str:
    """取一篇章程的正文：OCR 正文优先（更长者胜），否则用 HTML 正文。"""
    html = html_to_text(fp.read_text(encoding="utf-8", errors="ignore"))
    ocr_fp = OCR_DIR / f"{source_id}.txt"
    if ocr_fp.exists():
        ocr = ocr_fp.read_text(encoding="utf-8", errors="ignore")
        if len(ocr) > len(html):
            return ocr
    return html


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写库；默认只试跑")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--year", type=int, default=0)
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--batch", type=int, default=200, help="每多少篇提交一次")
    args = ap.parse_args()

    conn = sqlite3.connect(DB)
    if args.apply:
        ensure_schema(conn)

    sql = """SELECT charter_id, school_id, school_name, year, local_path
               FROM school_charter
              WHERE source = 'dxsbb' AND local_path IS NOT NULL"""
    params: list = []
    if args.year:
        sql += " AND year = ?"
        params.append(args.year)
    sql += " ORDER BY charter_id"
    rows = conn.execute(sql, params).fetchall()
    if args.limit:
        rows = rows[: args.limit]

    matcher = build_matcher(conn)

    stat = {"charter": 0, "skip": 0, "failed": 0, "clause": 0, "scoped": 0}
    old_clause = conn.execute("SELECT COUNT(*) FROM charter_clause").fetchone()[0]
    old_scoped = conn.execute("SELECT COUNT(*) FROM charter_scoped_clause").fetchone()[0]

    for i, (cid, sid0, sname, year, local_path) in enumerate(rows, 1):
        fp = ROOT / local_path if local_path else None
        if not fp or not fp.exists():
            stat["skip"] += 1
            continue
        try:
            text = charter_text(fp, fp.stem)
            # ★ 匹配必须先于抽取：school_id 决定「外语类各专业」这类
            #   类级表述的展开范围。school_charter 里已存了 school_id，
            #   但历史数据存在 match_type='none' 的脏值，用 matcher 复核一次
            #   更稳（matcher 是纯函数，不产生副作用）。
            clean_name = clean_school_name(sname)
            sid, _mt = matcher(clean_name)
            if sid is None:
                sid = sid0
            clauses = extract_clauses(text, sid)
            scoped = extract_scoped_clauses(text, sid)
            stat["charter"] += 1
            stat["clause"] += len(clauses)
            stat["scoped"] += len(scoped)
            if args.verbose and (clauses or scoped):
                print(f"[{cid}] {sname} {year}  clause={len(clauses)} scoped={len(scoped)}")

            if args.apply:
                conn.execute("DELETE FROM charter_clause WHERE charter_id=?", (cid,))
                conn.executemany(
                    """INSERT INTO charter_clause
                       (charter_id,category,subject,operator,value,unit,scope,raw_text,section,confidence)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    [(cid, c["category"], c["subject"], c["operator"], c["value"],
                      c["unit"], c["scope"], c["raw_text"], c["section"], c["confidence"])
                     for c in clauses],
                )
                conn.execute("DELETE FROM charter_scoped_clause WHERE charter_id=?", (cid,))
                conn.executemany(
                    """INSERT OR IGNORE INTO charter_scoped_clause
                       (charter_id,school_id,category,subject,operator,value,scope,raw_text,section,confidence)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    [(cid, sid, c["category"], c.get("subject"), c["operator"], c["value"],
                      c["scope"], c["raw_text"], c["section"], c["confidence"])
                     for c in scoped],
                )
                if i % args.batch == 0:
                    conn.commit()
        except Exception as e:  # noqa: BLE001
            stat["failed"] += 1
            print(f"[{i}/{len(rows)}] FAIL charter_id={cid} {sname}: {e}", flush=True)

        if i % 300 == 0:
            print(f"[{i}/{len(rows)}] clause={stat['clause']} scoped={stat['scoped']} "
                  f"skip={stat['skip']} fail={stat['failed']}", flush=True)

    if args.apply:
        conn.commit()

    new_clause = conn.execute("SELECT COUNT(*) FROM charter_clause").fetchone()[0]
    new_scoped = conn.execute("SELECT COUNT(*) FROM charter_scoped_clause").fetchone()[0]
    print(f"\n章程 {stat['charter']} 篇 / 跳过 {stat['skip']} / 失败 {stat['failed']}")
    print(f"新抽：charter_clause {stat['clause']} 条，charter_scoped_clause {stat['scoped']} 条")
    if args.apply:
        print(f"落库：charter_clause {old_clause} → {new_clause}")
        print(f"      charter_scoped_clause {old_scoped} → {new_scoped}")
    else:
        print("（试跑，未写库；加 --apply 生效）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
