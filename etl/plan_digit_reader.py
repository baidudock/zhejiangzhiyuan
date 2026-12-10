"""计划表「计划数」列的字形读取器。

背景（踩坑 #72）：
RapidOCR 的**检测**环节在「计划数」这种窄列上会漏掉小号数字。
杭电 2024 的计划表里 31 个数字整图只认出 19 个（合计 250，官方总量 450），
逐行裁剪后仍认不出「5」——裁出来只有 20×29 像素，检测器直接跳过。
放大更糟：RapidOCR 的检测模型按自然尺度训练，3 倍/4 倍放大反而全灭。

本模块改用**字形模板匹配**：
1. 用网格线切出每个表格行；
2. 去掉网格线后取墨迹包围盒，得到该行「计划数」的字形；
3. 同一张表里字体一致，所以用整图 OCR 已经确认的数字做模板，
   归一化后做相关系数匹配；
4. 匹配不上的（分数明显偏低）**不猜**，返回 None，
   交由调用方的「官方总量对账闸门」决定整源是否采信。

判据：模板匹配分数 ≥ 0.9 视为可信；低于此值一律视为未识别。
这样「猜错」不可能变成「半个数字」写进库。
"""
from __future__ import annotations

import re
from pathlib import Path

import numpy as np
from PIL import Image

# 归一化后的字形尺寸（宽 x 高），够分辨 0-9 的笔画差异
NORM_W, NORM_H = 32, 40

# 可信匹配阈值：低于此值判为「未识别」，绝不写库
MIN_SCORE = 0.90

# 单字符模板的放宽阈值。
# ★ 为什么单字符要放宽：
#   单字符模板是从**多字符格切出来的**（RapidOCR 检测器漏掉窄小的孤立数字，
#   杭电 2025/2026 的单数字「5」一个都没认出来）。
#   切分后字形比例与独立字形有差异，归一化后的相关分会系统性偏低：
#   实测双字符匹配 0.9999，单字符「5」匹配 0.8888，两者之间有 0.11 的空档，
#   而非数字格只有 0.16。0.85 落在这段空档里，是安全的。
#   真正的兜底仍然是**官方总量对账**：一旦读错，合计必然对不上。
MIN_SCORE_SINGLE = 0.85


# ---------------------------------------------------------------------------
# 网格线检测
# ---------------------------------------------------------------------------
def _grid_lines(dark: np.ndarray, axis: int, ratio: float) -> list[int]:
    """找出表格线所在的行/列坐标（返回每条线的中心 y 或 x）。"""
    if axis == 0:
        prof = dark.sum(axis=1)
    else:
        prof = dark.sum(axis=0)
    lim = dark.shape[1] * ratio if axis == 0 else dark.shape[0] * ratio
    hits = [i for i, v in enumerate(prof) if v > lim]
    merged: list[list[int]] = []
    for i in hits:
        if merged and i - merged[-1][-1] <= 2:
            merged[-1].append(i)
        else:
            merged.append([i])
    return [(m[0] + m[-1]) / 2 for m in merged]


def find_columns(im: Image.Image, dark: np.ndarray) -> list[tuple[int, int]]:
    """返回所有竖线区间 [(x0, x1), ...]。"""
    vl = _grid_lines(dark, axis=1, ratio=0.5)
    return [(int(vl[i]), int(vl[i + 1])) for i in range(len(vl) - 1)
            if vl[i + 1] - vl[i] >= 20]


def find_rows(im: Image.Image, dark: np.ndarray) -> list[tuple[int, int]]:
    """返回所有横线区间 [(y0, y1), ...]。"""
    hl = _grid_lines(dark, axis=0, ratio=0.6)
    return [(int(hl[i]), int(hl[i + 1])) for i in range(len(hl) - 1)
            if hl[i + 1] - hl[i] >= 15]


