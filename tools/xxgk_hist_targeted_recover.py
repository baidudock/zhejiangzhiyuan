"""只读定向复取：2019–2022 历史届次 dry-run 中失败的 138 条。

分三组（目标从 2026-12-18 dry-run 日志按行号对应 discovered 队列还原）：
  - ocr        7 条：PDF 已缓存但无文本层 → RapidOCR 逐页识别（页级缓存）
  - retry_net 43 条：下载失败 → 低频重试原 URL / variants，带 Referer
  - retry_cap 88 条：附件下载需验证码 → 只重试一次，**不绕验证码**；
                     若仍返回验证码页，如实保留 captcha 终态

铁律：
  1. 不写 status / candidates / DB；只写恢复出的 .txt 缓存与一份恢复清单；
  2. 只把像素/网页变成文本，**不修数字**；指标仍走同一套 extract + 两道闸门；
  3. 验证码站点不识别、不绕过、不换第三方转载顶替。

用法：
  python tools/xxgk_hist_targeted_recover.py --group ocr
  python tools/xxgk_hist_targeted_recover.py --group retry
  python tools/xxgk_hist_targeted_recover.py            # 两组全跑
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from employment_report_import import extract_candidates  # noqa: E402
from employment_discovered_extract import (  # noqa: E402
    MIN_TEXT, apply_gate, apply_strict_gate, find_attachment,
    html_text, safe_name)
from employment_pdf_ocr import PAGEDIR, cached_page_text, render_pages  # noqa: E402
from employment_pdf_retry import get, variants  # noqa: E402

STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
LOG = ROOT / "data" / "employment" / ".xxgk_hist_extract_dryrun.log"
REPORTS = ROOT / "data" / "employment" / "reports"
RECOVERED = ROOT / "data" / "employment" / "xxgk_recovered"
OUT = ROOT / "data" / "employment" / "xxgk_hist_recovered_20261218.json"
CAND_JSON = ROOT / "data" / "employment" / "xxgk_hist_2019_2022_candidates_dryrun.json"
DELAY = 0.35


def targets() -> dict[str, list[tuple[int, dict, str]]]:
    st = json.loads(STATUS.read_text(encoding="utf-8"))
    todo = [s for s in st if s.get("status") == "discovered"]
    rows: dict[int, str] = {}
    for ln in LOG.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = re.match(r"\s+\[(\d+)\]\s+(.*)$", ln)
        if m:
            rows[int(m.group(1))] = m.group(2)
    out: dict[str, list[tuple[int, dict, str]]] = {
        "ocr": [], "retry_net": [], "retry_cap": []}
    for i, body in rows.items():
        rec = todo[i - 1]
        if "image_pdf" in body or "扫描件" in body:
            out["ocr"].append((i, rec, body))
        elif "附件下载需验证码" in body or "captcha_gate" in body:
            out["retry_cap"].append((i, rec, body))
        elif "下载失败" in body:
            out["retry_net"].append((i, rec, body))
    return out


def gate_text(text: str, rec: dict, url: str) -> tuple[list[dict], int]:
    flat = re.sub(r"\s+", "", text)
    cands: list[dict] = []
    extract_candidates(text, rec, rec.get("grad_year"), url,
                       rec.get("title") or "", cands)
    k1, d1 = apply_gate(cands, flat)
    k2, d2 = apply_strict_gate(k1, flat)
    return k2, len(d1) + len(d2)


def norm_c(c: dict, rec: dict, recovery: str) -> dict:
    return {
        "school": c.get("school") or rec["school"],
        "grad_year": rec.get("grad_year"),
        "metric_code": c.get("metric_code"),
        "value": c.get("value"), "unit": c.get("unit"),
        "level_scope": c.get("level_scope"), "label": c.get("label"),
        "source_url": c.get("source_url"), "source_title": c.get("source_title"),
        "snippet": (c.get("snippet") or "")[:120],
        "recovery": recovery,
    }


def is_captcha(raw: bytes, text: str) -> bool:
    low = raw[:6000].decode("utf-8", "ignore").lower()
    return ("请输入验证码" in text or "createimage.jsp" in low or
            ("验证码" in text and "附件下载" in text))


def fetch_text(url: str, page_url: str = "") -> tuple[str | None, str]:
    """返回 (文本, 终态)。终态：ok / captcha / short / error:<类型>"""
    raw, final = get(url, referer=page_url or url)
    if raw[:4] == b"%PDF":
        import fitz
        doc = fitz.open(stream=raw, filetype="pdf")
        text = "\n".join(p.get_text() for p in doc)
        doc.close()
        return (text, "ok") if len(re.sub(r"\s+", "", text)) >= MIN_TEXT else (None, "short")
    text = html_text(raw)
    if is_captcha(raw, text):
        return None, "captcha"
    att = find_attachment(raw, final)
    if att and len(re.sub(r"\s+", "", text)) < 1500:
        time.sleep(DELAY)
        raw2, _ = get(att, referer=final)
        if raw2[:4] == b"%PDF":
            import fitz
            doc = fitz.open(stream=raw2, filetype="pdf")
            t2 = "\n".join(p.get_text() for p in doc)
            doc.close()
            return (t2, "ok") if len(re.sub(r"\s+", "", t2)) >= MIN_TEXT else (None, "short")
        t2 = html_text(raw2)
        if is_captcha(raw2, t2):
            return None, "captcha"
        if len(re.sub(r"\s+", "", t2)) > len(re.sub(r"\s+", "", text)):
            text = t2
    return (text, "ok") if len(re.sub(r"\s+", "", text)) >= MIN_TEXT else (None, "short")


def do_ocr(items: list[tuple[int, dict, str]], stats: dict, kept_all: list[dict]) -> None:
    from rapidocr_onnxruntime import RapidOCR
    ocr = RapidOCR()
    RECOVERED.mkdir(parents=True, exist_ok=True)
    for idx, rec, _ in items:
        tag = safe_name(f"{rec['school']}_{rec.get('grad_year')}")
        pdf = REPORTS / f"{tag}.pdf"
        if not pdf.exists():
            stats["ocr"]["no_cached_pdf"] += 1
            print(f"[ocr] {rec['school']} {rec['grad_year']} 无缓存 PDF", flush=True)
            continue
        tag = safe_name(f"{rec['school']}_{rec.get('grad_year')}")
        tp = RECOVERED / f"{tag}.txt"
        marker = RECOVERED / f"{tag}.failed"
        if tp.exists() and len(re.sub(r"\s+", "", tp.read_text(encoding="utf-8"))) >= MIN_TEXT:
            body = tp.read_text(encoding="utf-8")
            stats["ocr"]["cached"] += 1
        elif marker.exists():
            stats["ocr"]["cached_failed"] += 1
            print(f"[ocr] {rec['school']} {rec['grad_year']} 已记录 OCR 失败，跳过", flush=True)
            continue
        else:
            pages = render_pages(pdf, PAGEDIR, tag, 2.0, 0)
            texts = [cached_page_text(tag, i, p, PAGEDIR, ocr) for i, p in enumerate(pages)]
            body = "\n\n".join(texts).strip()
            total = len(re.sub(r"\s+", "", body))
            stats["ocr"]["attempted"] += 1
            if total < MIN_TEXT:
                marker.write_text(f"OCR 仅得 {total} 字（{len(pages)} 页），未采用", encoding="utf-8")
                stats["ocr"]["too_short"] += 1
                print(f"[ocr] {rec['school']} {rec['grad_year']} 仅 {total} 字", flush=True)
                continue
            tp.write_text(body, encoding="utf-8")
        url = rec.get("pdf_url") or rec.get("official_url") or ""
        kept, dropped = gate_text(body, rec, url)
        stats["ocr"]["recovered"] += 1
        stats["ocr"]["kept"] += len(kept)
        stats["ocr"]["dropped"] += dropped
        kept_all.extend(norm_c(c, rec, "ocr") for c in kept)
        print(f"[ocr] {rec['school']} {rec['grad_year']} 复用/识别文本 "
              f"→ 过闸 {len(kept)}（拒 {dropped}）", flush=True)


def do_retry(items: list[tuple[int, dict, str]], group: str,
             stats: dict, kept_all: list[dict]) -> None:
    RECOVERED.mkdir(parents=True, exist_ok=True)
    for idx, rec, _ in items:
        url = rec.get("pdf_url") or rec.get("official_url") or ""
        if not url:
            stats[group]["no_url"] += 1
            continue
        tag = safe_name(f"{rec['school']}_{rec.get('grad_year')}")
        tp = RECOVERED / f"{tag}.txt"
        text = None
        state = ""
        if tp.exists() and len(re.sub(r"\s+", "", tp.read_text(encoding="utf-8"))) >= MIN_TEXT:
            text = tp.read_text(encoding="utf-8")
            stats[group]["cached"] += 1
        else:
            stats[group]["attempted"] += 1
            try:
                text, state = fetch_text(url, url)
            except Exception as e:  # noqa: BLE001
                state = f"error:{type(e).__name__}"
                if group == "retry_net":
                    for v in variants(url)[1:]:
                        time.sleep(DELAY)
                        try:
                            text, state = fetch_text(v, url)
                            if text:
                                break
                        except Exception as e2:  # noqa: BLE001
                            state = f"error:{type(e2).__name__}"
            time.sleep(DELAY)
            if not text:
                stats[group][state] = stats[group].get(state, 0) + 1
                print(f"[{group}] {rec['school']} {rec['grad_year']} {state}", flush=True)
                continue
            tp.write_text(text, encoding="utf-8")
        kept, dropped = gate_text(text, rec, url)
        stats[group]["recovered"] += 1
        stats[group]["kept"] += len(kept)
        stats[group]["dropped"] += dropped
        kept_all.extend(norm_c(c, rec, group) for c in kept)
        print(f"[{group}] {rec['school']} {rec['grad_year']} "
              f"{len(re.sub(r'\\s+', '', text))}字 → 过闸 {len(kept)}（拒 {dropped}）",
              flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--group", choices=("ocr", "retry", "all"), default="all")
    args = ap.parse_args()
    tg = targets()
    print("目标: ocr", len(tg["ocr"]), "retry_net", len(tg["retry_net"]),
          "retry_cap", len(tg["retry_cap"]), flush=True)
    stats = {
        "ocr": collections.Counter(), "retry_net": collections.Counter(),
        "retry_cap": collections.Counter()}
    kept_all: list[dict] = []
    if args.group in ("ocr", "all"):
        do_ocr(tg["ocr"], stats, kept_all)
    if args.group in ("retry", "all"):
        do_retry(tg["retry_net"], "retry_net", stats, kept_all)
        do_retry(tg["retry_cap"], "retry_cap", stats, kept_all)

    out = {
        "generated_at": "2026-12-19",
        "scope": "dry-run 失败三组定向复取（只写文本缓存与清单，不写 status/DB）",
        "db_written": False, "status_written": False,
        "ocr_note": "OCR 只把像素变文本，不修数字；页级缓存可复用",
        "captcha_note": "验证码站点只重试一次，不识别、不绕过；仍拦截则保留终态",
        "stats": {k: dict(v) for k, v in stats.items()},
        "recovered_candidates": kept_all,
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    # 把恢复出的候选补进原清单（保留原 candidates 与统计不动，只加一段）
    if CAND_JSON.exists():
        d = json.loads(CAND_JSON.read_text(encoding="utf-8"))
        d["recovered_candidates"] = kept_all
        d["recovered_at"] = "2026-12-19"
        d["combined_kept"] = len(d.get("candidates", [])) + len(kept_all)
        CAND_JSON.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
    print("== 汇总 ==")
    for k, v in stats.items():
        print(k, dict(v))
    print("恢复候选", len(kept_all), "→", OUT.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
