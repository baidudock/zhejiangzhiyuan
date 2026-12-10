"""plan_digit_reader 回归：网格线检测 + 字形模板 + 总量解算三道守卫。

这个模块是 G-06 图片型章程计划的**读数底座**：
  - 网格线切行切列（find_rows / find_columns）
  - 字形模板匹配（DigitTemplates）
  - 用官方总量解出「OCR 从没认出来的那一个数」（resolve_by_total）

★ 守卫必须守住的是**伪正确**：
  「合计对得上」不等于「每格都对」。
  杭电 2026 第一页曾解出「每行 64」（图上写的是 5）——
  64 是两位数，而那些格只有 6px 宽，装不下两位数。
  字宽判据就是拦这种错的最后一道闸。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

import numpy as np  # noqa: E402
from PIL import Image, ImageDraw  # noqa: E402

import plan_digit_reader as pdr  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, name: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
    else:
        FAIL += 1
        print("FAIL", name)


# ---------------------------------------------------------------------------
# 1. 网格线检测：横线/竖线画出来能不能被找到
# ---------------------------------------------------------------------------
def _grid_img(nrows: int, ncols: int, w: int = 120, h: int = 120):
    """画一张 nrows 行 ncols 列的表格（边框画在图内，因此正好切出 nrows 行带）。

    ★ 边框必须画在**图内**（y=0 与 y=h-1）：
      画到 y=h 时那一行落在图外被裁掉，线只剩 nrows 条，
      切出来的行带就少一个 —— 那是测试图的锅，不是算法的锅。
    """
    im = Image.new("L", (w, h), 255)
    d = ImageDraw.Draw(im)
    for i in range(nrows + 1):
        y = int(round(i * (h - 1) / nrows))
        d.line([(0, y), (w, y)], fill=0, width=1)
    for j in range(ncols + 1):
        x = int(round(j * (w - 1) / ncols))
        d.line([(x, 0), (x, h)], fill=0, width=1)
    return im


im = _grid_img(4, 3)
dark = np.array(im) < 160
rows = pdr.find_rows(im, dark)
cols = pdr.find_columns(im, dark)
ok(len(rows) == 4, f"find_rows 找到 4 个行带（实得 {len(rows)}）")
ok(len(cols) == 3, f"find_columns 找到 3 个列带（实得 {len(cols)}）")
ok(all(y1 > y0 for y0, y1 in rows), "行带 y 递增")
ok(all(x1 > x0 for x0, x1 in cols), "列带 x 递增")
ok(rows[0][0] <= 2 and rows[-1][1] >= im.height - 2,
   "首尾行带贴住上下边界")

# 空表：找不到线
blank = Image.new("L", (100, 100), 255)
ok(pdr.find_rows(blank, np.array(blank) < 160) == [], "空图无行带")
ok(pdr.find_columns(blank, np.array(blank) < 160) == [], "空图无列带")

# ---------------------------------------------------------------------------
# 2. cell_glyph：取单元格墨迹并裁到包围盒
# ---------------------------------------------------------------------------
cell = Image.new("L", (40, 30), 255)
ImageDraw.Draw(cell).rectangle([10, 8, 20, 22], fill=0)
g = pdr.cell_glyph(cell, (0, 0, 40, 30))
ok(g is not None, "cell_glyph 取到墨迹")
ok(g is not None and g.shape == (15, 11),
   f"cell_glyph 裁到包围盒（实得 {None if g is None else g.shape}）")
ok(pdr.cell_glyph(cell, (0, 0, 40, 30)) is not None, "cell_glyph 可重复调用")
empty = Image.new("L", (40, 30), 255)
ok(pdr.cell_glyph(empty, (0, 0, 40, 30)) is None, "空单元格返回 None")

# ★ 回归：数字「1」是一根竖笔画，不能被当成竖网格线抹掉。
#   旧判据「整列墨迹 ≥80% 高」会把字形竖笔画整列抹平 →
#   该格变成「空单元格」→ read_column_wide **静默跳过** →
#   合计凭空少一行，日志上完全看不出异常。
#   网格线在行带上**上下都顶到边**，字笔画不会 —— 差别就在贯通率。
one_cell = Image.new("L", (40, 30), 255)
od = ImageDraw.Draw(one_cell)
od.rectangle([18, 2, 20, 27], fill=0)   # 一根竖笔画，占 26/30 = 87%
g1 = pdr.cell_glyph(one_cell, (0, 0, 40, 30))
ok(g1 is not None and g1.shape[1] <= 3,
   f"竖笔画不被当成网格线抹掉（实得 {None if g1 is None else g1.shape}）")

#   网格线本身（上下顶到边）必须被抹掉
line_cell = Image.new("L", (40, 30), 255)
ld = ImageDraw.Draw(line_cell)
ld.line([(0, 0), (0, 29)], fill=0)      # 贯通整列的网格线
gl = pdr.cell_glyph(line_cell, (0, 0, 40, 30))
ok(gl is None, "贯通整列的网格线被抹掉")

#   横线按行抹（横线整行贯通，与字笔画不会混淆）
h_cell = Image.new("L", (40, 30), 255)
hd = ImageDraw.Draw(h_cell)
hd.line([(0, 0), (39, 0)], fill=0)      # 贯通整行的横线
gh = pdr.cell_glyph(h_cell, (0, 0, 40, 30))
ok(gh is None, "贯通整行的横线被抹掉")

# ---------------------------------------------------------------------------
# 3. normalize：尺寸归一 + 零均值单位方差
# ---------------------------------------------------------------------------
n = pdr.normalize(np.array([[0.0, 5.0], [5.0, 0.0]]))
ok(n.shape == (pdr.NORM_H, pdr.NORM_W),
   f"normalize 输出 {pdr.NORM_H}×{pdr.NORM_W}（实得 {n.shape}）")
ok(abs(float(n.mean())) < 1e-6, "normalize 零均值")
ok(abs(float(n.std()) - 1.0) < 0.05, "normalize 单位方差")

# ---------------------------------------------------------------------------
# 4. DigitTemplates：整格模板 + 单字符模板分开记账
# ---------------------------------------------------------------------------
tpl = pdr.DigitTemplates()
a = np.zeros((10, 12), dtype=np.uint8)
a[:, :5] = 3
tpl.add("5", a)
ok(callable(getattr(tpl, "classify", None)), "DigitTemplates.classify 可用")
v, s = tpl.classify(a)
ok(v == "5" and s > 0.99, f"整格模板自匹配（{v}/{s:.3f}）")

b = np.zeros((10, 12), dtype=np.uint8)
b[:, 6:] = 3          # 完全不同的形态
v2, s2 = tpl.classify(b)
ok(v2 is None or s2 < 0.9, f"不同形态不误匹配（{v2}/{s2:.3f}）")

# 单字符模板走另一套阈值
tpl2 = pdr.DigitTemplates()
c = np.zeros((10, 12), dtype=np.uint8)
c[:, :5] = 3
tpl2.add_part("5", c)
v3, s3 = tpl2.classify(c)
ok(v3 == "5" and s3 >= pdr.MIN_SCORE_SINGLE,
   f"单字符模板自匹配（{v3}/{s3:.3f}）")
ok(pdr.MIN_SCORE_SINGLE < pdr.MIN_SCORE,
   "单字符阈值必须低于整格阈值")

# ---------------------------------------------------------------------------
# 5. _slice_char：多字符格切出单字符
# ---------------------------------------------------------------------------
# ★ 两个墨块**故意不等宽**（5px 与 9px，间隙在 5..11）：
#   等分切法会切在 x=10（正好落在第二个墨块里），把「2」劈成两半；
#   间隙法切在间隙中点 x=8，才是真正的字符边界。
g25 = np.zeros((10, 20), dtype=np.uint8)
g25[:, 0:5] = 1
g25[:, 11:20] = 1
sub0 = pdr._slice_char(g25, 0, 2)
sub1 = pdr._slice_char(g25, 1, 2)
ok(sub0 is not None and sub1 is not None, "多字符可切两半")
ok(sub0 is not None and sub1 is not None and sub0.shape[1] < g25.shape[1],
   "切出的单字符比原格窄")
ok(sub0 is not None and sub1 is not None and
   sub0.shape[1] != sub1.shape[1],
   "两半宽度不同（按墨迹间隙切，不是机械等分）")
ok(sub0 is not None and sub0.shape[1] == 8,
   f"左半切在间隙中点 x=8（实得 {None if sub0 is None else sub0.shape[1]}）")
ok(sub1 is not None and sub1.shape[1] == 12,
   f"右半从 x=8 起（实得 {None if sub1 is None else sub1.shape[1]}）")
ok(pdr._slice_char(np.zeros((10, 1), dtype=np.uint8), 0, 2) is None,
   "过窄的格切不出单字符")

# ---------------------------------------------------------------------------
# 6. resolve_by_total：三道守卫
# ---------------------------------------------------------------------------
# ① 整除守卫
out, why = pdr.resolve_by_total([(0, "20", 1.0), (1, None, 0.2),
                                  (2, None, 0.2)], 45)
ok(out[1][1] is None and out[2][1] is None, "不能整除 → 不解算")
ok("整除" in why, "整除守卫有说明")

# ② 范围守卫
out, why = pdr.resolve_by_total([(0, "20", 1.0), (1, None, 0.2)], 120)
ok(out[1][1] is None, "解出 100 超范围 → 不解算")
ok("超出合理范围" in why, "范围守卫有说明")

# ③ 伪正确防线（字宽判据）
#    6px 的格是单字符；解出 30（两位）装不下 → 拒绝
out, why = pdr.resolve_by_total(
    [(0, "20", 1.0), (1, "20", 1.0), (2, None, 0.2), (3, None, 0.2)],
    100, [15, 15, 6, 6])
ok(out[2][1] is None and out[3][1] is None,
   "6px 格解出 30（2位）→ 拒绝（伪正确防线）")
ok("伪正确" in why, "伪正确有说明")

#    同样 6px 格，解出 5（一位）→ 放行
out, why = pdr.resolve_by_total(
    [(0, "20", 1.0), (1, "20", 1.0), (2, None, 0.2), (3, None, 0.2)],
    50, [15, 15, 6, 6])
ok(out[2][1] == "5" and out[3][1] == "5", "6px 格解出 5（1位）→ 放行")

#    13px 的格是双字符；解出 5（一位）→ 拒绝
out, why = pdr.resolve_by_total(
    [(0, "20", 1.0), (1, "20", 1.0), (2, None, 0.2), (3, None, 0.2)],
    50, [15, 15, 13, 13])
ok(out[2][1] is None and out[3][1] is None,
   "13px 格解出 5（1位）→ 拒绝（格宽说明是两位数）")

#    未知行宽度不一致 → 不是同一个字形 → 拒绝
out, why = pdr.resolve_by_total(
    [(0, "20", 1.0), (1, None, 0.2), (2, None, 0.2)], 50, [15, 6, 13])
ok(out[1][1] is None and out[2][1] is None, "宽度不一致 → 不解算")
ok("不是同一个字形" in why, "同字形守卫有说明")

#    已识别合计已达/超总量 → 无未知行可解
out, why = pdr.resolve_by_total([(0, "60", 1.0), (1, None, 0.2)], 50)
ok(out[1][1] is None, "已识别已超总量 → 不解算")
ok("已达" in why or "无未知行" in why, "超量守卫有说明")

#    全部识别 → 不解算也不报错
out, why = pdr.resolve_by_total([(0, "20", 1.0), (1, "30", 1.0)], 50)
ok(out[0][1] == "20" and out[1][1] == "30", "全部识别时保持原值")
ok("全部识别" in why, "全部识别有说明")

# ---------------------------------------------------------------------------
# 7. filter_bands：剔超宽杂格 + **保留原始行带序号** + 返回对齐的 widths
# ---------------------------------------------------------------------------
#   ★ 序号必须是**原始行带序号**，不能重编号为 0 起连续：
#     行带序号是「专业行」与「数字格」对齐的权威依据。
#     浙江警察学院 2025：专业名跨两个带合并成一行（14 带 → 13 行），
#     重编号会让两边整体错位——错的数字配上错的名字，对账闸门也看不出来。
fb, fbw, why = pdr.filter_bands(
    [(0, "20", 1.0), (1, None, 0.2), (2, "10", 1.0)], [12, 132, 20])
ok(len(fb) == 2, "超宽带被剔掉")
ok(fb[0][0] == 0 and fb[1][0] == 2,
   "剔后保留原始行带序号（不重编号）——对齐的依据不能被改写")
ok(fbw == [12, 20], "filter_bands 返回过滤后的 widths（与 keep 对齐）")
ok("剔除 1 个" in why, "filter_bands 有说明")

fb, fbw, why = pdr.filter_bands([(0, "20", 1.0), (1, "10", 1.0)], [12, 20])
ok(len(fb) == 2 and fbw == [12, 20], "全部像数字格时原样保留")

# ---------------------------------------------------------------------------
# 8. read_column_wide：skip_bands 必须在编号前生效
# ---------------------------------------------------------------------------
#    造一张 3 行 1 列的表，第 0 行放「表头」，第 1/2 行放数字
img = Image.new("L", (60, 90), 255)
dr = ImageDraw.Draw(img)
for y in (0, 30, 60, 89):        # 边框画在图内（89 而非 90，否则最末一条被裁掉）
    dr.line([(0, y), (60, y)], fill=0, width=1)
dr.rectangle([8, 4, 28, 26], fill=0)     # 表头块（宽 21）
dr.rectangle([20, 34, 32, 56], fill=0)   # 数字 1（宽 13）
dr.rectangle([20, 64, 32, 86], fill=0)   # 数字 2（宽 13）
imd = np.array(img) < 160
rws = pdr.find_rows(img, imd)
ok(len(rws) == 3, f"测试表 3 个行带（实得 {len(rws)}）")

t2 = pdr.DigitTemplates()
num = np.zeros((22, 13), dtype=np.uint8)
num[:, :6] = 2
t2.add("20", num)
res, ws = pdr.read_column_wide(img, (0, 60), rws, t2)
ok(len(res) == 3, f"未跳表头时读到 3 格（实得 {len(res)}）")
res2, ws2 = pdr.read_column_wide(img, (0, 60), rws, t2, {0})
ok(len(res2) == 2, f"跳过 band0 后剩 2 格（实得 {len(res2)}）")
ok(res2[0][0] == 1 and res2[1][0] == 2,
   "跳过后保留**原始行带序号**（跳过 band0 → 剩 1、2，不重编号）——"
   "行带序号是专业行↔数字格对齐的权威依据，不能被改写")

# ---------------------------------------------------------------------------
# resolve_by_total：未知行的宽度必须按**位置**取，不能按**行带号**取
#   ★ 失效姿势（杭电 2024）：res 的元素是 (行带号, 值, 分数)，
#     行带号是网格坐标（可能从 1 开始、也可能有空洞），而 widths 是
#     **按 res 顺序**排的。用行带号索引 widths 会整体错位一格，
#     把「12px 的 5」比成「29px 的另一格」，判成「宽度不一致」而拒绝解算
#     → 整源合计 385 < 450 被对账闸门拒掉。
#   本例：行带号从 1 起，未知格在**位置 1**（宽 30px，装得下两位数），
#     要解的值是 5（一位数）——按位置取宽度必须判「伪正确」而拒绝；
#     按行带号取会越界拿到空列表、跳过宽度检查，把 5 硬解出来。
# ---------------------------------------------------------------------------
_r1, _w1 = pdr.resolve_by_total(
    [(1, "1", 1.0), (2, None, 0.0)], 6, [12, 30])
ok(_r1[1][1] is None,
   f"未知行宽度按位置取（宽 30px 装不下一位数 5，必须拒绝解算）——"
   f"实得 {_r1[1][1]!r}")
_r2, _w2 = pdr.resolve_by_total(
    [(1, "1", 1.0), (2, None, 0.0)], 6, [12, 12])
ok(_r2[1][1] == "5",
   f"宽度相符时正常解出（实得 {_r2[1][1]!r}）")
ok([x[0] for x in _r2] == [1, 2],
   "解算后**行带号原样保留**（不被重编号）")

print(f"PASS {PASS} FAIL {FAIL}")
raise SystemExit(1 if FAIL else 0)
