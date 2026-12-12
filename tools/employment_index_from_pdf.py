"""P1-1 第一步：从**官方 PDF 已有的文本**重建就业报告索引（不联网、不抓页）。

## 为什么要这一步

`data/employment/employment_report_index.json` 的 119 条索引 **100% 来自 huaue**。
huaue 在 `authority_sources.csv` 里是 `allowed_in_engines=no`（仅作线索发现）。
也就是说：**索引层本身就不合规**——即便 PDF 已经换成了校方官网的，
溯源链的第一环仍然是第三方转载页。

## 这一步能解决什么

`employment_report_status.json` 里已经有一批**官方 PDF 且已抽成文本**的报告
（`pdf_url` 不含 huaue、`status=ok`、`txt_path` 在场）。这些 PDF 的正文里
往往自带「来源：XX大学就业指导中心」或页脚域名。本脚本：

  1. 读 txt 正文，找**校方域名证据**（edu.cn 域、或已核验的 jysd 子域）；
  2. 找到了 → 生成一条 `index_source='official_pdf'` 的索引，`url` 指向 PDF 本体，
     `evidence` 写明命中的域名与原文片段；
  3. 找不到 → **不生成**，报「无域名证据」，留给第二步去校方站内定位文章页。

## 铁律

- **不猜 URL**：`url` 只能是 `status.json` 里已经落地的 `pdf_url`，不拼不补。
- **无证据不落**：正文里没有校方域名，就不给这条报告发「官方」身份。
- 默认 dry-run；`--apply` 才写文件，写前备份。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "data" / "employment" / "employment_report_index.json"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"

# 正文里出现这些就算「校方域名证据」。
# edu.cn 一律接受；jysd 子域必须已在 official_urls.json 里通过 verify_via 核验过。
EDU = re.compile(r"\b([a-z0-9-]+\.)+edu\.cn\b", re.I)
JYSD = re.compile(r"\b([a-z0-9-]+\.)+jysd\.com\b", re.I)
# 「来源：XX大学」这类声明，用来和校名对齐，避免把兄弟院校的报告认成自己的。
SRC = re.compile(r"来源[:：]\s*([^\s，。；|]{2,30})")


def verified_jysd_hosts() -> set[str]:
    fp = ROOT / "data" / "employment" / "official_urls.json"
    if not fp.exists():
        return set()
    out = set()
    for e in json.loads(fp.read_text(encoding="utf-8")):
        if not e.get("verify_via"):
            continue
        h = (urlparse(e.get("url", "")).hostname or "").lower()
        if h.endswith(".jysd.com"):
            out.add(h)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写索引（默认 dry-run）")
    args = ap.parse_args()

    status = json.loads(STATUS.read_text(encoding="utf-8"))
    index = json.loads(INDEX.read_text(encoding="utf-8"))
    jysd_ok = verified_jysd_hosts()

    have = {(e["school"], e.get("grad_year"), e["url"]) for e in index}
    made: list[dict] = []
    skipped: list[str] = []

    for s in status:
        pdf = s.get("pdf_url") or ""
        if not pdf or "huaue" in pdf:
            continue
        if s.get("status") != "ok":
            continue
        txt = s.get("txt_path")
        if not txt or not Path(txt).exists():
            skipped.append(f"{s['school']} {s.get('grad_year')} 无 txt")
            continue
        body = Path(txt).read_text(encoding="utf-8", errors="ignore")[:20000]

        hits = [m.group(0).lower() for m in EDU.finditer(body)]
        jhits = [m.group(0).lower() for m in JYSD.finditer(body)]
        # PDF 主机本身若就是校方域，也算证据（它是校方服务器上的文件）
        phost = (urlparse(pdf).hostname or "").lower()
        ev_host = None
        if phost.endswith("edu.cn"):
            ev_host = phost
        elif phost.endswith(".jysd.com") and phost in jysd_ok:
            ev_host = phost
        elif hits:
            ev_host = hits[0]
        elif jhits:
            cand = [h for h in jhits if h in jysd_ok]
            ev_host = cand[0] if cand else None

        if not ev_host:
            skipped.append(f"{s['school']} {s.get('grad_year')} 正文无校方域名证据（host={phost}）")
            continue

        # 「来源：XX」与校名不一致时不敢认——那是兄弟院校报告的正文。
        # ★ 但「来源：」在报告正文里还常用于标注**数据出处**
        #   （浙江省高校毕业生就业管理系统 / 第三方调研 / 统计口径），
        #   那些不是院校名，拿它当「报告不是本校的」证据会误杀。
        #   只有声明**看起来像院校**（含大学/学院/学校/职业技术）且与本校不符时才拒。
        m = SRC.search(body)
        if m:
            claim = m.group(1)
            looks_school = bool(re.search(r"大学|学院|学校|职业技术", claim))
            same = s["school"][:4] in claim or claim[:4] in s["school"]
            if looks_school and not same:
                skipped.append(f"{s['school']} {s.get('grad_year')} 正文来源声明不符：{claim}")
                continue

        key = (s["school"], s.get("grad_year"), pdf)
        if key in have:
            skipped.append(f"{s['school']} {s.get('grad_year')} 索引已存在")
            continue
        made.append({
            "school": s["school"],
            "title": s.get("title") or f"{s['school']}{s.get('grad_year')}届就业质量报告",
            "url": pdf,
            "date": (s.get("date") or "")[:10],
            "grad_year": s.get("grad_year"),
            "index_source": "official_pdf",
            "evidence": f"PDF 正文/主机命中校方域 {ev_host}",
        })

    print(f"官方 PDF 已落地 {sum(1 for s in status if s.get('status') == 'ok' and s.get('pdf_url') and 'huaue' not in s['pdf_url'])} 份")
    print(f"可生成官方索引 {len(made)} 条；跳过 {len(skipped)} 条")
    for x in made[:15]:
        print(f"  + {x['school']:<16} {x['grad_year']} {x['evidence']}")
    if skipped:
        print("\n跳过原因（前 15）：")
        for x in skipped[:15]:
            print("  -", x)

    if not args.apply:
        print("\n[DRY-RUN] 未写文件。加 --apply 执行。")
        return 0

    bak = INDEX.with_suffix(f".json.bak_{datetime.now():%Y%m%d_%H%M}")
    shutil.copy2(INDEX, bak)
    merged = index + made
    INDEX.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写入 {len(made)} 条；索引 {len(index)} → {len(merged)} 条。备份 {bak.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
