#!/usr/bin/env python3
"""官方更新定期巡检：新一届就业报告 + 年度公告（方案 A：绝不自动写业务库）。

方案 A 边界（用户 2026-12-28 拍板）：
  发现 → 入队 → 过闸 → 干跑 → 待拍板清单。
  写库必须由人工按「快照 → dry-run → --apply → 读回验收」另行拍板。

线 A（report）：新一届就业质量报告
  - 只从项目已登记的官方发现索引与官方原件清单汇总报告线索，不泛搜全网；
  - 按 (规范校名, 届次) 与 (ref_employment_metric 已有校级指标) 去重；
  - 只收 A 级官方原件（edu.cn 或 authority_sources.csv 已登记校方自有域），
    第三方转载只用于发现、不入队；不重抓 status 中已有的旧死链；
  - 向 employment_report_status.json 追加 discovered 行（写前备份），
    复用 employment_discovered_extract.py 过闸、employment_metric_upsert.py 干跑；
  - 产出待拍板清单 update_monitor_pending.json，db_writes 恒为 0。

线 B（notice）：年度公告 / 年度发布
  - 种子只用 zjzs_source_ledger.json 中已实测的考试院入口页，不猜 URL；
  - 记录标题、发布日期、适用年度（含判定依据）、原文 URL、正文 SHA-256；
  - 同 URL 指纹变化记 changed，新 URL 记 new，其余记 seen；
  - 只做映射提示（对应哪张表），绝不自动改既有规则或写库。

运行台账（append-only）：data/research/update_monitor_runs.json
界面数据层只读：data/research/update_monitor_pending.json、
                 data/research/official_notice_ledger.json、update_monitor_runs.json

用法：
  /c/Python314/python.exe tools/official_update_monitor.py --dry-run
  /c/Python314/python.exe tools/official_update_monitor.py --enqueue --line all
"""
from __future__ import annotations

import argparse
import hashlib
import html as html_mod
import json
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
EMP = DATA / "employment"
RESEARCH = DATA / "research"
DB = DATA / "gaokao.db"
STATUS = EMP / "employment_report_status.json"
CANDS = EMP / "employment_report_candidates.json"
REGISTRY = DATA / "registry" / "authority_sources.csv"
ZJZS_LEDGER = DATA / "registry" / "zjzs_source_ledger.json"
RUNS = RESEARCH / "update_monitor_runs.json"
PENDING = RESEARCH / "update_monitor_pending.json"
NOTICE_LEDGER = RESEARCH / "official_notice_ledger.json"

sys.path.insert(0, str(ROOT / "etl"))
import school_alias_index as alias_mod  # noqa: E402
from xxgk_employment_ingest import link_score  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
THIRD_PARTY_HOSTS = (
    "huaue.com", "eol.cn", "zizzs.com", "baijiahao.baidu.com", "sohu.com",
    "gaokaoq.com", "gaokaozhitongche.com", "wenku.baidu.com",
    "mp.weixin.qq.com", "shanghairanking.cn", "cuaa.net", "chinaxy.com",
)
ART_RE = re.compile(r'href=["\']([^"\']*?/art/(\d{4})/\d{1,2}/\d{1,2}/art_\d+_\d+\.html)["\']', re.I)
A_TAG_RE = re.compile(r'<a\s[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', re.I | re.S)
TAG_RE = re.compile(r"<[^>]+>")
YEAR_TITLE_RE = re.compile(r"(20\d{2})\s*届|(20\d{2})\s*年")
PUB_DATE_RE = re.compile(r"(20\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})")
REPORT_KW = ("就业质量", "毕业生就业", "毕业去向", "就业年度报告", "就业质量年度报告")
REPORT_TITLE_EXCLUDE = ("招标", "采购", "询价", "比选", "中标", "竞争性磋商",
                        "谈判公告", "服务项目", "征集", "会议通知", "公示")
NOTICE_CATEGORY = (
    ("三位一体", "三位一体"), ("招生计划", "招生计划"), ("选考科目", "选考要求"),
    ("投档分数线", "投档线"), ("一分一段", "一分一段"), ("批次线", "批次线"),
    ("志愿填报", "志愿填报"), ("招生章程", "招生章程"), ("政策问答", "政策问答"),
    ("报名", "报名考试"), ("高考", "高考综合"), ("录取", "录取规则"),
)
CATEGORY_TABLE = {
    "投档线": "admit_record", "一分一段": "admit_score_rank",
    "批次线": "admit_control_line", "招生计划": "core_plan（按年度核对，禁跨年覆盖）",
    "选考要求": "core_subject_req（按年度核对，禁跨年覆盖）",
    "招生章程": "school_charter（须按校核对）",
}


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def norm_url(u: str | None) -> str:
    if not u:
        return ""
    s = u.strip().split("#")[0]
    return s


