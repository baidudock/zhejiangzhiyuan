"""G-06 no_plan_table 源兜底：正文直述计划 + 图片/PDF 章程 OCR。

用法：
    python etl/g06_ocr_collect.py                 # 试跑
    python etl/g06_ocr_collect.py --apply         # 只把有正面证据的写回
    python etl/g06_ocr_collect.py --year 2026 --apply

铁律：
  1. 只处理 g06_plan_source 中 parse_status='no_plan_table' 的源，幂等。
  2. 计划数只能来自章程正文明文、正文图片或正文 PDF；
     **不从校级总量、投档线或第三方表格反推**。
  3. OCR 行 plan_count 为空/0 一律丢弃（BB59）；宁可 0 行也不造数。
  4. 只有拿到 >=1 条有效计划才把 parse_status 改成 ok；
     失败源保持 no_plan_table，不伪造空 ok（BB60）。
"""
from __future__ import annotations

import argparse
import hashlib
import html as H
import io
import re
import sqlite3
import sys
import time
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
ATT = ROOT / "data" / "g06" / "attachments"
sys.path.insert(0, str(ROOT / "etl"))

import g06_plan_collect as g  # noqa: E402
import plan_ocr as po         # noqa: E402

PLAN_TYPE = "三位一体"


# ---------------------------------------------------------------------------
# 0. 页级 OCR 缓存
# ---------------------------------------------------------------------------
def make_page_cached_ocr(rapid):
    """给 RapidOCR 套一层「同一张页图只识别一次」的缓存。

    ★ 只拦「单参数 + 纯路径」的调用形态。
      `rec_only_read()` 会把**字形数组**和 use_det/use_cls/use_rec 关键字
      一起传进来，那是一次独立的单格识别，既不该缓存也**不能改写参数**。
      早期版本把所有调用都当路径处理，数组被 str() 成超长键、关键字被丢掉，
      rec-only 通道整条失效 → 浙江警察学院 2025 的 '06'（实为 '90'）
      再也没被纠正，合计从 84 变成 966。

    失效姿势（本函数的存在理由）：
      ① 用 `**kw` 判断过于宽松（如 `if not a` 或忽略 kw），字形数组被当路径；
      ② 只判 `len(a)==1` 不判类型，ndarray 也会进缓存；
      ③ 缓存键用 `id(a[0])` 而非内容，同一页换个 Path 实例就失效。

    返回形状必须与 `RapidOCR.__call__` 一致（调用点统一用 `ocr(path)[0]`），
    故缓存命中回 `(boxes, None)`。
    """
    memo: dict[str, list] = {}

    def ocr(*a, **kw):
        if len(a) == 1 and not kw and isinstance(a[0], (str, Path)):
            key = str(a[0])
            if key not in memo:
                memo[key] = rapid(key)[0] or []
            return (memo[key], None)
        return rapid(*a, **kw)

    ocr.cache = memo          # 供测试与诊断查看命中情况
    return ocr


# ---------------------------------------------------------------------------
# 1. 正文直述：「小学教育（师范）专业70名、学前教育（师范）专业60名…」
# ---------------------------------------------------------------------------
def parse_prose_plan(text: str) -> list[dict]:
    """从章程正文的「招生计划：…专业N名、…专业M名」抽分专业计划。

    只认「专业 + 数字 + 名/人」这种显式明文；
    「招生计划数1:1」「不超过计划数的6倍」等比例表述一律不认。
    """
    plain = re.sub(r"\s+", " ", H.unescape(re.sub(r"<[^>]+>", " ", text)))
    m = re.search(r"招生计划\s*[:：]\s*([^。]{0,600})", plain)
    if not m:
        return []
    seg = m.group(1)
    # 截断到下一「第X条」，避免把后续录取规则里的数字吸进来
    seg = re.split(r"第[一二三四五六七八九十百]+条", seg)[0]
    out: list[dict] = []
    for part in re.split(r"[、,，；;]", seg):
        # 变体：整段用引号包专业名再写「招生N名」——
        # 杭师大复硕 2024「“物理学（…试验班）（师范）”招生40名」。
        # 专业名本身不含「专业」二字，且名字里带括号/加号，通用分支匹配不到。
        q = re.search(r"[“\"]([^“”\"]{4,80})[”\"]\s*招生\s*(\d{1,4})\s*(?:名|人)", part)
        if q:
            major = re.sub(r"\s+", "", q.group(1))
            count = int(q.group(2))
            if 0 < count <= 2000:
                out.append({"major_name": major, "plan_count": count,
                            "subject_req": None, "duration": None, "tuition": None,
                            "category": None, "remark": "章程正文直述计划数",
                            "snippet": q.group(0).strip()})
            continue
        p = re.search(r"(.+?)专业\s*(\d{1,4})\s*(?:名|人)", part)
        if not p:
            continue
        major = re.sub(r"\s+", "", p.group(1))
        major = re.sub(r"^(其中|分别为|具体为|面向浙江省招生)", "", major)
        major = major.strip("：:，,。 ；;")
        if len(major) < 2 or len(major) > 60:
            continue
        if any(k in major for k in ("招生", "计划", "合计", "总计", "总数")):
            continue
        count = int(p.group(2))
        if count <= 0 or count > 2000:
            continue
        out.append({"major_name": major, "plan_count": count,
                    "subject_req": None, "duration": None, "tuition": None,
                    "category": None, "remark": "章程正文直述计划数",
                    "snippet": p.group(0).strip()})
    return out


# ---------------------------------------------------------------------------
# 2. 附件发现：图片 / PDF
# ---------------------------------------------------------------------------
# 注意：「/images/」不能一刀切——VSB/CMS 的正文附件就在 /_upload/article/images/ 下，
# 衢州学院「招生专业及计划」整张表正是这种路径（踩坑 #70 同类）。
_BAD_IMG = ("logo", "icon", "qrcode", "ewm", "tpl/", "htmlres", "template",
            "_visitcount", "banner", "/template/images", "/r/cms/", "spacer",
            "weixin", "wxlogo", "bg.", "home.", "sous.", "menu.", "close.", "fdj.",
            "li-icon", "more.gif", "arrow",
            # 站点通用 UI 小图：/img/wb.png（微博）、xcx（小程序）、qq 等。
            # 博达站的正文附件在 /__local/ 下，这些 /img/ 小图一律不是正文。
            "/img/wb.", "/img/xcx", "/img/qq", "/img/weibo", "/img/wx")


def _js_unescape(s: str) -> str:
    out: list[str] = []
    i = 0
    simple = {"n": "\n", "r": "\r", "t": "\t", "/": "/", "\\": "\\",
              '"': '"', "'": "'"}
    while i < len(s):
        if s[i] == "\\" and i + 1 < len(s):
            n = s[i + 1]
            if n in simple:
                out.append(simple[n]); i += 2; continue
            if n == "u" and i + 5 < len(s):
                try:
                    out.append(chr(int(s[i + 2:i + 6], 16))); i += 6; continue
                except ValueError:
                    pass
        out.append(s[i]); i += 1
    return "".join(out)


def discover_attachments(page_html: str, page_url: str,
                         js_escaped: bool = False) -> list[tuple[str, str]]:
    """返回 [(absolute_url, 'img'|'pdf')]，按「正文附件优先」排序。"""
    src = _js_unescape(page_html) if js_escaped else page_html
    src = src.replace("\\/", "/")
    out: list[tuple[str, str]] = []
    seen: set[str] = set()

    # 两类 PDF：普通 <a href=...pdf>，以及 VSB/CMS 内嵌播放器 <div pdfsrc=...pdf>。
    # 只看 href 会把「章程正文就是一份内嵌 PDF」的页面误判成无表（湖州学院）。
    for pattern in (r'<a[^>]+href\s*=\s*["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']',
                    r'\b(?:pdfsrc|pdfSrc|data-pdf)\s*=\s*["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']',
                    # 博达/VSB 的 PDF 播放器：showVsbpdfIframe("/__local/...pdf", ...)。
                    # 只看 href/pdfsrc 会漏掉它——温州大学 2025/2026 正文挂的就是
                    # 这种 PDF，页面另有 vsb_pdf_image_data 图片数组，于是采集器
                    # 只走图片 OCR（跨页大表读不全），从未读到带文本层的原件。
                    r'showVsbpdfIframe\(\s*["\']([^"\']+\.pdf(?:\?[^"\']*)?)["\']'):
        for m in re.finditer(pattern, src, re.I | re.S):
            u = urllib.parse.urljoin(page_url, H.unescape(m.group(1)))
            if any(k in u.lower() for k in ("template", "/tpl/", "logo")):
                continue
            if u not in seen:
                seen.add(u); out.append((u, "pdf"))

    for m in re.finditer(r'<img[^>]+(?:src|data-src)\s*=\s*["\']([^"\']+)["\']',
                         src, re.I | re.S):
        u = m.group(1)
        if u.startswith(("data:", "javascript:")):
            continue
        low = u.lower()
        if any(k in low for k in _BAD_IMG):
            continue
        # virtual_attach_file.vsb?...&e=.png 是 VSB 站点正文附件
        u = urllib.parse.urljoin(page_url, H.unescape(u))
        if u not in seen:
            seen.add(u); out.append((u, "img"))

    # 博达/VSB 建站把正文渲染成图片：`var vsb_pdf_image_data = ["/__local/..jpg", ...]`。
    # 这些图不在任何 <img> 标签里，只看标签会把「正文就是图片」的章程页误判成
    # 「没有计划表」——实测嘉兴南湖学院 ×3、温州大学 ×2 共 5 个源卡在这里。
    # 数组是**按页序**排列的，必须保序追加（不能排序打乱）。
    for m in re.finditer(r'vsb_pdf_image_data\s*=\s*\[(.*?)\]', src, re.S):
        for u in re.findall(r'["\']([^"\']+)["\']', m.group(1)):
            if u.startswith(("data:", "javascript:")):
                continue
            if any(k in u.lower() for k in _BAD_IMG):
                continue
            au = urllib.parse.urljoin(page_url, H.unescape(u))
            if au not in seen:
                seen.add(au); out.append((au, "img"))

    # 正文大图/附件优先；缩略图与通用文件名靠后
    def rank(x: tuple[str, str]) -> int:
        u = x[0].lower()
        if x[1] == "pdf":
            return 0
        # /__local/ 是博达(VSB)系统的正文附件目录，正文图片正文都在这里。
        if "__local" in u:
            return 1
        if "virtual_attach" in u or "upload" in u or "attach" in u:
            return 1
        if "_s." in u:
            return 3
        return 2
    out.sort(key=rank)
    return out


def cached_download(url: str, year: int, stem: str, refresh: bool) -> tuple[Path, bytes]:
    h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    fp = ATT / f"{year}_{stem}_{h}.bin"
    if fp.exists() and not refresh:
        return fp, fp.read_bytes()
    raw = po.fetch(url)
    fp.write_bytes(raw)
    time.sleep(0.15)
    return fp, raw


def _is_plan_image(path: Path, raw: bytes, kind: str) -> bool:
    if kind == "pdf":
        return len(raw) >= 5000 and raw[:4] == b"%PDF"
    try:
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as im:
            w, h = im.size
        # 420 是下限：浙江海洋大学 2024 三位一体计划图只有 474×342，
        # 用 plan_ocr 默认 480 会把官方原图整张挡掉。
        # 衢州学院「招生专业及计划」图 1353×333（宽高比 4.07），
        # plan_ocr 默认 4.0 会把这张真表当装饰条挡掉。
        return w >= 420 and h >= 300 and h / w <= 5.0
    except Exception:
        return False


_SUBJECT_KW = ("物理", "化学", "历史", "政治", "生物", "地理",
               "选考", "科目", "不提科目", "不限", "考生", "报考", "要求")

# 科目列的整格文本（折行后每格都是这些开头）
_SUBJECT_HEAD = ("物理", "化学", "历史", "政治", "生物", "地理",
                 "选考", "科目", "不提科目", "不限", "考生", "报考", "要求")


def _is_major_fragment(s: str) -> bool:
    """是不是「专业名片段」：纯中文/字母/括号/顿号，无数字、无科目词。"""
    if not s or len(s) > 60:
        return False
    if not re.fullmatch(r"^[\u4e00-\u9fa5A-Za-z()（）·\-、，]+$", s):
        return False
    return not _has_subject_kw(s)


def _has_subject_kw(s: str) -> bool:
    """文本是不是**科目列**的文字。

    ★ 不能用「包含『技术』」这种粗判（坑 #72）：
      「智能科学与技术」「数字媒体技术」都是专业名，却含「技术」。
    ★ 也不能只按**开头**判（前一版就是这么写的，结果把
      「物理学（师范）」「历史学（师范）」误判成科目列，整表丢了 2 行）：
      学科门类名（物理学、历史学…）和科目名（物理、历史…）前缀相同。

    正确判据是**强标记**优先——科目列的措辞必然含这些词：
      「科目」「选考」「报考」「考生」「方可」「不提」
      专业名一个都不会有（杭电的「物理学（师范）」、
      「历史学（师范）」都不含）。
    再补两条：
      - 逗号分隔的科目清单（「物理，化学」「历史,政治」）→ 科目；
      - 恰好等于某个纯科目名（「物理」「化学」「历史」…）→ 科目，
        但「物理学」「历史学」长度不同，不会命中。
    """
    t = re.sub(r"^[\s（(]*", "", s)
    # ① 强标记
    for k in ("科目", "选考", "报考", "考生", "方可", "不提"):
        if k in s:
            return True
    # ② 逗号分隔的科目清单
    if re.search(r"(物理|化学|历史|政治|生物|地理|技术)\s*[，,]\s*"
                 r"(物理|化学|历史|政治|生物|地理|技术)", s):
        return True
    # ③ 恰好是纯科目名
    if t in ("物理", "化学", "历史", "政治", "生物", "地理", "技术"):
        return True
    return False


# 科目措辞在专业名框里出现的**位置**（用于截断）
_SUBJECT_INLINE = ("物理，化学", "物理，化学（", "物理，化学(",
                   "不提科目", "生均须选考", "门科目考", "选考科目",
                   "物理（", "物理(", "历史，", "政治，")


def _trim_major_text(t: str) -> str:
    """把专业名框里混进来的科目文字截掉。

    ★ OCR 偶尔会把「专业名 + 科目文字」识别成**一个框**
      （杭电 2024：`集成电路设计与集物理，化学（2门科目考`，x 从 19 到 340+）。
      不截断就会得到「集成电路设计与集物理，化学（2门科目考」这种垃圾专业名。

    ★ 括号不能在这里平衡：折行的专业名本来就可能缺右括号
      （`电子信息类（电子` 单独成框），那半边括号要等合并后再补。
    """
    for k in _SUBJECT_INLINE:
        i = t.find(k)
        if i > 0:
            t = t[:i]
    # ★ 表格下沿与下一章正文之间常常没有横线，同一「带」里会把
    #   `土木工程` 与 `第五章报名条件与办法` / `第十四条…` 合并成一个框。
    #   条款编号是可靠的截断点：真专业名里不会出现「第X条」。
    #   开头就是条款编号时（如 `第十条第十一条…`）截成空串，由调用方丢弃。
    m = re.search(r"第[一二三四五六七八九十百零〇\d]+[条章节]", t)
    if m:
        t = t[:m.start()]
    return t.rstrip("、，, ") or ""


