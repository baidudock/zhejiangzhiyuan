"""统一检测门禁：把分散的 77 个测试 + 两大只读守卫编排成可靠的分层校验。

为什么需要它（2026-12-23）：
  * 检测资产分散在 77 个 tools/test_*.py + healthcheck.py + data_authority_audit.py，
    此前没有单一入口，每次只能靠人「记得跑哪些」，跨会话改动后极易漏跑。
  * 部分脚本存在「软失败」——退出码 0，但输出里含 FAIL（历史已甄别出 3 个）。
    只看退出码会把回归放过去。
  * 有些测试依赖外部 uvicorn 服务，服务未起时退出码 2，属「环境跳过」而非「数据错误」，
    必须与硬失败区分，否则门禁永远红、失去信号价值。

可靠性设计（本脚本的「可靠」落点）：
  1. 退出码 + 输出双判定：同时解析 returncode 与输出中的 FAIL/PASS 计数，
     识别 PASS / FAIL / SOFT_FAIL / SKIP_ENV 四类，杜绝软失败蒙混过关。
  2. 分层裁剪：L0 语法、L1 数据不变量、L2 文档↔活库对齐、L3 功能逻辑回归、
     L4 端到端 UI（需服务）。--tier ci 为 CI 纯逻辑门禁（不含活库），
     --tier core 为活库快速门禁，--tier full 为全量。
  3. 只读保证：运行前后核对活库逻辑摘要，检测本身绝不改业务库
     （仅写 data/audit/ 下的报告 JSON）。
  4. 反脆弱：负向测试（守卫必须能抓不能只过）归入 L2，全绿才算门禁可信。
  5. 结构化输出：JSON 报告 + 人类可读摘要，供 CI 与 /verify 界面消费。

双层护栏（2026-12-24）：
  * GitHub Actions CI（.github/workflows/validate.yml，仓库不含 data/ 活库）：
    跑 --tier ci（L0 + 11 项纯逻辑，不碰活库），与本地共用单一入口与双判定。
  * 本地定时任务（自备 data/gaokao.db 活库）：跑 --tier core（L0+L1+L2+L3 核心），
    产出 verify_all_latest.json 供 /verify 界面查询。

三层护栏（2026-12-25 增补）：
  * 本地周末全量终检（每周日 09:00）：跑 --tier full 到独立报告
    data/audit/verify_full_weekly.json（不覆盖每日 core 的 verify_all_latest.json），
    覆盖全部 test_*.py 与 L4 UI；UI 依赖端口未起由 service_skip 统一归 SKIP_ENV。

用法：
    python tools/verify_all.py --tier ci        # CI 纯逻辑门禁（不依赖活库）
    python tools/verify_all.py --tier core      # 活库快速门禁（默认，约 10-12 分钟）
    python tools/verify_all.py --tier full      # 全量 test_*.py + 守卫（约 18 分钟）
    python tools/verify_all.py --tier ui        # 仅端到端 UI（需先起 uvicorn）
    python tools/verify_all.py --out <path>     # 指定报告输出路径
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
DB = ROOT / "data" / "gaokao.db"
AUDIT_DIR = ROOT / "data" / "audit"
DEFAULT_OUT = AUDIT_DIR / "verify_all_latest.json"
RECOMMENDED_WINDOWS_PYTHON = Path("C:/Python314/python.exe")


def interpreter_hint(exe: str | None = None, plat: str | None = None,
                     rec: Path | None = None) -> str | None:
    """Windows 本机误用便携/默认 python（依赖未装齐）时给出解释器提示。

    只提示、绝不改变退出码或门禁判定；Linux/CI 直接返回 None。
    文案刻意避开大写 PASS/FAIL 字样，防止外部脚本抓 stdout 误判。
    """
    import os
    plat = sys.platform if plat is None else plat
    if not plat.startswith("win"):
        return None
    rec = RECOMMENDED_WINDOWS_PYTHON if rec is None else rec
    if not rec.exists():
        return None
    cur = Path(sys.executable if exe is None else exe)
    try:
        same = os.path.normcase(str(cur.resolve())) == os.path.normcase(str(rec.resolve()))
    except OSError:
        same = os.path.normcase(str(cur)) == os.path.normcase(str(rec))
    if same:
        return None
    return (
        f"[解释器提示] 当前解释器: {cur}（Python {sys.version_info.major}.{sys.version_info.minor}）\n"
        f"             项目依赖（xlrd/openpyxl/bs4/fastapi 等）安装在 {rec}。\n"
        f"             若遇到 ModuleNotFoundError 模块缺失报错，请改用：\n"
        f"             {rec} tools/verify_all.py ..."
    )


# 依赖外部 uvicorn 服务的端到端测试（起服务前归入 SKIP_ENV）
SERVICE_TESTS = {
    "test_compare_ui.py": 8848,
    "test_recommend_ui_playwright.py": 8766,
    # 2026-12-28 补登记：新增的 Playwright 补充回归同样默认连 8766，
    # 漏登会被 build_plan 归进 L3 并把「服务未起」误判成硬失败（不放宽真实失败判定：
    # 服务已起时照常真跑，真失败仍为 FAIL）。
    "test_recommend_ui_supplement.py": 8766,
    # 2026-12-31 补登记：/updates 更新追踪 Playwright 端到端验收默认连 8877
    "test_update_tracker_ui_playwright.py": 8877,
}


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.5) -> bool:
    """探测本地端口是否在监听（只做 TCP connect，不发送任何数据）。"""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def service_skip(name: str, probe=_port_open) -> str:
    """SERVICE_TESTS 的依赖端口未监听时返回跳过说明；否则返回空串。

    设计意图（文件头第 3 条）：依赖外部 uvicorn 的端到端测试，服务未起归 SKIP_ENV
    而非 FAIL。此前只靠测试脚本自己打印「服务未启动」并退出 2 来识别，
    但 test_recommend_ui_playwright.py 未起服务时会抛 ConnectionRefused traceback（rc=1），
    被误判为硬失败。改为门禁层统一预探测端口，两个 UI 测试一致对待；
    服务已起时照常真跑，真失败仍判 FAIL（不放松）。
    """
    port = SERVICE_TESTS.get(name)
    if port and not probe(port):
        return f"依赖外部服务未启动（端口 {port} 未监听，环境跳过，非数据错误）"
    return ""
# 纯逻辑测试：CI validate.yml 的 9 项，不依赖活库（L0 之后最先跑）
CI_LOGIC_TESTS = [
    "test_employment_gate_regression.py",
    "test_blocked_refresh.py",
    "test_blocked_relink.py",
    "test_blocked_relink_deep.py",
    "test_charter_fee_extract.py",
    "test_fee_classify.py",
    "test_employment_extract.py",
    "test_pdf_batch_guard.py",
    "test_schema_guard_atomic.py",
    "test_verify_all_guard.py",
    "test_parent_qa_telemetry.py",
    "test_school_aliases.py",
    "test_employment_quarantine_regate_a.py",
    "test_employment_regate_c_fix.py",
]
# 文档↔活库对齐 & 负向守卫（必须「能抓不能只过」，是门禁可信度的基石）
ALIGNMENT_TESTS = [
    "test_schema_ddl_alignment.py",
    "test_db_inventory_doc_alignment.py",
    "test_model_doc_alignment.py",
    "test_docs_stale_sync.py",
]
# 负向/合成漂移测试（守卫必须能抓坏数据）
NEGATIVE_TESTS = [
    "test_forecast_coverage_guard.py",
    "test_g06_source_status_guard.py",
    "test_school_master_guard_regression.py",
    "test_stale_gate_audit.py",
    "test_province_integrity_guard.py",
]

# 输出中的失败信号：抓「FAIL N (N>0)」「  FAIL  ...」明细行，排除「FAIL 0」
_RE_FAIL_COUNT = re.compile(r"\bFAIL\s*[:=]?\s*(\d+)\b")
# 行首 FAIL 明细行：排除「FAIL 0」（单独成行时是「零失败」而非软失败）
_RE_FAIL_DETAIL = re.compile(r"^\s*[-*]?\s*FAIL\b(?!\s*0\b)", re.M)
_RE_PASS_COUNT = re.compile(r"\bPASS\s*[:=]?\s*(\d+)\b")
_RE_ENV_SKIP = re.compile(r"服务未启动|服务未运行|ConnectionRefused|不能连接|先跑 python -m uvicorn")

# 软失败豁免白名单：历史已甄别的既存问题（退出码 0 但输出含 FAIL），
# 仅在此列明且需附带书面理由，否则一律按 SOFT_FAIL 报出。
SOFT_FAIL_WAIVERS: dict[str, str] = {}


# 只读保证用「逻辑摘要」而非裸文件 mtime/size：
# 项目已知坑——WAL 检查点会改 mtime/文件哈希，但逻辑内容不变（见 MEMORY.md / 全量终检报告）。
# 因此取关键业务表行数 + 最高频写入表的逻辑指纹，抗检查点漂移。
_SIG_TABLES = (
    "admit_record", "core_program", "core_school", "vol_rank_forecast",
    "vol_tier_calibration", "ref_employment_metric", "ref_major_employment",
    "ref_first_class_major", "ref_discipline_reputation",
)
_SIG_CONTENT = (
    ("ref_employment_metric", "metric_id,school_id,metric_code,grad_year,level_scope,value_num,confidence,coalesce(note,'')"),
    ("ref_major_employment", "id,school_id,major_id,metric_code,grad_year,level_scope,value_num,confidence,coalesce(note,'')"),
)


def _db_sig() -> str | None:
    """活库逻辑摘要（抗 WAL 检查点漂移），用于证明检测本身不写业务库。"""
    if not DB.exists():
        return None
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True)
    try:
        h = hashlib.sha256()
        for t in _SIG_TABLES:
            n = con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            h.update(f"{t}:{n}|".encode())
        for t, cols in _SIG_CONTENT:
            for row in con.execute(f"SELECT {cols} FROM {t} ORDER BY 1"):
                h.update(("\x1f".join(str(x) for x in row) + "\n").encode())
        return h.hexdigest()
    finally:
        con.close()


def _parse_output(text: str, rc: int) -> tuple[str, dict]:
    """返回 (status, detail)。status ∈ PASS / FAIL / SOFT_FAIL / SKIP_ENV。"""
    fails = [int(x) for x in _RE_FAIL_COUNT.findall(text)]
    passes = [int(x) for x in _RE_PASS_COUNT.findall(text)]
    detail_lines = _RE_FAIL_DETAIL.findall(text)  # 列表：每条 FAIL 明细行
    max_fail = max(fails) if fails else 0
    max_pass = max(passes) if passes else 0
    detail = {
        "rc": rc,
        "fail_count_reported": max_fail,
        "pass_count_reported": max_pass,
        "fail_detail_lines": len(detail_lines),
        "note": "",
    }
    if rc != 0:
        if rc == 2 and _RE_ENV_SKIP.search(text):
            return "SKIP_ENV", {**detail, "note": "依赖外部服务未启动（环境跳过，非数据错误）"}
        return "FAIL", {**detail, "note": f"非零退出码 {rc}"}
    # rc == 0：检查软失败
    soft = max_fail > 0 or len(detail_lines) > 0
    if soft:
        return "SOFT_FAIL", {**detail, "note": "退出码 0 但输出含 FAIL（软失败，需甄别）"}
    return "PASS", detail


def _run(cmd: list[str], timeout: int = 900) -> tuple[str, dict, str]:
    t0 = time.monotonic()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
        out = (proc.stdout or "") + "\n" + (proc.stderr or "")
        status, detail = _parse_output(out, proc.returncode)
    except subprocess.TimeoutExpired:
        status, detail, out = "FAIL", {"rc": -1, "note": f"超时 {timeout}s"}, ""
    detail["elapsed_s"] = round(time.monotonic() - t0, 2)
    return status, detail, out.strip()


def build_plan(tier: str) -> list[tuple[str, str, str, list[str]]]:
    """返回 [(name, tier, group, cmd)]。"""
    plan: list[tuple[str, str, str, list[str]]] = []
    # L0 语法
    plan.append(("compileall", "L0", "syntax",
                 [sys.executable, "-m", "compileall", "-q",
                  str(ROOT / "webapp"), str(ROOT / "etl"), str(ROOT / "tools")]))
    if tier == "ci":
        # CI 纯逻辑门禁：仓库不含 data/ 活库，仅跑 L0 语法 + 9 项不依赖活库的纯逻辑回归。
        # 与 .github/workflows/validate.yml 同源；活库门禁（L1/L2/核心 L3）由本地定时任务 --tier core 承担。
        for name in CI_LOGIC_TESTS:
            plan.append((name, "L3", "logic", [sys.executable, str(TOOLS / name)]))
        return plan
    # L1 数据不变量 / 权威性
    plan.append(("healthcheck", "L1", "invariant",
                 [sys.executable, str(TOOLS / "healthcheck.py"), "--strict"]))
    plan.append(("data_authority_audit", "L1", "authority",
                 [sys.executable, str(TOOLS / "data_authority_audit.py"), "--strict"]))
    if tier == "core":
        # 快速门禁：L0 + L1 + L2 对齐/负向 + CI 11 项纯逻辑 + 核心功能回归
        core_extra = (ALIGNMENT_TESTS + NEGATIVE_TESTS + CI_LOGIC_TESTS + [
            "test_admit_query.py", "test_recommend.py", "test_recommend_ui_picker.py",
            "test_parent_qa.py", "test_parent_ai.py", "test_llm_gateway.py", "test_parent_perspective.py",
            "test_data_gaps.py",
            "test_data_governance.py", "test_line_units.py", "test_first_class_major.py",
            "test_info_ai.py", "test_info_center.py", "test_info_channels.py",
            "test_update_tracker.py",
        ])
        for name in dict.fromkeys(core_extra):
            plan.append((name, "L2" if name in ALIGNMENT_TESTS + NEGATIVE_TESTS else "L3",
                         "alignment" if name in ALIGNMENT_TESTS + NEGATIVE_TESTS else "logic",
                         [sys.executable, str(TOOLS / name)]))
        return plan
    if tier == "ui":
        for name in SERVICE_TESTS:
            plan.append((name, "L4", "e2e_ui", [sys.executable, str(TOOLS / name)]))
        return plan
    # full：全部 77 个 test_*.py
    for p in sorted(TOOLS.glob("test_*.py")):
        name = p.name
        if name in SERVICE_TESTS:
            plan.append((name, "L4", "e2e_ui", [sys.executable, str(p)]))
        elif name in ALIGNMENT_TESTS or name in NEGATIVE_TESTS:
            plan.append((name, "L2", "alignment", [sys.executable, str(p)]))
        else:
            plan.append((name, "L3", "logic", [sys.executable, str(p)]))
    return plan


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="统一检测门禁（只读）")
    ap.add_argument("--tier", choices=("ci", "core", "full", "ui"), default="core")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)

    hint = interpreter_hint()
    if hint and not args.quiet:
        print(hint, flush=True)

    sig_before = _db_sig()
    results: list[dict] = []
    plan = build_plan(args.tier)
    for name, tier, group, cmd in plan:
        t0 = time.monotonic()
        skip_note = service_skip(name)
        if skip_note:
            detail = {"rc": 0, "fail_count_reported": 0, "pass_count_reported": 0,
                      "fail_detail_lines": 0, "note": skip_note,
                      "elapsed_s": round(time.monotonic() - t0, 2)}
            status, out = "SKIP_ENV", ""
        else:
            status, detail, out = _run(cmd)
            detail["elapsed_s"] = round(time.monotonic() - t0, 2)
        if status == "SOFT_FAIL" and name in SOFT_FAIL_WAIVERS:
            detail["waiver"] = SOFT_FAIL_WAIVERS[name]
            status = "PASS_WAIVED"
        results.append({
            "name": name, "tier": tier, "group": group,
            "cmd": " ".join(Path(c).name if c.endswith(".py") else c for c in cmd),
            "status": status, "detail": detail,
            "tail": out.splitlines()[-3:] if out else [],
        })
        if not args.quiet:
            icon = {"PASS": "PASS", "PASS_WAIVED": "WAVE", "SKIP_ENV": "SKIP",
                    "SOFT_FAIL": "SOFT", "FAIL": "FAIL"}[status]
            print(f"[{icon}] {tier} {name:<42} {detail['elapsed_s']:>6.2f}s  "
                  f"{detail.get('note', '')}", flush=True)

    sig_after = _db_sig()
    counts = {s: sum(1 for r in results if r["status"] == s)
              for s in ("PASS", "PASS_WAIVED", "SOFT_FAIL", "FAIL", "SKIP_ENV")}
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "tier": args.tier,
        "db_sig_before": sig_before,
        "db_sig_after": sig_after,
        "db_unchanged": sig_before == sig_after,
        "counts": counts,
        "total": len(results),
        "gate": "PASS" if counts["FAIL"] == 0 and counts["SOFT_FAIL"] == 0 else "FAIL",
        "results": results,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n" + "=" * 72)
    print(f"门禁 tier={args.tier} → {report['gate']} ｜ 共 {len(results)} 项："
          f"PASS {counts['PASS']} / 豁免 {counts['PASS_WAIVED']} / "
          f"软失败 {counts['SOFT_FAIL']} / 硬失败 {counts['FAIL']} / "
          f"环境跳过 {counts['SKIP_ENV']}")
    print(f"活库未改动：{report['db_unchanged']}")
    for r in results:
        if r["status"] in ("FAIL", "SOFT_FAIL"):
            print(f"  - [{r['status']}] {r['name']}: {r['detail'].get('note', '')}")
            for line in r["tail"]:
                print(f"      {line}")
    print(f"报告：{args.out}")
    return 0 if report["gate"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
