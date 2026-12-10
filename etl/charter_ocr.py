"""G-11c 图片型招生章程正文的 OCR 恢复（章程原文是图片 → OCR → 结构化条款）。

为什么需要
----------
`etl/charter_extract.py` 抓的是 dxsbb 的 HTML。大部分章程的正文是**HTML 文本**，
解析没问题；但有 2 篇的正文**整篇是一张图片**（`<img alt="…招生章程">`），
HTML 里只有一段导语：

    湖北汽车工业学院科技学院 2022（dxsbb 54188）→ text_len=122, clause_count=0
    西藏职业技术学院         2025（dxsbb 83105）→ text_len= 71, clause_count=0

后果不是「少两条记录」，而是**这两校整年的风控全部落空**：
体检限制、语种、性别比例、学费、校区地址一个都没有，
候选池里这些单元只能当作「章程未提及」放行 —— 方向反了。

修法
----
把章程正文图下载下来 → OCR → 当作正文走**同一套**条款抽取器
（`charter_extract.extract_clauses`），口径与文本章程完全一致。

关键约束（踩坑 #55 精度优先）
------------------------------
1. **只认真正的大图**。dxsbb 页面里的图片分两类：正文扫描大图，和院校 logo
   小图（`/school/` 路径，或同页被引用 7~13 次）。logo OCR 出来是「湖北工业
   学院 科技学院 TOOAOOONOONNOSU」这种校名拼接，**当成章程正文会把垃圾写进库**。
   判据：图片像素数 > IMAGE_MIN_PIXELS，且路径不含 `/school/`。
2. **OCR 文本必须像章程**。含「章程/招生/录取/院校/专业/投档」等任一结构词，
   且长度 ≥ MIN_TEXT_CHARS，否则判 `rejected` 不入库 —— 宁可不补，不可写错。
3. **多页按文档顺序拼接**（西藏职院是 2 张图）。
4. **不改写、不臆造**。OCR 认错的字就是认错 —— 只在条款层面按原文抽，
   不做「猜测性纠错」。

副作用：OCR 文本里的**金额**会带进 `charter_clause`，而 G-05 的金额清洗
（`etl/school_fee_range.classify_amount`）用「金额前后 38 字窗口」判归属，
「学费2800元/学年/人、住宿费800元/学年/人」这种连写会让 2800 也被判成住宿费
（窗口里出现了「住宿费」）。这是 **G-05 清洗器**的缺陷，不是 OCR 的，
修法见 `etl/school_fee_range.py` 的 `classify_amount` 标签就近判定。

用法：
    python etl/charter_ocr.py              # 预演（需 rapidocr + Pillow）
    python etl/charter_ocr.py --apply      # 写库
    /c/Python314/python.exe etl/charter_ocr.py --apply   # 本机 OCR 环境
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sqlite3
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
from charter_extract import (  # noqa: E402
    extract_clauses, extract_content_block, extract_scoped_clauses,
)

DB = ROOT / "data" / "gaokao.db"
HTML_DIR = ROOT / "data" / "charter" / "html"
IMG_DIR = ROOT / "data" / "charter" / "img"
# ★ OCR 正文必须**落盘**（2026-12-09 修）。
#   只把 OCR 文本写进 `charter_clause` 是不够的：`etl/reextract_charters.py`
#   与 `charter_extract.main()` 重抽时读的是 HTML —— 图片型章程的 HTML
#   里没有正文，重抽会把 OCR 抽出来的条款**全部删掉再写 0 条**，
#   而 `school_charter.parse_status` 仍停在 'ok'，库看起来正常、内容却空了。
#   实测：本次重抽就把 54188/83105 的 10 条条款清成了 0 条。
#   落盘后，重抽优先读这里，OCR 结果与文本章程一样可复现。
OCR_DIR = ROOT / "data" / "charter" / "ocr"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "Chrome/120.0 Safari/537.36")

# 正文扫描图最小像素数。logo 是 268×297 ≈ 8 万像素，正文扫描是 1298×4156 ≈ 540 万。
IMAGE_MIN_PIXELS = 400_000
# OCR 文本最短长度。低于此说明这不是章程正文（多半是 logo 或装饰图）。
MIN_TEXT_CHARS = 300
# OCR 平均置信度下限。低于此说明图上文字根本认不出（不是「章程没写」）。
MIN_MEAN_SCORE = 0.70

# 「像章程」的判据。缺了它，logo OCR 文本（「湖北汽车工业学院 科技学院」）也会被当正文。
CHARTER_LIKE = re.compile(r"章程|招生|录取|院校|学校|专业|投档|考生|学费|体检|招生计划")

# 内容块里的图片标签。
_IMG_TAG = re.compile(r"<img[^>]*>", re.I)
_IMG_SRC = re.compile(r'src="([^"]+)"', re.I)
_IMG_ALT = re.compile(r'alt="([^"]*)"', re.I)


# ---------------------------------------------------------------------------
# 图片发现
# ---------------------------------------------------------------------------
def doc_image_urls(html: str) -> list[str]:
    """找出正文块里**可能**是章程扫描大图的 URL（按文档顺序、去重）。

    只在这里做**廉价**过滤（路径、重复引用）；像素数要在下载后才知道。
    """
    block = extract_content_block(html) or ""
    urls: list[str] = []
    for tag in _IMG_TAG.findall(block):
        src = _IMG_SRC.search(tag)
        if not src:
            continue
        url = src.group(1).strip()
        if not url.startswith("http"):
            continue
        if "/school/" in url:
            continue                      # 院校 logo / 封面缩略图
        alt = _IMG_ALT.search(tag)
        alt_txt = alt.group(1) if alt else ""
        # alt 写着「招生章程」的是正文图；alt 为空或写「XX招生章程」缩略图也可能是，
        # 一律收下，交给像素数判定。
        if alt_txt and "招生章程" not in alt_txt and "章程" not in alt_txt:
            # 保留（alt 可能是「2022年XX大学招生章程」以外的东西，如校园图）
            pass
        if url not in urls:
            urls.append(url)
    return urls


def download(url: str, dest: Path) -> Path:
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    data = urllib.request.urlopen(req, timeout=60).read()
    dest.write_bytes(data)
    return dest


def _suffix(url: str) -> str:
    m = re.search(r"\.(png|jpe?g|webp|gif)(?:\?|$)", url, re.I)
    return "." + m.group(1).lower() if m else ".png"


# ---------------------------------------------------------------------------
# OCR
# ---------------------------------------------------------------------------
def ocr_image(path: Path, scale: int = 2) -> tuple[str, float, int]:
    """对单张图做 OCR，返回 (文本, 平均置信度, 文本框数)。

    文本按「先 y 后 x」排序后**直接拼接**（不加空格）：中文扫描件是硬换行，
    拼起来才能还原成段落；加空格会在句中插空。
    """
    from PIL import Image
    from rapidocr_onnxruntime import RapidOCR

    engine = RapidOCR()
    im = Image.open(path).convert("RGB")
    if scale and scale != 1:
        im = im.resize((im.width * scale, im.height * scale))
    tmp = path.with_suffix(f".s{scale}.png")
    im.save(tmp)
    result, _ = engine(str(tmp))
    tmp.unlink(missing_ok=True)
    if not result:
        return "", 0.0, 0
    items = []
    for box, text, score in result:
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        items.append((min(ys), min(xs), text, float(score)))
    items.sort(key=lambda z: (z[0], z[1]))
    text = "".join(z[2] for z in items)
    mean = sum(z[3] for z in items) / len(items)
    return text, mean, len(items)


def image_pixels(path: Path) -> int:
    from PIL import Image
    with Image.open(path) as im:
        return im.width * im.height


# ---------------------------------------------------------------------------
# 恢复
# ---------------------------------------------------------------------------
def recover_charter(source_id: str, html_path: Path, scale: int = 2) -> dict:
    """对一篇章程做 OCR 恢复。返回 {status, text, images, mean_score, ...}。"""
    out = {"status": "no_image", "text": "", "images": [], "mean_score": 0.0, "note": ""}
    if not html_path.exists():
        out["status"] = "no_html"
        out["note"] = f"缺 HTML：{html_path}"
        return out
    html = html_path.read_text(encoding="utf-8", errors="ignore")
    urls = doc_image_urls(html)
    if not urls:
        out["note"] = "正文块里没有图片（不是图片型章程）"
        return out

    kept: list[Path] = []
    for i, url in enumerate(urls, 1):
        dest = IMG_DIR / f"{source_id}_doc{i}{_suffix(url)}"
        try:
            download(url, dest)
        except Exception as e:                       # noqa: BLE001
            out["note"] = f"下载失败 {url}: {e}"
            continue
        try:
            px = image_pixels(dest)
        except Exception as e:                       # noqa: BLE001
            out["note"] = f"读图失败 {dest.name}: {e}"
            continue
        if px < IMAGE_MIN_PIXELS:
            continue                                # logo / 缩略图，不是正文
        kept.append(dest)
    if not kept:
        out["status"] = "no_doc_image"
        out["note"] = f"{len(urls)} 张图都小于 {IMAGE_MIN_PIXELS} 像素（都是 logo）"
        out["images"] = [u for u in urls]
        return out

    texts: list[str] = []
    scores: list[float] = []
    for dest in kept:
        try:
            t, mean, _n = ocr_image(dest, scale=scale)
        except Exception as e:                       # noqa: BLE001
            out["note"] = f"OCR 失败 {dest.name}: {e}"
            continue
        if t:
            texts.append(t)
            scores.append(mean)
    if not texts:
        out["status"] = "ocr_failed"
        return out

    text = "".join(texts)
    mean = sum(scores) / len(scores)
    out["images"] = [str(p.relative_to(ROOT)) for p in kept]
    out["mean_score"] = mean
    if mean < MIN_MEAN_SCORE:
        out["status"] = "low_confidence"
        out["text"] = text
        out["note"] = f"平均置信度 {mean:.3f} < {MIN_MEAN_SCORE}"
        return out
    if len(text) < MIN_TEXT_CHARS:
        out["status"] = "too_short"
        out["text"] = text
        out["note"] = f"OCR 文本仅 {len(text)} 字 < {MIN_TEXT_CHARS}"
        return out
    if not CHARTER_LIKE.search(text):
        out["status"] = "rejected"
        out["text"] = text
        out["note"] = "OCR 文本不像招生章程（可能是封面/校徽图）"
        return out

    out["status"] = "ok"
    out["text"] = text
    # 落盘：让重抽能复现（见 OCR_DIR 注释）
    OCR_DIR.mkdir(parents=True, exist_ok=True)
    (OCR_DIR / f"{source_id}.txt").write_text(text, encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# 写库
# ---------------------------------------------------------------------------
def apply(con: sqlite3.Connection, only: list[str], scale: int, dry: bool,
          force: bool = False) -> dict:
    """force=True 时**不再按「空章程」筛选**，只按 --only 指定的 source_id 处理。

    ★ 需要 force 的场景：OCR 正文落盘逻辑改过、或重抽把条款清空了，
      而 `school_charter.parse_status` 已经是 'ok' —— 默认筛选条件会
      把这批章程整个跳过，工具打印 ok=0 却看不出问题。
    """
    stat = {"ok": 0, "skip": 0, "fail": 0, "clauses": 0, "detail": []}
    where = "source='dxsbb'"
    if not force:
        where += " AND (clause_count=0 OR parse_status<>'ok')"
    rows = con.execute(
        f"""SELECT charter_id, school_id, school_name, year, source_id, local_path,
                  text_len, clause_count, parse_status
             FROM school_charter
            WHERE {where}
            ORDER BY charter_id""").fetchall()
    for cid, sid, sname, year, source_id, local_path, tlen, ccount, status in rows:
        if only and source_id not in only:
            continue
        hp = ROOT / local_path if local_path else HTML_DIR / f"{source_id}.html"
        res = recover_charter(source_id, hp, scale=scale)
        if res["status"] != "ok":
            stat["fail"] += 1
            stat["detail"].append((source_id, sname, res["status"], res["note"]))
            _record_media(con, cid, source_id, res, dry)
            continue
        clauses = extract_clauses(res["text"], sid)
        scoped = extract_scoped_clauses(res["text"], sid)
        stat["clauses"] += len(clauses) + len(scoped)
        stat["detail"].append((source_id, sname, "ok",
                               f"{len(res['text'])}字/{len(clauses)}+{len(scoped)}条/置信{res['mean_score']:.3f}"))
        if dry:
            stat["ok"] += 1
            continue
        con.execute("DELETE FROM charter_clause WHERE charter_id=?", (cid,))
        con.executemany(
            """INSERT INTO charter_clause
               (charter_id,category,subject,operator,value,unit,scope,raw_text,section,confidence)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            [(cid, c["category"], c["subject"], c["operator"], c["value"],
              c["unit"], c["scope"], c["raw_text"], c["section"], c["confidence"])
             for c in clauses])
        # ★ 专业级条款落 charter_scoped_clause（不落 charter_clause，
        #   否则会被 v_charter_gate 的 MAX() 提升成校级限制）。
        con.execute("DELETE FROM charter_scoped_clause WHERE charter_id=?", (cid,))
        con.executemany(
            """INSERT OR IGNORE INTO charter_scoped_clause
               (charter_id,school_id,category,subject,operator,value,scope,raw_text,section,confidence)
               VALUES (?,?,?,?,?,?,?,?,?,?)""",
            [(cid, sid, c["category"], c.get("subject"), c["operator"], c["value"],
              c["scope"], c["raw_text"], c["section"], c["confidence"])
             for c in scoped])
        con.execute(
            """UPDATE school_charter
                  SET text_len=?, clause_count=?, parse_status='ok', content_sha1=?,
                      fetched_at=datetime('now','localtime')
                WHERE charter_id=?""",
            (len(res["text"]), len(clauses) + len(scoped),
             hashlib.sha1(res["text"].encode()).hexdigest()[:16], cid))
        _record_media(con, cid, source_id, res, dry)
        stat["ok"] += 1
    con.commit()
    return stat