def _norm_brackets(t: str) -> str:
    """把半角括号统一成全角，并去掉多余的右括号。

    ★ OCR 在中文表里经常把全角「（」认成半角「(」，
      折行合并后就会出现 `电子信息类（电子信息学院)）` 这种
      「左全右半 + 多一个全角右括号」的乱码。
      统一成全角后才能正确判断括号是否配平。
    """
    t = t.replace("(", "（").replace(")", "）")
    # 连续两个及以上右括号只留一个（合并时两段各带了一个）
    while "））" in t:
        t = t.replace("））", "）")
    return t

def _glyph_at(im, y0: int, y1: int, x0: int, x1: int):
    """取 (y0,y1)×(x0,x1) 区域里去掉网格线后的字形墨迹（无墨迹返回 None）。

    ★ 必须**先去网格线再取包围盒**：
      直接按原区域取包围盒，会把行带边界上的**横线**一起框进来
      （术的模板裁出来 19 行、孤儿裁出来 14 行，形状对不上，
      IoU 只有 0.10 —— 同一��字被自己的网格线毁了）。
      抹掉网格线后两��都是 14×14，IoU 才有可能接近 1。
    """
    import numpy as np
    import plan_digit_reader as pdr
    cell = np.array(im.crop((x0, y0, x1, y1)))
    if cell.size == 0:
        return None
    ink = pdr._strip_grid(cell < 160)
    ys, xs = np.where(ink)
    if len(ys) == 0:
        return None
    return cell[ys.min():ys.max() + 1, xs.min():xs.max() + 1]


def _text_lines_in_band(dark, y0: int, y1: int, x0: int, x1: int
                        ) -> list[tuple[int, int]]:
    """把一条横线带里的墨迹切成**文字行**（连续 y 段）。

    ★ 横线必须排除，判据是**该 y 段的墨迹列数**（不是高度）：
      横线只占 1 个像素高，但横跨整条列带（120 列）；
      真文字行只有十几到三十几列墨迹（几个字的宽度）。
    ★ 竖直列线会让**每一行**都多 1 个墨迹像素，
      所以阈值要用「行自身的列数」而不是「峰值」：
      曾用 max(prof[i:j]) 判，结果一行里只要有一行文字够宽，
      整个文字行段（含竖线那几行）都被判成横线 → 文字行一个都找不出来。
    ★ 竖线本身要单独剔掉：它在每一行都贡献 1 个像素，
      剔除后「只有竖线」的行就变成空行，不会被误当成文字。
    """
    import numpy as np
    seg = dark[y0:y1 + 1, x0:x1]
    prof = seg.sum(axis=1)
    # 剔除竖直列线所在的列（贯通整条带的列）
    colprof = seg.sum(axis=0)
    vlines = set(int(c) for c in np.where(colprof >= (y1 - y0 + 1) * 0.9)[0])
    if vlines:
        keep = [c for c in range(seg.shape[1]) if c not in vlines]
        if keep:
            prof = seg[:, keep].sum(axis=1)
    lines: list[tuple[int, int]] = []
    i = 0
    while i < len(prof):
        if prof[i] > 0:
            j = i
            while j < len(prof) and prof[j] > 0:
                j += 1
            # 整行贯通 → 是横线，不是文字行
            if max(prof[i:j]) < (x1 - x0) * 0.8:
                lines.append((y0 + i, y0 + j - 1))
            i = j
        else:
            i += 1
    return lines


def _ink_blobs_x(dark, y0: int, y1: int, x0: int, x1: int
                 ) -> list[tuple[int, int]]:
    """把一块区域里的墨迹按 **x 方向**切成一段段（每个字一段）。"""
    import numpy as np
    seg = dark[y0:y1 + 1, x0:x1]
    prof = seg.sum(axis=0)
    out: list[tuple[int, int]] = []
    i = 0
    while i < len(prof):
        if prof[i] > 0:
            j = i
            while j < len(prof) and prof[j] > 0:
                j += 1
            out.append((x0 + i, x0 + j - 1))
            i = j
        else:
            i += 1
    return out


def _mask_iou(a: np.ndarray, b: np.ndarray, dx: int = 0, dy: int = 0) -> float:
    """两个二值字形掩膜的 IoU（b 相对 a 平移 dx/dy）。

    画布按两块掩膜的尺寸自适应放大 —— 固定 40×40 会装不下
    「电子信息类（电子信息学院）」那种把整行框当字形切出来的宽块。

    ★ 这里必须用 **b.shape**（字形尺寸）而不是画布尺寸做边界判断：
      曾把 `b2.shape[0]`（= 画布高）当成字形高，
      于是「平移后越界」的判断恒成立，
      真正被搬移的是画布而不是字形 → IoU 恒定在 0.10 左右，
      明明像素完全相同（IoU 应为 1.00）却一个都匹配不上。
    """
    import numpy as np
    ah, aw = a.shape
    bh, bw = b.shape
    H = max(ah, bh) + 8 + abs(dy) * 2
    W = max(aw, bw) + 8 + abs(dx) * 2
    A = np.zeros((H, W), dtype=bool)
    A[4:4 + ah, 4:4 + aw] = a
    B = np.zeros((H, W), dtype=bool)
    y0, x0 = 4 + dy, 4 + dx
    ys0, ys1 = max(0, y0), min(H, y0 + bh)
    xs0, xs1 = max(0, x0), min(W, x0 + bw)
    if ys1 <= ys0 or xs1 <= xs0:
        return 0.0
    B[ys0:ys1, xs0:xs1] = b[ys0 - y0:ys1 - y0, xs0 - x0:xs1 - x0]
    inter = float((A & B).sum())
    union = float((A | B).sum())
    return inter / union if union else 0.0


def _best_glyph_match(mask: np.ndarray, tpls: dict[str, list],
                      iou_min: float = 0.90) -> tuple[str | None, float]:
    """把一个二值字形掩膜与模板库比对，返回 (字, IoU)。

    ★ 必须**容忍 1 像素位移**：
      同一个字在两行里的墨迹边界可能差 1 像素（扫描/渲染抖动），
      直接相关系数会因为这 1 像素的错位从 1.00 掉到 0.57 ——
      阈值 0.90 之下**真字也会被拒**（实测「术」原位相关 0.5748）。
      改用**二值掩膜 IoU + ±2px 位移搜索**：右移 1px 后 IoU 0.976。
    """
    best, score = None, -1e9
    for ch, tpls in tpls.items():
        for t in tpls:
            for dx in (-2, -1, 0, 1, 2):
                for dy in (-1, 0, 1):
                    s = _mask_iou(mask, t, dx, dy)
                    if s > score:
                        score, best = s, ch
    return best, score


def _char_templates(ocr, path: Path, x_lim: float
                    ) -> dict[str, list]:
    """从**整表已认出的名字**里收集单字模板。

    ★ 关键：**按墨迹块配对**，不按字数等分。
      曾用「把整个名字框按字数等分」来切单字，切出来的字形
      边界和真实笔画对不齐，实测同一个「术」只有 0.49 分，
      阈值 0.90 之下一个都过不了。
      改成「按 x 方向的墨迹块切」：
        - 块数 == 字数 → 逐块配对（最准）；
        - 块数对不上 → **只取首尾两块**（首字/末字），
          因为 OCR 框的左右边界就是首字/末字的边界，最可靠。
    """
    import numpy as np
    from PIL import Image
    try:
        im = Image.open(path).convert("L")
    except Exception:
        return {}
    dark = np.array(im) < 160
    tpl: dict[str, list] = {}
    for box, txt, _ in (ocr(str(path))[0] or []):
        t = re.sub(r"\s+", "", txt)
        if not re.search(r"[\u4e00-\u9fa5]", t):
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        if min(xs) >= x_lim:
            continue
        bx0, bx1 = int(min(xs)), int(max(xs))
        by0, by1 = int(min(ys)), int(max(ys))
        blobs = _ink_blobs_x(dark, by0, by1, bx0, bx1 + 1)
        if not blobs:
            continue
        n = len(t)
        pairs: list[tuple[str, tuple[int, int]]] = []
        if len(blobs) == n:
            pairs = list(zip(t, blobs))
        else:
            pairs.append((t[0], blobs[0]))
            if n >= 2 and len(blobs) >= 2:
                pairs.append((t[-1], blobs[-1]))
        for ch, (gx0, gx1) in pairs:
            g = _glyph_at(im, by0, by1, gx0, gx1 + 1)
            if g is None or g.shape[0] < 6 or g.shape[1] < 4:
                continue
            tpl.setdefault(ch, []).append(g < 160)
    return tpl


def _orphan_char_by_band(ocr, path: Path, x_lim: float = 120.0
                         ) -> dict[int, tuple[str, float]]:
    """找出每个横线带里**被 OCR 检测器漏掉的折行末字**。

    ★ 失效姿势（坑 #72 的又一种）：
      杭电 2026 的「计算机科学与技术」在图上是**两行**：
        第一行 y=49..63 → 「计算机科学与技」（7 字）
        第二行 y=70..83 → x=59..72 还有一个 **14×14 的「术」**字
      RapidOCR 的**检测**环节漏掉了第二行（和漏掉孤立小数字是同一个盲区：
      孤立的单个小目标检测器直接跳过）。
      结果专业名少一个字，而**表头、数字、合计全都对得上**，
      对账闸门完全发现不了 —— 这是「认出表 ≠ 认全行」里最隐蔽的一种。

    ★ 对策：用**字形模板匹配**找回。
      同一张表字体一致：从**已认出的名字**里按 x 位置切出单字模板，
      再拿孤儿墨迹去匹配。实测「术」1.0000，其余字 <0.24。

    ★ 绝不用「猜一个字」来补：匹配分不到阈值就**放弃**，
      原样保留 OCR 认出的名字（宁可少一个字，不可编一个）。

    返回 {带序号: (字, 分数), ...}。
    """
    import numpy as np
    from PIL import Image
    import plan_digit_reader as pdr
    try:
        im = Image.open(path).convert("L")
    except Exception:
        return {}
    dark = np.array(im) < 160
    bands = _grid_bands(path)
    if not bands:
        return {}
    # ① OCR 已认出的文字行区间（按 x 限在专业名列内）
    ocr_lines: list[tuple[int, int, str]] = []
    for box, txt, _ in (ocr(str(path))[0] or []):
        t = re.sub(r"\s+", "", txt)
        if not re.search(r"[\u4e00-\u9fa5]", t):
            continue
        xs = [p[0] for p in box]
        if min(xs) >= x_lim:
            continue
        ys = [p[1] for p in box]
        ocr_lines.append((int(min(ys)), int(max(ys)), t))
    if not ocr_lines:
        return {}
    # ② 单字模板库
    tpl = _char_templates(ocr, path, x_lim)
    if not tpl:
        return {}
    # ③ 逐带找孤儿文字行
    out: dict[int, tuple[str, float]] = {}
    for j, (b0, b1) in enumerate(bands):
        lines = _text_lines_in_band(dark, b0, b1, 0, int(x_lim))
        if len(lines) < 2:
            continue
        covered = []
        for (l0, l1) in lines:
            covered.append(any(ol <= l0 + 2 and l1 + 2 <= ohi
                               for (ol, ohi, _t) in ocr_lines))
        orphan = [k for k, c in enumerate(covered) if not c]
        # 保守：只处理「恰好一个孤儿行、且孤儿行在最后」的带
        if len(orphan) != 1 or orphan[0] != len(lines) - 1:
            continue
        ol0, ol1 = lines[orphan[0]]
        g = _glyph_at(im, ol0, ol1, 0, int(x_lim))
        if g is None or g.shape[0] < 6 or g.shape[1] < 4:
            continue
        best, score = _best_glyph_match(g < 160, tpl)
        if best is None or score < 0.90:
            continue
        out[j] = (best, score)
    if out:
        print(f"    orphan 找回 {len(out)} 个被检测器漏掉的折行末字："
              + " ".join(f"带{j}={v[0]}({v[1]:.2f})" for j, v in sorted(out.items())),
              flush=True)
    return out


def _name_col_of(path: Path, ocr=None) -> tuple[int, int] | None:
    """取这张表的**专业名列** x 区间（带缓存，同一张图只算一次）。

    ★ 为什么需要它：
      专业名必须按**列**约束，不能用全局 x 上限。浙江警察学院的
      「批次」列（x 0..35）竖排合并了「普通类提前」，x 起点 < 120，
      会被 x 上限放进来，与真专业名拼成「通类提前警务指挥与战术」。
    """
    key = str(path)
    if key in _NAME_COL_CACHE:
        return _NAME_COL_CACHE[key]
    val = None
    try:
        import numpy as np
        from PIL import Image
        import plan_digit_reader as pdr
        im = Image.open(path).convert("L")
        dark = np.array(im) < 160
        cols = pdr.find_columns(im, dark)
        if cols:
            if ocr is None:
                from rapidocr_onnxruntime import RapidOCR
                ocr = RapidOCR()
            boxes = ocr(str(path))[0] or []
            ni = find_name_column_index(boxes, cols)
            if ni is not None:
                val = cols[ni]
    except Exception:
        val = None
    _NAME_COL_CACHE[key] = val
    return val


_NAME_COL_CACHE: dict[str, tuple[int, int] | None] = {}


# 表头里用来定位「专业名列」的词。按「越长越优先」匹配，避免
# 「专业」把「专业名称」「招生专业」拆碎。
_HDR_NAME_WORDS = ("招生专业", "专业名称", "类中所含专业", "专业（类）",
                   "专业(类)", "招生专业名称", "专业")


def _name_col_from_header(ocr, path: Path) -> tuple[int, int] | None:
    """用**表头词**反推专业名列的 x 区间（`find_columns` 失败时的兜底）。

    ★ 为什么需要：
      `_name_col_of` 依赖竖线检测；但博达站导出的章程图常常**只有横线没有竖线**
      （整表靠留白分列），`find_columns` 返回空 → `name_col=None` →
      退回 `x_lim=120` 的「专业名在最左」假设。
      实测嘉兴南湖学院 2026：专业名在 x≈340，被 x_lim 整列滤掉，
      `boxes` 空 → `major_rows_by_grid` 返回 0 行 → 整源判成无计划表。

      表头词的位置是**最可靠的列锚点**：它就在专业名列的正上方。
    """
    try:
        boxes = ocr(str(path))[0] or []
    except Exception:
        return None
    best: tuple[int, int] | None = None
    best_len = 0
    for box, txt, _ in boxes:
        t = re.sub(r"\s+", "", txt)
        xs = [p[0] for p in box]
        width = max(xs) - min(xs)
        # 表头单元格是窄框；正文里「具体招生专业、招生计划、选考科目要求、
        # 学费如下表」这类句子也含「招生专业」，但它横跨整行（实测 x 141–1347），
        # 不排除会把专业名列锚到整页宽。
        if width > 300:
            continue
        for w in _HDR_NAME_WORDS:
            if w in t and len(w) > best_len:
                best = (int(min(xs)), int(max(xs)))
                best_len = len(w)
                break
    if best is None:
        return None
    # 表头框可能比整列窄（只覆盖四个字），向两侧各放 60px 容错
    return (best[0] - 60, best[1] + 60)


def _name_col_gate_ok(x0: float, x1: float,
                      name_col: tuple[int, int] | None,
                      x_lim: float = 120.0) -> bool:
    """这个文字框是否落在**专业名列**里（没有列信息时退回 x_lim 启发式）。

    ★ 为什么必须抽出来单独测：
      旧实现在这里写死了 `if min(xs) >= x_lim: continue`，与列信息
      **同时**生效。温州理工学院 2025 的专业名从 x=196 起
      （表左侧有「序号」「报考组别」两列），x_lim=120 把整列剔掉，
      rows_g 变成空 → column_repair「序号不匹配 [] vs [1..6]」→ 整源读不出。
      **列是结构，x_lim 是启发式；有列就用列，没有才用 x_lim。**
    """
    cx = (x0 + x1) / 2.0
    if name_col is not None:
        return name_col[0] - 2 <= cx <= name_col[1] + 2
    return x0 < x_lim


