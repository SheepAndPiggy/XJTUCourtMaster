from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

import requests

from .config import DeepSeekConfig

ToolHandler = Callable[..., Any]


@dataclass(slots=True)
class RegisteredTool:
    name: str
    description: str
    parameters: Dict[str, Any]
    handler: ToolHandler
    strict: bool = False
    roles: tuple[str, ...] = ("user", "admin")
    read_only: bool = True
    dangerous: bool = False

    def to_deepseek_tool(self) -> Dict[str, Any]:
        function_def: Dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
        }
        if self.strict:
            function_def["strict"] = True
        return {"type": "function", "function": function_def}


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: Dict[str, RegisteredTool] = {}

    def register(
        self,
        name: str,
        description: str,
        parameters: Dict[str, Any],
        handler: ToolHandler,
        *,
        strict: bool = False,
        roles: tuple[str, ...] = ("user", "admin"),
        read_only: bool = True,
        dangerous: bool = False,
    ) -> None:
        self._tools[name] = RegisteredTool(
            name=name,
            description=description,
            parameters=parameters,
            handler=handler,
            strict=strict,
            roles=roles,
            read_only=read_only,
            dangerous=dangerous,
        )

    def has_tools(self) -> bool:
        return bool(self._tools)

    def get(self, name: str) -> RegisteredTool:
        if name not in self._tools:
            raise KeyError(f"未注册的工具: {name}")
        return self._tools[name]

    def as_deepseek_tools(self) -> List[Dict[str, Any]]:
        return [tool.to_deepseek_tool() for tool in self._tools.values()]

    def execute(self, name: str, arguments: Dict[str, Any], *, ctx: Any = None) -> str:
        # 未知工具名也必须返回失败 JSON 而不是抛 KeyError：
        # 模型可能幻觉出未注册的工具名，一旦抛出会让整个对话流中断。
        try:
            tool = self.get(name)
        except KeyError as exc:
            result = {"ok": False, "message": f"未注册的工具: {name}", "tool_name": name}
            self._audit(
                ctx,
                name=name,
                arguments=arguments,
                result=result,
                ok=False,
                error_message=str(exc),
            )
            return json.dumps(result, ensure_ascii=False, default=str)

        role = getattr(ctx, "role", None)
        if role and role not in tool.roles:
            result = {"ok": False, "message": f"当前身份无权调用工具 {name}"}
            self._audit(
                ctx,
                name=name,
                arguments=arguments,
                result=result,
                ok=False,
                error_message=result["message"],
            )
            return json.dumps(result, ensure_ascii=False, default=str)

        try:
            result = tool.handler(ctx=ctx, **arguments)
            self._audit(ctx, name=name, arguments=arguments, result=result, ok=True)
            if isinstance(result, str):
                return result
            return json.dumps(result, ensure_ascii=False, default=str)
        except Exception as exc:
            result = {"ok": False, "message": str(exc), "tool_name": name}
            self._audit(
                ctx,
                name=name,
                arguments=arguments,
                result=result,
                ok=False,
                error_message=str(exc),
            )
            return json.dumps(result, ensure_ascii=False, default=str)

    @staticmethod
    def _audit(
        ctx: Any,
        *,
        name: str,
        arguments: Dict[str, Any],
        result: Any,
        ok: bool,
        error_message: str = "",
    ) -> None:
        logger = getattr(ctx, "audit_logger", None)
        if not logger:
            return
        try:
            logger.log(
                tool_name=name,
                arguments=arguments,
                result=result,
                ok=ok,
                error_message=error_message,
            )
        except Exception:
            pass


def create_openai_client(config: DeepSeekConfig):
    try:
        from openai import OpenAI
    except ImportError as exc:
        raise ImportError("请先安装 openai 包：pip install openai") from exc

    # 所有客户端都必须带超时：LLM 网关无响应时不能永久阻塞业务请求
    # （gunicorn worker 会被占死，普通用户全部无法访问）。
    _timeout = float(config.timeout or 60)

    if config.auth_header == "x-litellm-api-key":
        # LiteLLM 网关：nginx 层会拒绝 Authorization: Bearer（403）。
        # 必须用 x-litellm-api-key header 认证，且不能发送 Authorization。
        # 做法：api_key 传空字符串（SDK 不会发送 Authorization），
        # 真实 key 通过 default_headers 的 x-litellm-api-key 发送。
        return OpenAI(
            api_key="",
            base_url=config.base_url,
            default_headers={"x-litellm-api-key": config.api_key},
            timeout=_timeout,
        )

    # 标准 OpenAI 兼容（DeepSeek 官方等）：Authorization: Bearer <key>
    return OpenAI(
        api_key=config.api_key,
        base_url=config.base_url,
        timeout=_timeout,
    )


def cal_balance(config: Optional[DeepSeekConfig] = None) -> float:
    cfg = config or DeepSeekConfig.from_env()
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {cfg.api_key}",
    }
    response = requests.get(cfg.balance_url, headers=headers, timeout=30)
    response.raise_for_status()
    result = response.json()
    if result.get("is_available"):
        return float(result["balance_infos"][0]["total_balance"])
    return -1.0
