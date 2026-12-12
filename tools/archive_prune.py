#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""归档目录瘦身：按天保留最后一份快照，删除同日过程性快照。

背景：`tools/project_slim.py` 每次把项目内多余快照 gzip 到项目外归档区，
八天累积 237 个文件 / 8.26 GiB。其中同一天往往有十几个「某个小改动前」
的过程性快照，回滚价值远低于占用。

保留策略（--policy daily，默认）：
  - 有日期戳的（`gaokao_YYYYMMDD_HHMMSS_*`）：每天保留时间最晚的 **一整个快照**
    （.db 与同名 .json 必须成对保留或成对删除，否则恢复时缺 sidecar）；
  - 无日期戳的早期备份（`gaokao.db.bak*` / `gaokao.db.pre_*`）：保留最近 2 份；
  - 其余全部列入删除候选。

安全设计：
  - 默认 dry-run，`--apply` 才删；
  - 删除前把候选清单（文件名/字节/SHA-256）写成 manifest 落到项目内
    `data/slim/`，事后可核对「删了什么」；
  - 只处理归档目录下 `snapshots/*.gz`，不碰项目内任何文件；
  - 若保留集合算出来少于 3 个快照，直接中止（防止策略写错把历史删光）。

用法：
    python tools/archive_prune.py                 # dry-run
    python tools/archive_prune.py --apply         # 执行
    python tools/archive_prune.py --policy daily --keep-early 2
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ARCHIVE = ROOT.parent / "zhejiangzhiyuan_archive"
OUT_DIR = ROOT / "data" / "slim"

_STAMP = re.compile(r"gaokao_(\d{8})_(\d{6})")


def _stamp(path: Path) -> tuple[str, str]:
    m = _STAMP.search(path.name)
    return (m.group(1), m.group(2)) if m else ("00000000", "000000")


def _stem(path: Path) -> str:
    """快照基名：去掉 .gz、.db/.json 与 -wal/-shm 后缀。

    ★ `-wal` / `-shm` 必须归到主库同一个 stem，否则字符串排序里
    `bak_g20-wal` > `bak_g20`，会把 wal 当成「当天最后一个快照」保留，
    反而把真正的主库删掉 —— 实测踩过：保留清单里只有 0 MB 的 -wal.gz。
    """
    b = path.name[:-3] if path.name.endswith(".gz") else path.name
    return re.sub(r"\.(db|json)$", "", re.sub(r"-(wal|shm)$", "", b))


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def plan(archive: Path, keep_early: int) -> tuple[list[Path], list[Path]]:
    files = sorted(archive.glob("snapshots/*.gz"))
    if not files:
        raise SystemExit(f"归档目录没有 .gz 文件：{archive}")

    # (day, stem) -> 文件列表；db 与 json 落进同一个 stem 组
    groups: dict[tuple[str, str], list[Path]] = defaultdict(list)
    for f in files:
        groups[(_stamp(f)[0], _stem(f))].append(f)

    by_day: dict[str, list[tuple[str, str, list[Path]]]] = defaultdict(list)
    for (day, st), fs in groups.items():
        by_day[day].append((_stamp(fs[0])[1], st, fs))

    keep: list[Path] = []
    drop: list[Path] = []
    for day, items in by_day.items():
        items.sort()
        if day == "00000000":
            chosen = items[-keep_early:] if keep_early else []
            keep += [f for _, _, fs in chosen for f in fs]
            drop += [f for _, _, fs in items[: len(items) - len(chosen)] for f in fs]
        else:
            keep += list(items[-1][2])
            drop += [f for _, _, fs in items[:-1] for f in fs]

    n_snapshots = len({_stem(f) for f in keep})
    if n_snapshots < 3:
        raise SystemExit(
            f"保留集合只有 {n_snapshots} 个快照，低于安全下限 3 —— 中止，检查策略")
    return keep, drop


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive-root", type=Path, default=DEFAULT_ARCHIVE)
    ap.add_argument("--keep-early", type=int, default=2,
                    help="无日期戳的早期备份保留份数（默认 2）")
    ap.add_argument("--apply", action="store_true", help="真正删除（默认 dry-run）")
    args = ap.parse_args()

    archive = args.archive_root.resolve()
    if not archive.exists():
        raise SystemExit(f"归档目录不存在：{archive}")

    keep, drop = plan(archive, args.keep_early)
    keep_b = sum(f.stat().st_size for f in keep)
    drop_b = sum(f.stat().st_size for f in drop)

    print(f"归档目录: {archive}")
    print(f"保留 {len(keep)} 文件 / {keep_b / 1073741824:.3f} GiB "
          f"（{len({_stem(f) for f in keep})} 个快照）")
    print(f"删除 {len(drop)} 文件 / {drop_b / 1073741824:.3f} GiB")
    print("\n保留清单:")
    for f in sorted(keep, key=lambda x: (_stamp(x), x.name)):
        print(f"  {f.stat().st_size / 1048576:7.1f} MB  {f.name}")

    if not args.apply:
        print("\n[DRY-RUN] 未删除任何文件。加 --apply 执行。")
        return

    # 删除前留清单：删了什么、多大、SHA 是多少，事后可核。
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    manifest = OUT_DIR / f"archive_cleanup_{ts}.json"
    records = []
    for f in drop:
        records.append({"name": f.name, "bytes": f.stat().st_size,
                        "sha256": _sha256(f)})
    manifest.write_text(json.dumps({
        "archive_root": str(archive),
        "policy": "daily-keep-last",
        "keep_early": args.keep_early,
        "kept": [f.name for f in keep],
        "deleted_count": len(records),
        "deleted_bytes": drop_b,
        "deleted": records,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n清单 -> {manifest}")

    removed = failed = 0
    for f in drop:
        try:
            os.remove(f)
            removed += 1
        except OSError as e:
            failed += 1
            print(f"  !! 删除失败 {f.name}: {e}")
    print(f"[DELETED] {removed} 文件 / {drop_b / 1073741824:.3f} GiB"
          + (f"；失败 {failed}" if failed else ""))

    remain_b = sum(f.stat().st_size for f in archive.glob("snapshots/*.gz"))
    print(f"归档目录现在 {remain_b / 1073741824:.3f} GiB")


if __name__ == "__main__":
    main()
