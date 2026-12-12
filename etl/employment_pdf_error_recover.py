"""G-19 pdf_error 专项恢复：用校方官网上的新附件替换已死链接。

为什么单独做一个工具，而不是改 employment_official_collect.py：
  * 那个采集器只处理 `no_pdf_link`，并且按 (school, grad_year) 匹配；
    这里要处理的是 `pdf_error`，必须**按 index_url 精确命中**——
    同校同年多条索引时按校名匹配会挂错行（2026-12-10 踩过，见踩坑 #70）。
  * 恢复是有证据的替换，不是重新采集：manifest 里每条都要给出
    校方原文页 + 新 PDF 链接，且必须能自证年份。

三道防线（不满足就不动 status）：
  1. 官方域：只收 edu.cn（与采集器同一实现）；
  2. 魔数 + 文本层：必须是 %PDF 且抽出 ≥200 字，图片型走 OCR 回退；
  3. 年份自证：正文前 400 字里要能找到「<grad_year>届」和校名关键词，
     否则拒收 —— 防止把同名学校的另一年度报告挂到这条索引上。

用法：
    python etl/employment_pdf_error_recover.py            # 干跑
    python etl/employment_pdf_error_recover.py --apply    # 落 TXT + 改 status
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import employment_official_collect as oc  # noqa: E402

MANIFEST = ROOT / "data" / "employment" / "pdf_error_recover.json"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
OUTDIR = ROOT / "data" / "employment" / "reports"
MIN_TEXT = 200


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    got = []

    for m in manifest:
        school, year = m["school"], int(m["grad_year"])
        pdf_url = m["pdf_url"]
        print(f"== {school} {year}")
        if not oc.official(pdf_url) and not oc.official(m.get("official_url", "")):
            print("   × 非校方官方域，拒收")
            continue

        # 按 index_url 精确命中，绝不按校名猜
        matches = [s for s in statuses
                   if s.get("index_url") == m["index_url"]]
        if len(matches) != 1:
            print(f"   × index_url 命中 {len(matches)} 条，必须唯一")
            continue
        st = matches[0]
        if st.get("status") != "pdf_error":
            print(f"   × 当前状态是 {st.get('status')}，不是 pdf_error，跳过")
            continue

        try:
            raw = oc.get(pdf_url)
        except Exception as e:
            print(f"   × 下载失败 {type(e).__name__}: {str(e)[:80]}")
            continue
        if raw[:4] != b"%PDF":
            print("   × 不是 PDF（魔数不符）")
            continue
        text, pages = oc.pdf_text(raw)
        flat = re.sub(r"\s+", "", text)
        if len(flat) < MIN_TEXT:
            print(f"   × 文本层仅 {len(flat)} 字，需 OCR 回退后再来")
            continue
        head = flat[:400]
        short = re.sub(r"(学院|大学|学校|外国语)", "", school)
        if f"{year}届" not in head or short and short not in head:
            print(f"   × 年份/校名自证失败：{head[:100]}")
            continue
        print(f"   ✓ {pages} 页 / {len(flat)} 字，首句 {head[:60]}")

        got.append((st, m, raw, text, flat, pages))
        if args.apply:
            stem = f"{oc.safe_name(school)}_{year}_{hashlib.md5(raw).hexdigest()[:8]}"
            pdfp = OUTDIR / f"{stem}.pdf"
            txtp = OUTDIR / f"{stem}.txt"
            pdfp.write_bytes(raw)
            txtp.write_text(text, encoding="utf-8")
            st.update({
                "status": "ok",
                "pdf_url": pdf_url,
                "attachment_url": pdf_url,
                "attachment_kind": "pdf",
                "official_url": m.get("official_url", ""),
                "pdf_path": str(pdfp),
                "txt_path": str(txtp),
                "text_chars": len(flat),
                "pages": pages,
                "source_type": "official_school",
                "retry_note": "原链接失效；2026-12-10 从校方信息公开网重新定位附件",
            })
            st.pop("error", None)

    if args.apply and got:
        STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=1),
                          encoding="utf-8")
    print(f"\n可恢复 {len(got)}/{len(manifest)}"
          + ("（已写入）" if args.apply else "（干跑）"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
