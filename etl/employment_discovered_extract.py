#!/usr/bin/env python3
"""G-19 扩面：抽取 `status='discovered'` 条目的正文并产出候选指标。

背景（2026-12-12）：
  `employment_report_discover.py` 从 555 个就业网入口里找到 41 条校级报告，
  写入 `employment_report_status.json`（status='discovered'）。这些条目**不在**
  华禹索引里，既有 `employment_report_import.py` 的 main() 只遍历索引，处理不到。

做法：
  - 直接读 status，挑 status='discovered' 的条目；
  - 目标是 PDF → 用 fitz 抽文本层；文本不足 → 逐页渲染 + RapidOCR；
    目标是正文页 → 抽正文纯文本（≥200 字且含「就业」+「率」才收）；
  - 复用**既有** `extract_candidates()` 与 `write_outputs()`，口径守卫完全同源；
  - 只写 status / candidates 文件，**不动数据库**（入库仍走 employment_metric_upsert.py）。

用法：
  python etl/employment_discovered_extract.py --dry-run
  python etl/employment_discovered_extract.py --apply
"""
from __future__ import annotations

import argparse
import json
import re
import ssl
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
OUTDIR = ROOT / "data" / "employment" / "reports"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
CANDIDATES = ROOT / "data" / "employment" / "employment_report_candidates.json"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
CTX = ssl._create_unverified_context()
MIN_TEXT = 200
TAG_RE = re.compile(r"<[^>]+>")
SCRIPT_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.I | re.S)


def normalize_url(url: str) -> str:
    """把路径/查询里的中文百分号编码。

    urllib 直接发含汉字的 URL 会抛 `UnicodeEncodeError: ascii codec`，
    这正是四川大学 2021 报告（`/20220517/四川大学2021届…pdf`）的失败原因。
    已编码的 `%XX` 必须保持原样，否则会二次编码成 `%25E5...`。
    """
    import urllib.parse as up
    if url.isascii():
        return url
    p = up.urlsplit(url)
    path = re.sub(r"%(?![0-9A-Fa-f]{2})", "%25", p.path)
    query = re.sub(r"%(?![0-9A-Fa-f]{2})", "%25", p.query)
    return up.urlunsplit((
        p.scheme, p.netloc,
        up.quote(path, safe="/%:@&=+$,;!*'()~-._"),
        up.quote(query, safe="/%:@&=+$,;?~!*'()_-."),
        p.fragment,
    ))


