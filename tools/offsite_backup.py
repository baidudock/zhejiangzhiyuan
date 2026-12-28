#!/usr/bin/env python3
"""异地备份：一致性热备 → 压缩 → 校验清单 → 解压复核（只读活库）。

为什么不能直接 cp `data/gaokao.db`
--------------------------------
主库是 SQLite WAL 模式，直接复制单文件可能漏掉未 checkpoint 的 `-wal`；
本脚本用 `VACUUM INTO` 生成一致性紧凑副本（无 WAL 依赖、空闲页归零），
再压缩为约 48 MB 的 zip，连同工作区拍板文档与 `.workbuddy-ai/memory/`
一起输出，并附 SHA-256 清单与恢复说明。

命令
----
    python tools/offsite_backup.py create [--dest <目录>] [--workspace <工作区>]
    python tools/offsite_backup.py verify <备份目录>

默认目标：`D:/BaiduSyncdisk/zhejiangzhiyuan_backup/<YYYY-MM-DD>`（百度网盘同步空间）。
注意：同步空间只放只读压缩包，切勿把活库放进同步目录；双向同步可能传播误删。
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import shutil
import sqlite3
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
DEFAULT_SYNC = Path("D:/BaiduSyncdisk/zhejiangzhiyuan_backup")
DEFAULT_WORKSPACE = Path("C:/Users/Lenovo/WorkBuddy AI/spaces/2026_12_12_18-04-09")
REF_FILES = (
    "data/schema.sql", "data/registry/DATA_LAYOUT.md",
    "data/registry/authority_sources.csv", "data/registry/zjzs_source_ledger.csv",
    "data/admit_detail_stats.json",
)
KEY_TABLES = (
    "core_school", "core_program", "admit_record", "admit_plan",
    "core_subject_req", "core_program_subject", "cached_physical_gate",
    "vol_rank_forecast", "vol_candidate_profile", "vol_plan", "vol_plan_slot",
    "vol_tier_calibration",
)


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def db_stats(p: Path) -> dict:
    con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
    qc = con.execute("PRAGMA quick_check").fetchone()[0]
    out = {
        "quick_check": qc,
        "journal_mode": con.execute("PRAGMA journal_mode").fetchone()[0],
        "page_count": con.execute("PRAGMA page_count").fetchone()[0],
        "freelist_count": con.execute("PRAGMA freelist_count").fetchone()[0],
        "table_count": con.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchone()[0],
        "view_count": con.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='view'").fetchone()[0],
        "counts": {},
    }
    for t in KEY_TABLES:
        try:
            out["counts"][t] = con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        except sqlite3.Error:
            pass
    con.close()
    if qc != "ok":
        raise RuntimeError(f"quick_check 异常: {qc}")
    return out


def create(dest: Path, workspace: Path) -> None:
    day = datetime.date.today().isoformat()
    dest = dest / day
    dest.mkdir(parents=True, exist_ok=True)
    tmp = ROOT / ".tmp" / "offsite_backup"
    tmp.mkdir(parents=True, exist_ok=True)
    vac = tmp / "gaokao_vacuum.db"
    vac.unlink(missing_ok=True)
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    con.execute("VACUUM INTO ?", (str(vac),))
    con.close()
    st = db_stats(vac)
    print(f"VACUUM INTO：{DB.stat().st_size/1048576:.1f} MB -> {vac.stat().st_size/1048576:.1f} MB "
          f"({st['table_count']} 表 / {st['view_count']} 视图, quick_check={st['quick_check']})", flush=True)

    db_zip = dest / f"gaokao_db_{day}.zip"
    with zipfile.ZipFile(db_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.write(vac, arcname="gaokao.db")
    if zipfile.ZipFile(db_zip).testzip() is not None:
        raise RuntimeError("数据库压缩包完整性检查失败")

    docs: list[tuple[Path, str]] = []
    if workspace.exists():
        for p in sorted(workspace.glob("*.md")):
            docs.append((p, "workspace_decisions/" + p.name))
        mem = workspace / ".workbuddy-ai" / "memory"
        if mem.exists():
            for p in sorted(mem.rglob("*")):
                if p.is_file():
                    docs.append((p, "workspace_memory/" + p.relative_to(mem).as_posix()))
    for rel in REF_FILES:
        p = ROOT / rel
        if p.exists():
            docs.append((p, "repo_reference/" + p.name))
    docs_zip = dest / f"decisions_and_memory_{day}.zip"
    with zipfile.ZipFile(docs_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for p, arc in docs:
            zf.write(p, arcname=arc)
    if zipfile.ZipFile(docs_zip).testzip() is not None:
        raise RuntimeError("文档压缩包完整性检查失败")

    hashes = {
        db_zip.name: sha256(db_zip),
        docs_zip.name: sha256(docs_zip),
        "gaokao.db": sha256(vac),
    }
    lines = [f"{hashes[db_zip.name]}  {db_zip.name}  ({db_zip.stat().st_size} bytes)",
             f"{hashes[docs_zip.name]}  {docs_zip.name}  ({docs_zip.stat().st_size} bytes)",
             f"{hashes['gaokao.db']}  gaokao.db (解压后应为同一哈希)  ({vac.stat().st_size} bytes)"]
    (dest / "SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")

    meta = {"created_at": now, "source_db": str(DB), "source_size_bytes": DB.stat().st_size,
            "vacuum_size_bytes": vac.stat().st_size, "db_zip_bytes": db_zip.stat().st_size,
            "docs_zip_bytes": docs_zip.stat().st_size, "docs_file_count": len(docs),
            "sha256": hashes, **st}
    (dest / "backup_meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    readme = f"""# zhejiangzhiyuan 异地备份（{now}）