def major_rows_by_grid(ocr, path: Path, x_max: float | None = None,
                       skip_bands: set[int] | None = None
                       ) -> list[tuple[int, int, str, float]]:
    """把专业名列切成「一行一个专业」，返回 [(行序号, y中心, 专业名, 右边界x), ...]。

    ★ 对齐依据（踩坑 #72，最难的一块）：
      表格的横线画的是**文字行**，而一个专业可能占多个文字行
      （名字长就折行），所以「文字行」和「专业」不是一一对应。

      可靠做法是**两段配对**：
      1. 先把专业名按**横线带**分组（同一带内的片段属于同一文字行）；
      2. 再把计划数列的数字按**各自所在的横线带**分组；
      3. 一个带里如果有多个数字（因为别的列折行，带被撑高），
         就按**垂直顺序**与该带里的文字行一一对应。

      杭电 2024：
      - 带 (361,437) 里文字行 = 「电子信息类（电子」+「信息学院）」，
        数字 = 30（带内只有一个数字）→ 一一对应；
      - 带 (53,167) 里文字行 = 「理工类实验班」，数字 = 5；
      - 带 (817,893) 里文字行 = 「电气工程及其自动」，数字 = 20；
      - 带 (893,969) 里文字行 = 「自动化」，数字 = 35。

    过滤：专业名在表格左侧（x 起点 < 120px），含汉字，
    不含科目词（科目词按**开头**判定，见 _has_subject_kw），不是表头。

    ★ `skip_bands` 是要**整行跳过**的网格行带（通常是合计行）。
      合计行的专业名格是空的，本来就不会出现在这里；
      但显式跳过能保证「专业行 ↔ 数字格」两边带的集合一致。
    """
    _HDR = ("招生专业", "专业名称", "计划数", "招生计划", "类中所含",
            "（类）名称", "类名称", "名称", "学费", "选考科目")
    x_lim = 120.0 if x_max is None else min(float(x_max), 120.0)
    # ★★ 专业名必须落在**专业名列**里，不能用全局 x_lim 兜：
    #   浙江警察学院的「批次」列（x 0..35）竖排合并了「普通类提前」，
    #   它的框 x 起点 < 120，会被 x_lim 放进来，
    #   然后与本带真正的专业名拼成「通类提前警务指挥与战术」——
    #   名字被污染，匹配不到任何专业。
    #   列是**结构**，x_lim 是**启发式**；有列就用列。
    name_col = _name_col_of(path, ocr)

    def _collect(ncol: tuple[int, int] | None) -> list[tuple[int, int, str, float]]:
        got: list[tuple[int, int, str, float]] = []
        for box, txt, _ in (ocr(str(path))[0] or []):
            t = re.sub(r"\s+", "", txt)
            if not re.search(r"[\u4e00-\u9fa5]", t):
                continue
            xs = [p[0] for p in box]
            if not _name_col_gate_ok(min(xs), max(xs), ncol, x_lim):
                continue
            # OCR 偶尔把「专业名 + 科目文字」并成一个框 → 先截断
            t = _trim_major_text(t)
            t = _norm_brackets(t)
            if not t or _has_subject_kw(t) or any(k in t for k in _HDR):
                continue
            # ★ 表头词 / 说明句 / 纯数字：都不是专业名。
            #   浙江警察学院的地市·人数·总计·「注：…共招生1050人…」
            #   长度和汉字数都跟真专业名一样，**靠长度筛不掉**，只能靠词表+句式。
            if _is_non_major(t):
                continue
            ys = [p[1] for p in box]
            got.append((min(ys), max(ys), t, max(xs)))
        return got

    boxes = _collect(name_col)
    if not boxes and name_col is None:
        # 兜底：表没有竖线时 find_columns 为空，x_lim=120 会把居中表格的
        # 专业名列整列滤掉。用表头词的位置反推列区间再试一次。
        hdr_col = _name_col_from_header(ocr, path)
        if hdr_col is not None:
            retry = _collect(hdr_col)
            if retry:
                print(f"    表头锚点兜底：专业名列 {hdr_col} -> {len(retry)} 个候选",
                      flush=True)
                boxes = retry
    if not boxes:
        return []
    bands = _grid_bands(path)
    if not bands:
        return [(i, (y0 + y1) // 2, t, xr)
                for i, (y0, y1, t, xr) in enumerate(sorted(boxes))]
    # ① 文字行：带内片段合并
    text_rows: dict[int, list[tuple[int, int, str, float]]] = {}
    for y0, y1, t, xr in boxes:
        yc = (y0 + y1) // 2
        j = _band_of(bands, yc)
        if j is None:
            continue
        text_rows.setdefault(j, []).append((y0, y1, t, xr))
    # ①-b 找回「折行第二行里被检测器漏掉的末字」（坑 #72 的又一种）
    orphan = _orphan_char_by_band(ocr, path, x_lim)
    # ② 数字格：带 → 该带里的数字（按 y 排序）
    digit_rows: dict[int, list[int]] = {}
    for k, (dy0, dy1) in enumerate(_digit_cells(path)):
        j = _band_of(bands, (dy0 + dy1) // 2)
        if j is None:
            continue
        digit_rows.setdefault(j, []).append(k)
    # ③ 配对
    # ★★ 返回的序号是**网格行带序号**（j），不是「第几行」：
    #   数字格的序号（read_column_wide 保留的原始带号）与它同源，
    #   两者按带号配对才可靠。按「第几行」配对的话，
    #   只要有一格被 filter_bands 剔掉，后面全部错位。
    out: list[tuple[int, int, str, float]] = []
    for j in sorted(text_rows):
        if skip_bands and j in skip_bands:
            continue
        parts = sorted(text_rows[j])
        # 同一带内的片段合并成一个名字（折行的两段）
        name = "".join(t for _, _, t, _ in parts)
        # 合并后再平衡括号：折行时左右括号可能分在两段里
        if name.count("（") > name.count("）"):
            name += "）" * (name.count("（") - name.count("）"))
        y0 = min(a for a, _, _, _ in parts)
        y1 = max(b for _, b, _, _ in parts)
        xr = max(x for _, _, _, x in parts)
        # 孤儿末字：拼在名字**后面**（折行的下一行）
        if j in orphan:
            name += orphan[j][0]
            y1 = max(y1, y1)
        out.append((j, (y0 + y1) // 2, name, xr))
    return out


def _band_of(bands: list[tuple[int, int]], yc: int) -> int | None:
    """y 坐标落在哪个横线带里。

    ★ 表格**下方**的文字不属于任何带，必须返回 None。
      旧实现无条件 `return len(bands)-1`，于是表格后面的章节正文
      会被并进最后一个专业名：实测嘉兴南湖 2026 得到
      `土木工程一定特长;`（y=1349 的真专业 + y=1722 的正文片段）。
      留 50px 容差是为了容忍 OCR 框坐标相对横线的正常抖动。
    """
    for j, (b0, b1) in enumerate(bands):
        if b0 <= yc <= b1:
            return j
    # 表格上方的文字（标题/表头紧贴上沿）归到第一个带
    for j, (b0, b1) in enumerate(bands):
        if yc < b0:
            return j
    # 表格下方：只有紧贴下沿（≤50px）才算表格内
    if bands and yc - bands[-1][1] <= 50:
        return len(bands) - 1
    return None


def _digit_cells(path: Path) -> list[tuple[int, int]]:
    """计划数列里**有数字的格子**的 y 范围 [(y0, y1), ...]。

    这是「一个专业一个数字」的刻度。表头带（字迹特宽）与空带都排除。

    ★ 判据用**墨迹包围盒**，不是网格行带：
      网格行带是按横线切的，而横线画的是「文字行」不是「数据行」，
      一个数据行的名字可能跨两个文字行（杭电 2024：数字 5 在带
      (53,167) 里，但这一带其实横跨了「理工类实验班」和「经管类实验班」
      两个专业）。用网格带会把两个数字合进一格。
      墨迹包围盒则精确对应「一个数字」。
    """
    import numpy as np
    from PIL import Image
    import plan_digit_reader as pdr
    try:
        im = Image.open(path).convert("L")
    except Exception:
        return []
    dark = np.array(im) < 160
    rows = pdr.find_rows(im, dark)
    cols = pdr.find_columns(im, dark)
    if not rows or not cols:
        return []
    # 找最右边的列（计划数列通常是最后一列）
    col = cols[-1]
    out: list[tuple[int, int]] = []
    widths: list[int] = []
    for y0, y1 in rows:
        g = pdr.cell_glyph(im, (col[0], y0, col[1], y1))
        if g is None:
            continue
        w = int(g.shape[1])
        widths.append(w)
        # cell_glyph 已裁到墨迹包围盒，故其高就是墨迹高
        out.append((y0, y0 + int(g.shape[0])))
    if not out:
        return []
    ws = sorted(widths)
    med = ws[len(ws) // 2]
    lim = max(med * 2.2, med + 24)
    return [(a, b) for (a, b), w in zip(out, widths) if w <= lim]


def _grid_bands(path: Path) -> list[tuple[int, int]]:
    """表格的横线行带 [(y0, y1), ...]。

    ★ 与 digit_column_read 用的是**同一个** find_rows 结果，
      这样「专业行序号」与「数字行序号」才在同一套坐标系里。
    """
    import numpy as np
    from PIL import Image
    import plan_digit_reader as pdr
    try:
        im = Image.open(path).convert("L")
    except Exception:
        return []
    return pdr.find_rows(im, np.array(im) < 160)


def parse_major_plan_rows(rows: list[list[str]]) -> list[dict]:
    """简表兜底：专业名（可能被 OCR 拆两格）→ 计划数 → 选考科目。

    浙江海洋大学三位一体计划图的表头被 OCR 切成「招生计 | 划数」，
    plan_ocr._detect_header 的计划数列识别器认不出来，整表会静默漏掉。
    这里只认「专业名在前、紧随一个 1–3 位整数」的强结构，不猜外省表。

    ★ 专业名被 OCR 折行拆成两格时必须**合并**（杭电 2024：
      `电子信息类（电子`+`信息学院）`、`电气工程及其自动`+`自动化`、
      `机械设计制造及其牛`+`自动化`、`电子信息类（通信`+`学院）`、
      `光电信息科学与工`+`程` 等）。
      不合并就会把「32 个专业」变成 34 行，与数字列整体错位。
      合并判据（全部满足）：
        a) 本行**没有**计划数（折行的上半段不会有数字）；
        b) 本行首格是专业名片段（纯中文/字母/括号，无数字）；
        c) 下一行首格**也是**专业名片段，且该行有计划数或科目列；
        d) 本行不含科目关键词（`物理/化学/选考/不提` 等）——
           科目列折行（`物理，化学（2门科目考` + `生均须选考方可报考)`）
           也要合并，但那是另一列，合并专业名时不能碰它。
    """
    hdr = None
    for i, cells in enumerate(rows[:6]):
        joined = re.sub(r"\s+", "", "".join(cells))
        if ("专业" in joined or "招生专业" in joined) and (
                "计划" in joined or "划数" in joined or "人数" in joined):
            hdr = i
            break
    if hdr is None:
        return []
    body = rows[hdr + 1:]
    # ① 先把每行拆成 (专业名片段, 计划数, 科目)
    parsed: list[dict] = []
    for cells in body:
        if not cells:
            continue
        parts = [re.sub(r"\s+", "", x) for x in cells if x and x.strip()]
        if not parts or parts[0].startswith(("注：", "注:", "1.", "2.")):
            continue
        major_parts: list[str] = []
        plan = None
        for p in parts:
            if re.fullmatch(r"\d{1,3}", p):
                plan = int(p)
                break
            if re.search(r"[\u4e00-\u9fa5]", p) and len(p) <= 60:
                # ★ 遇到科目列文字就停：科目列在专业名右边，
                #   OCR 的行内格序是 [专业名…, 科目…, 类中所含…, 计划数]，
                #   但杭电这种跨行折断的表里次序会乱，
                #   所以必须靠**内容**判断而不是位置。
                if _has_subject_kw(p):
                    break
                major_parts.append(p)
            else:
                break
        major = "".join(major_parts)
        rest = parts[len(major_parts) + 1:]
        subj = next((x for x in rest if any(k in x for k in
                     ("物理", "化学", "历史", "政治", "不提科目", "不限", "生物", "技术"))), None)
        parsed.append({"major_name": major, "plan_count": plan,
                       "duration": None, "tuition": None, "subject_req": subj,
                       "remark": None, "category": None, "_parts": parts})
    # ② 合并折行片段
    #    ★ 判据必须够严，否则会**链式合并**成一行（杭电 2024 里
    #      「理工类实验班」后面 20 行都没有数字，一旦放宽就会全部并成一坨）。
    #    这里要求：当前行没数字 **且** 下一行**有数字**，
    #    且两行都像专业名片段，且当前行不含科目词。
    #    「下一行有数字」这一条把链式合并掐断——每个专业最多吸收一行。
    merged: list[dict] = []
    for i, cur in enumerate(parsed):
        if merged:
            prev = merged[-1]
            nxt_has_num = (i + 1 < len(parsed)
                           and parsed[i + 1].get("plan_count") is not None)
            if (prev.get("plan_count") is None
                    and prev.get("major_name")
                    and _is_major_fragment(prev["major_name"])
                    and cur.get("major_name")
                    and _is_major_fragment(cur["major_name"])
                    and not _has_subject_kw(prev["major_name"])
                    and not _has_subject_kw(cur["major_name"])
                    and nxt_has_num):
                prev["major_name"] = prev["major_name"] + cur["major_name"]
                if prev.get("subject_req") is None and cur.get("subject_req"):
                    prev["subject_req"] = cur["subject_req"]
                continue
        merged.append(cur)
    out: list[dict] = []
    for x in merged:
        major = re.sub(r"\s+", "", x.get("major_name") or "")
        count = x.get("plan_count")
        if not major or len(major) < 2:
            continue
        if any(k in major for k in ("合计", "小计", "总计", "专业名称", "招生专业", "就读校区")):
            continue
        if not re.match(r"^[\u4e00-\u9fa5A-Za-z()（）·\-]+$", major):
            continue
        # 杭电型：专业名 → 选考科目（长文本）→ … → 计划数。
        # 计划数落在行尾，前面的科目文字会让「遇到非数字就停」的走法漏数，
        # 于是整行被丢（450 只抽到 250）。补一条：取行内最后一个 1–3 位整数。
        if count is None:
            tail_nums = [int(t) for t in x.get("_parts", [])
                         if re.fullmatch(r"\d{1,3}", t)]
            if tail_nums:
                count = tail_nums[-1]
                x["plan_count"] = count
        out.append({"major_name": major, "plan_count": count,
                    "duration": None, "tuition": None, "subject_req": x.get("subject_req"),
                    "remark": None, "category": None})
    # 少于 4 行基本是误命中（表头/注释被切成两格），
    # 不能让它抢在通用解析器之前返回，否则整校从 13 行塌成 2 行。
    return out if len(out) >= 4 else []


def parse_city_matrix(rows: list[list[str]]) -> list[dict]:
    """浙江警察学院：按「地市 | 总计 | 杭州 | …」矩阵取「总计」列为浙江计划。

    表头/汇总行里的 1050 不是专业计划；只有行首出现真实专业名的行才落库。
    同一专业可能在「普通类提前」合并格里右移一列，故在行内找专业名锚点。
    """
    header = None
    for i, cells in enumerate(rows[:6]):
        j = re.sub(r"\s+", "", "".join(cells))
        if "地市" in j and "总计" in j:
            header = i
            break
    if header is None:
        return []
    major_re = re.compile(r"^[\u4e00-\u9fa5A-Za-z()（）·\-]{2,40}$")
    skip = ("地市", "总计", "人数", "批次", "合计", "小计", "普通类提前")
    out: list[dict] = []
    for cells in rows[header + 1:]:
        if not cells:
            continue
        parts = [re.sub(r"\s+", "", x) for x in cells if x and x.strip()]
        if not parts or parts[0].startswith(("注：", "注:")):
            continue
        # 专业名锚点：第一个非纯数字、非表头词的中文格
        mi = None
        for i, p in enumerate(parts):
            if re.fullmatch(r"\d{1,4}", p) or p in skip:
                continue
            if major_re.match(p):
                mi = i
                break
        if mi is None:
            continue
        # 括号方向行（如「（智能交通方向）」在前）与下一格专业名合并
        major = parts[mi]
        if major.startswith("（") or major.startswith("("):
            nxt = next((parts[j] for j in range(mi + 1, len(parts))
                        if major_re.match(parts[j]) and not parts[j].startswith(("（", "("))), None)
            if nxt:
                major = nxt + major
                mi = parts.index(nxt)
        if major in skip or any(k in major for k in ("注", "总共", "全省统一")):
            continue
        rest = parts[mi + 1:]
        nums = [int(x) for x in rest if re.fullmatch(r"\d{1,4}", x)]
        # 总计列是专业名后的第一个数字；后面是分市计划
        if not nums:
            continue
        plan = nums[0]
        if plan <= 0 or plan > 2000:
            continue
        out.append({"major_name": major, "plan_count": plan, "duration": None,
                    "tuition": None, "subject_req": None, "remark": "全省总计列",
                    "category": None})
    return out if len(out) >= 5 else []


def parse_pdf_text_plan(pdf_path: Path) -> list[dict]:
    """PDF 有文本层时直接读文字，比渲染+OCR 更准（湖州学院、温州大学）。

    两种表式：
    ① 紧贴数字（湖州学院）：专业名 / 数字 / 选考科目，三行一组；
    ② 学制锚点（温州大学 2025/2026）：专业名 / [学费] / 学制 / 选考科目 / 数字，
       4~5 行一组，数字前一行是选考科目而非专业名，必须跨行往前找专业名。
    ① 优先（零回归风险），仅当它一条都解析不出时再退到 ②。
    """
    try:
        import fitz
        doc = fitz.open(pdf_path)
        text = "\n".join(p.get_text() for p in doc)
        doc.close()
    except Exception:
        return []
    lines = [re.sub(r"\s+", "", x) for x in text.splitlines() if x.strip()]

    # ① 紧贴数字（原逻辑，湖州学院）
    start = None
    for i, line in enumerate(lines):
        if line == "招生专业" and any("招生计划" in x for x in lines[i + 1:i + 4]):
            start = i
            break
    out: list[dict] = []
    if start is not None:
        i = start + 1
        forbidden = ("招生专业", "招生计划", "选考科目", "备注", "学制", "学费")
        while i < len(lines):
            line = lines[i]
            if re.match(r"^第[一二三四五六七八九十百]+条", line):
                break
            prev = lines[i - 1] if i > 0 else ""
            if re.fullmatch(r"\d{1,3}", line) and \
                    re.match(r"^[\u4e00-\u9fa5A-Za-z()（）·\-]{2,60}$", prev) and \
                    not any(k in prev for k in forbidden):
                subj = ""
                if i + 1 < len(lines) and any(k in lines[i + 1] for k in
                                              ("物理", "化学", "历史", "政治", "不提科目", "不限")):
                    subj = lines[i + 1]
                out.append({"major_name": prev, "plan_count": int(line),
                            "duration": None, "tuition": None, "subject_req": subj or None,
                            "remark": None, "category": None})
            i += 1
    if out:
        return out

    # ② 学制锚点（温州大学）。要求表头出现「招生专业」才启用，防止正文里
    #   「四年」等叙述被误当学制。以「X年」行定位一行专业，学费行可选，
    #   专业名可跨行（如「机械工程（卓工超豪示范」+「班）」）需向前拼接。
    if not any("招生专业" in x for x in lines):
        return []
    DUR = {"四年", "五年", "三年", "二年", "两年", "六年"}
    STOP = {"报考", "类别", "组别", "数", "计划", "招生专业", "学制", "选考科目",
            "学费", "师范", "类", "非师", "范类", "组", "类1", "类2", "类3",
            "（元/年）", "合计"}
    SUBJ_KW = ("物理", "化学", "历史", "政治", "地理", "生物", "不提", "不限", "技术")

    def _isnum(s: str) -> bool:
        return bool(re.fullmatch(r"\d{1,3}", s))

    i = 0
    while i < len(lines):
        line = lines[i]
        if line in DUR:
            fee = lines[i - 1] if i > 0 and re.fullmatch(r"\d{4}", lines[i - 1]) else None
            j = i - (2 if fee else 1)
            name: list[str] = []
            while (j >= 0 and not _isnum(lines[j]) and lines[j] not in DUR
                   and "科目" not in lines[j] and "合计" not in lines[j]
                   and lines[j] not in STOP):
                name.insert(0, lines[j])
                j -= 1
            subj = lines[i + 1] if i + 1 < len(lines) else ""
            cnt = lines[i + 2] if i + 2 < len(lines) and _isnum(lines[i + 2]) else None
            if name and cnt:
                out.append({"major_name": "".join(name), "plan_count": int(cnt),
                            "duration": line, "tuition": fee,
                            "subject_req": subj if any(k in subj for k in SUBJ_KW) else None,
                            "remark": None, "category": None})
            i += 3
        elif "合计" in line:
            i += 2
        else:
            i += 1
    return out


_TOTAL_PATS = (
    r"总计划数(?:为)?\s*(\d{2,5})\s*[名人]",
    r"招生(?:总)?计划数(?:为)?\s*(\d{2,5})\s*[名人]",
    r"招生计划(?:总数|总人数)(?:为)?\s*(\d{2,5})\s*[名人]",
    r"招收\s*(\d{2,5})\s*[名人]",
    r"共(?:计划)?招生\s*(\d{2,5})\s*人",
    r"计划招收\s*(\d{2,5})\s*[名人]",
    # ★「招生计划为 1050 人」：前面带「面向浙江籍生源」等修饰语，
    #   旧模式要求「招生计划」后面直接跟数字（只允许「总数/总人数」），
    #   于是浙江警察学院 3 个年度的官方总量全部漏掉 → 对账闸门退化成
    #   「非空即通过」，等于没有闸门。
    #   同理「通过『三位一体』综合评价招生 110 人」也漏（浙江海洋大学 3 年）。
    r"招生计划(?:为|是)\s*(\d{2,5})\s*[名人]",
    r"(?:通过|经)?[“\"']?三位一体[”\"']?(?:综合评价)?(?:招生|录取)"
    r"\s*(\d{2,5})\s*[名人]",
    r"综合评价招生\s*(\d{2,5})\s*[名人]",
    # ★ 2026-12-10 补：两种常见变体，漏掉会让对账闸门退化成「非空即通过」。
    #   浙江工商「学校面向浙江省计划招生360名」
    #   温州医科「综合评价招生计划 200 人」
    r"计划招生\s*(\d{2,5})\s*[名人]",
    r"综合评价招生计划\s*(\d{2,5})\s*[名人]",
)


def _join_split_digits(s: str) -> str:
    """把被空格拆开的数字接回去。

    有些高校的章程 HTML 用 `<span>4</span><span>1</span><span>0</span>`
    或带空格的字符拼出数字，渲染出来是「总计划数 4 1 0 名」。
    只在「数字 + 空白 + 数字」成对出现时合并，且最多合并 5 位，
    否则「2024 2025 学年」会被误接成 20242025。
    """
    def rep(m: re.Match) -> str:
        return m.group(1)
    return re.sub(r"(\d)\s+(?=\d)", rep, s)


def official_total(text: str) -> int | None:
    """从章程正文里找官方声明的招生总计划数；找不到返回 None。"""
    plain = re.sub(r"\s+", " ", H.unescape(re.sub(r"<[^>]+>", " ", text)))
    for pat in _TOTAL_PATS:
        m = re.search(pat, plain)
        if m:
            return int(m.group(1))
        # 再试一次「数字被空格拆开」的形态。
        joined = _join_split_digits(plain)
        m = re.search(pat, joined)
        if m:
            return int(m.group(1))
    return None


def total_from_ocr(ocr, pages: list) -> int | None:
    """正文是图片时，从 OCR 出来的文字里找官方总量。

    ★ 为什么必须做：`official_total()` 只读 HTML 文本，而博达（VSB）站
      把章程正文整段渲染成图片（`var vsb_pdf_image_data = [...]`），
      HTML 里一个字都没有 → `total=None` → `reconcile()` 退化成
      「非空即通过」：只要 OCR 读出任意几行就算成功，**缺半张表也发现不了**。
      章程第一页的图片上明明白白写着「总计划数为60名」，
      OCR 出来的字同样能喂给同一套正则，闸门就能恢复成真正的闸门。

    ★ 两种拼接都要试：OCR 按文字框切分，可能给成
      「总计划数」「为」「60」「名」四块，也可能给成一整块。
      用空格拼接时 `(?:为)?` 前面多一个空格就匹配不上，
      所以还要再用**无分隔**拼接试一次。
    """
    texts: list[str] = []
    for p in pages:
        try:
            boxes = ocr(str(p))[0] or []
        except Exception:
            continue
        texts += [str(b[1]) for b in boxes if len(b) > 1 and b[1]]
    if not texts:
        return None
    for joined in ("".join(texts), " ".join(texts)):
        t = official_total(joined)
        if t:
            return t
    return None


def reconcile(items: list[dict], total: int | None) -> tuple[bool, str]:
    """把抽到的分专业合计与官方总量对齐。

    这是本脚本唯一的正确性闸门：OCR 逐行读数时，
    「选考科目」跨行占位会让部分行的计划数落在别的单元格里被丢掉，
    合计会**静默偏小**（杭电 2024 只抽到 250/450）。
    偏小即判为不完整，宁可整源不落库，也不能把半张表当全表写进去。
    """
    got = sum(x["plan_count"] or 0 for x in items)
    if total is None:
        # 没有官方总量 ≠ 可以放行空结果。抽到 0 行或 0 人时闸门必须拒绝，
        # 否则「一张表都没读出来」会被记成成功（杭电 2026 就是这么漏过去的）。
        if not items or got <= 0:
            return False, (f"无官方总量且未抽到计划数"
                           f"（{len(items)} 行/{got} 人），判定抽取失败")
        return True, f"无官方总量，仅记录 {len(items)} 行/{got} 人"
    if got == total:
        return True, f"合计 {got} = 官方总量 {total}"
    if got > total:
        return False, f"合计 {got} > 官方总量 {total}（多半重复计入）"
    return False, f"合计 {got} < 官方总量 {total}（缺 {total - got} 人，判定抽取不完整）"


_PLAN_HDR_ALIASES = ("计划数", "招生计划", "招生人数", "人数", "计划人数",
                     "拟招人数", "招生计划数", "招生计划（人）", "计划人数",
                     # ★ 温州理工学院 2025 的表头就只有一个 2 字「计划」。
                     #   单字别名风险更高（备注里也可能出现），所以
                     #   locate_plan_column 选完列之后**必须**再过一遍
                     #   locate_plan_column_by_content 按内容复核；
                     #   复核不出数字列的源会被对账闸门整源拦下（安全失败）。
                     "计划")


def _header_candidates(boxes: list) -> list[tuple[tuple[int, int], str, int, int]]:
    """列出所有可能的表头文本（含竖排合并的结果）。

    返回 [(x区间, 文本, y0, y1), ...]。

    ★ 坑 #70 的变体：表头「招生计划」被 OCR 竖切成「招生」+「计划」
      两个框（杭电 2026：'招生' y=5..25 x=463..498，
      '计划' y=26..46 x=463..499，x 完全一致，是同一个格子里折行）。

    ★ 不能无差别地按几何粘连：
      同一列里上下相邻的**数据格**（'20'、'10'）几何关系和换行表头
      几乎一样（'计划' y=26..46 h=20 与 '20' y=59..84 h=25，gap=13），
      粘起来会得到 '招生计划20' 这种垃圾。
      所以策略是：**枚举** 1~3 段的竖排组合，全部交给上层用
      「必须精确命中已知表头词」来筛。几何只负责提供候选，不负责下结论。

    ★ y 区间只包含**表头文字本身**，不能包含同列的数据格，
      否则表头行带的剔除范围会覆盖整张表。
    """
    items = []
    for box, txt, *_ in boxes:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        t = re.sub(r"\s+", "", txt)
        # ★★ 表头候选里**不能有句子**：表头词最长 7 个字，句子不是表头。
        #   而且句子的框**特别宽**，一旦成为分列的锚点就会把整片表头吞进去：
        #   浙江海洋大学 2026 的脚注
        #   「注：每位考生只能选报其中一个专业，专业之间均不予兼报。」
        #   框宽 830px（x 236–1066），把「招生计」「划数」「选考科目要求」
        #   「学费参考」全并进同一个「列」，于是「招生计划数」永远配不成对。
        if len(t) > 30 or "。" in t or "；" in t:
            continue
        items.append({"x0": min(xs), "x1": max(xs), "y0": min(ys),
                      "y1": max(ys), "t": t})
    items.sort(key=lambda d: (d["x0"], d["y0"]))
    # ① 按 x 重叠分列（同一列 = 同一竖线区间）
    # ★★ 必须与**组的锚点（第一个成员）**比，不能与「组的包围盒」比：
    #   包围盒会随成员增多不断扩张，于是**链式吞并**——
    #   浙江海洋大学 2026 的表头本来 5 列互不相干
    #   （专业名称 77–207 / 招生计 296–396 / 选考科目要求 520–709 /
    #    学费参考 862–992 / 就读校区 1115–1239），
    #   一旦某个折行文字框很宽（'物理，化学（2门科目考生' x 433–799），
    #   包围盒被撑到 433–799，后面的格子就顺着它一路连起来，
    #   37 个框（含数据格）全挤进一个「列」，
    #   「招生计」+「划数」也就再也配不成对。
    #   用锚点比，宽度不参与传播，链式吞并被切断。
    cols: list[list[dict]] = []
    for it in items:
        for c in cols:
            ax0, ax1 = c[0]["x0"], c[0]["x1"]      # 锚点 = 组内第一个成员
            ov = min(ax1, it["x1"]) - max(ax0, it["x0"])
            narrow = min(ax1 - ax0, it["x1"] - it["x0"])
            if ov > 0 and ov / max(1, narrow) >= 0.5:
                c.append(it)
                break
        else:
            cols.append([it])
    out: list[tuple[tuple[int, int], str, int, int]] = []
    for c in cols:
        c.sort(key=lambda d: d["y0"])
        # 单段候选（表头本来就是一行的情况，如 2024/2025 的横排「招生计划」）
        for it in c:
            out.append(((it["x0"], it["x1"]), it["t"], it["y0"], it["y1"]))
        # 竖排组合（表头被折行切开的情况，如 2026 的「招生」+「计划」）
        for i in range(len(c)):
            for j in range(i + 1, min(i + 4, len(c))):
                seg = c[i:j + 1]
                # 段内必须是「紧邻且字高相当」的竖排（同格折行）
                ok = True
                for a, b in zip(seg, seg[1:]):
                    gap = b["y0"] - a["y1"]
                    ph = a["y1"] - a["y0"]
                    nh = b["y1"] - b["y0"]
                    if gap > 0.8 * max(ph, nh):
                        ok = False
                        break
                    # ★★ 还必须是**同一列**：x 区间要有实质重叠。
                    #   只看 y 相邻会把**并排**的表头格当成上下折行：
                    #   浙江海洋大学 2026 的「招生计」(296,396) 与
                    #   「学费参考」(862,992) 的 y 区间几乎相同（7–45 / 8–45），
                    #   y 判据认为「相邻」，于是拼出「招生计学费参考」
                    #   这种横跨 700px 的假表头；而真正要的
                    #   「招生计」+「划数」(308,383) 反而被淹没。
                    #   并排格子的 x 区间不重叠，加上这一条就分开了。
                    ovx = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"])
                    narrowx = min(a["x1"] - a["x0"], b["x1"] - b["x0"])
                    if ovx <= 0 or ovx / max(1, narrowx) < 0.5:
                        ok = False
                        break
                if not ok:
                    continue
                txt = "".join(x["t"] for x in seg)
                out.append(((min(x["x0"] for x in seg),
                             max(x["x1"] for x in seg)), txt,
                            min(x["y0"] for x in seg),
                            max(x["y1"] for x in seg)))
    return out


def locate_plan_column(ocr, path: Path
                       ) -> tuple[tuple[int, int], int, int, int] | None:
    """在本页表头里找出「计划数 / 招生计划」列。

    返回 ((x0, x1), 列序号, 表头y0, 表头y1) 或 None。

    ★ 为什么返回**列序号**而不只是 x 范围：
      一张章程的招生计划表常常跨好几页图片，只有第一页有表头。
      续页（如杭电 2026 第二页）没有「招生计划」四个字，
      单看本页永远定位不到计划列。
      但同一张表的所有页**列线位置几乎完全一致**
      （杭电 2026 两页实测：第 1 页 cols=[(0,133),(133,321),(321,450),
      (450,512),(512,595)]，第 2 页 cols=[(1,134),(134,322),(322,451),
      (451,513),(513,596)]，逐列偏差 ≤1px），
      所以用**列序号**跨页传递最稳，x 范围只用于校验。

    ★ 表头 y 区间用来**剔除表头行带**：
      杭电 2026 第一页的行带 0 就是表头（墨迹 36×31，含「招生」「计划」
      两行字），宽度 31px 与数字格中位数 13px 相差不到 2.2 倍，
      宽度过滤器留不住它。若不剔除，数字行数会多 1，
      与专业行数对不上（9 ≠ 10），整源就废了。

    表头别名：计划数 / 招生计划 / 招生人数 / 人数 / 计划人数。
    「学费」「元/年」这类列不能误判成计划列——按关键词精确匹配，不做包含。
    """
    import numpy as np
    from PIL import Image
    import plan_digit_reader as pdr
    try:
        im = Image.open(path).convert("L")
    except Exception:
        return None
    # ★ 先做**无 OCR** 的表格存在性预判：横线切不出 2 条行带就不是表格页。
    #   章程 PDF 常被拆成 8 页图，只有第 1 页有表，其余是纯文字段落；
    #   旧实现每页都先跑一次全图 OCR 才放弃，8 页就要 60+ 秒。
    #   行带检测是纯像素运算（毫秒级），放在 OCR 前面拦掉文字页。
    try:
        if len(pdr.find_rows(im, np.array(im) < 160)) < 2:
            return None
    except Exception:
        pass
    try:
        boxes = ocr(str(path))[0] or []
    except Exception:
        boxes = []
    if not boxes:
        return None
    merged = _header_candidates(boxes)
    hdr = None
    for (hx0, hx1), t, hy0, hy1 in merged:
        if t in _PLAN_HDR_ALIASES:
            # 精确命中，别名表是唯一的真值来源；
            # 含数字的候选（如 '招生计划20'）一律不认。
            hdr = (hx0, hx1, t, hy0, hy1)
            break
    if not hdr:
        return None
    dark = np.array(im) < 160
    cols = pdr.find_columns(im, dark)
    if not cols:
        # ★ 无竖线的表（只有横线、靠留白分列）：find_columns 返回空。
        #   表头词自身就在计划列正上方，直接把它当列返回；
        #   列序号给 -1 表示「本页没有列线体系」，跨页传递时靠 x 范围校验。
        #   实测嘉兴南湖学院 2026 卡在这里：表头「招生计划」x=487–609 可读，
        #   但因为没有竖线，整源被判成 no_plan_table。
        print(f"    plan_col 表头「{hdr[2]}」→ 无竖线，用表头 x="
              f"({hdr[0]}, {hdr[1]}) 当列", flush=True)
        return (hdr[0], hdr[1]), -1, hdr[3], hdr[4]
    best, bestov, besti = None, 0, -1
    for i, (cx0, cx1) in enumerate(cols):
        ov = min(cx1, hdr[1]) - max(cx0, hdr[0])
        if ov > bestov:
            bestov, best, besti = ov, (cx0, cx1), i
    if best is None or bestov <= 0:
        return None
    print(f"    plan_col 表头「{hdr[2]}」→ 列#{besti} x={best} "
          f"hdr_y={hdr[3]}..{hdr[4]}", flush=True)
    return best, besti, hdr[3], hdr[4]


def _column_digits(boxes: list, col: tuple[int, int],
                   rows: list[tuple[int, int]],
                   skip: set[int] | None = None) -> list[tuple[int, str]]:
    """用整图 OCR 读出**某一列**里每行的数字（严格列内，不许越界）。

    ★ 与 digit_column_read 里的 ±40px 容差**故意不同**：
      那里的容差是为了兜住「检测框略微越出列线」的情况，
      但在窄表上会伸进**邻列**（浙江警察学院：列 (35,181) 的
      ±40 窗口一直到 x=221，正好够到计划列 (181,222)），
      于是标签来自邻列、像素来自本列 → 模板自证循环（见 _verify_column）。
      这里**必须严格列内**：只有框的中心落在本列才算这一列的读数。

    返回 [(行带序号, 文本), ...]。
    """
    out = []
    for box, txt, _ in boxes:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cx = (min(xs) + max(xs)) / 2
        t = re.sub(r"\s+", "", txt)
        if not (col[0] <= cx <= col[1]):
            continue
        if not re.fullmatch(r"\d{1,4}", t):
            continue
        yc = (min(ys) + max(ys)) / 2
        for i, (y0, y1) in enumerate(rows):
            if skip and i in skip:
                continue
            if y0 - 2 <= yc <= y1 + 2:
                out.append((i, t))
                break
    return out


def find_aggregate_bands(im, rows: list[tuple[int, int]],
                         name_col: tuple[int, int],
                         plan_col: tuple[int, int],
                         boxes: list | None = None) -> set[int]:
    """找出「**有计划数、但专业名列里没有任何文字**」的行带 —— 那是**合计行**。

    ★ 为什么必须先剔掉合计行：
      浙江警察学院的表里，「总计 1050」的**标签**和**数值**落在
      **不同的行带**（标签跨带 2-3 垂直居中，数值在带 3）。
      它装的是**全表合计**，不是某个专业的计划。
      若当成专业行落库，合计会变成 1050 + 1050 = 2100，
      对账闸门直接拒；而按位置配对时，
      合计行还会把后面所有专业**整体错位一格**。

    ★★ 判据必须是「**这一带里没有专业名文字**」，不能用「名字格墨迹为空」：
      合计标签「总计」是**垂直居中**的合并单元格，它的墨迹会**溢出**到
      数值所在的那一带（实测 2025 带3 名字格墨迹在 y 0..5，
      是「总计」两字的**底边残影**）。用「墨迹为空」判，
      残影会让它看起来「有名字」，合计行漏剔，合计直接翻倍。

      「这一带有没有专业名文字」是**结构**判据：
      分专业计划表里**每个专业行都必然有专业名文字**，
      合计行没有——这是表的定义，不是启发式。

    ★ 误剔的风险由对账闸门兜底：万一 OCR 漏认了某个专业名导致误剔，
      专业行集合与数字行集合就对不上，column_repair 直接跳过、
      该源落 0 行（**安全失败**），绝不落错数据。
    """
    import plan_digit_reader as pdr
    agg: set[int] = set()
    # 每带里「专业名列」的文字（按框中心判定，与 major_rows_by_grid 同口径）
    has_name: set[int] = set()
    for box, txt, _ in (boxes or []):
        t = re.sub(r"\s+", "", txt)
        if not re.search(r"[\u4e00-\u9fa5]", t):
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cx = (min(xs) + max(xs)) / 2.0
        cy = (min(ys) + max(ys)) / 2.0
        if not (name_col[0] - 2 <= cx <= name_col[1] + 2):
            continue
        for i, (y0, y1) in enumerate(rows):
            if y0 <= cy <= y1:
                has_name.add(i)
                break
    for i, (y0, y1) in enumerate(rows):
        pg = pdr.cell_glyph(im, (plan_col[0], y0, plan_col[1], y1))
        if pg is None:
            continue          # 计划格是空的 → 这一行本来就没有计划数
        if i not in has_name:
            agg.add(i)        # 有数没名 → 合计行
    return agg


def _col_overlap(x0: float, x1: float, cols: list[tuple[int, int]]) -> int:
    """一个 x 区间与哪一列**重叠最多**（返回列序号，-1 = 都不重叠）。

    ★ 为什么用「重叠」而不是「中心点」：
      中心点判据在**合并单元格**上会错位——一个长专业名
      （「交通管理工程（智能交通方向）」x=53..162）跨在两列上时，
      中心点可能落进右邻列，于是名字被算到别的列里去。
      重叠最多才是「这个框主要画在哪列里」的正确问法。
    """
    best, bo = -1, 0
    for i, (a0, a1) in enumerate(cols):
        ov = min(x1, a1) - max(x0, a0)
        if ov > bo:
            bo, best = ov, i
    return best


def find_name_column_index(boxes: list, cols: list[tuple[int, int]],
                            x_lim: float | None = None) -> int | None:
    """找出**专业名列**的网格列序号。

    ★ 为什么要按**列序号**而不是文字框右沿：
      专业名是汉字，框的右沿随名字长短浮动（浙江警察学院 2025：
      治安学 x=133、经济犯罪侦查 x=153、交通管理工程 x=162），
      而专业名列的**列右界**是固定的 x=181。
      用文字框右沿当界，下一列候选就会算错——
      曾经因此把「温州」分市列（x=416）选成计划列。

    ★ 判据：这一列里装的是**像专业名的汉字**。
      不能只数「汉字最多的列」——杭电 2024 的「选考科目要求」列
      汉字框最多（40 个），但那不是专业名列。
      要先按 _is_non_major / _has_subject_kw 把表头、科目、说明句剔掉，
      再看谁的**有效专业名**最多。

    ★ 也不能只看「最左边的汉字列」：
      浙江警察学院的「批次」列在左边（普通类提前 / 通类提前），
      它的字比专业名列少，但判据是**有效专业名**个数，不是位置。

    ★★ 不能再用「x 起点 < 120」这种硬上限（原实现）：
      温州理工学院 2025 的专业名在 x=196 起（前面还有「报考组别」列），
      整列被 120 的上限挡掉 → 选中了「报考组别」列 → 专业名一个都没认到。
      **任何带前置组别/序号列的宽表都会踩**，而这类表在招生计划里很常见。
      改为：不设 x 上限，靠 `_has_subject_kw` / `_is_non_major` / 长度
      把科目列、表头、说明句剔掉，再在**得分达到最高分 60% 的列里取最左**——
      「最左」是为了在专业名列与右侧长文本列（如「就读校区」说明）打平时
      仍然选专业名列。

    返回列序号或 None。
    """
    if not cols:
        return None
    score: dict[int, int] = {}
    for box, txt, _ in boxes:
        t = re.sub(r"\s+", "", txt)
        if not re.search(r"[\u4e00-\u9fa5]", t):
            continue
        xs = [p[0] for p in box]
        if x_lim is not None and min(xs) >= x_lim:
            continue
        t = _trim_major_text(t)
        t = _norm_brackets(t)
        if not t or _has_subject_kw(t) or _is_non_major(t):
            continue
        if len(t) > 40:
            continue
        ci = _col_overlap(min(xs), max(xs), cols)
        if ci < 0:
            continue
        score[ci] = score.get(ci, 0) + 1
    if not score:
        return None
    best = max(score.values())
    # 得分达到最高分 60% 的列里取**最左**：避免右侧长说明列以微弱优势胜出
    cands = [ci for ci, sc in score.items() if sc >= best * 0.6]
    return min(cands)


def locate_plan_column_by_content(ocr, path: Path, boxes: list,
                                  rows: list[tuple[int, int]],
                                  cols: list[tuple[int, int]],
                                  name_col_idx: int | None = None,
                                  ) -> tuple[tuple[int, int], int] | None:
    """**按内容**挑出计划数列（不看表头文字）。

    ★ 为什么必须有这条兜底：
      浙江警察学院的表头是**合并单元格**——「地市」和「人数」
      竖着排在**专业名列**里（列 x=(35,181)），而真正的计划数在
      它**右邻**的「总计」列（列 x=(181,222)）。
      locate_plan_column 按「表头文字与列线重叠最大」选中列 (35,181)，
      那是**专业名列**——它的数据格里装的是汉字不是数字。
      于是「专业行 2 ≠ 数字行 13」，整源对不上。

    ★ 唯一可靠的判据是**这一列的数据格里装的是不是数字**：
      - 数字格的墨迹**窄**（等宽数字，通常 ≤ 40px）且**每行都有**；
      - 专业名格里装的是汉字，墨迹**宽**（10+ 汉字 → 100+ px）。
      实测浙江警察学院 2025：列#1 墨迹宽 42–146px 且行行不同，
      列#2 墨迹宽 14–31px 且行行都是数字。

    ★ 选**紧邻专业名列右边的那一列**（不是「数字最多的列」，
      也不是「最左的数字列」）：
      - 「数字最多的列」会选中学费列：杭电 2026 的「招生计划 | 学费」
        两列都是数字，学费列每个专业都有（6000/6900），数量更多，
        但那是**学杂费不是计划数**。
      - 「最左的数字列」会选错：警察学院的「总计|男|女|杭州男|…」
        每一列都是数字列，计划数在**总计**列，但那一列不是最左的数字列
        （序号/批次列也在左边）。
      正确判据：**专业名列右边第一列**，且该列数据格装的是数字。

    ★★ `name_col_idx` 必须是**专业名列的列序号**（网格列），
      不能是「专业名文字框的右沿 x」：
      浙江警察学院的专业名文字框右沿在 x=154–162（随名字长短浮动），
      而专业名列的**列右界**在 x=181。用文字框右沿当界，
      下一列（x≥152）的候选就变成了 (35,181) 专业名列自己，
      再往右又会跳到「温州」等分市列（x=416 起）——
      实测选中了 col#17 x=(674,707)（温州列），整源直接对不上。
      用**列序号**就没有这个问题：专业名列是 col#1，其右邻是 col#2。

    返回 ((x0, x1), 列序号) 或 None。
    """
    import numpy as np
    from PIL import Image
    import plan_digit_reader as pdr
    try:
        im = Image.open(path).convert("L")
    except Exception:
        return None
    if not rows or not cols:
        return None
    numeric: list[tuple[int, int, int]] = []   # (列序号, x0, 数字格数)
    for ci, (x0, x1) in enumerate(cols):
        digits = _column_digits(boxes, (x0, x1), rows)
        if len(digits) < 3:
            continue
        # 数字格必须是**窄**墨迹（汉字格会宽很多）
        ok = 0
        for bi, _t in digits:
            y0, y1 = rows[bi]
            g = pdr.cell_glyph(im, (x0, y0, x1, y1))
            if g is None:
                continue
            if int(g.shape[1]) <= 40:
                ok += 1
        if ok < 3:
            continue
        numeric.append((ci, x0, ok))
    if not numeric:
        return None
    if name_col_idx is not None and 0 <= name_col_idx < len(cols):
        # 紧邻专业名列右边的第一列（按**列序号**取，不是按 x 猜）
        want = name_col_idx + 1
        for ci, x0, ok in numeric:
            if ci == want:
                x1 = cols[ci][1]
                print(f"    plan_col 按内容 → 列#{ci} x={(x0, x1)}"
                      f"（数字格 {ok} 个，紧邻专业名列 col#{name_col_idx}）",
                      flush=True)
                return (x0, x1), ci
        # 专业名列右邻那一列不是数字列 → 这一列**没有**计划数，
        # 不能退回去选别的列（那只会选到学杂费列或分市列）。
        print(f"    plan_col 按内容 → 专业名列 col#{name_col_idx} 的右邻"
              f" col#{want} 不是数字列，无可用计划列", flush=True)
        return None
    # 没有专业名列信息时的兜底：取最左的数字列
    ci, x0, ok = min(numeric, key=lambda c: c[1])
    x1 = cols[ci][1]
    print(f"    plan_col 按内容 → 列#{ci} x={(x0, x1)}"
          f"（数字格 {ok} 个）", flush=True)
    return (x0, x1), ci



def digit_column_read(ocr, path: Path, total: int | None = None,
                      plan_col: tuple[int, int] | None = None,
                      plan_col_idx: int | None = None,
                      use_total: bool = True,
                      hdr_y: tuple[int, int] | None = None,
                      widths_out: list | None = None,
                      name_col: tuple[int, int] | None = None,
                      only_bands: set[int] | None = None
                      ) -> tuple[list[tuple[int, str | None, float]], int, float]:
    """用字形模板匹配读「计划数」列。

    返回 (逐行读数, 列左边界, 行高)。
    逐行读数是 [(网格行带序号, 值或 None, 分数), ...]——
    **行带序号是权威的对齐依据**（见 column_repair）。

    RapidOCR 检测器在窄列小数字上会漏（杭电 2024：31 个数字只认出 19 个，
    合计 250，官方总量 450）。这里改用网格切行 + 字形模板匹配。
    模板未覆盖的数字（如从没被 OCR 认出的「5」）用官方总量解出唯一值。
    分数低于阈值的行返回 None 值，由对账闸门整源拦下。
    列左边界供调用方界定「专业名列」的右界。

    ★ `name_col` 是专业名列的 x 范围，用来识别**合计行带**
      （有计划数但专业名格为空的那一行，见 find_aggregate_bands）。
    """
    import numpy as np
    from PIL import Image
    import plan_digit_reader as pdr
    try:
        im = Image.open(path).convert("L")
    except Exception:
        return [], 0, 0.0
    try:
        boxes = ocr(str(path))[0] or []
    except Exception:
        boxes = []
    hb = None
    if plan_col is None:
        # 表头定位统一走 locate_plan_column：它认得「招生」+「计划」
        # 这种被竖切开的表头（坑 #70 变体），旧的正则匹配认不出。
        loc = locate_plan_column(ocr, path)
        if not loc:
            return [], 0, 0.0
        hb = loc[0]
        if hdr_y is None and loc[2] >= 0:
            hdr_y = (loc[2], loc[3])
    else:
        hb = plan_col
    dark = np.array(im) < 160
    cols = pdr.find_columns(im, dark)
    rows = pdr.find_rows(im, dark)
    if not rows:
        return [], 0, 0.0
    if not cols:
        # ★ 无竖线的表：博达站导出的章程图常常只有横线，靠留白分列。
        #   `find_columns` 返回空，旧实现直接放弃 → 整源判成「无计划表」。
        #   实测嘉兴南湖学院 2026：表头「招生计划」x=487–609 清晰可读，
        #   横线也能检出，唯独没有竖线。
        #   此时用表头给的 x 范围当**唯一列**即可——表头词就在计划列正上方。
        if hb is None:
            return [], 0, 0.0
        cols = [hb]
        plan_col_idx = 0
    # 与表头 x 区间重叠最多的列。
    # ★ 续页：表头给了「列序号」但本页没有表头文字，此时直接按序号取列，
    #   并用首页得到的 x 范围做容差校验（同一张表列线偏差 ≤1px）。
    if plan_col is not None and plan_col_idx is not None:
        if 0 <= plan_col_idx < len(cols):
            best = cols[plan_col_idx]
        else:
            return [], 0, 0.0
    else:
        best, bestov = None, 0
        for cx0, cx1 in cols:
            ov = min(cx1, hb[1]) - max(cx0, hb[0])
            if ov > bestov:
                bestov, best = ov, (cx0, cx1)
        if best is None:
            return [], 0, 0.0
    # 整图 OCR 认出的该列数字（y 中心 → 值），作为模板来源
    # ★★ 容差必须**收紧到列内**，不能是 ±40px：
    #   ±40px 是为了兜住「检测框略微越出列线」，但在窄表上会伸进**邻列**
    #   （浙江警察学院 2025：专业名列 x=(35,181) 的 ±40 窗口一直到 x=221，
    #   正好够到计划列 (181,222)）。于是模板的**标签来自邻列**、
    #   **像素来自本列**——这正是「自证循环」的成因：
    #   OCR 把 90 读成 06 时，该格对「06」模板的相关系数仍然是 1.000，
    #   模板永远匹配自己，**没有任何验证能力**。
    #   收严到列内后，标签与像素同源，自证循环被切断，
    #   再由 reread_by_cross_validation 用**其它格**的字形做独立验证。
    ocr_rows: dict[int, str] = {}
    for box, txt, _ in boxes:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cx = (min(xs) + max(xs)) / 2
        t = re.sub(r"\s+", "", txt)
        if best[0] <= cx <= best[1] and re.fullmatch(r"\d{1,3}", t):
            ocr_rows[int((min(ys) + max(ys)) / 2)] = t
    tpl = pdr.build_templates_from_ocr(im, best, rows, ocr_rows)
    if not tpl.tpl:
        return [], best[0], 0.0
    # ★ 剔除**表头行带**（在编号之前跳，序号才连续）：
    #   宽度过滤器留不住它——杭电 2026 表头带墨迹 31px，数字格中位数 13px，
    #   差不到 2.2 倍，判为「像数字格」；但它装的是「招生」「计划」两个汉字，
    #   不是数字。若不剔除，数字行比专业行多 1，整源就对不上。
    #
    #   ★★ 判据必须是「**表头文字的中心点落在哪个带，就只跳那个带**」，
    #   不能用「与表头 y 区间相交」：
    #     杭电 2024 的表头框 y=21..55 **跨过了行带边界 53**，
    #     相交判断会把下一个数据带 (53,167) 也跳掉（重叠 2px），
    #     数字行 32 → 30，与专业行数对不上，整源直接废掉。
    #     用中心点：表头中心 y=38 → band0 (15,53)，只跳这一带。
    skip: set[int] = set()
    if hdr_y and hdr_y[0] >= 0:
        yc = (hdr_y[0] + hdr_y[1]) / 2.0
        for i, (y0, y1) in enumerate(rows):
            if y0 <= yc <= y1:
                skip.add(i)
        if skip:
            print(f"    band 跳过表头行带 {sorted(skip)}"
                  f"（表头中心 y={yc:.0f}，区间 {hdr_y[0]:.0f}..{hdr_y[1]:.0f}）",
                  flush=True)
    # ★ 剔除**合计行带**（有计划数、专业名格却是空的）：
    #   浙江警察学院的「总计 1050」就是这种行（2024/2025 都是带3）。
    #   它装的是**全表合计**，不是某个专业的计划——留着会让
    #   合计变成 2100，对账闸门直接拒；更糟的是它会让
    #   「专业行 ↔ 数字格」配对整体错位一格。
    if name_col is not None:
        agg = find_aggregate_bands(im, rows, name_col, best, boxes)
        if agg:
            skip |= agg
            print(f"    band 跳过合计行带 {sorted(agg)}"
                  f"（有计划数但专业名格为空）", flush=True)
    res, widths = pdr.read_column_wide(im, best, rows, tpl, skip)
    if only_bands is not None:
        # ★★ 只读**专业行带**：表头带、合计带、说明带一律不读。
        #
        #   为什么必须这样：
        #     浙江警察学院的表头是**三行**（地市 / 人数 / 总计），
        #     每行的计划格都有窄墨迹（表头文字碎片，11–12px，与数字同宽），
        #     宽度过滤器**拦不住**；它们会变成额外的「数字行」，
        #     与专业行集合对不上，column_repair 整源跳过。
        #
        #   判据来自**结构**：`major_rows_by_grid` 已经算出了「哪些行带有专业名」，
        #     数字侧就只读这些带。两边带号集合**按构造相同**，
        #     不需要事后比对数量，也就不存在「数量相等而顺序不同」的错配。
        #
        #   缺读的带（格子里没字/太模糊）补一条 None：
        #     resolve_by_total 需要它作为「未知行」才能解算，
        #     宽度按实际墨迹给（宽度是伪正确防线的依据，不能填 0）。
        keep: list[tuple[int, str | None, float]] = []
        kw: list[int] = []
        for (i, v, s), w in zip(res, widths):
            if i in only_bands:
                keep.append((i, v, s))
                kw.append(w)
        have = {i for i, _v, _s in keep}
        for i in sorted(only_bands - have):
            y0, y1 = rows[i]
            g = pdr.cell_glyph(im, (best[0], y0, best[1], y1))
            keep.append((i, None, 0.0))
            kw.append(int(g.shape[1]) if g is not None else 0)
        order = sorted(range(len(keep)), key=lambda k: keep[k][0])
        res = [keep[k] for k in order]
        widths = [kw[k] for k in order]
        print(f"    band 按专业行带读取 {len(res)} 带"
              f"（其中 {len(have)} 带有读数）", flush=True)
    else:
        # 无横线说明带 / 超宽杂格也会落进「未知行」，宽度差一个数量级，先剔掉
        res, widths, band_why = pdr.filter_bands(res, widths)
        print(f"    band {band_why}", flush=True)
    # ★★ 独立读数通道（rec-only）**优先**，模板匹配降级为补洞。
    #
    #   为什么必须这样：
    #     整格模板是**自证循环**——模板正是从本格自己的检测器读数建的
    #     （build_templates_from_ocr），OCR 读错时匹配仍是 1.000，
    #     模板永远匹配自己，**没有任何验证能力**。
    #     浙江警察学院 2025 就栽在这里：图上写 90，检测器读成 06，
    #     整源合计 966 而官方总量 1050。
    #
    #   rec-only（去网格线后的墨迹 bbox 直接喂识别器）是**独立通道**：
    #     它不看检测器给的框，也就绕开了「框带边距 → 认错字形」这个根因。
    #     已验证：4 张表 36 个数字格与检测器读数**零分歧**，
    #     同时把警察学院 2025 的 06 纠正成 90。
    #
    #   优先级：rec-only 投票 ≥2 票 → 采信；
    #   rec-only 读不出 → 用模板匹配（补检测器漏掉的小数字）；
    #   两者都没有 → None，交给对账闸门整源拦下。
    rec_fixed = 0
    rec_agree = 0
    rec_gap = 0
    for k, (i, v, _s) in enumerate(res):
        y0, y1 = rows[i]
        g = pdr.cell_glyph(im, (best[0], y0, best[1], y1))
        if g is None:
            continue
        rv, votes = pdr.rec_only_read(ocr, g)
        if rv is None or votes < 2:
            # rec-only 读不出 → 保留模板匹配的读数（它至少能补检测器漏掉的小数字）
            rec_gap += 1
            continue
        if v is None:
            res[k] = (i, rv, 1.0)
            rec_fixed += 1
        elif rv != v:
            # ★ 两通道冲突 → 采信 rec-only（独立通道，不受检测框边距影响）
            print(f"    rec-only 改判 带{i} {v!r} → {rv!r}（{votes} 票）",
                  flush=True)
            res[k] = (i, rv, 1.0)
            rec_fixed += 1
        else:
            rec_agree += 1
    if rec_fixed:
        print(f"    rec-only 改判/补读 {rec_fixed} 格", flush=True)
    if rec_agree:
        print(f"    rec-only 与模板匹配一致 {rec_agree} 格", flush=True)
    if rec_gap:
        print(f"    rec-only 仍读不出 {rec_gap} 格 → 交给模板匹配/对账闸门",
              flush=True)
    # ★ 交叉验证：留一法用**其它格**的单字符字形做独立验证。
    #   只有在 rec-only 没给出读数、而模板匹配有把握时才可能改判，
    #   且必须满足「证据强 + 余量明显」两条（见 reread_by_cross_validation）。
    xres, xnotes = pdr.reread_by_cross_validation(
        im, best, rows, ocr_rows, skip)
    if xres:
        # 交叉验证的读数与整格模板的读数按**行号**对齐
        by_idx = {i: (v, s) for i, v, s in xres}
        n_fix = 0
        for k, (i, v, s) in enumerate(res):
            if v is not None:
                continue          # rec-only 已经给出读数 → 不动它
            nv = by_idx.get(i, (None, 0.0))[0]
            if nv is not None and nv != v:
                res[k] = (i, nv, by_idx[i][1])
                n_fix += 1
        for note in xnotes:
            print(f"    xval {note}", flush=True)
        if n_fix:
            print(f"    xval 交叉验证改判 {n_fix} 格", flush=True)
    if widths_out is not None:
        widths_out.extend(widths)
    if total and use_total:
        res, why = pdr.resolve_by_total(res, total, widths)
        print(f"    digit_read {why}", flush=True)
    line_h = 0.0
    if len(rows) >= 3:
        line_h = float(sorted(y1 - y0 for y0, y1 in rows)[len(rows) // 2])
    return res, best[0], line_h




def column_repair(ocr, path: Path, items: list[dict],
                   total: int | None = None,
                   plan_col: tuple[int, int] | None = None,
                   plan_col_idx: int | None = None,
                   use_total: bool = True,
                   hdr_y: tuple[int, int] | None = None,
                   raw_out: list | None = None,
                   widths_out: list | None = None,
                   name_col: tuple[int, int] | None = None,
                   skip_bands: set[int] | None = None) -> list[dict]:
    """用字形模板匹配补回「计划数」列，并**按网格行带**重新对齐。

    整图 OCR 在窄列上会漏掉小号数字（杭电 2024：31 个数字只认出 19 个，
    合计 250，官方总量 450）。这里改用网格切行 + 模板匹配，
    把该列每一行的数字都读出来。

    ★ 对齐的权威依据是**网格横线带**，不是 y 间距、也不是行序号：
      - 表格横线画在哪儿，一行就到哪儿；
      - 折行的专业名（`电子信息类（电子`+`信息学院）`）两个框
        落在同一条横线之间 → 合并成一个专业；
      - 相邻的两个专业（`电气工程及其自动`+`自动化`）落在不同横线之间
        → 不能合并。
      y 间距完全区分不了这两种情况（杭电 2024：37px vs 43px）。

    ★ 名字以**网格切出来的**为准，不以 OCR 行解析为准：
      OCR 行的切分会把折行名字拆成两行（34 行 vs 32 个专业），
      对不上就是整体错位。名字缺字（OCR 漏掉孤立的「化」「程」）
      由 remark 标注，不在这里猜。

    对齐后的行数与数字数必须**完全相等**，否则整源交给对账闸门拒绝。

    ★★ `use_total=False` 时**不做总量解算**，未知行保留 plan_count=None。
      跨页表格必须这样：官方总量是**整张表**的（如杭电 2026：410 = 29 行），
      而单页只有一部分（第一页 110、第二页 300）。
      若拿整源总量去解单页，第一页会解出「每行 64」这种
      图上根本不存在的数——**总数对得上但每格都错**，是最危险的一类错误。
      跨页时由主流程把各页读数汇总后统一解算。
    """
    # ★★ 先算「哪些行带有专业名」，再把**这些带**交给数字侧去读。
    #   顺序不能反：数字侧要靠这个集合决定读哪些行带，
    #   读完之后两边带号集合按构造相同，不需要事后比对。
    plan_left = plan_col[0] if plan_col is not None else None
    rows_g = major_rows_by_grid(ocr, path, x_max=plan_left,
                                skip_bands=skip_bands)
    only_bands = {j for j, _yc, _n, _xr in rows_g} or None
    res, plan_col_left, line_h = digit_column_read(ocr, path, total,
                                                    plan_col, plan_col_idx,
                                                    use_total, hdr_y,
                                                    widths_out, name_col,
                                                    only_bands)
    if raw_out is not None:
        raw_out.append(res)
    if not res:
        return items
    out = list(items)
    print(f"    column_repair digits={len(res)}", flush=True)
    # ① 数字 → **行带序号**（权威的对齐依据，不是位置）
    band_val = {i: int(v) for i, v, _ in res if v is not None}
    band_none = {i for i, v, _ in res if v is None}
    if not band_val and not band_none:
        return items
    # ② 专业名 → 行带序号（rows_g 已在上面算过，复用同一份）
    # ★★ 配对按**行带序号**，不按位置：
    #   数字侧的带号集合就是 rows_g 的带号集合（按构造相同，见上方 only_bands），
    #   所以这里只做一次**断言**——万一不等，说明有带被漏读，
    #   整源跳过（安全失败），绝不按位置硬配。
    grid_by_band = {j: (name, xr) for j, _yc, name, xr in rows_g}
    res_bands = sorted(i for i, _, _ in res)
    if sorted(grid_by_band) != res_bands:
        print(f"    column_repair 跳过：序号不匹配 "
              f"{sorted(grid_by_band)[:8]}... vs {res_bands[:8]}...", flush=True)
        return items
    # ③ 按行带序号配对：名字取网格切出来的（更可靠），数量取模板匹配的
    for it in out:
        j = it.get("_band_idx")
        if j is None:
            continue
        name_xr = grid_by_band.get(j)
        if name_xr is None:
            continue
        gn, xr = name_xr
        it["plan_count"] = band_val.get(j)
        if gn and gn != it.get("major_name"):
            it.setdefault("remark", None)
            mark = (it["remark"] + " " if it.get("remark") else "")
            it["remark"] = f"{mark}名称按网格校正为「{gn}」"
            it["major_name"] = gn
        # ★ 末字截断检测：OCR 框右沿**贴住专业名列的右界**说明文字
        #   被列宽切断，末字丢失（杭电 2026：「计算机科学与技」缺「术」、
        #   「管理科学与工程」缺「类」）。这类名字**不能猜补**，
        #   只能标注出来交给人工校核。
        if xr and xr >= plan_col_left - 6:
            it.setdefault("remark", None)
            mark = (it["remark"] + " " if it.get("remark") else "")
            it["remark"] = f"{mark}专业名右沿贴列界，末字可能被截断，需人工核对"
    # ★ `_band_idx` 必须**留到落库前**才删：
    #   跨页时 _resolve_multipage 要按行带号把整源解算的结果回填到各页，
    #   这里提前 pop 掉，它就只能按位置 zip——那正是会「数字配错名字、
    #   合计却对得上」的错误。真正的清理在 clean_items（重建 dict）。
    print(f"    column_repair rows={len(out)} sum="
          f"{sum(x['plan_count'] or 0 for x in out)} "
          f"unknown={len(band_none)}", flush=True)
    return out


def ocr_one(ocr, path: Path, is_zj: bool,
            skip_bands: set[int] | None = None) -> list[dict]:
    """复用 G-15 已验证的六种表型解析器，先出结果的胜出。

    ★ 新增**网格切分优先**（杭电 2024 这类图片表）：
      OCR 的行解析会把折行专业名拆成多行（34 行 vs 32 个专业），
      导致与数字列整体错位。网格切分用横线做权威边界，
      行数天然与数字格数一致。
    """
    rows = po.ocr_rows(ocr, path)
    # ① 网格切分（表格型计划图）
    grid_items = grid_plan_items(ocr, path, skip_bands)
    if grid_items:
        return grid_items
    # ② 两类专用表型
    for fn in (parse_major_plan_rows, parse_city_matrix):
        try:
            items = fn(rows)
        except Exception:
            items = []
        if items:
            return items
    parsers = (po._parse_province_matrix, po._parse_by_columns,
               po._parse_aligned_columns, po._parse_wide_multi_block,
               po._parse_two_track_columns)
    for fn in parsers:
        try:
            items = fn(ocr, path)
        except Exception:
            items = []
        if items:
            return items
    try:
        return po.parse_ocr_rows(rows, is_zj)
    except Exception:
        return []


def grid_plan_items(ocr, path: Path,
                    skip_bands: set[int] | None = None) -> list[dict]:
    """用**网格横线**切出「专业名 + 计划数」，返回 items。

    行数由网格决定，与数字格一一对应；计划数先留 None，
    交给 column_repair 用字形模板补（RapidOCR 在窄列上会漏数字）。
    科目列的文字一并带上（按带内顺序拼）。

    ★ 每行带上网格**行带序号**（`_band_idx`）：
      column_repair 要按带号把「专业行」与「数字格」配对。
      这个内部字段在落库前会被删掉（见 clean_items）。

    ★ `skip_bands` 跳过的行带（合计行）不产出 item。
    """
    rows_g = major_rows_by_grid(ocr, path, skip_bands=skip_bands)
    if len(rows_g) < 4:
        return []
    out: list[dict] = []
    for band_idx, _yc, name, _xr in rows_g:
        if not name or len(name) < 2:
            return []
        out.append({"major_name": name, "plan_count": None,
                    "duration": None, "tuition": None, "subject_req": None,
                    "remark": None, "category": None, "_band_idx": band_idx})
    return out


# ---------------------------------------------------------------------------
# 3. 主流程
# ---------------------------------------------------------------------------
# 非专业行的判据（浙江警察学院/湖州学院/衢州学院这类表）
# ---------------------------------------------------------------
# 这些表的列头是「批次 | 专业 | 人数 | 总计 | 地市 …」，
# 而且**没有横线把表头和数据分开**，OCR 会把列头当专业名。
# 判据只有一条：命中词表即不是专业名。
#   ★ 不能靠长度：'地市'(2字) 和 '治安学'(3字) 一样短；
#     '本科'(2字) 和 '英语'(2字) 一样长。
#   ★ 也不能靠「含数字/标点」：'层次'、'人数' 都很干净。
_NON_MAJOR_WORDS = frozenset({
    # 表头 / 列名
    "地市", "人数", "总计", "总计批次", "批次", "层次", "学位层次", "专业",
    "专业名称", "招生专业", "招生计划", "计划数", "招生人数", "选考科目",
    "科目", "学费", "类中所含", "名称", "合计", "小计", "总计人数",
    "专业类", "院校", "学校", "地区", "市", "县", "科类", "批次名称",
    "招生批次", "录取批次", "备注", "说明", "要求", "备注说明",
    # 层次取值
    "本科", "专科", "硕士", "博士", "预科", "本科（师范）", "普通类",
    "提前批", "普通类提前", "提前批本科", "普通类提前批",
    # 分组词
    "A组", "B组", "A类", "B类", "C类", "D类", "一组", "二组", "三组",
})

# 说明句：含句号/冒号/句读，或以「注」「注：」「备注」开头
_NOTE_START = ("注", "备注", "说明", "附注")


def _strip_brackets(s: str) -> str:
    """把括号及其内容去掉（用于判断标点是不是「说明句」的标点）。"""
    out, depth = [], 0
    for ch in s:
        if ch in "（(【[":
            depth += 1
            continue
        if ch in "）)】]":
            depth = max(0, depth - 1)
            continue
        if depth == 0:
            out.append(ch)
    return "".join(out)


def _is_non_major(name: str) -> bool:
    """这个文本是不是「非专业名」的表头/说明行。

    ★ 失效姿势（浙江警察学院 2024）：
      OCR 把 '地市' / '人数' / '总计批次' / '层次' / '本科'（8 个）
      以及整句 '注：2024年面向浙江省生源共招生1050人，全部为公安专业。…'
      一起当成专业名。这些行长度、汉字数都和真专业名一样，
      **靠长度筛不掉**，只能靠词表 + 句子形态判。

    ★★ 标点判断必须**只看括号外**：
      「土木类（土木工程、建筑环境与能源应用工程、工程管理）」是**真专业名**，
      括号里的「、」是专业枚举分隔符，不是说明句标点。
      早期版本直接扫全文标点，把这类**大类名全部误杀**——
      宁可漏报，绝不误杀：判错方向必须一致。
    """
    if not name:
        return True
    if name in _NON_MAJOR_WORDS:
        return True
    # 说明句：以注释词开头，或含句读/冒号
    if name.startswith(_NOTE_START):
        return True
    # ★ 只看**括号外**的标点
    bare = _strip_brackets(name)
    if any(p in bare for p in ("：", ":", "。", "；", "，", "、")):
        # 真专业名很少带这些标点；含「（师范）」这种不算
        # （括号内不含上面的标点）。
        return True
    # 纯数字 / 纯字母
    if re.fullmatch(r"[\dA-Za-z\W]+", name):
        return True
    return False


def clean_items(items: list[dict], source_url: str, attachment: str,
                method: str) -> list[dict]:
    out, seen = [], set()
    for x in items:
        major = re.sub(r"\s+", "", x.get("major_name") or "")
        count = x.get("plan_count")
        if not major or len(major) < 2 or len(major) > 100:
            continue
        if any(k in major for k in ("合计", "小计", "总计", "专业名称", "招生专业")):
            continue
        # ★ 非专业行：表头词、说明句、层次列。
        #   浙江警察学院 2024 的表格里 OCR 会把这些当成专业名：
        #     '地市' / '人数' / '总计批次' / '层次' / '本科'（×8）
        #     '注：2024年面向浙江省生源共招生1050人，全部为公安专业。…'
        #   它们的长度和汉字数都和真专业名一样，靠长度/字数筛不掉，
        #   只能靠**词表**判。
        if _is_non_major(major):
            continue
        if count is None:
            # 行在但数量没读出来：先保留占位，等 column_repair 补；
            # 补不上会在对账闸门被整源拒绝，不会以 None 落库。
            pass
        elif not isinstance(count, int) or count <= 0 or count > 2000:
            continue
        # UNIQUE(source_id, major_name, category, plan_type)：
        # 同一专业可能在多张附件重复出现且 OCR 计数略有差异，只保留第一条。
        key = (major, x.get("category"))
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "major_name": major, "plan_count": count,
            "category": x.get("category"),
            "duration": x.get("duration"), "tuition": x.get("tuition"),
            "subject_req": x.get("subject_req"), "remark": x.get("remark"),
            "raw_snippet": f"[{method}] {attachment or source_url} | {major} {count}",
        })
    return out


def write_back(con: sqlite3.Connection, sid: int, items: list[dict],
               method: str, header: str) -> None:
    con.execute("""UPDATE g06_plan_source
                      SET parse_status='ok', item_count=?, header=?, fetched_at=datetime('now')
                    WHERE source_id=?""", (len(items), header, sid))
    con.execute("DELETE FROM g06_plan_item WHERE source_id=?", (sid,))
    con.executemany("""INSERT INTO g06_plan_item
        (source_id,year,school_id,school_name,batch,plan_type,category,major_name,
         plan_count,duration,tuition,subject_req,remark,raw_snippet)
        SELECT s.source_id,s.year,s.school_id,s.school_name,'提前批',?,?,?,?,?,?,?,?,?
          FROM g06_plan_source s WHERE s.source_id=?""",
        [(PLAN_TYPE, x["category"], x["major_name"], x["plan_count"],
          x["duration"], x["tuition"], x["subject_req"], x["remark"],
          x["raw_snippet"], sid) for x in items])


def _resolve_multipage(page_reads: list[list[tuple[int, str | None, float]]],
                        page_widths: list[list[int]],
                        page_items: list[list[dict]],
                        total: int | None,
                        pages: list[tuple[Path, str]],
                        url: str) -> list[dict]:
    """跨页表格的**整源级**总量解算。

    ★ 为什么必须在整源层面做：
      官方总量是整张表的（杭电 2026：410 = 29 行 = 第一页 9 行 + 第二页 20 行）。
      若拿 410 去解第一页（只有 110），差值 300 ÷ 5 个未知行 = 64，
      而图上写的是 5——**合计对得上但每格都错**，是最危险的一类错误，
      而且能被 reconcile 闸门放过去。
      所以：各页只读不解 → 汇总所有页的未知行 → 用整源总量解一次。

    ★ 解算仍受 pdr.resolve_by_total 的三道守卫约束：
      ① 未知行必须能被整除；② 解出的值落在 1–99；
      ③ ★ 解出的值的位数必须与未知格的字宽相符（伪正确防线）。

    返回合并后的 items。
    """
    import plan_digit_reader as pdr
    # ① 汇总各页读数
    # ★ 注意：resolve_by_total 要求序号是 **0 起连续**（它用序号去索引 widths），
    #   所以汇总时必须重编号；但重编号会**丢掉原始行带号**，
    #   回填时又要按行带号配对——所以另存一份 `band_lists` 保留原号。
    merged: list[tuple[int, str | None, float]] = []
    widths: list[int] = []
    spans: list[tuple[int, int]] = []      # (起始, 长度)
    band_lists: list[list[int]] = []       # 每页：原始行带号（与 res 同序）
    for res, ws in zip(page_reads, page_widths):
        start = len(merged)
        band_lists.append([i for i, _v, _s in res])
        for (_i, v, s) in res:
            merged.append((len(merged), v, s))
        widths.extend(ws)
        spans.append((start, len(res)))
    if not merged:
        return []
    print(f"    multipage 读数合计 {len(merged)} 行（{len(pages)} 页）", flush=True)
    # ② 整源解算
    if total:
        merged, why = pdr.resolve_by_total(merged, total, widths)
        print(f"    multipage {why}", flush=True)
    # ③ 回填到各页 items
    # ★★ 必须按**行带序号**回填，不能按位置 zip：
    #   每页的 items 与 digits 是**各自过滤**过的两条流
    #   （items 剔表头/合计/说明行，digits 只读专业行带），
    #   两条流的长度可能相等而顺序不同——按位置配对会把
    #   **错的数字配给对的名字**，而合计照样对得上。
    #   行带序号是同一套网格坐标系里的绝对值，只有它可靠。
    out: list[dict] = []
    for (p, au), items, bands, (start, ln) in zip(pages, page_items,
                                                  band_lists, spans):
        vals = merged[start:start + ln]
        band_val = {bands[k]: vals[k][1] for k in range(min(ln, len(bands)))}
        item_bands = [it.get("_band_idx") for it in items]
        if not items or any(b is None or b not in band_val for b in item_bands):
            print(f"    multipage 行带不匹配：items={len(items)} "
                  f"digits={ln}（该页不落库）", flush=True)
            continue
        for it, b in zip(items, item_bands):
            v = band_val[b]
            it["plan_count"] = int(v) if v is not None else None
        out += clean_items(items, url, au, "ocr")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--year", type=int, default=0)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--source", default="", help="只跑指定 source_id（逗号分隔），用于回归")
    ap.add_argument("--any-status", action="store_true",
                    help="回归用：连 parse_status='ok' 的源一起跑（只读，不改库）")
    args = ap.parse_args()

    # ★★ 回归开关**不允许**与 --apply 同用：
    #   `--any-status` 会把已经落库的 ok 源一起重跑，一旦带 --apply
    #   就会用重新 OCR 的结果**覆盖已经对过账的行**——OCR 有随机性，
    #   这不是「刷新」，是拿一次新的识别去替换已验证的数据。
    #   要回归就只读跑，确认无误后单独用 --source 精确 apply。
    if args.any_status and args.apply:
        print("--any-status 是只读回归开关，不能与 --apply 同用。",
              file=sys.stderr)
        return 2

    ATT.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB)
    rows = list(con.execute("""SELECT source_id,year,school_name,charter_url,local_path,sha256
                                 FROM g06_plan_source
                                WHERE parse_status='no_plan_table'
                                   OR (? AND parse_status='ok')
                                ORDER BY year,school_name""",
                            (1 if args.any_status else 0,)))
    if args.year:
        rows = [r for r in rows if r[1] == args.year]
    if args.source:
        only = {int(x) for x in args.source.split(",") if x.strip()}
        rows = [r for r in rows if r[0] in only]
    if args.limit:
        rows = rows[:args.limit]
    stat = {"sources": len(rows), "prose": 0, "ocr": 0, "none": 0, "reject": 0, "items": 0}
    ocr = None
    for i, (sid, year, name, url, local, sha) in enumerate(rows, 1):
        method, got = "none", []
        try:
            page = Path(local).read_bytes() if local else g.fetch(url)
            page_html = g.decode_raw(page)
            js_escaped = "weixin.qq.com" in url or "mp.weixin" in url
            # 官方总量必须先算出来：column_repair 的合计约束要靠它把没识别出来的
            # 那一格反解出来；放在 OCR 分支之后会拿不到。
            total = official_total(re.sub(r"<[^>]+>", " ", page_html))
            # ① 正文直述优先：不需要 OCR，且不会有识别误差
            plain = re.sub(r"\s+", " ", H.unescape(
                re.sub(r"<[^>]+>", " ", _js_unescape(page_html) if js_escaped else page_html)))
            got = clean_items(parse_prose_plan(plain), url, "", "prose")
            if got:
                method = "prose"
            else:
                # ② 图片 / PDF 附件 OCR
                attachments = discover_attachments(page_html, url, js_escaped)
                if attachments:
                    if ocr is None:
                        from rapidocr_onnxruntime import RapidOCR
                        _rapid = RapidOCR()
                        # ★ 页级 OCR 缓存：同一张页图在「找表头 → 找专业名列 →
                        #   判合计行 → 逐行读字 → 列修复」里要被反复识别 3~4 次，
                        #   而识别结果只跟图有关。不缓存时 8 页的章程会跑掉
                        #   20+ 次全图 OCR，直接超时；缓存后每页只识别一次。
                        #   返回形状必须与 RapidOCR.__call__ 一致（调用点统一用
                        #   `ocr(path)[0]`），故回 (boxes, None)。
                        ocr = make_page_cached_ocr(_rapid)
                    # ②-0 先把所有候选图片收齐并解析成 PDF 页图
                    pages: list[tuple[Path, str]] = []   # (图片路径, 附件URL)
                    pdf_text_used = False
                    for k, (au, kind) in enumerate(attachments[:8]):
                        try:
                            fp, raw = cached_download(au, year, f"{sid}_{k}", args.refresh)
                            if not _is_plan_image(fp, raw, kind):
                                continue
                            paths = [fp]
                            if kind == "pdf":
                                text_items = parse_pdf_text_plan(fp)
                                if text_items:
                                    got += clean_items(text_items, url, au, "pdf_text")
                                    # ★ PDF 文本层已给出整表，绝不能再把同一章程
                                    #   的正文图片也 OCR 进来累加——温州大学 2025
                                    #   页面上同时挂了 PDF 和 vsb_pdf_image_data，
                                    #   两边各读一遍得到 360+259=619 > 360 被拒收。
                                    if total is None:
                                        try:
                                            import fitz as _fz
                                            _doc = _fz.open(fp)
                                            _txt = "\n".join(p.get_text() for p in _doc)
                                            _doc.close()
                                            total = official_total(_txt)
                                            if total:
                                                print(f"    官方总量取自 PDF 文本层：{total}",
                                                      flush=True)
                                        except Exception:
                                            pass
                                    pdf_text_used = True
                                    continue
                                paths = po.pdf_to_images(fp, ATT, f"{sid}_{k}")
                            if pdf_text_used:
                                # 同一源的 PDF 文本层已成功，跳过其余正文图片页
                                continue
                            for p in paths:
                                # 同 _is_plan_image 的下限：官方原图可能只有 474px 宽
                                if not po.usable_image(p, min_w=420) and kind != "pdf":
                                    continue
                                pages.append((p, au))
                        except Exception as e:
                            print(f"    att{k} skip {type(e).__name__}: {str(e)[:50]}", flush=True)
                    # ★ 官方总量的图片兜底：HTML 正文是图片时上面算不出 total，
                    #   必须在 column_repair / _resolve_multipage 之前补上，
                    #   否则对账闸门退化成「非空即通过」（缺半张表也放行）。
                    if total is None and pages:
                        total = total_from_ocr(ocr, [p for p, _ in pages[:3]])
                        if total:
                            print(f"    官方总量取自正文图片 OCR：{total}",
                                  flush=True)
                    # ②-1 跨页列定位：只有第一页有表头，续页靠列序号继承。
                    #   顺序不能反——必须先扫一遍全部页找到带表头的那页。
                    plan_col: tuple[int, int] | None = None
                    plan_col_idx: int | None = None
                    hdr_y: tuple[int, int] | None = None
                    hdr_page = -1
                    name_col: tuple[int, int] | None = None
                    name_col_idx: int | None = None
                    for pi, (p, _au) in enumerate(pages):
                        loc = locate_plan_column(ocr, p)
                        if loc:
                            plan_col, plan_col_idx = loc[0], loc[1]
                            if loc[2] >= 0:
                                hdr_y = (loc[2], loc[3])
                                hdr_page = pi
                            break
                    # ★★ 表头定位**必须复核**：表头可能是合并单元格，
                    #   「地市」「人数」竖排在**专业名列**里，而真正的计划数
                    #   在它右邻的「总计」列（浙江警察学院 2024/2025）。
                    #   表头法会选中专业名列 → 专业行数与数字行数对不上。
                    #   复核办法：**按内容**选列——数据格里装的是数字的列。
                    #
                    # ★★ 复核**不能只在「表头法成功」时做**（本轮修）：
                    #   有些源**根本没有计划列表头**——
                    #   sid20 2026 是 27 列地市矩阵，表头全是地市名
                    #   （地市/杭州/宁波/…/总计），没有任何一列叫「计划」。
                    #   表头法返回 None 之后如果就此收工，这类源永远读不出来，
                    #   而它恰恰是「内容法」唯一能救的形态：
                    #   专业名列右邻那列装的是数字。
                    #   所以：几何量（rows/cols/boxes/name_col）无条件算，
                    #   内容法无条件跑；表头法只提供**候选**，内容法说了算。
                    #
                    # ★★ 而且内容法必须**逐页试**（本轮再修）：
                    #   sid20 2026 的 22 个附件里，第 0 页（att1）是纯图
                    #   （rows=0 cols=1），真正的计划表在第 7 页（att7，
                    #   15 行 × 27 列）。只在第 0 页试内容法，
                    #   拿到的几何量是「1 列」→ 永远返回 None。
                    #   表头法有结果时优先用表头页，否则从第 0 页起逐页试。
                    if pages:
                        import numpy as _np
                        from PIL import Image as _Image
                        import plan_digit_reader as _pdr
                        _order = ([hdr_page] if hdr_page >= 0 else []) + \
                                 [k for k in range(len(pages)) if k != hdr_page]
                        for _gp in _order:
                            try:
                                _im = _Image.open(pages[_gp][0]).convert("L")
                                _dark = _np.array(_im) < 160
                                _rows = _pdr.find_rows(_im, _dark)
                                _cols = _pdr.find_columns(_im, _dark)
                                # 纯图页（rows=0 或 cols≤1）不可能有表
                                if len(_rows) < 2 or len(_cols) < 2:
                                    continue
                                _boxes = ocr(str(pages[_gp][0]))[0] or []
                                # ★ 专业名列的**列序号**（不是文字框右沿！）
                                _name_col = find_name_column_index(_boxes, _cols)
                                _by_content = locate_plan_column_by_content(
                                    ocr, pages[_gp][0],
                                    _boxes, _rows, _cols, _name_col)
                                if not _by_content:
                                    continue
                                if _by_content[1] != plan_col_idx:
                                    if plan_col_idx is None:
                                        print(f"    plan_col 表头法无结果，"
                                              f"按内容在 page{_gp} 选列"
                                              f"#{_by_content[1]}", flush=True)
                                    else:
                                        print(f"    plan_col 表头法选列"
                                              f"#{plan_col_idx}，按内容复核改选"
                                              f"列#{_by_content[1]}", flush=True)
                                    plan_col, plan_col_idx = _by_content
                                    # 表头 y 区间作废（选中的列未必有那个表头）
                                    hdr_y = None
                                if _name_col is not None:
                                    name_col_idx = _name_col
                                    name_col = _cols[_name_col]
                                # 内容法选中的页才是表头页（续页没有表头）
                                hdr_page = _gp
                                break
                            except Exception as e:
                                print(f"    plan_col page{_gp} 复核跳过 "
                                      f"{type(e).__name__}: {str(e)[:40]}",
                                      flush=True)
                    # ②-2 逐页抽取。
                    #   ★ 跨页表格的总量解算必须放在**整源**层面：
                    #     官方总量是整张表的（杭电 2026：410 = 29 行），
                    #     单页只有一部分（第一页 110、第二页 300）。
                    #     拿整源总量解单页会解出「每行 64」这种图上没有的数，
                    #     总数对得上但每格都错——最危险的一类错误。
                    #   所以：单页时页面内解；多页时各页只读不解，
                    #     汇总后由 _resolve_multipage 统一解。
                    multipage = len(pages) > 1
                    page_reads: list[list[tuple[int, str | None, float]]] = []
                    page_widths: list[list[int]] = []
                    page_items: list[list[dict]] = []
                    for pi, (p, au) in enumerate(pages):
                        try:
                            # ★ 无 OCR 的表格存在性预判（同 locate_plan_column）。
                            #   横线切不出 2 条行带的页不可能是计划表：
                            #   章程 PDF 拆页后只有表头页有表，其余是纯文字，
                            #   旧实现照样对每页跑 2 次全图 OCR，8 页白烧 80 秒。
                            try:
                                import numpy as _np3
                                from PIL import Image as _Image3
                                import plan_digit_reader as _pdr3
                                _im3 = _Image3.open(p).convert("L")
                                if len(_pdr3.find_rows(
                                        _im3, _np3.array(_im3) < 160)) < 2:
                                    page_items.append([])
                                    page_reads.append([])
                                    page_widths.append([])
                                    continue
                            except Exception:
                                pass
                            # ★ 合计行带：先在本页算出，网格切分与数字读取
                            #   两边都跳过它（专业侧本来就没有名字，
                            #   数字侧必须显式跳过，否则多出一格）。
                            page_skip: set[int] = set()
                            if name_col is not None and plan_col is not None:
                                try:
                                    import numpy as _np2
                                    from PIL import Image as _Image2
                                    import plan_digit_reader as _pdr2
                                    _im2 = _Image2.open(p).convert("L")
                                    _rows2 = _pdr2.find_rows(
                                        _im2, _np2.array(_im2) < 160)
                                    # ★ 必须传 boxes：合计行判据是「这一带里
                                    #   没有专业名**文字**」，不传 boxes 就
                                    #   等于「所有带都没名字」→ 全部误判为合计行，
                                    #   整页被跳过（曾经 items 全丢、退回旧解析器）。
                                    _boxes2 = ocr(str(p))[0] or []
                                    page_skip = find_aggregate_bands(
                                        _im2, _rows2, name_col, plan_col, _boxes2)
                                    if page_skip:
                                        print(f"    page{pi} 合计行带 "
                                              f"{sorted(page_skip)}", flush=True)
                                except Exception as e:
                                    print(f"    合计行判定跳过 {type(e).__name__}: "
                                          f"{str(e)[:40]}", flush=True)
                            items = ocr_one(ocr, p, True, page_skip)
                            raw: list = []
                            ws: list = []
                            items = column_repair(ocr, p, items, total,
                                                  plan_col, plan_col_idx,
                                                  use_total=not multipage,
                                                  hdr_y=(hdr_y if pi == hdr_page
                                                         else None),
                                                  raw_out=raw, widths_out=ws,
                                                  name_col=name_col,
                                                  skip_bands=page_skip)
                            page_items.append(items)
                            page_reads.append(raw[0] if raw else [])
                            page_widths.append(ws)
                        except Exception as e:
                            print(f"    page skip {type(e).__name__}: {str(e)[:50]}", flush=True)
                            page_items.append([])
                            page_reads.append([])
                            page_widths.append([])
                    if multipage:
                        got += _resolve_multipage(page_reads, page_widths,
                                                  page_items, total, pages, url)
                    else:
                        for (p, au), items in zip(pages, page_items):
                            got += clean_items(items, url, au, "ocr")
                    if got:
                        method = "ocr"
        except Exception as e:
            print(f"[{i}/{len(rows)}] FAIL {year} {name}: {type(e).__name__}: {str(e)[:80]}", flush=True)
            stat["none"] += 1
            continue

        if got:
            ok_flag, why = reconcile(got, total)
            if not ok_flag:
                print(f"[{i}/{len(rows)}] {year} {name}: REJECT {why}", flush=True)
                stat["reject"] += 1
                continue
            print(f"[{i}/{len(rows)}] {year} {name}: {method} {len(got)} 行 — {why}", flush=True)
        # 数量仍是 None 的行（OCR 没读到、列修复也没补上）不能落库，
        # 但对账闸门已保证合计与官方总量一致，所以此时不会有 None。
        got = [x for x in got if isinstance(x.get("plan_count"), int) and x["plan_count"] > 0]
        if got and args.apply:
            write_back(con, sid, got, method, "OCR" if method == "ocr" else "prose")
        stat[method if method != "none" else "none"] += 1
        stat["items"] += len(got)
        if not got:
            print(f"[{i}/{len(rows)}] {year} {name}: none 0 行", flush=True)
    if args.apply:
        con.commit()
    con.close()
    print("STAT", stat, "APPLY" if args.apply else "DRY-RUN")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