def _record_media(con: sqlite3.Connection, cid: int, source_id: str,
                  res: dict, dry: bool) -> None:
    """记录「这篇章程的正文是图片」这件事本身。

    即便 OCR 失败也要记 —— 否则下次巡检看到 parse_status='empty' 会以为
    从来没人查过，而真相是「查过，但工具不可用/图片不对」。
    """
    if dry:
        return
    for url in res.get("images") or []:
        con.execute(
            """INSERT OR REPLACE INTO charter_media
               (charter_id, source_id, image_path, ocr_status, text_len, mean_score, note)
               VALUES (?,?,?,?,?,?,?)""",
            (cid, source_id, url, res["status"], len(res.get("text") or ""),
             res.get("mean_score"), res.get("note")))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="G-11c 图片型章程 OCR 恢复")
    ap.add_argument("--db", default=str(DB))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--scale", type=int, default=2)
    ap.add_argument("--only", default="", help="逗号分隔的 dxsbb source_id")
    ap.add_argument("--force", action="store_true",
                    help="不按「空章程」筛选，只按 --only 处理（重跑已恢复过的章程）")
    a = ap.parse_args(argv)

    only = [x.strip() for x in a.only.split(",") if x.strip()]
    con = sqlite3.connect(a.db)
    try:
        if a.force and not only:
            print("--force 必须配合 --only 使用（否则会重跑全部 2849 篇）")
            return 2
        stat = apply(con, only, a.scale, dry=not a.apply, force=a.force)
        for d in stat["detail"]:
            print("   ", d)
        print(f"ok={stat['ok']} fail={stat['fail']} clauses={stat['clauses']} "
              f"{'APPLY' if a.apply else 'DRY-RUN'}")
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
