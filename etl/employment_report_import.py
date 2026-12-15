"""G-19 就业质量报告下载 + 保守指标候选抽取（只读源站，不写业务库）。

输入：data/employment/employment_report_index.json（employment_index.py 产出）
输出：
  data/employment/reports/*.pdf / *.txt
  data/employment/employment_report_status.json
  data/employment/employment_report_candidates.json

设计原则：
1. 只认文章页里明确指向 .pdf 的附件；不猜链接。
2. 用 pdfplumber 抽文本；抽不到文本标 image_pdf，留给后续 OCR，不猜数字。
3. 候选指标必须带原文片段，人工/半自动复核后才进 employment_seed.json。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import ssl
import time
import urllib.request
from html import unescape
from pathlib import Path
from urllib.parse import quote, urljoin

# pdfplumber 只在真正解析 PDF 时才需要；`--from-files` / `--reextract-only`
# 走的是已落盘 TXT，不该因为缺这个包就跑不起来（本机默认解释器就没装）。
try:
    import pdfplumber
except ImportError:  # pragma: no cover - 离线路径专用
    pdfplumber = None

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "data" / "employment" / "employment_report_index.json"
OUTDIR = ROOT / "data" / "employment" / "reports"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
CANDIDATES = ROOT / "data" / "employment" / "employment_report_candidates.json"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
# 温州肯恩大学 2024 报告实测 41.6 MB，30 MB 上限会把它整篇拒掉。
MAX_PDF = 60 * 1024 * 1024
SSL_CTX = ssl._create_unverified_context()

HREF_RE = re.compile(r"""href\s*=\s*(?:['"]([^'"]+)['"]|([^'">\s]+))""", re.I)
# ★ 2026-12-15：校方 CMS 常把 PDF 挂在播放器的 `pdfsrc` 属性里，正文根本没有
#   href（滁州学院 2024 届实测：只有 `<div pdfsrc="/_upload/...pdf">`）。
#   只认 href 会把这类官方原件误判成「无附件/正文过短」。与 G-06 采集器同款判据。
EMBEDDED_PDF_RE = re.compile(
    r"""\b(?:pdfsrc|data-pdf)\s*=\s*['"]([^'"]+\.pdf(?:\?[^'"]*)?)['"]""", re.I)
GRAD_RE = re.compile(r"(20\d{2})\s*[届年]")

PATTERNS = [
    # ★ 2026-12-09（G-19）：`毕业去向落实率` 与 `就业率` **必须分成两个指标码**。
    #
    #   旧实现把两者合成一条正则、统一记成 `employment_rate`：
    #     (毕业去向落实率|去向落实率|初次就业率|总体就业率|就业率) → employment_rate
    #
    #   但这是**两个不同的官方口径**：
    #     · 毕业去向落实率 = 就业 + 升学 + 出国 + 灵活就业 + 自主创业 …（宽口径）
    #     · 就业率         = 签约就业（窄口径），不含升学出国
    #   混成一个码之后，`v_school_employment.employment_rate` 里同时装着
    #   宽窄两种口径的数，院校之间**不可比**，而且宽口径普遍更高 ——
    #   等于系统性地把窄口径院校的竞争力低估。
    #
    #   实测：校级 `employment_rate` 115 行里有 **91 行**的原文标签是
    #   「毕业去向落实率」，只有 12 行是「就业率」。
    #
    #   专业级抽取器（`major_employment_extract.py`）早就是分开的
    #   （`落实率`/`毕业去向` → graduation_rate，`就业率` → employment_rate），
    #   两边口径不一致本身就是缺陷。现在对齐。
    #
    #   ★ 正则顺序要紧：宽口径必须先匹配 —— 「毕业去向落实率」里含「落实率」
    #     也含「就业率」以外的字，但若窄口径写在前面，「初次就业率」会被
    #     宽口径抢走。两个正则的标签集合**互斥**，所以顺序不影响结果，
    #     但保持「宽在前」更符合阅读直觉。
    ("graduation_rate", re.compile(
        r"(初次去向落实率|毕业去向落实率|毕业去向落实比例|去向落实率|毕业去向率"
        r"|初次毕业去向落实率)"
        r"[^\d%]{0,24}(\d{1,3}(?:\.\d+)?)\s*%"), "high"),
    ("employment_rate", re.compile(
        r"(初次就业率|总体就业率|就业率)"
        r"[^\d%]{0,24}(\d{1,3}(?:\.\d+)?)\s*%"), "high"),
    # ★ further_study_rate 字典定义是「境内升学，不含出国出境」，
    #   「继续深造比例」是**境内+出国**的合计，口径不符，必须剔除
    #   （湖州学院 2025 曾把合计 11.28 与境内 10.11 同时当升学率）。
    ("further_study_rate", re.compile(r"(升学率|深造率|境内升学率|国内升学率)[^\d%]{0,24}(\d{1,3}(?:\.\d+)?)\s*%"), "high"),
    ("overseas_study_rate", re.compile(r"(出国[（(]境[）)]|出国出境|境外升学|出国留学|海外升学)[^。；，\d%]{0,12}(\d{1,3}(?:\.\d+)?)\s*%"), "medium"),
    ("region_zhejiang_share", re.compile(r"(省内就业|留浙就业|在浙就业|浙江省就业)[^\d%]{0,24}(\d{1,3}(?:\.\d+)?)\s*%"), "medium"),
    ("avg_monthly_salary", re.compile(r"(平均月收入|月均收入|平均月起薪|平均薪酬|月收入)[^\d]{0,24}(\d{3,6}(?:\.\d+)?)\s*元"), "high"),
]

SCOPE_PATTERNS = [
    # ★ 博士生必须单独成词（2026-12-10 修）：旧词表没有「博士」，
    #   「博士生就业率100.00%」被判成全体——把博士一个人的口径
    #   写成全校口径，是比漏采更有害的错。
    #   「研究生」排除前面带「博士/硕士」的写法，避免长词被短词截胡。
    ("博士生", re.compile(r"博士毕业生|博士研究生|博士生|博士")),
    ("本科生", re.compile(r"本科毕业生|普本毕业生|本科生|普本|本科")),
    ("硕士生", re.compile(r"硕士毕业生|硕士研究生|硕士生|硕士")),
    ("研究生", re.compile(r"(?<![博士硕士])研究生")),
    ("专科生", re.compile(r"高职高专生|专科毕业生|高职毕业生|专科生|专科")),
]


def fetch_bytes(url: str, attempts: int = 3) -> bytes:
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=40, context=SSL_CTX) as r:
                return r.read(MAX_PDF + 1)
        except Exception:
            if i == attempts - 1:
                raise
            time.sleep(1.0 * (i + 1))


def decode_html(raw: bytes) -> str:
    """校方站点编码不统一：按 CJK 命中数挑最像中文的解码结果。"""
    best, best_cjk = raw.decode("utf-8", "ignore"), 0
    for enc in ("utf-8", "gbk", "gb18030"):
        t = raw.decode(enc, "ignore")
        cjk = sum(1 for ch in t if "\u4e00" <= ch <= "\u9fff")
        if cjk > best_cjk:
            best, best_cjk = t, cjk
    return best


def pdf_links(html: str, base: str) -> list[str]:
    """从一页 HTML 里找 PDF 链接（兼容带引号与裸 href 两种写法）。"""
    out: list[str] = []
    for m in HREF_RE.finditer(html):
        href = m.group(1) or m.group(2) or ""
        if not href:
            continue
        # 校方页面里的 PDF 路径常带 HTML 实体（&#24180; = 年），
        # 不解转义会把 URL 写坏 → 404（宁波诺丁汉大学实测）。
        href = unescape(href)
        url = urljoin(base, href)
        if url.lower().split("?")[0].endswith(".pdf"):
            out.append(quote(url, safe=":/?&=#%()+,;@~._-"))
    for m in EMBEDDED_PDF_RE.finditer(html):
        url = urljoin(base, unescape(m.group(1)))
        out.append(quote(url, safe=":/?&=#%()+,;@~._-"))
    return list(dict.fromkeys(out))


def safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", s).strip("_")[:60]


def grad_year(title: str, date: str | None) -> int | None:
    m = GRAD_RE.search(title)
    if m:
        return int(m.group(1))
    if date:
        return int(date[:4]) - 1
    return None


def level_scope(flat: str, pos: int) -> str:
    """按匹配位置之前的最后一个学历词判定，避免同段多学历串扰。

    ★ 「总体」不能无条件压过学历词（2026-12-10 修）：
      宁波诺丁汉 2024 写的是
        `境内高考统招本科毕业生去向分析 总体去向落实率：95.24%`
      ——这个「总体」是**本科毕业生这个群体内部的总体**，不是全校总体。
      旧实现只要前 15 字出现「总体」就返回全体，把本科口径写成全校口径。
      正确判据：「总体」前面若已有学历词，那是某个层次的总体；
      只有附近没有学历词时，「总体」才真的指全体。
    """
    seg = flat[max(0, pos - 70):pos]
    # ★「全校平均就业率为92.91%」里的「全校平均」是显式全口径标记，
    #   优先级高于前面的学历词——否则会回溯到「普通本科毕业生」，
    #   把全校值判成本科值（浙工大 2023）。
    #   ★ 只认「全校/整体 + 平均/总体」，不能泛化到「我校」：
    #     同句的「我校…男生就业率为93.41%」「我校…本科毕业生就业率为90.31%」
    #     会被一并拉成全体，反而制造新错标。
    if re.search(r"(?:全校|整体)\s*(?:平均|总体|整体)", seg[-16:]):
        return "全体"
    # ★「本专科毕业生」里的「专科毕业生」会被 SCOPE_PATTERNS 命中，
    #   浙江传媒 2023「本专科毕业生总人数3385人…落实率95.51%」
    #   于是被错标成专科生（真值只有 7 个专科生、100%）。
    #   本专科 = 本科+专科合计，不是专科，按全体处理。
    m_all = list(re.finditer(r"本专科(?:毕业生)?", seg))
    if m_all and not any(pat.search(seg[m_all[-1].end():])
                         for _n, pat in SCOPE_PATTERNS):
        return "全体"
    # ★ 先按人数枚举所有学历、再用泛化的「毕业生…落实率」总结时也是全体。
    #   浙江传媒 2023「研究生200人，本科生3378人，专科生7人。毕业生
    #   毕业去向落实率为95.65%」——最近的词是「专科生7人」，但那只是
    #   枚举的一项，不是这个百分比的分母。
    if (re.search(r"(?:研究生|硕士生|本科生|专科生)\d+人[，,、].{0,40}"
                  r"(?:研究生|硕士生|本科生|专科生)\d+人", seg)
            and re.search(r"毕业生(?:的)?(?:毕业去向)?$", seg)):
        return "全体"
    # 「学校2024届毕业生毕业去向落实率为95.67%本科95.09%硕士…」
    # 是图鉴里先写全校总数、再列各学历层次；「学校/我校 + 届次 + 毕业生」
    # 比前面列举人数的「博士毕业生125人」更近、更直接地限定本指标。
    #
    # ★ 但这个标记只限定**紧跟其后的那一个值**（2026-12-10 修）：
    #   「学校2023届毕业生落实率为95.63%，本科毕业生落实率为95.24%，
    #    毕业研究生…96.40%」——95.24 前面也有「学校…毕业生」字样，
    #   若无条件早退，会把本科值也判成全体（浙工商、湖州师范都栽在这）。
    #   判据：标记之后若还有更近的**学历词**，说明当前值已被该学历词接管。
    m_whole = re.search(r"(?:学校|我校)\d{2,4}届毕业生", seg)
    if m_whole:
        tail_after = seg[m_whole.end():]
        # 标记到数值之间若出现学历词，就不算全体
        if not any(pat.search(tail_after) for _n, pat in SCOPE_PATTERNS):
            return "全体"
    best, best_end = "全体", -1
    for name, pat in SCOPE_PATTERNS:
        for m in pat.finditer(seg):
            # 同一位置的长写法优先（「博士毕业生」不该被「博士」截胡）
            if m.end() > best_end or (m.end() == best_end and len(name) >= len(best)):
                best, best_end = name, m.end()
    ov = flat.rfind("总体", max(0, pos - 15), pos)
    if ov >= 0:
        # 「本科4096人、硕士2248人、博士45人）总体落实率94.79%」是
        # 先把全校构成列完，再用「总体」总结——这是全校口径。
        # 与「本科毕业生去向分析总体落实率」不同：后者「总体」直接
        # 受「本科毕业生」限定，不能因为出现「总体」就判全体。
        if re.search(r"人[）)]$", flat[max(0, ov - 4):ov]):
            return "全体"
        # 「本科1837人。总体…」里的总体是**新句**，仍指全体；
        # 学历词必须和「总体」在同一句里，才算限制它的范围。
        pre_window = flat[max(0, ov - 30):ov]
        cuts = [pre_window.rfind(c) for c in "。；！？\n"]
        start = max(cuts) + 1
        pre = pre_window[start:]
        qualified = any(pat.search(pre) for _name, pat in SCOPE_PATTERNS)
        if not qualified:
            return "全体"
    return best


def bad_context(code: str, snippet: str, pre: str = "", post: str = "",
                gap: str = "") -> bool:
    """保守过滤：生源分组/同期对比/把升学率当出国率等非整体指标不入候选。"""
    # ★ 宽窄两个口径共用同一套上下文过滤：它们都是「落实/就业比例」，
    #   「省内生源就业率」「较去年提高」这类噪声对两者同样有害。
    if code in ("employment_rate", "graduation_rate", "region_zhejiang_share"):
        # ★「本专科毕业生」是本科+专科的合计，既不是「本科生」也不是
        #   含研究生的「全体」。词表里没有这一档，宁可不采，
        #   不能把它塞进「全体」再和真正的全校值争同一个唯一键。
        if "本专科" in (pre + gap):
            return True
        if "省内生源" in snippet or "省外生源" in snippet:
            return True
        # ★ 生源地/地区分组率不是全校指标（2026-12-10 补）：
        #   旧守卫只认「省内生源」「省外生源」，而浙江工业大学 2023 写的是
        #   「来自东部和中部地区的毕业生就业率…西部地区生源的毕业生就业率为87.58%」
        #   ——87.58% 被当成全校就业率进了候选池。
        #   凡是「生源/地区」+ 区域词同时出现在标签上下文里，一律按分组处理。
        if "生源" in pre and any(
                w in pre for w in ("东部", "西部", "中部", "省内", "省外",
                                   "地区", "农村", "城镇", "城市")):
            return True
    if code.endswith("_rate") or code.endswith("_share"):
        # 「均保持在98%以上」「近三届均在94.04%及以上」是区间/趋势描述，
        # 不是某一届的确定值；硬取 98/94.04 会把模糊下限写成事实。
        # ★ 「及以上」是「以上」的变体，旧写法只认「以上」漏了它
        #   （嘉兴南湖 2025「始终保持在6.47%及以上」被写成确值）。
        _tail = gap + post
        if ("以上" in _tail or "及以上" in _tail) and any(
                w in pre or w in gap for w in
                ("均保持", "均在", "均达", "始终保持", "持续增长", "稳中有升",
                 "保持在")):
            return True
        # 「稳定在94%左右」「大约」「约为」是约数，不是确值。
        # ★ 约数词可能在数值**前面**（在 gap 里）也可能在**后面**（在 post 里），
        #   两边都要看；只看 _tail[:8] 会被 gap 占满而漏掉 post 里的「左右」。
        if re.search(r"^(左右|多|余|上下)", post[:4]) or any(
                w in (pre + gap) for w in ("左右", "大约", "约为", "稳定在",
                                           "保持在", "维持在")):
            return True
        # 「普本升学率近10.00%」的「近」是约数（杭电信工 2024 曾写成确值）。
        if re.search(r"近\s*$", pre[-3:]):
            return True
        # 「近三届…持续增长」这类趋势句本身不带确值，整句判为噪声。
        if re.search(r"近[二三]届.{0,12}(持续增长|稳中有升|稳步提升)", snippet):
            return True
    if code in ("employment_rate", "graduation_rate"):
        if "较去年" in pre or "同期" in pre:
            return True
        if ("各学院" in snippet or "均在" in snippet or "相对较高" in snippet
                or "较高的学院" in snippet or "较高的专业" in snippet
                or "最高的专业" in snippet):
            return True
        # ★ 院系/专业明细表被压平（2026-12-10 补）：
        #   嘉兴南湖 2025「表1-4…各院系/专业毕业去向落实率…测控技术与仪器100.00%…」
        #   第一个 100.00 被当成全校落实率。判据：snippet 里出现表头式
        #   「各院系」「各专业」「分专业」「分学院」+ 紧邻多个百分数。
        if re.search(r"(各院系|各专业|分专业|分学院|按专业|按学院)", snippet) and \
                len(re.findall(r"\d+(?:\.\d+)?%", snippet)) >= 3:
            return True
        # ★ 极值表述「落实率最高，达95.91%」是**某个单位**的最高值，不是全校。
        #   宁波诺丁汉 2024 曾把商学院的 95.91 当成全校落实率。
        #   「最高」在标签与数值之间（gap 里），不在 pre 里，必须连 gap 一起查。
        if re.search(r"(最高|最低)", (pre + gap)[-14:]):
            return True
        # ★ 「硕博初次就业率」是研究生层次合计，不是全体
        #   （温州肯恩 2024 曾把 82.05 标成 level_scope=全体）。
        if re.search(r"硕博", pre[-20:]):
            return True
        # ★ 「XX学院/XX系的毕业生落实率为96.78%」是学院级，不是全校
        #   （越秀 2025「专科毕业生中，应用外语学院的毕业去向落实率为96.78%」）。
        #   ★ 不能拦「学校/我校/全校」——校名本身常以「学院」结尾。
        if re.search(r"(学院|系|学部|中心)的?[^，。；]{0,10}$", pre[-22:]) \
                and not re.search(r"(学校|我校|全校|学院)\s*\d{2,4}\s*届", pre[-26:]):
            return True
    if code == "further_study_rate":
        # 「特色班成电班升学率高达46.88%」是特色班口径，不是全校/全本科。
        # ★ 只看标签**前面**：后一句提到别的班不该毒化前一句的正当值。
        if ("特色班" in pre or "班升学率" in pre or "班深造率" in pre
                or re.search(r"班$", pre.strip())):
            return True
    if code == "region_zhejiang_share":
        # ★ 「浙江省内就业的1326人中有1066人在杭州市就业，占浙江省内就业
        #   人数的80.39%」——分母是**省内就业者**，不是全部就业者。
        #   浙江传媒学院 2023 的 80.39 曾被写成「全体留浙占比」，
        #   与同报告真正的 53.62（本科）混成两个口径。
        #   注意不能拦「占直接就业人数的53.62%」——那是正确分母。
        if "省内就业人数" in gap or "省内就业者" in gap or "省内就业的" in gap:
            return True
    if code == "avg_monthly_salary":
        if "以上" in snippet or "以下" in snippet or "占比" in snippet or "区间" in snippet:
            return True
    if code == "region_zhejiang_share":
        # ★ 省内就业的**子集**不是留浙占比（2026-12-10 补）：
        #   嘉兴南湖 2025「学校2025届省内就业的毕业生中，有61.86%的毕业生
        #   服务浙江"415X"产业集群」——分母是「省内就业者」，不是全部就业者。
        #   与「省内就业城市」「省内就业总数」同类，都是分项。
        if "产业集群" in gap or "产业集群" in post[:20] or \
                re.search(r"(制造业|服务业|行业|产业|重点领域)", gap):
            return True
    if code == "overseas_study_rate":
        if "拟出国" in snippet or "待就业" in snippet or "应征入伍" in snippet:
            return True
        if "升学" not in snippet and "留学" not in snippet:
            return True
        if "升学率" in pre:
            return True
        # ★★ 分母陷阱（2026-12-10 补）：出国率的分母必须是**毕业生总数**。
        #   凡是「占出国（境）留学人数」「占所有出国出境毕业生总数」
        #   「占本科出国出境毕业生数」「占…留学人数」——分母是**出国人数**，
        #   这类百分比是「留学去向结构」，不是出国率。
        #   实测受害：浙传 2024（47.57/17.48/34.95 是录取院校分档）、
        #             浙工大 2023（46.86/53.14 是性别比、40.43 是 QS 前 50 占比）。
        if re.search(r"占.{0,12}(留学人数|出国.{0,6}人数|出国出境毕业生|留学毕业生|出境人数)",
                     snippet):
            return True
        # 性别比不是出国率
        if re.search(r"(男生|女生).{0,10}(占|为)", pre[-25:]):
            return True
        # ★ 「本科毕业生有286人出国深造（7.08%）」里的 7.08 是**本科**分母，
        #   不是全校。pre 里出现学历词且未限定为全校时，按分项丢弃。
        #   浙江工商 2023 曾把本科出国率 7.08 写成全体。
        if re.search(r"(本科|专科|硕士|博士|研究生)(毕业生)?(有|中)", pre[-30:]) \
                and not re.search(r"(?:学校|我校)\d{2,4}届毕业生", pre[-40:]):
            return True
    # ★★ 比例型指标：值后面**紧跟另一个百分数**，说明这是被压平的表行，
    #   标签是**列名**而不是这一格的说明——此时取第一个数当「整体指标」
    #   必然错，因为那第一个数属于行里的**第一个单位**。
    #
    #   实测（2026-12-10，温州肯恩大学 2024 的 OCR 文本）：
    #     `就业率90.94%89.00%92.70%87.65%90.61%`
    #       这一行的列名是四个学院 + 合计，90.94 是「建筑与设计学院」，
    #       不是全校；抽取器却把它当成 level_scope=全体 的就业率。
    #     `就业率92.59%88.89%97.37%92.70%`
    #       92.59 是人文学院「英语」专业，被当成 level_scope=本科生。
    #     `整体就业率及升学率最高,分别为92.7%和78.1%`
    #       92.7 是**就业率**，抽取器把 92.7 配给了「升学率」——
    #       方向和口径同时错。
    #
    #   判据：`%` + ≤3 个非数字非百分号字符 + 数字 + `%`。
    #     中间留 3 字是为了接住「和」「与」「、」「,」这类并列连接词，
    #     但不足以跨过「,升学率为」这种**带自己标签**的正当并列
    #     （那是 5 个字，不该拦）。
    if code.endswith("_rate") or code.endswith("_share"):
        if _PCT_RUN_RE.match(post):
            return True

    # ★★ 分项列举守卫（2026-12-10 补，两版）：
    #   句子结构是「总体 95.63%，本科毕业生 95.24%，毕业研究生 96.40%」时，
    #   `level_scope()` 用「前 70 字内最后一个学历词」判定，抽 95.24 时
    #   回溯到的是**前一句**的学历词或「总体」——结果把本科值标成全体。
    #   实测受害：浙江工商 2023（95.24/96.40 标成全体）、
    #             杭电 2024（94.09 标成全体）、中国计量 2023（72.30/62.41 标成全体）。
    if code.endswith("_rate") or code.endswith("_share"):
        # ★ 先判「这是不是明确的全校值」——是就放行，不要被下面的并列守卫误杀。
        #   浙江工商 2023「学校2023届毕业生毕业去向落实率为95.63%，本科毕业生…95.24%，
        #   毕业研究生…96.40%」里，95.63 是**真正的全校值**，
        #   同句出现学历分项是正常写法，不能因此把整体值一起丢掉。
        # ★ 「学校…届毕业生」标记只限定紧跟其后的第一个值：
        #   若标记之后、数值之前还出现学历词，当前值是分项不是整体。
        _m_whole = re.search(r"(?:学校|我校|全校|学院)\s*\d{2,4}\s*届\s*毕业生", pre[-30:])
        _whole_tail_ok = True
        if _m_whole:
            _tail = pre[-30:][_m_whole.end():]
            _whole_tail_ok = not any(_p.search(_tail) for _n, _p in SCOPE_PATTERNS)
        _whole = bool(
            (_m_whole and _whole_tail_ok)
            or re.search(r"(?:学校|我校|全校)(?:的)?(?:总体|整体)", pre[-16:])
            or re.search(r"总体(?:毕业去向|就业|落实)", pre[-12:])
            # ★「全校平均就业率为92.91%」——浙工大 2023 的全校值就靠这个标记
            #   区分于同句的博士/硕士/本科分项。
            or re.search(r"(?:全校|学校|我校|整体)(?:平均|总体|整体)", pre[-14:])
        )
        if _whole:
            return False

        # 版本 1（近距）：本值后 14 字内出现「学历词 + 百分数」。
        _after = post[:14]
        for _name, _pat in SCOPE_PATTERNS:
            if _pat.search(_after) and re.search(r"\d+(?:\.\d+)?%", _after):
                return True
        # 版本 2（同句并列）：本值前后 30 字内，出现 ≥2 组「学历词…百分数」。
        #   覆盖「…95.63%，本科毕业生毕业去向落实率为95.24%，
        #         毕业研究生…96.40%」这种学历词离数值较远的写法。
        _win = pre[-30:] + "@@VAL@@" + post[:30]
        _pairs = sum(1 for _n, _p in SCOPE_PATTERNS if _p.search(_win))
        _pcts = len(re.findall(r"\d+(?:\.\d+)?%", _win))
        if _pairs >= 2 and _pcts >= 2:
            return True
    return False


# 值后面紧跟另一个百分数 → 表行被压平（见 bad_context 里的实测说明）
_PCT_RUN_RE = re.compile(r"%[^\d%]{0,3}\d+(?:\.\d+)?%")


# 「XX就业率」≠ 就业率：修饰词把口径整个换掉了，且方向可能相反。
#   灵活就业率  → 只是毕业去向里的一个分项
#   高质量就业率 → 自定义口径，各校定义不同，不可横比
#   待就业率    → **方向相反**（这是未落实比例）
#   未就业率 / 非就业率 → 同上
#   就业率评价指标占比 → 是考核权重，不是就业率
# 实测（2026-12-09，G-19）：校级 115 行里 6 行的真实来源是上面这些词，
# 值分别抽成 6.64 / 42.89 / 5.0 / 46.75 / 3.33 / 47.8，全部低于字典下限 50。
_EMP_LEAD_BLOCK = ("灵活", "高质量", "待", "未", "非", "充分", "整体")


def emp_label_ok(flat: str, start: int, end: int) -> bool:
    """`就业率` 命中的位置，前面不能挂修饰词、后面不能是「评价指标」。"""
    lead = flat[max(0, start - 3):start]
    if any(lead.endswith(w) for w in _EMP_LEAD_BLOCK):
        return False
    tail = flat[end:end + 4]
    if tail.startswith("评价") or tail.startswith("指标"):
        return False
    return True


def extract_candidates(text: str, rec: dict, year: int | None,
                       pdf_url: str, title: str, candidates: list[dict]) -> None:
    flat = re.sub(r"\s+", "", text)
    for code, pat, conf in PATTERNS:
        for m in pat.finditer(flat):
            raw_val = m.group(2)
            try:
                value = float(raw_val)
            except ValueError:
                continue
            if code.endswith("_rate") or code.endswith("_share"):
                if not (0 < value <= 100):
                    continue
            elif code == "avg_monthly_salary":
                if not (1000 <= value <= 200000):
                    continue
            s, e = max(0, m.start() - 60), min(len(flat), m.end() + 60)
            snippet = flat[s:e]
            pre = flat[max(0, m.start() - 30):m.start()]
            if code == "employment_rate" and not emp_label_ok(flat, m.start(1), m.end(1)):
                continue
            # ★ 「省内就业城市：湖州市28.82%」「留温占省内就业总数36.84%」
            #   都是**省内分项**，不是全省占比。湖州学院 2025 的 28.82
            #   曾和同报告真正的全省占比 82.55 并列；温州肯恩 2025 的
            #   36.84 又把温州占比写成全省占比。
            #   标签与数值之间出现「城市」/「省内就业总数」即判分项，宁可漏采。
            _gap = flat[m.start(1):m.start(2)]
            _after_label = flat[m.end(1):m.end(1) + 4] if code == "region_zhejiang_share" else ""
            if "城市" in _gap or "省内就业总数" in _gap \
                    or "总数" in _after_label:
                continue
            # ★ post 必须从**数值分组**的结束处开始算，不能用 m.end()：
            #   多数模式把结尾的 `%` 也吃进匹配里，m.end() 之后已经是下一个数，
            #   守卫就永远看不到「值后面紧跟另一个百分数」这个特征。
            if bad_context(code, snippet, pre,
                           flat[m.end(2):m.end(2) + 24], _gap):
                continue
            # ★ 届次错配（2026-12-10 补）：正文可能引用**往届**数据做对比。
            #   温医大 2023 报告里「学校2022届毕业生升学率为51.94%」被当成本届。
            #   判据：snippet 里明确写了「20XX届」，且与报告的 grad_year 不同 → 丢弃。
            _mentioned = {int(y) for y in re.findall(r"(20\d{2})届", snippet)}
            if _mentioned and year and year not in _mentioned:
                continue
            # ★ 薪酬的「引用窗口」更长：浙江传媒 2023 在讲完本届后引用
            #   「2022届和2020届…调查报告显示…月收入7254.97元」，
            #   那一句离数值 120 多字，±60 的 snippet 够不到。
            #   薪资出现别的届次而没有本届 → 是往届调查，不挂本届。
            if code == "avg_monthly_salary":
                wide = flat[max(0, m.start() - 180):m.end() + 60]
                wm = {int(y) for y in re.findall(r"(20\d{2})届", wide)}
                if wm and year and year not in wm:
                    continue
            candidates.append({
                "school": rec["school"], "grad_year": year,
                "metric_code": code, "value": value,
                "unit": "元/月" if code == "avg_monthly_salary" else "%",
                "level_scope": level_scope(flat, m.start()),
                "label": m.group(1),
                "snippet": snippet,
                "source_title": title, "source_url": pdf_url,
                "confidence": conf,
            })


def pdf_links_from_article(rec: dict) -> list[str]:
    html = fetch_bytes(rec["url"]).decode("gbk", "ignore")
    links = []
    for m in HREF_RE.finditer(html):
        href = m.group(1) or m.group(2) or ""
        if not href:
            continue
        url = urljoin(rec["url"], href)
        if url.lower().split("?")[0].endswith(".pdf"):
            links.append(quote(url, safe=":/?&=#%()+,;@~._-"))
    for m in EMBEDDED_PDF_RE.finditer(html):
        url = urljoin(rec["url"], unescape(m.group(1)))
        links.append(quote(url, safe=":/?&=#%()+,;@~._-"))
    return list(dict.fromkeys(links))


def rebuild_from_files(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """从已下载 TXT 反推 status 并重抽候选，不重新下载 PDF。"""
    name_map = {safe_name(r["school"]): r["school"] for r in rows}
    statuses: list[dict] = []
    candidates: list[dict] = []
    for txt in sorted(OUTDIR.glob("*.txt")):
        parts = txt.stem.rsplit("_", 2)
        if len(parts) != 3:
            continue
        school = name_map.get(parts[0])
        if not school:
            continue
        year = int(parts[1]) if parts[1].isdigit() else None
        digest = parts[2]
        matches = [r for r in rows
                   if r["school"] == school and grad_year(r["title"], r.get("date")) == year]
        pdf_url = None
        chosen = None
        # ★ 先按「学校+届次」从**已有 status 台账**里取 pdf_url（2026-12-10 修）。
        #   `--reextract-only` 原先只从 index 反查 md5，而后续几轮采集到的报告
        #   （G-19 官方页扩面那批）根本不在旧 index 里，导致 pdf_url=None，
        #   候选落库后 source_url 为空 → 巡检「Y 就业指标来源缺失」报 27 条。
        prev = [r for r in prev_statuses
                if r.get("school") == school and r.get("grad_year") == year
                and r.get("pdf_url")]
        if len(prev) == 1:
            pdf_url = prev[0]["pdf_url"]
            chosen = next((r for r in rows
                           if r.get("url") == prev[0].get("index_url")), None)
        for r in matches:
            try:
                links = pdf_links_from_article(r)
            except Exception:
                continue
            hit = next((u for u in links
                        if hashlib.md5(u.encode("utf-8")).hexdigest()[:8] == digest), None)
            if hit:
                pdf_url, chosen = hit, r
                break
        if chosen is None and matches and matches[0].get("url"):
            chosen = matches[0]
        if chosen is None and pdf_url is None:
            continue
        if pdf_url is None:
            try:
                links = pdf_links_from_article(chosen)
                pdf_url = links[0] if links else None
            except Exception:
                pdf_url = None
        text = txt.read_text(encoding="utf-8")
        st = {
            "school": school,
            "title": (chosen or {}).get("title") or f"{school}{year}届就业质量报告",
            "index_url": (chosen or {}).get("url"),
            "date": (chosen or {}).get("date"), "grad_year": year,
            "status": "ok", "pdf_url": pdf_url,
            "pdf_path": str(OUTDIR / f"{txt.stem}.pdf"),
            "txt_path": str(txt), "text_chars": len(text),
        }
        statuses.append(st)
        extract_candidates(text, chosen or {"title": st["title"], "url": st["index_url"]},
                           year, pdf_url, st["title"], candidates)
    return statuses, candidates


def write_outputs(statuses: list[dict], candidates: list[dict]) -> None:
    seen = set()
    deduped = []
    for c in candidates:
        key = (c["school"], c["grad_year"], c["metric_code"], c["value"],
               c["level_scope"], c["source_url"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(c)
    STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=1), encoding="utf-8")
    CANDIDATES.write_text(json.dumps(deduped, ensure_ascii=False, indent=1), encoding="utf-8")
    from collections import Counter

    print("status", Counter(s["status"] for s in statuses))
    print("candidates", len(deduped), Counter(c["metric_code"] for c in deduped))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--delay", type=float, default=0.15)
    ap.add_argument("--max", type=int, default=0, help="只处理前 N 条，便于试跑")
    ap.add_argument("--reextract-only", action="store_true", help="只读已下载 TXT 重抽候选，不联网")
    ap.add_argument("--missing-only", action="store_true",
                    help="只补索引里尚未成功落盘的条目；已 ok 的沿用缓存 TXT 不重解 PDF")
    ap.add_argument("--from-files", action="store_true", help="从已下载 TXT 反推 status 并重抽候选")
    args = ap.parse_args()

    rows = json.loads(INDEX.read_text(encoding="utf-8"))
    if args.max:
        rows = rows[: args.max]
    OUTDIR.mkdir(parents=True, exist_ok=True)

    if args.from_files:
        st, ca = rebuild_from_files(rows)
        write_outputs(st, ca)
        return 0

    old_status: dict[str, dict] = {}
    if (args.reextract_only or args.missing_only) and STATUS.exists():
        old_status = {s["index_url"]: s for s in json.loads(STATUS.read_text(encoding="utf-8"))}

    statuses: list[dict] = []
    candidates: list[dict] = []
    for idx, rec in enumerate(rows, 1):
        title = rec["title"]
        year = grad_year(title, rec.get("date"))
        base = {
            "school": rec["school"], "title": title, "index_url": rec["url"],
            "date": rec.get("date"), "grad_year": year,
        }
        text = None
        pdf_url = None
        cached_hit = False
        if args.reextract_only:
            st = old_status.get(rec["url"])
            # ★★ 非 ok 的记录也要原样写回（本轮修）。
            #   旧实现在这里直接 `continue`，于是 status 文件被**静默截断**：
            #   119 条索引只剩 68 条 ok，38 条 no_pdf_link + 10 条 pdf_error
            #   整个消失。下次跑 `--missing-only` 时就再也找不到这些欠账，
            #   台账上「还剩 38 条无 PDF 链接」变成一句没有数据支撑的话。
            #   只读重抽**只该重算候选**，不该改欠账清单。
            if not st or st.get("status") != "ok":
                if st:
                    statuses.append(st)
                continue
            tp = Path(st.get("txt_path") or "")
            if not str(tp).startswith(str(OUTDIR)) or not tp.is_file():
                statuses.append(st)
                continue
            text = tp.read_text(encoding="utf-8")
            # ★ G-19 官方页扩面那批报告只记 attachment_url（pdf/image/page），
            #   没有 pdf_url —— 旧写法直接取 pdf_url 得到 None，
            #   候选落库后 source_url 为空，巡检「Y 就业指标来源缺失」报 27 条。
            #   优先级：pdf_url → attachment_url → official_url。
            pdf_url = (st.get("pdf_url") or st.get("attachment_url")
                       or st.get("official_url"))
            statuses.append(st)
        elif args.missing_only:
            # ★ 已成功的条目沿用缓存 TXT：既避免重复下载，也避免换 PDF 解析库
            #   后正文变化把既有候选洗掉（历史 txt 是 pdfplumber 产出的）。
            st = old_status.get(rec["url"])
            tp = Path(st.get("txt_path") or "") if st else Path("")
            if st and st.get("status") == "ok" \
                    and str(tp).startswith(str(OUTDIR)) and tp.is_file():
                text = tp.read_text(encoding="utf-8")
                pdf_url = st.get("pdf_url")
                statuses.append(st)
                cached_hit = True
        if not cached_hit and not args.reextract_only:
            try:
                html = fetch_bytes(rec["url"]).decode("gbk", "ignore")
            except Exception as exc:
                statuses.append({**base, "status": "article_error", "error": str(exc)})
                continue
            links = pdf_links(html, rec["url"])
            if not links:
                # ★ 第二跳：华禹索引页常只挂校方新闻页，PDF 在校方站点里。
                #   实测 39 条 no_pdf_link 中 23 条属于这种（其余 16 条是
                #   「一图了解」纯图片，无 PDF 可下）。
                for m in HREF_RE.finditer(html):
                    href = m.group(1) or m.group(2) or ""
                    if not href:
                        continue
                    url = urljoin(rec["url"], href)
                    if not url.lower().startswith("http") or "huaue.com" in url:
                        continue
                    if url.lower().split("?")[0].endswith(
                            (".css", ".js", ".gif", ".jpg", ".png")):
                        continue
                    try:
                        inner = decode_html(fetch_bytes(url, attempts=1))
                        sub = pdf_links(inner, url)
                    except Exception:  # noqa: BLE001 - 校方站点经常 404/超时
                        sub = []
                    if sub:
                        links = sub
                        break
                    time.sleep(args.delay)
            if not links:
                statuses.append({**base, "status": "no_pdf_link"})
                time.sleep(args.delay)
                continue

            pdf_url = links[0]
            digest = hashlib.md5(pdf_url.encode("utf-8")).hexdigest()[:8]
            stem = f"{safe_name(rec['school'])}_{year or 'na'}_{digest}"
            pdf_path = OUTDIR / f"{stem}.pdf"
            txt_path = OUTDIR / f"{stem}.txt"
            try:
                raw = fetch_bytes(pdf_url)
                if len(raw) > MAX_PDF:
                    raise ValueError("PDF too large")
                pdf_path.write_bytes(raw)
            except Exception as exc:
                statuses.append({**base, "status": "pdf_error", "pdf_url": pdf_url, "error": str(exc)})
                time.sleep(args.delay)
                continue

            try:
                # 三级回退：本机 PDF 解析库不一定装了 pdfplumber，但 PyMuPDF
                # / pypdf 常随其它 ETL 一起安装（sources.py 就依赖 pypdf）。
                # 已落盘的旧 TXT 不走这里，所以换后端不会洗掉历史候选。
                errs = []
                if pdfplumber is not None:
                    try:
                        with pdfplumber.open(pdf_path) as pdf:
                            pages = len(pdf.pages)
                            text = "\n".join((p.extract_text() or "") for p in pdf.pages)
                    except Exception as exc:  # noqa: BLE001
                        errs.append(f"pdfplumber: {exc}")
                if not text:
                    try:
                        import fitz  # PyMuPDF
                        with fitz.open(pdf_path) as doc:
                            pages = len(doc)
                            text = "\n".join(p.get_text() or "" for p in doc)
                    except Exception as exc:  # noqa: BLE001
                        errs.append(f"fitz: {exc}")
                if not text:
                    try:
                        from pypdf import PdfReader
                        reader = PdfReader(str(pdf_path))
                        pages = len(reader.pages)
                        text = "\n".join((p.extract_text() or "") for p in reader.pages)
                    except Exception as exc:  # noqa: BLE001
                        errs.append(f"pypdf: {exc}")
                if not text:
                    raise RuntimeError("; ".join(errs) or "无可用 PDF 解析后端")
            except Exception as exc:
                statuses.append({**base, "status": "pdf_parse_error", "pdf_url": pdf_url, "error": str(exc)})
                time.sleep(args.delay)
                continue

            txt_path.write_text(text, encoding="utf-8")
            status = "ok" if len(text.strip()) >= 200 else "image_pdf"
            statuses.append({
                **base, "status": status, "pdf_url": pdf_url,
                "pdf_path": str(pdf_path), "pages": pages, "text_chars": len(text),
            })

        if text is not None:
            extract_candidates(text, rec, year, pdf_url, title, candidates)
        time.sleep(args.delay)
        if idx % 10 == 0:
            print(f"processed {idx}/{len(rows)}: ok={sum(s['status']=='ok' for s in statuses)} "
                  f"candidates={len(candidates)}", flush=True)

    write_outputs(statuses, candidates)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
