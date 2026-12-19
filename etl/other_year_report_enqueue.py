#!/usr/bin/env python3
"""G-19 历史届次回采入队：把深一层发现里的「其它年份就业质量报告」入队待抽取。

来源：`data/employment/blocked_relink_deep_with_url_index.json` 的 `other_year_reports`
（格式 `年份|URL|标题`）。规则：
- 标题必须含「就业质量」（排除本科教学质量报告、职业教育质量报告、教师节表彰、
  报告厅、通知/公告/招聘/公示等噪声）；
- 每校每年只取 1 条：直链 PDF（非 download.jsp）> 页面 > download.jsp；
- 与 status 已知 URL（按 identity 归一）去重；
- 只追加 `status='discovered'` 行，不写指标库；--apply 前自动备份 status。

用法：
  python etl/other_year_report_enqueue.py --dry-run
  python etl/other_year_report_enqueue.py --apply
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))  # noqa: E402

from blocked_link_rediscover import identity, norm  # noqa: E402

BASE = ROOT / "data" / "employment"
STATUS = BASE / "employment_report_status.json"
INDEX = BASE / "blocked_relink_deep_with_url_index.json"
BACKUP_DIR = BASE / "refresh_backups"

REPORT_KW = "就业质量"
BAD_KW = ("通知", "公告", "表彰", "报告厅", "招聘", "公示", "关于做好",
          "关于举办", "采购", "招标", "中标", "问卷", "评选", "填报")


def is_employment_report_title(title: str) -> bool:
    """标题须是「就业质量」报告，不是通知/表彰/其它质量报告。"""
    t = title or ""
    if REPORT_KW not in t:
        return False
    return not any(k in t for k in BAD_KW)


def _url_rank(u: str) -> int:
    """直链 PDF > 普通页面 > download.jsp（可能验证码）。"""
    low = (u or "").lower()
    if "download.jsp" in low:
        return 0
    if low.split("?")[0].endswith(".pdf"):
        return 2
    return 1


def parse_other_year_rows(idx_rows: list[dict]) -> list[dict]:
    """从深一层索引解析并去噪，每校每年取 1 条（按 URL 类型优先）。"""
    best: dict[tuple[str, int], dict] = {}
    for r in idx_rows:
        school = r.get("school") or ""
        for ent in r.get("other_year_reports") or []:
            parts = ent.split("|", 2)
            if len(parts) < 3:
                continue
            gy_s, url, title = parts[0].strip(), norm(parts[1]), parts[2].strip()
            if not (gy_s.isdigit() and url):
                continue
            if not is_employment_report_title(title):
                continue
            gy = int(gy_s)
            key = (school, gy)
            cand = {"school": school, "grad_year": gy, "title": title,
                    "url": url, "is_pdf": _url_rank(url) == 2,
                    "found_via": "deep_other_year"}
            old = best.get(key)
            if old is None or _url_rank(url) > _url_rank(old["url"]):
                best[key] = cand
    return sorted(best.values(), key=lambda x: (x["school"], x["grad_year"]))


def build_queue(idx_rows: list[dict], statuses: list[dict]) -> list[dict]:
    """生成待入队 discovered 行，按 identity 排除 status 里已知 URL。"""
    known: set[str] = set()
    for s in statuses:
        for k in ("official_url", "pdf_url", "index_url"):
            if s.get(k):
                known.add(identity(s[k]))
    out: list[dict] = []
    for c in parse_other_year_rows(idx_rows):
        if identity(c["url"]) in known:
            continue
        out.append({
            "school": c["school"], "title": c["title"],
            "grad_year": c["grad_year"], "status": "discovered",
            "source_type": "other_year_report",
            "official_url": c["url"],
            "pdf_url": c["url"] if c["is_pdf"] else None,
            "index_url": None, "found_by": "other_year_report_enqueue.py",
            "dedup_note": "深一层发现的其它年份就业质量报告，待抽取与口径闸门",
        })
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--index", type=Path, default=INDEX)
    args = ap.parse_args()
    if not args.apply and not args.dry_run:
        ap.error("必须显式指定 --dry-run 或 --apply")

    idx = json.loads(args.index.read_text(encoding="utf-8"))
    idx_rows = idx.get("rows", idx) if isinstance(idx, dict) else idx
    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    q = build_queue(idx_rows, statuses)
    print(f"候选其它年份报告 {len(q)} 条（已过滤噪声、每校每年 1 条、排除已知 URL）")
    for r in q:
        print(f"  {r['school'][:14]:16s} {r['grad_year']} {r['official_url'][:90]}")
    if args.dry_run:
        print("dry-run：未写任何文件。")
        return 0
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    bak = BACKUP_DIR / f"employment_report_status.pre_other_year_{ts}.json"
    shutil.copy2(STATUS, bak)
    statuses.extend(q)
    STATUS.write_text(json.dumps(statuses, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"备份 {bak.relative_to(ROOT)}")
    print(f"status 新增 discovered 记录 {len(q)} 条（现 {len(statuses)} 条）；未写指标库")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
