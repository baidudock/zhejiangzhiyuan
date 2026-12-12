"""legacy 目录统一迁移到 data/（复制 → 哈希校验 → 报告，删除另步）。

设计原则（与 data/registry/DATA_LAYOUT.md 一致）：
  1. 默认 dry-run；只有 --apply 才复制。
  2. **绝不自动删除**。--apply 只做「复制 + 逐文件 SHA-256 校验」，
     原件留在原地；删原件必须另跑 --delete-verified，且只在全部校验通过后才动。
  3. 目标已存在且内容不同 → 冲突，跳过并报告，绝不覆盖。
  4. 代码引用不改（本轮）：`etl/` 里 16 个文件写死了 `ROOT/"raw"/...`，
     一次性改路径会把「可回滚」变成「必须一次成功」。迁移完成、回归通过后
     再单独改引用，见 DATA_LAYOUT.md 铁律 1。

用法：
    python tools/data_migrate_legacy.py                       # 只读盘点
    python tools/data_migrate_legacy.py --apply               # 复制 + 校验
    python tools/data_migrate_legacy.py --delete-verified     # 删除已校验原件
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "data" / "registry" / "legacy_migration_manifest.json"

# (源, 目标, 说明)。目标必须在 data/ 下；源可以是目录或文件。
PLAN: list[tuple[str, str, str]] = [
    ("raw/plan", "data/raw/plan", "考试院投档册/一分一段/选考原始文件（etl 直接引用）"),
    ("raw/xk", "data/raw/xk", "选考科目要求原始 PDF/HTML/JSON（etl/subject_req.py 引用）"),
    ("raw/2026", "data/raw/2026", "2026 一段投档线与一分一段官方原件（etl/build.py 引用）"),
    ("raw/civil", "data/raw/civil", "公务员体检标准 doc/txt（etl/civil_servant_rules.py 引用）"),
    ("pdf_images", "data/raw/pdf_images", "历史 PDF 逐页图（OCR 中间产物）"),
    ("2025", "data/raw/2025", "2025 高校名单与一段投档线 xls"),
    ("out", "data/exports", "历史方案导出物（可再生）"),
    ("gaokao_system", "data/legacy/gaokao_system", "已过期原型（仅留档）"),
    ("全国普通高等学校名单.xls", "data/raw/school_lists/全国普通高等学校名单.xls",
     "教育部高校名单（etl/build.py 引用）"),
    ("全国成人高等学校名单.xls", "data/raw/school_lists/全国成人高等学校名单.xls",
     "教育部成人高校名单"),
    ("在浙招生高校名单.xlsx", "data/raw/school_lists/在浙招生高校名单.xlsx",
     "在浙招生院校清单"),
    ("高校层次名单.xlsx", "data/raw/school_lists/高校层次名单.xlsx",
     "985/211/双一流名单（etl/build.py 引用）"),
    ("gaokao_integrated_schools.xlsx", "data/raw/school_lists/gaokao_integrated_schools.xlsx",
     "历史整合院校表"),
    ("page_1.png", "data/raw/school_lists/page_1.png", "历史示例截图"),
    ("page_2.png", "data/raw/school_lists/page_2.png", "历史示例截图"),
    ("page_3.png", "data/raw/school_lists/page_3.png", "历史示例截图"),
]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def files_of(src: Path) -> list[Path]:
    if src.is_file():
        return [src]
    return sorted(p for p in src.rglob("*") if p.is_file())


def scan() -> list[dict]:
    items: list[dict] = []
    for rel_src, rel_dst, note in PLAN:
        src = ROOT / rel_src
        dst = ROOT / rel_dst
        if not src.exists():
            items.append({"src": rel_src, "dst": rel_dst, "note": note,
                          "state": "missing", "files": 0, "bytes": 0})
            continue
        files = files_of(src)
        total = sum(p.stat().st_size for p in files)
        base = src if src.is_dir() else src.parent
        conflicts = []
        for p in files:
            rel = p.relative_to(base)
            tgt = (dst / rel) if src.is_dir() else dst
            if tgt.exists() and sha256(tgt) != sha256(p):
                conflicts.append(str(tgt.relative_to(ROOT)))
        items.append({"src": rel_src, "dst": rel_dst, "note": note,
                      "state": "conflict" if conflicts else "ready",
                      "files": len(files), "bytes": total,
                      "conflicts": conflicts[:5]})
    return items


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="复制并校验")
    ap.add_argument("--delete-verified", action="store_true",
                    help="删除清单中已校验通过的原件（高风险，需显式给出）")
    args = ap.parse_args()

    items = scan()
    total_bytes = sum(x["bytes"] for x in items)
    print(f"迁移计划 {len(items)} 项 / {total_bytes / 1024 ** 3:.3f} GiB")
    for x in items:
        flag = {"ready": "OK  ", "conflict": "CONF", "missing": "MISS"}[x["state"]]
        print(f"  {flag} {x['src']:<38} -> {x['dst']:<46} "
              f"{x['files']:>5} 文件 {x['bytes'] / 1024 ** 2:>8.1f} MB")
        for c in x.get("conflicts", []):
            print(f"       冲突（目标已存在且内容不同，不覆盖）: {c}")

    if not args.apply and not args.delete_verified:
        print("\n[DRY-RUN] 未复制、未删除。")
        return 0

    manifest = (json.loads(MANIFEST.read_text(encoding="utf-8"))
                if MANIFEST.exists() else {"entries": []})
    index = {e["src"]: e for e in manifest["entries"]}

    if args.apply:
        copied = verified = 0
        for x in items:
            if x["state"] != "ready":
                print(f"SKIP {x['src']}（{x['state']}）")
                continue
            src = ROOT / x["src"]
            dst = ROOT / x["dst"]
            files = files_of(src)
            base = src if src.is_dir() else src.parent
            hashes = {}
            for p in files:
                rel = p.relative_to(base)
                tgt = (dst / rel) if src.is_dir() else dst
                tgt.parent.mkdir(parents=True, exist_ok=True)
                if not tgt.exists():
                    shutil.copy2(p, tgt)
                    copied += 1
                if sha256(tgt) == sha256(p):
                    verified += 1
                    hashes[str(rel)] = sha256(p)
                else:
                    raise SystemExit(f"校验失败，停止: {p} -> {tgt}")
            index[x["src"]] = {
                "src": x["src"], "dst": x["dst"], "note": x["note"],
                "is_dir": src.is_dir(),
                "files": len(files), "bytes": x["bytes"], "sha256": hashes,
                "verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "deleted": False,
            }
            print(f"COPY {x['src']} -> {x['dst']}（{len(files)} 文件，全部校验通过）")
        manifest["entries"] = list(index.values())
        MANIFEST.parent.mkdir(parents=True, exist_ok=True)
        MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                            encoding="utf-8")
        print(f"\n[APPLIED] 新复制 {copied} 个文件；校验通过 {verified} 个；清单 {MANIFEST}")

    if args.delete_verified:
        deleted = 0
        for src_rel, e in index.items():
            if e.get("deleted"):
                continue
            src = ROOT / src_rel
            if not src.exists():
                e["deleted"] = True
                continue
            dst = ROOT / e["dst"]
            files = files_of(src)
            base = src if src.is_dir() else src.parent
            ok = True
            for p in files:
                rel = p.relative_to(base)
                tgt = (dst / rel) if src.is_dir() else dst
                if not tgt.exists() or sha256(tgt) != sha256(p):
                    ok = False
                    print(f"KEEP 目标缺失或哈希不符，保留原件: {p}")
                    break
            if not ok:
                continue
            if src.is_dir():
                shutil.rmtree(src)
            else:
                src.unlink()
            e["deleted"] = True
            e["deleted_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            deleted += 1
            print(f"DEL  {src_rel}（目标已逐文件校验）")
        manifest["entries"] = list(index.values())
        MANIFEST.write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                            encoding="utf-8")
        print(f"\n[DELETED] {deleted} 项原件已删（目标校验通过）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
