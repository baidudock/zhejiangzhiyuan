"""G-19 就业报告：从**学校官方页**补齐 `no_pdf_link` 条目。

华禹索引里的「一图了解」文章多数是空壳（只有标题和来源），
二跳也拿不到 PDF；必须从学校官网重新定位原文。

输入：data/employment/official_urls.json
      [{"school": "...", "grad_year": 2024, "url": "https://xxx.edu.cn/..."}, ...]
      —— 这些 URL 由人工/检索确认，**只接受学校官方域名**。

流程：
  ① 抓官方页，收集 `<a href>` / `<img src>` 里的 PDF 与大幅图片；
  ② 过滤装饰图：logo/横幅/二维码都排除（尺寸 + OCR 字数双重判据）；
  ③ PDF 用 fitz 抽文本；图片用 RapidOCR 逐张识别；
  ④ 文本 ≥200 字才标 ok，写 TXT 并调用**既有** `extract_candidates`；
  ⑤ 回写 status，保留 official_url / attachment_url 供追溯。

★ 三条铁律：
  - **不猜 URL**：manifest 里的链接必须来自检索结果或校方站内导航；
  - **不拿第三方转载顶替**：非 edu.cn 的页面/附件一律拒收；
  - **不造数**：本脚本不写任何指标，只产文本 + 候选。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import re
import ssl
import sys
import time
import urllib.request
import zlib
from pathlib import Path
from urllib.parse import (quote, unquote, urljoin, urlparse, urlsplit,
                          urlunsplit)

ROOT = Path(__file__).resolve().parents[1]
OUTDIR = ROOT / "data" / "employment" / "reports"
PAGEDIR = ROOT / "data" / "employment" / "ocr_pages"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
CANDIDATES = ROOT / "data" / "employment" / "employment_report_candidates.json"
MANIFEST = ROOT / "data" / "employment" / "official_urls.json"
MAX_BYTES = 60 * 1024 * 1024
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
CTX = ssl._create_unverified_context()
MIN_TEXT = 200
# 装饰图阈值：小于这个尺寸的基本是 logo / 头像 / 分隔线
MIN_IMG_W = 600
MIN_IMG_H = 600


def safe_name(s: str) -> str:
    return re.sub(r"[\\/:*?\"<>|（）()\s]+", "_", s).strip("_")


def official(url: str) -> bool:
    """接受 edu.cn 官方域；jysd.com 需单独验证（见 verify_jysd）；
    高校自建的非 edu.cn 域需 verify_via 自证（见 verify_school_alt）。"""
    host = (urlparse(url).hostname or "").lower()
    return host.endswith("edu.cn")


# 高校自建但**不挂 edu.cn** 的域名（民办/职业院校常见）。
# 台账条目 AUTH-SCHOOL-ALT-001 已确立这一类，此处只放行「已知校方自有域」，
# 不做后缀通配 —— `.cn` 是公共后缀，通配等于放行全中国。
SCHOOL_ALT_HOSTS = {
    "wzvtc.cn",       # 温州职业技术大学（原温州职业技术学院）；www/jy 均此域
    "zjyxxy.com.cn",  # 浙江宇翔职业技术学院
    "guangshaxy.com",  # 浙江广厦建设职业技术大学
}


def is_school_alt(host: str) -> bool:
    h = (host or "").lower()
    return any(h == d or h.endswith("." + d) for d in SCHOOL_ALT_HOSTS)


def verify_school_alt(entry: dict) -> str | None:
    """核验「非 edu.cn 的校方自有域」。

    与 verify_jysd 同一套纪律：必须有 `verify_via`（该校 edu.cn 官网页面，
    或校方主站自证页）真实出现该主机名。光看域名像不像不算。
    """
    url = entry.get("url", "")
    host = (urlparse(url).hostname or "").lower()
    if not is_school_alt(host):
        return None
    via = entry.get("verify_via", "")
    if not via:
        print("   × 非 edu.cn 域缺 verify_via，拒绝接入", flush=True)
        return None
    try:
        html = decode(get(via, timeout=45), via)
    except Exception as e:
        print(f"   × 校方域核验失败 {type(e).__name__}", flush=True)
        return None
    if host not in html:
        print(f"   × {via} 未指向 {host}，拒绝接入", flush=True)
        return None
    print(f"   ✓ {via} 已指向 {host}（校方自有域）", flush=True)
    return host


def verify_jysd(entry: dict) -> str | None:
    """验证 `*.jysd.com` 就业平台是否由学校**官网**指向。

    用户裁定：允许 jysd.com，但必须由校方官网可验证。
    做法是在 manifest 指定的 `verify_via`（学校 edu.cn 官网页面）里
    找这个 jysd 主机名——光看域名像不像没用，必须有实际链接。

    返回允许放行的主机名，验证失败返回 None。
    """
    url = entry.get("url", "")
    host = (urlparse(url).hostname or "").lower()
    if not host.endswith(".jysd.com"):
        return None
    via = entry.get("verify_via", "")
    if not official(via):
        return None
    try:
        html = decode(get(via, timeout=45), via)
    except Exception as e:
        print(f"   × 官网核验失败 {type(e).__name__}", flush=True)
        return None
    if host not in html:
        print(f"   × 官网未指向 {host}，拒绝接入", flush=True)
        return None
    print(f"   ✓ 官网 {via} 已指向 {host}", flush=True)
    return host


def fetchable(url: str) -> str:
    """把非 ASCII 路径/查询按 URL 规则转义。

    实测湖州学院 PDF 路径含中文和全角括号，`urllib` 直接请求会抛
    UnicodeEncodeError；这不是附件失效，不能记成「官方页无附件」。
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not any(
            ord(c) > 127 for c in url):
        return url
    safe = "/%:@&=+$,;~!*'()"
    return urlunsplit((parts.scheme, parts.netloc,
                       quote(parts.path, safe=safe),
                       quote(parts.query, safe=safe + "?"),
                       quote(parts.fragment, safe=safe + "?")))


