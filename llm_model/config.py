import os
from dataclasses import dataclass
from typing import Tuple


@dataclass(slots=True)
class DeepSeekConfig:
    """DeepSeek client configuration.

    Notes
    -----
    1. API key should be supplied by environment variable `DEEPSEEK_API_KEY`.
    2. `user_id` in DeepSeek requests is derived from `session_id` by the service
       so that multiple sessions remain isolated on the API side as well.
    """

    api_key: str
    base_url: str = "https://api.deepseek.com"
    balance_url: str = "https://api.deepseek.com/user/balance"
    model: str = "deepseek-v4-flash"
    thinking_enabled: bool = False
    reasoning_effort: str = "high"
    supported_models: Tuple[str, ...] = (
        "deepseek-v4-flash",
        "deepseek-v4-pro",
    )
    # API 认证方式：
    #   "authorization"  -> 用 Authorization: Bearer <key>（DeepSeek 官方等标准 OpenAI 兼容服务）
    #   "x-litellm-api-key" -> 用 x-litellm-api-key: <key>（LiteLLM 网关；其 nginx 会拒绝 Bearer）
    auth_header: str = "authorization"

    @classmethod
    def from_env(cls) -> "DeepSeekConfig":
        api_key = os.getenv("DEEPSEEK_API_KEY", "").strip()
        if not api_key:
            raise ValueError(
                "环境变量 DEEPSEEK_API_KEY 未设置，请先导出你的 DeepSeek API Key。"
            )

        base_url = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip()
        # 余额接口默认跟随 base_url：换服务商时无需单独改 balance_url。
        # 若服务商余额接口路径不同，可用 DEEPSEEK_BALANCE_URL 单独覆盖。
        default_balance_url = (
            f"{base_url.rstrip('/')}/user/balance"
            if base_url
            else "https://api.deepseek.com/user/balance"
        )
        balance_url = os.getenv(
            "DEEPSEEK_BALANCE_URL", default_balance_url
        ).strip()
        model = os.getenv("DEEPSEEK_MODEL", "deepseek-v4-flash").strip()
        thinking_enabled = os.getenv("DEEPSEEK_THINKING", "false").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        reasoning_effort = os.getenv("DEEPSEEK_REASONING_EFFORT", "high").strip()
        auth_header = os.getenv(
            "DEEPSEEK_AUTH_HEADER", "authorization"
        ).strip().lower()

        return cls(
            api_key=api_key,
            base_url=base_url,
            balance_url=balance_url,
            model=model,
            thinking_enabled=thinking_enabled,
            reasoning_effort=reasoning_effort,
            auth_header=auth_header,
        )
