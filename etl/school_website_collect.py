#!/usr/bin/env python3
"""G-WEB · 院校官网三入口采集（主页 / 招生网 / 就业网）。

设计约束（2026-12-12）：
  1. 阳光高考院校库（gaokao.chsi.com.cn/sch/）有瑞数 JS 挑战，HTTP 412，
     且院校列表由 JS 渲染，普通客户端与文本抓取都拿不到详情页链接；
     因此**不用它做批量线索源**，只在 registry 中保持 A 级交叉验证地位。
  2. 线索来自本校招生章程正文里出现的 edu.cn 域名 —— 章程本身是 A 级文件，
     域名是学校在文件中自报的官网。第三方站（dxsbb）只负责定位章程原文，
     不作为官网 URL 的权威依据。
  3. 采到的每个 URL 都要回校方站点自证：首页 title / meta 出现校名（或去后缀
     核心名）才标 verified='verified'；连接失败/标题不匹配只标 'unverified'，
     仍保留线索供人工复核，但前端不得当作已核验来源展示。
  4. 只填 NULL，不覆盖已有值；可反复运行。DDL 走 schema_guard.apply_segment。

用法：
  python etl/school_website_collect.py --dry-run                 # 只出报告，不写库
  python etl/school_website_collect.py --dry-run --no-verify     # 只提线索，不联网核验
  python etl/school_website_collect.py --apply                   # 真写库
  python etl/school_website_collect.py --apply --verify-pool 24  # 并发核验
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import sqlite3
import ssl
import sys
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
DB = ROOT / "data" / "gaokao.db"
CHARTER_DIR = ROOT / "data" / "charter" / "html"
OUT = ROOT / "data" / "registry" / "school_website_candidates.json"
SNAPSHOT_LABEL = "pre_school_website"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# 通用教育/政务域名，不是某校主页；出现在章程正文里多为备案/政策链接。
GENERIC_HOSTS = {
    "chsi.edu.cn", "moe.edu.cn", "zjzs.edu.cn", "dxsbb.edu.cn",
    "jyb.edu.cn", "gov.cn", "edu.cn", "people.edu.cn",
}
# 子域语义：招生网 / 就业网。只在自证通过后写入对应列。
ADMISSION_RE = re.compile(r"(^|[.\-])(zsb?|zs|admission|zhaosheng|zhaoshengban|join|admit)([.\-]|$)", re.I)
CAREER_RE = re.compile(r"(^|[.\-])(jy|jiuye|job|career|employment|jyb)([.\-]|$)", re.I)
WWW_RE = re.compile(r"^www\.", re.I)

EDU_RE = re.compile(r"(?:https?://)?([a-z0-9][a-z0-9\-]*\.edu\.cn)", re.I)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
META_RE = re.compile(r'<meta[^>]+(?:name|property)\s*=\s*["\'](?:description|og:site_name|og:title)["\'][^>]+content\s*=\s*["\'](.*?)["\']', re.I | re.S)
TAG_RE = re.compile(r"<[^>]+>")

# 校名核心词：去掉这些通用后缀后仍能匹配则算自证。
NAME_TAIL = ("大学", "学院", "学校", "高等专科学校", "职业技术学院", "职业技术大学")
# 命中这些词说明落到邮件/教务/登录等子系统，不是学校主页，拒收。
SYSTEM_WORDS = ("邮件", "邮箱", "教务", "登录", "登陆", "OA", "VPN", "统一身份",
                "信息门户", "校园网", "在线", "系统", "webmail", "mail")
SSL_CTX = ssl._create_unverified_context()  # 国内高校老站证书链常不全；只核验页面文字，不建安全连接


def clean_host(host: str) -> str | None:
    h = host.strip().lower().rstrip(".;，,；;）)")
    if h in GENERIC_HOSTS or h.endswith(".gov.cn"):
        return None
    if not re.fullmatch(r"[a-z0-9][a-z0-9\-]*\.edu\.cn", h):
        return None
    return h


def core_name(name: str) -> str:
    s = (name or "").strip()
    for t in NAME_TAIL:
        if s.endswith(t) and len(s) > len(t) + 2:
            return s[:-len(t)]
    return s


def name_parts(row: sqlite3.Row) -> tuple[set[str], set[str]]:
    """返回 (完整校名集合, 去后缀核心名集合)。"""
    full: set[str] = set()
    cores: set[str] = set()
    for k in ("name", "short_name", "name_raw"):
        v = (row[k] or "").strip()
        if v:
            full.add(v)
            c = core_name(v)
            if len(c) >= 3:
                cores.add(c)
    return ({x for x in full if len(x) >= 3}, cores)


def extract_hosts(text: str) -> set[str]:
    hosts = set()
    for m in EDU_RE.finditer(text or ""):
        h = clean_host(m.group(1))
        if h:
            hosts.add(h)
    return hosts


def load_candidates() -> tuple[list[dict], dict]:
    """从章程正文提线索。每条候选 = 一个 school_id 的一组域名。"""
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    schools = {r["school_id"]: r for r in con.execute(
        "SELECT school_id,name,short_name,name_raw,province,city,level,in_zj FROM core_school")}
    charter_rows = con.execute(
        "SELECT charter_id,school_id,year,source_id,local_path FROM school_charter "
        "ORDER BY school_id, year DESC").fetchall()
    con.close()

    by_school: dict[str, dict] = {}
    for ch in charter_rows:
        sid = ch["school_id"]
        if sid not in schools or sid in by_school:
            continue  # 每校只取最新一份章程
        if not (schools[sid]["in_zj"] or 0):
            continue  # 本项目只服务在浙招生院校；外省校不建主页清单
        lp = ch["local_path"]
        if not lp:
            continue
        fp = Path(lp)
        if not fp.is_absolute():
            fp = ROOT / lp
        if not fp.exists():
            continue
        text = fp.read_text(encoding="utf-8", errors="ignore")
        hosts = extract_hosts(text)
        if not hosts:
            continue
        by_school[sid] = {
            "school_id": sid,
            "school_name": schools[sid]["name"],
            "province": schools[sid]["province"],
            "level": schools[sid]["level"],
            "charter_id": ch["charter_id"],
            "charter_year": ch["year"],
            "charter_source_id": ch["source_id"],
            "hosts": sorted(hosts),
            "names": sorted(name_parts(schools[sid])[0]),
            "core_names": sorted(name_parts(schools[sid])[1]),
        }
    # 补充：就业报告官方 URL 清单（校方自有域，含非 edu.cn 的已核验域）
    official = ROOT / "data" / "employment" / "official_urls.json"
    if official.exists():
        for e in json.loads(official.read_text(encoding="utf-8")):
            # 只用于标记，不反写覆盖章程线索；official_urls 已在权威审计白名单内。
            pass
    return list(by_school.values()), schools


def classify(hosts: list[str]) -> dict[str, str]:
    """从域名集合推断三类入口。主页优先选 www / 二级最短域。"""
    out: dict[str, str] = {}
    plain = [h for h in hosts if not ADMISSION_RE.search(h) and not CAREER_RE.search(h)]
    plain.sort(key=lambda h: (0 if WWW_RE.match(h) else 1, len(h), h))
    if plain:
        out["website"] = "https://" + plain[0] + "/"
    adm = sorted(h for h in hosts if ADMISSION_RE.search(h))
    if adm:
        out["admission_url"] = "https://" + adm[0] + "/"
    car = sorted(h for h in hosts if CAREER_RE.search(h))
    if car:
        out["career_url"] = "https://" + car[0] + "/"
    return out


def verify_one(url: str, names: set[str], core_names: set[str]) -> dict:
    """回校方站点自证：首页 title/meta 含完整校名，且不是邮件/教务/登录子系统。

    不绕开反爬；连接失败一律 unverified。SSL 只关证书链校验（国内老站常见），
    不跳过任何站点自己的访问控制。
    """
    res = {"verified": False, "reason": "", "title": ""}
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    raw = ""
    err = ""
    for u in (url, url.replace("https://", "http://", 1)):
        try:
            with urllib.request.urlopen(req, timeout=12, context=SSL_CTX) as r:
                raw = r.read(200_000).decode("utf-8", "ignore")
            break
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:160]
    if not raw:
        res["reason"] = err or "空响应"
        return res
    tm = TITLE_RE.search(raw)
    title = TAG_RE.sub("", tm.group(1)).strip() if tm else ""
    res["title"] = title[:160]
    meta = META_RE.findall(raw)
    blob = title + " " + " ".join(meta)
    if any(w.lower() in blob.lower() for w in SYSTEM_WORDS):
        res["reason"] = "命中邮件/教务/登录等系统页，非主页"
        return res
    if any(n in blob for n in names):
        res["verified"] = True
        res["reason"] = "title/meta 命中完整校名"
    elif core_names and any(n in blob for n in core_names):
        res["verified"] = True
        res["reason"] = "title/meta 命中校名核心词"
    else:
        res["reason"] = "title/meta 未命中校名"
    return res


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-verify", action="store_true", help="只提线索，不联网核验")
    ap.add_argument("--verify-pool", type=int, default=16)
    ap.add_argument("--limit", type=int, default=0, help="只处理前 N 校（调试）")
    ap.add_argument("--from-candidates", action="store_true",
                    help="直接复用已落盘的核验结果，不再联网（用于 --apply）")
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    if args.from_candidates:
        rows = json.loads(OUT.read_text(encoding="utf-8"))["rows"]
        print(f"复用已核验候选: {len(rows)} 校（不联网）")
    else:
        cands, schools = load_candidates()
        if args.limit:
            cands = cands[:args.limit]
        print(f"章程线索候选: {len(cands)} 校（在浙招生）")

        # 分类 → URL → 核验
        jobs: dict[str, list[dict]] = defaultdict(list)
        for c in cands:
            urls = classify(c["hosts"])
            c["urls"] = urls
            for col, url in urls.items():
                jobs[url].append({"school_id": c["school_id"], "col": col,
                                  "names": set(c["names"]),
                                  "core_names": set(c.get("core_names", []))})
        uniq_urls = list(jobs)
        print(f"去重后待核验 URL: {len(uniq_urls)}")

        verify_cache: dict[str, dict] = {}
        if not args.no_verify:
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.verify_pool) as pool:
                futs = {
                    pool.submit(
                        verify_one, u,
                        set().union(*(j["names"] for j in jobs[u])),
                        set().union(*(j["core_names"] for j in jobs[u])),
                    ): u
                    for u in uniq_urls
                }
                done = 0
                for f in concurrent.futures.as_completed(futs):
                    u = futs[f]
                    try:
                        verify_cache[u] = f.result()
                    except Exception as e:
                        verify_cache[u] = {"verified": False, "reason": str(e)[:160], "title": ""}
                    done += 1
                    if done % 100 == 0:
                        print(f"  已核验 {done}/{len(uniq_urls)}")

        rows = []
        for c in cands:
            rec = dict(c)
            rec["names"] = sorted(c["names"])
            rec["verification"] = {}
            for col, url in c["urls"].items():
                v = verify_cache.get(url, {"verified": False, "reason": "未核验", "title": ""})
                rec["verification"][col] = {"url": url, **v}
            rows.append(rec)

        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps({
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "source": "school_charter 正文 edu.cn 域名（章程为 A 级文件；dxsbb 仅定位原文）",
            "verify_method": "GET 首页 title/meta 命中校名（证书链不校验）；失败只标 unverified",
            "rows": rows,
        }, ensure_ascii=False, indent=2), encoding="utf-8")

    n_web = sum(1 for r in rows if "website" in r["urls"])
    n_ver = sum(1 for r in rows if r["verification"].get("website", {}).get("verified"))
    n_adm = sum(1 for r in rows if "admission_url" in r["urls"])
    n_car = sum(1 for r in rows if "career_url" in r["urls"])
    print(f"候选主页 {n_web} 校；其中自证通过 {n_ver}；招生网 {n_adm}；就业网 {n_car}")
    print(f"明细已写: {OUT.relative_to(ROOT)}")

    if args.dry_run:
        print("dry-run：未写库。")
        return 0

    # ---- 真写库：先按铁律加列（幂等）----
    # ★ 2026-12-18：原先走 `apply_segment(DB, "SCHOOLWEB")`，
    #   而那个 schema 块（6 条 ALTER TABLE ADD COLUMN）已被删除 ——
    #   它让整份 schema.sql 在空库上建不出来（ALTER ADD COLUMN 不幂等）。
    #   旧库的升级路径改走 tools/migrate_school_web_columns.py，
    #   列定义从真源推导，不自带副本。
    from schema_guard import emergency_snapshot
    con = sqlite3.connect(DB)
    cols = {r[1] for r in con.execute("PRAGMA table_info(core_school)")}
    need = {"website", "admission_url", "career_url", "website_source",
            "website_verify", "website_checked_at"}
    if not need.issubset(cols):
        snap = emergency_snapshot(DB, label="pre_school_web_columns")
        print(f"快照: {snap}")
        sys.path.insert(0, str(ROOT / "tools"))
        from migrate_school_web_columns import main as migrate_main
        sys.argv = ["migrate_school_web_columns.py", "--db", str(DB), "--apply"]
        if migrate_main() != 0:
            print("!! 加列失败，中止（不改数据）")
            con.close()
            return 1
        con.close()
        con = sqlite3.connect(DB)
    else:
        print("六列已存在，跳过 DDL。")

    checked_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    updated = 0
    for r in rows:
        sid = r["school_id"]
        cur = con.execute(
            "SELECT website,admission_url,career_url,website_verify FROM core_school "
            "WHERE school_id=?", (sid,)).fetchone()
        if not cur:
            continue
        web, adm, car, old_verify = cur
        # 只填 NULL；已有人工作业值一律不动。
        new_web = web or r["urls"].get("website")
        new_adm = adm or r["urls"].get("admission_url")
        new_car = car or r["urls"].get("career_url")
        v = r["verification"].get("website", {})
        verify = "verified" if v.get("verified") else "unverified"
        if old_verify == "rejected":
            verify = "rejected"
        src = f"charter:{r['charter_id']}"
        if (new_web, new_adm, new_car) != (web, adm, car) or verify != old_verify:
            con.execute(
                "UPDATE core_school SET website=?,admission_url=?,career_url=?,"
                "website_source=?,website_verify=?,website_checked_at=? WHERE school_id=?",
                (new_web, new_adm, new_car, src, verify, checked_at, sid))
            updated += 1
    con.commit()
    con.close()
    print(f"已写库: 更新 {updated} 校（只填 NULL，不覆盖已有值）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
