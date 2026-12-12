"""G-06 无账号计划层采集器（考试院三位一体专题 → 各校官方章程）。

用法：
    python etl/g06_plan_collect.py --year 2026          # 试跑
    python etl/g06_plan_collect.py --year 2026 --apply  # 全量入库
    python etl/g06_plan_collect.py --all --apply        # 2024/2025/2026

铁律：
  1. 只收考试院专题里列出的**各校官方章程链接**，不用第三方 Excel 当权威源。
  2. 计划数必须来自章程明文表格；**绝不从投档线/院校总量反推专业计划**。
  3. 每条计划带 topic_url / charter_url / sha256 / raw_snippet，可逐字回溯。
  4. 解析不出计划的页面标 `no_plan_table`，不伪造 item_count=0 的 ok。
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
CACHE = ROOT / "data" / "g06" / "charter_html"
CATALOG_DIR = ROOT / "data" / "g06"
sys.path.insert(0, str(ROOT / "etl"))

import plan_extract as pe  # noqa: E402

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120.0 Safari/537.36"

# 考试院官方专题/汇总页；2024 是「章程汇总」文章，2025/2026 是「报考专题」。
TOPICS = {
    2024: "https://www.zjzs.net/art/2024/3/1/art_45_6043.html",
    2025: "https://www.zjzs.net/col/col363/index.html",
    2026: "https://www.zjzs.net/col/col392/index.html",
}

_BAD_TEXT = re.compile(r"试点高校|录取办法|报考要求|报名方式|综合测试|常见问题|选拔定位|考生关注")
_SCHOOL_RE = re.compile(r"^[\u4e00-\u9fa5A-Za-z0-9（）()·]{2,40}(大学|学院|学校)$")

# 考试院专题页上的**死链/落地页**修正（2026-12-10，踩坑 #83）。
# 这里不是「猜 URL」：每个替代链接都来自校方官网自身的站内导航，
# 且已逐条验证正文里有「招生专业及计划」表、计划数合计等于官方总量。
# 只覆盖明确证实失效的条目，不做模糊匹配。
URL_OVERRIDES = {
    (2026, "温州肯恩大学"): "https://admission.wku.edu.cn/zh-hans/node/3270",
    # 该页 15 个专业计划数合计 150，与正文「计划招收150名学生」严格对平。
    # 以下两校原链接改版/死链，替代页由校方官网站内导航给出，
    # 计划表是图片；逐格转录后由 g06_manual_digit_confirm.py 双重对账落库。
    (2026, "浙江工商大学"): "http://news.zjgsu.edu.cn/5/View_23551.html",
    (2026, "温州医科大学"): "https://zhaosheng.wmu.edu.cn/info/3149/17142.htm",
    # 以下两校招生网持续 502；校方官方微信发布同一份章程，
    # 由 g06_verified_source_import.py 按账号 + 总量 + 行序三重校验后落库。
    (2026, "湖州师范大学"): (
        "https://mp.weixin.qq.com/s?__biz=MjM5NDUyODY0Nw==&mid=2686196217"
        "&idx=1&sn=1b9c86b44ecd56302698ffe730464780"
        "&chksm=82913b59fd6066d42452a7cd6027163897e742657fdfd02bb40bb0a"
        "639946f1378041dab5fa3&scene=27"
    ),
    (2026, "杭州医学院"): (
        "https://mp.weixin.qq.com/s?__biz=MzI5NDYxOTQ0Nw==&mid=2247514201"
        "&idx=1&sn=4071f49f43ac99bf66435dcff0d12773&scene=27"
        "&chksm=c2f5e8653c95afec8eeb8cf41126aa709ea38bc3ce58cadc061689e19"
        "ad2345b404a86f6ec41"
    ),
}


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read()
        except Exception as e:
            last = e
            if attempt < 2:
                time.sleep(0.8 * (attempt + 1))
    raise last


def decode_raw(raw: bytes) -> str:
    """按 meta charset 解码；UTF-8 有替换字符时回退 GB18030（杭师大是 GBK 页）。"""
    head = raw[:4096].decode("ascii", "ignore")
    m = re.search(r"charset=[\"']?\s*(gb2312|gbk|gb18030)", head, re.I)
    if m:
        return raw.decode("gb18030", "ignore")
    text = raw.decode("utf-8", "ignore")
    if "\ufffd" in text:
        return raw.decode("gb18030", "ignore")
    return text


def cached_fetch(url: str, year: int, refresh: bool = False) -> tuple[bytes, Path]:
    h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    fp = CACHE / f"{year}_{h}.html"
    if fp.exists() and not refresh:
        return fp.read_bytes(), fp
    raw = fetch(url)
    fp.write_bytes(raw)
    time.sleep(0.15)
    return raw, fp


def _clean_anchor(raw: str) -> str:
    s = re.sub(r"<[^>]+>", "", raw)
    return re.sub(r"\s+", "", s.replace("&nbsp;", " "))


def topic_links(year: int, refresh: bool = False) -> list[dict]:
    """从考试院官方页面解析「各校章程」链接，返回 {school_name, charter_url}。"""
    topic = TOPICS[year]
    if year == 2024:
        # 该页锚文本是「点击查看」，校名在左侧单元格。目录已按官方表格逐行整理，
        # 不要覆盖这份人工核对过的 JSON。
        fp = CATALOG_DIR / "topic_sources_2024.json"
        return json.loads(fp.read_text(encoding="utf-8"))["sources"]
    raw, _ = cached_fetch(topic, year, refresh)
    html_text = decode_raw(raw)
    if year == 2024:
        # 同一页后半段是「高职提前招生」章程，必须切掉，否则会把高职当三位一体。
        cut = html_text.find("高职提前招生高校章程汇总")
        if cut > 0:
            html_text = html_text[:cut]
    out: dict[str, str] = {}
    for m in re.finditer(r"<a[^>]+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
                         html_text, re.S | re.I):
        name = _clean_anchor(m.group(2))
        if not name or _BAD_TEXT.search(name) or not _SCHOOL_RE.match(name):
            continue
        url = urllib.parse.urljoin(topic, m.group(1))
        if url.startswith("/"):
            url = urllib.parse.urljoin("https://www.zjzs.net", url)
        if url not in out:
            out[name] = url
    result = [{"school_name": k, "charter_url": v} for k, v in out.items()]
    for src in result:
        key = (year, src["school_name"])
        if key in URL_OVERRIDES:
            src["charter_url"] = URL_OVERRIDES[key]
    return result


def _clean_items(items: list[dict]) -> list[dict]:
    out, seen = [], set()
    for x in items:
        major = (x.get("major_name") or "").strip()
        plan = x.get("plan_count")
        if not major or len(major) < 2 or len(major) > 100:
            continue
        if any(k in major for k in ("合计", "小计", "总计", "专业名称", "招生计划")):
            continue
        if not isinstance(plan, int) or plan <= 0:
            # 计划数缺失/为 0 不落库；BB59 会守住这条。
            continue
        key = (major, x.get("category"), plan)
        if key in seen:
            continue
        seen.add(key)
        x["major_name"] = major
        x["plan_count"] = plan
        out.append(x)
    return out


def _shifted_header(rows: list[list[str]]) -> tuple[int, dict[int, str]] | None:
    """修复越秀型表头：导航/正文被塞进合并单元格，真实表头整体右移一列。

    表头行形如：
      [导航…, 正文…：专业名称, 学历层次, 招生人数, 选考科目, 学费, 备注]
    数据行却是：
      [日语, 本科, 8, 不提科目要求, 33800, '']
    即表头列号比数据列号整体 +1。普通 find_header 会把导航格当 plan_count，
    再把长正文格当专业名，结果全是噪声。
    """
    for ri, row in enumerate(rows[:6]):
        for ci, cell in enumerate(row):
            c = re.sub(r"\s+", "", cell)
            if len(c) <= 30 or not c.endswith("专业名称"):
                continue
            tail = [re.sub(r"\s+", "", x) for x in row[ci + 1:ci + 6]]
            if not any("招生人数" in x or "计划数" in x or x == "计划" for x in tail):
                continue
            mapping = {max(0, ci - 1): "major_name"}
            for j, label in enumerate(tail):
                idx = ci + j  # 数据列比表头列左移一位
                if idx >= len(row):
                    break
                if "学历" in label or "层次" in label:
                    mapping[idx] = "category"
                elif "招生人数" in label or "计划" in label:
                    mapping[idx] = "plan_count"
                elif "选考" in label or "科目" in label:
                    mapping[idx] = "subject_req"
                elif "学费" in label or "收费" in label:
                    mapping[idx] = "tuition"
                elif "学制" in label:
                    mapping[idx] = "duration"
                elif "备注" in label or "说明" in label:
                    mapping[idx] = "remark"
            if "plan_count" in mapping.values():
                return ri, mapping
    return None


def parse_plan(html_text: str) -> tuple[list[dict], str | None, str]:
    """用 G15 已验证的表头识别器解析章程里的计划表。"""
    tables = pe.parse_tables(html_text)
    best = None
    for rows in tables:
        hd = pe.find_header(rows)
        if not hd:
            continue
        hi, mapping = hd
        keys = set(mapping.values())
        if "major_name" not in keys or "plan_count" not in keys:
            continue
        score = len(keys) * 10 + min(len(rows) - hi - 1, 40)
        if best is None or score > best[0]:
            best = (score, rows, hi, mapping)

    rows = hi = mapping = None
    clean: list[dict] = []
    if best:
        _, rows, hi, mapping = best
        clean = _clean_items(pe.parse_rows(rows, hi, mapping))

    if not clean:
        # 普通表头识别失败的两种姿势：① 完全找不到表头；② 找到的表头是导航格，
        # 解析结果被 _clean_items 全丢。两种情况都再试「表头右移」修复。
        for rows2 in tables:
            alt = _shifted_header(rows2)
            if not alt:
                continue
            hi2, mp2 = alt
            got = _clean_items(pe.parse_rows(rows2, hi2, mp2))
            if got:
                rows, hi, mapping, clean = rows2, hi2, mp2, got
                break
    if not clean:
        return [], None, "no_plan_table"

    head = "|".join(rows[hi])[:400]
    sample = " || ".join(" | ".join(str(v) for v in r) for r in rows[hi + 1:hi + 3])
    return clean, head, "ok"


def ensure_schema(con: sqlite3.Connection) -> None:
    if con.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='g06_plan_item'").fetchone()[0]:
        return
    from schema_guard import apply_segment
    apply_segment(DB, "G06", allowed={"v_g06_plan"})


def match_school(matcher, name: str) -> str | None:
    sid, _ = matcher(name)
    return sid or None


def write_one(con: sqlite3.Connection, year: int, topic: str, src: dict,
              items: list[dict], header: str | None, status: str,
              local_path: str, sha256: str, school_id: str | None) -> int:
    """写一个来源。**空结果绝不写**——见下方铁律。"""
    if not items:
        # ★★ 铁律（2026-12-10 踩坑 #83）：解析出 0 行时**直接返回**，
        #   连 source 行都不更新，更不许 DELETE 旧 item。
        #   事故复现：对 2026 全量 `--apply` 时，杭电/浙江海洋/浙江警察
        #   三校的源这次没解析出表（no_table，实际是 OCR 采集器落的计划），
        #   `ON CONFLICT ... UPDATE` 命中同一 charter_url 的旧 source 后
        #   执行 `DELETE FROM g06_plan_item WHERE source_id=?`，
        #   静默删掉 **47 行 / 1320 人** 的计划，只剩 15 行温肯新增。
        #   「这次没读到」≠「这份数据不存在」。宁可留旧数据，不可抹掉。
        return 0
    con.execute(
        """INSERT INTO g06_plan_source
           (year,school_name,school_id,charter_url,topic_url,plan_type,local_path,
            sha256,header,item_count,parse_status,fetched_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,datetime('now'))
           ON CONFLICT(year,charter_url) DO UPDATE SET
             school_name=excluded.school_name, school_id=excluded.school_id,
             local_path=excluded.local_path, sha256=excluded.sha256,
             header=excluded.header, item_count=excluded.item_count,
             parse_status=excluded.parse_status, fetched_at=datetime('now')""",
        (year, src["school_name"], school_id, src["charter_url"], topic, "三位一体",
         local_path, sha256, header, len(items), status))
    sid = con.execute(
        "SELECT source_id FROM g06_plan_source WHERE year=? AND charter_url=?",
        (year, src["charter_url"])).fetchone()[0]
    con.execute("DELETE FROM g06_plan_item WHERE source_id=?", (sid,))
    con.executemany(
        """INSERT INTO g06_plan_item
           (source_id,year,school_id,school_name,batch,plan_type,category,major_name,
            plan_count,duration,tuition,subject_req,remark,raw_snippet)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [(sid, year, school_id, src["school_name"], "提前批", "三位一体",
          x.get("category"), x["major_name"], x["plan_count"], x.get("duration"),
          x.get("tuition"), x.get("subject_req"), x.get("remark"),
          f"[{header or ''}] " + x["major_name"]) for x in items])
    return len(items)


