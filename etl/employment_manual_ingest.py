#!/usr/bin/env python3
"""人工过闸落地入口：把「人在浏览器里手动下载的报告」喂进既有 G-19 闸门。

为什么需要这个脚本（2026-12-12）：
  安徽财经大学（`waf_403`）与沈阳大学（`captcha_gate`）的就业质量报告，
  自动化采集拿不到——前者站点对非浏览器 UA 直接 403，后者要过验证码。
  按项目铁律，**不绕行、不伪造 UA、不破解验证码**。
  但「人自己点开浏览器下载」是合法且可审计的路径，缺的只是一个入口：
  把落盘的 PDF/TXT 接回 `employment_discovered_extract.py` 里那两道
  已经过 100+ 份报告验证的口径闸门（`apply_gate` + `apply_strict_gate`）。

本脚本**不新增任何抽取或口径逻辑**：
  - 校级指标：复用 `extract_candidates` + `apply_gate` + `apply_strict_gate`
  - 专业级指标：写回 `data/employment/reports/<school>_<year>[_hash].txt` 后
    交给 `etl/major_employment_extract.py`（它按文件名扫目录），再走
    `etl/major_employment_import.py --apply`
  - 候选合并：复用 `write_outputs`

三种模式：
  scan    只清点 data/employment/reports/inbox/ 里的待处理文件，不动库
  plan    对每个文件跑抽取 + 过闸，打印放行/拒收明细，**不写任何文件**
  apply   同上，并把放行的候选合并进 employment_report_candidates.json，
          把 status 条目标成 ok（含 pdf_path / txt_path / manual=true）

★ 为什么 apply 不直接写库：
  校级入库走 `employment_metric_upsert.py`（只增不改、带业务键冲突报告），
  专业级入库走 `major_employment_import.py`（会整表重灌）。
  这两步都要人看一眼报告再执行，脚本不替人做决定。

用法：
    python etl/employment_manual_ingest.py scan
    python etl/employment_manual_ingest.py plan --school 安徽财经大学
    python etl/employment_manual_ingest.py apply --school 安徽财经大学,沈阳大学
    python etl/employment_manual_ingest.py scan --json

文件名约定（inbox 里的文件靠名字定位学校与届次）：
    <校名>_<届次>.<pdf|txt>          例：安徽财经大学_2023.pdf
    <校名>_<届次>_<任意后缀>.<pdf>    例：沈阳大学_2025_本科.pdf
    校名必须能被 `core_school` 解析（别名/更名会自动归并到 canonical id）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))

DB = ROOT / "data" / "gaokao.db"
REPORTS = ROOT / "data" / "employment" / "reports"
INBOX = REPORTS / "inbox"
STATUS = ROOT / "data" / "employment" / "employment_report_status.json"
CANDIDATES = ROOT / "data" / "employment" / "employment_report_candidates.json"
# 人工落地的台账：每个文件从哪来、SHA-256、过闸多少条、谁拒了什么
LEDGER = ROOT / "data" / "employment" / "manual_ingest_ledger.json"

MIN_TEXT = 200
NAME_RE = re.compile(r"^(?P<school>.+?)_(?P<year>20\d{2})(?:[_\-].*)?$")


def safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", s)[:80]


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def school_index(con: sqlite3.Connection) -> dict[str, str]:
    """校名 → canonical school_id（含更名归并）。"""
    idx: dict[str, str] = {}
    for sid, name, raw, short, merged in con.execute(
            "SELECT school_id, name, name_raw, short_name, merged_into FROM core_school"):
        canon = merged or sid
        for n in (name, raw, short):
            if n and n.strip():
                idx.setdefault(n.strip(), canon)
    return idx


def resolve(name: str, idx: dict[str, str]) -> tuple[str, str]:
    """精确 → 去后缀 → 唯一前缀。歧义宁可失败，不猜。"""
    name = name.strip()
    if name in idx:
        return idx[name], "exact"
    for suffix in ("大学", "学院", "职业技术学院", "职业学院", "学校"):
        if name.endswith(suffix):
            base = name[: -len(suffix)]
            for k, v in idx.items():
                if k.startswith(base) and k != name:
                    return v, f"prefix:{k}"
    hits = {v for k, v in idx.items() if name in k}
    if len(hits) == 1:
        return hits.pop(), "contains"
    return "", "ambiguous" if hits else "not_found"


def scan_inbox(idx: dict[str, str]) -> list[dict]:
    """清点 inbox，解析出 (文件, 校名, 届次, 是否可识别)。"""
    INBOX.mkdir(parents=True, exist_ok=True)
    out = []
    for p in sorted(INBOX.iterdir()):
        if not p.is_file() or p.suffix.lower() not in (".pdf", ".txt"):
            continue
        m = NAME_RE.match(p.stem)
        rec = {"file": p.name, "path": str(p), "size": p.stat().st_size,
               "school": None, "school_id": None, "grad_year": None,
               "parse": None, "ok": False}
        if not m:
            rec["parse"] = "文件名不符合「校名_届次.pdf」"
            out.append(rec)
            continue
        rec["school"] = m.group("school")
        rec["grad_year"] = int(m.group("year"))
        sid, how = resolve(rec["school"], idx)
        rec["school_id"], rec["parse"] = sid, how
        rec["ok"] = bool(sid) and p.suffix.lower() in (".pdf", ".txt")
        out.append(rec)
    return out


def read_pdf(p: Path) -> tuple[str, int, bool]:
    """文本层优先，不足则逐页 OCR（与 employment_discovered_extract 同源）。"""
    from employment_discovered_extract import pdf_text, ocr_pdf
    text, pages = pdf_text(p)
    if len(re.sub(r"\s+", "", text)) < MIN_TEXT:
        text = ocr_pdf(p)
        return text, pages, True
    return text, pages, False


def extract_one(path: Path, school: str, year: int, src_url: str,
                title: str) -> dict:
    """跑既有闸门，返回放行/拒收明细。不写任何文件。"""
    from employment_report_import import extract_candidates
    from employment_discovered_extract import apply_gate, apply_strict_gate

    if path.suffix.lower() == ".pdf":
        text, pages, ocr = read_pdf(path)
    else:
        text = path.read_text(encoding="utf-8", errors="ignore")
        pages, ocr = 0, False

    n = len(re.sub(r"\s+", "", text))
    flat = re.sub(r"\s+", "", text)
    rec = {"school": school, "grad_year": year, "title": title}
    raw_cands: list[dict] = []
    extract_candidates(text, rec, year, src_url, title, raw_cands)
    kept1, drop1 = apply_gate(raw_cands, flat)
    kept, drop2 = apply_strict_gate(kept1, flat)
    return {"text": text, "chars": n, "pages": pages, "ocr": ocr,
            "raw": len(raw_cands), "kept": kept, "dropped": drop1 + drop2}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=("scan", "plan", "apply"))
    ap.add_argument("--school", default="", help="只处理指定校名（逗号分隔）")
    ap.add_argument("--source", default="", help="原件来源说明；默认「浏览器手动下载」，"
                    "从官方索引页正常取回时务必显式写明")
    ap.add_argument("--source-url", default="", help="status 无同校同届条目时，"
                    "显式写入校方原文页 URL（候选的 source_url 不能为空）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    idx = school_index(con)
    items = scan_inbox(idx)
    only = {s.strip() for s in args.school.split(",") if s.strip()}
    if only:
        items = [x for x in items if x["school"] in only]

    if args.mode == "scan":
        if args.json:
            print(json.dumps({"inbox": str(INBOX), "items": items},
                             ensure_ascii=False, indent=1))
            return 0
        print(f"待处理目录 {INBOX.relative_to(ROOT)}（{len(items)} 个文件）")
        if not items:
            print("  空。把浏览器里下载的报告按「校名_届次.pdf」命名后放进该目录。")
            return 0
        for x in items:
            flag = "OK  " if x["ok"] else "FAIL"
            print(f"  [{flag}] {x['file']:42s} {x['size']/1024:8.0f}KB "
                  f"→ {x['school'] or '?'} {x['grad_year'] or '?'} "
                  f"({x['parse']})")
        bad = [x for x in items if not x["ok"]]
        if bad:
            print(f"\n{len(bad)} 个文件无法定位，先按约定改名再跑 plan/apply。")
        return 0 if not bad else 1

    todo = [x for x in items if x["ok"]]
    if not todo:
        print("没有可处理的文件。先跑 scan 看清单。")
        return 1

    statuses = json.loads(STATUS.read_text(encoding="utf-8"))
    cands = json.loads(CANDIDATES.read_text(encoding="utf-8")) if CANDIDATES.exists() else []
    ledger = json.loads(LEDGER.read_text(encoding="utf-8")) if LEDGER.exists() else []
    st_by = {(s.get("school"), s.get("grad_year")): s for s in statuses}
    # ★ 2026-12-15：NCSS 发现→校方原件回源的条目还没有 status，
    #   从取回台账里拿「校方原文页 / PDF 直链」，保证候选 source_url 非空且可追溯。
    fetch_by = {(e.get("school"), e.get("grad_year")): e
                for e in ledger
                if e.get("action") == "ncss_source_fetch"
                and e.get("result") == "downloaded"}

    total_kept = 0
    report = []
    for i, x in enumerate(todo, 1):
        p = Path(x["path"])
        st = st_by.get((x["school"], x["grad_year"])) or {}
        fx = fetch_by.get((x["school"], x["grad_year"])) or {}
        src_url = (st.get("official_url") or st.get("pdf_url")
                   or fx.get("entry") or fx.get("url")
                   or args.source_url or "")
        title = st.get("title") or f"{x['school']}{x['grad_year']}届毕业生就业质量报告"
        try:
            r = extract_one(p, x["school"], x["grad_year"], src_url, title)
        except Exception as e:  # noqa: BLE001
            print(f"  [{i}] {x['school'][:14]:16s} 抽取失败 {type(e).__name__}: {e}")
            report.append({"school": x["school"], "error": f"{type(e).__name__}: {e}"})
            continue
        if r["chars"] < MIN_TEXT:
            print(f"  [{i}] {x['school'][:14]:16s} 正文过短 {r['chars']} 字，跳过"
                  "（若是扫描版 PDF，确认 OCR 可用后再试）")
            report.append({"school": x["school"], "error": f"正文过短 {r['chars']} 字"})
            continue
        total_kept += len(r["kept"])
        print(f"  [{i}] {x['school'][:14]:16s} {r['chars']:6d}字"
              f"{'（OCR）' if r['ocr'] else ''} 候选 {r['raw']}→过闸 {len(r['kept'])}"
              + (f"（拒 {len(r['dropped'])}）" if r["dropped"] else ""))
        for d in r["kept"]:
            print(f"        ✓ {d['metric_code']:20s} {d['value']:>8} {d.get('label','')[:20]}")
        for d in r["dropped"][:8]:
            print(f"        ✗ {d['metric_code']:20s} {d['value']:>8} {d.get('gate','')[:44]}")

        if args.mode != "apply":
            report.append({"school": x["school"], "kept": len(r["kept"]),
                           "dropped": len(r["dropped"])})
            continue

        # ── apply：落盘正文 + 合并候选 + 改 status + 记台账 ──
        tag = safe_name(f"{x['school']}_{x['grad_year']}")
        txt_path = REPORTS / f"{tag}.txt"
        txt_path.write_text(r["text"], encoding="utf-8")
        pdf_path = ""
        if p.suffix.lower() == ".pdf":
            dst = REPORTS / f"{tag}.pdf"
            if p.resolve() != dst.resolve():
                shutil.copy2(p, dst)
            pdf_path = str(dst)

        before = len(cands)
        from employment_report_import import write_outputs
        cands.extend(r["kept"])
        entry = st_by.get((x["school"], x["grad_year"]))
        if entry is None:
            entry = {"school": x["school"], "grad_year": x["grad_year"],
                     "title": title,
                     "source_type": "ncss_discovery" if fx else "official_school",
                     "official_url": src_url or None,
                     "pdf_url": (fx.get("url") if fx else None),
                     "index_url": src_url or None}
            statuses.append(entry)
            st_by[(x["school"], x["grad_year"])] = entry
        elif entry.get("status") == "ok" and not entry.get("manual"):
            # 已经采集成功的条目被人工件覆盖：不是错误，但必须让人看见，
            # 否则「谁把已有 ok 改成了别的文本」无从追溯。
            print(f"        注意：该校该届原为自动采集 ok，现被人工件覆盖"
                  f"（原 pdf={Path(entry.get('pdf_path') or '').name}）")
        entry.update(
            status="ok", manual=True, text_chars=r["chars"], pages=r["pages"],
            ocr=bool(r["ocr"]), txt_path=str(txt_path),
            pdf_path=pdf_path or entry.get("pdf_path"),
            gate_kept=len(r["kept"]), gate_dropped=len(r["dropped"]),
            # ★ 人工落地必须留下「谁下的、哪来的」：原文件名 + SHA-256。
            manual_source=args.source or "浏览器手动下载（WAF/验证码阻断，未绕行）",
            manual_file=x["file"], manual_sha256=sha256(p),
            # 人工进度是事实：原件落地后从 pending 变 dropped_in，
            # 但 terminal_reason 保留到入库核验完成才清，缺口页不会提前报「已解决」。
            manual_status="dropped_in",
            manual_next="PDF 已落地，待人工核对报告后执行既有入库脚本")
        entry["gate_detail"] = [
            {"metric": d["metric_code"], "value": d["value"],
             "why": d.get("gate"), "snippet": (d.get("snippet") or "")[:70]}
            for d in r["dropped"][:40]]
        write_outputs(statuses, cands)
        # write_outputs 内部会按业务键去重，所以「新增」要重新读盘再数，
        # 不能用 len(cands)-before（重复候选会被算成新增，台账会虚高）。
        after = len(json.loads(CANDIDATES.read_text(encoding="utf-8")))
        ledger.append({
            "school": x["school"], "school_id": x["school_id"],
            "grad_year": x["grad_year"], "file": x["file"],
            "sha256": entry["manual_sha256"], "chars": r["chars"],
            "kept": len(r["kept"]), "dropped": len(r["dropped"]),
            "candidates_added": after - before,
            "source_url": src_url,
            "provenance": args.source or "浏览器手动下载（WAF/验证码阻断，未绕行）",
        })
        LEDGER.write_text(json.dumps(ledger, ensure_ascii=False, indent=1),
                          encoding="utf-8")
        report.append({"school": x["school"], "kept": len(r["kept"]),
                       "dropped": len(r["dropped"]), "applied": True})

    print(f"\n合计过闸候选 {total_kept} 条")
    if args.mode != "apply":
        print("plan 模式：未写任何文件。确认无误后加 apply。")
        return 0
    print("已写：reports/*.txt、employment_report_candidates.json、status、"
          f"{LEDGER.name}")
    print("\n下一步（人工确认后执行）：")
    print("  python etl/employment_metric_upsert.py            # 校级：干跑看冲突")
    print("  python etl/employment_metric_upsert.py --apply    # 校级：只增不改")
    print("  python etl/major_employment_extract.py            # 专业级：扫 reports/*.txt")
    print("  python etl/major_employment_import.py             # 专业级：干跑")
    print("  python tools/healthcheck.py --strict              # 体检必须 0")
    if args.json:
        print(json.dumps({"items": report}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
