"""G-06 高水平大学三位一体官方简章采集器（无账号）。

用法：
    python etl/g06_highlevel_collect.py                 # 试跑
    python etl/g06_highlevel_collect.py --apply         # 全量入库
    python etl/g06_highlevel_collect.py --year 2026 --apply

铁律：
  1. 只收高校官方招生网简章；考试院只确认学校名单，不发全省分专业汇总表。
  2. 简章给了分专业计划才落 g06_plan_item；只给总量/专业组的落 g06_school_plan。
  3. **没有计划数的专业名单不造专业级行**（国科大就是这种）。
  4. 每条都带 charter_url / topic_url / sha256 / 原文片段。
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import re
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
CATALOG = ROOT / "data" / "g06" / "highlevel_sources.json"
sys.path.insert(0, str(ROOT / "etl"))

import g06_plan_collect as g  # noqa: E402

PLAN_TYPE = "高水平大学三位一体"


def _js_unescape(s: str) -> str:
    """还原页面内嵌 JS 字符串里的 \\" / <\\/p> / \\uXXXX 等转义。"""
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


def plain_text(text: str, js_escaped: bool = False) -> str:
    """把章程正文压成单行纯文本；西湖大学正文藏在转义 JS 串里。"""
    if js_escaped:
        text = _js_unescape(text)
    text = html.unescape(text)
    if not js_escaped:
        text = re.sub(r"<script\b.*?</script>", " ", text, flags=re.S | re.I)
        text = re.sub(r"<style\b.*?</style>", " ", text, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def compact(text: str) -> str:
    """中文章程里数字常被 <span> 切成「2 0 人」，匹配前先去掉所有空白。"""
    return re.sub(r"\s+", "", text)


def load_source(s: dict, year: int, refresh: bool) -> tuple[str, str, Path, bytes]:
    """返回 (正文 HTML, 正文纯文本, 本地缓存文件, 原始字节)。

    三类源：
      1. 上交：Nuxt 壳页无正文，走官方 /rnapi/getNewsDetail POST 接口；
      2. 西湖：正文是 HTML 页面内嵌的转义 JS 字符串；
      3. 其余：普通 HTML。
    """
    if s.get("api_url"):
        payload = json.dumps({"contentsID": int(s["contents_id"])}).encode("utf-8")
        h = hashlib.sha1((s["charter_url"] + "|api").encode("utf-8")).hexdigest()[:16]
        fp = g.CACHE / f"{year}_{h}.json"
        if fp.exists() and not refresh:
            raw = fp.read_bytes()
        else:
            req = urllib.request.Request(s["api_url"], data=payload, headers={
                "Content-Type": "application/json",
                "User-Agent": g.UA,
                "Referer": s["charter_url"],
            })
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
            fp.write_bytes(raw)
            time.sleep(0.15)
        data = json.loads(raw.decode("utf-8"))
        if data.get("code") != 0 or not data.get("data"):
            raise RuntimeError(f"官方接口返回异常: code={data.get('code')}")
        body = data["data"]
        content_html = body.get("content") or ""
        text = (body.get("contentTitle") or "") + "\n" + plain_text(content_html)
        return content_html, text, fp, raw

    raw, fp = g.cached_fetch(s["charter_url"], year, refresh)
    decoded = g.decode_raw(raw)
    js_escaped = "westlake.edu.cn" in s["charter_url"]
    return decoded, plain_text(decoded, js_escaped=js_escaped), fp, raw


def rule_text(text: str) -> str:
    m = re.search(r"综合成绩[^\n。]{0,220}", text)
    if not m:
        m = re.search(r"综合评价总成绩[^\n。]{0,220}", text)
    return re.sub(r"\s+", "", m.group(0))[:240] if m else ""


def parse_by_major(text: str) -> tuple[list[dict], dict | None, str]:
    items, header, status = g.parse_plan(text)
    return items, ({"header": header} if header else None), status


def parse_single_capped(text: str) -> tuple[list[dict], dict | None, str]:
    c = compact(text)
    m = re.search(r"招生(?:计划)?不超过(\d+)人", c)
    if not m:
        return [], None, "no_plan_table"
    total = int(m.group(1))
    if "录取时均统一录取在生物科学专业" not in c:
        return [], None, "no_plan_table"
    subj = "物理和化学" if "选考科目必须包含物理和化学" in c else None
    item = {
        "major_name": "生物科学", "plan_count": total, "duration": None,
        "tuition": None, "subject_req": subj,
        "remark": f"不超过{total}人；录取时统一录取在生物科学专业",
    }
    return [item], {"header": f"招生计划不超过{total}人"}, "ok"


def parse_total_only(text: str) -> tuple[list[dict], dict | None, str]:
    m = re.search(r"招生计划为(\d+)名", compact(text))
    if not m:
        return [], None, "no_plan_table"
    return [], {"plan_total": int(m.group(1)),
                "group_detail": "具体专业（类）计划、选考科目要求详见报名平台"}, "ok"


def parse_group_total(text: str) -> tuple[list[dict], dict | None, str]:
    c = compact(text)
    m = re.search(r"计划总数预计不少于(\d+)名", c)
    if not m:
        return [], None, "no_plan_table"
    groups = re.findall(r"([^，。；]{2,12}组)不少于(\d+)名", c)
    detail = "；".join(f"{a}{b}名" for a, b in groups) or "专业详细信息见报名平台"
    return [], {"plan_total": int(m.group(1)), "group_detail": detail}, "ok"


def parse_majors_no_count(text: str) -> tuple[list[dict], dict | None, str]:
    c = compact(text)
    m = re.search(r"招生专业(?:（方向）)?为[：:]?([^。]+)", c)
    if not m:
        return [], None, "no_plan_table"
    majors = [x for x in re.split(r"[、,，]", m.group(1)) if x.strip()]
    majors = [x for x in majors if not x.startswith("各专业招生计划数")]
    if not majors:
        return [], None, "no_plan_table"
    t = re.search(r"招收(\d+)人", c)
    info = {
        "plan_total": int(t.group(1)) if t else None,
        "group_detail": "、".join(majors),
        "remark": "各专业招生计划数及相应要求以国科大招生信息网为准；简章未给分专业人数",
    }
    return [], info, "ok"


PARSERS = {
    "by_major": parse_by_major,
    "single_capped_major": parse_single_capped,
    "total_only": parse_total_only,
    "group_total": parse_group_total,
    "majors_no_count": parse_majors_no_count,
}


def ensure_schema(con: sqlite3.Connection) -> None:
    if con.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='g06_school_plan'").fetchone()[0]:
        return
    from schema_guard import apply_segment
    apply_segment(DB, "G06", allowed={"v_g06_plan", "v_g06_school_plan"})


def write_item_source(con, s: dict, year: int, items: list[dict], status: str,
                      header: str | None, fp: Path, sha: str, sid: str | None) -> None:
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
        (year, s["school_name"], sid, s["charter_url"], CATALOG_JSON["topic_url"], PLAN_TYPE,
         str(fp.relative_to(ROOT)), sha, header, len(items), status))
    src_id = con.execute(
        "SELECT source_id FROM g06_plan_source WHERE year=? AND charter_url=?",
        (year, s["charter_url"])).fetchone()[0]
    con.execute("DELETE FROM g06_plan_item WHERE source_id=?", (src_id,))
    con.executemany(
        """INSERT INTO g06_plan_item
           (source_id,year,school_id,school_name,batch,plan_type,category,major_name,
            plan_count,duration,tuition,subject_req,remark,raw_snippet)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        [(src_id, year, sid, s["school_name"], "提前批", PLAN_TYPE, None,
          x["major_name"], x["plan_count"], x.get("duration"), x.get("tuition"),
          x.get("subject_req"), x.get("remark"), f"[{header or ''}] {x['major_name']}")
         for x in items])


def write_school_total(con, s: dict, year: int, info: dict, status: str,
                       fp: Path, sha: str, sid: str | None, text: str) -> None:
    con.execute(
        """INSERT INTO g06_school_plan
           (year,school_name,school_id,plan_type,plan_total,group_detail,rule_text,
            source_url,topic_url,local_path,sha256,parse_status,fetched_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))
           ON CONFLICT(year,school_name,plan_type,source_url) DO UPDATE SET
             school_id=excluded.school_id, plan_total=excluded.plan_total,
             group_detail=excluded.group_detail, rule_text=excluded.rule_text,
             local_path=excluded.local_path, sha256=excluded.sha256,
             parse_status=excluded.parse_status, fetched_at=datetime('now')""",
        (year, s["school_name"], sid, PLAN_TYPE, info.get("plan_total"),
         info.get("group_detail") or info.get("remark"), rule_text(text),
         s["charter_url"], CATALOG_JSON["topic_url"], str(fp.relative_to(ROOT)),
         sha, status))


def main() -> int:
    global CATALOG_JSON
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--year", type=int, default=0)
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()

    CATALOG_JSON = json.loads(CATALOG.read_text(encoding="utf-8"))
    sources = CATALOG_JSON["sources"]
    if args.year:
        sources = [s for s in sources if s["year"] == args.year]

    con = sqlite3.connect(DB)
    if args.apply:
        ensure_schema(con)
    from charter_extract import build_matcher
    matcher = build_matcher(con)

    stat = {"sources": len(sources), "ok": 0, "no_table": 0, "failed": 0,
            "items": 0, "school_rows": 0}
    for i, s in enumerate(sources, 1):
        try:
            html_text, text, fp, raw = load_source(s, s["year"], args.refresh)
            sha = hashlib.sha256(raw).hexdigest()
            if s["plan_kind"] == "by_major":
                items, info, status = parse_by_major(html_text)
            else:
                items, info, status = PARSERS[s["plan_kind"]](text)
            sid = g.match_school(matcher, s["school_name"])
            if not sid:
                print(f"  ! {s['school_name']} 未匹配 core_school")
            if args.apply:
                if items:
                    write_item_source(con, s, s["year"], items, status,
                                      (info or {}).get("header"), fp, sha, sid)
                    stat["items"] += len(items)
                if info is not None and not items:
                    write_school_total(con, s, s["year"], info, status, fp, sha, sid, text)
                    stat["school_rows"] += 1
            else:
                stat["items"] += len(items)
                stat["school_rows"] += 1 if info is not None and not items else 0
            stat["ok" if status == "ok" else "no_table"] += 1
            print(f"[{i}/{len(sources)}] {s['year']} {s['school_name']}: "
                  f"{status}, items={len(items)}, info={info}")
        except Exception as e:
            stat["failed"] += 1
            print(f"[{i}/{len(sources)}] FAIL {s['year']} {s['school_name']}: "
                  f"{type(e).__name__}: {str(e)[:90]}")
    if args.apply:
        con.commit()
    con.close()
    print("STAT", stat, "APPLY" if args.apply else "DRY-RUN")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
