"""项目目录定期瘦身：默认只体检不出手，归档优先于删除。

背景（2026-12-10）：项目 37GiB，其中 data/snapshots 34GiB / 214 个文件。
真正需要常驻的只有活动库 + 最近几个快照；旧快照是回滚保险，不是工作数据。
本脚本把「保险」压缩后移到项目**外部**归档目录，项目内只保留近端快照。

铁律：
  1. 默认 dry-run；没有 --apply 绝不修改任何文件。
  2. 没有 --delete-archived 绝不删原文件；只归档不删等于没瘦，但这是故意的。
  3. .workbuddy-ai、活动库、原始证据目录永远不碰。
  4. 归档前后核 SHA-256；清单落 archive_manifest.jsonl，可逐项找回。
  5. 目标体积是软目标：达不到就如实报告，不靠乱删来凑数。

用法：
    python tools/project_slim.py                                  # 只读体检 + 报告
    python tools/project_slim.py --apply --delete-archived        # 归档并删除已归档原件
    python tools/project_slim.py --apply --delete-archived --clean-cache
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[1]
DEFAULT_ARCHIVE = PROJECT.parent / "zhejiangzhiyuan_archive"
REPORT_DIR = PROJECT / "data" / "slim"

# 绝对保护：回滚入口、原始证据、项目记忆，任何模式都不动。
PROTECTED_FILES = {
    "data/gaokao.db",
    "data/gaokao.db-wal",
    "data/gaokao.db-shm",
}
PROTECTED_PREFIXES = (
    ".workbuddy-ai/",
    "data/raw/",
    "raw/",
    "data/g06/attachments/",
    "data/g06/verified_images/",
    "data/g06/verified_text/",
    "data/employment/reports/",
    "data/employment/ocr_pages/",
    "data/charter/html/",
    "data/charter/img/",
    "data/police/",
)
SNAPSHOT_DIR = PROJECT / "data" / "snapshots"
CACHE_DIRS = (PROJECT / ".tmp", PROJECT / "tmp_ocr", PROJECT / "data" / "tmp")
LOG_MAX_AGE_DAYS = 30


def rel(path: Path) -> str:
    try:
        return path.relative_to(PROJECT).as_posix()
    except ValueError:
        return str(path)


def protected(path: Path) -> bool:
    r = rel(path)
    return r in PROTECTED_FILES or r.startswith(PROTECTED_PREFIXES)


def unlink_db_companions(src: Path) -> list[str]:
    """主 .db 已删除后，同步清理其孤儿 WAL/SHM/JOURNAL 伴生文件。

    背景（2026-12-24）：此前只 unlink 主 .db 和 sidecar .json，主库删掉后
    `.db-wal` / `.db-shm` 仍留在 data/snapshots，一轮瘦身残留几十个无主文件。
    铁律：主文件仍存在时绝不删伴生文件（可能是活动连接正在使用的 WAL）。
    """
    removed: list[str] = []
    if src.exists():
        return removed
    for ext in ("-wal", "-shm", "-journal"):
        p = Path(str(src) + ext)
        if p.exists():
            p.unlink()
            removed.append(rel(p))
    return removed


def tree_size(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    total = 0
    for root, dirs, files in os.walk(path, topdown=True):
        dirs[:] = [d for d in dirs if d != ".workbuddy-ai"]
        for f in files:
            try:
                total += (Path(root) / f).stat().st_size
            except OSError:
                pass
    return total


def gib(n: int) -> float:
    return round(n / (1024 ** 3), 3)


def sha256_and_gzip(src: Path, dst: Path) -> str:
    h = hashlib.sha256()
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    with src.open("rb") as fin, gzip.open(tmp, "wb", compresslevel=6) as fout:
        while chunk := fin.read(1024 * 1024):
            h.update(chunk)
            fout.write(chunk)
    os.replace(tmp, dst)
    return h.hexdigest()


def verify_gzip(dst: Path, expect: str) -> bool:
    h = hashlib.sha256()
    with gzip.open(dst, "rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest() == expect


def collect_snapshots() -> list[dict]:
    out: list[dict] = []
    pats = (
        (SNAPSHOT_DIR, re.compile(r"^gaokao_(\d{8})_(\d{6})_.*\.db$")),
        (PROJECT / "data", re.compile(r"^gaokao\.db\.(bak|pre_|before_fix_tail)(?!-shm$|-wal$).*$")),
    )
    for folder, pat in pats:
        if not folder.exists():
            continue
        for fp in folder.iterdir():
            if not fp.is_file() or protected(fp):
                continue
            m = pat.match(fp.name)
            if not m:
                continue
            if folder == SNAPSHOT_DIR:
                stamp = m.group(1) + m.group(2)
            else:
                stamp = datetime.fromtimestamp(fp.stat().st_mtime).strftime("%Y%m%d%H%M%S")
            out.append({"path": fp, "stamp": stamp, "size": fp.stat().st_size,
                        "rel": rel(fp)})
    return sorted(out, key=lambda x: x["stamp"], reverse=True)


def select_snapshots(items: list[dict], keep_recent: int,
                     keep_daily: int, keep_weekly: int) -> tuple[set[str], set[str]]:
    """返回 (保留原地的 rel, 可归档的 rel)。"""
    keep: set[str] = set()
    for x in items[:keep_recent]:
        keep.add(x["rel"])
        sidecar = x["path"].with_suffix(".json")
        if sidecar.exists():
            keep.add(rel(sidecar))

    rest = [x for x in items if x["rel"] not in keep]
    by_date: dict[str, dict] = {}
    for x in rest:
        d = x["stamp"][:8]
        if d not in by_date or x["stamp"] > by_date[d]["stamp"]:
            by_date[d] = x
    for x in sorted(by_date.values(), key=lambda z: z["stamp"], reverse=True)[:keep_daily]:
        keep.add(x["rel"])

    rest2 = [x for x in rest if x["rel"] not in keep]
    by_week: dict[str, dict] = {}
    for x in rest2:
        d = datetime.strptime(x["stamp"][:8], "%Y%m%d")
        wk = f"{d.isocalendar().year}-W{d.isocalendar().week:02d}"
        if wk not in by_week or x["stamp"] > by_week[wk]["stamp"]:
            by_week[wk] = x
    for x in sorted(by_week.values(), key=lambda z: z["stamp"], reverse=True)[:keep_weekly]:
        keep.add(x["rel"])

    candidates = {x["rel"] for x in items if x["rel"] not in keep}
    return keep, candidates


def drop_already_archived(items: list[dict], archive_root: Path) -> tuple[list[dict], int]:
    """把「归档目录里已有同名校验通过 gz」的条目从候选里摘掉。

    ★ 为什么必须做：`select_snapshots` 只看「项目内保留 N 份」，
      不看归档目录。一旦某份快照归档过（--apply 不带 --delete-archived，
      原件留在原地等复核），它下一轮仍被算作「可归档」——而 --apply 走到
      归档循环时发现 dst 已存在、又没给 --delete-archived，就 SKIP。
      结果是：报告永远说「可归档 1 项 / 0.309 GiB」，--apply 跑一百遍
      体积也不变，让人以为瘦身失效。
      这里按 manifest 的 sha256 复核后摘掉，报告数字才对得上真实待办。
    """
    manifest = archive_root / "archive_manifest.jsonl"
    if not manifest.exists():
        return items, 0
    index: dict[str, dict] = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        index[e["rel"]] = e
    out, dropped = [], 0
    for x in items:
        e = index.get(x["rel"])
        gz = archive_root / "snapshots" / f"{x['path'].name}.gz"
        if e and gz.exists() and verify_gzip(gz, e["sha256"]):
            dropped += 1
            continue
        out.append(x)
    return out, dropped


def collect_cache() -> list[dict]:
    out: list[dict] = []
    for base in CACHE_DIRS:
        if not base.exists():
            continue
        for fp in base.rglob("*"):
            if fp.is_file() and not protected(fp):
                out.append({"path": fp, "rel": rel(fp), "size": fp.stat().st_size,
                            "kind": "cache"})
    for base in (PROJECT, PROJECT / "data"):
        if not base.exists():
            continue
        for fp in base.glob("*.log"):
            age = (time.time() - fp.stat().st_mtime) / 86400
            if age > LOG_MAX_AGE_DAYS and not protected(fp):
                out.append({"path": fp, "rel": rel(fp), "size": fp.stat().st_size,
                            "kind": "log"})
    for fp in PROJECT.rglob("*.pyc"):
        if "__pycache__" in fp.parts and not protected(fp):
            out.append({"path": fp, "rel": rel(fp), "size": fp.stat().st_size,
                        "kind": "pyc"})
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--target-gib", type=float, default=3.0)
    ap.add_argument("--archive-root", type=Path, default=DEFAULT_ARCHIVE)
    # 项目内只留 3 个最新可即时回滚；更早的快照全部压缩到项目外归档目录，
    # 归档清单仍保留「日/周」标签，需要时可从归档精确取回。
    # ★ 与 data/registry/DATA_LAYOUT.md「D 级：项目内只留最近 3 份」保持一致（2026-12-11 统一口径）。
    ap.add_argument("--keep-recent", type=int, default=3)
    ap.add_argument("--keep-daily", type=int, default=0)
    ap.add_argument("--keep-weekly", type=int, default=0)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--delete-archived", action="store_true")
    ap.add_argument("--clean-cache", action="store_true")
    args = ap.parse_args()

    archive_root = args.archive_root.expanduser().resolve()
    archive_inside = archive_root.is_relative_to(PROJECT.resolve())
    snapshots = collect_snapshots()
    keep, archive_rels = select_snapshots(
        snapshots, args.keep_recent, args.keep_daily, args.keep_weekly)
    archive_items = [x for x in snapshots if x["rel"] in archive_rels]
    # ★ 已归档且校验通过的条目不算「可归档」：否则报告永远显示还有 N 项待办，
    #   --apply 却一直 SKIP，体积一动不动（2026-12-11 修正）。
    # ★ 已归档条目在 `--delete-archived` 下必须**保留**在 archive_items 里：
    #   删除循环会先 verify_gzip 复核 SHA-256 再 unlink。若在 step 里把它们摘掉，
    #   --delete-archived 就永远删不到「上一轮已归档、原件仍在原地」的条目，
    #   报告还会一直显示「待删原件」，体积纹丝不动（2026-12-12 实测删除 0）。
    if args.delete_archived:
        already = 0
    else:
        archive_items, already = drop_already_archived(archive_items, archive_root)
    caches = collect_cache()

    current = tree_size(PROJECT)
    archive_size = sum(x["size"] for x in archive_items)
    cache_size = sum(x["size"] for x in caches)
    # gzip-6 对 SQLite 实测约 21.6%（233MiB → 48MiB），这里保守按 25% 估算。
    compressed_est = int(archive_size * 0.25)
    removed = archive_size + (cache_size if args.clean_cache else 0)
    added = 0 if not archive_inside else compressed_est
    projected = current - removed + added
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report_path = REPORT_DIR / f"slim_report_{stamp}.json"

    print(f"项目当前体积: {gib(current)} GiB ({current:,} bytes)")
    print(f"归档目录: {archive_root} ({'项目内，仍占项目体积' if archive_inside else '项目外，推荐'})")
    # ★ 这里的「个」是快照条目（含 .db 与 sidecar .json），不是纯 DB 文件数。
    #   早期文案写「共 N 个 DB」，实际把根目录 gaokao.db.bak* 与 sidecar 一起算进去了，
    #   与 `ls data/snapshots/*.db | wc -l` 对不上，容易让人误判（2026-12-11 修正）。
    print(f"快照: 共 {len(snapshots)} 个条目（含 sidecar）；原地保留 {len(keep)} 项；"
          f"可归档 {len(archive_items)} 项 / {gib(archive_size)} GiB"
          + (f"；另有 {already} 项已归档校验通过（待 --delete-archived 删原件）"
             if already else ""))
    print(f"缓存/陈旧日志: {len(caches)} 个 / {gib(cache_size)} GiB"
          + ("（本轮清理）" if args.clean_cache else "（未指定 --clean-cache，不清理）"))
    print(f"预计运行后: {gib(projected)} GiB；目标 {args.target_gib} GiB；"
          f"{'达标' if projected <= args.target_gib * 1024**3 else '未达标（不靠乱删凑数）'}")

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "project": str(PROJECT),
        "archive_root": str(archive_root),
        "archive_inside_project": archive_inside,
        "current_bytes": current,
        "projected_bytes": projected,
        "target_bytes": int(args.target_gib * 1024 ** 3),
        "snapshot_keep_in_place": sorted(keep),
        "snapshot_archive_candidates": [x["rel"] for x in archive_items],
        "snapshot_already_archived": already,
        "cache_candidates": [x["rel"] for x in caches],
        "cache_size_bytes": cache_size,
        "archive_estimated_bytes": compressed_est,
        "protected_prefixes": list(PROTECTED_PREFIXES),
        "protected_files": sorted(PROTECTED_FILES),
        "applied": False,
        "archived": [],
        "deleted": [],
    }

    if not args.apply:
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                               encoding="utf-8")
        print(f"\n[DRY-RUN] 未修改任何文件。报告: {report_path}")
        return 0

    manifest = archive_root / "archive_manifest.jsonl"
    # 已有归档清单 → {rel: entry}，删除原件前用它复核 SHA256。
    archived_index: dict[str, dict] = {}
    if manifest.exists():
        for line in manifest.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                e = json.loads(line)
            except json.JSONDecodeError:
                continue
            archived_index[e["rel"]] = e
    archived: list[dict] = []
    for x in archive_items:
        src = x["path"]
        dst = archive_root / "snapshots" / f"{src.name}.gz"
        if dst.exists():
            # ★ 已归档的条目，在 --delete-archived 下仍要删原件。
            #   旧实现在这里直接 continue，导致「先 --apply 归档、再单独
            #   --delete-archived」这个安全的两步流程永远删不掉东西：
            #   第二步所有条目都已是「已归档」，全部 SKIP，体积不变。
            #   删除前必须复核归档完整性，不能只凭文件存在就删。
            if not args.delete_archived:
                print(f"SKIP 已归档 {x['rel']}")
                continue
            prev = archived_index.get(x["rel"])
            if not prev or not verify_gzip(dst, prev["sha256"]):
                print(f"SKIP 归档校验未通过，保留原件 {x['rel']}")
                continue
            src.unlink()
            sidecar = src.with_suffix(".json")
            if sidecar.exists():
                sidecar.unlink()
            report["deleted"].append(x["rel"])
            report["deleted"].extend(unlink_db_companions(src))
            print(f"DEL 已归档且校验通过 {x['rel']}")
            continue
        sha = sha256_and_gzip(src, dst)
        if not verify_gzip(dst, sha):
            raise SystemExit(f"归档校验失败，未删除原件: {src}")
        entry = {
            "source": str(src), "rel": x["rel"], "archive": str(dst),
            "size_bytes": x["size"], "sha256": sha,
            "archived_at": datetime.now(timezone.utc).isoformat(),
        }
        manifest.parent.mkdir(parents=True, exist_ok=True)
        with manifest.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        archived.append(entry)

        sidecar = src.with_suffix(".json")
        if sidecar.exists():
            sdst = archive_root / "snapshots" / f"{sidecar.name}.gz"
            if not sdst.exists():
                ssha = sha256_and_gzip(sidecar, sdst)
                if not verify_gzip(sdst, ssha):
                    raise SystemExit(f"sidecar 归档校验失败: {sidecar}")
        if args.delete_archived:
            src.unlink()
            if sidecar.exists():
                sidecar.unlink()
            report["deleted"].append(x["rel"])
            report["deleted"].extend(unlink_db_companions(src))

    if args.clean_cache:
        for c in caches:
            p = c["path"]
            if p.exists() and not protected(p):
                if p.is_dir():
                    shutil.rmtree(p)
                else:
                    p.unlink()
                report["deleted"].append(c["rel"])

    report["applied"] = True
    report["archived"] = archived
    report["final_bytes"] = tree_size(PROJECT)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                           encoding="utf-8")
    print(f"\n[APPLIED] 归档 {len(archived)} 个；删除 {len(report['deleted'])} 个；"
          f"最终体积 {gib(report['final_bytes'])} GiB。报告: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
