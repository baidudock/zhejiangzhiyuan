"""G-04 / G-14：补齐 2021–2022 一分一段，并修正 2023–2024 最高分段漏行。

为什么单独写增量脚本而不重跑 etl.build：
    build 是全量重建，会 wipe 章程/军警/就业/计划等所有模块表。
    分数段只是 admit_score_rank 的一张表，用 INSERT OR REPLACE 增量写即可。

用法：
    python etl/backfill_rank.py            # 干跑，只报告
    python etl/backfill_rank.py --apply    # 写库

2026-12-05 修复点：
    - 2021 官方 PDF 最高分段是三列 "687↑ 331 331"，原 read_score_rank_pdf
      只认两列，整行丢弃；2023/2024 同样漏了最高分段。
    - 2022 官方源是 .doc，Word COM 转 txt 后为逐单元格文本，新增
      read_score_rank_doc_txt 解析。
"""
from __future__ import annotations

import argparse
import hashlib
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
sys.path.insert(0, str(ROOT))
from etl import sources  # noqa: E402  相对导入需要包上下文

U2021 = "https://www.zjzs.net/plug-in/ueditor/jsp/upload/20210626/9911624688069633.pdf"
U2022 = ("https://t4.chei.com.cn/news/getfile/"
         "2197995405-2197995404-df77c926332e8bf7a5f02407c1c568d9.doc")

SOURCES = [
    (2021, "data/raw/plan/rank2021.pdf", "pdf", U2021,
     "2021 成绩分数段表（总分，考试院 PDF）"),
    (2022, "data/raw/plan/rank2022.txt", "doc_txt", U2022,
     "2022 成绩分数段表（总分，考试院 .doc 经 Word 转 txt）"),
    (2023, "data/raw/plan/rank2023.pdf", "pdf",
     "https://www.zjzs.net/picture/0/plug-in/ueditor/jsp/upload/2023626/1687749056838007557.pdf",
     "2023 成绩分数段表（总分）"),
    (2024, "data/raw/plan/rank2024.pdf", "pdf",
     "https://www.zjzs.net/art/2024/6/26/art_155_9758.html",
     "2024 成绩分数段表（总分）"),
    (2025, "data/raw/plan/rank2025.pdf", "pdf",
     "https://www.zjzs.net/attach/0/a5aea92c4e474db78c43d1a86934dd2e.pdf",
     "2025 成绩分数段表（总分）"),
]


def parse(rel: str, kind: str, year: int) -> list[dict]:
    p = ROOT / rel
    if not p.exists():
        raise FileNotFoundError(p)
    if kind == "pdf":
        return sources.read_score_rank_pdf(p, year)
    if kind == "doc_txt":
        return sources.read_score_rank_doc_txt(p, year)
    raise ValueError(f"unknown kind: {kind}")


def validate(rows: list[dict]) -> list[str]:
    errs = []
    if len(rows) < 300:
        errs.append(f"分段行数仅 {len(rows)}，正常应 400+")
    cums = [r["cumulative"] for r in rows]
    if any(b <= a for a, b in zip(cums, cums[1:])):
        errs.append("累计人数非严格递增")
    if rows and rows[0]["score"] < 600:
        errs.append(f"最高分段 {rows[0]['score']} 偏低，疑似漏行")
    return errs


def register(con, batch_id, rel, url, year, n, note):
    p = ROOT / rel if rel else None
    digest = hashlib.sha256(p.read_bytes()).hexdigest() if p and p.exists() else None
    con.execute(
        "INSERT OR REPLACE INTO ops_import_batch"
        "(batch_id, source_file, source_url, file_sha256, dataset, year,"
        " rows_total, rows_ok, rows_rejected, note) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (batch_id, rel, url, digest, "score_rank", year, n, n, 0, note))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    total = 0
    for year, rel, kind, url, note in SOURCES:
        rows = parse(rel, kind, year)
        errs = validate(rows)
        before = con.execute(
            "SELECT COUNT(*) FROM admit_score_rank WHERE year=? AND category='普通类'",
            (year,)).fetchone()[0]
        print(f"{year}: 解析 {len(rows)} 行（库内 {before}），"
              f"top={rows[0]['score'] if rows else '-'}, "
              f"bottom={rows[-1]['score'] if rows else '-'}")
        if errs:
            print("  校验失败:", "; ".join(errs))
            return 1
        if args.apply:
            con.executemany(
                "INSERT OR REPLACE INTO admit_score_rank"
                "(year, category, score, count_at_score, cumulative, source, confidence)"
                " VALUES(?,'普通类',?,?,?,'official_pdf',1.0)",
                [(r["year"], r["score"], r["count"], r["cumulative"]) for r in rows])
            register(con, f"B06-rank{year}", rel, url, year, len(rows), note)
            after = con.execute(
                "SELECT COUNT(*) FROM admit_score_rank WHERE year=? AND category='普通类'",
                (year,)).fetchone()[0]
            print(f"  已写入 → {after} 行")
        total += len(rows)
        con.commit()
    con.close()
    print(("APPLY" if args.apply else "DRY-RUN") + f" 完成，共 {total} 行")
    return 0


if __name__ == "__main__":
    sys.exit(main())