def get(url: str, timeout: int = 60) -> bytes:
    # ★ 必须重试：实测同一个校方 PDF 连续两次 URLError、第三次即成功。
    #   只试一次会把瞬时抖动记成「官方页无附件」。
    last = None
    for i in range(3):
        try:
            req = urllib.request.Request(fetchable(url), headers={
                "User-Agent": UA, "Accept": "*/*",
                "Accept-Language": "zh-CN,zh;q=0.9"})
            with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
                return r.read(MAX_BYTES + 1)
        except Exception as e:
            last = e
            if i < 2:
                time.sleep(1.0 * (i + 1))
    raise last  # type: ignore[misc]


def decode(raw: bytes, url: str) -> str:
    for enc in ("utf-8", "gbk", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "ignore")


def expand_embedded(html: str) -> str:
    """展开 jysd 平台**压缩内嵌**的正文。

    页面只有 `<section id="content5178" style="background:loading.gif">`，
    真正文写在脚本里：`Base64.decode(unzip("eJy9..."))`。
    静态抓 HTML 只能看到加载动画，必须把这段解出来才有附件链接。
    解压后可能还有一层 base64（实测湖州学院/宁职大都是两层）。

    ★ 这是「抓到页 ≠ 抓到正文」的又一种形态（坑 #71）。
    """
    extra: list[str] = []
    for m in re.finditer(r'unzip\(\s*"([A-Za-z0-9+/=]{40,})"\s*\)', html):
        try:
            s = zlib.decompress(base64.b64decode(m.group(1))).decode(
                "utf-8", "ignore")
        except Exception:
            continue
        for _ in range(4):
            chunks = re.findall(r"[A-Za-z0-9+/]{60,}={0,2}", s)
            if not chunks:
                break
            decoded = []
            for c in chunks:
                try:
                    decoded.append(base64.b64decode(c).decode("utf-8", "ignore"))
                except Exception:
                    continue
            s2 = " ".join(decoded)
            if len(s2) < 50 or s2 == s:
                break
            s = s2
            if ".pdf" in s or "<img" in s or "<p>" in s:
                break
        if s.strip():
            extra.append(s)
    return html + "\n" + "\n".join(extra)