## 内容
- `{db_zip.name}`：内含一致性紧凑副本 `gaokao.db`（{vac.stat().st_size/1048576:.1f} MB；压缩后 {db_zip.stat().st_size/1048576:.1f} MB），由 `VACUUM INTO` 生成，无 WAL 依赖，`quick_check={st['quick_check']}`。
- `{docs_zip.name}`：工作区拍板文档、`.workbuddy-ai/memory/` 与仓库 DDL/权威源台账，共 {len(docs)} 个文件。
- `SHA256SUMS.txt` / `backup_meta.json`：哈希与库规模/关键表行数。

## 恢复步骤
1. 下载全部文件到同一目录，按 `SHA256SUMS.txt` 校验两个 zip 的 SHA-256。
2. 解压数据库 zip，校验 `gaokao.db` 哈希，运行 `PRAGMA quick_check;` 确认 `ok`。
3. 停止占用活库的 Web 服务与 ETL 进程；把现有 `data/gaokao.db` 及 `-wal/-shm` 移到安全位置留档。
4. 将解压出的 `gaokao.db` 放到 `data/gaokao.db`，首次连接执行 `PRAGMA journal_mode=WAL;`。
5. 运行 `python tools/healthcheck.py --strict` 与 `python tools/verify_all.py --tier core` 验证。
6. 解压文档 zip，回填工作区根目录与 `.workbuddy-ai/memory/`。

