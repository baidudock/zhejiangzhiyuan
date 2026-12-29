"""统一模型接口（参考 ccswitch）：一套配置，多厂商预设，填 API Key 即用。

设计目标
--------
  - **统一入口**：所有需要大模型的功能（家长问答等）只调用本模块的
    `get_adapter()` / `chat()`，不再各自读环境变量、各自拼请求。
  - **主流厂商预设**：内置 DeepSeek / 通义千问 / 智谱 / Kimi / 硅基流动 /
    火山方舟 / 腾讯混元 / 百度千帆 / OpenAI / Claude / Gemini / OpenRouter /
    Ollama / 自定义 OpenAI 兼容。选厂商 → 只填 API Key → 保存即可调用；
    接口地址与默认模型已内置，可改。
  - **协议统一**：OpenAI 兼容（`/chat/completions`）与 Anthropic（`/messages`），
    对上层暴露同一个 `chat(messages)` / `generate(question, facts, draft)`。
  - **密钥安全**：配置只落本机 `data/local/llm_config.json`（`data/*` 已在
    `.gitignore` 忽略，不入库）；接口/日志/状态一律只返回掩码，不返回明文。
  - **兼容旧环境变量**：`GAOKAO_LLM_BASE_URL` / `GAOKAO_LLM_API_KEY` /
    `GAOKAO_LLM_MODEL` / `GAOKAO_LLM_TIMEOUT` 仍可用；
    优先级：界面保存的配置 > 环境变量。
  - **只作表述层**：任何网络/协议/解析失败都抛 `ModelUnavailable`，由调用方
    降级，不影响主流程。

配置文件路径可用环境变量 `GAOKAO_LLM_CONFIG` 覆盖（测试隔离用）。
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

# 复用 info_ai 的异常类型，保持上层降级逻辑一致。
from info_ai import ModelUnavailable

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = ROOT / "data" / "local" / "llm_config.json"

MASKED_TOKENS = {"****", "已保存", "已保存（留空表示不修改）"}

SYSTEM_PROMPT = """你是浙江高考志愿平台的表述助手。你必须遵守以下铁律：
1. 只能使用用户消息中给出的【证据】回答，禁止使用任何外部知识、常识或推测补充事实。
2. 每个包含数字、年份、比例、位次、分数、学费、名单的句子，必须在句末标注对应证据编号，如 [证据1]。
3. 不得出现证据中没有的数字、院校名、专业名、政策结论；证据不足时明确写「现有证据不足，我们不知道」，不要猜测。
4. 禁止使用「录取概率」「保证录取」「一定能」「必然」「100%」等话术；系统统一口径是「相对把握度」。
5. 不得把参考值或第三方数据说成官方；不得做跨层比较。
6. 用简洁中文回答，先结论后依据，不超过 300 字；不要编造链接。"""

# ---------------------------------------------------------------------------
# 主流厂商预设：选厂商后只需填 API Key（地址与默认模型已内置，可覆盖）
# ---------------------------------------------------------------------------
PROVIDERS: list[dict[str, Any]] = [
    {
        "id": "deepseek",
        "name": "DeepSeek 深度求索",
        "protocol": "openai",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "key_url": "https://platform.deepseek.com/api_keys",
        "requires_key": True,
        "note": "中文问答稳定、性价比高；默认 deepseek-chat",
    },
    {
        "id": "qwen",
        "name": "通义千问（阿里云百炼）",
        "protocol": "openai",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_model": "qwen-plus",
        "models": ["qwen-turbo", "qwen-plus", "qwen-max", "qwen-long"],
        "key_url": "https://bailian.console.aliyun.com/?apiKey=1",
        "requires_key": True,
        "note": "百炼 OpenAI 兼容模式；默认 qwen-plus",
    },
    {
        "id": "zhipu",
        "name": "智谱 GLM",
        "protocol": "openai",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "default_model": "glm-4-flash",
        "models": ["glm-4-flash", "glm-4-air", "glm-4-plus"],
        "key_url": "https://open.bigmodel.cn/usercenter/apikeys",
        "requires_key": True,
        "note": "glm-4-flash 免费额度适合先试用",
    },
    {
        "id": "moonshot",
        "name": "月之暗面 Kimi",
        "protocol": "openai",
        "base_url": "https://api.moonshot.cn/v1",
        "default_model": "moonshot-v1-8k",
        "models": ["moonshot-v1-8k", "moonshot-v1-32k", "kimi-latest"],
        "key_url": "https://platform.moonshot.cn/console/api-keys",
        "requires_key": True,
        "note": "长文本见长；默认 moonshot-v1-8k",
    },
    {
        "id": "siliconflow",
        "name": "硅基流动 SiliconFlow",
        "protocol": "openai",
        "base_url": "https://api.siliconflow.cn/v1",
        "default_model": "deepseek-ai/DeepSeek-V3",
        "models": ["deepseek-ai/DeepSeek-V3", "Qwen/Qwen2.5-72B-Instruct", "THUDM/glm-4-9b-chat"],
        "key_url": "https://cloud.siliconflow.cn/account/ak",
        "requires_key": True,
        "note": "一个 Key 可调多种开源模型；默认 DeepSeek-V3",
    },
    {
        "id": "ark",
        "name": "火山方舟（豆包）",
        "protocol": "openai",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "default_model": "doubao-seed-1-6-250615",
        "models": ["doubao-seed-1-6-250615", "doubao-1-5-pro-32k-250115"],
        "key_url": "https://console.volcengine.com/ark/region:ark+cn-beijing/apiKey",
        "requires_key": True,
        "note": "也可把模型改成控制台里的接入点 ID（ep-...）",
    },
    {
        "id": "hunyuan",
        "name": "腾讯混元",
        "protocol": "openai",
        "base_url": "https://api.hunyuan.cloud.tencent.com/v1",
        "default_model": "hunyuan-turbos-latest",
        "models": ["hunyuan-turbos-latest", "hunyuan-large", "hunyuan-standard"],
        "key_url": "https://console.cloud.tencent.com/hunyuan/api-key",
        "requires_key": True,
        "note": "OpenAI 兼容接口；默认 hunyuan-turbos-latest",
    },
    {
        "id": "qianfan",
        "name": "百度千帆（文心）",
        "protocol": "openai",
        "base_url": "https://qianfan.baidubce.com/v2",
        "default_model": "ernie-4.5-turbo-128k",
        "models": ["ernie-4.5-turbo-128k", "ernie-speed-128k"],
        "key_url": "https://console.bce.baidu.com/iam/#/iam/apikey/list",
        "requires_key": True,
        "note": "千帆 v2 OpenAI 兼容接口；默认 ernie-4.5-turbo-128k",
    },
    {
        "id": "openai",
        "name": "OpenAI",
        "protocol": "openai",
        "base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o-mini",
        "models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini"],
        "key_url": "https://platform.openai.com/api-keys",
        "requires_key": True,
        "note": "默认 gpt-4o-mini；网络需可访问",
    },
    {
        "id": "anthropic",
        "name": "Anthropic Claude",
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com/v1",
        "default_model": "claude-3-5-haiku-latest",
        "models": ["claude-3-5-haiku-latest", "claude-sonnet-4-5", "claude-3-5-sonnet-latest"],
        "key_url": "https://console.anthropic.com/settings/keys",
        "requires_key": True,
        "note": "走 Anthropic 原生 /messages 协议；默认 claude-3-5-haiku-latest",
    },
    {
        "id": "gemini",
        "name": "Google Gemini",
        "protocol": "openai",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "default_model": "gemini-2.5-flash",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"],
        "key_url": "https://aistudio.google.com/app/apikey",
        "requires_key": True,
        "note": "使用 Gemini 的 OpenAI 兼容端点；默认 gemini-2.5-flash",
    },
    {
        "id": "openrouter",
        "name": "OpenRouter",
        "protocol": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "default_model": "openai/gpt-4o-mini",
        "models": ["openai/gpt-4o-mini", "deepseek/deepseek-chat", "anthropic/claude-3.5-haiku"],
        "key_url": "https://openrouter.ai/keys",
        "requires_key": True,
        "note": "一个 Key 聚合多家模型；模型名用 provider/model 形式",
    },
    {
        "id": "ollama",
        "name": "Ollama（本机离线）",
        "protocol": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "default_model": "qwen2.5:7b",
        "models": ["qwen2.5:7b", "deepseek-r1:7b", "llama3.1:8b"],
        "key_url": "https://ollama.com/download",
        "requires_key": False,
        "note": "本机已启动 ollama 即可，无需 API Key；默认 qwen2.5:7b",
    },
    {
        "id": "custom",
        "name": "自定义（OpenAI 兼容）",
        "protocol": "openai",
        "base_url": "",
        "default_model": "",
        "models": [],
        "key_url": "",
        "requires_key": True,
        "note": "自填接口地址（到 /v1）与模型名，任何 OpenAI 兼容服务都行",
    },
]

_BY_ID = {p["id"]: p for p in PROVIDERS}


# ---------------------------------------------------------------------------
# 配置读写（本地文件，密钥不落仓库、不进日志、不通过接口返回明文）
# ---------------------------------------------------------------------------
def config_path() -> Path:
    override = (os.environ.get("GAOKAO_LLM_CONFIG") or "").strip()
    return Path(override) if override else DEFAULT_CONFIG_PATH


def get_provider(provider_id: str) -> dict[str, Any] | None:
    return _BY_ID.get((provider_id or "").strip())


def provider_list() -> list[dict[str, Any]]:
    """厂商预设（不含任何密钥），供界面下拉与提示使用。"""
    return [dict(p) for p in PROVIDERS]


def mask_key(key: str) -> str:
    k = (key or "").strip()
    if not k:
        return ""
    if len(k) <= 8:
        return "****"
    return f"{k[:3]}…{k[-4:]}"


def load_config() -> dict[str, Any]:
    """读取本机配置；不存在或损坏时返回空字典（不抛异常）。"""
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    for k in ("provider", "api_key", "model", "base_url"):
        v = data.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()
    if isinstance(data.get("timeout"), (int, float)):
        out["timeout"] = float(data["timeout"])
    if isinstance(data.get("updated_at"), str):
        out["updated_at"] = data["updated_at"]
    return out


def _coerce_timeout(value: Any, fallback: float = 20.0) -> float:
    if value in (None, ""):
        return fallback
    try:
        t = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("超时时间必须是数字（秒）") from exc
    if t < 3 or t > 120:
        raise ValueError("超时时间需在 3–120 秒之间")
    return t


def save_config(provider: str, api_key: str = "", model: str = "",
                base_url: str = "", timeout: Any = None) -> dict[str, Any]:
    """保存厂商配置：只填 API Key 即可，地址/模型用预设默认值。

    - api_key 留空且厂商不变时沿用已保存的 Key（界面「留空表示不修改」）。
    - 返回脱敏后的 status()，绝不返回明文密钥。
    """
    preset = get_provider(provider)
    if preset is None:
        raise ValueError(f"未知的模型厂商：{provider}")
    existing = load_config()
    same = existing.get("provider") == preset["id"]

    key = (api_key or "").strip()
    if key in MASKED_TOKENS:
        key = ""
    if not key and same:
        key = str(existing.get("api_key") or "")
    if preset["requires_key"] and not key:
        raise ValueError("请填写 API Key")

    url = (base_url or "").strip() or preset["base_url"]
    mdl = (model or "").strip() or preset["default_model"]
    if not url:
        raise ValueError("请填写接口地址（Base URL）")
    if not mdl:
        raise ValueError("请填写模型名")
    tmo = _coerce_timeout(timeout, float(existing.get("timeout") or 20.0) if same else 20.0)

    cfg = {
        "provider": preset["id"],
        "api_key": key,
        "model": mdl,
        "base_url": url,
        "timeout": tmo,
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return status()


def clear_config() -> dict[str, Any]:
    """删除本机保存的模型配置（不影响环境变量）。"""
    try:
        config_path().unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass
    return status()


# ---------------------------------------------------------------------------
# 适配器：OpenAI 兼容 / Anthropic 两种协议，对上层同一套方法
# ---------------------------------------------------------------------------
def _http_error_message(exc: urllib.error.HTTPError) -> str:
    msg = ""
    try:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            data = json.loads(raw)
            err = data.get("error") if isinstance(data, dict) else None
            if isinstance(err, dict):
                msg = str(err.get("message") or "")
            elif err:
                msg = str(err)
            if not msg and isinstance(data, dict):
                msg = str(data.get("message") or "")
        except ValueError:
            msg = raw
    except Exception:  # noqa: BLE001
        msg = ""
    msg = " ".join(msg.split())[:160]
    return f"模型接口返回 HTTP {exc.code}" + (f"：{msg}" if msg else "")


def _extract_openai_text(data: Any) -> str:
    msg = data["choices"][0]["message"]
    content = msg.get("content")
    if isinstance(content, list):
        return "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    return content if isinstance(content, str) else ""


def _extract_anthropic_text(data: Any) -> str:
    blocks = data["content"]
    if not isinstance(blocks, list):
        return ""
    return "".join(str(b.get("text") or "") for b in blocks
                   if isinstance(b, dict) and b.get("type") == "text")


class ModelAdapter:
    """统一模型适配器：`chat(messages)` 通用对话，`generate(...)` 家长问答表述。"""

    def __init__(self, base_url: str, api_key: str, model: str, timeout: float = 20.0,
                 protocol: str = "openai", provider: str = "custom") -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.api_key = (api_key or "").strip()
        self.model = (model or "").strip()
        self.timeout = float(timeout or 20.0)
        self.protocol = protocol if protocol in ("openai", "anthropic") else "openai"
        self.provider = provider

    # ---- 请求构造 ----
    def _endpoint(self, suffix: str) -> str:
        if self.base_url.endswith(suffix):
            return self.base_url
        return f"{self.base_url}{suffix}"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.protocol == "anthropic":
            if self.api_key:
                headers["x-api-key"] = self.api_key
            headers["anthropic-version"] = "2023-06-01"
        elif self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _messages(self, question: str, facts: list[dict[str, Any]], draft: str) -> list[dict[str, str]]:
        lines = []
        for i, f in enumerate(facts, 1):
            bits = [f"标题={f.get('title') or ''}"]
            if f.get("value") not in (None, ""):
                bits.append(f"数值={f.get('value')}{f.get('unit') or ''}")
            if f.get("year"):
                bits.append(f"年份={f.get('year')}")
            if f.get("org"):
                bits.append(f"来源={f.get('org')}")
            if f.get("source_url"):
                bits.append(f"链接={f.get('source_url')}")
            if f.get("table"):
                bits.append(f"库表={f.get('table')}")
            if f.get("note"):
                bits.append(f"说明={f.get('note')}")
            lines.append(f"[证据{i}] " + "；".join(bits))
        user = ("【问题】" + question + "\n\n【证据】\n" + "\n".join(lines)
                + "\n\n【参考草稿（确定性模板，可改写但不得改变事实）】\n" + draft)
        return [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user}]

    # ---- 统一对话入口 ----
    def chat(self, messages: list[dict[str, str]], max_tokens: int = 800,
             temperature: float = 0.0) -> str:
        if self.protocol == "anthropic":
            return self._chat_anthropic(messages, max_tokens, temperature)
        return self._chat_openai(messages, max_tokens, temperature)

    def _post(self, url: str, payload: dict[str, Any]) -> Any:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise ModelUnavailable(_http_error_message(exc)) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ModelUnavailable(f"模型接口不可达：{type(exc).__name__}") from exc
        try:
            return json.loads(body)
        except ValueError as exc:
            raise ModelUnavailable("模型返回格式无法解析") from exc

    def _chat_openai(self, messages: list[dict[str, str]], max_tokens: int,
                     temperature: float) -> str:
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        data = self._post(self._endpoint("/chat/completions"), payload)
        try:
            text = _extract_openai_text(data)
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ModelUnavailable("模型返回格式无法解析") from exc
        if not isinstance(text, str) or not text.strip():
            raise ModelUnavailable("模型返回空内容")
        return text.strip()

    def _chat_anthropic(self, messages: list[dict[str, str]], max_tokens: int,
                        temperature: float) -> str:
        system_parts = [str(m.get("content") or "") for m in messages if m.get("role") == "system"]
        conv = [{"role": m.get("role") or "user", "content": str(m.get("content") or "")}
                for m in messages if m.get("role") != "system"]
        if not conv:
            raise ModelUnavailable("没有可发送的对话内容")
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": conv,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        data = self._post(self._endpoint("/messages"), payload)
        try:
            text = _extract_anthropic_text(data)
        except (KeyError, TypeError) as exc:
            raise ModelUnavailable("模型返回格式无法解析") from exc
        if not isinstance(text, str) or not text.strip():
            raise ModelUnavailable("模型返回空内容")
        return text.strip()

    # ---- 家长问答表述接口（与 parent_ai 约定一致）----
    def generate(self, question: str, facts: list[dict[str, Any]], draft: str) -> str:
        if not facts:
            raise ModelUnavailable("没有证据，不调用模型")
        return self.chat(self._messages(question, facts, draft), max_tokens=800, temperature=0.0)

    def ping(self) -> str:
        """最小连通性探测：只要求模型回 OK。"""
        return self.chat([{"role": "user", "content": "请只回复 OK"}],
                         max_tokens=16, temperature=0.0)


# ---------------------------------------------------------------------------
# 适配器构造：界面配置 > 环境变量
# ---------------------------------------------------------------------------
def from_env() -> ModelAdapter | None:
    """按环境变量构造适配器；缺任一必填项即返回 None（不发起网络请求）。"""
    base_url = (os.environ.get("GAOKAO_LLM_BASE_URL") or "").strip()
    api_key = (os.environ.get("GAOKAO_LLM_API_KEY") or "").strip()
    model = (os.environ.get("GAOKAO_LLM_MODEL") or "").strip()
    if not (base_url and api_key and model):
        return None
    try:
        timeout = float(os.environ.get("GAOKAO_LLM_TIMEOUT") or 20)
    except ValueError:
        timeout = 20.0
    return ModelAdapter(base_url, api_key, model, timeout, protocol="openai", provider="env")


def from_config() -> ModelAdapter | None:
    """按界面保存的本机配置构造适配器；未配置/损坏返回 None。"""
    cfg = load_config()
    preset = get_provider(str(cfg.get("provider") or ""))
    if preset is None:
        return None
    key = str(cfg.get("api_key") or "")
    model = str(cfg.get("model") or preset["default_model"])
    base_url = str(cfg.get("base_url") or preset["base_url"])
    if not model or not base_url:
        return None
    if preset["requires_key"] and not key:
        return None
    return ModelAdapter(base_url, key, model, float(cfg.get("timeout") or 20.0),
                        protocol=preset["protocol"], provider=preset["id"])


def get_adapter() -> ModelAdapter | None:
    """业务统一入口：界面配置优先，其次旧环境变量；都没有返回 None（不联网）。"""
    return from_config() or from_env()


def status() -> dict[str, Any]:
    """只读状态（供界面/健康检查展示，不泄露密钥明文）。"""
    info: dict[str, Any] | None = None
    cfg = load_config()
    preset = get_provider(str(cfg.get("provider") or "")) if cfg else None
    if preset is not None:
        key = str(cfg.get("api_key") or "")
        if cfg.get("model") and (key or not preset["requires_key"]):
            info = {
                "configured": True,
                "provider": preset["id"],
                "provider_name": preset["name"],
                "model": str(cfg.get("model")),
                "base_url": str(cfg.get("base_url") or preset["base_url"]),
                "protocol": preset["protocol"],
                "key_masked": mask_key(key),
                "source": "界面配置",
                "updated_at": str(cfg.get("updated_at") or ""),
            }
    if info is None:
        base_url = (os.environ.get("GAOKAO_LLM_BASE_URL") or "").strip()
        api_key = (os.environ.get("GAOKAO_LLM_API_KEY") or "").strip()
        model = (os.environ.get("GAOKAO_LLM_MODEL") or "").strip()
        if base_url and api_key and model:
            info = {
                "configured": True,
                "provider": "env",
                "provider_name": "环境变量",
                "model": model,
                "base_url": base_url,
                "protocol": "openai",
                "key_masked": mask_key(api_key),
                "source": "环境变量",
                "updated_at": "",
            }
    if info is None:
        info = {
            "configured": False, "provider": "", "provider_name": "", "model": "",
            "base_url": "", "protocol": "", "key_masked": "", "source": "", "updated_at": "",
        }
    info["config_path"] = str(config_path())
    info["note"] = (
        f"AI 表述已启用：{info['provider_name']} · {info['model']}"
        "（只引用库内/官方证据，通过后置校验后输出）"
        if info["configured"] else
        "未配置外部模型：使用确定性模板与结构化出处（可在「模型设置」填 API Key 启用）"
    )
    return info


def test_connection(provider: str | None = None, api_key: str = "", model: str = "",
                    base_url: str = "", timeout: Any = None) -> dict[str, Any]:
    """连通性测试：按表单参数（缺省回退已保存配置）发一次最小请求。

    不抛异常、不改配置；返回 {ok, message, latency_ms, provider, model}。
    """
    saved = load_config()
    pid = (provider or "").strip() or str(saved.get("provider") or "")
    preset = get_provider(pid)
    if preset is None:
        return {"ok": False, "message": f"未知的模型厂商：{pid or '（未选择）'}",
                "latency_ms": 0, "provider": pid, "model": ""}
    same = saved.get("provider") == pid
    key = (api_key or "").strip()
    if key in MASKED_TOKENS:
        key = ""
    if not key and same:
        key = str(saved.get("api_key") or "")
    if preset["requires_key"] and not key:
        return {"ok": False, "message": "请填写 API Key", "latency_ms": 0,
                "provider": pid, "model": (model or "").strip() or preset["default_model"]}
    url = (base_url or "").strip() or (str(saved.get("base_url") or "") if same else "") or preset["base_url"]
    mdl = (model or "").strip() or (str(saved.get("model") or "") if same else "") or preset["default_model"]
    if not url:
        return {"ok": False, "message": "请填写接口地址（Base URL）", "latency_ms": 0,
                "provider": pid, "model": mdl}
    if not mdl:
        return {"ok": False, "message": "请填写模型名", "latency_ms": 0, "provider": pid, "model": ""}
    try:
        tmo = _coerce_timeout(timeout, float(saved.get("timeout") or 15.0) if same else 15.0)
    except ValueError as exc:
        return {"ok": False, "message": str(exc), "latency_ms": 0, "provider": pid, "model": mdl}
    tmo = min(tmo, 30.0)
    adapter = ModelAdapter(url, key, mdl, tmo, protocol=preset["protocol"], provider=pid)
    t0 = time.monotonic()
    try:
        reply = adapter.ping()
        ms = int((time.monotonic() - t0) * 1000)
        return {"ok": True, "message": f"连接成功（模型回复：{reply[:40]}）",
                "latency_ms": ms, "provider": pid, "model": mdl}
    except ModelUnavailable as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return {"ok": False, "message": str(exc), "latency_ms": ms,
                "provider": pid, "model": mdl}
    except Exception as exc:  # noqa: BLE001
        ms = int((time.monotonic() - t0) * 1000)
        return {"ok": False, "message": f"测试失败：{type(exc).__name__}", "latency_ms": ms,
                "provider": pid, "model": mdl}