def attachments(html: str, page_url: str,
                extra_host: str = "") -> tuple[list[str], list[str]]:
    """返回 (pdf_urls, image_urls)，只保留官方域 + 已核验的 jysd 主机。"""
    pdfs, imgs = [], []
    for m in re.finditer(r"""(?:href|src|data-src|data-original)\s*=\s*
                            (?:['"]([^'"]+)['"]|([^'">\s]+))""",
                         html, re.I | re.X):
        href = m.group(1) or m.group(2) or ""
        if not href or href.startswith("data:"):
            continue
        u = urljoin(page_url, href)
        uhost = (urlparse(u).hostname or "").lower()
        if not official(u) and not (extra_host and uhost == extra_host):
            continue
        # pdf.js 内嵌页本身是 viewer.html，真附件写在 `?file=...pdf`。
        # 只扫扩展名会把整份报告漏掉（坑 #71 的附件版）。
        q = re.search(r"(?:^|&)file=([^&]+)", urlparse(u).query, re.I)
        if q:
            target = unquote(q.group(1))
            if ".pdf" in target.lower():
                u = urljoin(u, target)
                uhost = (urlparse(u).hostname or "").lower()
                if not official(u) and not (
                        extra_host and uhost == extra_host):
                    continue
        low = u.lower().split("?")[0]
        # ★ 下载接口常没有 .pdf 后缀：
        #   浙江特殊教育职业学院的附件是
        #   `/system/_content/download.jsp?urltype=...&wbfileid=...`
        #   扩展名只写在**锚文本**「2024年…就业质量报告.pdf」里。
        #   只看 href 会漏掉整份报告。
        tail = html[m.end():m.end() + 200]
        label_pdf = bool(re.search(r"[^<>]{0,80}\.pdf", tail, re.I))
        if low.endswith(".pdf") or label_pdf:
            pdfs.append(u)
        elif low.endswith((".jpg", ".jpeg", ".png", ".webp")):
            imgs.append(u)
    return list(dict.fromkeys(pdfs)), list(dict.fromkeys(imgs))


def page_text(html: str) -> str:
    """官方文章页本身即报告正文时的纯文本回退。

    只去 script/style 和标签，**不改任何数字**。硬要求：
    必须有 ≥200 字且含「就业」+「落实率/就业率/深造率」才采用，
    导航/页脚堆出来的字数不算报告。
    """
    import html as html_lib
    x = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html,
               flags=re.I | re.S)
    x = re.sub(r"<[^>]+>", " ", x)
    return re.sub(r"\s+", " ", html_lib.unescape(x)).strip()


def pdf_text(raw: bytes) -> tuple[str, int]:
    import fitz
    doc = fitz.open(stream=raw, filetype="pdf")
    try:
        return "\n".join(p.get_text() or "" for p in doc), doc.page_count
    finally:
        doc.close()


def ocr_pdf_text(raw: bytes, ocr, stem: str) -> tuple[str, int, list[int]]:
    """官方附件是**图片型 PDF** 时的逐页 OCR 回退。

    复用 `employment_pdf_ocr.py` 的实现：NFKC 只归字符宽度、按中位字高
    聚行、每页字数留证。这里**不修数字**，否则就是把 OCR 错误洗成事实。
    """
    import employment_pdf_ocr as EPOCR

    tmp = PAGEDIR / f"_{stem}.pdf"
    tmp.write_bytes(raw)
    try:
        pages = EPOCR.render_pages(tmp, PAGEDIR, stem, zoom=2.0)
        texts: list[str] = []
        counts: list[int] = []
        for img in pages:
            t = EPOCR.ocr_page(ocr, img)
            texts.append(t)
            counts.append(len(re.sub(r"\s+", "", t)))
        return "\n\n".join(texts).strip(), len(pages), counts
    finally:
        tmp.unlink(missing_ok=True)


