"""上海电力大学就业质量报告：补齐 2014–2022 届缺失年份（只抓取，不写库）。

栏目页 https://xxgk.shiep.edu.cn/453/list.htm 列出 11 条（2014–2024 届），
本地只缓存了 2023/2024 两届。本脚本：
1) 解析栏目页 → 每条报告的详情页 URL、标题、发布日期；
2) 抓详情页 → 附件 PDF 链接（_upload/article/files/...pdf）；
3) 下载 PDF 到 data/employment/reports/，用 PyMuPDF 抽文本层写 .txt；
4) 只产出清单 JSON，不改 status/candidates/DB。
"""
import hashlib
import json
import re
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "data" / "employment" / "reports"
LEDGER = ROOT / "data" / "employment" / "shiep_all_years_fetch_20261217.json"
COLUMN = "https://xxgk.shiep.edu.cn/453/list.htm"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}


def get(url: str) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(req, timeout=120).read()


def decode(b: bytes) -> str:
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            return b.decode(enc)
        except UnicodeDecodeError:
            continue
    return b.decode("utf-8", "ignore")


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    col_html = decode(get(COLUMN))
    # 栏目页条目：详情页链接 + 标题 + 日期
    entries: list[dict] = []
    # 栏目页条目用单引号属性：<a href='/02/0e/c453a262670/page.htm' ...>标题</a>
    for m in re.finditer(
        r"href=['\"](/[0-9a-z]{2}/[0-9a-z]{2}/c[0-9a-z]+/page\.htm)['\"][^>]*>\s*"
        r"([^<]{4,90}?)\s*</a>", col_html
    ):
        href, title = m.group(1), re.sub(r"\s+", " ", m.group(2)).strip()
        tail = col_html[m.end(): m.end() + 300]
        dm = re.search(r"(20\d\d-\d\d-\d\d)", tail)
        entries.append({
            "url": "https://xxgk.shiep.edu.cn" + href,
            "title": title,
            "publish_date": dm.group(1) if dm else None,
        })
    # 去重保序
    seen: set[str] = set()
    uniq = []
    for e in entries:
        if e["url"] in seen:
            continue
        seen.add(e["url"])
        uniq.append(e)
    print(f"栏目页解析到 {len(uniq)} 条报告")
    for e in uniq:
        print(f"  {e['publish_date']} {e['title'][:60]}")

    results: list[dict] = []
    for e in uniq:
        rec: dict = dict(e)
        try:
            page_html = decode(get(e["url"]))
        except Exception as exc:  # noqa: BLE001
            rec.update(status="fetch_error", detail=str(exc)[:200])
            results.append(rec)
            print(f"  [fetch_error] {e['title'][:40]}: {exc}")
            continue
        atts = sorted(set(re.findall(r'(/_upload/article/files/[^"\'\s>]+?\.(?:pdf|doc|docx))', page_html)))
        rec["attachments"] = ["https://xxgk.shiep.edu.cn" + a for a in atts]
        # 校名随年份可能变化（上海电力学院→上海电力大学）
        rec["school"] = "上海电力大学" if "上海电力大学" in e["title"] else (
            "上海电力学院" if "上海电力学院" in e["title"] else "")
        ym = re.search(r"(20\d\d)届", e["title"])
        rec["grad_year"] = int(ym.group(1)) if ym else None
        if not atts:
            rec.update(status="no_attachment", detail="页面无 PDF/DOC 附件链接")
            results.append(rec)
            print(f"  [no_attachment] {e['title'][:40]}")
            continue
        pdf_url = rec["attachments"][0]
        rec["attachment_url"] = pdf_url
        try:
            blob = get(pdf_url)
        except Exception as exc:  # noqa: BLE001
            rec.update(status="pdf_error", detail=str(exc)[:200])
            results.append(rec)
            print(f"  [pdf_error] {e['title'][:40]}: {exc}")
            continue
        suffix = Path(pdf_url.split("?")[0]).suffix or ".pdf"
        stem = f"{rec['school'] or '上海电力大学'}_{rec['grad_year']}"
        pdf_path = OUT_DIR / f"{stem}{suffix}"
        txt_path = OUT_DIR / f"{stem}.txt"
        pdf_path.write_bytes(blob)
        rec["pdf_path"] = str(pdf_path)
        rec["pdf_bytes"] = len(blob)
        rec["pdf_sha256"] = sha(blob)
        # 抽文本层
        text = ""
        try:
            import fitz  # PyMuPDF

            doc = fitz.open(pdf_path)
            rec["pdf_pages"] = doc.page_count
            parts = []
            for pg in doc:
                parts.append(pg.get_text())
            text = "\n".join(parts)
            doc.close()
        except Exception as exc:  # noqa: BLE001
            rec["text_extract_error"] = str(exc)[:200]
        rec["text_chars"] = len(re.sub(r"\s+", "", text))
        if text.strip():
            txt_path.write_text(text, encoding="utf-8")
            rec["txt_path"] = str(txt_path)
            rec["status"] = "fetched"
        else:
            rec["status"] = "image_pdf"
        results.append(rec)
        print(f"  [{rec['status']}] {stem} pages={rec.get('pdf_pages')} "
              f"chars={rec['text_chars']} sha={rec['pdf_sha256'][:12]}")

    LEDGER.write_text(json.dumps({
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "column_url": COLUMN,
        "count": len(results),
        "results": results,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n清单写入 {LEDGER}")


if __name__ == "__main__":
    main()