def host_of(u: str) -> str:
    return (urllib.parse.urlparse(u or "").hostname or "").lower()


def fetch_text(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(8 * 1024 * 1024)
    for enc in ("utf-8", "gb18030", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "ignore")


def clean_text(html: str) -> str:
    s = TAG_RE.sub(" ", html)
    s = html_mod.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def official_school_hosts() -> set[str]:
    """来自权威源台账的 A 级/条件级校方自有域，不猜域名。"""
    out: set[str] = set()
    if not REGISTRY.exists():
        return out
    import csv
    with REGISTRY.open(encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if r.get("authority_level") not in ("A", "B+", "B"):
                continue
            if r.get("allowed_in_engines") == "no":
                continue
            for part in re.split(r"[;,\s]+", r.get("host_or_url_pattern") or ""):
                part = part.strip().lower()
                if part and not part.startswith("http") and "/" not in part and "*" not in part:
                    out.add(part)
    return out


def is_official_report_url(u: str, extra_hosts: set[str]) -> bool:
    h = host_of(u)
    if not h or any(k in h for k in THIRD_PARTY_HOSTS):
        return False
    return h.endswith(".edu.cn") or any(h == d or h.endswith("." + d) for d in extra_hosts)


def build_school_index() -> tuple[dict[str, str], dict[str, str]]:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT school_id, name, name_raw, short_name, merged_into FROM core_school").fetchall()
    name2id = alias_mod.build_school_name_index(con)
    con.close()
    id2name: dict[str, str] = {}
    for r in rows:
        id2name[r["school_id"]] = r["name"]
    return name2id, id2name


def existing_metric_pairs() -> set[tuple[str, int]]:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    try:
        return {(r[0], r[1]) for r in con.execute(
            "SELECT DISTINCT school_id, grad_year FROM ref_employment_metric")}
    finally:
        con.close()


def extract_grad_year(title: str, fallback: Any = None) -> int | None:
    m = re.search(r"(20\d{2})\s*届", title or "")
    if m:
        return int(m.group(1))
    m = YEAR_TITLE_RE.search(title or "")
    if m:
        return int(m.group(1) or m.group(2))
    if isinstance(fallback, int) and 2010 <= fallback <= 2035:
        return fallback
    return None


def collect_report_candidates(name2id: dict[str, str], id2name: dict[str, str],
                              min_year: int = 0) -> dict[str, Any]:
    """只汇总项目已登记的官方发现索引，不联网抓站。"""
    sources = [
        EMP / "xxgk_discovery_index.json",
        EMP / "xxgk_second_hop_index.json",
    ]
    raw: list[dict[str, Any]] = []
    for p in sources:
        d = load_json(p, {}) or {}
        for r in d.get("rows", []):
            for x in r.get("reports", []):
                raw.append({"school": r.get("school"), "school_id": r.get("school_id"),
                            **x, "via": p.name})
    for p in (EMP / "employment_report_index.json", EMP / "official_urls.json"):
        d = load_json(p, []) or []
        for x in d:
            raw.append({"school": x.get("school"), "title": x.get("title") or "",
                        "url": x.get("url"), "grad_year": x.get("grad_year"),
                        "is_pdf": str(x.get("url") or "").lower().endswith(".pdf"),
                        "via": p.name})

    extra_hosts = official_school_hosts()
    statuses = load_json(STATUS, []) or []
    status_urls = set()
    queued_pairs = set()
    for s in statuses:
        for k in ("official_url", "pdf_url", "index_url"):
            if s.get(k):
                status_urls.add(norm_url(s[k]))
        sid = name2id.get((s.get("school") or "").strip())
        if sid and s.get("grad_year"):
            queued_pairs.add((sid, s.get("grad_year")))
    have_metric = existing_metric_pairs()

    groups: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    skipped = Counter()
    for x in raw:
        school = (x.get("school") or "").strip()
        sid = name2id.get(school) or x.get("school_id")
        title = x.get("title") or ""
        gy = extract_grad_year(title, x.get("grad_year"))
        u = norm_url(x.get("url"))
        if not sid or not gy or not u:
            skipped["缺校名/届次/URL"] += 1
            continue
        if not x.get("school_level", True) and "就业质量" not in title:
            skipped["非校级报告"] += 1
            continue
        if any(k in title for k in REPORT_TITLE_EXCLUDE) or "报告" not in title:
            skipped["非就业报告标题（含招标/通知）"] += 1
            continue
        if not any(k in title for k in REPORT_KW) and not u.lower().endswith(".pdf"):
            skipped["非就业报告标题"] += 1
            continue
        if not is_official_report_url(u, extra_hosts):
            skipped["非官方原件域"] += 1
            continue
        if u in status_urls:
            skipped["status已有同URL（不重抓旧链）"] += 1
            continue
        if min_year and gy < min_year:
            skipped["早于本轮目标届次"] += 1
            continue
        if (sid, gy) in have_metric:
            skipped["已有校级指标"] += 1
            continue
        if (sid, gy) in queued_pairs:
            skipped["status已有同校同届（失败终态归周一监控）"] += 1
            continue
        groups[(sid, gy)].append({
            "school_id": sid, "school": school or id2name.get(sid, ""),
            "grad_year": gy, "title": title[:140] or f"{school}{gy}届就业质量报告",
            "url": u, "is_pdf": bool(x.get("is_pdf")),
            "host": host_of(u), "via": x.get("via"),
            "xxgk_url": x.get("drill_url") or x.get("xxgk_url") or x.get("proof"),
            "score": link_score(x),
        })

    targets = []
    for (sid, gy), items in sorted(groups.items()):
        best = sorted(items, key=lambda z: (-z["score"], -len(z["title"]), z["url"]))[0]
        targets.append(best)
    return {"targets": targets, "skipped": dict(skipped),
            "source_files": [p.name for p in sources] +
                            ["employment_report_index.json", "official_urls.json"],
            "extra_official_hosts": len(extra_hosts)}


def pick_python() -> str:
    for exe in (sys.executable, r"C:\Python314\python.exe"):
        if Path(exe).exists():
            try:
                if subprocess.run([exe, "-c", "import fitz"], capture_output=True,
                                  timeout=30).returncode == 0:
                    return exe
            except Exception:  # noqa: BLE001
                continue
    return sys.executable


def run_cmd(cmd: list[str], timeout: int = 1200) -> tuple[int, str]:
    p = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def step_report(enqueue: bool, limit: int, delay: float, min_year: int) -> dict[str, Any]:
    name2id, id2name = build_school_index()
    disc = collect_report_candidates(name2id, id2name, min_year=min_year)
    targets = disc["targets"][:limit] if limit else disc["targets"]
    result: dict[str, Any] = {
        "line": "report", "discovered_targets": len(targets),
        "skipped": disc["skipped"], "enqueued": 0, "extracted_kept": 0,
        "extracted_dropped": 0, "dryrun_to_insert": 0, "conflicts": 0,
        "pending": [], "errors": [],
    }
    if not targets:
        return result
    if not enqueue:
        result["preview"] = targets[:20]
        return result

    statuses = load_json(STATUS, []) or []
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = STATUS.with_name(f"employment_report_status.json.bak_monitor_{stamp}")
    bak.write_text(STATUS.read_text(encoding="utf-8"), encoding="utf-8")
    fresh_urls = set()
    for x in targets:
        statuses.append({
            "school": x["school"], "title": x["title"],
            "grad_year": x["grad_year"], "status": "discovered",
            "source_type": "official_update_monitor",
            "official_url": x["url"],
            "pdf_url": x["url"] if x["is_pdf"] else None,
            "index_url": x.get("xxgk_url") or x["url"],
            "found_by": "official_update_monitor.py",
            "dedup_note": "官方更新定期巡检发现的新一届/新增校原件，待抽取过闸",
        })
        fresh_urls.add(x["url"])
    STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=1), encoding="utf-8")
    result["enqueued"] = len(targets)
    result["status_backup"] = bak.name

    py = pick_python()
    schools = sorted({x["school"] for x in targets if x.get("school")})
    if schools:
        rc, out = run_cmd([py, str(ROOT / "etl" / "employment_discovered_extract.py"),
                           "--apply", "--school", ",".join(schools),
                           "--delay", str(delay), "--skip-ocr"])
        if rc != 0:
            result["errors"].append("extract rc=" + str(rc) + ": " + out[-400:])
        statuses = load_json(STATUS, []) or []
        fresh_rows = [s for s in statuses
                      if s.get("found_by") == "official_update_monitor.py"
                      and norm_url(s.get("official_url")) in fresh_urls]
        result["extracted_kept"] = sum(int(s.get("gate_kept") or 0) for s in fresh_rows)
        result["extracted_dropped"] = sum(int(s.get("gate_dropped") or 0) for s in fresh_rows)
        blocked_by_url: dict[str, set[tuple]] = {}
        for s in fresh_rows:
            u = norm_url(s.get("pdf_url") or s.get("official_url"))
            for d in s.get("gate_detail") or []:
                blocked_by_url.setdefault(u, set()).add((d.get("metric"), d.get("value")))
                # 口径闸门拒收但候选层可能残留同值（例如另一句没写「初次」），
                # 必须把拒收证据一起呈现，避免界面误报为「可入库待拍板」。
                if "非年终" in (d.get("why") or "") or "初次" in (d.get("why") or ""):
                    result["pending"].append({
                        "line": "report", "school": s.get("school"),
                        "grad_year": s.get("grad_year"),
                        "metric_code": d.get("metric"), "value": d.get("value"),
                        "state": "gate_rejected", "reason": d.get("why"),
                        "evidence": d.get("snippet") or "",
                        "source_title": s.get("title") or "",
                        "source_url": u,
                    })
            if s.get("status") in ("no_pdf_link", "pdf_error", "image_pdf", "captcha_gate"):
                result["pending"].append({
                    "line": "report", "school": s.get("school"),
                    "grad_year": s.get("grad_year"), "state": "gate_rejected",
                    "reason": s.get("status") + ((" / " + str(s.get("error"))[:120])
                                                if s.get("error") else ""),
                    "source_title": s.get("title") or "",
                    "source_url": norm_url(s.get("official_url")),
                })

        cands = load_json(CANDS, []) or []
        # 干跑候选必须与口径闸门一致：凡被 gate_detail 拒收的 (指标, 值) 一律剔除，
        # 绝不出现「闸门已拒却出现在待拍板可增清单」的自相矛盾。
        sel = [c for c in cands
               if norm_url(c.get("source_url")) in fresh_urls
               and (c.get("metric_code"), c.get("value"))
               not in blocked_by_url.get(norm_url(c.get("source_url")), set())]
        if sel:
            tmp = RESEARCH / "update_monitor_candidates.json"
            dry = RESEARCH / "update_monitor_upsert_dryrun.json"
            tmp.write_text(json.dumps(sel, ensure_ascii=False, indent=1), encoding="utf-8")
            rc2, out2 = run_cmd([py, str(ROOT / "etl" / "employment_metric_upsert.py"),
                                 "--candidates", str(tmp), "--report", str(dry)])
            if rc2 != 0:
                result["errors"].append("upsert dry-run rc=" + str(rc2) + ": " + out2[-400:])
            rep = load_json(dry, {}) or {}
            result["dryrun_to_insert"] = len(rep.get("to_insert", []))
            result["conflicts"] = len(rep.get("conflicts", []))
            for row in rep.get("to_insert", []):
                result["pending"].append({
                    "line": "report", "school": row.get("school") or row.get("school_name"),
                    "grad_year": row.get("grad_year"),
                    "metric_code": row.get("metric_code"), "value": row.get("value"),
                    "unit": row.get("unit"), "state": "dryrun_to_insert",
                    "source_title": row.get("source_title") or "",
                    "source_url": norm_url(row.get("source_url")),
                    "action": "需人工拍板：快照 → dry-run → --apply → 读回验收",
                })
            for row in rep.get("conflicts", []):
                result["pending"].append({
                    "line": "report", "school": row.get("school"),
                    "grad_year": row.get("grad_year"), "state": "conflict",
                    "reason": "同源/异源值冲突，不采信任何一方",
                    "source_url": norm_url(row.get("source_url")),
                })
    return result


