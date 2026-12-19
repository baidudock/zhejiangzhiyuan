"""G-19 就业质量报告：图片型 PDF 的 OCR 文本回退。

`image_pdf` = PDF 有页面、但**没有文本层**（每页只有 1 张扫描图）。
`pdfplumber` / `fitz` 的 `get_text()` 返回空串，旧实现只能标 `image_pdf`
放弃——这不是「学校没发布」，是「我们读不了」。

本脚本把每页渲染成 PNG，用 RapidOCR 逐页识别，拼成 `.txt` 落盘，
之后交给 `employment_report_import.py --from-files` 走**同一套**抽取逻辑。

★ 三条铁律（照抄 19 号文档坑 #72 的教训）：
1. **本脚本不产出任何指标**。它只负责把像素变成文本；
   指标抽取仍走 `extract_candidates` 的模式 + `bad_context` + 值域守卫。
   在 OCR 层顺手「修数字」就是把识别错误洗成事实。
2. **逐页留证**。每页字数写进 `ocr_pages`，空页显式记 0。
   「整篇只认出 3 个字」不能算 ok——那只是把 image_pdf 换成 ok 的假象。
3. **只归一字符宽度，不归一数值**。全角数字→半角是唯一允许的改动
   （Unicode 层面同一字符的两种写法）；不合并、不补零、不猜小数点。

用法：
    python etl/employment_pdf_ocr.py                 # 只处理 status 里 image_pdf 的
    python etl/employment_pdf_ocr.py --school 温州肯恩大学
    python etl/employment_pdf_ocr.py --max-pages 0   # 0 = 不限制
    python etl/employment_pdf_ocr.py --zoom 2.0
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTDIR = ROOT / "data" / "employment" / "reports"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
PAGEDIR = ROOT / "data" / "employment" / "ocr_pages"

# 少于这个字数就当这一页没读出内容（封面/分隔页通常只有标题，允许少；
# 但整篇都要过 MIN_TOTAL 才算 ok）
MIN_PAGE = 1
MIN_TOTAL = 200


def norm_width(s: str) -> str:
    """全角→半角（只做 Unicode 兼容归一，不动数值本身）。

    ★ 不要在这里做任何「纠正」：把 OCR 读出的 8 当成 6 补回去，
      就是凭空造数。识别错了就该错着留下来，由人工复核发现。
    """
    return unicodedata.normalize("NFKC", s)


def render_pages(pdf_path: Path, outdir: Path, stem: str,
                 zoom: float = 2.0, max_pages: int = 0) -> list[Path]:
    """把 PDF 每页渲染成 PNG。max_pages=0 表示不限。"""
    import fitz
    outdir.mkdir(parents=True, exist_ok=True)
    out: list[Path] = []
    doc = fitz.open(pdf_path)
    try:
        n = doc.page_count
        if max_pages:
            n = min(n, max_pages)
        for i in range(n):
            fp = outdir / f"{stem}_p{i:02d}.png"
            if not fp.exists():
                pix = doc[i].get_pixmap(matrix=fitz.Matrix(zoom, zoom))
                pix.save(str(fp))
            out.append(fp)
    finally:
        doc.close()
    return out


def ocr_page(ocr, img: Path) -> str:
    """单页 OCR，按行聚合后返回纯文本。

    RapidOCR 返回 [[box, text, score], ...]，box 是四点坐标。
    按 y 中心聚成行、行内按 x 排序，才能保住「标签 数值」的邻接关系——
    抽取器的 `bad_context` 靠 60 字窗口判断上下文，顺序错了就判错。
    """
    res, _ = ocr(str(img))
    if not res:
        return ""
    items = []
    for box, txt, _score in res:
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        items.append(((min(ys) + max(ys)) / 2.0, min(xs), max(ys) - min(ys),
                      str(txt)))
    if not items:
        return ""
    items.sort(key=lambda t: (t[0], t[1]))
    # 行聚类阈值按**本页字高中位数**算，不写死像素：
    #   同一份 PDF 里正文页与小字脚注页的字高能差 2 倍，
    #   写死 14px 会把小字页整页塌成一行（或把正文页每字拆成一行）。
    hs = sorted(t[2] for t in items if t[2] > 0)
    med = hs[len(hs) // 2] if hs else 20.0
    tol = max(6.0, med * 0.6)
    lines: list[list[tuple[float, float, float, str]]] = []
    for it in items:
        if lines and abs(it[0] - lines[-1][0][0]) <= tol:
            lines[-1].append(it)
            continue
        lines.append([it])
    out = []
    for ln in lines:
        ln.sort(key=lambda t: t[1])
        out.append(norm_width(" ".join(t[3] for t in ln)))
    return "\n".join(out)


def cached_page_text(stem: str, idx: int, img: Path, cache_dir: Path,
                     ocr, refresh: bool = False) -> str:
    """逐页 OCR 文本缓存：长报告中断后可从下一页继续，不整份重做。"""
    cache = cache_dir / f"{stem}_p{idx:02d}.txt"
    if cache.exists() and not refresh:
        return cache.read_text(encoding="utf-8")
    text = ocr_page(ocr, img)
    cache.write_text(text, encoding="utf-8")
    return text


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--school", default="", help="只处理指定学校（可逗号分隔）")
    ap.add_argument("--max-pages", type=int, default=0, help="0 = 全部页")
    ap.add_argument("--zoom", type=float, default=2.0)
    ap.add_argument("--refresh", action="store_true", help="已有 txt 也重做")
    args = ap.parse_args()

    if not STATUS.exists():
        print("缺少 status 文件，先跑 employment_report_import.py", file=sys.stderr)
        return 2
    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    only = {s.strip() for s in args.school.split(",") if s.strip()}

    todo = [s for s in statuses
            if s.get("status") == "image_pdf"
            and (not only or s["school"] in only)
            and s.get("pdf_path") and Path(s["pdf_path"]).exists()]
    if not todo:
        print("没有待 OCR 的 image_pdf 记录")
        return 0

    from rapidocr_onnxruntime import RapidOCR
    ocr = RapidOCR()

    done = 0
    for s in todo:
        pdf = Path(s["pdf_path"])
        stem = pdf.stem
        txt = OUTDIR / f"{stem}.txt"
        # ★ 「已有 txt」不等于「已有文本」：图片型 PDF 的旧 txt 是
        #   pdfplumber 抽出来的 21 个空行（0 个非空白字符）。
        #   只看文件存不存在会跳过它，然后永远停在 image_pdf。
        if txt.exists() and not args.refresh:
            have = len(re.sub(r"\s+", "", txt.read_text(encoding="utf-8")))
            if have >= MIN_TOTAL:
                print(f"  跳过（已有 {have} 字）: {s['school']} {s['grad_year']}")
                continue
        pages = render_pages(pdf, PAGEDIR, stem, args.zoom, args.max_pages)
        texts: list[str] = []
        per_page: list[int] = []
        for i, img in enumerate(pages):
            t = cached_page_text(stem, i, img, PAGEDIR, ocr, args.refresh)
            texts.append(t)
            per_page.append(len(re.sub(r"\s+", "", t)))
            print(f"    p{i:02d} {per_page[-1]:>5} 字", flush=True)
        body = "\n\n".join(texts).strip()
        total = len(re.sub(r"\s+", "", body))
        print(f"  {s['school']} {s['grad_year']}: {len(pages)} 页 / {total} 字",
              flush=True)
        # ★ 字数太少不写盘：那会把「读不出」伪装成「已读」
        if total < MIN_TOTAL:
            s["ocr_note"] = f"OCR 仅得 {total} 字（{len(pages)} 页），低于 {MIN_TOTAL}，未采用"
            print(f"  ⚠ {s['school']}: {s['ocr_note']}", flush=True)
            continue
        txt.write_text(body, encoding="utf-8")
        s.pop("error", None)
        s.pop("terminal_reason", None)
        s.update({"status": "ok", "txt_path": str(txt), "text_chars": total,
                  "ocr_pages": per_page, "ocr": True})
        s.pop("ocr_note", None)
        done += 1

    STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    print(f"OCR 完成 {done} 份，status 已更新：{STATUS}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
