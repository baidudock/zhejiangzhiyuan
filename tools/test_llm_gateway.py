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
        _Mock.calls.append({"method": "POST", "path": self.path,
                            "headers": dict(self.headers), "body": body})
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

    def do_GET(self):
        _Mock.calls.append({"method": "GET", "path": self.path,
                            "headers": dict(self.headers), "body": {}})
        if _Mock.mode == "401":
            err = json.dumps({"error": {"message": "invalid api key"}}).encode("utf-8")
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)
            return
        if self.path.endswith("/models"):
            out = {"object": "list", "data": [
                {"id": "mock-a", "object": "model"},
                {"id": "mock-b", "object": "model"},
                {"id": "mock-a", "object": "model"},
            ]}
        else:
            out = {"error": {"message": "not found"}}
        data = json.dumps(out, ensure_ascii=False).encode("utf-8")
        self.send_response(200 if self.path.endswith("/models") else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _clear_env() -> dict[str, str | None]:
    keys = ("GAOKAO_LLM_BASE_URL", "GAOKAO_LLM_API_KEY", "GAOKAO_LLM_MODEL",
            "GAOKAO_LLM_TIMEOUT", "GAOKAO_LLM_CONFIG", "GAOKAO_LLM_PROXY",
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
    old = {k: os.environ.get(k) for k in keys}
    for k in keys:
        os.environ.pop(k, None)
    return old


def main() -> int:
    tmpdir = tempfile.mkdtemp(prefix="gaokao_gw_test_")
    old_env = _clear_env()
    os.environ["GAOKAO_LLM_CONFIG"] = str(Path(tmpdir) / "llm_config.json")
    # 代理识别隔离：测试强制直连，避免本机真实 VPN/系统代理干扰断言（代理逻辑单独测）。
    os.environ["GAOKAO_LLM_PROXY"] = "direct"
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
        # 海外厂商默认超时 45s（30–60s），国内默认 20s
        plist = {p["id"]: p for p in G.provider_list()}
        ok(all(plist[k]["overseas"] is True and plist[k]["default_timeout"] == 45.0
               for k in ("openai", "anthropic", "gemini", "openrouter"))
           and plist["deepseek"]["overseas"] is False
           and plist["deepseek"]["default_timeout"] == 20.0,
           "厂商预设标注海外属性与默认超时（海外 45s / 国内 20s）")
        st_ov = G.save_config("openai", "sk-overseas-test-123456")
        ok(st_ov["timeout"] == 45.0 and G.get_adapter().timeout == 45.0
           and st_ov["overseas"] is True and "30–60 秒" in st_ov["timeout_hint"],
           "海外厂商默认超时 45 秒并给出界面提示")
        st_ov_short = G.save_config("openai", "", timeout=20)
        ok(st_ov_short["timeout"] == 20.0 and "30–60 秒" in st_ov_short["note"],
           "海外厂商显式设 20 秒时状态提示建议调大")
        st_cn = G.save_config("deepseek", "sk-cn-test-123456")
        ok(st_cn["timeout"] == 20.0 and st_cn["overseas"] is False
           and G.get_adapter().timeout == 20.0,
           "切回国内厂商默认超时 20 秒")
        ok(G.default_timeout_for_url("https://api.openai.com/v1") == 45.0
           and G.default_timeout_for_url("https://api.deepseek.com/v1") == 20.0,
           "环境变量接入按域名区分海外/国内默认超时")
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

        # ---------- 5b. 自动获取全部模型列表（GET /models） ----------
        _Mock.calls.clear()
        lm_ant = G.list_models("anthropic", "", "", None)
        ok(lm_ant["ok"] and lm_ant["models"] == ["mock-a", "mock-b"] and lm_ant["count"] == 2,
           "Anthropic 获取模型列表并去重")
        g1 = _Mock.calls[-1]
        h1 = {k.lower(): v for k, v in g1["headers"].items()}
        ok(g1["method"] == "GET" and g1["path"] == "/v1/models", "模型列表请求 GET /v1/models")
        ok(h1.get("x-api-key") == "sk-ant-secret-123456"
           and h1.get("anthropic-version") == "2023-06-01",
           "Anthropic 模型列表携带 x-api-key 与 anthropic-version")
        ok("sk-ant-secret" not in json.dumps(lm_ant, ensure_ascii=False),
           "模型列表结果不含密钥")

        G.save_config("custom", "sk-custom-key-123456", "mock-model", base)
        _Mock.calls.clear()
        lm = G.list_models("custom", "", "", None)
        ok(lm["ok"] and lm["models"] == ["mock-a", "mock-b"],
           "OpenAI 兼容获取模型列表（去重保持顺序）")
        g2 = _Mock.calls[-1]
        ok(g2["method"] == "GET" and g2["path"] == "/v1/models"
           and g2["headers"].get("Authorization") == "Bearer sk-custom-key-123456",
           "OpenAI 兼容模型列表携带 Bearer 鉴权")
        lm_exp = G.list_models("openai", "sk-explicit-key-123456", base, None)
        ok(lm_exp["ok"] and lm_exp["models"] == ["mock-a", "mock-b"],
           "未保存配置时可用表单 Key 获取模型列表")
        ok(_Mock.calls[-1]["headers"].get("Authorization") == "Bearer sk-explicit-key-123456",
           "表单 Key 生效于模型列表请求")

        _Mock.mode = "401"
        lm_401 = G.list_models("custom", "", "", None)
        ok(lm_401["ok"] is False and "HTTP 401" in lm_401["message"]
           and "invalid api key" in lm_401["message"],
           "模型列表鉴权失败返回可读原因")
        ok("sk-custom-key" not in json.dumps(lm_401, ensure_ascii=False),
           "模型列表失败信息不泄露密钥")
        _Mock.mode = "ok"

        ok(G._extract_model_ids([{"id": "a"}, "b", {"name": "c"}, {"id": "a"}]) == ["a", "b", "c"],
           "兼容顶层数组/字符串/name 字段并去重")
        ok(G._extract_model_ids({"models": [{"name": "qwen2.5:7b"}, {"name": "llama3.1:8b"}]})
           == ["qwen2.5:7b", "llama3.1:8b"], "兼容 Ollama models/name 形态")
        ok(G._extract_model_ids({"data": []}) == [] and G._extract_model_ids({}) == [],
           "空模型列表不报错")
        lm_nokey = G.list_models("deepseek", "", "", None)
        ok(lm_nokey["ok"] is False and "API Key" in lm_nokey["message"],
           "未填 Key 获取模型列表给出提示且不发请求")
        lm_unknown = G.list_models("nope", "", "", None)
        ok(lm_unknown["ok"] is False and "未知" in lm_unknown["message"],
           "未知厂商获取模型列表给出提示")

        # ---------- 6. 连接测试（成功/失败/缺 Key，不抛异常） ----------
        t_ok = G.test_connection("custom", "", "", "", None)
        ok(t_ok["ok"] and t_ok["provider"] == "custom" and t_ok["latency_ms"] >= 0,
           "连接测试使用已保存 Key 返回成功与耗时")
        ok(t_ok.get("route") == "直连", "连接测试返回实际使用的路由")
        ok("sk-custom-key" not in json.dumps(t_ok, ensure_ascii=False),
           "连接测试结果不含密钥")
        G.save_config("anthropic", "sk-ant-secret-123456", "claude-test", base)
        t_ant = G.test_connection("anthropic", "", "", "", None)
        ok(t_ant["ok"], "Anthropic 连接测试通过")
        G.save_config("custom", "sk-custom-key-123456", "mock-model", base)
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

        # ---------- 7b. VPN / 代理自动识别与路由 ----------
        ok(G.normalize_proxy("127.0.0.1:7890") == "http://127.0.0.1:7890",
           "代理地址自动补齐 http:// 前缀")
        ok(G.normalize_proxy("http=127.0.0.1:7890;https=127.0.0.1:7891") == "http://127.0.0.1:7891",
           "兼容 Windows ProxyServer 分协议写法")
        ok(G.normalize_proxy("socks5://127.0.0.1:1080") == "",
           "SOCKS 地址不被误当作 HTTP 代理")
        ok(G.normalize_proxy("direct") == "" and G.normalize_proxy("") == "",
           "direct/空值规整为空（直连）")
        ok(G.detect_proxy()["mode"] == "direct", "GAOKAO_LLM_PROXY=direct 时强制直连")

        old_sys = G._system_proxy
        old_probe = G._probe_local_proxy
        os.environ.pop("GAOKAO_LLM_PROXY", None)
        try:
            G._system_proxy = lambda: None
            G._probe_local_proxy = lambda *a, **k: None
            os.environ["HTTPS_PROXY"] = "127.0.0.1:7890"
            d_env = G.detect_proxy(probe=True)
            ok(d_env["mode"] == "env" and d_env["proxy"] == "http://127.0.0.1:7890",
               "无系统代理/本机端口时兜底识别环境变量 HTTPS_PROXY")

            # 电脑系统代理优先于运行环境注入的环境变量代理
            G._system_proxy = lambda: {"proxy": "http://localhost:15236",
                                       "source": "Windows 系统代理"}
            d_sys = G.detect_proxy(probe=False)
            ok(d_sys["mode"] == "system" and d_sys["proxy"] == "http://localhost:15236",
               "电脑 Windows 系统代理（VPN）优先于环境变量代理")

            # 本机常见代理端口优先于环境变量代理
            G._system_proxy = lambda: None
            G._probe_local_proxy = lambda *a, **k: (7890, "Clash / Mihomo")
            d_loc = G.detect_proxy(probe=True)
            ok(d_loc["mode"] == "local" and d_loc["proxy"] == "http://127.0.0.1:7890",
               "未开系统代理时优先探测本机常见代理端口（仍优先于环境变量）")

            G._probe_local_proxy = lambda *a, **k: None
            os.environ.pop("HTTPS_PROXY", None)
            d_dir = G.detect_proxy(probe=True)
            ok(d_dir["mode"] == "direct" and d_dir["proxy"] == "",
               "未检测到 VPN/代理时自动直连")
        finally:
            G._system_proxy = old_sys
            G._probe_local_proxy = old_probe
            os.environ.pop("HTTPS_PROXY", None)
        os.environ["GAOKAO_LLM_PROXY"] = "direct"

        ok(G.resolve_proxy("direct")["proxy"] == "", "界面配置直连时不使用代理")
        ok(G.resolve_proxy("127.0.0.1:7890")["proxy"] == "http://127.0.0.1:7890"
           and G.resolve_proxy("127.0.0.1:7890")["mode"] == "manual",
           "界面配置手动代理时规整并生效")

        ok(G._proxy_candidates("https://api.openai.com/v1", "direct") == [("直连", "")],
           "直连模式候选仅直连")
        ok(G._proxy_candidates("http://127.0.0.1:11434/v1", "http://127.0.0.1:7890")
           == [("直连", "")],
           "本机地址（Ollama）始终直连，不进入代理候选")
        old_sys = G._system_proxy
        old_probe = G._probe_local_proxy
        try:
            G._system_proxy = lambda: None
            G._probe_local_proxy = lambda *a, **k: None
            os.environ.pop("GAOKAO_LLM_PROXY", None)
            os.environ["HTTPS_PROXY"] = "http://127.0.0.1:7890"
            cand = G._proxy_candidates("https://api.openai.com/v1", "")
            ok(cand[0] == ("经代理 http://127.0.0.1:7890", "http://127.0.0.1:7890")
               and cand[-1] == ("直连", ""),
               "自动模式候选：识别到的代理优先，直连作为回退")
            os.environ.pop("HTTPS_PROXY", None)
        finally:
            G._system_proxy = old_sys
            G._probe_local_proxy = old_probe
            os.environ["GAOKAO_LLM_PROXY"] = "direct"

        st_p = G.save_config("custom", "sk-proxy-key-123456", "mock-model", base, None,
                             "127.0.0.1:7890")
        ok(st_p["proxy"] == "http://127.0.0.1:7890", "保存配置时记录并规整代理设置")
        try:
            G.save_config("custom", "sk-proxy-key-123456", "mock-model", base, None,
                          "socks5://127.0.0.1:1080")
            ok(False, "SOCKS 代理应被拒绝")
        except ValueError as exc:
            ok("HTTP/HTTPS" in str(exc), "SOCKS 代理被拒绝并提示改用 HTTP 代理端口")
        ok(G.load_config().get("proxy") == "http://127.0.0.1:7890",
           "SOCKS 拒绝后原代理设置未被破坏")

        # 真实走代理：目标为非本机域名，请求应以绝对地址到达代理服务器
        _Mock.calls.clear()
        G.save_config("custom", "sk-proxy-key-123456", "mock-model",
                      "http://example.invalid/v1", None, f"http://127.0.0.1:{port}")
        ad_p = G.get_adapter()
        ok(ad_p.chat([{"role": "user", "content": "hi"}]) == "OK from openai",
           "配置代理后模型请求可经代理完成")
        ok(_Mock.calls and _Mock.calls[-1]["path"] == "http://example.invalid/v1/chat/completions",
           "请求以绝对地址发往代理服务器（证明走了代理）")
        ok(_Mock.calls[-1]["headers"].get("Authorization") == "Bearer sk-proxy-key-123456",
           "经代理请求仍携带鉴权头")

        # 自动模式走识别到的代理（GAOKAO_LLM_PROXY 显式指定代理）
        _Mock.calls.clear()
        os.environ["GAOKAO_LLM_PROXY"] = f"http://127.0.0.1:{port}"
        G.save_config("custom", "sk-proxy-key-123456", "mock-model",
                      "http://example.invalid/v1", None, "")
        ad_auto = G.get_adapter()
        ok(ad_auto.chat([{"role": "user", "content": "hi"}]) == "OK from openai",
           "自动模式经识别到的代理完成请求")
        ok(ad_auto.last_route.startswith("经代理")
           and _Mock.calls[-1]["path"] == "http://example.invalid/v1/chat/completions",
           "自动模式记录实际路由为经代理")
        os.environ["GAOKAO_LLM_PROXY"] = "direct"

        # 手动代理不可用：不偷偷回退，错误信息包含路由与原因
        G.save_config("custom", "sk-proxy-key-123456", "mock-model",
                      "http://example.invalid/v1", None, "http://127.0.0.1:1")
        try:
            G.get_adapter().chat([{"role": "user", "content": "hi"}])
            ok(False, "手动代理不可用应抛 ModelUnavailable")
        except G.ModelUnavailable as exc:
            msg = str(exc)
            ok("模型接口不可达" in msg and "经代理 http://127.0.0.1:1" in msg,
               "手动代理不可用时错误信息标明路由与原因（不偷偷改路由）")

        # 本机地址始终直连：即使配置了不可用代理，本地 mock/Ollama 仍可访问
        _Mock.calls.clear()
        G.save_config("custom", "sk-proxy-key-123456", "mock-model", base, None,
                      "http://127.0.0.1:1")
        ad_l = G.get_adapter()
        ok(ad_l.chat([{"role": "user", "content": "hi"}]) == "OK from openai",
           "本机地址绕过代理直连，Ollama/mock 不受 VPN 影响")
        ok(_Mock.calls[-1]["path"] == "/v1/chat/completions", "本机直连请求为相对路径")
        ok(G._is_local_url("http://127.0.0.1:11434/v1")
           and G._is_local_url("http://localhost:11434/v1")
           and not G._is_local_url("https://api.openai.com/v1"),
           "本机地址判定正确（127.0.0.1 / localhost 直连）")

        st_proxy = G.status()
        ok("proxy_detected" in st_proxy and "proxy_effective" in st_proxy,
           "状态接口返回代理识别结果与生效代理")
        ok(st_proxy["proxy_effective"]["proxy"] == "http://127.0.0.1:1",
           "状态返回当前生效代理")
        G.clear_config()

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
                                                 "api_key": "sk-http-secret-123456",
                                                 "proxy": "127.0.0.1:7890"})
        ok(sv.status_code == 200 and sv.json()["status"]["configured"],
           "POST /api/llm/config 只填 Key 保存成功")
        ok(sv.json()["status"]["proxy"] == "http://127.0.0.1:7890",
           "POST /api/llm/config 可保存并规整代理设置")
        pv = client.post("/api/llm/config", json={"provider": "deepseek",
                                                  "api_key": "sk-http-secret-123456",
                                                  "proxy": "socks5://127.0.0.1:1080"})
        ok(pv.status_code == 400 and "HTTP/HTTPS" in pv.json()["detail"],
           "POST /api/llm/config 拒绝 SOCKS 代理并提示")
        pr = client.get("/api/llm/proxy")
        ok(pr.status_code == 200 and pr.json()["detected"]["mode"] == "direct"
           and pr.json()["effective"]["proxy"] == "http://127.0.0.1:7890",
           "GET /api/llm/proxy 返回识别结果与生效代理")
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
        lm_api = client.post("/api/llm/models", json={})
        ok(lm_api.status_code == 200 and lm_api.json()["ok"] is True
           and lm_api.json()["models"] == ["mock-a", "mock-b"],
           "POST /api/llm/models 返回可用模型列表")
        ok("sk-http-key" not in lm_api.text, "模型列表接口响应不含密钥")
        lm_bad = client.post("/api/llm/models", json={"provider": "deepseek", "api_key": ""})
        ok(lm_bad.status_code == 200 and lm_bad.json()["ok"] is False
           and "API Key" in lm_bad.json()["message"],
           "模型列表接口缺 Key 时返回可读提示")
        dl = client.delete("/api/llm/config")
        ok(dl.status_code == 200 and dl.json()["status"]["configured"] is False,
           "DELETE /api/llm/config 清除配置")
        page = client.get("/settings/model")
        ok(page.status_code == 200 and "统一模型接口" in page.text,
           "GET /settings/model 模型设置页可访问")
        ok('id="btn-models"' in page.text and "/api/llm/models" in page.text,
           "模型设置页有「自动获取全部模型」按钮并调用列表接口")
        ok('id="proxy-mode"' in page.text and 'id="btn-proxy-detect"' in page.text
           and "/api/llm/proxy" in page.text,
           "模型设置页有 VPN/代理自动识别控件与重新识别按钮")
        ok('id="timeout-hint"' in page.text and '30–60 秒' in page.text
           and 'defaultTimeout' in page.text,
           "模型设置页按厂商切换默认超时并提示海外 30–60 秒")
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
