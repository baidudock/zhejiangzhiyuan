#!/usr/bin/env python3
"""G-WEB 第二步：从校方主页导航抓「本科招生网 / 就业网」入口。

输入：core_school.website（第一步已采，全部 *.edu.cn）
输出：core_school.admission_url / career_url（只填 NULL，不覆盖）

判据（宁缺勿滥）：
  - 锚文本必须精确命中本科招生/就业词；研究生、博士生、留学生、继续教育、
    成人教育、出国项目一律排除 —— 这些不服务浙江高考志愿场景。
  - 目标域名必须是 *.edu.cn 或 authority_sources.csv 中已登记的校方自有域；
    jysd.com 等第三方平台、dxsbb/eol/huaue 等线索站一律拒收。
  - 同主域子域（zsw.xxx.edu.cn 对 xxx.edu.cn）按域名自证；跨域链接必须回源
    title 命中校名才采信。两者都不成立只留候选，不写库。

用法：
  python etl/school_nav_collect.py --dry-run --verify-pool 24
  python etl/school_nav_collect.py --apply --from-candidates
"""
from __future__ import annotations

import argparse
import concurrent.futures
import csv
import json
import re
import sqlite3
import ssl
import sys
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
OUT = ROOT / "data" / "registry" / "school_nav_candidates.json"
REGISTRY = ROOT / "data" / "registry" / "authority_sources.csv"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
SSL_CTX = ssl._create_unverified_context()

A_RE = re.compile(r'<a\b[^>]*href\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
TAG_RE = re.compile(r"<[^>]+>")
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)

ADMISSION_HIT = re.compile(
    r"(本科生?招生|普通本科招生|高考招生|本专科招生|招生网|招生资讯网|招生信息网|本科招生网)", re.I)
CAREER_HIT = re.compile(
    r"(本科生?就业|毕业生就业|学生就业|就业网|就业信息网|就业创业|就业指导)", re.I)
EXCLUDE = re.compile(
    r"(研究生|硕士|博士|留学生|国际|继续教育|成人|网络教育|自考|进修|培训|出国|境外|"
    r"招生简章|招生政策|招生问答|咨询周|专业介绍|校友)", re.I)
# 「招生就业」栏目页：很多学校主页不直接给就业网，要进栏目页才有。
HUB_HIT = re.compile(
    r"^(招生就业|招生与就业|招生就业处|就业创业|就业创业服务|就业指导|就业服务|"
    r"学生就业|就业信息|就业工作|招生就业信息网|招生就业指导处)$", re.I)


def load_school_domains() -> dict:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    out = {}
    for r in con.execute(
        "SELECT school_id,name,short_name,name_raw,website,admission_url,career_url "
        "FROM core_school WHERE website IS NOT NULL "
        "AND (admission_url IS NULL OR career_url IS NULL)"
    ):
        out[r["school_id"]] = dict(r)
    con.close()
    return out


def allowed_school_domains() -> set[str]:
    """只取已登记的校方自有非 edu.cn 域，不取 jysd/第三方。"""
    out = set()
    with REGISTRY.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            if row["source_id"] == "AUTH-SCHOOL-ALT-001":
                for p in row["host_or_url_pattern"].split(";"):
                    p = p.strip().lower()
                    if p:
                        out.add(p[2:] if p.startswith("*.") else p)
    return out


