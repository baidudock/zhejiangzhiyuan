"""把 P3 数据治理的实测状态登记进 ops_data_issue（幂等 upsert）。

只登记「有实测数字、可复核」的条目，不写预估。重复执行只更新描述，不新增行。
用法：python tools/register_governance_issues.py [--apply]   （默认 dry-run）
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "gaokao.db"
AUDIT_DIR = ROOT / "data" / "audit"
SLIM_DIR = ROOT / "data" / "slim"


def latest_json(folder: Path, pattern: str) -> dict | None:
    files = sorted(folder.glob(pattern))
    if not files:
        return None
    return json.loads(files[-1].read_text(encoding="utf-8"))


def build_rows() -> list[dict]:
    audit = latest_json(AUDIT_DIR, "authority_audit_*.json") or {}
    slim = latest_json(SLIM_DIR, "slim_report_*.json") or {}
    st = audit.get("stats", {})
    cur_gib = round(slim.get("current_bytes", 0) / 1024 ** 3, 3)
    proj_gib = round(slim.get("projected_bytes", 0) / 1024 ** 3, 3)
    tgt_gib = round(slim.get("target_bytes", 0) / 1024 ** 3, 2)
    relink_path = ROOT / "data" / "registry" / "employment_source_relink_manifest.json"
    relink = (json.loads(relink_path.read_text(encoding="utf-8"))
              if relink_path.exists() else {})
    rows = []

    rows.append({
        "issue_id": "GOV-01", "severity": "medium", "domain": "data_gov",
        "entity": "项目体积与定期瘦身", "year": None, "rule_code": "GOV",
        "description": (
            f"项目体积 {cur_gib} GiB（软目标 {tgt_gib} GiB）；"
            f"当前可归档后预计 {proj_gib} GiB。"
            "tools/project_slim.py 默认 dry-run、归档到项目外、逐项 gzip+SHA-256、"
            "必须显式 --apply --delete-archived 才删原件；.workbuddy-ai / 活动库 / "
            "原始证据永久保护；项目内只留最近 3 份 DB 快照。"),
        "impact": (
            "2026-12-12 两次归档：6.47→2.762 GiB，再因新增快照 3.691→2.764 GiB。"
            "所有归档件在 D:\\work\\projects\\zhejiangzhiyuan_archive，"
            "清单 archive_manifest.jsonl 逐条可校验回取。"),
        "suggestion": (
            "每次大批量快照后跑一次 dry-run 体检；只有用户明确授权才 --apply "
            "--delete-archived。每周只读巡检自动化已建（默认 PAUSED），"
            "启用后只出报告、不删文件。"),
        "status": "fixed",
    })

    rows.append({
        "issue_id": "GOV-02", "severity": "medium", "domain": "data_gov",
        "entity": "统一数据目录", "year": None, "rule_code": "GOV",
        "description": (
            "data/registry/DATA_LAYOUT.md 已定义 data/ 为唯一业务数据根、A/B/C/D 数据分级、"
            "registry 台账清单与 legacy 目录迁移映射；16 项 legacy 路径已物理迁入 data/，"
            "161 个文件逐份核过 SHA-256，代码引用 42 处已全部改写，原件已删。"),
        "impact": (
            "项目根目录下 raw/、pdf_images/、2025/、out/、gaokao_system/ 及 8 个名单类 "
            "XLSX/PNG 已不存在；业务代码残留引用 0 处（tools/rewrite_legacy_refs.py --verify）。"),
        "suggestion": (
            "后续新增原始件一律落 data/raw/<主题>/ 并登记 asset_manifest；"
            "迁移清单见 data/registry/legacy_migration_manifest.json（可回滚）。"),
        "status": "fixed",
    })

    rows.append({
        "issue_id": "GOV-03", "severity": "high", "domain": "data_gov",
        "entity": "权威性 / 准确性核查", "year": None, "rule_code": "GOV",
        "description": (
            "tools/data_authority_audit.py --strict 只读核查来源主机、口径对账与证据在场；"
            f"当前 {audit.get('result', 'UNKNOWN')} / 错误 {len(audit.get('errors', []))} / "
            f"警告 {len(audit.get('warnings', []))}。G-06 {st.get('g06_sources', 0)} 源 / "
            f"{st.get('g06_items', 0)} 行；就业指标 {st.get('employment_metrics', 0)} 行"
            f"（直采 {st.get('authority_ok', 0)} / 条件采信 {st.get('authority_conditional', 0)} / "
            f"已隔离待回采 {st.get('employment_quarantined', 0)}）。"),
        "impact": (
            "隔离行计入统计但不再算权威性错误，避免「降级即消失」；"
            "报告落 data/audit/，可逐周对比。"),
        "suggestion": (
            "每次 ETL --apply 后与发布前各跑一次；每周一自动化只读巡检；"
            "新增来源必须先登记 authority_sources.csv 再入库。"),
        "status": "fixed",
    })

    rows.append({
        "issue_id": "GOV-04", "severity": "medium", "domain": "data_gov",
        "entity": "权威来源台账", "year": None, "rule_code": "GOV",
        "description": (
            "data/registry/authority_sources.csv 登记机构、域名/URL 模式、来源类别、"
            "权威级别（A/B+/B/C）、数据类型、是否可进引擎、核验方式；"
            "配套 authority_links.json（考试院友链 128 条）与 "
            "employment_source_disposition.csv（28 组 / 173 行第三方来源处置）。"),
        "impact": (
            "A 级：考试院 / 教育部 / 阳光高考 / *.edu.cn；B+ 校方官微、B 校方 jysd 需 "
            "verify_via 官网实证；C 级（huaue/eol/dxsbb 等）只作线索发现，禁入引擎。"),
        "suggestion": (
            "新机构先登记再采；半年复核一次 last_reviewed；"
            "校方自有非 edu.cn 域按 AUTH-SCHOOL-ALT-001 逐域登记，禁 .cn 通配。"),
        "status": "fixed",
    })

    rows.append({
        "issue_id": "GOV-05", "severity": "medium", "domain": "data_gov",
        "entity": "家长学生需求与技能框架", "year": None, "rule_code": "GOV",
        "description": (
            "docs/架构设计/36-家长学生需求与技能框架.md：6 类画像、24 个高频问题、"
            "Top5 关注点、焦虑与误区表、P0/P1/P2 产品要求、10 个 skill 模块；"
            "产品化已落地 webapp/parent_report.py（一页纸报告 + 24 问风险卡片）"
            "及前端「一页纸报告」入口，措辞统一使用「相对把握度」、禁止承诺录取。"),
        "impact": (
            "家长问答、提交前清单、一页纸报告、24 问风险卡片均只读落库快照，"
            "每个数字都带来源与年份；check 类问题可定位到具体槽位。"),
        "suggestion": (
            "持续从真实使用/测试中收集新问题，按「问题 → 数据字段 → 来源 → 回答模板」沉淀；"
            "每次算法/数据改动后用 24 个问题做一次家长视角回归。"),
        "status": "fixed",
    })

    rows.append({
        "issue_id": "GOV-06", "severity": "medium", "domain": "data_gov",
        "entity": "就业指标第三方来源回链", "year": None, "rule_code": "GOV",
        "description": (
            "tools/employment_source_relink.py 把处置台账 9 组 49 行中的 46 行改为校方官方 URL"
            f"（{relink.get('relinked_by_confidence', {})}），3 行「原件无粒度」继续隔离；"
            "存活 huaue 校级指标 0 行。"),
        "impact": (
            "就业指标 358 行：直采 161→167、条件采信 25→28、已隔离待回采 173→127；"
            "权威审计 PASS / 0 错。"),
        "suggestion": (
            "剩余 127 行需校方原件（多数校方站点 404/502/账号墙）；"
            "任何回链必须逐行核 [原件无粒度]，按组处置会顺手洗白 3 行。"),
        "status": "fixed",
    })
    return rows


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    rows = build_rows()
    con = sqlite3.connect(DB)
    cols = [r[1] for r in con.execute("PRAGMA table_info(ops_data_issue)")]
    missing = {"issue_id", "severity", "domain", "entity", "year",
               "rule_code", "description", "impact", "suggestion", "status"} - set(cols)
    if missing:
        raise SystemExit(f"ops_data_issue 缺列: {missing}")
    for r in rows:
        exists = con.execute("SELECT count(*) FROM ops_data_issue WHERE issue_id=?",
                             (r["issue_id"],)).fetchone()[0]
        print(f"{'UPDATE' if exists else 'INSERT'} {r['issue_id']} {r['entity']} [{r['status']}]")
    if not args.apply:
        print("\n[DRY-RUN] 未写库。")
        return 0
    for r in rows:
        con.execute(
            "INSERT INTO ops_data_issue (issue_id,severity,domain,entity,year,rule_code,"
            "description,impact,suggestion,status) VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(issue_id) DO UPDATE SET severity=excluded.severity,"
            "domain=excluded.domain,entity=excluded.entity,year=excluded.year,"
            "rule_code=excluded.rule_code,description=excluded.description,"
            "impact=excluded.impact,suggestion=excluded.suggestion,status=excluded.status",
            (r["issue_id"], r["severity"], r["domain"], r["entity"], r["year"],
             r["rule_code"], r["description"], r["impact"], r["suggestion"], r["status"]))
    con.commit()
    print(f"\n[APPLIED] 写入 {len(rows)} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
