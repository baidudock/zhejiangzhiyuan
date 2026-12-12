#!/usr/bin/env python3
"""G-WEB 补核：用 www. 前缀修复代理对裸域名的 502 隧道失败。

背景（2026-12-12）：
  首轮采集用章程正文里的裸域名（如 https://ruc.edu.cn/），1109 校未自证，
  其中 903 校报 `Tunnel connection failed: 502 Bad Gateway`。
  实测同一站点加 www. 前缀（https://www.ruc.edu.cn/）即可正常访问并自证校名，
  30 个失败样本重试 28 个成功。判定为**本环境代理对裸域名 CONNECT 失败**，
  不是学校官网不可达，也不是数据错误。

策略：
  - 只处理 website_verify='unverified' 的行；已 verified / rejected 一律不动。
  - 对每个网址生成 www. 变体，回源 title/meta 命中完整校名或核心词才采信；
    命中邮件/教务/登录等系统词仍拒收（裸域 ncut.edu.cn 正是这种情况）。
  - 成功后把 website 改成可访问的 www. 版本，website_verify 改 verified，
    website_source 追加 `|www-reverified` 标记以便追溯。
  - 失败只记原因，不改库。

用法：
  python etl/school_website_reverify.py --dry-run --pool 8
  python etl/school_website_reverify.py --apply --from-report
"""
from __future__ import annotations

import argparse
import concurrent.futures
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
sys.path.insert(0, str(ROOT / "etl"))
DB = ROOT / "data" / "gaokao.db"
CANDIDATES = ROOT / "data" / "registry" / "school_website_candidates.json"
REPORT = ROOT / "data" / "registry" / "school_website_reverify.json"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
SSL_CTX = ssl._create_unverified_context()
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
META_RE = re.compile(
    r'<meta[^>]+(?:name|property)\s*=\s*["\'](?:description|og:site_name|og:title)["\'][^>]+content\s*=\s*["\'](.*?)["\']',
    re.I | re.S)
TAG_RE = re.compile(r"<[^>]+>")
SYSTEM_WORDS = ("邮件", "邮箱", "教务", "登录", "登陆", "OA", "VPN", "统一身份",
                "信息门户", "webmail", "mail", "验证中", "安全验证")
NAME_TAIL = ("大学", "学院", "学校", "高等专科学校", "职业技术学院", "职业技术大学")
# 独立学院 / 分校：校名以母体校名开头但**是独立法人**，绝不能继承母体官网。
# 例：北京科技大学天津学院 ≠ 北京科技大学（ustb.edu.cn）。
BRANCH_WORDS = ("学院", "分校", "校区")
BRANCH_HINTS = ("天津", "滨海外事", "科信", "经济管理", "冀唐", "城市学院", "康达",
                "之江", "行知", "求是", "东海", "科技学院", "人文学院", "工学院",
                "商学院", "医学院", "外国语学院", "信息工程", "纺织服装", "南湖",
                "钱江", "滨江", "阳光", "通达", "广陵", "京江", "浦江", "红山",
                "金城", "龙蟠", "紫金", "文正", "应用技术", "自动化")


def norm_name(name: str) -> str:
    """全角括号/空格归一，避免「中国矿业大学（北京）」与「中国矿业大学(北京)」互不匹配。"""
    s = (name or "").strip()
    return (s.replace("（", "(").replace("）", ")")
             .replace("　", "").replace(" ", ""))


def core_name(name: str) -> str:
    s = norm_name(name)
    for t in NAME_TAIL:
        if s.endswith(t) and len(s) > len(t) + 2:
            return s[:-len(t)]
    return s


def is_branch_of(child: str, parent_core: str) -> bool:
    """child 是否疑似 parent 的独立学院/分校（不能继承 parent 官网）。"""
    c = norm_name(child)
    return (c != parent_core and c.startswith(parent_core)
            and any(w in c for w in BRANCH_WORDS))


def decode_body(raw: bytes) -> str:
    """按 charset 声明解码；国内老站大量 GBK，utf-8 强解会得到乱码导致校名匹配失败。"""
    head = raw[:4096].decode("ascii", "ignore").lower()
    m = re.search(r'charset\s*=\s*["\']?([\w-]+)', head)
    enc = (m.group(1) if m else "utf-8").lower()
    for e in ([enc] if enc else []) + ["utf-8", "gb18030", "big5"]:
        try:
            return raw.decode(e)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "ignore")


def www_variant(url: str) -> str:
    p = urllib.parse.urlparse(url)
    host = p.hostname or ""
    if host.startswith("www."):
        return url
    return f"{p.scheme or 'https'}://www.{host}{p.path or '/'}"