def reg_domain(host: str) -> str:
    """取可比较的主域：www.bjtu.edu.cn → bjtu.edu.cn；zsw.bjtu.edu.cn → bjtu.edu.cn。"""
    parts = [p for p in host.lower().split(".") if p]
    if len(parts) >= 3 and parts[-2] in ("edu", "com", "net", "org", "gov"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host.lower()


def host_ok(host: str, school_alt: set[str]) -> bool:
    h = host.lower().rstrip(".")
    if h.endswith(".edu.cn"):
        return True
    return any(h == d or h.endswith("." + d) for d in school_alt)


def parse_links(html: str, base: str, school_alt: set[str]) -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = {"admission_url": [], "career_url": []}
    base_host = urllib.parse.urlparse(base).hostname or ""
    base_reg = reg_domain(base_host)
    for m in A_RE.finditer(html or ""):
        text = TAG_RE.sub("", m.group(2)).strip()
        text = re.sub(r"\s+", "", text)
        if not text or len(text) > 30 or EXCLUDE.search(text):
            continue
        col = None
        if ADMISSION_HIT.search(text):
            col = "admission_url"
        elif CAREER_HIT.search(text):
            col = "career_url"
        if not col:
            continue
        href = m.group(1).strip()
        if not href or href.startswith(("javascript:", "mailto:", "#")):
            continue
        url = urllib.parse.urljoin(base, href)
        p = urllib.parse.urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            continue
        if not host_ok(p.hostname, school_alt):
            continue
        canonical = f"{p.scheme}://{p.hostname}{p.path or '/'}"
        if p.query and len(p.query) < 60:
            canonical += "?" + p.query
        same = reg_domain(p.hostname) == base_reg
        found[col].append({
            "url": canonical[:300],
            "anchor": text[:40],
            "host": p.hostname.lower(),
            "same_domain": same,
        })
    # 去重：同 URL 只留第一次；每列最多保留 8 个候选，优先同主域。
    out = {}
    for col, items in found.items():
        seen = set()
        uniq = []
        for x in items:
            if x["url"] in seen:
                continue
            seen.add(x["url"])
            uniq.append(x)
        uniq.sort(key=lambda x: (not x["same_domain"], len(x["url"]), x["url"]))
        out[col] = uniq[:8]
    return out


def parse_hubs(html: str, base: str) -> list[str]:
    """从主页找「招生就业」栏目页 URL（只跟同主域，避免跨站联盟）。"""
    base_host = urllib.parse.urlparse(base).hostname or ""
    base_reg = reg_domain(base_host)
    out = []
    for m in A_RE.finditer(html or ""):
        text = re.sub(r"\s+", "", TAG_RE.sub("", m.group(2)).strip())
        if not HUB_HIT.match(text):
            continue
        href = m.group(1).strip()
        if not href or href.startswith(("javascript:", "mailto:", "#")):
            continue
        url = urllib.parse.urljoin(base, href)
        p = urllib.parse.urlparse(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            continue
        if reg_domain(p.hostname) != base_reg:
            continue
        if url not in out:
            out.append(url)
    return out[:2]


def fetch(url: str, timeout: int = 12) -> tuple[str, str]:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
            return r.read(250_000).decode("utf-8", "ignore"), ""
    except Exception as e:
        return "", f"{type(e).__name__}: {e}"[:140]


def verify_cross(url: str, names: set[str]) -> dict:
    raw, err = fetch(url)
    if not raw:
        return {"ok": False, "reason": err or "空响应"}
    tm = TITLE_RE.search(raw)
    title = re.sub(r"<[^>]+>", "", tm.group(1)).strip()[:120] if tm else ""
    if any(n in title for n in names):
        return {"ok": True, "reason": "跨域链接 title 命中校名", "title": title}
    return {"ok": False, "reason": "跨域 title 未命中校名", "title": title}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--from-candidates", action="store_true")
    ap.add_argument("--verify-pool", type=int, default=24)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--deep", action="store_true",
                    help="缺列时进「招生就业」栏目页再抓一层（同主域）")
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    if args.from_candidates:
        rows = json.loads(OUT.read_text(encoding="utf-8"))["rows"]
        print(f"复用已抓取候选: {len(rows)} 校")
    else:
        schools = load_school_domains()
        if args.limit:
            schools = dict(list(schools.items())[:args.limit])
        alt = allowed_school_domains()
        print(f"待扫主页: {len(schools)} 校；校方自有域白名单: {sorted(alt)}")

        def work(item):
            sid, s = item
            html, err = fetch(s["website"])
            if not html:
                return {"school_id": sid, "school_name": s["name"],
                        "website": s["website"], "error": err, "links": {}}
            links = parse_links(html, s["website"], alt)
            # 缺哪列就进「招生就业」栏目页再抓一层（同主域，最多 2 页）
            hubs = []
            if args.deep and (not links.get("admission_url") or not links.get("career_url")):
                for hub in parse_hubs(html, s["website"]):
                    hubs.append(hub)
                    h2, _e = fetch(hub)
                    if not h2:
                        continue
                    more = parse_links(h2, hub, alt)
                    for col, items in more.items():
                        have = {x["url"] for x in links.get(col, [])}
                        links.setdefault(col, [])
                        links[col].extend(x for x in items if x["url"] not in have)
            names = {x for k in ("name", "short_name", "name_raw")
                     if (x := (s.get(k) or "").strip()) and len(x) >= 3}
            return {"school_id": sid, "school_name": s["name"],
                    "website": s["website"], "hubs": hubs,
                    "names": sorted(names), "links": links}

        rows = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.verify_pool) as pool:
            futs = [pool.submit(work, x) for x in schools.items()]
            done = 0
            for f in concurrent.futures.as_completed(futs):
                rows.append(f.result())
                done += 1
                if done % 100 == 0:
                    print(f"  已扫 {done}/{len(schools)}")

        # 跨域链接回源自证
        cross: dict[str, set[str]] = {}
        for r in rows:
            for col, items in r["links"].items():
                for it in items:
                    if not it["same_domain"]:
                        cross.setdefault(it["url"], set()).update(r.get("names", []))
        print(f"跨域链接待回源核验: {len(cross)}")
        verdict: dict[str, dict] = {}
        if cross:
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.verify_pool) as pool:
                futs = {pool.submit(verify_cross, u, ns): u for u, ns in cross.items()}
                for f in concurrent.futures.as_completed(futs):
                    u = futs[f]
                    try:
                        verdict[u] = f.result()
                    except Exception as e:
                        verdict[u] = {"ok": False, "reason": str(e)[:140]}
        for r in rows:
            for col, items in r["links"].items():
                for it in items:
                    if it["same_domain"]:
                        it["status"] = "verified_domain"
                    else:
                        v = verdict.get(it["url"], {"ok": False, "reason": "未核验"})
                        it["status"] = "verified_site" if v.get("ok") else "unverified"
                        it["verify"] = v.get("reason", "")

        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps({
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "source": "校方主页导航 <a>；只收 *.edu.cn / 已登记校方自有域",
            "rule": "本科招生/就业锚文本精确命中；排除研究生/留学生/继续教育；"
                    "同主域子域按域名自证，跨域回源 title 核验",
            "rows": rows,
        }, ensure_ascii=False, indent=2), encoding="utf-8")

    for col in ("admission_url", "career_url"):
        n = sum(1 for r in rows for it in r["links"].get(col, [])
                if it.get("status", "").startswith("verified"))
        print(f"{col}: {n} 条已核验链接")

    if args.dry_run:
        print("dry-run：未写库。")
        return 0

    con = sqlite3.connect(DB)
    updated_a = updated_c = 0
    for r in rows:
        sid = r["school_id"]
        cur = con.execute(
            "SELECT admission_url,career_url FROM core_school WHERE school_id=?",
            (sid,)).fetchone()
        if not cur:
            continue
        adm, car = cur
        pick = {}
        for col, key in (("admission_url", "admission_url"), ("career_url", "career_url")):
            good = [x for x in r["links"].get(key, [])
                    if x.get("status", "").startswith("verified")]
            if good:
                pick[col] = good[0]["url"]
        new_adm = adm or pick.get("admission_url")
        new_car = car or pick.get("career_url")
        if new_adm != adm or new_car != car:
            con.execute(
                "UPDATE core_school SET admission_url=?,career_url=? WHERE school_id=?",
                (new_adm, new_car, sid))
            if new_adm != adm:
                updated_a += 1
            if new_car != car:
                updated_c += 1
    con.commit()
    con.close()
    print(f"已写库: 招生网 {updated_a} 校、就业网 {updated_c} 校（只填 NULL）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