def run_year(year: int, apply: bool, refresh: bool, limit: int) -> dict:
    topic = TOPICS[year]
    links = topic_links(year, refresh)
    if limit:
        links = links[:limit]
    CATALOG_DIR.mkdir(parents=True, exist_ok=True)
    if year != 2024:
        (CATALOG_DIR / f"topic_sources_{year}.json").write_text(json.dumps(
            {"year": year, "topic_url": topic, "sources": links},
            ensure_ascii=False, indent=2), encoding="utf-8")

    con = sqlite3.connect(DB)
    from charter_extract import build_matcher
    matcher = build_matcher(con)
    if apply:
        ensure_schema(con)
    stat = {"year": year, "sources": len(links), "ok": 0, "no_table": 0,
            "failed": 0, "items": 0, "unmatched": []}
    for i, src in enumerate(links, 1):
        try:
            raw, fp = cached_fetch(src["charter_url"], year, refresh)
            text = decode_raw(raw)
            items, header, status = parse_plan(text)
            sid = match_school(matcher, src["school_name"])
            if not sid:
                stat["unmatched"].append(src["school_name"])
            if apply:
                n = write_one(con, year, topic, src, items, header, status,
                              str(fp.relative_to(ROOT)),
                              hashlib.sha256(raw).hexdigest(), sid)
                if i % 10 == 0:
                    con.commit()
            else:
                n = len(items)
            stat["ok" if status == "ok" else "no_table"] += 1
            stat["items"] += n
            if status == "ok" and i <= 5:
                print(f"  {src['school_name']}: {n} 行, 表头 {header[:70]}")
        except Exception as e:
            stat["failed"] += 1
            print(f"[{i}/{len(links)}] FAIL {src['school_name']}: {type(e).__name__}: {str(e)[:80]}")
    if apply:
        con.commit()
    con.close()
    return stat


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--year", type=int, choices=sorted(TOPICS), default=2026)
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--refresh", action="store_true", help="忽略本地缓存重新抓")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()

    CACHE.mkdir(parents=True, exist_ok=True)
    years = sorted(TOPICS) if args.all else [args.year]
    for y in years:
        st = run_year(y, args.apply, args.refresh, args.limit)
        print("STAT", st, "APPLY" if args.apply else "DRY-RUN", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
