"""统一模型接口（llm_gateway）回归：厂商预设、只填 Key、双协议、密钥脱敏、接口。只读。

不依赖活库：只起本机 mock HTTP 服务 + 临时配置目录。
运行：python tools/test_llm_gateway.py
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

import llm_gateway as G  # noqa: E402
import llm_adapter  # noqa: E402
import main as webapp_main  # noqa: E402

PASS = FAIL = 0


def ok(cond: bool, label: str) -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS {label}")
    else:
        FAIL += 1
        print(f"  FAIL {label}")


class _Mock(BaseHTTPRequestHandler):
    mode = "ok"
    calls: list[dict[str, Any]] = []

    def log_message(self, *args):  # 静默
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8")
        body = json.loads(raw) if raw else {}
        _Mock.calls.append({"path": self.path, "headers": dict(self.headers), "body": body})
        if _Mock.mode == "500":
            err = json.dumps({"error": {"message": "mock upstream failure"}}).encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return
        if self.path.endswith("/messages"):
            out = {"content": [{"type": "text", "text": "OK from claude"}]}
        else:
            out = {"choices": [{"message": {"content": "OK from openai"}}]}
        data = json.dumps(out, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _clear_env() -> dict[str, str | None]:
    keys = ("GAOKAO_LLM_BASE_URL", "GAOKAO_LLM_API_KEY", "GAOKAO_LLM_MODEL",
            "GAOKAO_LLM_TIMEOUT", "GAOKAO_LLM_CONFIG")
    old = {k: os.environ.get(k) for k in keys}
    for k in keys:
        os.environ.pop(k, None)
    return old


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="gaokao_gw_test_")
    old_env = _clear_env()
    os.environ["GAOKAO_LLM_CONFIG"] = str(Path(tmpdir) / "llm_config.json")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Mock)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        # ---------- 1. 主流厂商预设 ----------
        ids = {p["id"] for p in G.provider_list()}
        expected = {"deepseek", "qwen", "zhipu", "moonshot", "siliconflow", "ark",
                    "hunyuan", "qianfan", "openai", "anthropic", "gemini",
                    "openrouter", "ollama", "custom"}
        ok(expected <= ids, "内置主流厂商预设齐全（DeepSeek/通义/智谱/Kimi/豆包/混元/千帆/OpenAI/Claude/Gemini/OpenRouter/Ollama/自定义）")
        ok(len(ids) >= 14, "厂商预设数量不少于 14 个")
        ok(all(p["protocol"] in ("openai", "anthropic") for p in G.provider_list()),
           "每个预设都声明了受支持的协议")
        ok(all(p["base_url"] and p["default_model"] for p in G.provider_list() if p["id"] != "custom"),
           "除自定义外，预设都自带地址与默认模型（只需填 Key）")
        ok(all(p.get("key_url") for p in G.provider_list()
               if p["requires_key"] and p["id"] != "custom"),
           "需要密钥的厂商都给出申请入口链接")
        ok(all("api_key" not in p for p in G.provider_list()), "厂商预设不包含任何密钥字段")
        ok(G.get_provider("deepseek")["protocol"] == "openai"
           and G.get_provider("anthropic")["protocol"] == "anthropic",
           "DeepSeek 走 OpenAI 兼容、Claude 走 Anthropic 原生")
        ok(G.get_provider("ollama")["requires_key"] is False, "Ollama 本机离线无需 Key")
        ok(G.get_provider("nope") is None, "未知厂商返回 None")

        # ---------- 2. 未配置状态 ----------
        ok(G.status()["configured"] is False and "未配置" in G.status()["note"],
           "未配置时状态如实说明并给出降级口径")
        ok(G.get_adapter() is None, "未配置时不创建适配器（不发请求）")
        ok(G.from_config() is None and G.from_env() is None, "两条配置来源都为空时返回 None")

        # ---------- 3. 简化设置：只填 API Key ----------
        st = G.save_config("deepseek", "sk-deepseek-secret-abcdef")
        ok(st["configured"] and st["provider"] == "deepseek", "只填 API Key 即保存成功")
        ok(st["model"] == "deepseek-chat", "未填模型时使用厂商默认模型")
        ok(st["base_url"] == "https://api.deepseek.com/v1", "未填地址时使用厂商默认地址")
        ok(st["source"] == "界面配置", "状态来源标为界面配置")
        ok("sk-deepseek-secret" not in json.dumps(st, ensure_ascii=False),
           "状态脱敏：不返回明文密钥")
        ok(st["key_masked"].startswith("sk-") and "…" in st["key_masked"],
           "密钥以掩码形式展示")
        ok("DeepSeek" in st["note"] and "deepseek-chat" in st["note"],
           "状态说明写出当前厂商与模型")
        cfg_file = Path(os.environ["GAOKAO_LLM_CONFIG"])
        ok(cfg_file.exists(), "配置写入本机文件（路径可由 GAOKAO_LLM_CONFIG 隔离）")
        ok(cfg_file.resolve().is_relative_to(Path(tmpdir).resolve()),
           "配置落在指定临时目录，不碰仓库/活库")
        ok(json.loads(cfg_file.read_text(encoding="utf-8"))["api_key"] == "sk-deepseek-secret-abcdef",
           "本机配置文件保存密钥供调用")

        st2 = G.save_config("deepseek", "", model="deepseek-reasoner")
        ok(st2["configured"] and st2["model"] == "deepseek-reasoner",
           "留空 Key 且厂商不变时沿用已保存密钥并可改模型")
        ok(json.loads(cfg_file.read_text(encoding="utf-8"))["api_key"] == "sk-deepseek-secret-abcdef",
           "沿用后密钥未丢失")

        ok(G.save_config("ollama", "")["configured"] is True, "Ollama 无 Key 也可保存")
        G.clear_config()
        try:
            G.save_config("deepseek", "")
            ok(False, "必填 Key 的厂商未填 Key 应报错")
        except ValueError as exc:
            ok("API Key" in str(exc), "未填 API Key 保存被拒绝并提示")
        try:
            G.save_config("unknown", "k")
            ok(False, "未知厂商应报错")
        except ValueError:
            ok(True, "未知厂商保存被拒绝")
        try:
            G.save_config("custom", "k", "m", "")
            ok(False, "自定义厂商缺地址应报错")
        except ValueError as exc:
            ok("接口地址" in str(exc), "自定义厂商缺地址被拒绝并提示")
        try:
            G.save_config("deepseek", "k", timeout=999)
            ok(False, "非法超时应被拒绝")
        except ValueError:
            ok(True, "超时范围校验生效")

        # ---------- 4. OpenAI 兼容协议（mock） ----------
        base = f"http://127.0.0.1:{port}/v1"
        G.save_config("custom", "sk-custom-key-123456", "mock-model", base)
        ad = G.get_adapter()
        ok(ad is not None and ad.model == "mock-model" and ad.base_url == base,
           "按已保存配置创建统一适配器")
        _Mock.calls.clear()
        out = ad.chat([{"role": "system", "content": "S"}, {"role": "user", "content": "hi"}])
        ok(out == "OK from openai", "OpenAI 兼容 chat 解析返回文本")
        call = _Mock.calls[-1]
        ok(call["path"] == "/v1/chat/completions", "请求 OpenAI 兼容 /chat/completions")
        ok(call["headers"].get("Authorization") == "Bearer sk-custom-key-123456",
           "携带 Bearer 鉴权头")
        ok(call["body"]["model"] == "mock-model" and call["body"]["stream"] is False,
           "请求体带模型名且非流式")
        facts = [{"id": "f1", "tier": "A", "title": "学费区间", "value": "5300-28800",
                  "unit": "元/年", "org": "招生章程", "table": "school_fee_range",
                  "source_url": "https://example.edu.cn"}]
        gen = ad.generate("浙江工业大学学费多少？", facts, "草稿")
        ok("OK from openai" in gen, "generate 走统一 chat 返回文本")
        msgs = _Mock.calls[-1]["body"]["messages"]
        ok(msgs[0]["role"] == "system" and "只能使用" in msgs[0]["content"],
           "家长问答系统提示限定只能使用证据")
        ok("[证据1]" in msgs[1]["content"] and "school_fee_range" in msgs[1]["content"],
           "家长问答证据与库表随消息发送")
        try:
            ad.generate("q", [], "draft")
            ok(False, "无证据不应调用模型")
        except G.ModelUnavailable:
            ok(True, "无证据时抛 ModelUnavailable")
        _Mock.mode = "500"
        try:
            ad.chat([{"role": "user", "content": "hi"}])
            ok(False, "HTTP 500 应抛 ModelUnavailable")
        except G.ModelUnavailable as exc:
            ok("HTTP 500" in str(exc) and "mock upstream failure" in str(exc),
               "HTTP 错误带状态码与上游原因")
            ok("sk-custom-key" not in str(exc), "错误信息不泄露密钥")
        _Mock.mode = "ok"

        # ---------- 5. Anthropic 原生协议（mock） ----------
        G.save_config("anthropic", "sk-ant-secret-123456", "claude-test", base)
        ant = G.get_adapter()
        ok(ant is not None and ant.protocol == "anthropic", "Claude 使用 Anthropic 原生协议")
        _Mock.calls.clear()
        out2 = ant.chat([{"role": "system", "content": "只能使用证据"},
                         {"role": "user", "content": "你好"}])
        ok(out2 == "OK from claude", "Anthropic chat 解析 content 文本块")
        c2 = _Mock.calls[-1]
        h2 = {k.lower(): v for k, v in c2["headers"].items()}
        ok(c2["path"] == "/v1/messages", "Anthropic 请求 /messages")
        ok(h2.get("x-api-key") == "sk-ant-secret-123456"
           and h2.get("anthropic-version") == "2023-06-01",
           "Anthropic 携带 x-api-key 与 anthropic-version")
        ok(c2["body"].get("system") == "只能使用证据"
           and all(m["role"] != "system" for m in c2["body"]["messages"]),
           "system 消息被提升为 Anthropic system 参数")
        ok(c2["body"]["max_tokens"] > 0, "Anthropic 请求携带 max_tokens")

        # ---------- 6. 连接测试（成功/失败/缺 Key，不抛异常） ----------
        t_ant = G.test_connection("anthropic", "", "", "", None)
        ok(t_ant["ok"], "Anthropic 连接测试通过")
        G.save_config("custom", "sk-custom-key-123456", "mock-model", base)
        t_ok = G.test_connection("custom", "", "", "", None)
        ok(t_ok["ok"] and t_ok["provider"] == "custom" and t_ok["latency_ms"] >= 0,
           "连接测试使用已保存 Key 返回成功与耗时")
        ok("sk-custom-key" not in json.dumps(t_ok, ensure_ascii=False),
           "连接测试结果不含密钥")
        _Mock.mode = "500"
        t_bad = G.test_connection("custom", "", "", "", None)
        ok(t_bad["ok"] is False and "HTTP 500" in t_bad["message"],
           "上游失败时连接测试返回可读原因")
        _Mock.mode = "ok"
        G.clear_config()
        t_nokey = G.test_connection("deepseek", "", "", "", None)
        ok(t_nokey["ok"] is False and "API Key" in t_nokey["message"],
           "未填 Key 时测试直接提示，不发请求")
        t_unknown = G.test_connection("nope", "", "", "", None)
        ok(t_unknown["ok"] is False and "未知" in t_unknown["message"],
           "未知厂商测试给出提示")

        # ---------- 7. 优先级：界面配置 > 环境变量 ----------
        G.save_config("custom", "sk-cfg-key-123456", "cfg-model", base)
        os.environ["GAOKAO_LLM_BASE_URL"] = "http://127.0.0.1:1/v1"
        os.environ["GAOKAO_LLM_API_KEY"] = "sk-env-key-123456"
        os.environ["GAOKAO_LLM_MODEL"] = "env-model"
        pri = G.get_adapter()
        ok(pri is not None and pri.model == "cfg-model" and pri.base_url == base,
           "界面配置优先于环境变量")
        ok(G.status()["source"] == "界面配置", "状态来源为界面配置")
        G.clear_config()
        env_ad = G.get_adapter()
        ok(env_ad is not None and env_ad.model == "env-model"
           and G.status()["source"] == "环境变量",
           "清除界面配置后回退到环境变量")
        for k in ("GAOKAO_LLM_BASE_URL", "GAOKAO_LLM_API_KEY", "GAOKAO_LLM_MODEL"):
            os.environ.pop(k, None)

        # ---------- 8. HTTP 接口（供界面与业务调用） ----------
        client = TestClient(webapp_main.app)
        r = client.get("/api/llm/providers")
        ok(r.status_code == 200 and len(r.json()["providers"]) >= 14,
           "GET /api/llm/providers 返回厂商预设")
        ok(r.json()["status"]["configured"] is False, "接口返回当前未配置状态")
        ok(all("api_key" not in p for p in r.json()["providers"])
           and "api_key" not in r.json()["status"],
           "厂商接口响应不含 api_key 字段")
        bad = client.post("/api/llm/config", json={"provider": "deepseek", "api_key": ""})
        ok(bad.status_code == 400 and "API Key" in bad.json()["detail"],
           "POST /api/llm/config 缺 Key 返回 400")
        sv = client.post("/api/llm/config", json={"provider": "deepseek",
                                                 "api_key": "sk-http-secret-123456"})
        ok(sv.status_code == 200 and sv.json()["status"]["configured"],
           "POST /api/llm/config 只填 Key 保存成功")
        ok("sk-http-secret" not in sv.text, "保存接口响应不含明文密钥")
        gc = client.get("/api/llm/config")
        ok(gc.status_code == 200 and gc.json()["model"] == "deepseek-chat"
           and "sk-http-secret" not in gc.text,
           "GET /api/llm/config 返回脱敏状态与默认模型")
        client.post("/api/llm/config", json={"provider": "custom", "api_key": "sk-http-key-123456",
                                             "model": "mock-model", "base_url": base})
        tt = client.post("/api/llm/test", json={})
        ok(tt.status_code == 200 and tt.json()["ok"] is True,
           "POST /api/llm/test 使用已保存配置测试成功")
        dl = client.delete("/api/llm/config")
        ok(dl.status_code == 200 and dl.json()["status"]["configured"] is False,
           "DELETE /api/llm/config 清除配置")
        page = client.get("/settings/model")
        ok(page.status_code == 200 and "统一模型接口" in page.text,
           "GET /settings/model 模型设置页可访问")
    finally:
        srv.shutdown()
        srv.server_close()
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(tmpdir, ignore_errors=True)

    print(f"llm_gateway: PASS {PASS} FAIL {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
