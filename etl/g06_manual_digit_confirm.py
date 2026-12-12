"""G-06 图片型计划表：人工转录 + 机器双重对账后落库。

为什么需要它（2026-12-10）：
  浙江工商 2026、温州医科 2026 的章程正文页能抓到（此前是页面死链/改版），
  计划表是**图片**。RapidOCR 的专业名逐行都对，但窄列数字漏读：
    浙江工商 27 行 → 303 / 官方 360
    温州医科 16 行 → 165 / 官方 200
  按既有铁律（对账拒 0、不从总量反推分专业），这些结果只能 REJECT。
  于是按图逐行转录数字，再用两道独立校验锁死：
    ① 计划数合计 == 章程正文官方总量；
    ② 行数与专业名**逐行顺序**与 OCR 结果一致（防串行/漏行）。
  任一不符就不写库。

这不违反「不从校级总量反推计划数」：总量只做**校验**，
每一行的值都来自图上那一格，不是由总量分摊出来的。

用法：
    python etl/g06_manual_digit_confirm.py            # 干跑
    python etl/g06_manual_digit_confirm.py --apply    # 写回
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
ATT = ROOT / "data" / "g06" / "attachments"
MANIFEST = ROOT / "data" / "g06" / "manual_transcription_2026.json"
sys.path.insert(0, str(ROOT / "etl"))

import g06_plan_collect as g  # noqa: E402
import g06_ocr_collect as o  # noqa: E402


def norm_name(s: str) -> str:
    """只留汉字，用于 OCR 截断名与完整名的前缀比对。

    必须去掉数字/字母：OCR 把「临床医学（5+3一体化，儿科学方向）」
    截成「临床医学科学方向）」，保留数字时前 6 字对不上；
    只比汉字前 4 字（学科门类/专业类）才是稳定的锚。
    """
    return re.sub(r"[^\u4e00-\u9fff]", "", s or "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    from rapidocr_onnxruntime import RapidOCR
    ocr = RapidOCR()

    ok_n = 0
    for e in manifest["entries"]:
        name, year = e["school"], int(e["year"])
        print(f"== {name} {year}")
        src = con.execute("SELECT * FROM g06_plan_source WHERE source_id=?",
                          (e["source_id"],)).fetchone()
        if not src or src["school_name"] != name or src["year"] != year:
            print("   × source_id 与清单不符")
            continue

        # ① 官方总量必须能从章程正文独立读出，且与清单一致
        text = g.decode_raw(g.fetch(e["charter_url"]))
        total = o.official_total(text)
        if total != e["official_total"]:
            print(f"   × 正文总量 {total} ≠ 清单 {e['official_total']}")
            continue

        rows = e["rows"]
        counts = [int(r[2]) for r in rows]
        if any(c <= 0 for c in counts):
            print("   × 存在非正计划数")
            continue
        if sum(counts) != total:
            print(f"   × 转录合计 {sum(counts)} ≠ 官方 {total}")
            continue

        # ② 下载原图，OCR 只用来校验「行序 + 专业名」，数字用转录值
        fp, raw = o.cached_download(e["attachment_url"], year,
                                    o.hashlib.md5(e["attachment_url"].encode()).hexdigest()[:12],
                                    args.refresh)
        ocr_items = o.ocr_one(ocr, fp, True)
        if len(ocr_items) != len(rows):
            print(f"   × OCR 行数 {len(ocr_items)} ≠ 转录行数 {len(rows)}")
            continue
        bad = []
        for i, (oi, row) in enumerate(zip(ocr_items, rows)):
            a, b = norm_name(oi.get("major_name") or ""), norm_name(row[1])
            # OCR 长名会被表格裁断，只要求专业主干前 4 字一致，或互为子串
            if not (a[:4] == b[:4] or a[:8] in b or b[:8] in a):
                bad.append((i, oi.get("major_name"), row[1]))
        if bad:
            print(f"   × 行序/专业名不一致 {bad[:3]}")
            continue
        print(f"   ✓ {len(rows)} 行 / 合计 {sum(counts)} = 官方 {total}；"
              f"OCR 逐行校名一致；图 {fp.name}")

        if args.apply:
            items = [{
                "category": r[0], "major_name": r[1], "plan_count": r[2],
                "duration": None, "tuition": r[4], "subject_req": r[3],
                "remark": None,
                "raw_snippet": f"[人工转录+机器对账] {e['attachment_note']} "
                               f"图 {fp.name} 行 {i + 1}",
            } for i, r in enumerate(rows)]
            o.write_back(con, e["source_id"], items, "manual_ocr_checked",
                         "校方章程正文图片表格")
        ok_n += 1

    if args.apply:
        con.commit()
    print(f"\n通过对账 {ok_n}/{len(manifest['entries'])}"
          + ("（已写入）" if args.apply else "（干跑）"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
