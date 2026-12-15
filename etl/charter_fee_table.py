"""章程「逐专业学费表」抽取（G-05 学费扩面，2026-12-13）。

## 为什么需要这个模块

`school_fee_range` 的校级区间只来自 `charter_clause` 里 `category='tuition'`
的**散文**条款，其正则要求「金额 + 元 + /年」。但真实章程的主流写法是**表格**：

    学院名称 | 招生专业        | 学费标准（元/年） | 选考科目要求
    法学院   | 法学            | 5000              | 不提科目要求
    地理学院 | 地理科学（师范）| 4000（师范）4500（非师范） | 地理

单元格里是**裸数字**（「5000」「4500」），既没有「元」也没有「/年」，
散文正则一条都匹配不到。实测 2026 在浙招生、却无校级学费的 1,259 校里，
有 256 校的章程含此类表格、累计 10,399 个专业行 —— 全部被漏掉。

★ 这类表格是**专业级**学费，不是校级多档，因此它同时解决两件事：
  ① 校级区间（取该校全部专业行的 min/max）；
  ② `core_program.tuition`（按专业名精确匹配回填，符合 BB36 的口径要求）。

## 抽取判据（宁可漏，不可错）

1. 表头行必须在**前 3 行**内，且含「学费」字样（学费标准 / 学费（元/年）…）。
2. 专业列：表头里含「专业」的列；没有则退回「含学费列的左邻列」。
   ★ 不能用固定列号 —— 合并单元格展开后列位会变。
3. 金额：单元格内所有 `\\d{3,6}`，过滤到 [2000, 300000]。
   一个单元格多个金额（「4000（师范）4500（非师范）」）→ 取 min/max 区间。
4. 行过滤：专业名为空 / 含「合计」「总计」「备注」/ 长度 < 2 → 丢弃。
5. **不做任何跨列猜测**：抽不到学费列就整表放弃，绝不拿别的列充数。

用法：
    from charter_fee_table import extract_fee_rows
    rows = extract_fee_rows(html_text)   # [{major_name, fee_lo, fee_hi}]
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "etl"))

import plan_extract as pe  # noqa: E402

# 表头识别：学费列
_FEE_HEADER = re.compile(r"学费|收费标准|学费标准")
# 表头识别：专业列。
# ★ 不能只写「含专业」——「专业代码」也含「专业」，会把它当成专业名列
#   （实测北京北大方正软件职业技术学院：抽出来的 major_name 全是 510203 这种代码）。
#   所以分三档：优选「招生专业/专业名称」→ 其次任何含专业且非代码/序号 → 最后左邻。
_MAJOR_HEADER_PREF = re.compile(r"招生专业|专业名称|专业名")
_MAJOR_HEADER_ANY = re.compile(r"专业")
_MAJOR_HEADER_BAD = re.compile(r"代码|序号|编号|层次|学制|门类|大类|计划|人数")
# 一格多专业：「广告学、传播学、工商管理…」共用一个学费 —— 必须拆开，
# 否则永远匹配不到 core_program 的单个专业名（实测中国戏曲学院、北京服装学院）。
_MAJOR_SPLIT = re.compile(r"[、，,；;]")
# 金额：裸数字或带千分位；不带「元」也要认
_AMOUNT = re.compile(r"\d{1,3}(?:[,\s]\d{3})+(?!\d)|\d{3,6}(?!\d)")
# 行噪声
_ROW_NOISE = re.compile(r"^(?:合计|总计|小计|备注|说明|注[:：]|—|-|/|无)$")
# 学院名特征：整格只有「XX学院/学部/系/中心」时不是专业名
_COLLEGE_ONLY = re.compile(r"^[\u4e00-\u9fa5]{2,12}(?:学院|学部|系|中心|研究院)$")

FEE_MIN, FEE_MAX = 2000, 300000


def _norm_cell(c: str) -> str:
    return re.sub(r"\s+", "", c or "")


def _amounts(cell: str) -> list[int]:
    out: list[int] = []
    for m in _AMOUNT.finditer(cell or ""):
        try:
            n = int(m.group(0).replace(",", "").replace(" ", ""))
        except ValueError:
            continue
        if FEE_MIN <= n <= FEE_MAX:
            out.append(n)
    return out


def _locate_columns(rows: list[list[str]]) -> tuple[int, int, int] | None:
    """在表头附近定位 (表头行号, 专业列, 学费列)。找不到返回 None。"""
    for hi in range(min(3, len(rows))):
        head = rows[hi]
        fee_cols = [i for i, c in enumerate(head) if _FEE_HEADER.search(_norm_cell(c))]
        if not fee_cols:
            continue
        fee_col = fee_cols[0]
        major_col = None
        # 一档：明确的「招生专业 / 专业名称」
        for i, c in enumerate(head):
            if i == fee_col:
                continue
            h = _norm_cell(c)
            if _MAJOR_HEADER_PREF.search(h) and not _MAJOR_HEADER_BAD.search(h):
                major_col = i
                break
        # 二档：任何含「专业」但不含 代码/序号/层次 的列
        if major_col is None:
            for i, c in enumerate(head):
                if i == fee_col:
                    continue
                h = _norm_cell(c)
                if _MAJOR_HEADER_ANY.search(h) and not _MAJOR_HEADER_BAD.search(h):
                    major_col = i
                    break
        if major_col is None:
            # 三档：学费列左邻第一个非空表头列
            for i in range(fee_col - 1, -1, -1):
                if _norm_cell(head[i]):
                    major_col = i
                    break
        if major_col is None or major_col == fee_col:
            continue
        return hi, major_col, fee_col
    return None


def extract_fee_rows(html_text: str) -> list[dict]:
    """从章程 HTML 抽出逐专业学费行。

    返回 [{major_name, fee_lo, fee_hi}]，按出现顺序；同一专业名重复出现时
    **只保留第一条**（章程里偶尔既有主表又有补充说明表）。
    """
    out: list[dict] = []
    seen: set[str] = set()
    try:
        tables = pe.parse_tables(html_text, expand_merged=True)
    except Exception:
        return out

    for rows in tables:
        if not rows or len(rows) < 3:
            continue
        loc = _locate_columns(rows)
        if loc is None:
            continue
        hi, mcol, fcol = loc
        for row in rows[hi + 1:]:
            if len(row) <= max(mcol, fcol):
                continue
            cell = _norm_cell(row[mcol])
            if len(cell) < 2 or _ROW_NOISE.match(cell):
                continue
            fees = _amounts(row[fcol])
            if not fees:
                continue
            lo, hi_v = min(fees), max(fees)
            # ★ 一格多专业共用一个学费：拆开逐个登记。
            #   不拆则「广告学、传播学、工商管理…」这种整串永远匹配不到
            #   core_program 的单专业名，等于白抽（实测北服 13 个专业只剩 1 行）。
            names = [p for p in (_norm_cell(x) for x in _MAJOR_SPLIT.split(cell)) if len(p) >= 2]
            if not names:
                names = [cell]
            for major in names:
                if _ROW_NOISE.match(major) or _COLLEGE_ONLY.match(major):
                    continue
                if major in seen:
                    continue
                seen.add(major)
                out.append({
                    "major_name": major,
                    "fee_lo": lo,
                    "fee_hi": hi_v,
                })
    return out


def school_fee_range(fee_rows: list[dict]) -> tuple[int | None, int | None]:
    """把逐专业学费行汇总成校级区间（取全校 min/max）。"""
    if not fee_rows:
        return None, None
    lo = min(r["fee_lo"] for r in fee_rows)
    hi = max(r["fee_hi"] for r in fee_rows)
    return lo, hi