def notice_seeds() -> list[dict[str, str]]:
    d = load_json(ZJZS_LEDGER, {}) or {}
    out = []
    for r in d.get("records", []):
        u = norm_url(r.get("article_url"))
        if r.get("kind") == "入口页" and u.startswith("https://www.zjzs.net/"):
            out.append({"source_id": r.get("source_id"), "title": r.get("title"), "url": u})
    return out


def classify_notice(title: str) -> str:
    for kw, cat in NOTICE_CATEGORY:
        if kw in title:
            return cat
    return "年度公告/其它"


def mapping_hint(cat: str) -> str:
    return CATEGORY_TABLE.get(cat, "仅入公告台账；如需结构化入库须人工确认字段与适用年度")


def parse_article_title(page: str, fallback: str) -> tuple[str, str]:
    """解析文章正式标题与栏目；考试院页面 title 形如「浙江省教育考试院官网 考生关注 标题」。"""
    m = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
    if not m:
        return fallback[:160], ""
    parts = [p.strip() for p in clean_text(m.group(1)).split() if p.strip()]
    if not parts:
        return fallback[:160], ""
    if parts[0].startswith("浙江省教育考试院"):
        column = parts[1] if len(parts) > 2 else ""
        title = " ".join(parts[2:]) if len(parts) > 2 else parts[-1]
    else:
        column, title = "", " ".join(parts)
    return (title or fallback)[:160], column