def verify(url: str, names: set[str], cores: set[str],
           branch_guard: set[str] | None = None) -> dict:
    """branch_guard：本校的母体核心名。若页面只命中母体名而不命中本校名，判为挂错站点。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    raw, err = "", ""
    for u in (url, url.replace("https://", "http://", 1)):
        try:
            with urllib.request.urlopen(req, timeout=12, context=SSL_CTX) as r:
                raw = decode_body(r.read(150_000))
            break
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:160]
    if not raw:
        return {"ok": False, "reason": err or "空响应"}
    tm = TITLE_RE.search(raw)
    # JS 语言跳转壳页（中戏/部分老站）：首页只有 location.replace('/cn/index')，
    # 跟一跳再取 title；只跟站内相对路径，不跨域。
    if not tm:
        m = re.search(r"location(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]", raw) or \
            re.search(r"location\.replace\(\s*['\"]([^'\"]+)['\"]", raw)
        if m:
            nxt = urllib.parse.urljoin(url, m.group(1))
            if urllib.parse.urlparse(nxt).hostname == urllib.parse.urlparse(url).hostname:
                try:
                    req2 = urllib.request.Request(nxt, headers={
                        "User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
                    with urllib.request.urlopen(req2, timeout=12, context=SSL_CTX) as r2:
                        raw = decode_body(r2.read(150_000))
                    tm = TITLE_RE.search(raw)
                except Exception:  # noqa: BLE001
                    pass
    title = TAG_RE.sub("", tm.group(1)).strip() if tm else ""
    blob = norm_name(title + " " + " ".join(META_RE.findall(raw)))
    if any(w.lower() in blob.lower() for w in SYSTEM_WORDS):
        return {"ok": False, "reason": "命中邮件/教务/登录等系统页", "title": title[:120]}
    names = {norm_name(n) for n in names}
    cores = {norm_name(n) for n in cores}
    hit_full = any(n in blob for n in names)
    hit_core = bool(cores) and any(n in blob for n in cores)
    if hit_full or hit_core:
        # 独立学院护栏：只命中母体名、不命中本校名 → 拒收
        if not hit_full and branch_guard:
            for g in branch_guard:
                if g in blob:
                    return {"ok": False,
                            "reason": f"疑似母体官网（命中「{g}」但非本校）",
                            "title": title[:120]}
        return {"ok": True,
                "reason": "www 首页命中完整校名" if hit_full else "www 首页命中校名核心词",
                "title": title[:120]}
    return {"ok": False, "reason": "title/meta 未命中校名", "title": title[:120]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--from-report", action="store_true")
    ap.add_argument("--pool", type=int, default=8,
                    help="并发数，默认 8；过高会再次触发代理 502")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    if args.from_report:
        rows = json.loads(REPORT.read_text(encoding="utf-8"))["rows"]
        print(f"复用补核报告: {len(rows)} 校")
    else:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        pending = [dict(r) for r in con.execute(
            "SELECT school_id,name,short_name,name_raw,website,website_source "
            "FROM core_school WHERE website IS NOT NULL AND website_verify='unverified'")]
        con.close()
        if args.limit:
            pending = pending[:args.limit]
        print(f"待补核: {len(pending)} 校")

        def work(s):
            names = {x for k in ("name", "short_name", "name_raw")
                     if (x := (s.get(k) or "").strip()) and len(x) >= 3}
            cores = {core_name(x) for x in names if len(core_name(x)) >= 3}
            # 独立学院/分校护栏：把母体核心名放进 guard，只命中母体即拒收
            guard: set[str] = set()
            for n in names:
                cn = norm_name(n)
                if any(w in cn for w in BRANCH_WORDS):
                    for h in BRANCH_HINTS:
                        if h in cn:
                            idx = cn.find(h)
                            if idx >= 2:
                                guard.add(cn[:idx])
            wu = www_variant(s["website"])
            v = verify(wu, names, cores, guard)
            return {"school_id": s["school_id"], "school_name": s["name"],
                    "old_url": s["website"], "new_url": wu if v["ok"] else None,
                    "website_source": s.get("website_source"), **v}

        rows = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.pool) as pool:
            futs = [pool.submit(work, s) for s in pending]
            done = 0
            for f in concurrent.futures.as_completed(futs):
                rows.append(f.result())
                done += 1
                if done % 100 == 0:
                    print(f"  已补核 {done}/{len(pending)}")

        REPORT.parent.mkdir(parents=True, exist_ok=True)
        REPORT.write_text(json.dumps({
            "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "cause": "代理对裸域名 CONNECT 返回 502；www. 前缀可正常访问",
            "policy": "只改 unverified；www 首页命中校名才采信；系统页拒收",
            "rows": rows,
        }, ensure_ascii=False, indent=2), encoding="utf-8")

    ok = [r for r in rows if r.get("ok")]
    print(f"补核成功: {len(ok)}/{len(rows)}")

    # 冲突检测：同一 URL 被多校命中 → 至少一个是挂错（如独立学院挂母体官网），整组拒收
    import collections as _c
    by_url = _c.defaultdict(list)
    for r in ok:
        by_url[r["new_url"]].append(r)
    conflicts = {u: v for u, v in by_url.items() if len(v) > 1}
    if conflicts:
        print(f"同一 URL 多校冲突 {len(conflicts)} 组，全部拒收：")
        for u, v in conflicts.items():
            print("   ", u, [x["school_name"] for x in v])
        ok = [r for r in ok if r["new_url"] not in conflicts]
    print(f"冲突过滤后待写库: {len(ok)}")

    if args.dry_run:
        print("dry-run：未写库。")
        return 0

    # 写库前留快照（铁律）
    from schema_guard import emergency_snapshot
    snap = emergency_snapshot(DB, label="pre_www_reverify")
    print(f"快照: {snap}")
    con = sqlite3.connect(DB)
    changed = 0
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for r in ok:
        cur = con.execute(
            "SELECT website, website_verify FROM core_school WHERE school_id=?",
            (r["school_id"],)).fetchone()
        if not cur or cur[1] != "unverified":
            continue  # 期间被人改过就跳过，不覆盖
        src = (r.get("website_source") or "") + "|www-reverified"
        con.execute(
            "UPDATE core_school SET website=?,website_verify=?,website_source=?,"
            "website_checked_at=? WHERE school_id=?",
            (r["new_url"], "verified", src, now, r["school_id"]))
        changed += 1
    con.commit()
    con.close()
    print(f"已写库: {changed} 校（只改仍为 unverified 的行）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
