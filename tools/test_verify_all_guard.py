#!/usr/bin/env python3
"""负向自检：统一门禁 verify_all.py 的「退出码 + 输出双判定」必须能抓软失败。

背景（2026-12-24）：
  CI 层（--tier ci）与本地定时层（--tier core）共用 tools/verify_all.py 的双判定。
  若只看退出码，会出现「退出码 0、输出却含 FAIL」的软失败被放过——历史上已甄别出
  3 个此类脚本。本测试用合成样本 + monkeypatch 端到端验证：
    1. _parse_output 对软失败（计数型 / 明细行型）必须判 SOFT_FAIL，不能判 PASS；
    2. 干净通过（含「FAIL 0」单独成行）必须判 PASS，不误报；
    3. 硬失败判 FAIL、外部服务未起判 SKIP_ENV；
    4. main(--tier ci) 遇到任一软失败时 gate=FAIL、退出码 1（「能抓不能只过」）；
    5. 全绿时 gate=PASS、退出码 0；
    6. --tier ci 的 build_plan 不含活库检查项（healthcheck / data_authority_audit）；
    7. SOFT_FAIL_WAIVERS 默认为空（软失败不默认豁免）。

纯源码 + 合成样本，不依赖活库、不写业务库，可在 CI 运行。
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import verify_all as V  # noqa: E402

passed = 0
failed = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print("PASS", name)
    else:
        failed += 1
        print("FAIL", name, detail)


def main() -> int:
    # ---- 1. _parse_output 四类判定 ----
    st, d = V._parse_output("PASS 94 FAIL 0", 0)
    check("干净同行 PASS 判 PASS", st == "PASS", st)

    st, d = V._parse_output("PASS 94\nFAIL 0", 0)
    check("FAIL 0 单独成行不误报", st == "PASS", st)

    st, d = V._parse_output("PASS 92\nFAIL 2", 0)
    check("软失败-计数型判 SOFT_FAIL", st == "SOFT_FAIL", st)
    check("软失败-计数型记录 fail_count", d["fail_count_reported"] == 2, str(d))

    for label, text in (
        ("明细行带短横", "PASS 92\n  - FAIL Q15 断言"),
        ("明细行裸 FAIL", "  FAIL  test_data_gaps.py"),
    ):
        st, d = V._parse_output(text, 0)
        check(f"软失败-{label}判 SOFT_FAIL", st == "SOFT_FAIL", st)

    st, _ = V._parse_output("PASS 1\nFAIL 2", 1)
    check("非零退出码判 FAIL", st == "FAIL", st)

    st, _ = V._parse_output("连接失败：服务未启动，请先跑 uvicorn", 2)
    check("外部服务未起判 SKIP_ENV", st == "SKIP_ENV", st)

    st, _ = V._parse_output("Traceback: unexpected error", 3)
    check("rc=3 非服务类判 FAIL", st == "FAIL", st)

    # ---- 1b. 服务端口预探测：未监听统一归 SKIP_ENV（不误判 FAIL） ----
    check("service_skip 端口未开返回跳过说明",
          bool(V.service_skip("test_compare_ui.py", probe=lambda p: False)))
    check("service_skip 端口已开返回空串",
          V.service_skip("test_compare_ui.py", probe=lambda p: True) == "")
    check("service_skip 非服务测试返回空串",
          V.service_skip("test_recommend.py", probe=lambda p: False) == "")
    check("service_skip 覆盖 8766 推荐 UI 测试",
          "8766" in V.service_skip("test_recommend_ui_playwright.py",
                                   probe=lambda p: False))
    check("service_skip 覆盖 8766 补充 UI 回归",
          "8766" in V.service_skip("test_recommend_ui_supplement.py",
                                   probe=lambda p: False))
    check("service_skip 覆盖 8877 更新追踪 UI 回归",
          "8877" in V.service_skip("test_update_tracker_ui_playwright.py",
                                   probe=lambda p: False))
    check("SERVICE_TESTS 端口表未变",
          V.SERVICE_TESTS == {"test_compare_ui.py": 8848,
                              "test_recommend_ui_playwright.py": 8766,
                              "test_recommend_ui_supplement.py": 8766,
                              "test_update_tracker_ui_playwright.py": 8877},
          str(V.SERVICE_TESTS))

    # ---- 2. SOFT_FAIL_WAIVERS 默认空 ----
    check("软失败豁免白名单默认空", V.SOFT_FAIL_WAIVERS == {},
          str(V.SOFT_FAIL_WAIVERS))

    # ---- 3. --tier ci 的 build_plan 不含活库项 ----
    ci_plan = V.build_plan("ci")
    ci_names = [n for n, _, _, _ in ci_plan]
    check("ci 层含 L0 compileall", "compileall" in ci_names)
    check(f"ci 层含 {len(V.CI_LOGIC_TESTS)} 项纯逻辑（含本自检）",
          len(ci_names) == 1 + len(V.CI_LOGIC_TESTS),
          str(ci_names))
    check("ci 层不含 healthcheck", "healthcheck" not in ci_names)
    check("ci 层不含 data_authority_audit", "data_authority_audit" not in ci_names)
    check("ci 层含本自检", "test_verify_all_guard.py" in ci_names)

    # ---- 4. main(--tier ci) 端到端负向：注入软失败必须 gate=FAIL、rc=1 ----
    orig_run = V._run
    orig_sig = V._db_sig

    def fake_run_pass(cmd, timeout=900):
        return "PASS", {"rc": 0, "fail_count_reported": 0, "fail_detail_lines": 0}, "PASS 1"

    def fake_run_one_soft(cmd, timeout=900):
        # 让 CI_LOGIC_TESTS 中的一项模拟「退出码 0 但输出含 FAIL」
        if any("test_schema_guard_atomic.py" in c for c in cmd):
            return "SOFT_FAIL", {"rc": 0, "fail_count_reported": 2,
                                 "fail_detail_lines": 1, "note": "软失败"}, "PASS 83\nFAIL 2"
        return "PASS", {"rc": 0, "fail_count_reported": 0, "fail_detail_lines": 0}, "PASS 1"

    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "report.json"
        # 正向：全绿 → gate=PASS, rc=0
        V._run = fake_run_pass
        V._db_sig = lambda: None
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc_ok = V.main(["--tier", "ci", "--quiet", "--out", str(out)])
        except SystemExit as e:
            rc_ok = e.code
        rep_ok = json.loads(out.read_text(encoding="utf-8"))
        check("全绿 main 退出码 0", rc_ok == 0, str(rc_ok))
        check("全绿 gate=PASS", rep_ok["gate"] == "PASS", rep_ok["gate"])

        # 负向：注入软失败 → gate=FAIL, rc=1，且该项被记为 SOFT_FAIL
        V._run = fake_run_one_soft
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc_bad = V.main(["--tier", "ci", "--quiet", "--out", str(out)])
        except SystemExit as e:
            rc_bad = e.code
        rep_bad = json.loads(out.read_text(encoding="utf-8"))
        check("软失败 main 退出码 1", rc_bad == 1, str(rc_bad))
        check("软失败 gate=FAIL", rep_bad["gate"] == "FAIL", rep_bad["gate"])
        soft_rows = [r["name"] for r in rep_bad["results"] if r["status"] == "SOFT_FAIL"]
        check("软失败项被捕获", soft_rows == ["test_schema_guard_atomic.py"], str(soft_rows))
    V._run = orig_run
    V._db_sig = orig_sig

    print(f"\nPASS {passed} / FAIL {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
