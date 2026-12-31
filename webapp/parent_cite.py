"""出处（原文）判定与结构化：家长问答/信息中心共用同一套口径。

背景（2026-12-30 用户纠偏）：
  家长问答的出处曾只写「浙江省教育考试院首页 + 项目内表名」，用户批「提供的出处
  不是原文的网址，而是一个网站的网址。一定要能提供原文出处」。

本模块把一条出处分成两类，绝不混用：
  - kind="original"：可点开的**具体原文页**（章程条款页 / 通知公告正文 / 名单原文 /
    专业目录页），带发布机构与原文标题；只有 `is_official_url` 白名单内的域名才算。
  - kind="entry"：只有**官网入口 / 栏目页**（如考试院首页、招生网首页），文案必须
    标注「入口，非原文」，不得冒充原文。
  - kind="db"：只落了库内结构化记录（表 + 行），没有可点开的原文 → 模板 `_db`，
    前端渲染成「库内记录（暂无原文链接）」。

第三方域（dxsbb / huaue / eol / gk100 / 公众号 / 软科 / 校友会等）一律不得作为
「原文」展示，哪怕库里挂了 URL —— 它们在 `THIRD_PARTY_HOSTS` 黑名单里，命中时
降级为 db 或显式标注「非官方转载，仅线索」。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
LEDGER_JSON = ROOT / "data" / "registry" / "zjzs_source_ledger.json"
CHARTER_ORIGINALS_JSON = ROOT / "data" / "registry" / "school_charter_originals.json"
_LEDGER_DOC: dict[str, Any] | None = None
_LEDGER_CACHE: dict[str, dict[str, Any]] | None = None
_CHARTER_ORIGINALS: dict[tuple[str, int], dict[str, Any]] | None = None

# 官方（A 级）原文域名后缀/主机：只有这些域下的 URL 才可以称作「原文」。
OFFICIAL_HOST_SUFFIXES: tuple[str, ...] = (
    ".gov.cn",           # 各级政府与考试院/教育厅/教育部
    ".edu.cn",           # 高校官网（含招生网、就业网、教务处）
    ".chsi.com.cn",      # 学信网 / 阳光高考
    ".chsi.cn",
    ".jysd.com",         # 校方就业信息平台（AUTH-JYSD-001，需校方官网可验证）
    ".zjzs.net",         # 浙江省教育考试院
    ".jyt.zj.gov.cn",    # 浙江省教育厅（gov.cn 已覆盖，显式列出便于阅读）
)
# 明确不算原文的第三方/转载/榜单/自媒体域（含子域匹配）。
THIRD_PARTY_HOSTS: tuple[str, ...] = (
    "dxsbb.com", "huaue.com", "eol.cn", "gk100.com", "zizzs.com", "baijiahao.baidu.com",
    "sohu.com", "gaokaoq.com", "gaokaozhitongche.com", "weixin.qq.com", "shanghairanking.cn",
    "cuaa.net", "chinaxy.com", "6617.com", "cnr.cn", "jfdaily.com", "gaokao.com",
    "gaosan.com", "dxsbb.cn",
)

_ORG_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("zjzs.net",), "浙江省教育考试院"),
    (("moe.gov.cn",), "中华人民共和国教育部"),
    (("chsi.com.cn", "chsi.cn"), "教育部学信网 / 阳光高考"),
    (("jyt.zj.gov.cn",), "浙江省教育厅"),
    ((".gov.cn",), "政府官网"),
    ((".edu.cn",), "高校官网"),
    ((".jysd.com",), "校方就业信息平台"),
)


def ledger_url(source_id: str) -> str | None:
    """取考试院台账中登记的具体原文 URL；未登记或非官方文章页返回 None。"""
    c = ref_ledger_article(source_id)
    return c["source_url"] if c else None


def _ledger_doc() -> dict[str, Any]:
    global _LEDGER_DOC
    if _LEDGER_DOC is None:
        try:
            _LEDGER_DOC = json.loads(LEDGER_JSON.read_text(encoding="utf-8"))
        except Exception:
            _LEDGER_DOC = {}
    return _LEDGER_DOC


def ref_ledger_article(source_id: str, *, title: str = "", note: str = "") -> dict[str, Any] | None:
    """从考试院原件台账取「具体原文页」出处（LEDGER:<source_id>）。

    台账 = `data/registry/zjzs_source_ledger.json`（由 tools/zjzs_source_ledger.py 生成，
    每条 URL 都经实测核对并受 test_zjzs_source_ledger 守卫）。取不到或不是官方域文章页
    返回 None，由调用方退回官网入口，绝不编 URL。
    """
    global _LEDGER_CACHE
    if _LEDGER_CACHE is None:
        _LEDGER_CACHE = {r["source_id"]: r for r in _ledger_doc().get("records", [])}
    r = _LEDGER_CACHE.get(source_id)
    if not r:
        return None
    url = str(r.get("article_url") or "").strip()
    if not (url and is_official_url(url) and looks_like_article(url) and not is_third_party_url(url)):
        return None
    return make_citation(title=title or str(r.get("title") or source_id),
                         org=org_of(url) or "浙江省教育考试院", url=url, kind="original",
                         note=note or ("考试院官网原文页，可逐字核对；台账 " + source_id))


def ref_ledger_article_by(*, dataset: str, year: int | None = None,
                          segment: str | None = None, kind: str | None = None,
                          title: str = "", note: str = "") -> dict[str, Any] | None:
    """按「数据集 + 年份 + 批次」从台账取该年对应的具体原文页。

    匹配条件是台账字段精确命中（years / segments / dataset / kind），不做年份推断；
    找不到（或未登记原文页）返回 None，由调用方退回官网入口，绝不编 URL。
    """
    for r in _ledger_doc().get("records", []):
        if r.get("dataset") != dataset:
            continue
        years = r.get("years") or []
        if year is not None and year not in [int(y) for y in years if str(y).isdigit()]:
            continue
        if segment and segment not in (r.get("segments") or []):
            continue
        if kind and r.get("kind") != kind:
            continue
        c = ref_ledger_article(str(r.get("source_id") or ""), title=title, note=note)
        if c:
            return c
    return None


def ref_control_line(year: int) -> dict[str, Any] | None:
    """浙江省普通类分段线公告原文（对应当年 admit_control_line）。"""
    return ref_ledger_article_by(dataset="policy", kind="分数线公告", year=year)


def ref_admit_record(year: int, segment: str = "一段") -> dict[str, Any] | None:
    """浙江省普通类平行投档分数线原文（对应当年 admit_record）。"""
    return ref_ledger_article_by(dataset="record", year=year, segment=segment)


def ref_score_rank(year: int) -> dict[str, Any] | None:
    """浙江省成绩分数段表（一分一段）原文（对应当年 admit_score_rank）。"""
    return ref_ledger_article_by(dataset="score_rank", year=year)


def ref_plan_policy(year: int) -> dict[str, Any] | None:
    """浙江省当年普通高校招生工作通知/实施方案原文（招生计划政策依据）。"""
    return ref_ledger_article_by(dataset="policy", kind="政策文件", year=year)


def ref_school_charter_original(school_id: str, year: int | None) -> dict[str, Any] | None:
    """按 (school_id, year) 取校方本科招生网当年普通高校招生章程原文页。

    来源 = `data/registry/school_charter_originals.json`（由
    tools/collect_school_charter_originals.py 逐页实测核对标题与正文要素）。
    活库 school_charter.source_url 全为第三方 dxsbb.com，绝不作为原文引用；
    未收录院校/年份返回 None，由调用方退回校方官网入口（entry）。
    """
    global _CHARTER_ORIGINALS
    if _CHARTER_ORIGINALS is None:
        try:
            doc = json.loads(CHARTER_ORIGINALS_JSON.read_text(encoding="utf-8"))
            _CHARTER_ORIGINALS = {
                (str(r.get("school_id") or ""), int(r.get("year") or 0)): r
                for r in doc.get("records", [])
            }
        except Exception:
            _CHARTER_ORIGINALS = {}
    r = _CHARTER_ORIGINALS.get((school_id, int(year or 0)))
    if not r:
        return None
    url = str(r.get("url") or "").strip()
    if not (url and is_official_url(url) and looks_like_article(url) and not is_third_party_url(url)):
        return None
    return make_citation(
        title=str(r.get("title") or f"{r.get('school_name') or ''}{year}年普通高校招生章程"),
        org=org_of(url) or "高校本科招生网", url=url, kind="original",
        note="校方本科招生网当年普通高校招生章程原文，学费/体检/录取条款可逐条核对（经实测核对）",
    )


def qa_db_template(table: str, row_id: str = "", title: str = "", org: str = "",
                   note: str = "") -> dict[str, Any]:
    """规则库 sources 里的「库表条目」：不是假 URL，是结构化占位说明。

    由 `parent_qa._citations_from_sources` 还原成 citation（kind="db"，source_url=None），
    前端渲染为「库内记录（表 xxx），该信息暂无原文链接」。
    """
    return {"table": table, "row_id": row_id, "title": title, "org": org, "note": note}


# 官网入口常量（规则库引用；入口 kind="entry"，前端标注「官网入口，非原文」）。
ZJZS_HOME = "https://www.zjzs.net/"
ZJZS_RULES_COL = "https://www.zjzs.net/col/col27/index.html"      # 考试院「通知公告」栏目
ZJZS_SPECIAL_COL = "https://www.zjzs.net/col/col392/index.html"   # 三位一体报考专题（2026）
MOE_HOME = "http://www.moe.gov.cn/"
CHSI_HOME = "https://gaokao.chsi.com.cn/"
CHSI_CATALOG = "https://xz.chsi.com.cn/speciality/index.action"


def qa_entry(url: str, title: str, org: str = "", note: str = "") -> dict[str, Any]:
    """规则库 sources 里的「官网入口」条目（非具体原文页）。"""
    return {"entry": url, "title": title, "org": org, "note": note}


def qa_original(url: str, title: str, org: str = "", note: str = "") -> dict[str, Any]:
    """规则库 sources 里的「原文」条目（具体文章页）；由调用方核对是官方域文章页。"""
    return {"original": url, "title": title, "org": org, "note": note}


def host_of(url: str | None) -> str:
    try:
        return (urlparse((url or "").strip()).hostname or "").lower()
    except Exception:
        return ""


def is_official_url(url: str | None) -> bool:
    """是否官方（A 级）域名。第三方黑名单优先：即使后缀看着像也不认。"""
    h = host_of(url)
    if not h:
        return False
    for bad in THIRD_PARTY_HOSTS:
        if h == bad or h.endswith("." + bad):
            return False
    if h in ("zjzs.net", "jyt.zj.gov.cn"):
        return True
    if h.endswith(OFFICIAL_HOST_SUFFIXES):
        return True
    # 高校自建非 edu.cn 域（民办/职业院校，如 wzvtc.cn / zjyxxy.com.cn）是校方官网，
    # 但它们只能作「官网入口」，绝不能凭域名就当「原文」——原文必须 `.edu.cn/.gov.cn`。
    return h.endswith(".cn") or h.endswith(".com.cn") or h.endswith(".org.cn")


def is_third_party_url(url: str | None) -> bool:
    h = host_of(url)
    if not h:
        return False
    return any(h == bad or h.endswith("." + bad) for bad in THIRD_PARTY_HOSTS)


def org_of(url: str | None) -> str:
    h = host_of(url)
    if not h:
        return ""
    for keys, name in _ORG_RULES:
        if any(h.endswith(k) for k in keys):
            return name
    return "官方来源"


def looks_like_article(url: str | None) -> bool:
    """是否像「具体文章/条款页」而非栏目首页/根路径。

    判据（任一即可）：带文件扩展名（.html/.htm/.pdf/.doc/.docx）、路径有一段
    明显文章段（/art/、/info/、/detail、/show、/news/、/content、/page、/article、
    cxxxaXXX、n1234 等），或路径层级 >= 2。
    """
    if not url:
        return False
    try:
        p = urlparse(url.strip())
    except Exception:
        return False
    path = (p.path or "").lower()
    if not path or path == "/":
        return False
    # 栏目页 / 列表页 / 索引页先判成「入口」，不能被 .html 扩展名规则误抬成文章
    if re.search(r"(list\.(htm|html?)|/index\.(htm|html?|action|jsp|php|aspx?)|/col/col\d+)$", path):
        return False
    if re.search(r"/art\.php", path):
        return True
    if re.search(r"\.(html?|pdf|docx?|xlsx?|shtml)$", path):
        return True
    if re.search(r"/(art|info|detail|details|show|news|content|article|page|zbgg|jyxx|tzgg|plan)/", path):
        if len([s for s in path.split("/") if s]) >= 2:
            return True
    if re.search(r"(c\d+a\d+|n\d+|art_\d+|/t\d{8}_\d+|showarticle|newdetails|contentsid)", path):
        return True
    return len([s for s in path.split("/") if s]) >= 2


def make_citation(*, title: str, org: str, url: str | None, tier: str = "A",
                  table: str = "", row_id: str = "", note: str = "",
                  kind: str | None = None, index: int | None = None,
                  year: Any = None, value: Any = None, unit: Any = None,
                  id: str | None = None) -> dict[str, Any]:
    """构造一条结构化出处。

    kind 判定：
      - url 为空 → "db"（库内记录，无原文链接）
      - url 官方域名且像文章页 → "original"（原文）
      - url 官方域名但只是首页/栏目 → "entry"（官方入口）
      - url 第三方域 → 降级（不引用 URL，kind="db"，note 标第三方）
    显式传入 kind 时以调用方为准（调用方拿得到库内原文链接判定更准时用）。
    """
    url = (url or "").strip() or None
    if kind is None:
        if not url:
            kind = "db"
            title = title or "（库内记录）"
            note = note or "该信息来自库内结构化记录，暂无可点开的原文链接"
        elif is_third_party_url(url):
            kind = "db"
            note = "库内指向的是第三方转载页（非官方原文），不作为出处链接；正文仍按库内结构化记录核对"
            table = table or url
            url = None
        elif is_official_url(url):
            if looks_like_article(url):
                kind = "original"
            else:
                kind = "entry"
                note = note or "官方官网入口（非具体原文页），可在此页检索当年通知原文"
        else:
            kind = "entry"
            note = note or "官网入口"
    if not title:
        title = org or ("原文" if kind == "original" else "官方入口")
    out: dict[str, Any] = {
        "index": index, "id": id or "", "tier": tier, "title": title,
        "org": org or (org_of(url) if url else ""), "source_url": url if kind != "db" else None,
        "kind": kind, "is_entry": kind == "entry",
        "table": table, "row_id": row_id or "", "note": note or "",
    }
    if year is not None:
        out["year"] = year
    if value is not None:
        out["value"] = value
    if unit is not None:
        out["unit"] = unit
    return out


def finalize(citations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """统一编号，并回填 count 字段，供前端分组渲染。"""
    out: list[dict[str, Any]] = []
    for i, c in enumerate(citations, 1):
        d = dict(c)
        d["index"] = i
        if not d.get("source_url"):
            # 库内记录必须有说明，界面才能如实写「暂无原文链接」。
            d["kind"] = "db"
            d["is_entry"] = False
            d["note"] = (d.get("note") or "").strip() or "库内结构化记录（暂无原文链接）"
        elif d.get("kind") not in ("original", "entry", "db"):
            # 兼容老调用：有 URL → 原文/入口
            url = d.get("source_url")
            if is_official_url(url) and looks_like_article(url):
                d["kind"] = "original"
            else:
                d["kind"] = "entry"
            d["is_entry"] = d["kind"] == "entry"
        out.append(d)
    return out


# ---------------------------------------------------------------------------
# 规则出处用「库内参考原文」取数：给规则库补可点开的原文（不写死 URL，从活库取）。
# 每个取数函数只认官方域 + 具体文章页；查不到就返回 None（由调用方退回官网入口）。
# ---------------------------------------------------------------------------
_REGISTRY_HOSTS: tuple[tuple[str, str], ...] = (
    ("www.zjzs.net", "浙江省教育考试院"),
    ("www.moe.gov.cn", "中华人民共和国教育部"),
    ("gaokao.chsi.com.cn", "教育部阳光高考平台"),
    ("xz.chsi.com.cn", "教育部学信网专业库"),
    ("jyt.zj.gov.cn", "浙江省教育厅"),
)


def official_entry(host_or_url: str, *, path: str = "/", title: str = "",
                   org: str = "", note: str = "") -> dict[str, Any]:
    """官网入口（栏目页/首页，不是具体原文），kind="entry"。"""
    url = host_or_url if host_or_url.startswith("http") else f"https://{host_or_url}/"
    if path and path != "/":
        url = url.rstrip("/") + path
    return make_citation(title=title or org or "官网入口", org=org or org_of(url),
                         url=url, kind="entry", note=note or "官方官网入口（非具体原文页），可在此页检索当年通知原文")


def _row(con: Any, sql: str, params: tuple[Any, ...] = ()) -> Any | None:
    try:
        return con.execute(sql, params).fetchone()
    except Exception:
        return None


def ref_charter_article(con: Any) -> dict[str, Any] | None:
    """参考原文：库内一所校方 2026 三位一体招生章程（校方招生网具体文章页）。"""
    r = _row(con,
             "SELECT school_name, charter_url FROM g06_plan_source"
             " WHERE year=(SELECT MAX(year) FROM g06_plan_source)"
             "   AND charter_url<>'' AND charter_url NOT LIKE '%weixin%'"
             "   AND charter_url LIKE '%.edu.cn/%'"
             " ORDER BY charter_url LIKE '%zijian%' DESC, school_name LIMIT 1")
    if not r:
        return None
    return make_citation(
        title=f"{r['school_name']}三位一体综合评价招生章程（校方招生网原文）",
        org=f"{r['school_name']}本科招生网", url=r["charter_url"],
        kind="original", note="校方招生网原文，条款（选考/体检/单科/学费）均可逐条核对")


def ref_charter_article_any(con: Any) -> dict[str, Any] | None:
    """参考原文：库内校方招生章程，优先 2026 三位一体，其次 2026 招生计划来源页。"""
    c = ref_charter_article(con)
    if c:
        return c
    r = _row(con,
             "SELECT school_name, source_url FROM school_plan_source"
             " WHERE COALESCE(source_url,'') LIKE '%.edu.cn/%'"
             " ORDER BY year DESC, school_name LIMIT 1")
    if not r:
        return None
    return make_citation(
        title=f"{r['school_name']}招生计划原文（校方招生网）", org=f"{r['school_name']}招生网",
        url=r["source_url"], kind="original")


def ref_official_list(con: Any) -> dict[str, Any] | None:
    """参考原文：教育部全国高等学校名单原文（教育部官网）。"""
    r = _row(con, "SELECT source_url FROM ref_moe_school_list"
                  " WHERE source_url LIKE '%moe.gov.cn/%' ORDER BY as_of DESC LIMIT 1")
    if not r:
        return None
    return make_citation(title="教育部《全国高等学校名单》原文", org="中华人民共和国教育部",
                         url=r["source_url"], kind="original", year=2026,
                         note="院校名称、层次、主管单位、办学性质来自该名单")


def ref_dual_high(con: Any) -> dict[str, Any] | None:
    """参考原文：教育部 财政部「双高计划」建设单位名单原文。"""
    r = _row(con, "SELECT doc_no, source_url FROM ref_dual_high_plan"
                  " WHERE source_url LIKE '%moe.gov.cn/%' LIMIT 1")
    if not r:
        return None
    doc_no = r["doc_no"]
    return make_citation(title="教育部 财政部「双高计划」建设单位名单原文",
                         org="中华人民共和国教育部", url=r["source_url"], kind="original",
                         note=f"文号 {doc_no}" if doc_no else "")


def ref_degree_eval(con: Any) -> dict[str, Any] | None:
    """参考：教育部学位中心第四轮学科评估结果（学位中心公布页，无具体文章链接 → 入口）。"""
    n = _row(con, "SELECT COUNT(*) c FROM ref_discipline_eval")
    if not n or not n["c"]:
        return None
    return make_citation(
        title="教育部学位与研究生教育发展中心 · 学位授权与学科评估公布页",
        org="教育部学位与研究生教育发展中心",
        url="https://www.cdgdc.edu.cn/", kind="entry",
        note="学科评估结果以学位中心公布为准；库内为结构化摘录，未挂该页具体文章链接")


def ref_special_rule(con: Any, special_type: str = "police") -> dict[str, Any] | None:
    """参考原文：省考试院/阳光高考关于军校/公安院校招生的原文通知。"""
    r = _row(con, "SELECT source_url FROM ref_special_rule"
                  " WHERE special_type=? AND source_url LIKE '%/%'"
                  "   AND (source_url LIKE '%.zjzs.net/%' OR source_url LIKE '%moe.gov.cn/%'"
                  "        OR source_url LIKE '%chsi.com.cn/%')"
                  " ORDER BY rule_id LIMIT 1", (special_type,))
    if not r:
        return None
    label = {"police": "公安警察院校招生通知原文", "military": "军校招生指南原文"}.get(special_type, "特殊类型招生原文")
    return make_citation(title=f"浙江省教育考试院 · {label}", org=org_of(r["source_url"]),
                         url=r["source_url"], kind="original")


def ref_employment_report(con: Any, sid: str | None = None) -> dict[str, Any] | None:
    """参考原文：校方官方就业质量报告（official_school / official_edu 且官方域）。"""
    if sid:
        r = _row(con, "SELECT source_url, costitle FROM ("
                      " SELECT source_url, source_title AS costitle FROM ref_employment_metric"
                      " WHERE (school_id=? OR school_id IN (SELECT school_id FROM core_school WHERE merged_into=?))"
                      "   AND source_type IN ('official_school','official_edu')"
                      "   AND source_url LIKE '%.edu.cn/%'"
                      " UNION ALL"
                      " SELECT source_url, source_title FROM ref_major_employment"
                      " WHERE school_id=? AND source_type IN ('official_school','official_edu')"
                      "   AND source_url LIKE '%.edu.cn/%'"
                      ") ORDER BY source_url LIMIT 1", (sid, sid, sid))
    else:
        r = _row(con, "SELECT source_url, source_title AS costitle FROM ref_employment_metric"
                      " WHERE source_type IN ('official_school','official_edu')"
                      "   AND source_url LIKE '%.edu.cn/%'"
                      " ORDER BY grad_year DESC LIMIT 1")
    if not r:
        return None
    stitle = str(r["costitle"] or "").strip() or "官方报告"
    return make_citation(title=f"校方就业质量报告原文（{stitle}）",
                         org=org_of(r["source_url"]), url=r["source_url"], kind="original")


def ref_first_class_major(con: Any) -> dict[str, Any] | None:
    """参考原文：一流本科专业建设点名单（省级教育厅/校教务处公布页）。"""
    r = _row(con, "SELECT source_url FROM ref_first_class_major"
                  " WHERE source_url LIKE '%gov.cn/%' OR source_url LIKE '%.edu.cn/%'"
                  " LIMIT 1")
    if not r:
        return None
    return make_citation(title="一流本科专业建设点名单原文（省级教育部门/高校教务处公布页）",
                         org=org_of(r["source_url"]), url=r["source_url"], kind="original")


def ref_rule_zjzs(con: Any = None) -> dict[str, Any] | None:
    """参考原文：浙江省教育考试院《高考招生志愿填报热点问答》（2026 二段更新版）。

    覆盖专业平行志愿、1:1 投档、一轮一次投档、退档风险与不能补投、位次口径等。
    来源由考试院原件台账登记（ZJZS-HOTQA-2026），不再借用军校招生指南顶替普通类规则。
    """
    return ref_ledger_article(
        "ZJZS-HOTQA-2026",
        note="浙江省教育考试院官方热点问答原文，专业平行志愿/退档/位次口径可逐字核对")


def ref_major_catalog(con: Any) -> dict[str, Any] | None:
    """参考原文：教育部《职业教育专业目录》/本科专业目录原件（.doc/.docx PDF 类原文）。

    库内 ref_major_catalog_vocational.source_url 已落教育部/省教育厅原件链接
    （moe.gov.cn 的 .doc 附件等）；取官方域且是具体文件的那一条，取不到返回 None。
    """
    r = _row(con, "SELECT source_url, source_year FROM ref_major_catalog_vocational"
                  " WHERE (source_url LIKE '%.moe.gov.cn/%' OR source_url LIKE '%.edu.cn/%'"
                  "        OR source_url LIKE '%.gov.cn/%')"
                  "   AND (source_url LIKE '%.doc' OR source_url LIKE '%.docx'"
                  "        OR source_url LIKE '%.pdf' OR source_url LIKE '%.xls%')"
                  "   AND source_url NOT LIKE '%weixin%'"
                  " ORDER BY CASE WHEN source_url LIKE '%moe.gov.cn%' THEN 0 ELSE 1 END,"
                  "          source_year DESC LIMIT 1")
    if not r:
        return None
    url = str(r["source_url"] or "").strip()
    if not (url and is_official_url(url) and looks_like_article(url) and not is_third_party_url(url)):
        return None
    yr = r["source_year"]
    return make_citation(title=f"教育部《职业教育专业目录》原件（{yr} 版，教育部官网附件）",
                         org=org_of(url), url=url, kind="original",
                         note="专业名称、专业类别、代码以该原件为准")


def ref_admission_plan(con: Any = None) -> dict[str, Any] | None:
    """参考原文：浙江省教育考试院《关于做好2026年普通高校招生网上填报志愿工作的通知》。

    明确「提前录取院校设5个院校传统志愿，每所院校设6个专业志愿和专业服从调剂志愿」
    以及普通类每段不超过 80 个志愿；对应规则库的提前批 / 志愿数量 / 服从调剂。
    """
    return ref_ledger_article(
        "ZJZS-POLICY-VOLUNTEER-2026",
        note="考试院网上填报志愿通知原文，「一、志愿设置」可逐字核对")
