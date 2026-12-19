#!/usr/bin/env python3
"""D 级社会评价导入（软科中国最好学科排名，bcsr）。

铁律（与 reputation_label_import.py 一致）：
  - 只写 `ref_discipline_reputation`，CHECK 约束禁止 is_official=1 /
    use_in_engine=1 / authority_level!='D'，结构上杜绝进入排序与预测。
  - 只 INSERT OR IGNORE，不覆盖既有标签；不改 ref_discipline_eval（教育部
    第四轮学科评估，A 级）等任何官方指标或引擎字段。
  - 每个学科详情页 payload 留 SHA-256 与原始 URL 到 manifest，便于回查。
  - 学科 → 本科专业不作自动映射：软科口径是研究生一级学科，与 core_major
    不是一一对应，映射即造结论。

数据源发现（2026-12-19）：
  榜单页 `/rankings/bcsr/<year>` 的 payload 只含学科目录；排名行在
  `/rankings/bcsr/<year>/<4 位一级学科代码>` 详情页 payload 的 `univData` 中。
  2017–2026 共 10 年，每年 91–105 个一级学科，详情页均可公开读取。

  ★ 与 reputation_label_import.parse_payload 的差别：详情 payload 中约 18%
    学校的 score / ranking 是变量引用（如 score:aV / ranking:F），旧解析器
    只匹配数字字面量，会静默漏行。本模块先展开 JSONP 变量表再逐项解析。

  ★ 软科「中国大学专业排名」(bcmr) needPay=true，详情页 payload 只有元数据，
    排名行走 HMAC 签名 API —— 按项目铁律不绕 WAF/付费墙，故不采集。

用法：
  python etl/reputation_discipline_import.py --year 2025          # 干跑
  python etl/reputation_discipline_import.py --year 2025 --apply
  python etl/reputation_discipline_import.py --all                # 2017-2026 干跑
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path

from reputation_label_import import BASE, DB, MANIFEST, _literal, fetch, norm, school_index

TABLE = "ref_discipline_reputation"
PROVIDER = "软科中国最好学科排名"
YEARS = list(range(2017, 2027))
NOTE = ("第三方社会评价；非官方；不参与档位划分/位次预测/把握度排序；"
        "学科口径为研究生一级学科，未映射到本科专业")


# ---------------------------------------------------------------- JSONP 展开
def expand_jsonp(payload: str) -> dict[str, object]:
    """把 __NUXT_JSONP__ 的压缩变量表展开为 {var: literal}。"""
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
    return {p: _literal(a) for p, a in zip(params, args)}


def resolve(token: str, env: dict[str, object]) -> object:
    """token 是数字字面量或变量名；从 env 取实际值。"""
    t = token.strip()
    if re.fullmatch(r'[A-Za-z_$][\w$]*', t):
        return env.get(t)
    return _literal(t)


# ---------------------------------------------------------------- 目录解析
def parse_catalog(payload: str) -> dict[str, str]:
    """从榜单页 payload 取 4 位一级学科代码 → 学科名。"""
    env = expand_jsonp(payload)
    out: dict[str, str] = {}
    # 形如 code:"0101",nameCn:r 或 code:"0101",nameCn:"哲学"
    for m in re.finditer(r'\bcode:"(\d{4})",nameCn:([^,}]+)', payload):
        code, token = m.group(1), m.group(2).strip()
        if re.fullmatch(r'"[^"]*"', token):
            name = token[1:-1]
        else:
            name = env.get(token)
        if isinstance(name, str) and name:
            out.setdefault(code, name)
    return out


# ---------------------------------------------------------------- 排名行解析
def parse_detail(payload: str) -> list[dict]:
    """解析学科详情页 univData；返回 name/rank/score（score 可能为 None）。"""
    env = expand_jsonp(payload)
    i = payload.find("univData:[")
    if i < 0:
        raise RuntimeError("详情页 payload 无 univData")
    i += len("univData:")
    # 手动扫描到匹配的 ]，避免 univData 之后的数组干扰
    depth = 0
    quote: str | None = None
    end = -1
    for j in range(i, len(payload)):
        ch = payload[j]
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in "\"'":
            quote = ch
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                end = j + 1
                break
    if end < 0:
        raise RuntimeError("univData 数组未闭合")
    block = payload[i:end]
    rows: list[dict] = []
    # 逐条对象：univCode:"..." 到下一个 univCode 或结尾
    parts = re.split(r'(?=\{univCode:)', block)
    for part in parts:
        nm = re.search(r'\bunivNameCn:"([^"]+)"', part)
        rk = re.search(r'\branking:([^,}]+)', part)
        if not nm or not rk:
            continue
        rank = resolve(rk.group(1), env)
        if not isinstance(rank, (int, float)):
            continue
        sm = re.search(r'\bscore:([^,}]+)', part)
        score = resolve(sm.group(1), env) if sm else None
        rows.append({
            "name": nm.group(1),
            "rank": int(rank),
            "score": float(score) if isinstance(score, (int, float)) else None,
        })
    return rows


# ---------------------------------------------------------------- 主流程
def fetch_payload(year: int, tail: str, referer: str) -> tuple[str, str]:
    """先取页面里的 payload.js 引用（构建号不写死），再取 payload。"""
    page = fetch(f"{BASE}/rankings/{tail}")
    m = re.search(r'/_nuxt/static/(\d+)/rankings/' + re.escape(tail) + r'/payload\.js', page)
    if not m:
        raise RuntimeError(f"页面 {tail} 未找到 payload.js 引用")
    purl = f"{BASE}/_nuxt/static/{m.group(1)}/rankings/{tail}/payload.js"
    return fetch(purl, referer=referer), purl


def import_year(year: int, apply: bool) -> dict:
    page_url = f"{BASE}/rankings/bcsr/{year}"
    catalog_payload, _ = fetch_payload(year, f"bcsr/{year}", page_url)
    catalog = parse_catalog(catalog_payload)
    if len(catalog) < 80:
        raise RuntimeError(f"{year} 学科目录只解析出 {len(catalog)} 个，疑似改版；拒绝写入")
    print(f"\n== 软科中国最好学科排名 {year}：目录 {len(catalog)} 个一级学科 ==")

    con = sqlite3.connect(DB)
    idx = school_index(con)
    existing = set()
    has_table = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone()
    if has_table:
        for sid, code, prov, y in con.execute(
                "SELECT school_id, discipline_code, provider, year FROM " + TABLE):
            existing.add((sid, code, prov, y))
    elif apply:
        con.close()
        raise RuntimeError(f"表 {TABLE} 不存在；请先按 schema.sql 建表再 --apply")

    all_rows: list[tuple] = []
    hashes: list[str] = []
    parsed_total = matched_total = 0
    unmatched: list[str] = []
    for code, disc_name in sorted(catalog.items()):
        tail = f"bcsr/{year}/{code}"
        try:
            payload, purl = fetch_payload(year, tail, page_url)
        except Exception as exc:
            print(f"  {code} {disc_name}: 抓取失败 {type(exc).__name__}: {str(exc)[:60]}")
            continue
        try:
            rows = parse_detail(payload)
        except Exception as exc:
            print(f"  {code} {disc_name}: 解析失败 {type(exc).__name__}: {str(exc)[:60]}")
            continue
        hashes.append(hashlib.sha256(payload.encode()).hexdigest())
        parsed_total += len(rows)
        for r in rows:
            sid = idx.get(norm(r["name"]))
            if not sid:
                unmatched.append(r["name"])
                continue
            matched_total += 1
            all_rows.append((sid, code, disc_name, PROVIDER, r["rank"], r["score"],
                             year, f"{BASE}/rankings/{tail}",
                             f"{disc_name}（{code}）第 {r['rank']} 名；" + NOTE))

    # 幂等：同一 (校, 学科, provider, 年) 已存在则跳过
    new_rows = [r for r in all_rows if (r[0], r[1], r[3], r[6]) not in existing]
    print(f"解析 {parsed_total} 行 / 匹配 core_school {matched_total} 行 / "
          f"未匹配 {len(unmatched)} 行（样例 {unmatched[:8]}）")
    print(f"待新增 {len(new_rows)} 行（已存在 {len(all_rows) - len(new_rows)} 行，跳过不改）")

    n = 0
    if apply and new_rows:
        try:
            con.executemany(
                f"""INSERT OR IGNORE INTO {TABLE}
                    (school_id,discipline_code,discipline_name,provider,rank_no,
                     score,year,source_url,authority_level,is_official,use_in_engine,note)
                    VALUES (?,?,?,?,?,?,?,?,'D',0,0,?)""",
                [(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8]) for r in new_rows])
            con.commit()
            n = len(new_rows)
        except Exception:
            con.rollback()
            raise
    con.close()

    # 台账：每年一条汇总（不逐学科写，避免台账膨胀）
    # ★ 干跑绝不写台账：否则会留下 inserted=0 的假记录，与活库行数对不上
    if not apply:
        return {"year": year, "status": "ok", "parsed": parsed_total,
                "matched": matched_total, "inserted": 0,
                "unmatched": len(unmatched), "detail_pages": len(catalog)}
    items = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else []
    entry = {
        "source_id": "AUTH-SHANGHAI-DCSR-D",
        "provider": PROVIDER,
        "year": year,
        "page_url": page_url,
        "detail_pages": len(catalog),
        "detail_payload_sha256": hashes,
        "payload_sha256": hashlib.sha256("|".join(hashes).encode()).hexdigest(),
        "authority_level": "D",
        "allowed_in_engines": "no",
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "parsed": parsed_total,
        "matched": matched_total,
        "inserted": n,
        "unmatched_sample": unmatched[:20],
        "note": ("软科中国最好学科排名：一级学科 × 学校 × 年份；"
                 "学科不映射本科专业；禁入引擎；bcmr 专业排名付费墙未采集"),
    }
    items = [x for x in items if not (x.get("provider") == PROVIDER
                                      and x.get("year") == year)]
    items.append(entry)
    MANIFEST.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"year": year, "status": "ok", "parsed": parsed_total,
            "matched": matched_total, "inserted": n,
            "unmatched": len(unmatched), "detail_pages": len(catalog)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--year", type=int, help="指定年份（2017-2026）")
    ap.add_argument("--all", action="store_true", help="跑全部 10 年")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    if not args.year and not args.all:
        ap.error("需指定 --year 或 --all")
    years = YEARS if args.all else [args.year]
    results = []
    for y in years:
        try:
            results.append(import_year(y, args.apply))
        except Exception as exc:
            print(f"{y}: 失败 {type(exc).__name__}: {exc}")
            results.append({"year": y, "status": "error", "parsed": 0,
                            "matched": 0, "inserted": 0, "unmatched": 0, "detail_pages": 0})
    print("\n== 汇总 ==")
    for r in results:
        print(f"  {r['year']}: {r['status']} 解析 {r['parsed']} / 匹配 {r['matched']}"
              f" / 待写或已写 {r['inserted']} / 未匹配 {r['unmatched']}"
              f" / 学科页 {r['detail_pages']}")
    if not args.apply:
        print("（干跑，未写库；确认后加 --apply）")
    return 0 if all(r["status"] == "ok" for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
