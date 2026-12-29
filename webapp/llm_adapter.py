"""兼容门面：统一模型接口实现见 `llm_gateway.py`。

保留旧的导入名（`from_env` / `status` / `OpenAICompatAdapter` / `SYSTEM_PROMPT`），
业务侧统一改用 `get_adapter()`（界面配置优先，其次环境变量）。
"""
from __future__ import annotations

from llm_gateway import (  # noqa: F401
    GENERAL_PROMPT,
    PROVIDERS,
    SYSTEM_PROMPT,
    ModelAdapter,
    ModelUnavailable,
    clear_config,
    config_path,
    detect_proxy,
    from_config,
    from_env,
    get_adapter,
    get_provider,
    list_models,
    load_config,
    mask_key,
    normalize_proxy,
    provider_list,
    resolve_proxy,
    save_config,
    status,
    test_connection,
)

# 旧类名兼容：构造签名与行为一致（OpenAI 兼容 /chat/completions）。
OpenAICompatAdapter = ModelAdapter

__all__ = [
    "GENERAL_PROMPT", "PROVIDERS", "SYSTEM_PROMPT", "ModelAdapter", "ModelUnavailable",
    "OpenAICompatAdapter", "clear_config", "config_path", "detect_proxy", "from_config",
    "from_env", "get_adapter", "get_provider", "list_models", "load_config", "mask_key",
    "normalize_proxy", "provider_list", "resolve_proxy", "save_config", "status",
    "test_connection",
]