def _strip_grid(ink: np.ndarray) -> np.ndarray:
    """抹掉整行/整列都是线的边框像素。

    ★ 横线和竖线必须用**不同的判据**（踩坑 #72 补充）：
      横线：整行几乎都有墨（≥80% 宽）—— 文字笔画凑不满一整行，安全。
      竖线：**整列连续贯通**（≥97% 高）才算网格线。
        原来竖线也用「≥80% 高」，可数字「1」本身就是一根竖笔画，
        在矮行带里（字高/行高 > 0.8）会被当成竖线整列抹掉 →
        那一格变成「空单元格」→ read_column_wide **静默跳过** →
        合计凭空少一行，而日志上看不出任何异常。
        网格线在带上**上下都顶到边**，字笔画不会，两者的差别就是这个。
    """
    ink = ink.copy()
    h, w = ink.shape
    rows = np.where(ink.sum(axis=1) > w * 0.8)[0]
    cols = np.where(ink.sum(axis=0) > h * 0.97)[0]
    for r in rows:
        ink[r, :] = False
    for c in cols:
        ink[:, c] = False
    return ink


def cell_glyph(im: Image.Image, box: tuple[int, int, int, int]) -> np.ndarray | None:
    """取单元格里的字形墨迹（去网格线后的包围盒）；空单元格返回 None。"""
    x0, y0, x1, y1 = box
    cell = np.array(im.crop((x0, y0, x1, y1)))
    if cell.size == 0:
        return None
    ink = _strip_grid(cell < 160)
    ys, xs = np.where(ink)
    if len(ys) == 0:
        return None
    return cell[ys.min():ys.max() + 1, xs.min():xs.max() + 1]


# ---------------------------------------------------------------------------
# 模板匹配
# ---------------------------------------------------------------------------
def normalize(glyph: np.ndarray) -> np.ndarray:
    """把字形归一化成固定大小并零均值单位方差，便于相关系数比较。"""
    pil = Image.fromarray(glyph).resize((NORM_W, NORM_H))
    v = np.array(pil).astype(float)
    v = (v - v.mean()) / (v.std() + 1e-6)
    return v


class DigitTemplates:
    """计划数字形模板库。

    模板来源必须**可追溯**：由整图 OCR 已经确认的数字构成，
    或由人工核对的样张构成。这里不接受任何「猜出来的」模板。

    ★ 两类模板，分开记账：
      - `self.tpl`      整格模板（OCR 直接认出的那个数），阈值 MIN_SCORE；
      - `self.tpl_part` 单字符模板（从多字符格切出来的），阈值 MIN_SCORE_SINGLE。
      分开是因为单字符切分后分数系统性偏低，用同一个阈值会全被拒。
    """

    def __init__(self) -> None:
        self.tpl: dict[str, list[np.ndarray]] = {}
        self.tpl_part: dict[str, list[np.ndarray]] = {}

    def add(self, value: str, glyph: np.ndarray) -> None:
        self.tpl.setdefault(str(value), []).append(normalize(glyph))

    def add_part(self, value: str, glyph: np.ndarray) -> None:
        """登记一个**单字符**模板（从多字符格切出来的）。"""
        self.tpl_part.setdefault(str(value), []).append(normalize(glyph))

    def classify(self, glyph: np.ndarray) -> tuple[str | None, float]:
        """返回 (数值字符串, 分数)。分数低于阈值视为未识别。

        先用整格模板比（分数高、判据严），整格模板都不达标时
        再用单字符模板比（阈值略松）。
        """
        if not self.tpl and not self.tpl_part:
            return None, 0.0
        q = normalize(glyph)
        best, score = None, -1e9
        for value, tpls in self.tpl.items():
            s = max(float((q * t).mean()) for t in tpls)
            if s > score:
                score, best = s, value
        if best is not None and score >= MIN_SCORE:
            return best, score
        # 单字符模板：候选值必须是**单字符**，且不能与整格模板撞车
        best2, score2 = None, -1e9
        for value, tpls in self.tpl_part.items():
            if len(value) != 1:
                continue
            s = max(float((q * t).mean()) for t in tpls)
            if s > score2:
                score2, best2 = s, value
        if best2 is not None and score2 >= MIN_SCORE_SINGLE:
            return best2, score2
        # 都没有达标：返回较高者与分数（上层据此判「未识别」）
        if best is None:
            return None, score2
        return None, max(score, score2)


