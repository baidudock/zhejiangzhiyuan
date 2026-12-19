"""上海电力大学 2024 就业报告：全文 OCR，找有没有「报告说明/编制说明」里的口径声明。

2023 届报告文本层有明确的「报告说明」：
  「上海电力大学毕业生就业信息统计数据 数据统计截止日期为2023-09-01」
  「本报告后续涉及2023届的数据统计截止日期均为2023年12月8日」
2024 届 PDF 只有 19 页、图表是图片、文本层无「报告说明」——若该说明是图片，
文本层就看不到。本脚本对 19 页全量 OCR 并检索口径关键词，确认 2024 届是否
存在报告级口径声明（以及它是几月几日）。只读，不写库。
"""
import json
import re
from pathlib import Path

import fitz
from rapidocr_onnxruntime import RapidOCR

ROOT = Path(__file__).resolve().parents[1]
PDF = ROOT / "data" / "employment" / "reports" / "上海电力大学_2024.pdf"
OUT_DIR = ROOT / "data" / "employment" / "ocr_pages_shiep2024"

KEYS = re.compile(
    r"报告说明|编制说明|数据统计截止|统计截止|数据期|报告期|截至|截止到|"
    r"12月31|12月\d{1,2}日|08月31|8月31|9月1日|9月30|6月30|年终|年底|"
    r"说明|口径|来源"
)


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ocr = RapidOCR()
    doc = fitz.open(PDF)
    hits = []
    pages_text = []
    for i, page in enumerate(doc):
        pix = page.get_pixmap(matrix=fitz.Matrix(2.2, 2.2))
        img = pix.tobytes("png")
        result, _ = ocr(img)
        lines = []
        if result:
            for box, txt, score in result:
                # rapidocr 新版把 score 放在 result[2] 且可能是字符串
                try:
                    sc = float(score)
                except (TypeError, ValueError):
                    sc = 1.0
                if sc >= 0.5 and txt.strip():
                    lines.append((round(min(p[1] for p in box)), round(min(p[0] for p in box)), txt.strip()))
        lines.sort()
        text = "\n".join(t for _, _, t in lines)
        (OUT_DIR / f"p{i:02d}.txt").write_text(text, encoding="utf-8")
        pages_text.append({"page": i, "chars": len(text), "lines": len(lines)})
        for ln, (y, x, t) in enumerate(lines):
            if KEYS.search(t):
                hits.append({"page": i, "line": ln, "y": y, "x": x, "text": t})
    doc.close()

    print(f"OCR 完成：{len(pages_text)} 页，写入 {OUT_DIR}")
    for p in pages_text:
        print(f"  p{p['page']:02d} lines={p['lines']:>3} chars={p['chars']:>5}")
    print()
    print("=" * 78)
    print("口径关键词命中")
    print("=" * 78)
    for h in hits:
        print(f"  p{h['page']:02d} y={h['y']:>5} x={h['x']:>5}  {h['text'][:110]}")

    out = ROOT / "data" / "employment" / "shiep2024_ocr_20261217.json"
    out.write_text(json.dumps({
        "pdf": str(PDF),
        "pages": pages_text,
        "keyword_hits": hits,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n清单写入 {out}")


if __name__ == "__main__":
    main()
