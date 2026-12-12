"""把「索引层仍指向 huaue」但「报告本体已经落地」的条目升级为官方索引。

背景（G-19 / P1-1）
-------------------
`employment_report_index.json` 是**索引层**，`employment_report_status.json`
是**采集层**。两者此前脱节：

- 索引层 119 条 100% 来自 huaue（第三方转载站），审计一律判非权威；
- 采集层却有 59 条 `ok` 报告，PDF 本体就躺在校方 edu.cn / 已核验 jysd 域上，
  且其中 16 条已经记下 `official_url`（官方正文页）。

也就是说：**证据早就到手了，只是没有回写到索引层。** 本脚本只做这件事——
把 status 里已经存在的事实搬进 index，不抓任何页面、不猜任何 URL、不造指标。

三级证据（严格优先级，越靠前越强）
----------------------------------
1. `official`  —— status.official_url 存在且主机合规（edu.cn，或 official_urls.json
                  已核验的 *.jysd.com 子域）。url = 官方正文页。
2. `official_pdf` —— 无官方正文页，但 status.pdf_url 主机合规。url = PDF 本体。
                   （已有 40 条由 `employment_index_from_pdf.py` 生成，本脚本补漏。）
3. 都不满足 → **不动**，计入 `unresolved`，等下一轮补官方入口页。

三条铁律（与 employment_official_collect.py 一致）
--------------------------------------------------
- 不猜 URL：只用 status 里已经落地的字段；
- 不拿第三方转载顶替：主机不合规一律拒收，宁可留 huaue 也不洗白；
- 不造数：本脚本只改索引层的 school/title/url/date/index_source/evidence，
  绝不触碰任何指标表。

用法
----
    python tools/employment_index_upgrade.py            # dry-run，只报差异
    python tools/employment_index_upgrade.py --apply    # 写回（自动备份）
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
INDEX = ROOT / "data" / "employment" / "employment_report_index.json"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
MANIFEST = ROOT / "data" / "employment" / "official_urls.json"

EDU = re.compile(r"\.edu\.cn$", re.I)
JYSD = re.compile(r"\.jysd\.com$", re.I)


def host_of(url: str | None) -> str:
    if not url:
        return ""
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def verified_jysd() -> set[str]:
    """official_urls.json 里出现过的 jysd 主机 = 已核验（该文件本身是人工核验台账）。"""
    out: set[str] = set()
    if not MANIFEST.exists():
        return out
    for e in json.loads(MANIFEST.read_text(encoding="utf-8")):
        h = host_of(e.get("url"))
        if h and JYSD.search(h):
            out.add(h)
    return out


def evidence_host(url: str | None, jysd_ok: set[str]) -> str | None:
    h = host_of(url)
    if not h:
        return None
    if EDU.search(h):
        return h
    if JYSD.search(h) and h in jysd_ok:
        return h
    return None


def year_from_title(title: str) -> int | None:
    """索引层 grad_year 常为空，年份只写在标题里。

    四种真实写法都要认，否则会把「已落地报告」误判成「无报告」：
      2023届 / 2023年        —— 最常见
      2023/24学年            —— 宁波诺丁汉式，取前一年
      就业质量年度报告（2024） —— 宁波财经式，年份在括号里
    """
    t = title or ""
    m = re.search(r"(20\d{2})\s*(?:届|年)", t)
    if m:
        return int(m.group(1))
    m = re.search(r"(20\d{2})\s*/\s*\d{2}\s*学年", t)
    if m:
        return int(m.group(1))
    m = re.search(r"[（(]\s*(20\d{2})\s*[）)]", t)
    if m:
        return int(m.group(1))
    return None


def entry_year(e: dict) -> int | None:
    y = e.get("grad_year")
    if isinstance(y, int) and y > 2000:
        return y
    return year_from_title(e.get("title", ""))


def norm_title(t: str) -> str:
    return re.sub(r"\s+", "", t or "")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="写回索引（自动备份）")
    args = ap.parse_args()

    if not INDEX.exists() or not STATUS.exists():
        print("缺少 index 或 status 文件", file=sys.stderr)
        return 2

    index: list[dict] = json.loads(INDEX.read_text(encoding="utf-8"))
    statuses: list[dict] = json.loads(STATUS.read_text(encoding="utf-8"))
    jysd_ok = verified_jysd()

    ok = {(s["school"], s.get("grad_year")): s
          for s in statuses if s.get("status") == "ok"}

    upgraded: list[tuple[dict, str, str]] = []   # (entry, new_url, level)
    unresolved: list[tuple[str, int, str]] = []
    skipped_huaue_only: list[tuple[str, int]] = []
    # 同一份 ok 报告只能给**一条**索引当证据；否则同校多条索引会全部指向同一 URL，
    # 制造「两份报告都已收录」的假象。先按标题精确命中分配，再按校名去重。
    claimed: set[tuple] = set()

    # huaue 索引的标题带「届」，status 的标题不带；年份口径也可能差一年。
    # 因此「哪些 huaue 条目已经有官方报告」必须按**校名**判断，不能按 (校, 年) 判断，
    # 否则 88 条已落地报告会被误判成「没报告」，整个升级变成空转。
    ok_by_school: dict[str, list[dict]] = {}
    for (sname, _y), s in ok.items():
        ok_by_school.setdefault(sname, []).append(s)

    for e in index:
        src = e.get("index_source")
        if src not in ("huaue", "official_pdf"):
            continue
        key = (e["school"], entry_year(e))
        s = ok.get(key)
        if not s and src == "huaue":
            # ★ 匹配必须「同校 + 同年」双向唯一，否则一律不动。
            # 反例（曾踩）：中国计量大学有 2023 两条索引（一图读懂 + 正式报告），
            # 若允许「同校唯一 ok 就认」，两条都会指向同一份 2023 报告，
            # 凭空造出「2024 报告已收录」的假象。宁可留 huaue，也不许洗白。
            ey = entry_year(e)
            same_year = [c for c in ok_by_school.get(e["school"], [])
                         if c.get("grad_year") == ey]
            same_entries = [x for x in index
                            if x["school"] == e["school"]
                            and entry_year(x) == ey
                            and x.get("index_source") == "huaue"]
            if len(same_year) == 1 and len(same_entries) == 1:
                s = same_year[0]
        if not s:
            # 报告本体没落地 → 无从取官方证据，保持原样（绝不为了好看改成官方）
            skipped_huaue_only.append(key)
            continue
        # ★ 同校同年有多条 huaue 索引、但只有一份 ok 报告时，无法判断哪条对应它；
        # 只允许「同标题」匹配，否则全部不动（宁留 huaue，不洗白）。
        if src == "huaue" and key not in ok:
            if norm_title(e.get("title")) != norm_title(s.get("title")):
                unresolved.append((e["school"], entry_year(e),
                                   "同校同年多条索引，无法确定对应关系"))
                continue

        # ★ 同一份 ok 报告只许认领一次
        if s is not None:
            sid = id(s)
            if sid in claimed:
                unresolved.append((e["school"], entry_year(e),
                                   "同校另一条索引已认领该报告"))
                continue
            claimed.add(sid)

        ou = s.get("official_url")
        ev_o = evidence_host(ou, jysd_ok)
        if ev_o:
            # 已经指向官方正文页且一致 → 无需改
            if e.get("index_source") == "official" and e.get("url") == ou:
                continue
            upgraded.append((e, ou, "official"))
            continue

        pu = s.get("pdf_url")
        ev_p = evidence_host(pu, jysd_ok)
        if ev_p:
            if e.get("index_source") == "official_pdf" and e.get("url") == pu:
                continue
            upgraded.append((e, pu, "official_pdf"))
            continue

        # 有 official_url 但主机不合规 / 无任何官方证据
        why = "official_url 主机不合规" if ou else "无 official_url，PDF 亦非官方主机"
        unresolved.append((e["school"], e.get("grad_year"), why))

    print(f"索引共 {len(index)} 条；可升级 {len(upgraded)} 条；"
          f"报告未落地（保持 huaue）{len(skipped_huaue_only)} 条；"
          f"有报告但无官方证据 {len(unresolved)} 条")
    by_level: dict[str, int] = {}
    for e, u, lv in upgraded:
        by_level[lv] = by_level.get(lv, 0) + 1
        print(f"  [{lv:12s}] {e['school']} {e.get('grad_year')} "
              f"{e.get('index_source')} → {lv}  {host_of(u)}")
    if unresolved:
        print("\n有报告但取不到官方证据（不动）：")
        for s, y, why in unresolved:
            print(f"  - {s} {y}：{why}")

    if not args.apply:
        print("\n（dry-run；加 --apply 写回）")
        return 0

    stamp = time.strftime("%Y%m%d_%H%M")
    bak = INDEX.with_suffix(f".json.bak_{stamp}")
    shutil.copy2(INDEX, bak)
    print(f"\n备份 → {bak.name}")

    # 同一 (school, grad_year) 可能有多条索引（如 duplicate_covered + ok），
    # 全部指向同一官方 URL 会制造「同报告双条」；只保留一条，其余标 merged。
    for e, u, lv in upgraded:
        e["url"] = u
        e["index_source"] = lv
        e["evidence"] = (f"status.official_url 主机 {host_of(u)}"
                         if lv == "official"
                         else f"status.pdf_url 主机 {host_of(u)}")
        if not e.get("date"):
            e["date"] = ""
        e.pop("evidence_note", None)

    # 同一份报告可能既有一条 official_pdf（第一步生成）、又有一条 huaue
    # （本次升级成 official）。按 URL 去重，保留证据更强的那条：
    #   official > official_pdf。否则索引会「一条报告算两次」。
    rank = {"official": 2, "official_pdf": 1}
    best: dict[str, dict] = {}
    merged = 0
    for e in index:
        src = e.get("index_source")
        if src not in rank:
            continue
        u = e.get("url") or ""
        if u in best and rank[best[u]["index_source"]] >= rank[src]:
            merged += 1
            continue
        if u in best:
            merged += 1
            best[u].clear()          # 让位给更强的证据等级
            best[u].update(e)
            continue
        best[u] = e

    kept: list[dict] = []
    emitted: set[int] = set()
    for e in index:
        src = e.get("index_source")
        if src not in rank:
            kept.append(e)
            continue
        u = e.get("url") or ""
        if id(best[u]) == id(e) and id(e) not in emitted:
            emitted.add(id(e))
            kept.append(e)

    INDEX.write_text(json.dumps(kept, ensure_ascii=False, indent=1),
                     encoding="utf-8")
    from collections import Counter
    c = Counter(x.get("index_source") for x in kept)
    print(f"写回完成：{len(index)} → {len(kept)} 条（合并重复 {merged}）")
    print("index_source 分布：", dict(c))
    official = c.get("official", 0) + c.get("official_pdf", 0)
    print(f"官方条目占比 {official}/{len(kept)} = {official / max(len(kept), 1):.1%}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