# ---------------------------------------------------------------------------
# 整表读取
# ---------------------------------------------------------------------------
def resolve_by_total(res: list[tuple[int, str | None, float]],
                     total: int,
                     widths: list[int] | None = None
                     ) -> tuple[list[tuple[int, str | None, float]], str]:
    """用官方总量解出「模板未覆盖」的那一个数字。

    场景：整图 OCR 从没认出过某个数字（如「5」），
    模板库里就没有它的样子，模板匹配必然低于阈值。
    但同一张表里字体一致——**所有匹配不上的行是同一个字形**，
    宽度也一致（杭电 2024：13 行都是 12px 宽的「5」）。

    于是：官方总量 − 已识别合计 = 未知行数 × 唯一值。
    这个商必须是**正整数**，且落在合理范围（1–99），
    才允许解出来；否则判为无法确定，保持 None 交给对账闸门拦下。

    附加守卫（踩坑 #72 补充）：未知行必须是**同一个字形**。
    表头带、说明文字带这类没有横线分隔的杂格也会落进「未知」，
    它们的墨迹宽度与真正的数字格不同（杭电 2024 表头带 132px，
    数字格 12px）。宽度不一致就判为不同来源，拒绝解算——
    否则会解出「每个未知行都是 4.64 人」这种无意义的值。

    ★★★ 第三道守卫（伪正确防线）：解出的值必须**与未知行的字形宽度相符**。
      数字是等宽字体，**字符数决定墨迹宽度**：
        单个数字 ≈ 6–12px（杭电 2026 的「5」是 6px）
        两个数字 ≈ 13–30px（杭电的「20」「15」是 13–15px）
      杭电 2026 第一页只认出 20/10/25/15（合计 90），未知 5 行，
      总量 410 → 差 320 → 每行 64。64 落在 1–99 里，**单靠范围守卫拦不住**，
      但那 5 个未知格**只有 6px 宽**——装不下「64」这种两位数。
      「总量对得上」不等于「每格都对」——这是最危险的一种错误，
      必须用字形宽度把伪正确挡在门外。

      ★ 注意：不能用「解出的值在本表已出现过」当判据——
        真实场景恰恰是「那个数从没被 OCR 认出来过」（杭电 2024 的「5」）。
        宽度判据才既能放行真解、又能拦下伪解。
    """
    known = sum(int(v) for _, v, _ in res if v is not None)
    # ★★ 必须用**位置**（res 里的第几个），不能用**行带号**：
    #   res 的元素是 (行带号, 值, 分数)，行带号是网格坐标（可能从 1 开始、
    #   也可能有空洞），而 widths 是**按 res 顺序**排的。
    #   用行带号去索引 widths 会整体错位一格——杭电 2024 因此把
    #   「12px 的 5」读成「29px 的另一格」，判成「宽度不一致」而拒绝解算。
    #   早先它碰巧能过，是因为那 13 格恰好同宽；这是运气，不是正确。
    unknown = [k for k, (_i, v, _s) in enumerate(res) if v is None]
    if not unknown:
        return res, f"全部识别，合计 {known}"
    need = total - known
    if need <= 0:
        return res, f"已识别合计 {known} 已达/超官方总量 {total}，无未知行可解"
    if need % len(unknown) != 0:
        return res, (f"差值 {need} 不能被 {len(unknown)} 个未知行整除，"
                     "无法确定唯一值")
    val = need // len(unknown)
    if not (1 <= val <= 99):
        return res, f"解出候选值 {val} 超出合理范围"
    # 伪正确防线：解出的值的**位数**必须与未知格的实际宽度相符。
    if widths:
        uw = [widths[k] for k in unknown if k < len(widths)]
        if uw:
            uw_min = min(uw)
            uw_max = max(uw)
            if uw_min != uw_max:
                return res, (f"未知行宽度不一致（{uw_min}–{uw_max}px），"
                             "不是同一个字形，拒绝解算")
            # 同字形：单字符格约 6–12px，双字符格约 13–30px
            digits = 1 if uw_min <= 12 else (2 if uw_min <= 30 else 3)
            if len(str(val)) != digits:
                return res, (f"解出候选值 {val}（{len(str(val))} 位）与未知格"
                             f"字宽 {uw_min}px（约 {digits} 位）不符，"
                             "判定为伪正确，拒绝解算")
    out = [(i, str(val) if v is None else v, 1.0 if v is None else s)
           for i, v, s in res]
    return out, (f"用官方总量 {total} 解出 {len(unknown)} 个未识别行"
                 f"（各 {val}）：{known} + {need} = {total}")