def step_notice(enqueue: bool, delay: float, max_articles: int,
                refresh_ledger: bool = False) -> dict[str, Any]:
    seeds = notice_seeds()
    ledger = load_json(NOTICE_LEDGER, {"rows": []}) or {"rows": []}
    by_url = {r.get("url"): r for r in ledger.get("rows", []) if r.get("url")}
    seen_urls: set[str] = set()
    errors: list[str] = []
    new_or_changed: list[dict[str, Any]] = []
    checked = 0

    for seed in seeds:
        checked += 1
        try:
            page = fetch_text(seed["url"])
        except Exception as e:  # noqa: BLE001
            errors.append(f"{seed['source_id']}: {type(e).__name__}: {str(e)[:100]}")
            continue
        links: list[tuple[str, str]] = []
        for href, inner in A_TAG_RE.findall(page):
            if "/art/" not in href:
                continue
            u = urllib.parse.urljoin(seed["url"], html_mod.unescape(href))
            if host_of(u) != "www.zjzs.net":
                continue
            title = clean_text(inner)
            if len(title) < 6:
                continue
            key = norm_url(u)
            if key not in seen_urls:
                seen_urls.add(key)
                links.append((key, title))
        for u, anchor in links[:max_articles]:
            existing = by_url.get(u)
            if existing and not refresh_ledger:
                continue
            try:
                time.sleep(delay)
                art = fetch_text(u, timeout=12)
                pub = PUB_DATE_RE.search(art)
                pub_date = (f"{int(pub.group(1)):04d}-{int(pub.group(2)):02d}-{int(pub.group(3)):02d}"
                            if pub else None)
                body_sha = hashlib.sha256(clean_text(art).encode("utf-8")).hexdigest()
                title, column = parse_article_title(art, anchor)
                err = None
            except Exception as e:  # noqa: BLE001
                pub_date, body_sha, title, column = None, None, anchor[:160], ""
                err = f"{type(e).__name__}: {str(e)[:100]}"
            is_qa = (column in ("考生关注", "政策问答", "热点问答")
                     or "?" in title or "？" in title
                     or seed["source_id"].startswith("ZJZS-G06-TOPIC"))
            tm = re.search(r"(20\d{2})\s*届|(20\d{2})\s*年", title)
            yr = int(tm.group(1) or tm.group(2)) if tm else (
                int(pub_date[:4]) if pub_date else None)
            cat = "政策问答/专题分节" if is_qa else classify_notice(title)
            row = {
                "source_id": seed["source_id"], "seed_url": seed["url"],
                "title": title, "column": column,
                "anchor_preview": anchor[:160], "entry_kind": "问答分节" if is_qa else "年度公告",
                "publish_date": pub_date,
                "applicable_year": yr,
                "year_basis": "title" if tm else ("publish_date" if pub_date else "unknown"),
                "category": cat,
                "mapping_hint": ("仅作政策阅读，不作为结构化入库依据"
                                 if is_qa else mapping_hint(cat)),
                "url": u, "body_sha256": body_sha,
                "first_seen_at": existing.get("first_seen_at") if existing else now(),
                "last_seen_at": now(),
                "status": ("refreshed" if existing else ("new" if not err else "fetch_error")),
                "error": err, "verdict": "needs_review",
            }
            if existing and body_sha and existing.get("body_sha256") and \
                    body_sha != existing["body_sha256"]:
                row["status"] = "changed"
                row["previous_sha256"] = existing["body_sha256"]
            new_or_changed.append(row)
            if enqueue:
                by_url[u] = row

    if enqueue:
        ledger["generated_at"] = now()
        ledger["policy"] = ("只记录已实测的考试院入口发现的新年度公告；"
                            "不写业务库、不改既有规则，适用年度须人工复核。")
        ledger["rows"] = list(by_url.values())
        RESEARCH.mkdir(parents=True, exist_ok=True)
        NOTICE_LEDGER.write_text(json.dumps(ledger, ensure_ascii=False, indent=1) + "\n",
                                 encoding="utf-8")

    return {
        "line": "notice", "seed_count": len(seeds), "seeds_checked": checked,
        "article_urls_seen": len(seen_urls), "ledger_total": len(by_url),
        "new_or_changed": len(new_or_changed),
                "pending": [{"line": "notice", **{k: r[k] for k in (
                        "source_id", "title", "entry_kind", "publish_date",
                        "applicable_year", "year_basis", "category",
                        "mapping_hint", "url", "status", "error")}}
                    for r in new_or_changed
                    if r.get("status") in ("new", "changed")],
        "errors": errors,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--line", choices=("report", "notice", "all"), default="all")
    ap.add_argument("--dry-run", action="store_true",
                    help="只做只读预演，不写任何台账文件")
    ap.add_argument("--enqueue", action="store_true",
                    help="写入入队/公告台账与待拍板清单（绝不写业务库）")
    ap.add_argument("--limit", type=int, default=20, help="线 A 单批入队上限，0 为不限")
    ap.add_argument("--min-year", type=int, default=0,
                    help="线 A 目标最小届次，默认当前年份-1（只盯新一届；0 为不限）")
    ap.add_argument("--delay", type=float, default=1.5, help="线 B 文章请求间隔（秒）")
    ap.add_argument("--max-articles", type=int, default=30, help="每个种子最多检查文章数")
    ap.add_argument("--refresh-ledger", action="store_true",
                    help="线 B 对已记录 URL 也重抓正文指纹与元数据（用于栏目/分类升级）")
    args = ap.parse_args()
    if not args.dry_run and not args.enqueue:
        ap.error("必须显式指定 --dry-run 或 --enqueue")

    enqueue = args.enqueue and not args.dry_run
    min_year = args.min_year if args.min_year else datetime.now().year - 1
    db_before = sha256_file(DB)
    started = now()
    run: dict[str, Any] = {
        "generated_at": started, "mode": "dry-run" if args.dry_run else "enqueue",
        "policy": "方案 A：发现→入队→过闸→干跑→待拍板清单；db_writes=0",
        "db_sha256_before": db_before, "db_writes": 0,
    }
    pending: list[dict[str, Any]] = []
    if args.line in ("report", "all"):
        run["min_year"] = min_year
        run["report"] = step_report(enqueue, args.limit, args.delay, min_year)
        pending.extend(run["report"].get("pending", []))
    if args.line in ("notice", "all"):
        run["notice"] = step_notice(enqueue, args.delay, args.max_articles,
                                    refresh_ledger=args.refresh_ledger)
        pending.extend(run["notice"].get("pending", []))
    db_after = sha256_file(DB)
    run["db_sha256_after"] = db_after
    run["db_unchanged"] = (db_before == db_after)
    run["pending_count"] = len(pending)

    if enqueue:
        RESEARCH.mkdir(parents=True, exist_ok=True)
        runs = load_json(RUNS, []) or []
        runs.append(run)
        RUNS.write_text(json.dumps(runs, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        lines_run = set()
        if args.line in ("report", "all"):
            lines_run.add("report")
        if args.line in ("notice", "all"):
            lines_run.add("notice")
        new_lines = {r.get("line") for r in pending}
        kept: list[dict[str, Any]] = []
        for r in (load_json(PENDING, {}) or {}).get("rows", []):
            ln = r.get("line")
            if ln in lines_run:
                # 线 A 本轮无新过闸结果时，保留已生成但尚未拍板的旧清单
                if ln == "report" and "report" not in new_lines:
                    kept.append(r)
                continue
            kept.append(r)
        seen = {(r.get("line"), r.get("source_url") or r.get("url"),
                 r.get("state") or r.get("status"), r.get("metric_code"))
                for r in kept}
        for r in pending:
            key = (r.get("line"), r.get("source_url") or r.get("url"),
                   r.get("state") or r.get("status"), r.get("metric_code"))
            if key not in seen:
                kept.append(r)
                seen.add(key)
        PENDING.write_text(json.dumps({
            "generated_at": now(), "policy": run["policy"],
            "db_unchanged": run["db_unchanged"], "rows": kept,
        }, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    summary = {k: v for k, v in run.items() if k not in ("report", "notice")}
    for k in ("report", "notice"):
        if k in run:
            summary[k] = {kk: vv for kk, vv in run[k].items()
                          if kk not in ("pending", "preview")}
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0 if run["db_unchanged"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
