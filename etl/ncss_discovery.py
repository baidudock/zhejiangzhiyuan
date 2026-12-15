"""NCSS 就业质量报告专题页：官方发现清单（只读，不写就业库）。

用户给的 `https://www.ncss.cn/ncss/zt/jyzlbg2023.shtml` 是教育部学生服务与
素质发展中心的专题页，只收 2023/2024 两届本科院校报告。它只是**发现入口**：
链到的页面若为校方 edu.cn，原件可按常规请求取回；非 edu.cn 平台必须在
`ref_school_website_decision` 里有官网实际链到的证据，否则标 needs_proof，
不能当权威源。

用法：
    python etl/ncss_discovery.py build            # 抓两届专题页，生成发现清单
    python etl/ncss_discovery.py probe            # 逐条探测入口可访问性与PDF附件
    python etl/ncss_discovery.py probe --limit 20 # 先小批量试
    python etl/ncss_discovery.py report           # 打印分类统计

只读：不写 DB，不改就业候选/台账。
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
OUT = ROOT / "data" / "employment" / "ncss_discovery_index.json"
YEARS = (2023, 2024)
BASE = "https://www.ncss.cn/ncss/zt/jyzlbg{year}.shtml"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36")
PROVINCES = [
    "北京", "天津", "河北", "山西", "内蒙古", "辽宁", "吉林", "黑龙江",
    "上海", "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南",
    "湖北", "湖南", "广东", "广西", "海南", "重庆", "四川", "贵州",
    "云南", "西藏", "陕西", "甘肃", "青海", "宁夏", "新疆",
]
ANCHOR_RE = re.compile(r"<a\s+[^>]*href\s*=\s*(['\"])(.*?)\1[^>]*>(.*?)</a>",
                       re.I | re.S)
TAG_RE = re.compile(r"<[^>]+>")
CAPTCHA_RE = re.compile(r"验证码|滑动验证|captcha|geetest|安全验证", re.I)
REASON_BY_CODE = {403: "waf_403", 404: "dead_link_404", 410: "dead_link_404",
                  429: "rate_limited"}


def clean(s: str) -> str:
    return re.sub(r"\s+", "", TAG_RE.sub("", s or "")).strip()


SCHOOL_LINK_RE = re.compile(
    r'<a\s+[^>]*href\s*=\s*(["\'])(https?://.*?)\1[^>]*>(.*?)</a>', re.I | re.S)


def _add_links(rows: list[dict], seen: set[tuple[str, str]], html: str,
               province: str, year: int) -> None:
    for m in SCHOOL_LINK_RE.finditer(html):
        href, text = m.group(2).strip(), clean(m.group(3))
        host = urllib.parse.urlparse(href).hostname or ""
        if not text or len(text) < 3 or len(text) > 40 or "ncss.cn" in host:
            continue
        key = (text, href)
        if key in seen:
            continue
        seen.add(key)
        rows.append({
            "year": year, "province": province, "school": text, "url": href,
            "host": host,
            "edu_cn": host == "edu.cn" or host.endswith(".edu.cn"),
        })


def parse_index(html: str, year: int) -> list[dict]:
    """按省份分节解析专题页里的高校外链。

    2023 版：顶部是一次性列出 31 个省份的导航，下面是 31 个
    `<div class="school clearfix">` 数据块，按顺序与省份一一对应。
    2024 版：每省一个 `<div class="province" id="省名">`。
    ★ 不能按「最近一个省份锚文本」顺序赋值——导航锚文本全部排在
      数据块之前，会把全部链接错标成最后一个省（新疆）。
    """
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    marks = [(m.start(), m.group(1)) for m in
             re.finditer(r'<div\s+class="province"\s+id="([^"]+)"', html)]
    if marks:
        for i, (pos, prov) in enumerate(marks):
            end = marks[i + 1][0] if i + 1 < len(marks) else len(html)
            _add_links(rows, seen, html[pos:end], prov, year)
        return rows
    marks = [m.start() for m in re.finditer(r'<div\s+class="school clearfix">', html)]
    for i, pos in enumerate(marks):
        end = marks[i + 1] if i + 1 < len(marks) else len(html)
        prov = PROVINCES[i] if i < len(PROVINCES) else "未知"
        _add_links(rows, seen, html[pos:end], prov, year)
    return rows


def fetch(url: str, timeout: int = 25) -> tuple[int, str, str, bytes]:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(1_500_001)
        return r.status, r.headers.get("Content-Type", ""), r.url, data


def classify(rows: list[dict]) -> list[dict]:
    """挂接 school_id、在浙招生年份、官网自证状态、既有就业数据。"""
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    sys.path.insert(0, str(ROOT / "etl"))
    from charter_extract import build_matcher
    matcher = build_matcher(con)
    decisions = {}
    for r in con.execute("SELECT school_id,url,evidence FROM ref_school_website_decision"):
        decisions[r["school_id"]] = (r["url"] or "", r["evidence"] or "")
    for r in rows:
        sid, how = matcher(r["school"])
        r["school_id"] = sid or None
        r["match_how"] = how
        if not sid:
            r["in_zj_2026"] = False
            r["proof"] = "school_not_found"
            r["existing_years"] = []
            continue
        r["in_zj_2026"] = bool(con.execute(
            "SELECT 1 FROM core_program WHERE school_id=? AND year=2026 AND is_active=1 LIMIT 1",
            (sid,)).fetchone())
        if r["edu_cn"]:
            r["proof"] = "edu_cn"
        else:
            known_url, evidence = decisions.get(sid, ("", ""))
            hosts = {urllib.parse.urlparse(u).hostname or ""
                     for u in (known_url, *re.findall(r"https?://[^\s，,；;）)]+", evidence))}
            r["proof"] = "self_proof" if r["host"] in hosts and r["host"] else "needs_proof"
        r["existing_years"] = [x[0] for x in con.execute(
            "SELECT DISTINCT grad_year FROM ref_employment_metric WHERE school_id=?",
            (sid,))]
    con.close()
    return rows


def load() -> dict:
    if OUT.exists():
        return json.loads(OUT.read_text(encoding="utf-8"))
    return {"generated_at": None, "source": [BASE.format(year=y) for y in YEARS],
            "rows": []}


def save(data: dict) -> None:
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


def cmd_build() -> int:
    rows: list[dict] = []
    for y in YEARS:
        url = BASE.format(year=y)
        try:
            status, ctype, _, body = fetch(url)
        except Exception as e:  # noqa: BLE001
            print(f"FAIL {url}: {e}")
            return 1
        if status != 200:
            print(f"FAIL {url}: HTTP {status}")
            return 1
        html = body.decode("utf-8", "replace")
        part = parse_index(html, y)
        print(f"{y}: {len(part)} 条高校入口")
        rows.extend(part)
    rows = classify(rows)
    data = {"generated_at": datetime.now().isoformat(timespec="seconds"),
            "source": [BASE.format(year=y) for y in YEARS], "rows": rows}
    save(data)
    print(f"已写入 {OUT}：{len(rows)} 条")
    return 0


def probe_one(r: dict) -> dict:
    out = dict(r)
    try:
        status, ctype, final, body = fetch(r["url"])
    except urllib.error.HTTPError as e:
        out.update(status=e.code, reason=REASON_BY_CODE.get(e.code, f"http_{e.code}"),
                   checked_at=datetime.now().isoformat(timespec="seconds"))
        return out
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        msg = str(e).lower()
        reason = ("ssl_error" if "ssl" in msg or "certificate" in msg
                  else "timeout" if "timed out" or "timeout" in msg
                  else "network_error")
        out.update(status=0, reason=reason, error=str(e)[:180],
                   checked_at=datetime.now().isoformat(timespec="seconds"))
        return out
    text = body.decode("utf-8", "replace")
    pdfs: list[str] = []
    if "pdf" in ctype.lower():
        out.update(status=status, reason="direct_pdf", content_type=ctype,
                   final_url=final, pdf_count=1, pdf_urls=[final])
    elif status == 200:
        sys.path.insert(0, str(ROOT / "etl"))
        from employment_report_import import pdf_links
        pdfs = pdf_links(text, final)
        reason = ("captcha_gate" if CAPTCHA_RE.search(text)
                  else "has_pdf" if pdfs else "no_pdf_attachment")
        out.update(status=status, reason=reason, content_type=ctype,
                   final_url=final, pdf_count=len(pdfs), pdf_urls=pdfs[:20])
    else:
        out.update(status=status, reason=REASON_BY_CODE.get(status, f"http_{status}"),
                   final_url=final, content_type=ctype)
    out["checked_at"] = datetime.now().isoformat(timespec="seconds")
    return out


def cmd_probe(limit: int) -> int:
    data = load()
    if not data["rows"]:
        print("请先跑 build")
        return 1
    rows = data["rows"]
    todo = [i for i, r in enumerate(rows) if not r.get("checked_at")]
    if limit:
        todo = todo[:limit]
    for n, i in enumerate(todo, 1):
        r = probe_one(rows[i])
        rows[i] = r
        print(f"[{n}/{len(todo)}] {r['year']} {r['school']}: "
              f"{r.get('reason') or r.get('status')}")
        if n % 20 == 0:
            data["rows"] = rows
            save(data)
        time.sleep(0.15)
    data["rows"] = rows
    data["probed_at"] = datetime.now().isoformat(timespec="seconds")
    save(data)
    print(f"探测完成 {len(todo)} 条，累计 {sum(1 for r in rows if r.get('checked_at'))}/{len(rows)}")
    return 0


def cmd_report() -> int:
    data = load()
    rows = data["rows"]
    print("总计", len(rows), "已探测", sum(1 for r in rows if r.get("checked_at")))
    for key in ("year", "province", "proof", "in_zj_2026", "reason"):
        c = Counter(str(r.get(key)) for r in rows)
        print("\n", key, c.most_common(15))
    usable = [r for r in rows if r.get("reason") in ("has_pdf", "direct_pdf")
              and r.get("proof") in ("edu_cn", "self_proof") and r.get("in_zj_2026")]
    print("\n可用回源候选", len(usable))
    for r in usable[:25]:
        print(" ", r["year"], r["school"], r["host"], r["pdf_count"])
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("build", "probe", "report"))
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    return {"build": cmd_build,
            "probe": lambda: cmd_probe(args.limit),
            "report": cmd_report}[args.cmd]()


if __name__ == "__main__":
    raise SystemExit(main())