def filter_bands(res: list[tuple[int, str | None, float]],
                 widths: list[int]
                 ) -> tuple[list[tuple[int, str | None, float]], list[int], str]:
    """剔除不像「一格数字」的行带（表头带、无横线的说明文字带）。

    判据只有一条：**墨迹宽度明显大于其余数字格**。
    数字格宽度在同一张表里是稳定的（杭电 2024 全部 12–30px），
    表头带 132px、跨行说明 78px —— 差一个数量级，很好分。
    用中位数做基准，超过 2.2 倍即判为非数字带。

    这里**不改数值、不猜数值**，只是把「根本不是数字格」的行去掉，
    否则它们会被 resolve_by_total 当成未知行拉低解算结果。

    ★ 返回**过滤后的 widths**（与 keep 一一对应）：
      resolve_by_total 要用宽度判断「解出的值是几位数」，
      宽度一旦对不上就解错了。

    ★★ 保留**原始行带序号**，不再重编号为 0 起连续：
      行带序号是「专业行」与「数字格」对齐的**权威依据**
      （见 g06_ocr_collect.column_repair）。
      重编号会让两边错位——浙江警察学院 2025 的专业名在两个带里
      合并成一行（14 个带 → 13 行），重编号后必然整体错位。
    """
    ws = sorted(w for w in widths if w > 0)
    if not ws:
        return res, widths, "无有效字形"
    med = ws[len(ws) // 2]
    lim = max(med * 2.2, med + 24)
    keep = [(i, v, s) for (i, v, s), w in zip(res, widths) if 0 < w <= lim]
    kw = [w for (_i, _v, _s), w in zip(res, widths) if 0 < w <= lim]
    drop = len(res) - len(keep)
    if not drop:
        return keep, kw, f"行带全部像数字格（中位宽 {med}px）"
    return keep, kw, (f"剔除 {drop} 个非数字行带（中位宽 {med}px，"
                      f"阈值 {lim:.0f}px）")


def read_column_wide(im: Image.Image, col: tuple[int, int], rows: list[tuple[int, int]],
                     tpl: DigitTemplates,
                     skip_bands: set[int] | None = None
                     ) -> tuple[list[tuple[int, str | None, float]], list[int]]:
    """读一列，每行一个数字。

    ★ 返回的**行号是「原始网格行带序号」**（i），不是「第几个数字」：
      行带序号是「专业行 ↔ 数字格」对齐的**权威依据**
      （见 g06_ocr_collect.column_repair / major_rows_by_grid）。
      两边都是同一套网格带号，才谈得上按带号配对。
      曾把这里改成 0 起连续编号，于是：只要有一格被 filter_bands 剔掉，
      后面全部错位——错的数字配错的名字，而对账闸门只看**合计**，
      合计照样对得上，这是最危险的一类错误。

    ★ `skip_bands` 是**原始网格行带索引**集合（表头带），
      在**编号之前**就跳掉，跳过后序号仍然是原始带号（会有「空洞」），
      空洞正好对应「这一带没有数字」——专业行侧也知道这个带号，
      配对时不会错位。
    """
    out: list[tuple[int, str | None, float]] = []
    widths: list[int] = []
    for i, (y0, y1) in enumerate(rows):
        if skip_bands and i in skip_bands:
            continue
        g = cell_glyph(im, (col[0], y0, col[1], y1))
        if g is None:
            continue
        v, s = tpl.classify(g)
        out.append((i, v, s))
        widths.append(int(g.shape[1]))
    return out, widths


def build_templates_from_ocr(im: Image.Image, col: tuple[int, int],
                             rows: list[tuple[int, int]],
                             ocr_col_rows: dict[int, str]) -> DigitTemplates:
    """用整图 OCR 已确认的数字构造模板库。

    ocr_col_rows 的键是**该数字在原图里的 y 中心**，
    这里把它映射到「落在同一行格」的模板上——
    不能直接按行号取，OCR 的 y 中心与网格行号不是同一套坐标。

    ★ 单字符模板从**多字符格里切**出来：
      RapidOCR 的检测器会漏掉窄小的孤立数字（杭电 2026：8 个单数字「5」
      一个都没认出，只认出了 20/10/25/15/30 这些双数字）。
      模板库里没有「5」→ 那些格子必然低于阈值 → 只能靠官方总量反推，
      而反推出来的值（本例 64）根本不是图上写着的数，是**伪正确**。
      正确做法是把已认出的多字符格按字符数等分切开，
      每个字符单独归一化后也登记为模板。
      normalize 会消除宽度差异，所以「25」的后半段归一化后
      与独立的「5」归一化后形态一致，能匹配上。
    """
    tpl = DigitTemplates()
    for i, (y0, y1) in enumerate(rows):
        # 找落在本行格里的 OCR 数字
        hit = None
        for yc, val in ocr_col_rows.items():
            if y0 - 2 <= yc <= y1 + 2:
                hit = val
                break
        if hit is None:
            continue
        g = cell_glyph(im, (col[0], y0, col[1], y1))
        if g is None:
            continue
        tpl.add(hit, g)
        # 多字符 → 切出单字符模板
        n = len(hit)
        if n >= 2:
            for k, ch in enumerate(hit):
                sub = _slice_char(g, k, n)
                if sub is not None:
                    tpl.add_part(ch, sub)
    return tpl


def _slice_char(glyph: np.ndarray, k: int, n: int) -> np.ndarray | None:
    """把一个多字符墨迹块按字符数等分切出第 k 个字符。
    切分按**墨迹列的空白间隙**找边界：真正的等分会把
    「20」切歪（字符宽度不等），间隙法更接近真实字形。
    找不到间隙就退回等分。
    """
    h, w = glyph.shape
    if w < 2:
        return None
    # 每列的墨迹量
    colink = (glyph > 0).sum(axis=0) if glyph.max() > 0 else glyph.sum(axis=0)
    # 找内部空白列
    gaps: list[tuple[int, int]] = []
    i = 0
    while i < w:
        if colink[i] == 0:
            j = i
            while j < w and colink[j] == 0:
                j += 1
            gaps.append((i, j))
            i = j
        else:
            i += 1
    # 内部间隙（不取两端）
    inner = [g for g in gaps if g[0] > 0 and g[1] < w]
    need = n - 1
    if len(inner) >= need:
        # 取最靠中间的 need 个间隙
        inner.sort(key=lambda g: abs((g[0] + g[1]) / 2 - w / 2))
        cuts = sorted((g[0] + g[1]) // 2 for g in inner[:need])
    else:
        cuts = [int(w * (k + 1) / n) for k in range(need)]
    bounds = [0] + cuts + [w]
    if k + 1 >= len(bounds):
        return None
    seg = glyph[:, bounds[k]:bounds[k + 1]]
    if seg.size == 0 or seg.shape[1] < 2:
        return None
    return seg


def rec_only_read(ocr, glyph: np.ndarray,
                  scales: tuple[int, ...] = (1, 2, 3)) -> tuple[str | None, int]:
    """用**识别器直读**（不做检测）读一个字形，返回 (读数, 票数)。

    ★★ 这是一条**独立于检测器**的读数通道：
      RapidOCR 的检测环节会给框带上边距，把**邻近笔画**一起送进识别器。
      浙江警察学院 2025 的「经济犯罪侦查」计划数：检测器读成 **06**，
      实际是 **90**（男女分列 76+14=90、缺口 1050−966=84=90−6
      两条独立算术都印证 90）。
      改用「去网格线后的墨迹包围盒」直接喂识别器（rec-only），
      三个尺度**一致**读出 90。

    ★ 用**多尺度投票**而不是单次读数：
      单尺度偶尔会把「9」认成「0」，但三个尺度同时读错同一数字
      的概率极低。投票数 ≥ 2 才采信。

    ★ 已被验证：与检测器读数在 4 张表、36 个数字格上**零分歧**，
      同时修正了警察学院 2025 的唯一一处错读。

    返回 (读数字符串或 None, 同意票数)。
    """
    from collections import Counter
    votes: list[str] = []
    for sc in scales:
        try:
            img = Image.fromarray(glyph).resize(
                (glyph.shape[1] * sc, glyph.shape[0] * sc), Image.LANCZOS)
        except Exception:
            continue
        try:
            res = ocr(np.array(img), use_det=False, use_cls=False, use_rec=True)
        except Exception:
            continue
        if not res:
            continue
        r = res[0]
        if isinstance(r, (list, tuple)) and r and isinstance(r[0], (list, tuple)):
            r = r[0]
        if not (isinstance(r, (list, tuple)) and len(r) >= 2):
            continue
        t = r[1]
        if isinstance(t, (list, tuple)):
            t = t[0]
        t = str(t).strip()
        if t.isdigit() and len(t) <= 4:
            votes.append(t)
    if not votes:
        return None, 0
    cnt = Counter(votes)
    best, n = cnt.most_common(1)[0]
    return best, n


def reread_by_cross_validation(
        im: Image.Image,
        col: tuple[int, int],
        rows: list[tuple[int, int]],
        ocr_col_rows: dict[int, str],
        skip_bands: set[int] | None = None,
        iou_min: float = 0.85,
) -> tuple[list[tuple[int, str | None, float]], list[str]]:
    """用**跨格字形**交叉验证每一格的数字，返回修正后的读数。

    ★★ 这是在修一个**自证循环**：
      整格模板正是**从本格自己的 OCR 读数**建的（build_templates_from_ocr），
      所以「90 被 OCR 读成 06」时，该格对「06」模板的相关系数仍然是 1.000
      ——模板永远匹配自己，**没有任何验证能力**。
      浙江警察学院 2025 就栽在这里：图上写 90（男女分列 76+14=90 可印证），
      OCR 读成 06，整源合计 966 而官方总量 1050。

    ★ 交叉验证怎么做：
      同一张表字体一致，于是**其它格**的同一个数字就是现成的模板。
      对每一格：
        ① 把墨迹按 x 方向的空白间隙切成「每个字一块」；
        ② 每块去与**全表其它格**的单字符模板比 IoU（二值掩膜 + ±2px 位移）；
        ③ 用**留一法**——禁止拿本格自己的模板参与匹配，
           否则又回到自证循环。

    ★ 什么时候才允许改判（两条都要满足）：
        a) 交叉验证读出的每一位 IoU 都 ≥ iou_min（证据强）；
        b) 原 OCR 读法下，该格的 IoU **明显更低**（余量大）。
      只有「不一样」是不够的——字形接近的数字（8/6、1/7）会打架，
      证据不足就**保留原读数**，交由对账闸门整源拦下。

    ★ 本函数**不改**已经正确的格子：一致时原样返回。

    返回 (逐行读数, 说明列表)。
    """
    # ① 收集全表可用的单字符模板（来源格序号）
    pool: dict[str, list[tuple[np.ndarray, int]]] = {}
    cells: list[tuple[int, np.ndarray, str]] = []
    for i, (y0, y1) in enumerate(rows):
        if skip_bands and i in skip_bands:
            continue
        hit = None
        for yc, val in ocr_col_rows.items():
            if y0 - 2 <= yc <= y1 + 2:
                hit = val
                break
        if hit is None:
            continue
        g = cell_glyph(im, (col[0], y0, col[1], y1))
        if g is None:
            continue
        mask = g < 160
        blobs = _ink_blobs(mask)
        if len(blobs) != len(hit):
            # 墨迹块数与位数不符 → 这一格不可靠，不参与模板池
            continue
        cells.append((i, mask, hit))
        for ch, (a, b) in zip(hit, blobs):
            pool.setdefault(ch, []).append((mask[:, a:b], i))
    if not cells:
        return [], ["无可靠的字形池"]

    notes: list[str] = []
    out: list[tuple[int, str | None, float]] = []
    n_fixed = 0
    for i, (y0, y1) in enumerate(rows):
        if skip_bands and i in skip_bands:
            continue
        g = cell_glyph(im, (col[0], y0, col[1], y1))
        if g is None:
            continue
        mask = g < 160
        blobs = _ink_blobs(mask)
        orig = next((v for bi, _m, v in cells if bi == i), None)
        if not blobs or orig is None or len(blobs) != len(orig):
            # 没有交叉验证的依据 → 原样保留
            out.append((i, orig, 1.0 if orig else 0.0))
            continue
        # 交叉验证读数
        xread = []
        xious = []
        for a, b in blobs:
            sub = mask[:, a:b]
            best, bs = None, 0.0
            for ch, tpls in pool.items():
                for t, src_i in tpls:
                    if src_i == i:
                        continue          # ★ 留一：禁用本格自己的模板
                    for dx in (-2, -1, 0, 1, 2):
                        for dy in (-1, 0, 1):
                            sc = _iou_shift(sub, t, dx, dy)
                            if sc > bs:
                                bs, best = sc, ch
            xread.append(best)
            xious.append(bs)
        xval = "".join(c or "" for c in xread)
        # 原读法下的 IoU（用来算「余量」）
        oious = []
        for k, (a, b) in enumerate(blobs):
            sub = mask[:, a:b]
            best = 0.0
            for t, src_i in pool.get(orig[k], []):
                if src_i == i:
                    continue
                for dx in (-2, -1, 0, 1, 2):
                    for dy in (-1, 0, 1):
                        sc = _iou_shift(sub, t, dx, dy)
                        if sc > best:
                            best = sc
            oious.append(best)
        if xval == orig or not xval:
            out.append((i, orig, min(xious) if xious else 1.0))
            continue
        # 改判的两道门槛
        if min(xious) < iou_min:
            notes.append(f"带{i} 交叉验证读作 {xval!r} 但证据弱"
                         f"（IoU {min(xious):.2f}），保留原读数 {orig!r}")
            out.append((i, orig, min(xious)))
            continue
        # ★★ 余量比较必须是「**原读法的 IoU** vs「交叉验证的 IoU」」：
        #   早期写成 max(xious) >= min(xious)，那是在拿交叉验证**自己**
        #   的最好成绩跟它自己的最差成绩比——恒成立，等于这道门槛**形同虚设**，
        #   于是交叉验证会**随意改判**（杭电 2024：17 格被改成 00，
        #   合计 465 > 官方总量 450，整源被拒）。
        #   正确的语义：原读法在自己的模板上匹配得**不差于**交叉验证
        #   的最弱一位 → 两个读法证据相当 → 保留原读数。
        if oious and max(oious) >= min(xious):
            notes.append(f"带{i} 原读数 {orig!r} 与交叉验证 {xval!r} 证据相当"
                         f"（原 {max(oious):.2f} vs 交叉 {min(xious):.2f}），"
                         f"保留原读数")
            out.append((i, orig, min(xious)))
            continue
        n_fixed += 1
        notes.append(f"带{i} 交叉验证改判 {orig!r} → {xval!r}"
                     f"（IoU {min(xious):.2f} vs 原 {max(oious) if oious else 0:.2f}）")
        out.append((i, xval, min(xious)))
    if n_fixed:
        notes.append(f"共改判 {n_fixed} 格")
    return out, notes


def _ink_blobs(mask: np.ndarray) -> list[tuple[int, int]]:
    """把二值墨迹按 **x 方向的空白间隙**切成一段段（每段≈一个字符）。"""
    colink = mask.sum(axis=0)
    out: list[tuple[int, int]] = []
    i = 0
    w = mask.shape[1]
    while i < w:
        if colink[i] == 0:
            i += 1
            continue
        j = i
        while j < w and colink[j] > 0:
            j += 1
        out.append((i, j))
        i = j
    return out


def _iou_shift(a: np.ndarray, b: np.ndarray, dx: int = 0, dy: int = 0) -> float:
    """两个二值字形的 IoU，b 相对 a 平移 (dx, dy)。

    ★ 用**二值掩膜 + 位移搜索**而不是相关系数：
      相关系数在 1 像素错位上会从 1.00 掉到 0.57，
      阈值 0.85 之下**真字也会被拒**。
      位移搜索后同一字形 IoU 可达 0.976。
    """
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


def parse_ocr_col_rows(boxes: list) -> dict[int, str]:
    """从整图 OCR 的框里，抽出「计划数」列中每行 y 位置上的数字。

    boxes: RapidOCR 返回的 [(box, text, score), ...]
    """
    hdr = None
    for box, txt, _ in boxes:
        if re.search(r"招生计划|计划数|人数", txt):
            xs = [p[0] for p in box]
            hdr = (min(xs), max(xs))
            break
    if not hdr:
        return {}
    x0, x1 = hdr[0] - 40, hdr[1] + 40
    out: dict[int, str] = {}
    for box, txt, _ in boxes:
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        cx = (min(xs) + max(xs)) / 2
        t = re.sub(r"\s+", "", txt)
        if x0 <= cx <= x1 and re.fullmatch(r"\d{1,3}", t):
            key = int((min(ys) + max(ys)) / 2)
            out[key] = t
    return out
