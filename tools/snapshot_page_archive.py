#!/usr/bin/env python3
"""数据库快照页级差异归档（全量回滚点压缩保存，只读活库/快照）。

背景
----
`data/snapshots/` 每次改库前生成一份 316 MB 全量 SQLite 副本；但相邻快照
实际只改几十到几百个 4 KB 页（实测 12 份合计仅 2,806 页 ≈ 11 MB 差异）。
本工具把全部快照压成「1 份最新基库压缩包 + 每份的页级差异」，
在保留**每一个历史回滚点**的前提下把 3.8 GB 压到约 50 MB。

命令
----
    python tools/snapshot_page_archive.py create
    python tools/snapshot_page_archive.py verify
    python tools/snapshot_page_archive.py restore <快照文件名或标签> --out <目标路径>

设计约束
--------
- 只用只读方式打开快照，不修改 `data/gaokao.db`。
- 每份快照记录原始 SHA-256；verify / restore 重建后逐字节比对，保证可精确还原。
- 归档根目录默认 `PROJECT.parent / "zhejiangzhiyuan_archive" / "snapshot_page_archive"`，
  与 `tools/project_slim.py` 的 DEFAULT_ARCHIVE 同级，不占项目本体空间。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import sys
import zipfile
import zlib
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SNAP_DIR = ROOT / "data" / "snapshots"
DEFAULT_ARCHIVE = ROOT.parent / "zhejiangzhiyuan_archive" / "snapshot_page_archive"
PAGE_SIZE = 4096


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def page_count(p: Path, ps: int = PAGE_SIZE) -> int:
    size = p.stat().st_size
    if size % ps:
        raise ValueError(f"快照大小不是 {ps} 的整数倍: {p} ({size})")
    return size // ps


def diff_pages(base: Path, target: Path, ps: int = PAGE_SIZE) -> list[int]:
    nb, nt = page_count(base, ps), page_count(target, ps)
    if nb != nt:
        raise ValueError(f"页数不同，无法页级差分: {base.name}={nb} vs {target.name}={nt}")
    out: list[int] = []
    with base.open("rb") as fb, target.open("rb") as ft:
        for i in range(nb):
            if fb.read(ps) != ft.read(ps):
                out.append(i)
    return out


def collect_snapshots() -> list[Path]:
    return sorted(SNAP_DIR.glob("gaokao_*.db"))


def sidecar_for(snap: Path) -> dict:
    p = snap.with_suffix(".json")
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def create(archive: Path) -> dict:
    snaps = collect_snapshots()
    if not snaps:
        raise SystemExit(f"没有找到快照: {SNAP_DIR}")
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "deltas").mkdir(exist_ok=True)
    base = snaps[-1]
    ps = PAGE_SIZE
    assert page_count(base, ps) > 0

    base_zip = archive / "base.db.zip"
    with zipfile.ZipFile(base_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.write(base, arcname="base.db")
    base_sha = sha256_file(base)
    print(f"基库：{base.name} -> base.db.zip "
          f"({base.stat().st_size/1048576:.1f} MB -> {base_zip.stat().st_size/1048576:.1f} MB)", flush=True)

    entries = []
    for snap in snaps:
        pages = diff_pages(base, snap, ps)
        blob = b"".join(page_bytes(snap, i, ps) for i in pages)
        comp = zlib.compress(blob, level=6)
        dpath = archive / "deltas" / f"{snap.stem}.bin"
        dpath.write_bytes(comp)
        sc = sidecar_for(snap)
        entries.append({
            "stem": snap.stem, "file": snap.name,
            "label": sc.get("label", ""), "created_at": sc.get("created_at", ""),
            "sidecar": sc,
            "orig_sha256": sha256_file(snap), "orig_size": snap.stat().st_size,
            "page_size": ps, "page_count": page_count(snap, ps),
            "diff_pages": pages, "diff_file": f"deltas/{dpath.name}",
            "diff_raw_bytes": len(blob), "diff_comp_bytes": len(comp),
            "diff_sha256": sha256_file(dpath),
        })
        print(f"  {snap.name}: 差异 {len(pages):>4} 页 "
              f"({len(comp)/1024:.0f} KB 压缩)", flush=True)

    manifest = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "source_snapshot_dir": str(SNAP_DIR),
        "base_snapshot": base.name, "base_sha256": base_sha,
        "base_zip": "base.db.zip", "base_zip_sha256": sha256_file(base_zip),
        "page_size": ps, "page_count": page_count(base, ps),
        "snapshot_count": len(entries),
        "total_diff_raw_bytes": sum(e["diff_raw_bytes"] for e in entries),
        "total_diff_comp_bytes": sum(e["diff_comp_bytes"] for e in entries),
        "snapshots": entries,
    }
    (archive / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"归档完成：{len(entries)} 个回滚点 -> {archive} "
          f"(差异压缩合计 {manifest['total_diff_comp_bytes']/1048576:.2f} MB)", flush=True)
    return manifest


def page_bytes(p: Path, idx: int, ps: int = PAGE_SIZE) -> bytes:
    with p.open("rb") as f:
        f.seek(idx * ps)
        return f.read(ps)


def reconstruct(archive: Path, entry: dict, out: Path) -> str:
    ps = entry.get("page_size", PAGE_SIZE)
    with zipfile.ZipFile(archive / "base.db.zip") as zf:
        with zf.open("base.db") as src, out.open("wb") as dst:
            shutil.copyfileobj(src, dst)
    blob = zlib.decompress((archive / entry["diff_file"]).read_bytes())
    pages = entry["diff_pages"]
    if len(blob) != len(pages) * ps:
        raise ValueError(f"差异页长度不匹配: {entry['stem']}")
    with out.open("r+b") as f:
        for i, pno in enumerate(pages):
            f.seek(pno * ps)
            f.write(blob[i * ps:(i + 1) * ps])
    return sha256_file(out)


def verify(archive: Path) -> int:
    m = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
    tmpdir = archive / "_verify_tmp"
    tmpdir.mkdir(exist_ok=True)
    ok = 0
    try:
        for e in m["snapshots"]:
            tmp = tmpdir / (e["stem"] + ".db")
            got = reconstruct(archive, e, tmp)
            good = (got == e["orig_sha256"] and tmp.stat().st_size == e["orig_size"])
            con = sqlite3.connect(f"file:{tmp.as_posix()}?mode=ro", uri=True)
            qc = con.execute("PRAGMA quick_check").fetchone()[0]
            con.close()
            good = good and qc == "ok"
            print(f"  {'PASS' if good else 'FAIL'}  {e['stem']}  quick_check={qc}")
            ok += good
            tmp.unlink(missing_ok=True)
    finally:
        try:
            tmpdir.rmdir()
        except OSError:
            pass
    print(f"重建校验：{ok}/{len(m['snapshots'])} 个回滚点 SHA-256 与 quick_check 全通过")
    return 0 if ok == len(m["snapshots"]) else 1


def restore(archive: Path, key: str, out: Path) -> int:
    m = json.loads((archive / "manifest.json").read_text(encoding="utf-8"))
    hit = [e for e in m["snapshots"] if key in (e["stem"], e["file"], e["label"])]
    if not hit:
        raise SystemExit(f"未找到归档条目: {key}")
    e = hit[0]
    out.parent.mkdir(parents=True, exist_ok=True)
    got = reconstruct(archive, e, out)
    if got != e["orig_sha256"]:
        raise SystemExit(f"重建 SHA-256 不匹配: {got} != {e['orig_sha256']}")
    print(f"已精确还原 {e['stem']} -> {out} (SHA-256 校验通过)")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="数据库快照页级差异归档")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="从当前 data/snapshots 生成页级差异归档")
    c.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    v = sub.add_parser("verify", help="逐份重建并校验全部回滚点")
    v.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    r = sub.add_parser("restore", help="还原指定回滚点")
    r.add_argument("key", help="快照文件名、stem 或标签")
    r.add_argument("--out", type=Path, required=True)
    r.add_argument("--archive", type=Path, default=DEFAULT_ARCHIVE)
    args = ap.parse_args()
    if args.cmd == "create":
        create(args.archive)
    elif args.cmd == "verify":
        sys.exit(verify(args.archive))
    else:
        sys.exit(restore(args.archive, args.key, args.out))


if __name__ == "__main__":
    main()
