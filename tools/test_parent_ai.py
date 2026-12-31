"""家长问答 AI 表述层回归：证据边界、出处、后置校验与模型适配器。只读。

运行：python tools/test_parent_ai.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "webapp"))

from fastapi.testclient import TestClient  # noqa: E402

import llm_adapter  # noqa: E402
import main as webapp_main  # noqa: E402
import parent_ai  # noqa: E402
import parent_evidence as E  # noqa: E402
import parent_qa  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}")


class GoodModel:
    def generate(self, q: str, facts: list[dict[str, Any]], draft: str) -> str:
        return "浙江工业大学 2026 年章程学费区间为 5300–28800 元/年[证据2]；该校为公办本科[证据1]。"


class BadNum:
    def generate(self, q, facts, draft):
        return "浙江工业大学学费是 99999 元/年[证据2]。"


class BadCite:
    def generate(self, q, facts, draft):
        return "浙江工业大学学费是 5300 元/年[证据99]。"


class BadSchool:
    def generate(self, q, facts, draft):
        return "浙江工业大学和北京大学学费都是 5300 元/年[证据2]。"


class BadWord:
    def generate(self, q, facts, draft):
        return "浙江工业大学录取概率 99%，保证录取[证据1]。"


class NoCite:
    def generate(self, q, facts, draft):
        return "浙江工业大学学费区间是 5300 到 28800 元每年。"


class DeadModel:
    def generate(self, q, facts, draft):
        raise parent_ai.ModelUnavailable("no provider")


class _MockHandler(BaseHTTPRequestHandler):
    received: dict[str, Any] = {}
    mode = "ok"

    def log_message(self, *args):  # 静默
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n).decode("utf-8")
        _MockHandler.received = {"path": self.path, "body": json.loads(body),
                                 "auth": self.headers.get("Authorization")}
        if _MockHandler.mode == "500":
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"err")
            return
        out = {"choices": [{"message": {"content": "浙江工业大学学费 5300–28800 元/年[证据2]。"}}]}
        raw = json.dumps(out, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def main() -> int:
    # 配置隔离：测试不读写本机 data/local/llm_config.json，避免真实配置干扰断言。
    tmpdir = tempfile.mkdtemp(prefix="gaokao_llm_test_")
    old_cfg = os.environ.get("GAOKAO_LLM_CONFIG")
    os.environ["GAOKAO_LLM_CONFIG"] = str(Path(tmpdir) / "llm_config.json")

    # ---------- 1. 证据边界：只取库内/权威，不取第三方 ----------
    fee = E.gather("浙江工业大学学费多少？")
    ok(any("学费区间" in f["title"] and f["table"] == "school_fee_range" for f in fee),
       "点名院校学费问题取到 school_fee_range 证据")
    ok(all(f["tier"] in ("A", "C") for f in fee), "证据只含 A/C 层（不含第三方 B 层）")
    ok(all(f.get("org") and f.get("table") for f in fee), "每条证据都有来源机构与库表")

    adm = E.gather("杭州电子科技大学计算机专业录取位次多少？")
    ok(any(f["table"] == "admit_record" and "计算机" in f["title"] for f in adm),
       "点名专业取到 admit_record 录取证据")
    ok(any(f["table"] == "core_program" for f in adm), "取到 2026 招生计划证据")

    emp = E.gather("浙江大学就业怎么样？")
    ok(any(f["tier"] == "C" and "官方就业指标" in f["title"] for f in emp),
       "无官方就业指标时如实给 C 层「不知道」，不用第三方顶替")
    ok(not any(f["source_type"] in ("third_party", "media_quote") for f in emp),
       "证据中不含 third_party / media_quote")

    lst = E.gather("浙江有哪些双一流高校？")
    ok(len(lst) == 1 and "浙江大学" in str(lst[0]["value"]) and "3 所" in str(lst[0]["value"]),
       "省份+双一流名单走 core_school 权威名单")

    ok(E.gather("学校在哪个城市") == [], "无校名无对应主题时不给证据（不编造）")

    # ---------- 2. 确定性模板 + 出处 ----------
    r = parent_qa.answer("浙江工业大学学费多少？", use_ai=True)
    ok(r["matched"] and r.get("source_kind") == "evidence", "点名院校学费走证据回答")
    ok(len(r["citations"]) >= 2, "回答带结构化出处")
    ok(all(c.get("table") for c in r["citations"]), "出处包含库表/来源")
    ok(r["validation"]["ok"], "确定性模板通过后置校验")
    ok("AI" not in r["model_note"] or "未配置" in r["model_note"], "未配置模型时明确说明使用确定性模板")

    # ---------- 3. 规则类问题仍逐字走规则库，并带结构化出处 ----------
    rule = parent_qa.answer("什么是平行志愿？", use_ai=True)
    ok(rule["matched"] and rule.get("source_kind") == "rule", "政策规则题仍走规则库")
    ok(rule["citations"] and rule["citations"][0]["source_url"].startswith("https://www.zjzs.net"),
       "规则题出处指向浙江省教育考试院")

    # ---------- 4. 后置校验：好模型通过，坏模型降级 ----------
    good = parent_ai.answer("浙江工业大学学费多少？", model=GoodModel())
    ok(good["ai_used"] and not good["degraded"], "合规模型表述通过后置校验")
    ok(good["answer"] == GoodModel().generate("", [], ""), "通过校验后采用模型文本")

    for name, m, needle in [
        ("伪造数字", BadNum(), "99999"),
        ("引用不存在证据", BadCite(), "证据99"),
        ("提到证据外院校", BadSchool(), "北京大学"),
        ("禁用话术", BadWord(), "录取概率"),
        ("未标注出处", NoCite(), "AI 表述未通过校验"),
    ]:
        bad = parent_ai.answer("浙江工业大学学费多少？", model=m)
        ok(bad["degraded"] and not bad["ai_used"], f"{name}触发降级")
        ok(needle not in bad["answer"], f"{name}降级后文本不含问题内容")
        ok(bad["validation"]["ok"], f"{name}降级后的结构化文本重新通过校验")

    dead = parent_ai.answer("浙江工业大学学费多少？", model=DeadModel())
    ok(dead["degraded"] and "模型不可用" in dead["model_note"], "模型不可用时降级为确定性模板")
    ok(len(dead["citations"]) >= 2, "降级后仍带出处")

    # ---------- 5. 模型适配器：未配置不发请求；配置后走 OpenAI 兼容接口 ----------
    old_env = {k: os.environ.pop(k, None) for k in
               ("GAOKAO_LLM_BASE_URL", "GAOKAO_LLM_API_KEY", "GAOKAO_LLM_MODEL",
                "GAOKAO_LLM_PROXY")}
    os.environ["GAOKAO_LLM_PROXY"] = "direct"  # 隔离本机 VPN/代理设置
    try:
        ok(llm_adapter.from_env() is None, "未配置环境变量时不创建模型适配器")
        ok(llm_adapter.status()["configured"] is False, "状态显示未配置")
        ok("未配置" in llm_adapter.status()["note"], "状态说明给出降级口径")

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            os.environ["GAOKAO_LLM_BASE_URL"] = f"http://127.0.0.1:{port}/v1"
            os.environ["GAOKAO_LLM_API_KEY"] = "test-key"
            os.environ["GAOKAO_LLM_MODEL"] = "mock-model"
            ad = llm_adapter.from_env()
            ok(ad is not None and ad.model == "mock-model", "配置齐全后创建适配器")
            ok(llm_adapter.status()["configured"] is True, "状态显示已配置")
            facts = E.gather("浙江工业大学学费多少？")
            draft = parent_ai.render_deterministic("浙江工业大学学费多少？", facts, "浙江工业大学")
            text = ad.generate("浙江工业大学学费多少？", facts, draft)
            ok("5300" in text, "适配器解析模型返回文本")
            rec = _MockHandler.received
            ok(rec["path"] == "/v1/chat/completions", "调用 OpenAI 兼容 chat/completions")
            ok(rec["auth"] == "Bearer test-key", "携带 Bearer 鉴权头")
            msgs = rec["body"]["messages"]
            ok(msgs[0]["role"] == "system" and "只能使用" in msgs[0]["content"],
               "系统提示写明只能用证据")
            ok("[证据1]" in msgs[1]["content"] and "school_fee_range" in msgs[1]["content"],
               "用户消息携带结构化证据与出处")

            _MockHandler.mode = "500"
            try:
                ad.generate("浙江工业大学学费多少？", facts, draft)
                ok(False, "HTTP 500 应抛 ModelUnavailable")
            except parent_ai.ModelUnavailable:
                ok(True, "HTTP 500 抛 ModelUnavailable 由上层降级")
            _MockHandler.mode = "ok"
        finally:
            srv.shutdown()
            srv.server_close()
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    # ---------- 6. API 与界面入口 ----------
    client = TestClient(webapp_main.app)
    q = client.get("/api/parent/questions")
    ok(q.status_code == 200 and "ai" in q.json(), "题库接口返回 AI 状态")
    ok(q.json()["ai"]["configured"] is False, "未配置模型时接口如实说明")

    a = client.post("/api/parent/qa", json={"question": "浙江工业大学学费多少？", "use_ai": True})
    ok(a.status_code == 200, "POST /api/parent/qa 返回 200")
    body = a.json()
    ok(body["matched"] and body.get("source_kind") == "evidence", "接口返回证据型回答")
    ok(len(body.get("citations") or []) >= 2, "接口返回结构化出处")

    b = client.post("/api/parent/qa", json={"question": "浙江工业大学学费多少？", "use_ai": False})
    ok(b.status_code == 200 and b.json().get("source_kind") == "evidence"
       and b.json().get("ai_used") is False,
       "关闭 AI 表述后仍走库内证据（不调用模型）")

    index_html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    ok('id="qa-useai"' in index_html, "首页有 AI 辅助表述开关")
    ok("citations" in index_html and "出处" in index_html, "首页展示结构化出处")
    admit_html = (ROOT / "webapp" / "static" / "admit_history.html").read_text(encoding="utf-8")
    ok("citations" in admit_html and "出处" in admit_html, "查询页 AI 辅助同样展示出处")

    # ---------- 7. 统一模型接口接入家长问答（界面保存的配置优先） ----------
    srv2 = ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
    port2 = srv2.server_address[1]
    threading.Thread(target=srv2.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{port2}/v1"
        st = llm_adapter.save_config("custom", "sk-test-secret-123456", "mock-model", base)
        ok(st["configured"] and st["source"] == "界面配置", "保存界面配置后状态为已配置（界面配置）")
        ok("sk-test-secret" not in json.dumps(st, ensure_ascii=False), "状态返回不含明文密钥")
        # 环境变量存在时，界面配置优先
        os.environ["GAOKAO_LLM_BASE_URL"] = "http://127.0.0.1:1/v1"
        os.environ["GAOKAO_LLM_API_KEY"] = "env-key"
        os.environ["GAOKAO_LLM_MODEL"] = "env-model"
        try:
            ad2 = llm_adapter.get_adapter()
            ok(ad2 is not None and ad2.model == "mock-model" and ad2.base_url == base,
               "界面配置优先于环境变量")
            ok(llm_adapter.status()["source"] == "界面配置", "状态来源显示界面配置")
        finally:
            for k in ("GAOKAO_LLM_BASE_URL", "GAOKAO_LLM_API_KEY", "GAOKAO_LLM_MODEL"):
                os.environ.pop(k, None)

        # 家长问答路径：/api/parent/qa 自动走统一模型接口，后置校验通过才采用
        c2 = TestClient(webapp_main.app)
        q2 = c2.get("/api/parent/questions").json()
        ok(q2["ai"]["configured"] and q2["ai"]["provider"] == "custom",
           "题库接口状态反映统一模型配置")
        r2 = c2.post("/api/parent/qa", json={"question": "浙江工业大学学费多少？", "use_ai": True}).json()
        ok(r2.get("source_kind") == "evidence" and r2.get("ai_used") is True,
           "家长问答通过统一模型接口完成 AI 表述")
        ok("5300" in r2.get("answer", "") and "后置校验" in r2.get("model_note", ""),
           "家长问答采用通过校验的模型文本并说明校验")
        t2 = c2.post("/api/llm/test", json={}).json()
        ok(t2["ok"] and t2["latency_ms"] >= 0, "连接测试接口使用已保存配置返回成功")
        ok("sk-test-secret" not in json.dumps(t2, ensure_ascii=False), "测试结果不含明文密钥")
        d2 = c2.delete("/api/llm/config").json()
        ok(d2["status"]["configured"] is False, "清除配置后回到未配置状态")
        r3 = c2.post("/api/parent/qa", json={"question": "浙江工业大学学费多少？", "use_ai": True}).json()
        ok(r3.get("ai_used") is False and "未配置" in r3.get("model_note", ""),
           "清除配置后家长问答自动降级为确定性模板")
        bad = c2.post("/api/llm/config", json={"provider": "deepseek", "api_key": ""})
        ok(bad.status_code == 400 and "API Key" in bad.json().get("detail", ""),
           "未填 API Key 保存被拒绝并给出提示")
        pl = c2.get("/api/llm/providers").json()
        ok(len(pl["providers"]) >= 10 and all("api_key" not in p for p in pl["providers"]),
           "厂商预设接口不下发任何密钥字段")
    finally:
        srv2.shutdown()
        srv2.server_close()

    index_html = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    ok("/settings/model" in index_html, "首页提供模型设置入口")
    ok((ROOT / "webapp" / "static" / "model_settings.html").exists(), "模型设置页面存在")

    # ---------- 8. 通用参考回答：未收录问题结合库内信息 + 权威机构官网入口 ----------
    class GoodGeneral:
        def generate_general(self, q, facts, draft):
            return ("浙江高考报名人数属于年度统计口径，库内暂无该数字的可核验记录。"
                    "建议以浙江省教育考试院和教育部官网公布为准[证据1]。")

    class BadGeneralNum:
        def generate_general(self, q, facts, draft):
            return "2026 年浙江高考报名人数为 39.6 万人[证据1]。"

    class BadGeneralWord:
        def generate_general(self, q, facts, draft):
            return "浙江工业大学录取概率 99%，保证录取[证据1]。"

    class BadGeneralMajor:
        def generate_general(self, q, facts, draft):
            return "可以报考计算机、金融学、临床医学、口腔医学等热门专业，就业前景很好[证据1]。"

    ga = parent_ai.general_answer("浙江高考报名人数多少", model=GoodGeneral())
    ok(ga["ai_used"] and ga["validation"]["ok"], "通用参考回答：合规模型文本通过校验")
    ok("教育考试院" in ga["answer"] and "报名人数" in ga["answer"], "通用参考回答采用模型文本")
    ok(len(ga["citations"]) >= 3 and all(c["source_url"] for c in ga["citations"]),
       "通用参考回答带权威机构官网出处")

    for name, m in [("编造数字", BadGeneralNum()), ("禁用话术", BadGeneralWord()),
                    ("编造专业名", BadGeneralMajor())]:
        bg = parent_ai.general_answer("浙江高考报名人数多少", model=m)
        ok(bg["degraded"] and not bg["ai_used"], f"通用回答{name}触发降级")
        ok("39.6" not in bg["answer"] and "录取概率" not in bg["answer"]
           and "口腔医学" not in bg["answer"], f"通用回答{name}降级后不含问题内容")
        ok(bg["validation"]["ok"], f"通用回答{name}降级后结构化文本通过校验")

    g0 = parent_qa.answer("浙江高考报名人数多少", use_ai=False)
    ok(g0["matched"] and g0.get("source_kind") == "general"
       and g0.get("ai_used") is False, "未收录问题走通用参考回答（未配置模型时也不编造）")
    ok(len(g0["citations"]) >= 3 and any("zjzs" in (c.get("source_url") or "") for c in g0["citations"]),
       "通用参考回答附浙江省教育考试院等官网出处")
    ok(g0.get("validation", {}).get("ok") is True, "通用参考草稿可通过后置校验")
    ok("教育考试院" in g0["answer"] or "教育部" in g0["answer"], "通用参考回答含权威机构入口")

    for qn, needle in [("杭州有哪些大学", "杭州市高校"),
                       ("浙江有哪些师范大学", "师范类高校"),
                       ("位次 5000 能上什么学校", "5000"),
                       ("一段线是多少", "494"),
                       ("浙江工业大学怎么样", "浙江工业大学")]:
        qr = parent_qa.answer(qn, use_ai=False)
        ok(qr["matched"] and qr.get("source_kind") == "evidence" and needle in qr["answer"],
           f"未命中规则的问题走库内证据并带出处：{qn}")

    gdot = parent_qa.answer("浙江工业大学和杭州电子科技大学哪个好", use_ai=False)
    ok(gdot["matched"] and gdot.get("source_kind") == "evidence"
       and "浙江工业大学" in gdot["answer"] and "杭州电子科技大学" in gdot["answer"],
       "多校对比问题两所学校信息都出现")

    # ---------- 11. 点名院校 + 年份 + 门槛类问题优先走当年校方章程原文，且模板不误降级 ----------
    for qn, marker, ask_year in [
        ("2025年浙江师范大学体检要求", "c6885a518162", "2025"),
        ("2024年温州商学院录取规则", "Art_388_124903", "2024"),
        ("2025年宁波大学单科要求", "info/1012/3405.htm", "2025"),
    ]:
        r = parent_qa.answer(qn, use_ai=False)
        ok(r.get("matched_by") == "evidence" and r.get("source_kind") == "evidence",
           f"「{qn}」优先走校方章程条款证据，不被规则库抢答")
        ok(not r.get("degraded") and r.get("validation", {}).get("ok") is True,
           f"「{qn}」确定性模板通过后置校验，不降级为结构化证据")
        ok(any(c.get("kind") == "original" and marker in (c.get("source_url") or "")
               for c in r.get("citations", [])),
           f"「{qn}」挂当年校方章程原文 {marker}")
        ok(f"库内无 {ask_year} 年" in r["answer"] and "请点开当年招生章程原文核对" in r["answer"],
           f"「{qn}」对外明示条款年份回落口径，不把其他年条款冒充当年")

    gen_idx = (ROOT / "webapp" / "static" / "index.html").read_text(encoding="utf-8")
    ok("source_kind === 'general'" in gen_idx and "AI 通用参考" in gen_idx,
       "首页展示「AI 通用参考」标注")
    admit_html2 = (ROOT / "webapp" / "static" / "admit_history.html").read_text(encoding="utf-8")
    ok("source_kind==='general'" in admit_html2, "查询页同样标注通用参考")

    print(f"parent_ai: PASS {PASS} FAIL {FAIL}")
    if old_cfg is None:
        os.environ.pop("GAOKAO_LLM_CONFIG", None)
    else:
        os.environ["GAOKAO_LLM_CONFIG"] = old_cfg
    shutil.rmtree(tmpdir, ignore_errors=True)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