## 安全提示
- 只放只读压缩包，不把活库放进百度网盘同步空间；上传后在网页端确认云端文件存在。
- 云端只存结构化库与决策文档，不上传带第三方版权的 PDF/OCR 原件。
"""
    (dest / "BACKUP_README.md").write_text(readme, encoding="utf-8")

    # 解压复核
    with zipfile.ZipFile(db_zip) as zf:
        zf.extract("gaokao.db", tmp)
    extracted = tmp / "gaokao.db"
    if sha256(extracted) != hashes["gaokao.db"]:
        raise RuntimeError("解压后 gaokao.db 哈希不一致")
    est = db_stats(extracted)
    if est["counts"] != st["counts"]:
        raise RuntimeError("解压后关键表行数不一致")
    extracted.unlink(missing_ok=True)
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"备份完成并复核通过：{dest}（DB zip {db_zip.stat().st_size/1048576:.1f} MB，"
          f"文档 zip {docs_zip.stat().st_size/1024:.1f} KB）", flush=True)


def verify(dest: Path) -> int:
    if not dest.is_dir():
        raise SystemExit(f"备份目录不存在: {dest}")
    meta = json.loads((dest / "backup_meta.json").read_text(encoding="utf-8"))
    sums_txt = (dest / "SHA256SUMS.txt").read_text(encoding="utf-8") if (dest / "SHA256SUMS.txt").exists() else ""
    sums = {}
    for line in sums_txt.splitlines():
        parts = line.split()
        if len(parts) >= 2 and len(parts[0]) == 64:
            sums[parts[1]] = parts[0]
    hashes = dict(meta.get("sha256", {}))
    for name, want in hashes.items():
        p = dest / name if name.endswith(".zip") else None
        if p is not None and sha256(p) != want:
            print(f"FAIL 哈希不符: {name}")
            return 1
    dzip = next(dest.glob("gaokao_db_*.zip"))
    if zipfile.ZipFile(dzip).testzip() is not None:
        print("FAIL 数据库 zip 损坏")
        return 1
    tmp = ROOT / ".tmp" / "offsite_verify"
    tmp.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dzip) as zf:
        zf.extract("gaokao.db", tmp)
    ex = tmp / "gaokao.db"
    st = db_stats(ex)
    want_db = hashes.get("gaokao.db") or sums.get("gaokao.db")
    want_counts = meta.get("counts") or meta.get("key_counts")
    ok = (want_db is None or sha256(ex) == want_db) and (want_counts is None or st["counts"] == want_counts)
    print(f"{'PASS' if ok else 'FAIL'}  {dest}  解压 SHA-256 / quick_check / "
          f"{len(st['counts'])} 张关键表行数核对")
    ex.unlink(missing_ok=True)
    try:
        tmp.rmdir()
    except OSError:
        pass
    return 0 if ok else 1


def retention(root: Path, keep_months: int = 3) -> int:
    """只读巡检：列出最近 N 个自然月版本与超期候选，不自动删除同步目录文件。

    百度网盘同步空间属个人目录且双向同步，自动删除有误删并传播到云端的风险；
    超期版本须由用户逐项确认后通过资源管理器移入回收站。
    """
    if not root.is_dir():
        raise SystemExit(f"备份根目录不存在: {root}")
    today = datetime.date.today()
    m = today.month - keep_months + 1
    y = today.year
    while m <= 0:
        m += 12
        y -= 1
    cutoff = datetime.date(y, m, 1)
    keep, expired = [], []
    for p in sorted(root.iterdir()):
        if not p.is_dir():
            continue
        try:
            d = datetime.date.fromisoformat(p.name)
        except ValueError:
            continue
        size = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
        (keep if d >= cutoff else expired).append((p.name, size))
    print(f"保留策略：最近 {keep_months} 个自然月（>= {cutoff.isoformat()}）")
    for name, size in keep:
        print(f"  KEEP    {name}  ({size/1048576:.1f} MB)")
    for name, size in expired:
        print(f"  EXPIRED {name}  ({size/1048576:.1f} MB)  ← 需人工确认后移入回收站，本工具不自动删除")
    print(f"合计：保留 {len(keep)} 份、超期候选 {len(expired)} 份")
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(description="异地备份与校验")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="生成当日异地备份包")
    c.add_argument("--dest", type=Path, default=DEFAULT_SYNC)
    c.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    v = sub.add_parser("verify", help="复核已有备份包")
    v.add_argument("path", type=Path)
    r = sub.add_parser("retention", help="只读巡检最近 N 个月版本（不自动删除）")
    r.add_argument("--dest", type=Path, default=DEFAULT_SYNC)
    r.add_argument("--keep-months", type=int, default=3)
    args = ap.parse_args()
    if args.cmd == "create":
        create(args.dest, args.workspace)
    elif args.cmd == "verify":
        sys.exit(verify(args.path))
    else:
        sys.exit(retention(args.dest, args.keep_months))


if __name__ == "__main__":
    main()
