"""G-15 图片型招生计划的 OCR 抽取（补充 plan_extract.py）。

部分高校招生网的计划表是 JPG 图片（页面无 <table>）。
本脚本下载正文大图 → RapidOCR 识别 → 按行文本解析成计划明细。

用法：
    python etl/plan_ocr.py --limit 3        # 试跑
    python etl/plan_ocr.py --apply          # 全量入库
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
SRC = ROOT / "data" / "charter" / "zj_plan_sources.json"
IMGDIR = ROOT / "data" / "charter" / "plan_img"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return urllib.request.urlopen(req, timeout=25).read()


def pick_images(school_id: str, page_url: str) -> list[str]:
    f = ROOT / "data" / "charter" / "plan_html" / f"{school_id}.html"
    if not f.exists():
        return []
    h = f.read_text(encoding="utf-8", errors="ignore")
    out = []
    for m in re.finditer(r'<img[^>]+src=["\']([^"\']+)["\']', h, re.I):
        u = m.group(1)
        low = u.lower()
        # 排除 logo/图标/模板装饰图/统计像素
        # 注意：`/images/` 只排除站点模板目录（如 /template/images/），
        # 不能误伤正文附件路径 _upload/article/images/。
        if any(k in low for k in ("logo", "icon", "banner", "qrcode", "ewm",
                                  "tpl/", "htmlres", "template", "spacer.gif",
                                  "_visitcount", "/template/images/", "/images/logo",
                                  "home.png", "sous.png", "menu.png", "close.png",
                                  "fdj.png", "bg")):
            continue
        if u.startswith(("data:", "javascript:")):
            continue
        # 正文大图通常在这些路径下；部分学校（如 __local 附件区）图片路径无正文标识，
        # 统一放行，靠 usable_image 的尺寸/长宽比过滤挡掉装饰图。
        out.append(urllib.parse.urljoin(page_url, u))
    # 排序：正文原图优先，缩略图靠后。
    # `_s.jpg` 是 CMS 自动生成的缩略图（320px 宽），原图才是计划表；
    # 原图若排在缩略图之后，会被 10 张的取图上限挤掉（浙江万里学院）。
    def rank(u: str) -> int:
        low = u.lower()
        if "_s." in low.rsplit("/", 1)[-1]:
            return 2
        return 0
    out.sort(key=rank)
    return out


def pick_pdfs(school_id: str, page_url: str) -> list[tuple[str, str]]:
    """找出页面正文里挂的 PDF 计划表附件（部分高校计划表只发 PDF）。

    返回 [(url, 链接标题)]。标题是关键判据：
      - 标题含「浙江省外」「省外分省」→ 不是浙江计划，跳过
      - 标题含「艺术类」「提前本科」→ 非普通类，另行标记，不与普通类混表
      - 其余视为浙江普通类计划表
    排除站点模板自带的 pdf 链接。
    """
    f = ROOT / "data" / "charter" / "plan_html" / f"{school_id}.html"
    if not f.exists():
        return []
    h = f.read_text(encoding="utf-8", errors="ignore")
    out = []
    for m in re.finditer(r'<a[^>]+href=["\']([^"\']+\.pdf)["\'][^>]*>(.*?)</a>',
                         h, re.I | re.S):
        u = m.group(1)
        low = u.lower()
        if any(k in low for k in ("template", "/tpl/", "logo", "banner")):
            continue
        title = re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", m.group(2)))
        out.append((urllib.parse.urljoin(page_url, u), title))
    return out


def pdf_to_images(pdf_path: Path, outdir: Path, stem: str,
                  max_pages: int = 6, zoom: float = 2.2) -> list[Path]:
    """把 PDF 渲染成 PNG。计划表 PDF 多数是纯图片（无文本层），只能走渲染+OCR。"""
    try:
        import fitz
    except ImportError:
        return []
    out = []
    try:
        doc = fitz.open(pdf_path)
    except Exception:
        return []
    try:
        for i in range(min(doc.page_count, max_pages)):
            pix = doc[i].get_pixmap(matrix=fitz.Matrix(zoom, zoom))
            fp = outdir / f"{stem}_p{i}.png"
            pix.save(str(fp))
            out.append(fp)
    except Exception:
        pass
    finally:
        doc.close()
    return out


def usable_image(path: Path, min_w: int = 480, min_h: int = 300) -> bool:
    """过滤装饰图（logo/小图标）与坏图。

    阈值不能定高：浙江农林大学官网的计划表图只有 548×709，
    按 600 的下限会被整张挡掉（该校因此长期停留在 ocr_no_table）。
    548px 宽的表在行距自适应 + 单元格重试之后可以正常解析，故下限放到 480。
    竖长图（招生宣传长图海报）里也有计划表，只是 OCR 逐行聚类会塌成一行，
    所以不能只按长宽比排除；这里只挡极端比例（>4:1 的色带/装饰条）。
    """
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
        if w < min_w or h < min_h:
            return False
        return h / w <= 4.0
    except Exception:
        return False


def ocr_rows(ocr, img_path: Path) -> list[list[str]]:
    result, _ = ocr(str(img_path))
    if not result:
        return []
    # RapidOCR 返回 [box, text, score]，按 y 坐标聚成行
    items = []
    for box, text, score in result:
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        items.append((sum(ys) / len(ys), min(xs), max(xs), text, score))
    items.sort()
    # 行高自适应：按文字框中位高度定阈值，
    # 固定 12px 在大尺寸图（1900×3500 海报）上会把同一行的多格拆散或跨行合并。
    heights = []
    for box, _t, _s in result:
        ys = [p[1] for p in box]
        heights.append(max(1.0, max(ys) - min(ys)))
    heights.sort()
    tol = max(8.0, min(28.0, heights[len(heights) // 2] * 0.7))
    rows, cur, last_y = [], [], None
    for y, x, x1, text, score in items:
        if last_y is not None and abs(y - last_y) > tol:
            rows.append([t for _, _, _, t, _ in sorted(cur, key=lambda z: z[1])])
            cur = []
        cur.append((y, x, x1, text, score))
        last_y = y
    if cur:
        rows.append([t for _, _, _, t, _ in sorted(cur, key=lambda z: z[1])])
    return rows


# 表头关键词 → 字段（按优先级，先匹配更具体的）
# 注意：「计划」会命中「计划数」之前的序号列标题，必须放在 major_name 之后逐列首个匹配即停，
# 否则「序号|专业名称|学制|学费|批次/类型|选课|计划数」会把「批次/类型」吞成计划数列。
HEADER_MAP = [
    ("major_name", ("专业名称", "招生专业", "专业")),
    ("plan_count", ("计划数", "计划", "人数")),
    ("duration", ("学制", "修业年限")),
    ("tuition", ("学费", "收费标准", "金额")),
    ("subject_req", ("选考科目要求", "选考科目", "科目要求", "选考")),
    ("category", ("科类", "类别", "批次", "类别")),
    ("remark", ("备注", "说明")),
]

_TUITION = re.compile(r"^\d{3,6}$")
_COUNT = re.compile(r"^\d{1,3}$")
_DURATION = re.compile(r"^(?:[一二三四五六七八九十]\s*年|\d\s*年)$")
_MAJOR = re.compile(r"^[\u4e00-\u9fa5A-Za-z()（）·\-\s、,，/]{2,60}$")
# 计划数/学费里常见的 OCR 尾缀噪声：「30.」「30人」「30 名」
_NUM_NOISE = re.compile(r"[.\s人名的个]")
# 学费列标题的 OCR 变体多（「学遗」「学贵」「学费标准」「（元/年）」），
# 用宽松模式匹配，避免单字误识别导致整列漏掉。
_TUITION_HDR = re.compile(r"学[贵遗选费]|收费|金额|元[/／]?[学每]?")
# 表头里同时出现「计划」和「学费」时，「计划」既可能是计划数列标题，
# 也可能是「招生计划」这种总标题；只有当该列标题本身含「数」时才认作计划数。
_PLAN_NUM = re.compile(r"计划\s*数|人数|计划人数|招生人数")


def _detect_header(cells: list[str]) -> dict[str, int] | None:
    """从一行里识别表头列索引；至少要有专业名 + 学费/计划数才算表头。

    列标题里的「招生计划」是整表标题，「计划」单独出现才是计划数列。
    """
    pos: dict[str, int] = {}
    # 「（元/学年）」这类单位行先摘出来，避免把「学年」误判成字段关键词
    unit_cells = [c for c in cells if re.search(r"[（(]\s*元", re.sub(r"\s+", "", c))]
    for idx, cell in enumerate(cells):
        c = re.sub(r"\s+", "", cell)
        if cell in unit_cells:
            continue
        for field, keys in HEADER_MAP:
            if field in pos:
                continue
            if field == "plan_count":
                if not _PLAN_NUM.search(c):
                    continue
            if any(k in c for k in keys):
                pos[field] = idx
                break
    # 「计划」单独出现且同列还带「学费」时，计划列仍需识别：
    # 只要该格文字不含「招生/总」，就当作计划数列标题。
    if "plan_count" not in pos:
        for idx, cell in enumerate(cells):
            c = re.sub(r"\s+", "", cell)
            if c in unit_cells:
                continue
            if re.fullmatch(r"计划|人数|计划人数|招生人数", c):
                pos["plan_count"] = idx
                break
    if "major_name" in pos and any(k in pos for k in ("tuition", "plan_count", "duration")):
        return pos
    return None


def _absorb_header_labels(rows: list[list[str]], hi: int, header: dict[str, int]) -> dict[str, int]:
    """表头常被 OCR 拆成两行（如「学费」与「（元/学年）」分处上下两行）。

    向下最多看 2 行，把只有单位/标签文字的窄行并入表头，补出缺失字段。
    只补**尚未识别**的字段；若该列已被占用则向右找第一个空列。
    """
    width = max(header.values()) + 1
    used = set(header.values())
    for k in range(hi + 1, min(hi + 3, len(rows))):
        cells = rows[k]
        if not cells or len(cells) > 2:
            break
        joined = re.sub(r"\s+", "", "".join(cells))
        if len(joined) > 12:  # 太长说明不是标签行
            break

        field = None
        if re.search(r"元\s*/?\s*学?年?|（元|\(元", joined):
            field = "tuition"
        else:
            for f, keys in HEADER_MAP:
                if any(key in joined for key in keys):
                    field = f
                    break
        if not field or field in header:
            continue
        # 标签行最右一格的位置 = width-1；若已被占用则往右扩一列
        idx = width - 1
        while idx in used:
            idx += 1
        header = {**header, field: idx}
        used.add(idx)
        width = max(width, idx + 1)
    return header


def _norm_duration(v: str) -> int | None:
    v = re.sub(r"\s+", "", v)
    cn = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    m = re.match(r"^([一二三四五六七八九十]|\d+)年$", v)
    if not m:
        return None
    g = m.group(1)
    return cn.get(g) if g in cn else int(g)


def _parse_positional(rows: list[list[str]]) -> list[dict]:
    """无可用表头时的兜底：按「专业名 … 计划数 选考 … 学费」行尾模式解析。

    适用于多级表头（二级学院/普通高考/单考单招）导致表头无法定位的图片表。
    只接受末尾是 100–200000 的学费、且前面有 1–3 位计划数的行。
    """
    out = []
    for cells in rows:
        if len(cells) < 3:
            continue
        # 末尾必须是学费
        tail = re.sub(r"[,，元\s]", "", cells[-1])
        if not (_TUITION.match(tail) and 100 <= int(tail) <= 200000):
            continue
        # 首格必须是专业名
        major = re.sub(r"\s+", "", cells[0])
        if not major or not _MAJOR.match(major) or len(major) < 2:
            continue
        if any(k in major for k in ("合计", "小计", "总计", "专业", "学院")):
            continue
        # 中间的纯数字里，最后一个 1–3 位数是计划数（多列计划取第一个）
        nums = [c for c in cells[1:-1] if _COUNT.match(re.sub(r"\s+", "", c))]
        if not nums:
            continue
        out.append({
            "major_name": major,
            "plan_count": int(nums[0]),
            "duration": None,
            "tuition": int(tail),
            "subject_req": None,
            "remark": None,
            "category": next((c for c in cells[1:-1] if "科目" in c or "不限" in c), None),
        })
    return out


def _ocr_boxes(ocr, img_path: Path) -> list[tuple[float, float, float, str]]:
    """返回 (y中心, x左, x右, 文本)，保留坐标供列定位使用。"""
    result, _ = ocr(str(img_path))
    out = []
    for box, text, _score in result or []:
        ys = [p[1] for p in box]
        xs = [p[0] for p in box]
        out.append((sum(ys) / len(ys), min(xs), max(xs), text))
    out.sort()
    return out


def _parse_province_matrix(ocr, img_path: Path) -> list[dict]:
    """横向分省矩阵表解析（如衢州学院）。

    表结构（按 x 坐标分列）：
        学院 | 专业 | 合计 | 浙江 | 河北 | 山西 | … | 学制 | 学费标准（元/学年）

    OCR 的文本聚行会把 30 个省份的数字并成一格、也会把一个专业名拆成两行，
    所以这里不用文本行，改用**坐标定位**：
      1. 从表头行读出「浙江」列的 x 区间；
      2. 专业名 = x 在专业列区间内的文本；
      3. 浙江计划数 = x 落在浙江列区间的纯数字；
      4. 学费 = x 在学费列区间的数字。
    """
    items = _ocr_boxes(ocr, img_path)
    if not items:
        return []

    # 1. 定位省份表头（OCR 会把 30 个省名合成一格）
    prov_idx = None
    for i, (y, x0, x1, t) in enumerate(items):
        if "浙江" in t and any(p in t for p in ("河北", "山西", "上海", "江苏")):
            prov_idx = i
            break
    if prov_idx is None:
        return []

    # 省份名表头是一整串（OCR 把 30 个省名合成一格），按已知省名顺序切 x 位置
    order = ("浙江", "河北", "山西", "内蒙古", "辽宁", "吉林", "黑龙江", "上海",
             "江苏", "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南",
             "广东", "广西", "海南", "重庆", "四川", "贵州", "云南", "西藏",
             "陕西", "甘肃", "青海", "宁夏", "新疆")
    prov_y, px0, px1, prov_text = items[prov_idx]
    flat = re.sub(r"\s+", "", prov_text)
    # 每个省名在 flat 中的偏移 → 映射回原图 x
    offsets = []
    for p in order:
        i = flat.find(p)
        if i >= 0:
            offsets.append((i, p))
    offsets.sort()
    if not offsets or offsets[0][1] != "浙江":
        return []
    # 用字符宽度线性估算：prov_text 的 x 起点 → flat 偏移 → x
    scale = (px1 - px0) / max(1, len(flat))
    zj_i = offsets[0][0]
    nxt = offsets[1][0] if len(offsets) > 1 else len(flat)
    zj_x0 = px0 + zj_i * scale
    zj_x1 = px0 + nxt * scale

    # 2. 定位其它列的 x 区间（专业 / 合计 / 学制 / 学费）
    #    「学院」列是纵向合并单元格，文字竖排（x 很小），必须排除，
    #    否则「化学与材料工」会被当成专业名。
    major_x = None
    total_x = None
    dur_x = None
    fee_x = None
    dept_x = None
    for y, x0, x1, t in items:
        if y > prov_y + 30:
            break
        if t == "专业" and major_x is None:
            major_x = (x0, x1)
        elif t == "学院" and dept_x is None:
            dept_x = (x0, x1)
        elif t == "合计" and total_x is None and x0 < zj_x0:
            total_x = (x0, x1)
        elif t == "学制" and dur_x is None:
            dur_x = (x0, x1)
        elif "学费" in t and fee_x is None:
            fee_x = (x0, x1)
    if major_x is None:
        return []
    # 专业列的左边界不能越过学院列右边界
    if dept_x:
        major_x = (max(major_x[0], dept_x[1] + 4), major_x[1])

    def in_range(x0: float, x1: float, rng) -> bool:
        if not rng:
            return False
        c = (x0 + x1) / 2
        return rng[0] - 6 <= c <= rng[1] + 6

    # 3. 逐行归组
    rows: dict[int, list[tuple[float, float, float, str]]] = {}
    for it in items:
        if it[0] <= prov_y + 12:
            continue
        key = int(it[0] // 18)
        rows.setdefault(key, []).append(it)

    out = []
    for key in sorted(rows):
        cells = rows[key]
        major = ""
        plan = None
        dur = None
        fee = None
        for y, x0, x1, t in cells:
            tt = re.sub(r"\s+", "", t)
            if in_range(x0, x1, major_x) and len(tt) >= 2 and _MAJOR.match(tt):
                if len(tt) > len(major):
                    major = tt
            if in_range(x0, x1, (zj_x0, zj_x1)) and _COUNT.match(tt):
                plan = int(tt)
            if in_range(x0, x1, dur_x):
                dur = _norm_duration(tt)
            if in_range(x0, x1, fee_x):
                ft = re.sub(r"[,，元\s]", "", tt)
                if _TUITION.match(ft) and 100 <= int(ft) <= 200000:
                    fee = int(ft)
        if not major or major in ("合计", "小计", "总计"):
            continue
        if any(k in major for k in ("专业名称", "招生专业", "元/学年", "注：")):
            continue
        if plan is None and fee is None and dur is None:
            continue
        out.append({
            "major_name": major,
            "plan_count": plan,
            "duration": dur,
            "tuition": fee,
            "subject_req": None,
            "remark": None,
            "category": None,
        })
    return out


def _infer_tuition_column(items, hdr_y: float) -> tuple[float, str] | None:
    """表头缺学费列时，从数据区反推学费列的 x 锚点。

    判据：把数据区按 x 分桶，每桶里的文本都是 4–6 位数字且落在 1000–200000，
    且该桶的数字个数 ≥ 3（排除合计行与序号列）。
    """
    body = [(y, x0, x1, re.sub(r"\s+", "", t))
            for y, x0, x1, t in items if y > hdr_y + 40]
    if len(body) < 4:
        return None
    buckets: dict[int, list[str]] = {}
    for y, x0, x1, t in body:
        if not re.fullmatch(r"\d{4,6}", t):
            continue
        buckets.setdefault(int(x0 // 60), []).append(t)
    best = None
    for k, vals in buckets.items():
        if len(vals) < 2:
            continue
        if not all(1000 <= int(v) <= 200000 and int(v) % 50 == 0 for v in vals):
            continue
        if best is None or len(vals) > len(best[1]):
            best = (k, vals)
    if best is None:
        return None
    k = best[0]
    xs = [x0 for y, x0, x1, t in body
          if int(x0 // 60) == k and re.fullmatch(r"\d{4,6}", t)]
    if not xs:
        return None
    return (sum(xs) / len(xs), "tuition")


def _parse_by_columns(ocr, img_path: Path) -> list[dict]:
    """按表头 x 坐标切列的通用解析（表格图 OCR 后列位置仍可靠）。

    适用：表头文字被 OCR 拼成一格（如「历更类物类」），但各列的
    **x 区间**依然可以从表头文字的位置推断出来。

    流程：
      1. 找到表头行（同时出现「专业」和「学费」等字段名）；
      2. 用表头文字的 x 中心把图片切成若干列带；
      3. 每个数据行按 x 落带取单元格；
      4. 单元格内容按字段类型校验（学费 100–200000、计划数 1–3 位数、学制 X 年）。
    """
    items = _ocr_boxes(ocr, img_path)
    if not items:
        return []

    # 1. 找表头区：OCR 常把表头拆成多个框（专业名称 / 学制 / 学费 各一框），
    #    所以按 y 带聚合，要求同一带内同时出现「专业」和「学费」。
    hdr_y = None
    for y0, x00, x10, t0 in items:
        if y0 > 200:
            break
        tt0 = re.sub(r"\s+", "", t0)
        if "专业" not in tt0:
            continue
        band = [(y, x0, x1, re.sub(r"\s+", "", t))
                for y, x0, x1, t in items if abs(y - y0) <= 45]
        joined = "".join(b[3] for b in band)
        if _TUITION_HDR.search(joined):
            hdr_y = y0
            break
        # 表头没有学费字样（OCR 整格丢失）也可能是计划表：
        # 只要有「专业」+「学制」+「计划数」，同样按有表头处理，
        # 学费列随后由数据区反推。
        if "学制" in joined and ("计划" in joined or "人数" in joined
                                  or "划数" in joined):
            hdr_y = y0
            break
    if hdr_y is None:
        return []

    # 表头文字块（y 在表头区）
    hdr_blocks = [(y, x0, x1, re.sub(r"\s+", "", t))
                  for y, x0, x1, t in items if y <= hdr_y + 45]
    # 收集各列的 x 锚点
    anchors: list[tuple[float, str]] = []
    for y, x0, x1, tt in hdr_blocks:
        if "专业" in tt:
            anchors.append((x0, "major_name"))
        elif "学制" in tt:
            anchors.append((x0, "duration"))
        elif _TUITION_HDR.search(tt) or re.fullmatch(r"[（(]元[/／]?[学每]?[)）]?", tt):
            anchors.append((x0, "tuition"))
        elif "计划" in tt or "人数" in tt:
            anchors.append((x0, "plan_count"))
        elif "科目" in tt or "类别" in tt or "类" in tt:
            anchors.append((x0, "category"))
    if not any(a[1] == "major_name" for a in anchors):
        return []

    # 表头缺学费列时（OCR 把「学费」整格丢了，只剩「（/）」或「训划数训划数」），
    # 用数据区反推：找出「整列都是 4–6 位数、值域 1000–200000」的那一列。
    if not any(a[1] == "tuition" for a in anchors):
        cand = _infer_tuition_column(items, hdr_y)
        if cand is not None:
            anchors.append(cand)
    anchors.sort()

    # 2. 列带边界：以相邻锚点中点切分
    bounds = []
    for i, (ax, fld) in enumerate(anchors):
        lo = ax - 10
        hi = (ax + anchors[i + 1][0]) / 2 if i + 1 < len(anchors) else 10 ** 6
        bounds.append((lo, hi, fld))

    def classify(v: str, fld: str):
        tt = re.sub(r"\s+", "", v)
        if fld == "tuition":
            ft = re.sub(r"[,，元\s]", "", tt)
            if not (_TUITION.match(ft) and 100 <= int(ft) <= 200000):
                return None
            v = int(ft)
            # 真实学费是 50 的倍数（艺术类 10350、民办 27750 都以 50 结尾）；
            # 「6060」「6606」这类是 OCR 把 0 认成 6，会落在 50 的非整数倍上
            if v % 50:
                return None
            return v
        if fld == "plan_count":
            tt2 = _NUM_NOISE.sub("", tt)
            return int(tt2) if _COUNT.match(tt2) else None
        if fld == "duration":
            return _norm_duration(tt)
        if fld == "major_name":
            return tt if _MAJOR.match(tt) and len(tt) >= 2 else None
        return tt or None

    # 3. 数据行归组（按 y 聚类，容差随图高自适应）
    body = [it for it in items if it[0] > hdr_y + 30]
    if not body:
        return []
    tol = max(8.0, min(28.0, (body[-1][0] - body[0][0]) / max(1, len(body)) * 0.4))
    rows: dict[int, list] = {}
    for it in body:
        rows.setdefault(int(it[0] // tol), []).append(it)

    out = []
    for key in sorted(rows):
        cells = rows[key]
        rec = {"major_name": None, "plan_count": None, "duration": None,
               "tuition": None, "category": None}
        for y, x0, x1, t in cells:
            c = (x0 + x1) / 2
            for lo, hi, fld in bounds:
                if lo <= c < hi:
                    val = classify(t, fld)
                    if val is not None and rec[fld] in (None, "") :
                        rec[fld] = val
                    elif val is not None and fld == "major_name" and len(str(val)) > len(str(rec[fld] or "")):
                        rec[fld] = val
                    break
        major = rec["major_name"]
        if not major or major in ("合计", "小计", "总计"):
            continue
        if any(k in major for k in ("专业名称", "招生专业", "元/学年", "注：")):
            continue
        if rec["tuition"] is None and rec["plan_count"] is None and rec["duration"] is None:
            continue
        out.append({
            "major_name": major,
            "plan_count": rec["plan_count"],
            "duration": rec["duration"],
            "tuition": rec["tuition"],
            "subject_req": None,
            "remark": None,
            "category": rec["category"],
        })
    return out


def _is_zhejiang_page(head_rows: list[list[str]], is_zj_school: bool = False) -> bool:
    """判断这张图是不是浙江省计划表。

    一页多图的学校（如浙理工科艺）会把 27 个省的表格依次贴出，
    只有浙江那张与浙江招生单元对应；外省表灌进去会污染计划数。

    判据优先级：
    1. 标题里出现外省省名 → 不是浙江表。
    2. 标题里出现「浙江」→ 是浙江表。
    3. 标题没有省份信息 → 用 core_school.in_zj 判断（浙省高校默认是浙江表）。
    """
    text = re.sub(r"\s+", "", "".join("".join(r) for r in head_rows))
    if text:
        # 标题里带「浙江」→ 浙江表（含「浙江省」）
        if "浙江" in text:
            return True
        # 标题/表头里出现别的省名 → 可能是「XX省招生计划」单省表
        other = ("北京", "天津", "河北", "山西", "内蒙古", "辽宁", "吉林", "黑龙江",
                 "上海", "江苏", "安徽", "福建", "江西", "山东", "河南", "湖北",
                 "湖南", "广东", "广西", "海南", "重庆", "四川", "贵州", "云南",
                 "西藏", "陕西", "甘肃", "青海", "宁夏", "新疆")
        if any(p in text for p in other):
            return False
    # 标题无省份信息：浙省高校默认按浙江表处理（in_zj=1）
    return bool(is_zj_school)


def _load_school_major_names(con, school_id: str) -> list[str]:
    """该招生单位已有的专业名（2026 年），用于修复 OCR 截断的专业名。

    OCR 常把「产品设计（纺织品艺术设计）」识别成「品设计（纺织品艺术设计」，
    丢掉首字。库内已有官方专业名，用「库内名去掉括号部分后以 OCR 名为后缀」来补前缀。
    """
    try:
        rows = con.execute(
            "SELECT DISTINCT enroll_name FROM core_program WHERE year=2026 AND school_id=?",
            (school_id,))
    except Exception:
        return []
    return [r[0] for r in rows if r[0]]


def _ocr_cell_text(ocr, img_path, x0: float, x1: float, y: float,
                   half_h: float = 7.0) -> str:
    """裁单个单元格 → OCR，返回纯文本。

    用于「整图 OCR 漏掉孤立单字数字」的兜底：
    RapidOCR 的检测模型在 548px 宽的小图上会漏掉单独一个「9」「2」
    （浙江农林大学 2026 计划表实测漏 13 个计划数，其中 2 个是单数字）。
    单独裁出该格再识别，命中率明显高于整图。

    注意：这里把裁剪图以 **ndarray** 直接交给 OCR，不落盘。
    早期实现写临时 PNG 再删，一次运行删几十个文件会触发安全删除拦截。
    """
    try:
        import numpy as np
        from PIL import Image
    except Exception:
        return ""
    img_path = Path(img_path)
    try:
        im = Image.open(str(img_path)).convert("RGB")
    except Exception:
        return ""
    W, H = im.size
    a = max(0, int(x0))
    b = min(W, int(x1))
    t = max(0, int(y - half_h))
    d = min(H, int(y + half_h))
    if b - a < 6 or d - t < 6:
        return ""
    # RGB → BGR，与 cv2.imread 读文件时的通道顺序一致
    arr = np.array(im.crop((a, t, b, d)))[:, :, ::-1]
    try:
        res = ocr(arr)[0] or []
    except Exception:
        return ""
    return "".join(t2 for _b, t2, _s in res).strip()


def _row_tol(boxes: list[tuple], cap: float = 16.0, floor: float = 3.5,
             ratio: float = 0.55) -> float:
    """按实际行距自适应算行聚类容差。

    固定阈值只对某一种缩放成立：
      - 浙工大 PDF 渲染图（2200px 宽）行距约 40px，16px 合适；
      - 浙江农林官网图（548px 宽）行距只有 12.5px，16px 会把**两行合并成一行**，
        专业名与下一行的计划数错配，解析直接崩掉。
    用「相邻 y 间隙的中位数」估行距，取 55% 作为容差，再夹到 [floor, cap]。

    同一行内各格的 y 会有 0.5~2px 抖动，先滤掉 <=2px 的间隙再取中位数。
    """
    ys = sorted(b[0] for b in boxes)
    gaps: list[float] = []
    prev = None
    for y in ys:
        if prev is not None:
            d = y - prev
            if d > 2:
                gaps.append(d)
        prev = y
    if not gaps:
        return cap
    gaps.sort()
    med = gaps[len(gaps) // 2]
    return max(floor, min(cap, med * ratio))


def _repair_major_names(items: list[dict], known: list[str]) -> None:
    """就地修复被 OCR 截断的专业名（只补前缀，不改中间内容）。"""
    if not known:
        return
    # 已知名的「短前缀」索引：品设计（纺织品艺术设计 → 需要找 "产品设计（纺织品艺术设计"
    # 这里用「去掉尾部括号内容后的名字」作为候选短名
    cands: list[tuple[str, str]] = []
    for n in known:
        base = re.split(r"[（(]", n)[0]
        if base and len(base) >= 3:
            cands.append((base, n))
    for it in items:
        m = it.get("major_name") or ""
        if not m:
            continue
        # 括号前的部分是否正好是某已知专业名的真后缀
        head = re.split(r"[（(]", m)[0]
        if not head or len(head) < 2:
            continue
        hit = None
        for base, full in cands:
            if len(base) > len(head) and base.endswith(head) and base.startswith(head[0]):
                # 前缀补齐后应与 OCR 到的尾部一致
                cand = base
                if len(cand) > len(head):
                    hit = (cand, full)
                    break
        if hit:
            cand, full = hit
            it["major_name"] = cand + m[len(head):]
        else:
            # 整体是某已知名的真后缀（如「品设计（纺织品艺术设计」→ 「产品设计（纺织品艺术设计」）
            for base, full in cands:
                if len(full) > len(m) and full.endswith(m) and full.startswith(m[0]):
                    it["major_name"] = full
                    break


def _parse_aligned_columns(ocr, img_path: Path) -> list[dict]:
    """按列 x 坐标解析「右对齐数字列」型表格（浙江工业大学型）。

    这类表的判定特征：表头能识别出「专业名称 / 批次 / 选考科目 / 计划数 / 备注」，
    且**计划数是一列右对齐的纯数字**（各数字的右边界几乎相同）。
    文字行解析会因 OCR 随机丢格而错位（浙工大 50 行丢 7 行），
    但坐标是稳定的：只要按表头 x 锚点切列，每行独立取值，互不影响。

    流程：
      1. 从 OCR 框里找表头行（y 最小的一批），记录各字段的 x 区间
      2. 由相邻锚点中点切出各列边界
      3. 把所有框按 y 聚成行，每行按 x 落列
      4. 逐行取值
    """
    boxes = _ocr_boxes(ocr, img_path)
    if not boxes:
        return []
    # 行距自适应：小图（548px 宽）行距仅 12.5px，固定 16px 会把两行并成一行。
    tol_row = _row_tol(boxes)
    tol_hdr = max(tol_row, min(28.0, tol_row * 1.8))
    # 单格重试只对**低分辨率图**开放。
    # 检测模型漏字是分辨率问题：548px 的图会漏掉孤立单字「9」「2」，
    # 而 2200px 的 PDF 渲染图字字都认得出，此时重试只会把相邻列的框边缘数字
    # 读进来，造成计划数虚增（浙江工业大学曾因此从 2,556 涨到 2,633，
    # 官方小计是 2,544）。
    try:
        from PIL import Image as _Im
        with _Im.open(str(img_path)) as _im:
            _img_w = _im.size[0]
    except Exception:
        _img_w = 10 ** 6
    allow_cell_retry = _img_w < 900
    # 1) 找表头：含「专业名称」或「招生专业」且含「计划数」的一批框
    hdr_cands = [b for b in boxes if "专业名称" in b[3] or "招生专业" in b[3]]
    if not hdr_cands:
        return []
    hdr_y = min(b[0] for b in hdr_cands)
    band = [b for b in boxes if abs(b[0] - hdr_y) <= 45]
    hdr_text = "".join(b[3] for b in band)
    if not ("计划" in hdr_text or "人数" in hdr_text):
        return []
    # 「招生人数」被 OCR 拆成上下两格（「招生」+「计划数」），所以计划数列
    # 可能在 y 方向偏一点；放宽带高再取一次。
    # 表头常分两行（「学费」在上、「(元/年)」在下，同一列）。
    # 直接按框收集会产生两个同列锚点，把列边界算歪。
    # 先把 x 区间重叠、且**垂直相邻**（间距小于表头行高）的框合并成一条表头条。
    # 垂直间距限制很重要：否则会把第一行数据也吸进表头
    # （浙大城市学院「招生专业」曾吸进「计算机科学与技术(拔尖创新班)」）。
    # 表头聚簇：按 x 区间把表头框聚成「列簇」，每簇取 y 最小的框作表头文字。
    # 不做文字拼接 —— 拼接会把第一行数据吸进表头
    # （浙大城市学院「招生专业」曾吸进「计算机科学与技术(拔尖创新班)」）。
    #
    # 还要排除**整表标题**框：标题横跨全表宽度且比表头高 50px 以上，
    # 它的 x 区间会把所有表头格吸进同一个簇（浙江工业大学标题 x=226~1698）。
    # 表头本身可能占两行（「招生」在上、「计划数」在下，相隔约 22px），
    # 所以纵向窗口放宽到 60；但**数据行**会在 40px 内出现，
    # 必须用「表头文字特征」把数据行剔掉。
    band = []
    for b in boxes:
        y, x0, x1, t = b
        if abs(y - hdr_y) > 60:
            continue
        width = x1 - x0
        # 整表标题：横跨全表宽度且比表头高 20px 以上
        if width > 400 and y < hdr_y - 20:
            continue
        band.append(b)
    # 表头关键字白名单：只保留含这些词的框作为表头候选
    hdr_keys = ("专业名称", "招生专业", "专业", "序号", "批次", "类别", "科类",
                "选考", "科目", "计划", "人数", "招生", "学费", "收费", "元",
                "学制", "年限", "备注", "说明")
    hdr_band = [b for b in band
                if any(k in re.sub(r"\s+", "", b[3]) for k in hdr_keys)]
    # 若过滤后锚点不够，退回原始 band
    if len(hdr_band) < 3:
        hdr_band = band
    # 聚簇条件：x 区间重叠 **且** 垂直间距足够小（同一列的上下两格）。
    # 只按 x 重叠会把数据行吸进表头簇（浙江工业大学「计划数」簇曾吸进
    # 第一行的备注，簇 x 变成 1034~1698，锚点中心跑到备注列）。
    # 表头上下两格间距约 22px；数据行距表头约 40px。
    clusters: list[dict] = []
    for y, x0, x1, t in sorted(hdr_band, key=lambda b: b[0]):
        tt = re.sub(r"\s+", "", t)
        placed = False
        for cl in clusters:
            if x0 <= cl["x1"] + 18 and cl["x0"] <= x1 + 18:
                gap = abs(y - cl["y0"])
                if gap <= tol_hdr:
                    cl["x0"] = min(cl["x0"], x0)
                    cl["x1"] = max(cl["x1"], x1)
                    cl["items"].append((y, tt))
                    placed = True
                break
        if not placed:
            clusters.append({"x0": x0, "x1": x1, "y0": y,
                             "items": [(y, tt)]})
    merged: list[tuple[float, float, float, str]] = []
    for cl in clusters:
        items = sorted(cl["items"])
        head = items[0][1]
        # 「招生人数」被 OCR 拆成上下两格：上格「招生」、下格「计划数」。
        # 只取最上一格会丢掉「计划数」，导致计划数列没有锚点。
        # 若最上一格不含字段关键词，则把同列下一格也纳入表头文字。
        if not any(k in head for k in ("专业", "计划", "人数", "批次", "类别", "科类",
                                       "选考", "科目", "学费", "收费", "学制", "年限",
                                       "备注", "说明", "序号", "元")) and len(items) > 1:
            head = head + items[1][1]
        merged.append((items[0][0], cl["x0"], cl["x1"], head))
    # 簇里可能混进数据行（x 重叠但垂直距离大，自己成簇）。
    # 表头文字都很短（<=8 字），数据单元格往往很长；用长度过滤掉。
    merged = [m for m in merged if len(m[3]) <= 10]
    anchors: dict[str, float] = {}
    for y, x0, x1, tt in merged:
        if "专业名称" in tt or "招生专业" in tt:
            anchors.setdefault("major", (x0 + x1) / 2)
        elif "选考科目" in tt or "科目要求" in tt or "选考科目范围" in tt:
            anchors.setdefault("subj", (x0 + x1) / 2)
        elif re.search(r"计划数|人数|招生人数", tt) or \
                tt.strip() in ("招生计划", "计划", "计划数", "招生计划数"):
            anchors.setdefault("plan", (x0 + x1) / 2)
        elif "学费" in tt or "收费" in tt or re.search(r"[（(]元", tt):
            anchors.setdefault("tuition", (x0 + x1) / 2)
        elif "学制" in tt or "年限" in tt:
            anchors.setdefault("duration", (x0 + x1) / 2)
        elif "批次" in tt or "类别" in tt or "科类" in tt:
            anchors.setdefault("batch", (x0 + x1) / 2)
        elif "备注" in tt or "说明" in tt:
            anchors.setdefault("remark", (x0 + x1) / 2)
        elif "序号" in tt:
            anchors.setdefault("seq", (x0 + x1) / 2)
    if "major" not in anchors or "plan" not in anchors:
        return []
    # 「类别」列在这类表里可能是**纵向合并单元格**（普通类横跨所有行），
    # 只有首行有文字，表头锚点落在最左边，会把后续行的专业名左边界框死
    # （浙大城市学院「自动化」中心 x=146 < 专业列左界 149，被判给类别列）。
    # 但「批次」列也常在左边（浙江工业大学），而且是**逐行**数据列，不能删。
    # 判据：表头文字是「类别」且该列在 major 左侧 → 合并列，剔除；
    #       表头文字是「批次」→ 逐行列，保留。
    if "batch" in anchors and anchors["batch"] < anchors["major"] - 20:
        batch_hdr = next((m[3] for m in merged if "批次" in m[3] or "类别" in m[3]
                          or "科类" in m[3]), "")
        if "类别" in batch_hdr or "科类" in batch_hdr:
            del anchors["batch"]
    # 2) 列边界 = 相邻锚点中点
    keys = sorted(anchors, key=lambda k: anchors[k])
    bounds: list[tuple[float, float, str]] = []
    for i, k in enumerate(keys):
        lo = (anchors[keys[i - 1]] + anchors[k]) / 2 if i else 0.0
        hi = (anchors[k] + anchors[keys[i + 1]]) / 2 if i + 1 < len(keys) else 10 ** 6
        bounds.append((lo, hi, k))
    # 3) 按 y 聚行：先按 y 排序，再贪心成链。
    # 旧写法「找第一个 y 差<=16 的行」会在顺序不对时把框归错行。
    rows: list[tuple[float, list[tuple[float, float, str]]]] = []
    for b in sorted(boxes, key=lambda b: b[0]):
        if rows and abs(rows[-1][0] - b[0]) <= tol_row:
            rows[-1][1].append((b[1], b[2], b[3]))
        else:
            rows.append((b[0], [(b[1], b[2], b[3])]))
    # 4) 逐行取值
    out: list[dict] = []
    for ry, cells in rows:
        if ry <= hdr_y + max(tol_hdr, 8):
            continue
        vals: dict[str, str] = {}
        for x0, x1, t in cells:
            tt = re.sub(r"\s+", "", t)
            cx = (x0 + x1) / 2
            hit = None
            for lo, hi, k in bounds:
                if lo <= cx < hi:
                    hit = k
                    break
            if hit is None:
                # OCR 常把单元格数字与表格竖线合并成一个框，x 区间会被拉得很宽
                # （浙大城市学院「74」框 x=265~575，中心落到专业列左边）。
                # 数字列是右对齐的，用「右边界与列右界的距离」兜底归属。
                if re.fullmatch(r"\d{1,4}", tt):
                    for lo, hi, k in bounds:
                        if abs(x1 - hi) < abs(x1 - lo) and (hi - lo) < 200:
                            hit = k
                            break
            if hit:
                # 同一列可能有多格（如备注文字的 x 中心落进计划数列）。
                # **纯数字优先**：计划数/学费列只接受数字，非数字让位。
                if hit in ("plan", "tuition") and re.fullmatch(r"\d{1,6}", tt):
                    vals[hit] = tt
                else:
                    vals.setdefault(hit, tt)
                continue
            # 区间归属失败：改用「最近锚点」判定。
            # 起因：类别列的表头锚点只覆盖首行文字，但后续行的专业名会左移到
            # 类别列范围内（浙大城市学院「自动化」中心 x=146 < 专业列左界 149），
            # 区间法把它判给类别列，专业名就丢了。
            # 最近锚点在这种「合���单元格」表上更稳。
            if anchors:
                hit = min(anchors, key=lambda k: abs(anchors[k] - cx))
                # 只在距离明显小于到次近锚点时采信，避免串列
                ds = sorted(abs(anchors[k] - cx) for k in anchors)
                if len(ds) >= 2 and ds[0] <= ds[1] * 0.62:
                    vals.setdefault(hit, tt)
        major = vals.get("major", "")
        if not major or len(major) < 2:
            continue
        if any(k in major for k in ("合计", "小计", "总计", "专业名称", "序号")):
            continue
        # 表尾注释行（「注：…」「1.…」「2.每学年实际学费…」）不是专业名
        if re.match(r"^[\d.、]|^注[:：]|^备注[:：]", major):
            continue
        # 「艺术类（统考批）」这类跨行合���标题被 OCR 切成碎片（'批)'）
        if len(major) <= 3 and (major.endswith(")") or major.endswith("）")):
            continue
        plan_s = vals.get("plan", "")
        plan = int(plan_s) if re.fullmatch(r"\d{1,4}", plan_s) else None
        fee_s = vals.get("tuition", "")
        fee = int(fee_s) if re.fullmatch(r"\d{2,6}", fee_s) and 100 <= int(fee_s) <= 200000 else None
        dur_s = vals.get("duration", "")
        dur = int(dur_s) if re.fullmatch(r"[1-9]", dur_s) else None
        # 兜底：整图 OCR 漏掉孤立单字数字时，单独裁该格再识别一次。
        # **只在「该格完全没有被 OCR 框覆盖」时才做**。
        # 若该格已有框但内容不是数字（空白、'/'、'-'），说明源表本来就没有数字，
        # 此时重试会把相邻列的框边缘数字读进来，导致计划数虚增
        # （浙江工业大学合计曾因此从 2,556 涨到 2,633，官方小计是 2,544）。
        plan_cell_seen = any(
            abs((c[0] + c[1]) / 2 - anchors["plan"]) <= 30 for c in cells
        ) if "plan" in anchors else True
        if plan is None and allow_cell_retry and "plan" in anchors and not plan_cell_seen:
            pcx = anchors["plan"]
            txt = _ocr_cell_text(ocr, img_path, pcx - 30, pcx + 30, ry,
                                 half_h=max(5.0, tol_row))
            if re.fullmatch(r"\d{1,4}", txt or ""):
                plan = int(txt)
        fee_cell_seen = any(
            abs((c[0] + c[1]) / 2 - anchors["tuition"]) <= 45 for c in cells
        ) if "tuition" in anchors else True
        if fee is None and allow_cell_retry and "tuition" in anchors and not fee_cell_seen:
            fcx = anchors["tuition"]
            txt = _ocr_cell_text(ocr, img_path, fcx - 45, fcx + 45, ry,
                                 half_h=max(5.0, tol_row))
            if re.fullmatch(r"\d{2,6}", txt or "") and 100 <= int(txt) <= 200000:
                fee = int(txt)
        out.append({
            "major_name": major,
            "plan_count": plan,
            "duration": dur,
            "tuition": fee,
            "subject_req": vals.get("subj") or None,
            "remark": vals.get("remark") or None,
            "category": vals.get("batch") or None,
        })
    return out

# ---------------------------------------------------------------------------
# 第六种表型：宽表多区块（浙江万里学院型）
#
# 结构：一张表里横向排了 ~28 个省份区块，每省下面还有「历史/物理/文科/理科/综合」
# 等子列。浙江万里 2026 的计划表长这样：
#   专业名称 | 浙江省(普通类/三位一体/艺术) | 新高考省份科目 | 省外 | 小计 | 河南 | ...
#   ...                              | 学费标准(万元/学年)
#
# 难点：
#   1. 子列极多（60+ 列），任何「按表头关键词配列」的思路都会串列。
#   2. 学费单位是「万元/学年」（6.5 = 65000 元），不能按元解析。
#   3. 专业名带方向括号，且 OCR 会把「广告学（中外合作办学）」拆成两格。
#
# 解法：完全用 x 坐标切列，绕开表头语义：
#   - 找「浙江省」这个一级表头框（colspan 覆盖 3 个子列）→ 它的 x 区间就是浙江区块。
#   - 在该区间内找「普通类」子表头 → 该子列的 x 中心就是浙江普通类计划数列。
#   - 找「新高考省份科目」表头 → 选考科目列。
#   - 找「学费标准」表头 → 学费列（万元 → ×10000）。
#   - 专业名 = 最左侧那一列（x 最小且内容是中文）。
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 第六种表型：宽表多区块（浙江万里学院型）
#
# 结构：一张表里横向排了 ~28 个省份区块，每省下面还有「历史/物理/文科/理科/综合」
# 等子列。浙江万里 2026 的计划表长这样：
#   专业名称 | 浙江省(普通类/三位一体/艺术) | 新高考省份科目 | 省外 | 小计 | 河南 | ...
#   ...                              | 学费标准(万元/学年)
#
# 难点：
#   1. 子列极多（60+ 列），任何「按表头关键词配列」的思路都会串列。
#   2. 学费单位是「万元/学年」（6.5 = 65000 元），不能按元解析。
#   3. 专业名带方向括号，且 OCR 会把「广告学（中外合作办学）」拆成两格。
#
# 解法：完全用 x 坐标切列，绕开表头语义：
#   - 找「浙江省」这个一级表头框 → 它的 x 区间就是浙江区块。
#   - 在该区间内找「普通类」子表头 → 该子列的 x 中心就是浙江普通类计划数列。
#   - 找「新高考省份科目」表头 → 选考科目列。
#   - 找「学费标准」表头 → 学费列（万元 → ×10000）。
#   - 专业名 = 最左侧那一列（x 最小且内容是中文）。
# ---------------------------------------------------------------------------

_PROV_NAMES = ("海南", "江苏", "河北", "湖北", "湖南", "福建", "广东", "重庆",
               "辽宁", "安徽", "陕西", "贵州", "内蒙古", "河南", "云南", "黑龙江",
               "甘肃", "山西", "四川", "江西", "吉林", "广西", "山东", "新疆",
               "北京", "天津", "上海", "西藏", "青海", "宁夏")


# ---------------------------------------------------------------------------
# 反色表头补采
#
# 有些高校的计划表用「深色底 + 白字」做一级表头（浙江万里学院就是这种：
# 青色带里写「浙江省 / 新高考省份科目 / 省外」）。RapidOCR 对这种**反色文字**
# 识别率极低甚至完全漏掉 —— 万里那张图 369 个框里，一个一级表头都没识别到，
# 只有第二行黑字子表头（普通类 / 三位一体 / 艺术）被认出来。
#
# 解法：把深色表头带单独裁出来做**反色处理**（白底黑字）再 OCR 一次，
# 把补出来的锚点按原图坐标合并回框列表。
# ---------------------------------------------------------------------------

def _ocr_inverted_slices(ocr, img_path: Path, ref: tuple,
                          x_from: int = 0, x_to: int = 0,
                          slice_w: int = 180) -> list[tuple]:
    """反色表头带 + 切片 OCR → 返回 (y, x0, x1, text)，坐标为原图坐标。

    ref = 表头底色 (r,g,b)。x_from/x_to 为搜索范围（0 表示自动）。
    """
    try:
        from PIL import Image, ImageOps
    except Exception:
        return []
    img_path = Path(img_path)
    try:
        im = Image.open(str(img_path)).convert("RGB")
    except Exception:
        return []
    W, H = im.size
    px = im.load()
    r0, g0, b0 = ref

    # 定位表头带：顶部 30% 里与 ref 匹配率高的连续行
    rows: list[int] = []
    step = max(1, H // 300)
    for y in range(0, int(H * 0.30), step):
        hit = 0
        tot = 0
        for x in range(0, W, max(1, W // 250)):
            r, g, b = px[x, y]
            tot += 1
            if abs(r - r0) < 50 and abs(g - g0) < 50 and abs(b - b0) < 50:
                hit += 1
        if tot and hit / tot > 0.5:
            rows.append(y)
    if not rows:
        return []
    y0 = max(0, rows[0] - 6)
    y1 = min(H, rows[-1] + 6)
    if x_to <= 0:
        x_to = W
    if x_from <= 0:
        x_from = 200

    out: list[tuple] = []
    try:
        import numpy as np
    except Exception:
        return []
    # 切片重叠 40%：一个表头词可能被切成两半（「新高考省份科」+「目省外」），
    # 重叠区能保证完整词至少落在某个切片里。
    step = max(60, int(slice_w * 0.6))
    for a in range(x_from, x_to, step):
        b = min(x_to, a + slice_w)
        if b - a < 30:
            break
        crop = im.crop((a, y0, b, y1))
        inv = ImageOps.invert(crop).convert("L")
        w, h = inv.size
        inv = inv.resize((max(1, w * 4), max(1, h * 4)), Image.LANCZOS)
        # ndarray 直传，不落盘（落盘+删除会触发安全删除拦截）
        arr = np.array(inv.convert("RGB"))[:, :, ::-1]
        try:
            res = ocr(arr)[0] or []
        except Exception:
            res = []
        txt = "".join(t for _bx, t, _s in res).strip()
        if txt:
            out.append((y0 + (y1 - y0) / 2, a, b, txt))
    return out


# ---------------------------------------------------------------------------
# 第六种表型：宽表多区块（浙江万里学院型）
#
# 结构：一张表里横向排了 ~28 个省份区块，每省下面还有「历史/物理/文科/理科/综合」
# 等子列。浙江万里 2026 的计划表长这样：
#   专业名称 | 浙江省(普通类/三位一体/艺术) | 新高考省份科目 | 省外 | 小计 | 河南 | ...
#   ...                              | 学费标准(万元/学年)
#
# 难点：
#   1. 子列极多（60+ 列），任何「按表头关键词配列」的思路都会串列。
#   2. 学费单位是「万元/学年」（6.5 = 65000 元），不能按元解析。
#   3. 专业名带方向括号，且 OCR 会把「广告学（中外合作办学）」拆成两格。
#   4. 一级表头是深青底白字，RapidOCR 整行漏识别 —— 靠 _ocr_inverted_slices
#      反色切片单独采。
#
# 解法：完全用 x 坐标切列，绕开表头语义：
#   - 一级表头锚点（反色切片采）：「浙江省」「新高考省份科目」「省外」「学费标准」
#   - 二级表头锚点（常规 OCR）：「普通类」「三位一体」「艺术」
#   - 专业名 = 最左侧那一列
#   - 学费万元 → ×10000
# ---------------------------------------------------------------------------

_PROV_NAMES = ("海南", "江苏", "河北", "湖北", "湖南", "福建", "广东", "重庆",
               "辽宁", "安徽", "陕西", "贵州", "内蒙古", "河南", "云南", "黑龙江",
               "甘肃", "山西", "四川", "江西", "吉林", "广西", "山东", "新疆",
               "北京", "天津", "上海", "西藏", "青海", "宁夏")


# ---------------------------------------------------------------------------
# 第七种表型：双轨高职计划表（浙江工业职业技术学院型）
#
# 高职院校的浙江计划表常把「普高生源」和「中职生源」并列成两组列：
#   分院 | 专业 | 面向普高[普通类(省内)] | 面向中职[单独考试 | 类别]
#
# 难点：
#   1. 表头是多层合并单元格（面向普高 / 普通类 / （省内）三层叠在一列上），
#      没有「计划数」字样，_parse_aligned_columns 的锚点全部落空。
#   2. 我们只取「普通类（省内）」这一列作为浙江普通类计划数 ——
#      「单独考试」是面向中职的招生，与普高生源不是同一批计划，
#      混进来会把计划数放大一倍。
#   3. 没有学费列。
#
# 解法：用「普通类」表头框的 x 区间定位计划列；专业名取最左侧中文列；
#       「类别」列（机械类/计算机类/…）作 category 备查。
# ---------------------------------------------------------------------------

def _parse_two_track_columns(ocr, img_path: Path) -> list[dict]:
    """双轨高职计划表：只取「普通类（省内）」计划数。"""
    boxes = _ocr_boxes(ocr, img_path)
    if not boxes:
        return []

    def norm(t: str) -> str:
        return re.sub(r"\s+", "", t or "")

    # 必须同时存在「普通类」和「类别」表头，才认定是这种表型
    pxt = None
    cat_hdr = None
    for b in boxes:
        nt = norm(b[3])
        if nt in ("普通类", "普通类（省内）", "普通类(省内)") and pxt is None:
            pxt = b
        if nt == "类别" and cat_hdr is None:
            cat_hdr = b
    if pxt is None or cat_hdr is None:
        return []
    plan_y, plan_x0, plan_x1, _ = pxt

    # 专业列表头：文字为「专业」或含「专业」且宽度较窄的表头框
    major_hdr = None
    for b in boxes:
        nt = norm(b[3])
        if nt in ("专业", "招生专业", "专业名称") and b[0] < plan_y + 40:
            if major_hdr is None or b[0] < major_hdr[0]:
                major_hdr = b
    if major_hdr is None:
        return []
    # 分院列（最左侧）的右边界：用来把「分院」文字排除在专业名候选之外。
    # 不能用固定 x 阈值 —— 专业名的左边界与专业列表头的左边界常有几像素偏差，
    # 卡死阈值会漏行（浙江工业职院「工业机器人技术」x0=178 卡在 179 边界外）。
    fy_x1 = 0.0
    for b in boxes:
        if norm(b[3]) in ("分院", "院系", "学院", "系部"):
            fy_x1 = max(fy_x1, b[2])
    major_min_x = fy_x1 + 15 if fy_x1 else 0.0

    tol_row = _row_tol(boxes)
    rows: list[tuple[float, list[tuple]]] = []
    for b in sorted(boxes, key=lambda b: b[0]):
        if rows and abs(rows[-1][0] - b[0]) <= tol_row:
            rows[-1][1].append(b)
        else:
            rows.append((b[0], [b]))

    out: list[dict] = []
    for ry, cells in rows:
        if ry <= plan_y + tol_row:
            continue
        # 专业名：x 在「分院列右界」与「计划列左界」之间的最左中文文本
        cands = [c for c in cells if major_min_x <= c[1] < plan_x0 - 5]
        if not cands:
            continue
        cands.sort(key=lambda c: c[1])
        major = norm(cands[0][3])
        if len(major) < 2 or not re.search(r"[\u4e00-\u9fff]", major):
            continue
        if any(k in major for k in ("合计", "小计", "总计", "专业", "分院", "序号")):
            continue

        # 计划数：x 落在「普通类」列区间内的纯数字
        plan = None
        for c in cells:
            ccx = (c[1] + c[2]) / 2
            if plan_x0 - 20 <= ccx <= plan_x1 + 20:
                s = norm(c[3])
                if re.fullmatch(r"\d{1,4}", s):
                    plan = int(s)
                    break
        if plan is None:
            txt = _ocr_cell_text(ocr, img_path, plan_x0 - 20, plan_x1 + 20, ry,
                                 half_h=max(5.0, tol_row))
            if re.fullmatch(r"\d{1,4}", txt or ""):
                plan = int(txt)

        # 类别（机械类/计算机类/…），备查
        cat = None
        ccx_cat = (cat_hdr[1] + cat_hdr[2]) / 2
        for c in cells:
            if abs((c[1] + c[2]) / 2 - ccx_cat) < 70:
                s = norm(c[3])
                if s and not re.fullmatch(r"\d{1,4}", s):
                    cat = s
                    break

        if plan is None and not cat:
            continue
        out.append({
            "major_name": major,
            "plan_count": plan,
            "duration": None,
            "tuition": None,
            "subject_req": None,
            "remark": None,
            "category": cat,
        })
    return out


def _parse_wide_multi_block(ocr, img_path: Path) -> list[dict]:
    """宽表多区块：浙江万里学院型。只取浙江区块 + 选考科目 + 学费。"""
    boxes = _ocr_boxes(ocr, img_path)
    if not boxes:
        return []

    def norm(t: str) -> str:
        return re.sub(r"\s+", "", t or "")

    # --- 一级表头（反色）锚点 ---
    # 学费列可能在图的**最右侧**（万里图的「学费标准」在 x≈5000），
    # 必须扫全宽而不是只扫左半部分。
    hdr1: list[tuple] = []
    for ref in ((65, 161, 175), (31, 119, 180), (0, 112, 192), (68, 114, 196),
                (46, 117, 182), (22, 113, 175)):
        hdr1 = _ocr_inverted_slices(ocr, img_path, ref)
        if any("浙江" in norm(t[3]) for t in hdr1):
            break
        hdr1 = []
    if not hdr1:
        return []
    hdr1_text = "".join(t[3] for t in hdr1)

    # 浙江省 的一级表头（可能切片截断成「浙江省」）
    zj_anchor = None
    for t in hdr1:
        if "浙江省" in norm(t[3]) or norm(t[3]) == "浙江":
            zj_anchor = t
            break
    if zj_anchor is None:
        return []
    zj_x0, zj_x1 = zj_anchor[1], zj_anchor[2]

    # 新高考省份科目（选考科目列）
    subj_cx = None
    for t in hdr1:
        nt = norm(t[3])
        if ("科目" in nt) and ("高考" in nt or "选考" in nt or "省份" in nt):
            subj_cx = (t[1] + t[2]) / 2
            break

    # 学费列（万元/学年）
    fee_cx = None
    fee_wan = False
    for t in hdr1:
        nt = norm(t[3])
        if "学费" in nt:
            fee_cx = (t[1] + t[2]) / 2
            fee_wan = "万元" in nt
            break
    if fee_cx is not None and not fee_wan:
        # 单位行「(万元/学年)」在白色子表头行里，OCR 常识别成「/学年)」
        # （括号和「万元」被丢）。只要同一列下方出现「学年」就认定是万元单位。
        for b in boxes:
            y, x0, x1, t2 = b
            if "学年" in norm(t2) and abs((x0 + x1) / 2 - fee_cx) < 120:
                fee_wan = True
                break

    # --- 二级表头（常规 OCR）：普通类 ---
    sub_cands = []
    for b in boxes:
        y, x0, x1, t = b
        nt = norm(t)
        if nt in ("普通类", "三位一体", "三位一体招生", "艺术", "艺术类"):
            # 普通类/三位一体/艺术 都在浙江省区块内
            if zj_x0 - 60 <= x0 <= zj_x1 + 60:
                sub_cands.append(b)
    pxt = next((b for b in sub_cands if norm(b[3]) == "普通类"), None)
    if pxt is None:
        return []
    plan_y, plan_x0, plan_x1, _ptxt = pxt

    # --- 行聚类：按 y 排序后链式聚合 ---
    body = [b for b in boxes if b[0] > plan_y + 8]
    rows: list[tuple[float, list[tuple]]] = []
    for b in sorted(body, key=lambda b: b[0]):
        if rows and abs(rows[-1][0] - b[0]) <= 18:
            rows[-1][1].append(b)
        else:
            rows.append((b[0], [b]))

    out: list[dict] = []
    for y, cells in rows:
        left = [c for c in cells if c[1] < plan_x0 - 5]
        if not left:
            continue
        left.sort(key=lambda c: c[1])
        major = (left[0][3] or "").strip()
        rest = left[1:]
        if rest and norm(rest[0][3])[:1] in ("（", "("):
            major = major + rest[0][3]
            for extra in rest[1:]:
                major += extra[3]
        if len(major) < 2:
            continue
        if any(k in major for k in ("合计", "小计", "总计", "专业名称", "序号", "注：")):
            continue
        if re.match(r"^[\d.、]", major):
            continue

        def pick(cx_lo: float, cx_hi: float):
            for c in cells:
                ccx = (c[1] + c[2]) / 2
                if cx_lo <= ccx < cx_hi:
                    return (c[3] or "").strip()
            return None

        plan_s = pick(plan_x0 - 30, plan_x1 + 30)
        plan = int(plan_s) if plan_s and re.fullmatch(r"\d{1,4}", plan_s) else None

        subj = None
        if subj_cx is not None:
            for c in sorted(cells, key=lambda c: c[1]):
                ccx = (c[1] + c[2]) / 2
                if abs(ccx - subj_cx) < 110:
                    txt = (c[3] or "").strip()
                    if txt and not re.fullmatch(r"\d{1,4}", txt):
                        subj = txt
                        break

        fee = None
        if fee_cx is not None:
            fee_s = pick(fee_cx - 80, fee_cx + 80)
            if fee_s and re.fullmatch(r"\d{1,3}(\.\d)?", fee_s):
                v = float(fee_s)
                fee = int(round(v * 10000)) if fee_wan else int(v)
                if fee < 1000 or fee > 200000:
                    fee = None

        if plan is None and fee is None and not subj:
            continue
        out.append({
            "major_name": major,
            "plan_count": plan,
            "duration": None,
            "tuition": fee,
            "subject_req": subj,
            "remark": None,
            "category": "普通类",
        })
    return out

def _looks_like_anchor_table(rows: list[list[str]], header: dict[str, int]) -> bool:
    """判断是否属于「专业名 + 批次 + 选考科目 + 计划数(+备注)」的锚点型表。

    特征：表头含「批次」或「选考科目」列，且专业名列不是最左列（前面有序号列）。
    这种表的行宽在 OCR 丢格后大幅波动，固定列号不可靠，必须走锚点法。
    """
    if "major_name" not in header:
        return False
    if header["major_name"] == 0:
        return False
    if not ({"category", "subject_req"} & set(header.keys())):
        return False
    return True


def _realign_by_anchor(grid: list[list[str]], header: dict[str, int]) -> list[list[str]]:
    """以专业名为锚点重排每行，使各列重新对齐。

    行结构（浙江工业大学型）：
        [序号?] 专业名 批次 选考科目 计划数 [备注?]
    锚点识别：行内第一个「长度>=3 且含中文且不是纯数字也不是批次/选考词」的格。
    识别到锚点后，向右的格按 [批次, 选考科目, 计划数, 备注] 依次落位；
    纯数字且位于锚点左侧的格视为序号丢弃。
    """
    # 批次值以「普通类平行录取」「普通类」等开头；选考科目以「不提科目要求」
    # 「物理,化学(...)」等开头。两者都有明显词首特征，用前缀判定最稳。
    batch_re = re.compile(r"^(普通类|提前|艺术类|第一批次|第二批次|本科批|专科批|高职)")
    subj_re = re.compile(r"^(不提科目要求|物理|化学|历史|政治|地理|生物|技术|不限|选考|文理)")
    out = []
    width = max(header.values()) + 1
    for c in grid:
        cells = [re.sub(r"\s+", "", x or "") for x in c]
        # 找锚点：第一个「长度>=3、含中文、非纯数字、非批次/选考/表头词」的格。
        # 注意必须用「第一个」而不是「最长的」——专业名后面可能跟着更长的备注。
        anchor_i = None
        for i, t in enumerate(cells):
            if len(t) < 3 or not re.search(r"[\u4e00-\u9fa5]", t):
                continue
            if re.fullmatch(r"\d{1,4}", t):
                continue
            if batch_re.match(t) or subj_re.match(t):
                continue
            if any(k in t for k in ("计划数", "专业名称", "序号", "备注", "招生人数")):
                continue
            anchor_i = i
            break
        if anchor_i is None:
            out.append(c)
            continue
        major = cells[anchor_i]
        tail = cells[anchor_i + 1:]
        batch = next((t for t in tail if batch_re.match(t)), None)
        subj = next((t for t in tail if subj_re.match(t)), None)
        rest = [t for t in tail if t and t != batch and t != subj]
        plan = next((t for t in rest if re.fullmatch(r"\d{1,4}", t)), None)
        remark = next((t for t in rest if t != plan and re.search(r"[\u4e00-\u9fa5]", t)), None)
        row = [""] * width
        row[header["major_name"]] = major
        if "category" in header and batch:
            row[header["category"]] = batch
        if "subject_req" in header and subj:
            row[header["subject_req"]] = subj
        if "plan_count" in header and plan:
            row[header["plan_count"]] = plan
        if "remark" in header and remark:
            row[header["remark"]] = remark
        out.append(row)
    return out


def parse_ocr_rows(rows: list[list[str]], is_zj_school: bool = False) -> list[dict]:
    """通用表格解析：先定位表头，再按列索引取专业/计划数/学制/学费。

    OCR 行的两类偏差都要处理：
    1. 序号列（最左）有时识别不到 → 按**右侧**对齐补齐，不能左移。
    2. 长专业名被折成两行（第二行只剩括号内容）→ 与上一行拼接。
    """
    header, start = None, 0
    for i, cells in enumerate(rows[:8]):
        header = _detect_header(cells)
        if header:
            start = i + 1
            break
    if not header:
        return _parse_positional(rows)

    # 外省计划的图与浙江无关，别把外省计划数/学费灌进浙江的招生单元
    if not _is_zhejiang_page(rows[:start], is_zj_school):
        print(f"    [skip] 非浙江计划表：{rows[0][0][:30] if rows and rows[0] else '?'}", flush=True)
        return []

    # 先吸收表头标签行（如「学费」/「（元/学年）」分处两行），再定位数据起始行
    header = _absorb_header_labels(rows, start - 1, header)
    width = max(header.values()) + 1

    # 跳过表头下方紧跟的标签/单位行（如「（元/学年）」），避免它被当成数据行
    while start < len(rows):
        cells = rows[start]
        joined = re.sub(r"\s+", "", "".join(cells))
        is_label = (not cells) or (
            len(joined) <= 12
            and not re.search(r"\d{3,}", joined)
            and any(k in joined for k in ("元", "学年", "学费", "计划", "备注"))
        )
        if is_label:
            start += 1
            continue
        break

    # 补齐方向：只有当表头**最右侧**列（学费）也缺失时才左补，
    # 否则右侧已对齐，缺的是最左序号列 → 左补即可
    pad_left = True
    if width > 1 and max(header.values()) < width - 1:
        pad_left = False

    # 第一步：行内规整
    #   OCR 常把「专业名（方向）」识别成两格：'电气工程及其自动化' + '（新能源电力方向）'。
    #   这种行会比正常行多一格，必须先把括号内容并回首格，否则整行右移错位。
    normalized: list[list[str]] = []
    for cells in rows[start:]:
        if not cells:
            continue
        c = list(cells)
        # 首格是专业名、第二格是纯括号内容 → 合并
        if (len(c) >= 3 and not c[0].startswith(("（", "("))
                and c[1].startswith(("（", "("))
                and re.search(r"\d", "".join(c[2:]))):
            c = [c[0] + c[1]] + c[2:]
        # 行首缺「院别」格时整行左移：仅当表头有院别/学院列（major_idx=1）时补回
        # 这里无法访问 header，改在 grid 阶段按列宽判断，避免误伤无院别列的表
        normalized.append(c)

    # 第二步：把每行映射到表头列
    #   表头含序号列（major_idx=1）但数据行没有序号时，行会少一格；
    #   反之行首若是纯数字序号则该行已含序号列，不能再左补。
    grid: list[list[str]] = []
    for cells in normalized:
        c = list(cells)
        # 表头含「院别/学院」列（major_idx=1）但行首缺该格时，整行会左移一格。
        # 判据：专业名后紧跟层次（本科/专科/高职），说明第二格其实是层次列。
        if (header["major_name"] == 1 and len(c) >= 3
                and c[1] in ("本科", "专科", "高职")
                and c[0] not in ("本科", "专科", "高职")):
            c = [""] + c
        has_seq = bool(c) and bool(re.fullmatch(r"\d{1,3}", c[0]))
        # 缺序号列导致左移：首格是学制（「四年」）而不是专业名，说明整行少了序号列
        if (header["major_name"] > 0 and c and _DURATION.match(re.sub(r"\s+", "", c[0]))
                and not has_seq):
            c = [""] + c
            has_seq = True
        # 列数已等于表头宽度：直接采用（表头序号列缺失时，首格就是专业名）
        if len(c) == width:
            grid.append(c)
            continue
        if has_seq and header["major_name"] == 0:
            c = c[1:]  # 表头无序号列，行首多出的序号丢掉
        elif not has_seq and header["major_name"] > 0 and len(c) == width - 1:
            c = [""] + c  # 表头有序号列、行少一格 → 行首补空
        elif len(c) < width:
            # 行比表头窄，且**右侧字段列都有值**时，说明缺的是左侧序号列；
            # 反之缺的是右列（表头把「（元/学年）」单列出来），要右补。
            tail_fields = [f for f in ("plan_count", "tuition", "duration") if f in header]
            tail_idx = max(header[f] for f in tail_fields)
            # 行内最右侧的非空值下标
            last_val = max((i for i, v in enumerate(c) if v.strip()), default=-1)
            if (header["major_name"] > 0 and last_val < width - 1
                    and all(c[header[f]].strip() for f in tail_fields
                            if header[f] < len(c))):
                c = [""] + c  # 行首补空（缺序号列）
            else:
                c = c + [""] * (width - len(c))
        if len(c) > width:
            c = c[:width]
        grid.append(c)

    # 第三步：列锚点重排。
    # 浙工大型表头：序号|专业名称|批次|选考科目|招生人数|备注（OCR 把
    # 「招生人数」拆成「招生」+「计划数」两格，表头宽度虚高 1）。数据行里
    # OCR 随机丢格（序号/备注/人数都可能丢），行宽在 3–7 之间跳变，
    # 靠固定列号必然错位，且前面的 grid 补齐逻辑会先破坏行长。
    # 所以锚点表**不走 grid 补齐**，直接用原始行重排。
    if _looks_like_anchor_table(rows[start:], header):
        grid = _realign_by_anchor([list(c) for c in rows[start:] if c], header)

    out = []
    for c in grid:
        major = re.sub(r"\s+", "", c[header["major_name"]])
        if not major or not _MAJOR.match(major) or len(major) < 2:
            continue
        # 跳过表头/合计/小计行
        if any(k in major for k in ("合计", "小计", "总计", "专业名称", "招生专业", "元/学年")):
            continue
        # 选考科目/类别文字被误当专业名
        if major in ("不限", "物理", "化学", "历史", "政治", "地理", "生物", "技术",
                     "普通", "单考", "单招", "高考", "综合", "改革", "总计", "科类", "批次"):
            continue

        def cell(field: str) -> str:
            i = header.get(field)
            return re.sub(r"\s+", "", c[i]) if i is not None and i < len(c) else ""

        count = cell("plan_count")
        tuition = cell("tuition")
        dur = cell("duration")
        # OCR 常把计划数认成「30.」「30人」
        count = _NUM_NOISE.sub("", count)
        # 学费可能被 OCR 识别成带逗号/元的文本
        tuition = re.sub(r"[,，元]", "", tuition)
        # 学费列取值合理时直接用；不合理才在该行找 3–6 位数字兜底
        if not (_TUITION.match(tuition) and 100 <= int(tuition) <= 200000):
            cands = [re.sub(r"[,，元]", "", x) for x in c
                     if _TUITION.match(re.sub(r"[,，元]", "", x))
                     and 100 <= int(re.sub(r"[,，元]", "", x)) <= 200000]
            tuition = cands[-1] if cands else ""

        tv = int(tuition) if _TUITION.match(tuition) and 100 <= int(tuition) <= 200000 else None
        pv = int(count) if _COUNT.match(count) else None
        dv = _norm_duration(dur) if dur else None
        # 学费、计划数、学制全缺的行没有信息量，丢弃；
        # 只有部分字段的表（如仅学制+计划数）仍保留，供学制回填
        if tv is None and pv is None and dv is None:
            continue

        # 选考科目原文保留（「物理,化学(2门科目考生均须选考方可报考)」）。
        # 转成掩码是另一条链路（core_subject_req），此处只存原文备查。
        sub = cell("subject_req") or None
        out.append({
            "major_name": major,
            "plan_count": pv,
            "duration": dv,
            "tuition": tv,
            "subject_req": sub,
            "remark": cell("remark") or None,
            "category": cell("category") or None,
        })
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    # 强制重跑指定学校（逗号分隔 school_id）。解析器升级后需要覆盖旧结果，
    # 而默认逻辑会跳过 parse_status='ok' 的学校。
    ap.add_argument("--school", default="")
    # 本地图片模式：从指定目录读取已下载的图片（文件名以 school_id 开头），
    # 不再访问高校站点。用于站点限流/403 或图片已手工归档的情况。
    ap.add_argument("--local", default="")
    args = ap.parse_args()

    from rapidocr_onnxruntime import RapidOCR
    ocr = RapidOCR()

    con = sqlite3.connect(DB)
    sources = [x for x in json.loads(SRC.read_text(encoding="utf-8"))
               if x.get("status") in ("found", "found_in_detail") and x.get("plan_url")]
    # 已有 HTML 表格且解析出明细的学校跳过；其余（无表格 / 解析为 0 条）都走 OCR 兜底
    good: set[str] = set()
    for sid, in con.execute("""SELECT school_id FROM school_plan_source
                               WHERE parse_status='ok' AND item_count>0"""):
        good.add(sid)
    todo = []
    force = {x.strip() for x in args.school.split(",") if x.strip()}
    for s in sources:
        if s["school_id"] in good and s["school_id"] not in force:
            continue
        todo.append(s)
    if args.limit:
        todo = todo[: args.limit]
    IMGDIR.mkdir(parents=True, exist_ok=True)
    print(f"OCR 待处理 {len(todo)} 页", flush=True)

    stat = {"ok": 0, "no_text": 0, "failed": 0, "items": 0, "bad_img": 0, "pages": 0}
    for i, s in enumerate(todo, 1):
        try:
            # 本地图片模式：直接取已下载文件，绕开站点限流
            local_files: list[Path] = []
            if args.local:
                ldir = Path(args.local)
                for ext in ("*.png", "*.jpg", "*.jpeg", "*.PNG", "*.JPG"):
                    local_files += sorted(ldir.glob(f"{s['school_id']}{ext}"))
                    local_files += sorted(ldir.glob(f"{s['school_id']}_{ext[1:]}"))
            imgs = [] if local_files else pick_images(s["school_id"], s["plan_url"])
            all_items = []
            seen_hash: set[str] = set()
            # 该校是否浙江高校（core_school.in_zj），用于识别「一图多省」的页面
            r = con.execute("SELECT in_zj FROM core_school WHERE school_id=?",
                            (s["school_id"],)).fetchone()
            is_zj = bool(r[0]) if r else ("浙江" in (s.get("school_name") or ""))
            # 清掉上一轮留下的旧序号文件，避免图片集合变化后旧图被误用
            for old in IMGDIR.glob(f"{s['school_id']}_*.jpg"):
                try:
                    old.unlink()
                except OSError:
                    pass
            # PDF 附件通道：部分高校只发 PDF 计划表（浙江工业大学）。
            # PDF 多为纯图片无文本层，渲染成 PNG 后与图片走同一套 OCR 解析器。
            # 本地图片模式下不再访问站点。
            pdfs = [] if local_files else pick_pdfs(s["school_id"], s["plan_url"])
            pdf_imgs: list[Path] = []
            for k, (pu, ptitle) in enumerate(pdfs[:3]):
                # 只取浙江普通类计划表：省外表含「浙江省外/省外分省」，
                # 艺术类/提前批是独立批次，混入会污染普通类单元。
                if re.search(r"浙江省外|省外分省|艺术类|提前|提前批", ptitle):
                    continue
                try:
                    raw = fetch(pu)
                    pfp = IMGDIR / f"{s['school_id']}_plan{k}.pdf"
                    pfp.write_bytes(raw)
                    time.sleep(0.15)
                    if len(raw) < 5000:
                        continue
                    pages = pdf_to_images(pfp, IMGDIR, f"{s['school_id']}_plan{k}")
                    for pg in pages:
                        if usable_image(pg):
                            pdf_imgs.append(pg)
                        else:
                            stat["bad_img"] += 1
                except Exception as e:
                    stat["bad_img"] += 1
                    print(f"    pdf{k} skip: {str(e)[:60]}", flush=True)

            # 待 OCR 的图片来源合并：页面正文大图 + PDF 渲染页
            jobs: list[tuple[str, Path | None]] = []
            if local_files:
                for lf in local_files:
                    jobs.append(("", lf))
            for u in imgs[:10]:
                jobs.append((u, None))
            for pg in pdf_imgs:
                jobs.append(("", pg))

            for j, (u, pre) in enumerate(jobs):
                if pre is not None:
                    fp = Path(pre)
                else:
                    fp = IMGDIR / f"{s['school_id']}_{j}.jpg"
                try:
                    if pre is None:
                        fp.write_bytes(fetch(u))
                        time.sleep(0.15)
                    if not usable_image(fp):
                        stat["bad_img"] += 1
                        continue
                    # 同一张表可能在页面里挂两次，按内容哈希去重
                    h = hashlib.md5(fp.read_bytes()).hexdigest()
                    if h in seen_hash:
                        continue
                    seen_hash.add(h)
                    stat["pages"] += 1
                    # 依次尝试五种解析器，先出结果的胜出（表型差异见各函数文档）：
                    #   1) 横向分省矩阵表（衢州学院型，列靠坐标定位）
                    #   2) 按表头 x 坐标切列（浙江经济职院型，表头被 OCR 拼成一格）
                    #   3) 坐标切列·右对齐数字列（浙江工业大学型，文字行会丢格）
                    #   4) 宽表多区块（浙江万里学院型，28 省并排 + 万元学费 + 反色表头）
                    #   5) 双轨高职表（浙江工业职院型，普通类(省内)/单独考试 两列）
                    # 全部失败再退回通用行解析（表头正常可识别）
                    items = _parse_province_matrix(ocr, fp)
                    if not items:
                        items = _parse_by_columns(ocr, fp)
                    if not items:
                        # 坐标切列型（浙江工业大学型）：右对齐数字列，文字行会丢格
                        items = _parse_aligned_columns(ocr, fp)
                    if not items:
                        # 宽表多区块（浙江万里学院型）：28 省并排 + 万元学费
                        items = _parse_wide_multi_block(ocr, fp)
                    if not items:
                        # 双轨高职表（浙江工业职院型）：普通类(省内) / 单独考试 两列
                        items = _parse_two_track_columns(ocr, fp)
                    if not items:
                        rows = ocr_rows(ocr, fp)
                        items = parse_ocr_rows(rows, is_zj)
                    all_items += items
                except Exception as e:  # 单图失败不影响整校
                    stat["bad_img"] += 1
                    print(f"    img{j} skip: {str(e)[:60]}", flush=True)
                    continue
            if not all_items:
                # 防退化：上一轮已解析成功（ok 且有条目）的学校，
                # 本轮若因图片 403 / 站点限流而拿到 0 行，**不得**覆盖旧结果。
                # 曾因重跑时官网返回 403，把浙江万里学院 53 条明细直接清空。
                prev = con.execute("""SELECT item_count FROM school_plan_source
                    WHERE school_id=? AND parse_status='ok' AND item_count>0""",
                    (s["school_id"],)).fetchone()
                if prev:
                    print(f"  {s['school_name']}: 本轮 0 行（图片获取失败），保留上次 {prev[0]} 条",
                          flush=True)
                    stat["no_text"] += 1
                    continue
                stat["no_text"] += 1
                status = "ocr_no_table"
            else:
                _repair_major_names(all_items, _load_school_major_names(con, s["school_id"]))
                stat["ok"] += 1
                stat["items"] += len(all_items)
                status = "ok"
                print(f"  {s['school_name']}: OCR {len(all_items)} 行", flush=True)
            if args.apply:
                con.execute("""INSERT INTO school_plan_source
                    (school_id,school_name,year,source_url,site_url,local_path,header,item_count,parse_status,fetched_at)
                    VALUES (?,?,?,?,?,?,?,?,?,datetime('now'))
                    ON CONFLICT(school_id,year,source_url) DO UPDATE SET
                      item_count=excluded.item_count,parse_status=excluded.parse_status,
                      fetched_at=datetime('now')""",
                    (s["school_id"], s["school_name"], 2026, s["plan_url"], s.get("site_url"),
                     str(IMGDIR.relative_to(ROOT)), "OCR", len(all_items), status))
                sid = con.execute("""SELECT source_id FROM school_plan_source
                    WHERE school_id=? AND year=2026 AND source_url=?""",
                    (s["school_id"], s["plan_url"])).fetchone()[0]
                con.execute("DELETE FROM school_plan_item WHERE source_id=?", (sid,))
                con.executemany("""INSERT INTO school_plan_item
                    (source_id,year,school_id,category,major_name,plan_count,duration,tuition,subject_req,remark)
                    VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    [(sid, 2026, s["school_id"], x["category"], x["major_name"], x["plan_count"],
                      x["duration"], x["tuition"], x["subject_req"], x["remark"]) for x in all_items])
                if i % 5 == 0:
                    con.commit()
        except Exception as e:
            stat["failed"] += 1
            print(f"[{i}/{len(todo)}] FAIL {s['school_name']}: {str(e)[:70]}", flush=True)

    if args.apply:
        con.commit()
    con.close()
    print("STAT", stat, "APPLY" if args.apply else "DRY-RUN")


if __name__ == "__main__":
    main()
