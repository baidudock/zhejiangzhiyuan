#!/usr/bin/env python3
"""D 级社会评价标签导入（校友会中国大学排名主榜）。

铁律（与 reputation_label_import.py 一致）：
  - 只写 `ref_school_reputation`，CHECK 约束禁止 is_official=1 /
    use_in_engine=1 / authority_level!='D'，结构上杜绝进入排序与预测。
  - 只 INSERT OR IGNORE，不覆盖既有标签。
  - 保留原始页面 URL 与 SHA-256 到 reputation_sources.json。

来源发现（2026-12-12）：
  cuaa.net 首页 → chinaxy.com 排名专题 →
  `news.jsp?information_id=15885` = 「校友会2025年中国大学排名(总榜)」，
  页面内是 8 段 HTML 表格（每段带表头）；前 7 段是主榜（名次 1..536+），
  第 8 段起是职业技术大学/合作办学大学等**分类榜**（名次重新从 1 开始），
  必须截断，否则会把两个不同序列的 rank_no 混进同一 provider。

  2026 版（`information_id=20146`）只有榜单图片，没有结构化表格；
  不OCR、不推算，等官方出结构化表再补。

用法：
  python etl/reputation_cuaa_import.py --year 2025            # 干跑
  python etl/reputation_cuaa_import.py --year 2025 --apply
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import ssl
import sqlite3
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
MANIFEST = ROOT / "data" / "registry" / "reputation_sources.json"
BASE = "http://www.chinaxy.com"
PAGE = BASE + "/2022index/news/news.jsp?information_id=15885"
# 已知往年总榜页面（逐个实测过）：
#   2024 = chinaxy 10972（531 行，主榜）
#   2025 = chinaxy 15885（867 行，主榜）
#   2023 = cuaa.net 10916 —— **不是总榜表格**：实测只解析出 244 行、最高名次 189，
#          且 cells[2] 是「冠军次数」不是分数（北大 17、清华 4），
#          按 parse_main_table 的规则会被当成 score 写进库。**故不登记**。
#   2022 未定位到结构化总榜页。
# ★ 只登记「实测能拿到完整主榜 HTML 表格」的 URL；拿不到就不登记，
#   禁止用新闻稿/图片版/非总榜表格凑数（宁可缺口，不可错值）。
PAGE_BY_YEAR: dict[int, str] = {
    2025: PAGE,
    2024: BASE + "/2022index/news/news.jsp?information_id=10972",
}
# 已知但**被拒绝**的来源：写进台账，避免以后有人「好心」加回来
REJECTED_PAGES: dict[int, str] = {
    2023: "http://www.cuaa.net/2022index/news/mynews.jsp?information_id=10916"
          "（非总榜：244 行/最高名次 189，cells[2] 为冠军次数而非分数）",
}
UA = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                     "AppleWebKit/537.36 (KHTML, like Gecko) "
                     "Chrome/120.0.0.0 Safari/537.36")}
CTX = ssl._create_unverified_context()
TAG_RE = re.compile(r"<[^>]+>")
CELL_RE = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.S | re.I)
ROW_RE = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)


def fetch(url: str, timeout: int = 45) -> str:
    with urllib.request.urlopen(
            urllib.request.Request(url, headers=UA), timeout=timeout,
            context=CTX) as r:
        raw = r.read()
    return raw.decode("gb18030", "ignore")


def probe(url: str, timeout: int = 12) -> tuple[bool, str]:
    """站点可达性预检：只取前 2KB 判断有没有表格，不整页下载。

    2026-12-12 实测 chinaxy 会「连上但不回包」，所以必须设短超时 +
    读少量字节；整页 fetch 卡 45s 会把重试窗口吃光。
    """
    try:
        with urllib.request.urlopen(
                urllib.request.Request(url, headers=UA), timeout=timeout,
                context=CTX) as r:
            head = r.read(2048).decode("gb18030", "ignore")
        return ("<table" in head.lower() or "<html" in head.lower()), "ok"
    except Exception as exc:  # 超时/连接重置都算不可达
        return False, f"{type(exc).__name__}: {str(exc)[:60]}"


def cell_text(s: str) -> str:
    s = TAG_RE.sub("", s)
    s = (s.replace("&nbsp;", " ").replace("&amp;", "&")
          .replace("\u00a0", " "))
    return re.sub(r"\s+", "", s)


def parse_main_table(html: str) -> list[dict]:
    """只取「总榜」主序列，遇到名次重置到 1 就停（分类榜不入库）。"""
    rows = []
    last_rank = 0
    for raw in ROW_RE.findall(html):
        cells = [cell_text(c) for c in CELL_RE.findall(raw)]
        if len(cells) < 3 or not cells[0].isdigit():
            continue
        rank = int(cells[0])
        if rank == 1 and last_rank > 100:  # 分类榜从 1 重新开始
            break
        last_rank = rank
        try:
            score = float(cells[2])
        except ValueError:
            continue
        rows.append({"rank": rank, "name": cells[1], "score": score,
                     "stars": cells[3] if len(cells) > 3 else "",
                     "tier": cells[4] if len(cells) > 4 else ""})
    return rows


def import_year(year: int, apply: bool) -> dict:
    """单年导入。返回 {year, status, parsed, matched, inserted, reason}。

    status 只取四种：`ok` / `no_page`（没登记结构化页）/ `unreachable`
    / `parse_anomaly`。**不区分「这次没连上」和「页面改版」以外的情况**，
    也不把失败写成 ok——状态是事实，不是本次运行的结果。
    """
    url = PAGE_BY_YEAR.get(year)
    if not url:
        reason = ("未定位到该年度的结构化总榜页面")
        if year in REJECTED_PAGES:
            reason = "已实测但拒收：" + REJECTED_PAGES[year]
        return {"year": year, "status": "no_page", "parsed": 0, "matched": 0,
                "inserted": 0, "reason": reason}
    try:
        html = fetch(url)
    except Exception as exc:
        return {"year": year, "status": "unreachable", "parsed": 0, "matched": 0,
                "inserted": 0, "reason": f"{type(exc).__name__}: {str(exc)[:80]}"}

    rows = parse_main_table(html)
    sha = hashlib.sha256(html.encode("utf-8")).hexdigest()
    rank_max = max((r["rank"] for r in rows), default=0)
    print(f"校友会 {year} 主榜解析 {len(rows)} 所（最高名次 {rank_max}），"
          f"页面 SHA-256={sha[:16]}")
    if len(rows) < 500 or rank_max < 500:
        return {"year": year, "status": "parse_anomaly", "parsed": len(rows),
                "matched": 0, "inserted": 0,
                "reason": "解析数量异常，疑似页面改版；拒绝写入"}

    from reputation_label_import import school_index, norm
    con = sqlite3.connect(DB)
    try:
        idx = school_index(con)
        matched, unmatched = [], []
        for r in rows:
            sid = idx.get(norm(r["name"]))
            (matched if sid else unmatched).append((sid, r) if sid else r["name"])
        print(f"匹配 core_school {len(matched)} 所；未匹配 {len(unmatched)} 所"
              f"（前10：{unmatched[:10]}）")

        provider = f"校友会{year}主榜"
        existing = {(sid, p, y) for sid, p, y in con.execute(
            "SELECT school_id, provider, year FROM ref_school_reputation "
            "WHERE label_type='ranking'")}
        new = [x for x in matched if (x[0], provider, year) not in existing]
        print(f"待新增 {len(new)} 行（已存在 {len(matched) - len(new)} 行，跳过不改）")
        if not apply:
            print("[干跑] 未写入。确认后加 --apply。")
            return {"year": year, "status": "ok", "parsed": len(rows),
                    "matched": len(matched), "inserted": 0,
                    "reason": "dry-run"}

        n = 0
        try:
            for sid, r in new:
                con.execute(
                    """INSERT OR IGNORE INTO ref_school_reputation
                       (school_id,label_type,provider,rank_no,score,year,source_url,
                        authority_level,is_official,use_in_engine,note)
                       VALUES (?,?,?,?,?,?,?,'D',0,0,?)""",
                    (sid, "ranking", provider, r["rank"], r["score"], year, url,
                     f"第三方社会评价（{r['stars']}·{r['tier']}）；非官方；"
                     "不参与投档预测或任何排序"))
                n += 1
            con.commit()
        except Exception:
            con.rollback()
            raise
    finally:
        con.close()
    print(f"已写入 {n} 行")

    items = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else []
    items = [x for x in items if not (x.get("provider") == provider
                                      and x.get("year") == year)]
    items.append({
        "source_id": "AUTH-CUAA-D",
        "provider": provider,
        "year": year,
        "page_url": url,
        "page_sha256": sha,
        "authority_level": "D",
        "allowed_in_engines": "no",
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "parsed": len(rows), "matched": len(matched), "inserted": n,
        "unmatched_sample": unmatched[:20],
        "note": "主榜 HTML 表格；分类榜已截断；2026 官网仅图片，未采集",
    })
    MANIFEST.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"year": year, "status": "ok", "parsed": len(rows),
            "matched": len(matched), "inserted": n, "reason": ""}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--year", type=int, default=0,
                    help="指定年份；配合 --retry-until 可省略（默认跑全部已登记年份）")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--retry-until", default="",
                    help="站点恢复后自动补齐，如 '2026-12-20 09:00'（本地时间）；"
                         "到期仍不可达则以非 0 退出，不假装成功")
    ap.add_argument("--retry-interval", type=int, default=1800,
                    help="重试间隔秒数（默认 1800）")
    ap.add_argument("--max-attempts", type=int, default=0,
                    help="最多重试轮数；0 表示在 --retry-until 之前一直重试")
    ap.add_argument("--dry-run", action="store_true",
                    help="显式干跑（等价于不加 --apply）")
    args = ap.parse_args()

    years = [args.year] if args.year else sorted(PAGE_BY_YEAR)
    if not args.retry_until:
        results = [import_year(y, args.apply) for y in years]
        return _report(results, args.apply)

    # ---- 带重试窗口：只在「不可达」时重试，解析异常立即停 ----
    import time
    from datetime import datetime as _dt
    deadline = _dt.strptime(args.retry_until, "%Y-%m-%d %H:%M")
    attempt = 0
    while True:
        attempt += 1
        reachable, why = probe(PAGE_BY_YEAR.get(years[0], PAGE))
        print(f"[第 {attempt} 轮] 预检 {'可达' if reachable else '不可达（' + why + '）'}")
        if reachable:
            results = [import_year(y, args.apply) for y in years]
            return _report(results, args.apply)
        if args.max_attempts and attempt >= args.max_attempts:
            print("达到最大重试轮数，退出。")
            return 2
        if _dt.now() >= deadline:
            print(f"重试窗口已到期（{args.retry_until}），站点仍不可达。"
                  "状态保持未采集，未写入任何数据。")
            return 2
        print(f"{args.retry_interval}s 后重试…")
        time.sleep(args.retry_interval)


def _report(results: list[dict], apply: bool) -> int:
    print("\n== 汇总 ==")
    for r in results:
        print(f"  {r['year']}: {r['status']} 解析 {r['parsed']} / 匹配 {r['matched']}"
              f" / 写入 {r['inserted']}" + (f"（{r['reason']}）" if r["reason"] else ""))
    bad = [r for r in results if r["status"] not in ("ok",)]
    if bad:
        print(f"{len(bad)} 个年度未完成："
              + ", ".join(f"{r['year']}={r['status']}" for r in bad))
        return 1
    if not apply:
        print("（干跑，未写入；确认后加 --apply）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
