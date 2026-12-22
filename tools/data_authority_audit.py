"""数据准确性 / 权威性适时核查（只读）。

核查三件事：
  1. 来源主体：URL 主机是否在 data/registry/authority_sources.csv 白名单里；
     官微 / jysd 必须是 conditional 且有对应清单自证。
  2. 口径一致：G-06 明细行数、计划合计与清单中的官方总量一致。
  3. 证据在场：人工转录 / 官方微信恢复的本地证据文件必须存在。

不联网、不改库。适合在每次 ETL --apply 后、每次发布前、每周定时跑。
"""
from __future__ import annotations

import argparse
import csv
import json
import sqlite3
import sys
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
REGISTRY = ROOT / "data" / "registry" / "authority_sources.csv"
AUDIT_DIR = ROOT / "data" / "audit"
MANIFESTS = [
    ROOT / "data" / "g06" / "verified_recovery_2026.json",
    ROOT / "data" / "g06" / "manual_transcription_2026.json",
]
OFFICIAL_URLS = ROOT / "data" / "employment" / "official_urls.json"
INDEX_JSON = ROOT / "data" / "employment" / "employment_report_index.json"
EXAM_TOPICS = [ROOT / "data" / "g06" / f"topic_sources_{y}.json"
               for y in (2024, 2025, 2026)]


def load_registry() -> list[dict]:
    with REGISTRY.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def host_of(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url or "").hostname or "").lower()
    except ValueError:
        return ""


def match_host(host: str, pattern: str) -> bool:
    p = pattern.strip().lower()
    if not p or not host:
        return False
    if p.startswith("*."):
        return host.endswith(p[1:])
    return host == p or host.endswith("." + p)


def classify(host: str, registry: list[dict]) -> dict | None:
    for row in registry:
        if any(match_host(host, p) for p in row["host_or_url_pattern"].split(";")):
            return row
    return None


