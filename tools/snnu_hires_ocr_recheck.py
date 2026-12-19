#!/usr/bin/env python3
"""陕师大 2018/2021 扫描报告：zoom 3.0 定向 OCR + 同闸门只读重判。

背景（2026-12-17 选项 1）：zoom 2.0 的整篇 OCR 已把两份扫描件读完，
但没有过闸指标。这里**只重做含全校落实率/就业率与表格的关键页**，
验证是否是识别精度丢失了「截至 12 月 31 日」之类的年终口径；
结果只产出独立台账与 hybrid TXT，**不改 status / candidates / 指标库**。

铁律：
  1. 不把 OCR 识别结果当事实直接入库；仍走 `extract_candidates`
     → `apply_gate` → `apply_strict_gate` 同一套闸门。
  2. 不做任何数值纠正；只做全角→半角的 Unicode 兼容归一（在 ocr_page 内）。
  3. 高分辨率页写独立目录，2.0 的逐页缓存与正式报告 TXT 均不覆盖。

用法（必须用带 fitz / rapidocr 的 Python314）：
    /c/Python314/python.exe tools/snnu_hires_ocr_recheck.py
"""
from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

from employment_pdf_ocr import ocr_page  # noqa: E402  (同仓库同源 OCR 行聚类)
from employment_report_import import extract_candidates  # noqa: E402
from employment_discovered_extract import apply_gate, apply_strict_gate  # noqa: E402

REPORT_DIR = ROOT / "data" / "employment" / "reports"
OCR_DIR = ROOT / "data" / "employment" / "ocr_pages"
HI_DIR = ROOT / "data" / "employment" / "ocr_pages_hi"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
LEDGER = ROOT / "data" / "employment" / "snnu_hires_ocr_recheck_20261217.json"
ZOOM = 3.0

# 只挑「全校落实率/就业率 + 口径截止日 + 表格」相关页。
# 前言（口径声明）、总体表、趋势图、99.90 分类图均在其中。
KEY_PAGES: dict[int, list[int]] = {
    2018: [0, 1, 2, 13, 14, 15, 16, 17, 18, 19, 24, 56, 57],
    2021: [0, 1, 13, 14, 15, 17, 19, 21, 47, 50, 53, 55],
}
YEAR_END_RE = re.compile(r"(12月31日|12月底|年终|全年|截至\s*20\d{2}[-年.]?12)")


def page_text(stem: str, idx: int) -> str:
    p = OCR_DIR / f"{stem}_p{idx:02d}.txt"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def main() -> int:
    import fitz
    from rapidocr_onnxruntime import RapidOCR

    ocr = RapidOCR()
    HI_DIR.mkdir(parents=True, exist_ok=True)
    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    ledger: dict = {
        "generated_at": (datetime.now(timezone(timedelta(hours=8)))
                         .isoformat(timespec="seconds")),
        "task": "陕师大扫描件 zoom 3.0 关键页 OCR 复取（用户选 1，只读复核）",
        "zoom": ZOOM,
        "db_writes": 0,
        "reports": [],
    }

    for year, pages in KEY_PAGES.items():
        rec = next(s for s in statuses
                   if s.get("school") == "陕西师范大学"
                   and s.get("grad_year") == year and s.get("pdf_path"))
        pdf = Path(rec["pdf_path"])
        stem = pdf.stem
        hi_pages: list[str] = []
        hi_texts: dict[int, str] = {}
        with fitz.open(pdf) as doc:
            for idx in pages:
                if idx >= doc.page_count:
                    continue
                png = HI_DIR / f"{stem}_p{idx:02d}.png"
                if not png.exists():
                    pix = doc[idx].get_pixmap(matrix=fitz.Matrix(ZOOM, ZOOM))
                    pix.save(str(png))
                text = ocr_page(ocr, png)
                (HI_DIR / f"{stem}_p{idx:02d}.txt").write_text(text, encoding="utf-8")
                hi_texts[idx] = text
                hi_pages.append(f"p{idx:02d}")

        # 用高分辨率页替换原 2.0 逐页缓存，拼成 hybrid 全文；
        # 原有 txt 是 `"\n\n".join(pages).strip()`，逐页文本内部无空行，切分可逆。
        original = (REPORT_DIR / f"{stem}.txt").read_text(encoding="utf-8")
        parts = original.strip().split("\n\n")
        n_orig = len(rec.get("ocr_pages") or [])
        if len(parts) != n_orig:
            print(f"  ⚠ {stem}: 原逐页缓存 {n_orig} 页，txt 切分 {len(parts)} 段，跳过拼装")
            merged = original
        else:
            for idx, text in hi_texts.items():
                parts[idx] = text
            merged = "\n\n".join(parts).strip()
        hybrid = REPORT_DIR / f"{stem}_zoom3_key.txt"
        hybrid.write_text(merged, encoding="utf-8")

        candidates: list[dict] = []
        src_url = rec.get("pdf_url") or rec.get("attachment_url") or rec.get("official_url")
        extract_candidates(merged, rec, year, src_url, rec.get("title") or "", candidates)
        flat = re.sub(r"\s+", "", merged)
        kept1, dropped1 = apply_gate(candidates, flat)
        kept, dropped2 = apply_strict_gate(kept1, flat)
        dropped = dropped1 + dropped2

        hi_years = sorted({int(y) for y in re.findall(r"20\d{2}", merged)})
        # 只看关键页里的口径句，避免其它年份趋势图干扰判断
        key_flat = re.sub(r"\s+", "", "".join(hi_texts.values()))
        cutoff_lines = [s.strip() for s in key_flat.split("。")
                        if "截至" in s or "截止" in s or "统计时间" in s]
        led: dict = {
            "year": year,
            "pdf": str(pdf),
            "zoom3_pages": hi_pages,
            "zoom3_chars": len(re.sub(r"\s+", "", "".join(hi_texts.values()))),
            "hybrid_txt": str(hybrid),
            "hybrid_chars": len(flat),
            "raw_candidates": len(candidates),
            "gate_kept": len(kept),
            "gate_dropped": len(dropped),
            "kept": [{k: c.get(k) for k in ("metric_code", "value", "level_scope", "snippet")}
                     for c in kept],
            "dropped": [{"metric_code": d.get("metric_code"), "value": d.get("value"),
                         "why": d.get("gate"), "snippet": (d.get("snippet") or "")[:100]}
                        for d in dropped],
            "cutoff_lines": cutoff_lines[:12],
            "year_end_marker_on_key_pages": bool(YEAR_END_RE.search(key_flat)),
            "mentions_years_in_report": hi_years[:4] + hi_years[-4:],
        }
        ledger["reports"].append(led)
        print(f"{year}: {len(hi_pages)} 页 zoom{ZOOM} / {led['zoom3_chars']} 字；"
              f"候选 {len(candidates)} → 过闸 {len(kept)} / 拒 {len(dropped)}；"
              f"年终标记 {led['year_end_marker_on_key_pages']}")
        for s in cutoff_lines[:6]:
            print("   口径:", s[:110])
        for d in dropped:
            print(f"   拒 {d.get('metric_code')} {d.get('value')}: {d.get('gate')}")

    LEDGER.write_text(json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    print("台账:", LEDGER)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