def fetch_bytes(url: str, timeout: int = 30) -> bytes:
    req = urllib.request.Request(normalize_url(url), headers={
        "User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout, context=CTX) as r:
        return r.read(60 * 1024 * 1024)


def html_text(raw: bytes) -> str:
    head = raw[:3000].decode("ascii", "ignore").lower()
    m = re.search(r'charset\s*=\s*["\']?([\w-]+)', head)
    enc = m.group(1) if m else "utf-8"
    for e in (enc, "utf-8", "gb18030"):
        try:
            h = raw.decode(e)
            break
        except (UnicodeDecodeError, LookupError):
            continue
    else:
        h = raw.decode("utf-8", "ignore")
    h = SCRIPT_RE.sub(" ", h)
    h = re.sub(r"<br\s*/?>|</p>|</div>|</tr>", "\n", h, flags=re.I)
    txt = TAG_RE.sub("", h)
    return re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]{2,}", " ", txt)).strip()


def pdf_text(path: Path) -> tuple[str, int]:
    import fitz  # PyMuPDF
    doc = fitz.open(path)
    pages = len(doc)
    txt = "\n".join(p.get_text() for p in doc)
    doc.close()
    return txt, pages


_OCR = None


def _ocr_engine():
    """统一延迟创建 RapidOCR（与 employment_official_collect 同源模型）。"""
    global _OCR
    if _OCR is None:
        from rapidocr_onnxruntime import RapidOCR
        _OCR = RapidOCR()
    return _OCR


def ocr_pdf(path: Path) -> str:
    """文本层不足时的 OCR 回退（逐页渲染）。"""
    import fitz
    ocr = _ocr_engine()
    doc = fitz.open(path)
    out = []
    for i, page in enumerate(doc):
        pix = page.get_pixmap(dpi=200)
        res, _ = ocr(pix.tobytes("png"))
        out.append("".join(x[1] for x in res) if res else "")
        if i >= 60:  # 报告一般 <60 页，超出截断防跑飞
            break
    doc.close()
    return "\n".join(out)


def safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", s)[:80]


# ───────────────────────── 校级总体口径闸门（G-19 caliber gate） ─────────────────────────
# 为什么需要单独一层：
#   `extract_candidates()` 是「候选发现器」，宁多勿漏——它会把
#   「师范生 63.64%」「疆内生源 65.28%」「农学最高 80.56%」「困难生 68.13%」
#   「2023届 92.30%」「截至6月30日 65.76%」全部抓成 graduation_rate/全体。
#   这些值进库会直接污染校级口径（G-19 铁律：毕业去向落实率 ≠ 各分项）。
#
# ★ 不能用「snippet 里出现分项词就拒」的做法（2026-12-12 实测踩坑）：
#   同一段落里往往先写校级总体、再展开分项，snippet 前后 60 字内
#   必然混入「本科」「师范」等词；而表格抽取的 flat 文本还会把相邻
#   单元格的数字糊在一起（「…最高，达3996.30%」）。
#   正确判据只看两处：
#     (a) 数值**前面最近的标签**是不是分项群体（「男性毕业生…落实率为」）；
#     (b) 数值前面有没有**校级显式标记**（「学校…毕业生」「全校」「总体」
#         「我校2025届毕业生」），且标记之后没有更近的分项标签接管。
SUBGROUP_KW = (
    "男", "女", "生源", "疆内", "疆外", "北疆", "南疆", "困难", "残疾",
    "师范", "教育类", "非教育类", "学科门类", "门类",
    "学院", "学部", "系", "班级", "少数", "民族", "汉族", "定向", "委培",
    # 上海交大 2023「校本部 98.51%」与「医学院 95.71%」并列，
    # 校本部不是全校口径（二下回采实测）。
    "校本部",
    "本科", "硕士", "博士", "研究生", "专科", "高职", "职教本科", "专升本",
    # 四川大学 2021 踩坑：「重点群体 / 建档立卡毕业生 / 残疾人」是帮扶分项，
    # 不是全校总体，必须拒收。
    "重点群体", "建档立卡", "帮扶", "低保", "零就业",
)
# 「截至 6 月 30 日 / 8 月 31 日」是离校/初次口径，不是年终口径
CALIBER_KW = ("离校", "初次", "调研", "8月31日", "6月30日", "12月30日")
# 「本校…81.45%。在与疆内院校A（86.60%…」是同类院校对比段
COMPARE_KW = ("同类院校", "院校A", "院校B", "院校C", "比对", "对标")
SCHOOL_MARK_RE = re.compile(
    r"(?:全校|学校|我校|本校|学院|大学)(?:20\d{2}届)?(?:全体)?(?:毕业生|本科毕业生)?")
LABEL_RE = re.compile(r"([\u4e00-\u9fa5A-Za-z0-9]{2,18}?)(?:为|达|是|：|:)\s*$")
# ★ 标签常常以指标名结尾（「男性毕业生毕业去向落实率」），只看最后 18 字
#   会把群体词挤出去，于是把「分项」误判成「正常标签」。先剥掉指标名词尾。
LABEL_SUFFIX_RE = re.compile(
    r"(?:毕业去向落实率|毕业去向落实比例|毕业去向率|落实率|就业率|升学率|深造率"
    r"|月均收入|平均月收入|月收入|平均薪酬|月薪|比例|占比|率)+$")
# 「无主表头」：标签以这些词开头说明前一段标题被切掉了，
# 百分比因此没有归属（「毕业去向落实率为91.51%」前面丢了「年终」）。
# 这种情况只允许走数值后紧随的「（截至12月31日）」类佐证，否则拒收。
ORPHAN_HEAD = ("率", "比", "占比")
# 正常指标名开头（剥完词尾后剩下的「总体/年终/初次/毕业生…」）
NORMAL_HEAD = ("总体", "年终", "毕业生", "全校", "学校", "本校", "我校",
               "离校", "初次", "调研", "届", "年", "总体就业", "本科", "专科")


def _nearest_label(flat: str, s: int) -> str:
    """取数值前最近的「标签…为/达」标签文本（最多回溯 24 字）。"""
    seg = flat[max(0, s - 24):s]
    m = LABEL_RE.search(seg)
    return m.group(1) if m else seg[-14:]


def _preceding_entity(flat: str, s: int, label: str) -> str:
    """标签自身的**限定语**：标签里没有群体词时，群体词可能在标签前面
    （「男性毕业生落实人数2038人，年终毕业去向落实率为91.60%」——
    这个 91.60 的主语是「男性毕业生」）。取标签起点前 10 字。"""
    seg = flat[max(0, s - 24):s]
    m = LABEL_RE.search(seg)
    start = s - len(seg) + (m.start() if m else 0)
    return flat[max(0, start - 10):start]


def caliber_gate(cand: dict, flat: str, pos: int) -> str | None:
    """返回 None 表示放行；返回字符串表示拒收原因。pos 为数值起点。"""
    code = cand["metric_code"]
    if code not in ("graduation_rate", "employment_rate", "further_study_rate",
                    "avg_monthly_salary", "overseas_study_rate",
                    "region_zhejiang_share"):
        return f"未纳入闸门的指标 {code}"
    if cand["level_scope"] != "全体":
        return f"分学历口径 {cand['level_scope']}"
    snip = cand.get("snippet") or ""
    before = flat[max(0, pos - 60):pos]
    label = _nearest_label(flat, pos)
    # 剥掉指标名词尾后的「主体部分」：群体词都在这一段里
    subject = LABEL_SUFFIX_RE.sub("", label) or label

    # (a) 最近标签本身是分项群体 → 直接拒（最硬判据）。
    #     ★ 不查「专科」「学院」：「专科学校毕业生」「职业技术学院毕业生」
    #       是校名，不是分项。
    if any(k in subject for k in SUBGROUP_KW):
        return f"最近标签为分项「{subject[-10:]}」"
    # (a2) 标签没有群体词时，看标签的**限定语**（主语）是不是分项群体。
    #      窗口要跨过「落实人数2038人，」这类插话，否则主语被数字串挤出去：
    #      「…男性毕业生落实人数2038人，年终毕业去向落实率为91.60%」。
    #      ★ 但「学校2025届毕业生中，男性毕业生…」是**分项章节开头**：
    #        以「学校…毕业生中」收尾说明这是「其中」的展开，不是校级总体。
    #        同时，如果窗口里既有群体词、又有校名开头，按分项判（宁漏不错）。
    #      ★★ 2026-12-12 说明：本窗口**故意不按句读切分**。分项主语常被
    #        「落实人数2038人，」这类插话与数值隔开，切了就会漏判。
    #        跨句噪声由下面的 ent2 用「校级标记重置主语」处理。
    ent = flat[max(0, pos - 34):pos]
    if any(k in ent for k in SUBGROUP_KW):
        return f"限定语为分项「{ent[-12:]}」"
    # 主语被 34 字窗口切掉时（「…北疆生源毕业生毕业人数2003人，落实人数
    # 1850人，年终毕业去向落实率为」），「源毕业生」只剩半个词。
    # 再往前看 14 字补齐主语，仍只做群体词匹配。
    # ★★ 2026-12-12 修复误杀（上海财经大学浙江学院 2025 的 93.99%）：
    #    48 字窗口会跨过**上一节标题**，把「毕业生**生源地**分布二、…」卷进来，
    #    「生源」二字命中而误拒校级总体。
    #    本窗口的唯一用途是「补回被插话挤走的主语」，而**校级标记会把主语
    #    重置为全校**——「…学校2025届毕业生毕业去向落实率为」里的主语是学校，
    #    不是前面那句标题。所以：窗口从最后一个校级标记之后开始算。
    #    真实分项（「北疆生源毕业生…」）不含校级标记，行为不变。
    ent2 = flat[max(0, pos - 48):pos]
    for _mk in ("学校", "我校", "本校", "全校"):
        _j = ent2.rfind(_mk)
        if _j >= 0:
            ent2 = ent2[_j + len(_mk):]
    if any(k in ent2 for k in ("生源", "疆内", "疆外", "北疆", "南疆", "民族")):
        return f"限定语为分项「{ent2[-16:]}」"
    if re.search(r"毕业生中[，,]$", ent):
        return "分项章节（「毕业生中，…」展开）"
    # (a4) 表格「合计」行：数值前的标签串里带「合计」，
    #      说明取的是整行合计而不是总体（「合计1735159191.70…」）。
    if "合计" in flat[max(0, pos - 16):pos]:
        return "表格合计行"
    # (a3) 同句里出现「20XX届」且不是本报告届次 → 往届对比值
    m_y = None
    for m_y in re.finditer(r"(20\d{2})届", flat[max(0, pos - 30):pos]):
        pass
    if m_y and cand.get("grad_year") and int(m_y.group(1)) != int(cand["grad_year"]):
        return f"往届对比值（{m_y.group(1)}届）"
    # (b) 口径词必须在标签附近（整段扫会误杀：相邻分项句子带「离校/初次」）
    if any(k in before[-26:] for k in CALIBER_KW):
        return "非年终口径（离校/初次/调研）"
    if any(k in before[-40:] for k in COMPARE_KW):
        return "同类院校对比段"
    # (c) 公式说明（「…率=…×100%」）不是实测值
    if re.search(r"[×xX*]\s*100\s*%", before):
        return "公式说明而非实测值"
    # (d) 100% 且语境是子群极值
    if cand["value"] >= 99.99 and re.search(r"(最高|均达|均为|达)", snip):
        return "子群极值 100%"
    # (e) 表格串列伪值：标签里混进数字串（「达3996.30%」「40080.691211」）。
    #     ★ 不能只看「有数字就拒」——「2025届毕业生年终毕业去向落实率」
    #       里的 2025 是届次，属正常。判据：数字出现在标签**中间**且不是
    #       2 位年份段；或标签以数字开头（纯数字串）。
    #     ★★ 2026-12-12 修回溯漏洞：原写法 `\d{2,}(?!届)` 会**回溯**——
    #        「2025届」先匹配 2025 再看「届」失败，退一位变「202」再看「2」，
    #        非「届」于是判成伪值。上财浙江学院 2025 的 93.99 因此被误拒。
    #        加 `(?<!\d)` 与 `(?![\d届])` 双端夹紧，年份段才不会被腰斩。
    #        「达3996.30」（3996 后是「.」）与「40080.69」仍然照拒。
    if re.match(r"\d", label) or re.search(r"(?<!\d)\d{2,}(?![\d届])", label[4:]):
        return f"表格串列伪值「{label[-12:]}」"
    # (f) 无主标签（表头被切）→ 只能靠数值后紧跟的日期/口径佐证。
    #     ★ 剥词尾后以「率/比」开头说明切在了指标名中间（「率2024届毕业生总体」）；
    #       若剥完后是正常词头（「毕业生总体」「年终」「总体」），属正常写法。
    #     ★★ 2026-12-12：那个开头的「率」可能只是**上一节标题**的残字
    #        （「（一）总体毕业去向及落实率**率**学校2025届毕业生…」），
    #        真正的标签紧随其后。先剥掉残字再判词头，否则会把
    #        「学校2025届毕业生毕业去向落实率」这种最标准的写法判成无主。
    #        纯残字（「率为91.51%」剥完为空）仍然照拒，判据不变。
    _core = subject.lstrip("".join(ORPHAN_HEAD))
    if label[:1] in ORPHAN_HEAD and not _core.startswith(NORMAL_HEAD):
        tail = flat[pos:pos + 22]
        if re.search(r"(截至|年终|12月31日|年底)", tail):
            return None
        return f"无主标签「{label[-12:]}」"
    # (g) 通过。只靠 (a)(a2)(b) 三道判定群体口径；
    #     不再要求「学校」字样——报告里最常见的写法就是
    #     「2025届毕业生毕业去向落实率为X%」，强制要求会大面积漏采。
    return None


def _val_re(val: str) -> str:
    """按数值等价匹配数值串：98.0 命中 98 / 98.00，但不得命中 98.02。

    浙江药科 2023 的性别分项 98.00% 曾被定位到总体 98.02% 上（"98.0"
    是 "98.02" 的前缀），闸门看到的是总体那句，于是分项值被放行。
    """
    v = val.strip()
    if "." in v:
        v = v.rstrip("0").rstrip(".")
    if "." in v:
        return r"(?<![\d.])" + re.escape(v) + r"0*(?![\d.])"
    return r"(?<![\d.])" + re.escape(v) + r"(?:\.0+)?(?![\d.])"


def _locate(cand: dict, flat: str) -> int:
    """把候选数值定位到正文中的**叙述句**，避开 PDF 表格里的同串数字。

    四川大学 2021：「27.29」先出现在表格残片「73612.24%731.21%80913.46%合计4401…」，
    后出现在正文「2021届毕业生国内升学4401人，国内升学率为27.29%」。
    旧定位命中前者，闸门把「合计4401」当限定语而误拒。
    优先顺序：完整标签+数值 → 任意中文标签+数值 → snippet 锚点 → 全文首次。
    """
    val = str(cand["value"])
    vre = _val_re(val)
    label = re.sub(r"\s+", "", (cand.get("label") or "").strip())
    pres = []
    if label:
        pres.append(re.escape(label) + r"(?:为|达|是|：|:)\s*")
    pres.append(r"[\u4e00-\u9fa5]{2,18}(?:为|达|是|：|:)\s*")
    snip = re.sub(r"\s+", "", cand.get("snippet") or "")
    anchor = flat.find(snip[:20]) if snip else -1
    for pre in pres:
        ms = list(re.finditer("(?P<num>" + vre + r")", flat))
        # 只保留前面紧接标签短语的匹配
        ms = [m for m in ms
              if re.search("(?:" + pre + ")$", flat[max(0, m.start() - 24):m.start()])]
        if not ms:
            continue
        if anchor >= 0:
            m = min(ms, key=lambda x: abs(x.start() - anchor))
        else:
            m = ms[0]
        return m.start()
    if anchor >= 0:
        m = re.compile(vre).search(flat, anchor)
        if m:
            return m.start()
    m = re.compile(vre).search(flat)
    return m.start() if m else flat.find(val)


def apply_gate(cands: list[dict], flat: str) -> tuple[list[dict], list[dict]]:
    """定位候选数值在 flat 中的位置，再过闸门。"""
    kept, dropped = [], []
    for c in cands:
        pos = _locate(c, flat)
        if pos < 0:
            dropped.append({**c, "gate": "无法在正文定位数值"})
            continue
        why = caliber_gate(c, flat, pos)
        if why:
            dropped.append({**c, "gate": why})
        else:
            kept.append(c)
    return kept, dropped


# ───────────────────── 第二道严格闸门：宁漏不错 ─────────────────────
# 第一道闸门抓「分项群体 / 学历 / 离校口径 / 表格串列」，但仍有三类硬伤：
#   1) 四川/安徽学校的「省内就业」被写进 region_zhejiang_share（浙江省占比列）
#      —— 外省的「省内」根本不是浙江，这是**字段语义错误**，必须按校名拒；
#   2) 「就业率的计算公式为…」「指标体系权重表」被当成实测率；
#   3) 「协议和合同就业率 57.16%」「待就业率 2.43%」被当成总体就业率。
# 这一层只放行**有明确校级主体 + 明确口径**的值，其余一律拒收。
ZJ_HINT = ("浙江", "杭州", "宁波", "温州", "嘉兴", "湖州", "绍兴", "金华",
           "衢州", "舟山", "台州", "丽水", "浙大")
FORMULA_KW = ("计算公式", "公式为", "计算如下", "指标权重", "指标体系",
              "二级指标", "一级指标", "权重", "×100", "X100", "*100")
BAD_EMP_SUBJECT = ("协议", "合同", "待就业", "不就业", "暂不", "单位", "灵活",
                   "自主创业", "待业", "升学的毕业生")
BAD_STUDY_SUBJECT = ("待就业", "协议", "权重", "指标", "继续深造相关分析")
NON_YEarend_DATE_RE = re.compile(r"(?:截至|到|截止)[^。；]{0,12}?(\d{1,2})月(\d{1,2})日")
# ★ 2026-12-15：跨句/跨段找「统计截止日期」——滁州 2023 的截止日期写在
#   总体结论段（「截止2023年12月20日…落实率96.75%」），而候选命中的
#   是后面「（二）…落实率为96.75%」那句，只看本句会漏掉非年终口径。
#   上下文窗口放宽到 160 字，并覆盖「截止到 / 截止日期为 / 数据统计截止日期为」。
DATE_CTX_RE = re.compile(
    r"(?:统计截止时间为|统计截止日期为|数据统计截止日期为|截止到|截至|截止)"
    r"[^。；]{0,20}?(\d{1,2})月(\d{1,2})日")
# 专业/学院层面值（中原工学院 78.46「较低的专业是工商管理（78.46%）」）。
MAJOR_LEVEL_RE = re.compile(
    r"(?:各|分|按)?专业(?:中|的|是|为|层面|毕业生|就业率|落实率|升学率)|"
    r"专业是|专业中|各学院|学院中|学院为|分学院")


def _sentence(flat: str, pos: int) -> str:
    """数值所在的句子（PDF 去空白后按句号/分号切）。"""
    starts = [flat.rfind(x, 0, pos) for x in "。；;"]
    s = max(starts) + 1
    ends = [flat.find(x, pos) for x in "。；;" if flat.find(x, pos) >= 0]
    e = min(ends) if ends else min(len(flat), pos + 100)
    return flat[s:e]


def strict_gate(cand: dict, flat: str, pos: int) -> str | None:
    """第二道闸门。返回 None = 放行，字符串 = 拒收原因。"""
    code = cand["metric_code"]
    school = cand.get("school") or ""
    sent = _sentence(flat, pos)
    label = LABEL_SUFFIX_RE.sub("", _nearest_label(flat, pos))
    subject = label or _nearest_label(flat, pos)

    if any(k in sent for k in FORMULA_KW):
        return "公式/权重表，不是实测值"
    if "同类院校" in sent or "比对分析" in sent:
        return "同类院校对比段"
    # ★ 反向校区错配：标题写「某某大学珠海校区」但候选学校是校本部时，
    #   这是分校区数据，不能当校本部指标（二级下钻实测：北京师范大学珠海校区）。
    _title = cand.get("source_title") or ""
    for _campus in re.findall(r"[\u4e00-\u9fa5]{2,10}(?:校区|分校)", _title):
        _core = _campus.replace("校区", "").replace("分校", "")
        if _core and _core not in school:
            return f"主校候选指向分校区报告（{_campus}）"

    # ★ 字段语义：region_zhejiang_share 是「浙江省内就业占比」专用列，
    #   外省高校的「省内就业」指的是它自己那个省，绝不能写进这一列。
    if code == "region_zhejiang_share":
        if not any(k in school for k in ZJ_HINT):
            return f"非浙江高校的省内就业（{school[:8]}），非浙江省口径"
        if not re.search(r"浙江省|在浙|留浙|省内就业", sent):
            return "未写明浙江省口径"
        return None

    if code == "employment_rate":
        if any(k in subject for k in BAD_EMP_SUBJECT):
            return f"分项就业率「{subject[-10:]}」"
        if not re.search(r"(?:全校|学校|我校|本校|总体|20\d{2}届毕业生)", subject + sent[:20]):
            return "无校级主体"
        # 「就业率」必须明确是总体/全校，不接受单独的「就业率为」出现在段落中间
        if "总体就业率" not in subject and "全校" not in subject and \
                "总体就业" not in subject and "毕业生实现就业" not in sent:
            return "未见总体/全校标记"
        return None

    if code == "graduation_rate":
        # ★ 分校区候选不得套用主校报告（合肥工业大学(宣城校区) 2023 实测：
        #   来源标题是《合肥工业大学2023年毕业生就业质量报告》，数据是主校的）。
        _m = re.search(r"[（(]([^）)]*(?:校区|分校))[）)]", school)
        if _m:
            _campus = _m.group(1)
            _title = cand.get("source_title") or ""
            _core = _campus.replace("校区", "").replace("分校", "")
            if _campus not in _title and _core not in _title:
                return f"分校区候选指向主校报告（{_campus}）"
        # 帮扶/重点群体是分项，即使句子里出现「全校平均值」也不算总体。
        if any(k in sent for k in ("重点群体", "建档立卡", "残疾人", "帮扶",
                                   "低保", "零就业", "困难毕业生",
                                   "参培", "参训", "培训学生")):
            return "帮扶/重点群体/参培学生分项，非全校总体"
        # 性别分项：浙江药科职业大学 2023「男生的…98.05% 略高于女生的…98.00%」
        # 曾被当成总体落实率（98.0）抽出来，与真实总体 98.02 并存。
        if any(k in subject for k in ("男生", "女生", "男性", "女性")) or \
                re.search(r"(?:男生|女生|男性|女性)[^。；]{0,30}(?:落实率|去向率)", sent):
            return "性别分项，非全校总体"
        # ★ 2026-12-15：用人单位「总体满意度 100.00%」被抽成落实率
        #   （中原工学院 / 广州大学 2023）。标签必须真的是落实率。
        if not re.search(r"落实率|去向率", subject + flat[max(0, pos - 20):pos]):
            return "标签非毕业去向落实率（满意度/其它指标）"
        # ★ 专业层面值：中原工学院「落实率较低的专业是工商管理（78.46%）」。
        #   只看数值所在句的当前分句，避免上一句的「各专业」误伤校级总体。
        _near_sent = re.split(r"[。；;]", flat[max(0, pos - 100):pos])[-1]
        if MAJOR_LEVEL_RE.search(subject) or MAJOR_LEVEL_RE.search(_near_sent):
            return "专业/学院层面值"
        # 校级毕业去向落实率只收年终（12月31日）或明确的年度总体结论。
        m = NON_YEarend_DATE_RE.search(sent)
        if m and not (m.group(1) == "12" and m.group(2) == "31"):
            return f"非年终口径（截至{m.group(1)}月{m.group(2)}日）"
        # 只写「截至/截止 2024 年 12 月」而无「年终/12月31日/年底」佐证，
        # 也不能当校级年终落实率（河南师大 2023/2024 实测：正文在
        # 「初次毕业去向落实率」章节，12月上报值是补充，不是年终结论）。
        if re.search(r"(?:截至|截止)20\d{2}年\d{1,2}月(?!\d)", sent) and not \
                re.search(r"年终|年底|12月31日", sent):
            return "截止到月（无年终佐证）"
        # ★ 只看标签/紧贴数值的口径词：同一句里「常态化就业调研」是工作举措，
        #   「初次…83.55%，年终…95.33%」里两个口径并列，
        #   不能因为同句别处有这些词就拒掉真正的年终总体值（辽宁金融 2023 实测）。
        _pre_caliber = flat[max(0, pos - 24):pos]
        if any(k in subject for k in ("离校", "初次", "调研")) or \
                re.search(r"(?:初次|离校|调研)[^。；，,]{0,14}$", _pre_caliber):
            return "非年终口径（离校/初次/调研）"
        # ★ 同一数值若在报告别处被明确系到「统计截止时间 8月31日」这类
        #   初次口径，即使另一句没写日期也不能收（湖南农大 87.07 踩坑）。
        v = str(cand["value"])
        for mm in re.finditer(re.escape(v), flat):
            ctx = flat[max(0, mm.start() - 160):mm.start()]
            dates = list(DATE_CTX_RE.finditer(ctx))
            if dates and not (dates[-1].group(1) == "12" and dates[-1].group(2) == "31"):
                return (f"报告统计截止非年终（{dates[-1].group(1)}月{dates[-1].group(2)}日）")
        # ★ 不能只凭「20XX届毕业生」放行：滁州「毕业生签约毕业去向落实率
        #   85.08%」是签约口径，不是全校总体落实率。必须有「总体/年终/全校」
        #   这类显式校级标记之一。
        if not re.search(r"年终|年底|12月31日|总体|全校|学校|本校|我校",
                         subject + sent[:30]):
            return "无校级/年终显式标记"
        # 「取得了毕业生去向落实率91.48%」这类叙述句常是另一次统计，
        # 若同报告已有明确的「年终总体落实率 X%」，不再收叙述值。
        if re.search(r"取得了|达到|保持在|为[\d.]+%的良好", sent):
            return "叙述性总结值（非明确口径）"
        return None

    if code in ("further_study_rate", "overseas_study_rate"):
        tail = flat[pos:pos + 180]
        # 珠海科技学院 2023「出国（境）留学深造专业一致性 87.57%」被抽成
        # 出国率——这是专业对口一致性指标，不是升学率。
        if "一致性" in subject or "一致性" in sent:
            return "升学专业一致性，不是升学率"
        # 「升学（含出国出境）」「总体升学比例」是境内+境外合计，
        # 不能写成单项出国率（淮北师大 17.19 踩坑）。
        # ★ 2026-12-15 滁州学院 2024 反向踩坑：`升学率12.39%，其中国内升学588人，
        #   出国、出境20人` —— 这个升学率其实是「国内+出国」合计，
        #   `further_study_rate` 字典定义只收境内升学，必须拒收。
        #   说明句可能落在下一句（句号之后），所以连 tail 一起看。
        # ★ 广西大学 2024「总体升学 20.28%，其中境内升学 19.22%；境外留学 1.06%」
        #   是同一坑的另一版措辞（境内/境外而非国内/出国）。
        if code == "further_study_rate" and not re.search(r"境内|国内", subject):
            if re.search(
                    r"(?:含出国出境|含境外|含出国|其中国内升学[^。]{0,80}(?:出国|境外)"
                    r"|其中境内升学[^。]{0,80}(?:出国|境外|留学)"
                    r"|总体升学[^。]{0,80}(?:境外|出国|留学))",
                    sent + tail):
                return "升学合计口径（含出国出境），非境内升学率"
        if code == "overseas_study_rate" and (
                "含出国出境" in sent or "含境外" in sent or
                ("升学比例" in sent and "出国" not in sent)):
            return "升学合计口径，非单项出国率"
        if any(k in subject for k in BAD_STUDY_SUBJECT):
            return f"分项升学/出国率「{subject[-10:]}」"
        # ★ 2026-12-15：「初次去向落实率」里的分项升学率不是年终口径
        #   （黄淮学院 2023 17.56 / 2024 20.50）。
        if "初次" in sent or "离校" in sent or "调研" in sent:
            return "非年终口径（初次/离校/调研）"
        # ★ 2026-12-15：「深造率」常含第二学士学位 + 出国出境留学
        #   （首都经济贸易大学 2023 26.65），不是境内升学率。
        if "深造率" in subject and re.search(r"第二学士学位|出国|出境|留学|境外", tail):
            return "「深造率」含第二学士学位/出国出境，非境内升学率"
        # ★ 2026-12-15：滁州 2023 全报告统计截止 12月20日，升学率 11.56 非年终。
        if code == "further_study_rate":
            v = str(cand["value"])
            for mm in re.finditer(re.escape(v), flat):
                ctx = flat[max(0, mm.start() - 160):mm.start()]
                dates = list(DATE_CTX_RE.finditer(ctx))
                if dates and not (dates[-1].group(1) == "12" and dates[-1].group(2) == "31"):
                    return (f"报告统计截止非年终（{dates[-1].group(1)}月{dates[-1].group(2)}日）")
        # ★ 专业层面升学率（「各专业升学率…」）同样不收。
        _near_sent = re.split(r"[。；;]", flat[max(0, pos - 100):pos])[-1]
        if MAJOR_LEVEL_RE.search(subject) or MAJOR_LEVEL_RE.search(_near_sent):
            return "专业/学院层面值"
        if not re.search(r"20\d{2}届|总体|学校|全校|本校|我校", sent[:45]):
            return "无届次/校级主体"
        return None

    if code == "avg_monthly_salary":
        pre = flat[max(0, pos - 36):pos]
        # 「比其求职时期待的月收入（6712.62 元）低」——期待值不是实际月收入。
        # 只按数值前文判，不能按整句判（同一句里 5303.58 才是实际值）。
        if re.search(r"(?:期待|期望|意向)[^。；，]{0,12}$", pre):
            return "期望/期待薪酬，不是实际月收入"
        ctx = subject + sent
        # 分单位/分专业/分行业/性别等分组薪酬：徐州工程学院 2023 同一报告抽出
        # 学校总体 5303.58 + 期待 6712.62 + 专业最高 6357.14 + 专业最低 3813.51
        # + 外资企业 5799.40；浙江药科 2023 抽出三资 5910.34 / 民营 4929.24；
        # 安徽警官 2023 抽出「非公安与司法大类专业」4960.98。都不是全校总体。
        if re.search(
                r"三资|民营|个体|外资|港澳台|国家机关|事业单位|国有企业|"
                r"不同单位|主要就业单位|各专业|专业|学院|行业|地区|性别|"
                r"学历|层次|最高|最低|较高|较低|样本|岗位|职业", ctx):
            return "分项/分组薪酬，非全校总体"
        if not re.search(r"20\d{2}届|月均收入|平均月收入|平均薪酬", subject + sent[:30]):
            return "无届次/校级主体"
        # ★ PDF 图表残片没有句号，sent 会从上一张图表一路拖到叙述句
        #   （安徽卫生健康 2023：sent[:50] 全是「3.08%1.62%…」图表数字，
        #   「学校近三届…」被挤出窗口），所以再看数值前 80 字。
        if not re.search(r"学校|全校|本校|我校|总体|毕业生月均|毕业生月收入|"
                         r"毕业生平均月", subject + sent[:50]
                         + flat[max(0, pos - 80):pos]):
            return "无校级总体标记"
        return None

    return "未纳入严格闸门的指标"


def apply_strict_gate(cands: list[dict], flat: str) -> tuple[list[dict], list[dict]]:
    kept, dropped = [], []
    seen: set[tuple] = set()
    for c in cands:
        pos = _locate(c, flat)
        why = strict_gate(c, flat, pos) if pos >= 0 else "无法定位"
        if why:
            dropped.append({**c, "gate": why})
            continue
        # ★ 2026-12-15：同一份报告里同指标同值重复出现（惠州 93.57 两处、
        #   郑州财经 19.92 两处）只保留一条，另一条记为重复观测而不是静默丢弃。
        key = (c.get("school"), c.get("grad_year"), c.get("metric_code"),
               c.get("value"), c.get("level_scope"))
        if key in seen:
            dropped.append({**c, "gate": "同报告重复观测（同指标同值）"})
            continue
        seen.add(key)
        kept.append(c)
    return kept, dropped


A_RE = re.compile(r'<a\b[^>]*href\s*=\s*["\']([^"\']+)["\']', re.I)
# 站群/博达类 CMS 用 JS 内嵌 PDF（showVsbpdfIframe("/__local/xx.pdf")、pdfjs file=）
PDF_JS_RE = re.compile(
    r'(?:showVsbpdfIframe|showVsbpdf|file\s*=|src\s*=)\s*[\(\s]*["\']([^"\']+\.pdf[^"\']*)["\']',
    re.I)


def find_attachment(raw: bytes, base: str) -> str | None:
    """正文页里的附件（PDF/下载链接）。校级报告常挂在「附件」里，正文只有标题。"""
    import urllib.parse as up
    head = raw[:3000].decode("ascii", "ignore").lower()
    m = re.search(r'charset\s*=\s*["\']?([\w-]+)', head)
    enc = m.group(1) if m else "utf-8"
    for e in (enc, "utf-8", "gb18030"):
        try:
            h = raw.decode(e)
            break
        except (UnicodeDecodeError, LookupError):
            continue
    else:
        h = raw.decode("utf-8", "ignore")
    cands = []
    for m2 in A_RE.finditer(h):
        href = m2.group(1)
        low = href.lower()
        if ".pdf" in low or "download" in low or "attach" in low or "fujian" in low:
            url = up.urljoin(base, href)
            score = 2 if ".pdf" in low else 1
            if "就业质量" in urllib.parse.unquote(url) or "质量报告" in urllib.parse.unquote(url):
                score += 2
            cands.append((score, url))
    # JS 内嵌 PDF（博达站群 showVsbpdfIframe / pdf.js file=）
    for m3 in PDF_JS_RE.finditer(h):
        url = up.urljoin(base, m3.group(1))
        cands.append((3, url))
    # 编辑器内嵌 PDF 组件：淮北师大用 <img data-powerurl="…报告.pdf"
    # 而不是 <a href>，原 find_attachment 看不到，误判成「正文过短」。
    for m4 in re.finditer(
            r'data-(?:power)?url\s*=\s*["\']([^"\']+\.pdf[^"\']*)["\']', h, re.I):
        cands.append((3, up.urljoin(base, m4.group(1))))
    cands.sort(reverse=True)
    return cands[0][1] if cands else None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--school", default="")
    ap.add_argument("--retry", action="store_true",
                    help="重采 career_nav_discover 来源的 no_pdf_link/pdf_error（换直链后）")
    ap.add_argument("--skip-ocr", action="store_true",
                    help="文本层不足时标 image_pdf 留给 employment_pdf_ocr.py，"
                         "批量回源不因单份扫描件阻塞整批")
    ap.add_argument("--delay", type=float, default=0.0,
                    help="每条之间停顿秒数，批量回源避免触发网关限流")
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    from employment_report_import import extract_candidates, write_outputs

    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    cands = json.loads(CANDIDATES.read_text(encoding="utf-8")) if CANDIDATES.exists() else []
    only = {s.strip() for s in args.school.split(",") if s.strip()}
    if args.retry:
        todo = [s for s in statuses
                if s.get("status") in ("no_pdf_link", "pdf_error")
                and s.get("source_type") == "career_nav_discover"
                and (not only or s["school"] in only)]
    else:
        todo = [s for s in statuses if s.get("status") == "discovered"
                and (not only or s["school"] in only)]
    if args.limit:
        todo = todo[:args.limit]
    print(f"待抽取{'重试' if args.retry else 'discovered'}: {len(todo)} 条")
    OUTDIR.mkdir(parents=True, exist_ok=True)
    # 已有文本直接复用（省一次下载；伊犁 5.6MB 的 PDF 不必重抽）
    reuse = [r for r in todo if r.get("txt_path") and Path(r["txt_path"]).exists()]

    added = 0
    gate_log: list[dict] = []
    for i, rec in enumerate(todo, 1):
        if args.delay:
            time.sleep(args.delay)
        url = rec.get("pdf_url") or rec.get("official_url")
        if not url:
            rec.update(status="no_pdf_link", error="discovered 条目无 URL")
            continue
        is_pdf = url.lower().split("?")[0].endswith(".pdf")
        # 同一来源重抽时先清掉旧候选，避免口径收紧后旧错值仍留在候选文件里
        src_url = rec.get("pdf_url") or url
        if src_url:
            cands[:] = [c for c in cands if c.get("source_url") != src_url]
        tag = safe_name(f"{rec['school']}_{rec.get('grad_year')}")
        cached = rec.get("txt_path") if rec.get("txt_path") and Path(rec["txt_path"]).exists() else None
        if cached:
            text = Path(cached).read_text(encoding="utf-8")
            rec["text_chars"] = len(re.sub(r"\s+", "", text))
            n = rec["text_chars"]
            before = len(cands)
            extract_candidates(text, rec, rec.get("grad_year"),
                               rec.get("pdf_url") or url, rec.get("title") or "", cands)
            new_raw = cands[before:]
            flat = re.sub(r"\s+", "", text)
            kept1, dropped1 = apply_gate(new_raw, flat)
            kept, dropped2 = apply_strict_gate(kept1, flat)
            dropped = dropped1 + dropped2
            del cands[before:]
            cands.extend(kept)
            rec.update(status="ok", txt_path=cached, text_chars=n,
                       gate_kept=len(kept), gate_dropped=len(dropped))
            rec["gate_detail"] = [
                {"metric": d["metric_code"], "value": d["value"],
                 "why": d["gate"], "snippet": (d.get("snippet") or "")[:70]}
                for d in dropped[:40]]
            gate_log.extend({"school": rec["school"], **d} for d in dropped)
            added += len(kept)
            print(f"  [{i}] {rec['school'][:14]:16s} {n:6d}字(缓存) "
                  f"候选 {len(new_raw)}→过闸 {len(kept)}"
                  + (f"（拒 {len(dropped)}）" if dropped else ""))
            continue
        try:
            raw = fetch_bytes(url)
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"[:140]
            reason = ("waf_403" if "403" in msg else
                      "captcha_gate" if "captcha" in msg.lower() else
                      "dead_link_404" if "404" in msg else
                      "network_error")
            rec.update(status="pdf_error" if is_pdf else "no_pdf_link",
                       error=msg, terminal_reason=reason)
            print(f"  [{i}] {rec['school'][:14]} 下载失败 {type(e).__name__} ({reason})")
            continue
        if is_pdf or raw[:4] == b"%PDF":
            p = OUTDIR / f"{tag}.pdf"
            p.write_bytes(raw)
            try:
                text, pages = pdf_text(p)
            except Exception as e:  # noqa: BLE001
                rec.update(status="pdf_error", error=f"fitz: {e}"[:140])
                continue
            rec["pdf_path"], rec["pages"] = str(p), pages
            if len(re.sub(r"\s+", "", text)) < MIN_TEXT:
                if args.skip_ocr:
                    rec.update(status="image_pdf", text_chars=len(re.sub(r"\s+", "", text)))
                    print(f"  [{i}] {rec['school'][:14]} 扫描件 → image_pdf（待 OCR）")
                    continue
                try:
                    text = ocr_pdf(p)
                    rec["ocr"] = True
                except Exception as e:  # noqa: BLE001
                    rec.update(status="pdf_error", error=f"ocr: {e}"[:140])
                    continue
        else:
            text = html_text(raw)
            rec["attachment_kind"] = "page"
            # 正文页只是「附件下载页」→ 取附件再抽一次
            att = find_attachment(raw, url)
            if att and len(re.sub(r"\s+", "", text)) < 1500:
                try:
                    raw2 = fetch_bytes(att)
                except Exception as e:  # noqa: BLE001
                    # ★ 页面只是附件壳：附件取不到时必须记 pdf_error，
                    #   不能拿几百字的正文壳标 ok（那样候选恒为 0，
                    #   看起来「报告已采完」，实际原件根本没读到）。
                    rec.update(status="pdf_error",
                               error=f"attachment fetch: {type(e).__name__}: {e}"[:140],
                               attachment_url=att)
                    print(f"  [{i}] {rec['school'][:14]} 附件取回失败")
                    continue
                if raw2[:4] == b"%PDF":
                    p = OUTDIR / f"{tag}.pdf"
                    p.write_bytes(raw2)
                    try:
                        t2, pages = pdf_text(p)
                        rec["pdf_path"], rec["pages"] = str(p), pages
                        if len(re.sub(r"\s+", "", t2)) < MIN_TEXT:
                            if args.skip_ocr:
                                rec.update(status="image_pdf",
                                           attachment_url=att,
                                           text_chars=len(re.sub(r"\s+", "", t2)))
                                print(f"  [{i}] {rec['school'][:14]} 扫描件 → image_pdf（待 OCR）")
                                continue
                            t2 = ocr_pdf(p)
                            rec["ocr"] = True
                        if len(re.sub(r"\s+", "", t2)) < MIN_TEXT:
                            rec.update(status="pdf_error",
                                       error="attachment pdf 文本/OCR 仍过短",
                                       attachment_url=att)
                            print(f"  [{i}] {rec['school'][:14]} 附件 PDF 无可读文本")
                            continue
                        text = t2
                        rec["attachment_url"] = att
                    except Exception as e:  # noqa: BLE001
                        # ★ 缺 OCR/解析库或坏 PDF：旧实现静默 pass，回落到
                        #   884 字正文壳并标 ok；北京石油化工学院 2023 实测。
                        rec.update(status="pdf_error",
                                   error=f"attachment pdf: {type(e).__name__}: {e}"[:140],
                                   attachment_url=att)
                        print(f"  [{i}] {rec['school'][:14]} 附件 PDF 解析失败")
                        continue
                elif raw2:
                    t2 = html_text(raw2)
                    if len(re.sub(r"\s+", "", t2)) > len(re.sub(r"\s+", "", text)):
                        text = t2
                        rec["attachment_url"] = att
        n = len(re.sub(r"\s+", "", text))
        # 校级报告的正文页通常只有「标题 + 附件链接」几百字。
        # 能过闸的指标极少落在这种页面上，但「附件没取到」与「正文本来就短」
        # 要分开记：前者是待办（换 PDF 直链/换导出方式），后者才是收口。
        if n < MIN_TEXT:
            # 区分「换直链还能救」与「站点本身不给数据」——后者不再反复重试。
            reason = ("captcha_gate" if "验证码" in text or "captcha" in text.lower() else
                      "not_public" if "暂不公开" in text or "不公开" in text else
                      "dead_link_404" if "404错误" in text else
                      "short_body")
            rec.update(status="no_pdf_link", text_chars=n,
                       error="正文过短（<200 字）", terminal_reason=reason)
            print(f"  [{i}] {rec['school'][:14]} 正文过短 → {reason}")
            continue
        tp = OUTDIR / f"{tag}.txt"
        tp.write_text(text, encoding="utf-8")
        rec.update(txt_path=str(tp), text_chars=n, status="ok")
        before = len(cands)
        extract_candidates(text, rec, rec.get("grad_year"),
                           rec.get("pdf_url") or url, rec.get("title") or "", cands)
        new_raw = cands[before:]
        flat = re.sub(r"\s+", "", text)
        kept1, dropped1 = apply_gate(new_raw, flat)
        kept, dropped2 = apply_strict_gate(kept1, flat)
        dropped = dropped1 + dropped2
        del cands[before:]
        cands.extend(kept)
        rec["gate_dropped"] = len(dropped)
        rec["gate_kept"] = len(kept)
        rec["gate_detail"] = [
            {"metric": d["metric_code"], "value": d["value"],
             "why": d["gate"], "snippet": (d.get("snippet") or "")[:70]}
            for d in dropped[:40]]
        gate_log.extend({"school": rec["school"], **d} for d in dropped)
        added += len(kept)
        print(f"  [{i}] {rec['school'][:14]:16s} {n:6d}字 "
              f"候选 {len(new_raw)}→过闸 {len(kept)}"
              + (f"（拒 {len(dropped)}）" if dropped else ""))

    print(f"合计新增候选 {added} 条（过闸后）")
    print(f"本次口径闸门拒收 {len(gate_log)} 条")
    if args.dry_run:
        # ★ dry-run 绝不能写拒收日志：否则一次试跑就把历史审计证据覆盖掉。
        print("dry-run：未写文件。")
        return 0
    if gate_log:
        gl = OUTDIR.parent / "employment_discovered_gate_log.json"
        merged = json.loads(gl.read_text(encoding="utf-8")) if gl.exists() else []
        seen = {(x.get("school"), x.get("metric_code"), x.get("value"), x.get("gate"))
                for x in merged}
        for d in gate_log:
            key = (d.get("school"), d.get("metric_code"), d.get("value"), d.get("gate"))
            if key not in seen:
                seen.add(key)
                merged.append(d)
        gl.write_text(json.dumps(merged, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"累计口径闸门拒收 {len(merged)} 条，明细 {gl.name}")
    write_outputs(statuses, cands)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