def load_manifests() -> dict[str, dict]:
    out: dict[str, dict] = {}
    for fp in MANIFESTS:
        if not fp.exists():
            continue
        data = json.loads(fp.read_text(encoding="utf-8"))
        for e in data.get("entries", []):
            out[e["charter_url"]] = {"entry": e, "manifest": fp.name}
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--strict", action="store_true",
                    help="出现任何 ERROR 时退出码非 0")
    args = ap.parse_args()

    registry = load_registry()
    by_url = load_manifests()
    # 考试院官方专题直接给出的校方官微链接，也算已核验（发布主体由考试院背书）。
    topic_urls: set[str] = set()
    for fp in EXAM_TOPICS:
        if fp.exists():
            for x in json.loads(fp.read_text(encoding="utf-8")).get("sources", []):
                if x.get("charter_url"):
                    topic_urls.add(x["charter_url"])
    jysd_verified: set[str] = set()
    if OFFICIAL_URLS.exists():
        for e in json.loads(OFFICIAL_URLS.read_text(encoding="utf-8")):
            if e.get("verify_via"):
                jysd_verified.add(host_of(e.get("url", "")))

    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    errors: list[str] = []
    warnings: list[str] = []
    stats = {"g06_sources": 0, "g06_items": 0, "employment_metrics": 0,
             "authority_ok": 0, "authority_conditional": 0,
             "employment_quarantined": 0,
             "manifest_total_checks": 0, "evidence_checks": 0}
    # --- G-06 来源主体与总量 ---
    for src in con.execute("SELECT * FROM g06_plan_source"):
        stats["g06_sources"] += 1
        url = src["charter_url"] or ""
        host = host_of(url)
        n, total = con.execute(
            "SELECT count(*), coalesce(sum(plan_count),0) FROM g06_plan_item WHERE source_id=?",
            (src["source_id"],)).fetchone()
        stats["g06_items"] += n
        row = classify(host, registry)
        if not row:
            errors.append(f"G-06 source {src['source_id']} 主机未登记: {host} ({url[:80]})")
            continue
        allowed = row["allowed_in_engines"]
        if allowed == "yes":
            stats["authority_ok"] += 1
        elif allowed == "conditional":
            stats["authority_conditional"] += 1
            if host == "mp.weixin.qq.com" and url not in by_url and url not in topic_urls:
                errors.append(f"G-06 官微来源 {src['source_id']} 无恢复清单自证: {url[:80]}")
            if host.endswith(".jysd.com") and host not in jysd_verified:
                errors.append(f"G-06 jysd 来源 {src['source_id']} 未通过官网核验: {host}")
        else:
            errors.append(f"G-06 来源 {src['source_id']} 使用非权威主机: {host}")

        if src["parse_status"] == "ok" and (n == 0 or n != src["item_count"]):
            errors.append(f"G-06 source {src['source_id']} item_count={src['item_count']} 实际={n}")
        if url in by_url:
            e = by_url[url]["entry"]
            counts = []
            for x in e.get("rows", []):
                # 新清单是 dict；早期人工转录清单是 [类别,专业,计划数,选考,学费]。
                counts.append(int(x["plan_count"] if isinstance(x, dict) else x[2]))
            if counts:
                stats["manifest_total_checks"] += 1
                if sum(counts) != int(e["official_total"]):
                    errors.append(f"清单合计错误: {e['school']} {sum(counts)} != {e['official_total']}")
                if n != len(counts) or total != int(e["official_total"]):
                    errors.append(
                        f"落库与清单不符: {e['school']} {n}/{total} vs {len(counts)}/{e['official_total']}")
            for key in ("local_text", "local_image"):
                if e.get(key):
                    stats["evidence_checks"] += 1
                    if not (ROOT / e[key]).exists():
                        errors.append(f"证据文件缺失: {e[key]}")

    # --- 就业指标来源主体 ---
    # ★ 已隔离（note 含 [QUARANTINED]）的指标不再计入权威性错误，但仍逐条计数，
    #   避免「降级即消失」——隔离不等于核验通过，必须能在报告里看到还有多少行待回采。
    stats["employment_quarantined"] = 0
    for r in con.execute(
            "SELECT source_url, count(*) n, "
            "sum(CASE WHEN coalesce(note,'') LIKE '%[QUARANTINED]%' THEN 1 ELSE 0 END) q "
            "FROM ref_employment_metric GROUP BY source_url"):
        url = r["source_url"] or ""
        stats["employment_metrics"] += r["n"]
        host = host_of(url)
        row = classify(host, registry)
        live = r["n"] - (r["q"] or 0)
        stats["employment_quarantined"] += (r["q"] or 0)
        if not live:
            continue
        if not row:
            errors.append(f"就业指标来源未登记: {host} ({url[:80]}) × {live}")
        elif row["allowed_in_engines"] == "no":
            errors.append(f"就业指标使用非权威主机: {host} × {live}")
        elif row["allowed_in_engines"] == "conditional" and host.endswith(".jysd.com"):
            if host not in jysd_verified:
                errors.append(f"就业指标 jysd 未通过官网核验: {host} × {live}")
            else:
                stats["authority_conditional"] += 1
        else:
            stats["authority_ok"] += 1

    # --- 专业级就业指标来源主体 ---
    # ★ 此前只审计了校级 ref_employment_metric，完全漏掉 ref_major_employment。
    #   而前端详情页展示的正是专业级数据：1553 行里 1118 行（72%）挂 huaue，
    #   全部以 medium/media_quote 直接呈现给用户，未经任何权威性拦截。
    #   只查校级等于「体检了不被展示的表，放过真正被展示的表」。
    stats["major_employment_metrics"] = 0
    stats["major_employment_quarantined"] = 0
    stats["major_employment_superseded"] = 0
    # ★ 隔离行不是一个口径：重复冗余、原件阻断、口径错值必须分开报，
    #   否则把 661 条「已有官方覆盖的冗余」算成待回采缺口，排期会失真。
    stats["major_employment_q_duplicate"] = 0
    stats["major_employment_q_blocked"] = 0
    stats["major_employment_q_caliber"] = 0
    for r in con.execute(
            "SELECT source_url, count(*) n, "
            "sum(CASE WHEN coalesce(note,'') LIKE '%[QUARANTINED]%' THEN 1 ELSE 0 END) q, "
            "sum(CASE WHEN coalesce(note,'') LIKE '%[SUPERSEDED]%' THEN 1 ELSE 0 END) s, "
            "sum(CASE WHEN coalesce(note,'') LIKE '%[QUARANTINED]%' "
            "         AND coalesce(note,'') LIKE '%重复回采%' THEN 1 ELSE 0 END) q_dup, "
            "sum(CASE WHEN coalesce(note,'') LIKE '%[QUARANTINED]%' "
            "         AND coalesce(note,'') LIKE '%huaue%' THEN 1 ELSE 0 END) q_blocked "
            "FROM ref_major_employment GROUP BY source_url"):
        url = r["source_url"] or ""
        stats["major_employment_metrics"] += r["n"]
        stats["major_employment_quarantined"] += (r["q"] or 0)
        stats["major_employment_superseded"] += (r["s"] or 0)
        stats["major_employment_q_duplicate"] += (r["q_dup"] or 0)
        stats["major_employment_q_blocked"] += (r["q_blocked"] or 0)
        stats["major_employment_q_caliber"] += max(
            0, (r["q"] or 0) - (r["q_dup"] or 0) - (r["q_blocked"] or 0))
        host = host_of(url)
        row = classify(host, registry)
        # 已被同表代表行覆盖的切片不再单独计入权威性错误（它们不展示），
        # 但仍逐条计数 —— 与隔离同理，降级不能变成消失。
        live = r["n"] - (r["q"] or 0) - (r["s"] or 0)
        if not live:
            continue
        if not row:
            errors.append(f"专业就业指标来源未登记: {host} ({url[:80]}) × {live}")
        elif row["allowed_in_engines"] == "no":
            errors.append(f"专业就业指标使用非权威主机: {host} × {live}")
        elif row["allowed_in_engines"] == "conditional" and host.endswith(".jysd.com"):
            if host not in jysd_verified:
                errors.append(f"专业就业指标 jysd 未通过官网核验: {host} × {live}")
            else:
                stats["authority_conditional"] += 1
        else:
            stats["authority_ok"] += 1
    # --- D 级社会评价标签：必须与非官方、禁入引擎的台账一致 ---
    stats["reputation_labels"] = 0
    d_sources = {r["source_id"] for r in registry if r["authority_level"] == "D"}
    has_rep = bool(con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ref_school_reputation'"
    ).fetchone())
    if has_rep:
        for r in con.execute(
                "SELECT source_url, authority_level, is_official, use_in_engine, count(*) n "
                "FROM ref_school_reputation GROUP BY 1,2,3,4"):
            stats["reputation_labels"] += r["n"]
            if r["authority_level"] != "D" or r["is_official"] or r["use_in_engine"]:
                errors.append(
                    f"D级标签越权: {r['source_url']} level={r['authority_level']} "
                    f"official={r['is_official']} engine={r['use_in_engine']} × {r['n']}")
            row = classify(host_of(r["source_url"]), registry)
            if not row:
                errors.append(f"D级标签来源未登记: {r['source_url']} × {r['n']}")
            elif row["authority_level"] != "D" or row["allowed_in_engines"] != "no":
                errors.append(f"D级标签来源被误设为可用: {row['source_id']}")
        # 标签台账必须存在且全部标注 no；否则「非官方」只是口头承诺
        rep_manifest = ROOT / "data" / "registry" / "reputation_sources.json"
        if stats["reputation_labels"] and not rep_manifest.exists():
            errors.append("D级标签有数据但缺 reputation_sources.json 溯源台账")
        elif rep_manifest.exists():
            for e in json.loads(rep_manifest.read_text(encoding="utf-8")):
                if e.get("authority_level") != "D" or e.get("allowed_in_engines") != "no":
                    errors.append(f"D级标签台账越权: {e.get('source_id')} {e.get('year')}")
        if not d_sources:
            warnings.append("权威源台账未登记任何 D 级第三方评价源")
    elif stats["employment_metrics"]:
        warnings.append("ref_school_reputation 表缺失，D级社会评价未被审计")

    # --- 学科级 D 级社会评价（软科中国最好学科排名）：同一套隔离铁律 ---
    stats["discipline_reputation_labels"] = 0
    has_dcsr = bool(con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ref_discipline_reputation'"
    ).fetchone())
    if has_dcsr:
        for r in con.execute(
                "SELECT source_url, authority_level, is_official, use_in_engine, count(*) n "
                "FROM ref_discipline_reputation GROUP BY 1,2,3,4"):
            stats["discipline_reputation_labels"] += r["n"]
            if r["authority_level"] != "D" or r["is_official"] or r["use_in_engine"]:
                errors.append(
                    f"学科D级标签越权: {r['source_url']} level={r['authority_level']} "
                    f"official={r['is_official']} engine={r['use_in_engine']} × {r['n']}")
            row = classify(host_of(r["source_url"]), registry)
            if not row:
                errors.append(f"学科D级标签来源未登记: {r['source_url']} × {r['n']}")
            elif row["authority_level"] != "D" or row["allowed_in_engines"] != "no":
                errors.append(f"学科D级标签来源被误设为可用: {row['source_id']}")
        # 学科排名不得自动映射到 A 级学科评估表（口径不同：研究生一级学科 vs 评估等级）
        if stats["discipline_reputation_labels"]:
            cross = con.execute(
                "SELECT COUNT(*) FROM ref_discipline_reputation r "
                "JOIN ref_discipline_eval e ON e.school_id=r.school_id "
                "AND e.discipline_name=r.discipline_name").fetchone()[0]
            stats["dcsr_eval_name_overlap"] = cross
    elif has_rep:
        warnings.append("ref_discipline_reputation 表缺失，学科级 D 级社会评价未被审计")

    # --- 一流本科专业建设点（教育部「双万计划」官方名单，分省公开）---
    stats["first_class_major_rows"] = 0
    has_fcm = bool(con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ref_first_class_major'"
    ).fetchone())
    if has_fcm:
        for r in con.execute(
                "SELECT source_url, province, batch_year, count(*) n "
                "FROM ref_first_class_major GROUP BY 1,2,3"):
            stats["first_class_major_rows"] += r["n"]
            row = classify(host_of(r["source_url"]), registry)
            if not row:
                errors.append(f"一流专业名单来源未登记: {r['source_url']} × {r['n']}")
            elif row["authority_level"] != "A":
                errors.append(f"一流专业名单来源等级不是 A: {row['source_id']}"
                              f"={row['authority_level']}")
        bad = con.execute(
            "SELECT COUNT(*) FROM ref_first_class_major "
            "WHERE (match_status='matched' AND school_id IS NULL) "
            "OR (match_status='unmatched' AND school_id IS NOT NULL)").fetchone()[0]
        if bad:
            errors.append(f"一流专业名单匹配状态与 school_id 不一致 {bad} 行")
        orphan = con.execute(
            "SELECT COUNT(*) FROM ref_first_class_major f "
            "LEFT JOIN core_school s ON s.school_id=f.school_id "
            "WHERE f.school_id IS NOT NULL AND s.school_id IS NULL").fetchone()[0]
        if orphan:
            errors.append(f"一流专业名单挂接了不存在的 school_id {orphan} 行")
    else:
        warnings.append("ref_first_class_major 表缺失，一流本科专业名单未被审计")

    con.close()

    # --- 就业报告索引层来源主体 ---
    # ★ 第三处盲区：只查指标表，不查「指标从哪份报告来的」。
    #   索引层 100% 挂 huaue 时，即便指标行全部标成官方，溯源链第一环仍是第三方转载站。
    #   索引层只判「证据等级」，不算 ERROR（历史存量，已在 P1 逐步替换），
    #   但必须可见，否则「官方化」会变成一句无法验证的口号。
    idx_stats = {"total": 0, "official": 0, "official_pdf": 0,
                 "huaue": 0, "other": 0}
    if INDEX_JSON.exists():
        try:
            idx = json.loads(INDEX_JSON.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            idx = []
        for e in idx:
            idx_stats["total"] += 1
            src = e.get("index_source") or "other"
            if src in ("official", "official_pdf", "huaue"):
                idx_stats[src] += 1
            else:
                idx_stats["other"] += 1
            if src in ("official", "official_pdf"):
                host = host_of(e.get("url", ""))
                if not host:
                    warnings.append(f"就业索引无 URL: {e.get('school')} {e.get('title','')[:30]}")
                elif host.endswith(".jysd.com") and host not in jysd_verified:
                    warnings.append(f"就业索引 jysd 未核验: {host}（{e.get('school')}）")
    stats["employment_index"] = idx_stats

    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "registry": str(REGISTRY.relative_to(ROOT)),
        "stats": stats,
        "errors": errors,
        "warnings": warnings,
        "result": "PASS" if not errors else "FAIL",
    }
    AUDIT_DIR.mkdir(parents=True, exist_ok=True)
    fp = AUDIT_DIR / f"authority_audit_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    fp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"权威性审计: {report['result']}")
    print(f"  G-06 源 {stats['g06_sources']} / 明细 {stats['g06_items']} / 清单总量核验 {stats['manifest_total_checks']} / 证据文件 {stats['evidence_checks']}")
    print(f"  就业指标 {stats['employment_metrics']} 行；直采 {stats['authority_ok']} / 条件采信 {stats['authority_conditional']}"
          f" / 已隔离待回采 {stats['employment_quarantined']}")
    print(f"  专业级就业指标 {stats['major_employment_metrics']} 行；隔离待回采 "
          f"{stats['major_employment_quarantined']}（原件阻断 "
          f"{stats['major_employment_q_blocked']} / 口径待重解析 "
          f"{stats['major_employment_q_caliber']} / 重复待清理 "
          f"{stats['major_employment_q_duplicate']}）/ 同表冗余已覆盖 "
          f"{stats['major_employment_superseded']}")
    ix = stats["employment_index"]
    if ix["total"]:
        print(f"  就业报告索引 {ix['total']} 条；官方正文页 {ix['official']} / 官方 PDF "
              f"{ix['official_pdf']} / huaue 待替换 {ix['huaue']} / 其他 {ix['other']}"
              f"（官方占比 {(ix['official'] + ix['official_pdf']) / ix['total']:.1%}）")
    print(f"  D级社会评价标签 {stats['reputation_labels']} 行（非官方 / 禁止入引擎）")
    print(f"  学科级D级社会评价 {stats['discipline_reputation_labels']} 行（非官方 / 禁止入引擎）"
          + (f" / 与A级学科评估同名重叠 {stats['dcsr_eval_name_overlap']}"
             if stats.get("dcsr_eval_name_overlap") else ""))
    print(f"  一流本科专业建设点 {stats['first_class_major_rows']} 行（教育部官方名单，分省公开 + 部属高校校方公布）")
    print(f"  错误 {len(errors)} / 警告 {len(warnings)}")
    for e in errors[:20]:
        print("  ERROR", e)
    print(f"报告: {fp}")
    return 1 if (errors and args.strict) else 0


if __name__ == "__main__":
    raise SystemExit(main())
