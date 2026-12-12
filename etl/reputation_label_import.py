#!/usr/bin/env python3
"""D 级社会评价标签导入（软科中国大学排名）。

铁律：
  - 只写 `ref_school_reputation`，该表的 CHECK 约束禁止 is_official=1 /
    use_in_engine=1 / authority_level!='D'，从结构上杜绝进入排序与预测。
  - 只 INSERT OR IGNORE，不覆盖既有标签；不改 ref_school_metric / core_program
    等任何官方指标或引擎字段。
  - 抓取页面 payload.js 并留 SHA-256 与原始 URL 到 manifest，便于回溯。

用法：
  python etl/reputation_label_import.py --year 2025            # 干跑
  python etl/reputation_label_import.py --year 2025 --apply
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
BASE = "https://www.shanghairanking.cn"
UA = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/120.0.0.0 Safari/537.36"),
    "Accept": "*/*",
}
CTX = ssl._create_unverified_context()


def fetch(url: str, referer: str = "") -> str:
    h = dict(UA)
    if referer:
        h["Referer"] = referer
    with urllib.request.urlopen(
            urllib.request.Request(url, headers=h), timeout=40, context=CTX) as r:
        return r.read().decode("utf-8", "ignore")


def norm(name: str) -> str:
    """校名归一：全角括号 -> 半角，去空格。与官网核验脚本同口径。"""
    return (name.replace("（", "(").replace("）", ")")
            .replace("\u00a0", "").replace(" ", "").strip())


def parse_payload(payload: str) -> list[dict]:
    """软科 payload.js 是带压缩变量表的 JSONP；展开变量后取 univData。"""
    m = re.match(r'__NUXT_JSONP__\("[^"]+",\s*\(function\((.*?)\)\{', payload, re.S)
    if not m:
        raise RuntimeError("payload.js 不是预期的 JSONP 压缩格式")
    params = [p.strip() for p in m.group(1).split(",")]
    tail = payload.rstrip()
    start = tail.rfind("(") + 1
    body = tail[start:len(tail) - 3]  # 去掉末尾 )));
    args: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    depth = 0
    for ch in body:
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
        elif ch in "[{(":
            depth += 1
            buf.append(ch)
        elif ch in "]})":
            depth -= 1
            buf.append(ch)
        elif ch == "," and depth == 0:
            args.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if "".join(buf).strip():
        args.append("".join(buf).strip())
    if len(args) != len(params):
        raise RuntimeError(f"payload 变量展开失败: params={len(params)} args={len(args)}")
    env: dict[str, object] = {}
    for p, a in zip(params, args):
        env[p] = _literal(a)

    out: list[dict] = []
    chunks = payload.split('univNameCn:"')[1:]
    for chunk in chunks:
        nm = chunk.split('"', 1)[0]
        sm = re.search(r"\bscore:\s*([\d.]+)", chunk[:1200])
        rm = re.search(r"\branking:\s*([A-Za-z0-9_$]+)", chunk[:1200])
        if not sm or not rm:
            continue
        rank = env.get(rm.group(1))
        try:
            rank_i = int(rank)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        out.append({"name": nm, "rank": rank_i, "score": float(sm.group(1))})
    return out


def _literal(s: str):
    if not s:
        return ""
    if s[0] in "\"'":
        return s[1:-1]
    if s in ("true", "false"):
        return s == "true"
    if s == "null":
        return None
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        return s


def school_index(con: sqlite3.Connection) -> dict[str, str]:
    idx: dict[str, str] = {}
    for sid, *names in con.execute(
            "SELECT school_id, name, name_raw, short_name FROM core_school"):
        canon = con.execute(
            "SELECT merged_into FROM core_school WHERE school_id=?", (sid,)).fetchone()
        target = (canon[0] if canon and canon[0] else sid) or sid
        for n in names:
            if n:
                idx.setdefault(norm(n), target)
    for alias, sid in con.execute(
            "SELECT alias, school_id FROM core_school_alias"):
        idx.setdefault(norm(alias), sid)
    return idx


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--year", type=int, required=True)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    url = f"{BASE}/rankings/bcur/{args.year}"
    page = fetch(url)
    m = re.search(r"/_nuxt/static/(\d+)/rankings/bcur/" + str(args.year) + r"/payload\.js", page)
    if not m:
        raise RuntimeError("页面里未找到 payload.js 引用")
    purl = f"{BASE}/_nuxt/static/{m.group(1)}/rankings/bcur/{args.year}/payload.js"
    payload = fetch(purl, referer=url)
    rows = parse_payload(payload)
    print(f"软科 {args.year}：页面解析 {len(rows)} 所，payload SHA-256="
          f"{hashlib.sha256(payload.encode()).hexdigest()[:16]}")

    con = sqlite3.connect(DB)
    idx = school_index(con)
    matched, unmatched = [], []
    for r in rows:
        sid = idx.get(norm(r["name"]))
        if sid:
            matched.append((sid, r))
        else:
            unmatched.append(r["name"])
    print(f"匹配 core_school {len(matched)} 所；未匹配 {len(unmatched)} 所"
          f"（前10：{unmatched[:10]}）")

    existing = {(sid, p, y) for sid, p, y in con.execute(
        "SELECT school_id, provider, year FROM ref_school_reputation "
        "WHERE label_type='ranking'")}
    new = [x for x in matched if (x[0], "软科", args.year) not in existing]
    print(f"待新增 {len(new)} 行（已存在 {len(matched) - len(new)} 行，跳过不改）")
    if not args.apply:
        print("[干跑] 未写入。确认后加 --apply。")
        con.close()
        return 0

    n = 0
    try:
        for sid, r in new:
            con.execute(
                """INSERT OR IGNORE INTO ref_school_reputation
                   (school_id,label_type,provider,rank_no,score,year,source_url,
                    authority_level,is_official,use_in_engine,note)
                   VALUES (?,?,?,?,?,?,?,'D',0,0,?)""",
                (sid, "ranking", "软科", r["rank"], r["score"], args.year, url,
                 "第三方社会评价；非官方；不参与投档预测或任何排序"))
            n += 1
        con.commit()
    except Exception:
        con.rollback()
        raise
    con.close()
    print(f"已写入 {n} 行")

    items = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else []
    entry = {
        "source_id": "AUTH-SHANGHAI-D",
        "provider": "软科",
        "year": args.year,
        "page_url": url,
        "payload_url": purl,
        "payload_sha256": hashlib.sha256(payload.encode()).hexdigest(),
        "authority_level": "D",
        "allowed_in_engines": "no",
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "parsed": len(rows), "matched": len(matched), "inserted": n,
        "unmatched_sample": unmatched[:20],
        "note": "仅作社会评价标签；禁止进入排序/预测字段",
    }
    items = [x for x in items if not (x.get("provider") == "软科"
                                      and x.get("year") == args.year)]
    items.append(entry)
    MANIFEST.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"台账 {MANIFEST.name} 已更新")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