def img_text(ocr, raw: bytes) -> tuple[str, tuple[int, int]]:
    from PIL import Image
    im = Image.open(io.BytesIO(raw)).convert("RGB")
    size = im.size
    if size[0] < MIN_IMG_W or size[1] < MIN_IMG_H:
        return "", size
    # QR/装饰图几乎识别不出连续汉字；正文长图能出几百字
    res, _ = ocr(str(_tmp_png(raw)))
    if not res:
        return "", size
    lines: list[tuple[float, float, str]] = []
    for box, txt, _score in res:
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        lines.append(((min(ys) + max(ys)) / 2.0, min(xs), str(txt)))
    lines.sort(key=lambda t: (t[0], t[1]))
    hs = sorted((max(ys) - min(ys)) for ys in
                [[p[1] for p in box] for box, _t, _s in res])
    med = hs[len(hs) // 2] if hs else 20.0
    tol = max(6.0, med * 0.6)
    rows: list[list[tuple[float, float, str]]] = []
    for it in lines:
        if rows and abs(it[0] - rows[-1][0][0]) <= tol:
            rows[-1].append(it)
        else:
            rows.append([it])
    out = []
    for ln in rows:
        ln.sort(key=lambda t: t[1])
        out.append(" ".join(t[2] for t in ln))
    return "\n".join(out), size


def _tmp_png(raw: bytes) -> Path:
    PAGEDIR.mkdir(parents=True, exist_ok=True)
    p = PAGEDIR / f"_probe_{hashlib.md5(raw).hexdigest()[:8]}.png"
    if not p.exists():
        p.write_bytes(raw)
    return p


def is_qr(text: str) -> bool:
    """二维码即使被 OCR 误读出字符，字数也极少。"""
    return len(re.sub(r"\s+", "", text)) < MIN_TEXT


def pick_status(m: dict, statuses: list[dict]) -> dict | None:
    """定位 manifest 对应的**那一条**索引。

    ★ 同校同年可能有多条索引（校级报告 + 院级报告 + 一图了解）。
      旧实现按 `(school, grad_year)` 建字典，后者静默覆盖前者，
      结果把校级 PDF 挂到了「会计学院报告」的行上——数据看似补齐，
      溯源却是错的。必须优先按 `index_url` 精确匹配；没给则要求
      该键唯一，二义时宁可跳过。
    """
    iu = m.get("index_url")
    if iu:
        for s in statuses:
            if s.get("index_url") == iu:
                return s
        return None
    matches = [s for s in statuses
               if s["school"] == m["school"]
               and s.get("grad_year") == m.get("grad_year")]
    if len(matches) != 1:
        print(f"   × 同校同年 {len(matches)} 条索引，manifest 必须给 index_url",
              file=sys.stderr)
        return None
    return matches[0]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--school", default="", help="只跑指定学校（逗号分隔）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--replace-huaue", action="store_true",
                    help="显式授权：重采当前由 huaue 托管的 ok 报告（保留原溯源痕迹）")
    args = ap.parse_args()
    if not MANIFEST.exists():
        print("缺少 official_urls.json", file=sys.stderr)
        return 2
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    only = {s.strip() for s in args.school.split(",") if s.strip()}
    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    pending = [m for m in manifest
               if (not only or m["school"] in only)
               and (official(m.get("url", ""))
                    or (urlparse(m.get("url", "")).hostname or "").lower()
                    .endswith(".jysd.com")
                    or is_school_alt(
                        (urlparse(m.get("url", "")).hostname or "").lower()))]
    # 默认只处理 no_pdf_link，避免覆盖已 ok 的报告。
    # ★ --replace-huaue 是**显式授权**：允许把「ok 但 PDF 托管在 huaue」的报告
    #   换回校方原件。已带 official_url/attachment_url 的一律不再动（幂等）。
    def eligible(m: dict) -> bool:
        st = pick_status(m, statuses) or {}
        if st.get("official_url") or st.get("attachment_url"):
            return False
        if st.get("status") == "no_pdf_link":
            return True
        if not args.replace_huaue:
            return False
        if st.get("status") == "ok":
            return "huaue" in (st.get("pdf_url") or "").lower()
        # 官方附件曾因**域名迁移/临时故障**失败（如 zjweu.edu.cn → zuwe.edu.cn），
        # 显式授权后允许按新 URL 重采；旧错误留痕，不抹掉。
        return st.get("status") == "pdf_error"

    pending = [m for m in pending if eligible(m)]
    if not pending:
        print("没有待补的官方页")
        return 0

    ocr = None

    def ensure_ocr():
        nonlocal ocr
        if ocr is None:
            from rapidocr_onnxruntime import RapidOCR
            ocr = RapidOCR()
        return ocr

    got_n = 0
    for m in pending:
        key = (m["school"], m.get("grad_year"))
        url = m["url"]
        st = pick_status(m, statuses)
        if st is None:
            continue
        print(f"== {st['title']} → {url[:90]}", flush=True)
        # ★ jysd.com / 校方自有非 edu.cn 域必须先过「校方指向」核验，否则不收
        extra_host = ""
        if not official(url):
            extra_host = verify_jysd(m) or verify_school_alt(m)
            if not extra_host:
                st["official_probe"] = "非 edu.cn 域未通过校方核验，拒收"
                continue
        # 检索结果有时**直接给出 PDF**（如嘉兴南湖 2025），
        # 这时没有「文章页」可扫，URL 本身就是附件。
        direct_pdf = url.lower().split("?")[0].endswith(".pdf")
        if direct_pdf:
            pdfs, imgs = [url], []
        else:
            try:
                html = decode(get(url), url)
            except Exception as e:
                print(f"   × 页面失败 {type(e).__name__}: {str(e)[:50]}", flush=True)
                st["official_probe"] = f"页面失败 {type(e).__name__}"
                continue
            # jysd 的正文是压缩内嵌的，必须先展开才能看到附件；
            # 普通 edu.cn 页面展开后只是原 HTML，不会有副作用。
            pdfs, imgs = attachments(expand_embedded(html), url, extra_host)
        print(f"   官方附件 PDF {len(pdfs)} / 图 {len(imgs)}", flush=True)
        text, kind, att, pages = "", "", "", 0
        # PDF 优先：先试文本层，读不出再逐页 OCR（图片型 PDF）
        for u in pdfs:
            try:
                raw = get(u)
                if raw[:4] != b"%PDF":
                    continue
                t, n = pdf_text(raw)
                page_counts: list[int] = []
                if len(re.sub(r"\s+", "", t)) < MIN_TEXT:
                    stem = f"{safe_name(key[0])}_{key[1]}_{hashlib.md5(raw).hexdigest()[:8]}"
                    t, n, page_counts = ocr_pdf_text(
                        raw, ensure_ocr(), stem)
                    if len(re.sub(r"\s+", "", t)) >= MIN_TEXT:
                        kind = "pdf_ocr"
                        st["ocr_pages"] = page_counts
                        st["ocr"] = True
                    else:
                        continue
                else:
                    kind = "pdf"
                text, att, pages = t, u, n
                if not args.dry_run:
                    stem = f"{safe_name(key[0])}_{key[1]}_{hashlib.md5(raw).hexdigest()[:8]}"
                    (OUTDIR / f"{stem}.pdf").write_bytes(raw)
                    st["pdf_path"] = str(OUTDIR / f"{stem}.pdf")
                break
            except Exception as e:
                print(f"   × PDF {type(e).__name__}", flush=True)
        if not text:
            for u in imgs:
                try:
                    raw = get(u)
                    t, size = img_text(ensure_ocr(), raw)
                    if is_qr(t):
                        continue
                    text, kind, att, pages = t, "image", u, 1
                    if not args.dry_run:
                        stem = f"{safe_name(key[0])}_{key[1]}_{hashlib.md5(raw).hexdigest()[:8]}"
                        (OUTDIR / f"{stem}.img").write_bytes(raw)
                        st["image_path"] = str(OUTDIR / f"{stem}.img")
                    print(f"   ✓ 长图 {size} → {len(re.sub(r'\\s+','',t))} 字", flush=True)
                    break
                except Exception as e:
                    print(f"   × 图 {type(e).__name__}: {str(e)[:100]}", flush=True)
        # 有些校方新闻页**本身就是报告正文**，没有任何附件。
        # 只有「足够长 + 含就业口径词」才收，避免把导航页写成报告。
        if not text and not direct_pdf:
            body = page_text(expand_embedded(html))
            body_chars = len(re.sub(r"\s+", "", body))
            if (body_chars >= MIN_TEXT and "就业" in body
                    and any(k in body for k in ("落实率", "就业率", "深造率"))):
                text, kind, att, pages = body, "page", url, 1
                print(f"   ✓ 正文页 {body_chars} 字", flush=True)
        if not text:
            st["official_probe"] = f"官方页无可用附件（PDF {len(pdfs)} / 图 {len(imgs)}）"
            print("   → 无可解析附件，保持 no_pdf_link", flush=True)
            continue
        nchar = len(re.sub(r"\s+", "", text))
        print(f"   ✓ {kind} {pages} 页 / {nchar} 字", flush=True)
        if args.dry_run:
            continue
        stem = f"{safe_name(key[0])}_{key[1]}_{hashlib.md5(att.encode()).hexdigest()[:8]}"
        tp = OUTDIR / f"{stem}.txt"
        tp.write_text(text, encoding="utf-8")
        # ★ 换源不等于抹除历史：旧 PDF 的 URL/路径/字数留痕，随时可回滚。
        if "huaue" in (st.get("pdf_url") or "").lower():
            st["replaced_from_huaue"] = {
                "pdf_url": st.get("pdf_url"),
                "pdf_path": st.get("pdf_path"),
                "txt_path": st.get("txt_path"),
                "text_chars": st.get("text_chars"),
            }
        if st.get("status") == "pdf_error":
            st["previous_pdf_error"] = {
                "pdf_url": st.get("pdf_url"), "error": st.get("error")}
        # ★ pdf_url 必须同步到新附件：下游 major_employment_extract.py 只读
        #   status.pdf_url 决定 source_url/source_type。不同步的话，报告本体
        #   已经换成校方原件，抽出来的指标却仍挂 huaue 并被判成 media_quote。
        if kind.startswith("pdf"):
            st["pdf_url"] = att
        else:
            st.pop("pdf_url", None)
        st.update({"status": "ok", "txt_path": str(tp), "text_chars": nchar,
                   "official_url": url, "attachment_url": att,
                   "attachment_kind": kind, "source_type": "official_school"})
        st.pop("official_probe", None)
        got_n += 1
        time.sleep(0.2)

    if not args.dry_run:
        STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=1),
                          encoding="utf-8")
    print(f"官方页补齐 {got_n}/{len(pending)}"
          + ("（dry-run）" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
