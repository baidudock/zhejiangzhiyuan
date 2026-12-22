#!/usr/bin/env python3
"""部属高校「一流本科专业建设点」名单可得性探测（只读评估，不写库）。

背景：教育部三轮通知的名单附件按省/校分发；部属高校（中央部门所属 + 部省合建）
名单直接下发到本校，只能逐校从教务处/本科院官网采集。本脚本先回答一个前置问题：
**哪些学校公开了可机器解析的完整名单（附件/表格），哪些只发了新闻或数量。**

做法（每校 1–2 次站内检索 + 最多 5 个官方页面）：
  1. 检索 `site:<官网域名> 一流本科专业建设点`：360（桌面/移动两入口，相关度高）优先，
     头条搜索综合页兜底；只保留本校域名（含子域）结果；
  2. 按「标题含名单 > 公布/获批/入选/通知 > 泛一流本科专业 > 其他；同档优先教务处/招生办子域」
     排序，抓前 3 页；首轮无附件/表格时用「…国家级一流本科专业建设点 名单」补捞 2 页；
  3. 页面识别：名单类附件链接（排除推荐书/模板/申报/教学计划等噪声）、HTML 表格命中 core_major
     的行数（>=5 且页面与一流本科专业建设点相关）、正文枚举（「一流本科专业(建设点)」后 400 字
     窗口内 >=10 个专业名且标题为全校获批/入选类公告）；
  4. 归类 verdict：
       file    —— 有官方名单附件（可机器解析的完整名单）
       table   —— 网页 HTML 表格列出名单（>=5 行）
       list    —— 正文/新闻逐条枚举专业名（多为单年增量，需逐年拼接）
       news    —— 只有新闻/数量，未见完整名单
       none    —— 站内检索不到相关页面
       blocked —— 检索被拦截 / 页面抓取失败（需重试）

用法：
    python tools/fcm_school_probe.py --limit 12            # 抽样 12 所（分层）
    python tools/fcm_school_probe.py --all                 # 全量 128 所（约 40 分钟）
    python tools/fcm_school_probe.py --schools 浙江大学,郑州大学
    python tools/fcm_school_probe.py --all --resume        # 续跑（跳过已判定学校）
    python tools/fcm_school_probe.py --reclassify          # 不联网，按当前规则重算 verdict
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

requests.packages.urllib3.disable_warnings()  # noqa: E402  （部分校网证书链不完整）

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
OUT = ROOT / "data" / "registry" / "fcm_school_probe.json"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"}
ATT_RE = re.compile(r"\.(xlsx?|pdf|docx?|zip|rar)(\?|$)", re.I)
HEJIAN = ["河北大学", "山西大学", "内蒙古大学", "南昌大学", "郑州大学", "广西大学",
          "海南大学", "贵州大学", "云南大学", "西藏大学", "青海大学", "宁夏大学",
          "新疆大学", "石河子大学"]


def load_targets() -> list[dict]:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT s.name, s.website, m.authority, s.province FROM ref_moe_school_list m "
        "JOIN core_school s ON s.school_id=m.school_id "
        "WHERE m.category='普通' AND m.level='本科' AND s.website IS NOT NULL").fetchall()
    con.close()
    local_kw = ("省", "市", "自治区", "教育厅", "教委", "兵团")
    out: dict[str, dict] = {}
    for name, site, auth, prov in rows:
        central = bool(auth) and not any(k in auth for k in local_kw)
        if central or name in HEJIAN:
            dom = urlparse(site if "://" in site else "https://" + site).netloc.lower()
            dom = dom[4:] if dom.startswith("www.") else dom
            out[name] = {"school": name, "domain": dom, "authority": auth,
                         "province": prov, "in_zj": 1,
                         "group": "部省合建" if name in HEJIAN else auth}
    return [out[k] for k in sorted(out)]


MOBILE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
                   "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 "
                   "Mobile/15E148 Safari/604.1"),
    "Accept-Language": "zh-CN,zh;q=0.9",
}
GOOD_HOST = re.compile(r"(^|\/)(jwc|jwb|jwc\.|aao|undergrad|bksy|bkjx|jw|jyk|jxfz|pg|bkjw|jwc1)\.",
                       re.I)


_HOST_COOLDOWN: dict[str, float] = {}


def _parse_m360(t: str) -> list[dict]:
    soup = BeautifulSoup(t, "html.parser")
    res, seen = [], set()
    for a in soup.find_all("a", href=True):
        u = a["href"]
        if "/jump?u=" not in u:
            continue
        try:
            real = requests.utils.unquote(u.split("u=", 1)[1].split("&", 1)[0])
        except Exception:  # noqa: BLE001
            continue
        if not real.startswith("http") or "so.com" in real:
            continue
        key = real.split("#")[0]
        if key in seen:
            continue
        seen.add(key)
        title = re.sub(r"\s+", "", a.get_text(" ", strip=True))
        res.append({"title": title, "url": key})
    return res


def _parse_www360(t: str) -> list[dict]:
    res = []
    for m in re.finditer(r"<h3[^>]*>(.*?)</h3>", t, re.S):
        b = m.group(1)
        title = BeautifulSoup(b, "html.parser").get_text(" ", strip=True)
        md = re.search(r'data-mdurl="([^"]+)"', b)
        if md and "反馈" not in title and "搜" not in title:
            res.append({"title": title, "url": md.group(1)})
    return res


def _parse_toutiao(t: str) -> list[dict]:
    """头条搜索「综合」页：结果卡片在 div.result-content 的 cr-params JSON 里，
    外链为 article.zlink.toutiao.com/...?...h5_url=<真实地址>。"""
    from urllib.parse import parse_qs, urlparse
    soup = BeautifulSoup(t, "html.parser")
    res, seen = [], set()
    for card in soup.select("div.result-content"):
        raw = card.get("cr-params") or ""
        if not raw:
            continue
        try:
            j = json.loads(raw)
        except Exception:  # noqa: BLE001
            continue
        u = j.get("url") or ""
        if "h5_url=" not in u:
            continue
        real = parse_qs(urlparse(u).query).get("h5_url", [""])[0]
        if not real.startswith("http"):
            continue
        key = real.split("#")[0]
        if key in seen or "toutiao.com" in urlparse(key).netloc:
            continue
        seen.add(key)
        title = re.sub(r"\s+", "", card.get_text(" ", strip=True))[:120]
        res.append({"title": title, "url": key})
    return res


_TT_LAST = [0.0]


def query_toutiao(q: str) -> tuple[list[dict], str]:
    """头条搜索（服务端渲染，无验证码；结果相关度一般，作为兜底检索源）。"""
    key = "tt"
    now = time.time()
    if now < _HOST_COOLDOWN.get(key, 0):
        return [], "cooldown"
    gap = now - _TT_LAST[0]
    if gap < 2.5:
        time.sleep(2.5 - gap)
    _TT_LAST[0] = time.time()
    try:
        r = requests.get("https://so.toutiao.com/search",
                         params={"keyword": q, "pd": "synthesis"},
                         headers=HEADERS, timeout=20)
    except Exception:  # noqa: BLE001
        return [], "blocked"
    t = r.text
    if r.status_code != 200 or len(t) < 100000 or "安全验证" in t[:5000]:
        _HOST_COOLDOWN[key] = time.time() + 240
        return [], "blocked"
    res = _parse_toutiao(t)
    if not res:
        _HOST_COOLDOWN[key] = time.time() + 60
        return [], "empty"
    return res, "ok"


def search(q: str) -> tuple[list[dict], str, str]:
    """检索调度：360 未冷却时优先（站内相关度更高），否则头条；
    全部入口冷却时等到最早解冻再试，两轮仍失败才 blocked。

    返回 (results, status, backend)；status ∈ ok / blocked。
    """
    for _round in range(4):
        now = time.time()
        if now >= _HOST_COOLDOWN.get("m", 0) or now >= _HOST_COOLDOWN.get("www", 0):
            res, st = _query_360(q, tries=1)
            if st == "ok":
                return res, "ok", "360"
        res, st = query_toutiao(q)
        if st == "ok":
            return res, "ok", "toutiao"
        waits = [t - time.time() for t in _HOST_COOLDOWN.values() if t > time.time()]
        if not waits:
            break
        time.sleep(max(5, min(min(waits) + 5, 120)))
    return [], "blocked", ""


def _query_360(q: str, tries: int = 2) -> tuple[list[dict], str]:
    """360 检索：移动版与桌面版交替使用（两套入口分别计数，降低单入口限流概率）。

    被拦截的入口按入口分别冷却（桌面 420 秒 / 移动 600 秒）；都冷却时等待最早解冻的入口。
    """
    hosts = [("m", "https://m.so.com/s", {"q": q}, MOBILE_HEADERS, _parse_m360),
             ("www", "https://www.so.com/s", {"q": q}, HEADERS, _parse_www360)]
    for attempt in range(tries):
        now = time.time()
        avail = [h for h in hosts if now >= _HOST_COOLDOWN.get(h[0], 0)]
        if not avail:
            wait = min(_HOST_COOLDOWN.values()) - now
            time.sleep(max(5, min(wait, 90)))
            avail = hosts
        for key, url, params, hdr, parser in avail:
            try:
                r = requests.get(url, params=params, headers=hdr, timeout=20)
            except Exception:  # noqa: BLE001
                continue
            t = r.text
            if len(t) < 20000 or "验证码" in t[:4000]:
                _HOST_COOLDOWN[key] = time.time() + (600 if key == "m" else 420)
                continue
            res = parser(t)
            if res:
                return res, "ok"
            _HOST_COOLDOWN[key] = time.time() + (240 if key == "m" else 180)
        time.sleep(10)
    return [], "blocked"


def page_info(url: str, major_names: set[str]) -> dict:
    info = {"url": url, "ok": False}
    try:
        r = requests.get(url, headers=HEADERS, timeout=10, verify=False)
        r.encoding = r.apparent_encoding or r.encoding
        html = r.text
    except Exception as e:  # noqa: BLE001
        info["error"] = str(e)[:120]
        return info
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    atts = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        label = a.get_text(" ", strip=True)
        if ATT_RE.search(href) or ("download" in href.lower() and label):
            atts.append({"href": urljoin(url, href), "label": label[:120]})
    tables = []
    for tbl in soup.find_all("table"):
        rows = []
        for tr in tbl.find_all("tr"):
            cells = [re.sub(r"\s+", "", c.get_text(" ", strip=True))
                     for c in tr.find_all(["td", "th"])]
            if cells:
                rows.append(cells)
        if not rows:
            continue
        header, hi = None, 0
        for i, r in enumerate(rows):
            if any("专业" in c for c in r):
                header, hi = r, i
                break
        data = rows[hi + 1:] if header else rows
        major_rows = [r for r in data if any(c in major_names for c in r)]
        if len(major_rows) < 3:
            continue
        level_col = None
        if header:
            for j, c in enumerate(header):
                if c in ("级别", "入选级别", "等级", "建设级别", "类型", "类别", "层次"):
                    level_col = j
                    break
        counts = {}
        if level_col is not None:
            for r in major_rows:
                if level_col < len(r):
                    v = r[level_col]
                    if "国家级" in v:
                        counts["国家级"] = counts.get("国家级", 0) + 1
                    elif "省级" in v:
                        counts["省级"] = counts.get("省级", 0) + 1
        tables.append({"headers": (header or [])[:6], "major_rows": len(major_rows),
                       "level_col": level_col, "level_counts": counts})
    rows = sum(t["major_rows"] for t in tables)
    hits = {n for n in major_names if n in text}
    # 名单式枚举信号：在「一流本科专业(建设点)」字样之后的 400 字窗口里出现的专业名
    # （学院新闻页往往只在标题里提 1 个专业，导航栏里的专业名不算）
    win: set[str] = set()
    for m in re.finditer(r"一流本科专业(?:建设点)?", text):
        seg = text[m.end(): m.end() + 400]
        win |= {n for n in major_names if n in seg}
    info.update({
        "ok": True, "title": (soup.title.get_text(strip=True) if soup.title else "")[:120],
        "text_len": len(text),
        "mentions_national": "国家级一流本科专业建设点" in text,
        "mentions_provincial": "省级一流本科专业建设点" in text,
        "mentions_2020": "2020年度" in text, "mentions_2021": "2021年度" in text,
        "mentions_2019": "2019年度" in text,
        "attachments": atts[:10],
        "table_major_rows": rows,
        "tables": tables[:5],
        "major_hits": len(hits),
        "list_window_hits": len(win),
        "snippet": text[:300],
    })
    return info


def _rank_own(own: list[dict], dom: str) -> list[dict]:
    """本校结果排序：标题含「名单」> 公布/获批/入选/通知 > 泛一流本科专业 > 其他；
    同档优先教务处/招生办类子域。"""
    def _rank(x: dict) -> tuple:
        title = x["title"]
        host = urlparse(x["url"]).netloc.lower()
        school_like = bool(GOOD_HOST.search(host)) or host == dom
        if "名单" in title:
            tier = 0
        elif re.search(r"(公布|获批|入选|新增|通知|公示)", title):
            tier = 1
        elif "一流本科专业" in title or "双万计划" in title:
            tier = 2
        else:
            tier = 3
        return (tier, 0 if school_like else 1)

    return sorted(own, key=_rank)


def _fetch_pages(rec: dict, ranked: list[dict], major_names: set[str],
                 limit: int, seen: set[str]) -> None:
    n = 0
    for x in ranked:
        if n >= limit:
            break
        key = x["url"].split("?")[0].replace("http://", "https://")
        if key in seen:
            continue
        seen.add(key)
        p = page_info(x["url"], major_names)
        p["title"] = p.get("title") or x["title"]
        rec["pages"].append(p)
        n += 1
        time.sleep(0.6)


BAD_ATT = re.compile(r"(推荐书|模板|申报|请假|回执|会议|教学计划|课程|导师|成果|方案|示范|品牌|申请书)")
GENERIC_ATT = re.compile(r"^附件[\d\-—、. ]*\.(zip|rar|xlsx?|pdf|docx?)$", re.I)


def _is_list_attachment(a: dict, page: dict) -> bool:
    """附件是否为「名单」类文件（排除推荐书/模板/申报/教学计划等噪声附件）。"""
    lab = a["label"].strip()
    if BAD_ATT.search(lab):
        return False
    if ("名单" in lab or "公布" in lab) and ("一流" in lab or "双万" in lab or "建设点" in lab):
        return True
    # 泛名附件（如「附件1-3.zip」）：仅当所在页面正文在讲国家级/省级一流本科专业建设点时采信
    ctx = page.get("mentions_national") or page.get("mentions_provincial")
    return bool(ctx and GENERIC_ATT.match(lab))


def _fcm_related(p: dict) -> bool:
    if p.get("mentions_national") or p.get("mentions_provincial"):
        return True
    return "一流本科专业建设点" in ((p.get("title") or "") + (p.get("snippet") or ""))


LIST_OK = re.compile(r"(新增|获批|入选|增至|公布|名单|获评|获)")
LIST_NO = re.compile(r"(招生|专业介绍|概况|实验教学|中心|我院|首页|介绍)")


def _list_ok(p: dict) -> bool:
    """正文枚举：窗口内 >=10 个专业名，且页面是「全校获批/入选」类公告而非学院/招生页。"""
    if p.get("list_window_hits", 0) < 10:
        return False
    if not (p.get("mentions_national") or p.get("mentions_provincial")):
        return False
    title = p.get("title") or ""
    return bool(LIST_OK.search(title)) and not LIST_NO.search(title)


def _judge(rec: dict) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    pages = [p for p in rec["pages"] if p.get("ok")]
    files = [a for p in pages for a in p.get("attachments", []) if _is_list_attachment(a, p)]
    tab = [p for p in pages if p.get("table_major_rows", 0) >= 5 and _fcm_related(p)]
    listy = [p for p in pages if _list_ok(p)]
    return pages, files, tab, listy


def probe_one(t: dict, major_names: set[str], delay: float) -> dict:
    dom = t["domain"]
    q = f"site:{dom} 一流本科专业建设点"
    results, status, backend = search(q)
    time.sleep(delay)
    rec = dict(t, query=q, search_status=status, backend=backend,
               results=results[:12], pages=[], queries=[q])
    if status != "ok":
        rec["verdict"] = "blocked"
        return rec

    def own_of(rs: list[dict]) -> list[dict]:
        return [x for x in rs if urlparse(x["url"]).netloc.lower().endswith(dom)]

    seen: set[str] = set()
    own = own_of(results)
    _fetch_pages(rec, _rank_own(own, dom), major_names, 3, seen)
    pages, files, tab, listy = _judge(rec)

    # 首轮没有附件/表格时，用「名单」向的第二个查询补捞最多 2 页
    # （360 结果本身相关度高，本校结果 >=5 条时不必补捞，省一次检索配额）
    if not files and not tab and not (backend == "360" and len(own) >= 5):
        q2 = f"site:{dom} 国家级一流本科专业建设点 名单"
        res2, st2, b2 = search(q2)
        rec["queries"].append(q2)
        if st2 == "ok":
            own2 = own_of(res2)
            own += own2
            _fetch_pages(rec, _rank_own(own2, dom), major_names, 2, seen)
            time.sleep(delay)
            pages, files, tab, listy = _judge(rec)

    if files:
        rec["verdict"] = "file"
    elif tab:
        rec["verdict"] = "table"
    elif listy:
        rec["verdict"] = "list"
    elif pages:
        rec["verdict"] = "news"
    elif not own:
        rec["verdict"] = "none"
    else:
        rec["verdict"] = "blocked"
    rec["file_links"] = files[:5]
    rec["own_results"] = len(own)
    return rec


def reclassify(rec: dict) -> str:
    """按当前判定规则从已存证据重算 verdict（不联网；阈值调整后复核用）。"""
    if rec.get("search_status") != "ok":
        return "blocked"
    pages, files, tab, listy = _judge(rec)
    rec["file_links"] = files[:5]
    if files:
        return "file"
    if tab:
        return "table"
    if listy:
        return "list"
    if pages:
        return "news"
    return "blocked" if rec.get("own_results", 0) > 0 else "none"


def pick_sample(targets: list[dict], n: int) -> list[dict]:
    """按主管部门分层抽样（固定随机种子，可复现）。"""
    by: dict[str, list[dict]] = {}
    for t in targets:
        by.setdefault(t["group"], []).append(t)
    rnd = random.Random(20261221)
    out: list[dict] = []
    groups = sorted(by, key=lambda g: -len(by[g]))
    while len(out) < n and any(by[g] for g in groups):
        for g in groups:
            if by[g] and len(out) < n:
                out.append(by[g].pop(rnd.randrange(len(by[g]))))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--target", type=int, default=0,
                    help="抽样到 N 所：保留已有结果，再从剩余学校按分层补齐")
    ap.add_argument("--schools", default="")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--delay", type=float, default=4.0)
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--reclassify", action="store_true",
                    help="不联网，按当前规则从已存证据重算 verdict 并写回")
    args = ap.parse_args()

    if args.reclassify:
        data = json.loads(Path(args.out).read_text(encoding="utf-8"))
        for rec in data["schools"]:
            old = rec.get("verdict")
            rec["verdict_before_reclassify"] = old
            rec["verdict"] = reclassify(rec)
        Path(args.out).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        from collections import Counter
        print("reclassify:", dict(Counter(r["verdict"] for r in data["schools"])))
        return 0

    universe = len(load_targets())
    targets = load_targets()
    if args.schools:
        want = [s.strip() for s in args.schools.split(",") if s.strip()]
        targets = [t for t in targets if t["school"] in want]
    elif args.limit:
        targets = pick_sample(targets, args.limit)
    elif args.target:
        have: set[str] = set()
        if args.resume and Path(args.out).exists():
            try:
                old = json.loads(Path(args.out).read_text(encoding="utf-8"))
                have = {x["school"] for x in old.get("schools", [])}
            except Exception:  # noqa: BLE001
                have = set()
        keep = [t for t in targets if t["school"] in have]
        rest = [t for t in targets if t["school"] not in have]
        need = max(0, args.target - len(keep))
        targets = keep + pick_sample(rest, need)

    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    major_names = {r[0] for r in con.execute(
        "SELECT DISTINCT name FROM core_major WHERE name IS NOT NULL AND length(name)>=2")}
    con.close()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    existing: dict[str, dict] = {}
    if args.resume and out_path.exists():
        try:
            old = json.loads(out_path.read_text(encoding="utf-8"))
            existing = {x["school"]: x for x in old.get("schools", [])}
        except Exception:  # noqa: BLE001
            existing = {}

    records = dict(existing)
    todo = [t for t in targets if not (args.resume and records.get(t["school"], {}).get("verdict")
                                       not in (None, "blocked"))]
    print(f"目标 {len(targets)} 所，待探测 {len(todo)} 所（库内专业名 {len(major_names)} 个）")
    for i, t in enumerate(todo, 1):
        rec = probe_one(t, major_names, args.delay)
        records[t["school"]] = rec
        print(f"[{i}/{len(todo)}] {t['school']:<12} {rec['verdict']:<8} "
              f"be={rec.get('backend', '-'):<7} results={len(rec.get('results', []))} "
              f"own={rec.get('own_results', 0)} pages={len(rec.get('pages', []))} "
              f"files={len(rec.get('file_links', []))}", flush=True)
        if rec["verdict"] == "blocked" and rec.get("search_status") == "blocked":
            print("  检索被拦截，保存进度后退出；稍后 --resume 续跑")
            break
        payload = {
            "captured_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "purpose": "部属高校一流本科专业建设点名单可得性评估（只读探测，不入库）",
            "universe": universe,
            "schools": sorted(records.values(), key=lambda x: x["school"]),
        }
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    from collections import Counter
    print("verdict 分布：", dict(Counter(r["verdict"] for r in records.values())))
    print("输出：", out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
