import json
from dataclasses import dataclass
from typing import Any, Dict, Generator, List, Optional

from .config import DeepSeekConfig
from .session_store import FileSessionStore, InMemorySessionStore, Message
from .tools import ToolRegistry, create_openai_client


@dataclass(slots=True)
class ChatResult:
    session_id: str
    content: str
    reasoning_content: str = ""
    tool_calls: Optional[List[Dict[str, Any]]] = None
    usage: Optional[Dict[str, Any]] = None


class DeepSeekChatService:
    def __init__(
        self,
        config: Optional[DeepSeekConfig] = None,
        *,
        client: Any = None,
        session_store: Any = None,
        tool_registry: Optional[ToolRegistry] = None,
    ) -> None:
        self.config = config or DeepSeekConfig.from_env()
        self.client = client or create_openai_client(self.config)
        self.session_store = session_store or FileSessionStore()
        self.tool_registry = tool_registry or ToolRegistry()

    def list_session_ids(self) -> List[str]:
        return self.session_store.list_session_ids()

    def get_session_messages(self, session_id: str) -> List[Message]:
        self.session_store.ensure_session(session_id)
        return self.session_store.get_messages(session_id)

    def clear_session(self, session_id: str) -> None:
        self.session_store.clear_session(session_id)

    def append_system_prompt(self, session_id: str, system_prompt: str) -> None:
        self.session_store.ensure_session(session_id)
        messages = self.session_store.get_messages(session_id)
        if messages and messages[0].get("role") == "system":
            return
        self.session_store.append_message(
            session_id,
            {"role": "system", "content": system_prompt},
        )

    def chat_stream(
        self,
        session_id: str,
        user_text: str,
        *,
        system_prompt: Optional[str] = None,
        stream_reasoning: bool = False,
        thinking_enabled: Optional[bool] = None,
        reasoning_effort: Optional[str] = None,
        max_tokens: Optional[int] = None,
    ) -> Generator[Dict[str, Any], None, None]:
        self.session_store.ensure_session(session_id)
        if system_prompt:
            self.append_system_prompt(session_id, system_prompt)

        user_message = {"role": "user", "content": user_text}
        self.session_store.append_message(session_id, user_message)
        messages = self.session_store.get_messages(session_id)

        response = self.client.chat.completions.create(
            **self._build_chat_request_kwargs(
                session_id=session_id,
                messages=messages,
                stream=True,
                stream_options={"include_usage": True},
                max_tokens=max_tokens,
                thinking_enabled=thinking_enabled,
                reasoning_effort=reasoning_effort,
            )
        )

        reasoning_content = ""
        content = ""
        tool_call_buffers: Dict[int, Dict[str, Any]] = {}
        usage: Optional[Dict[str, Any]] = None

        for chunk in response:
            choices = getattr(chunk, "choices", None) or []
            if not choices:
                maybe_usage = getattr(chunk, "usage", None)
                if maybe_usage is not None:
                    usage = self._usage_to_dict(maybe_usage)
                    yield {"type": "usage", "session_id": session_id, "usage": usage}
                continue

            choice = choices[0]
            delta = getattr(choice, "delta", None)
            if delta is None:
                continue

            reasoning_delta = getattr(delta, "reasoning_content", None)
            if reasoning_delta:
                reasoning_content += reasoning_delta
                if stream_reasoning:
                    yield {
                        "type": "reasoning",
                        "session_id": session_id,
                        "delta": reasoning_delta,
                    }

            content_delta = getattr(delta, "content", None)
            if content_delta:
                content += content_delta
                yield {
                    "type": "content",
                    "session_id": session_id,
                    "delta": content_delta,
                }

            tool_calls_delta = getattr(delta, "tool_calls", None)
            if tool_calls_delta:
                for tool_call_delta in tool_calls_delta:
                    index = getattr(tool_call_delta, "index", 0) or 0
                    tool_call = tool_call_buffers.setdefault(
                        index,
                        {
                            "id": "",
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        },
                    )
                    if getattr(tool_call_delta, "id", None):
                        tool_call["id"] = tool_call_delta.id
                    if getattr(tool_call_delta, "type", None):
                        tool_call["type"] = tool_call_delta.type
                    function_delta = getattr(tool_call_delta, "function", None)
                    if function_delta is not None:
                        if getattr(function_delta, "name", None):
                            tool_call["function"]["name"] += function_delta.name
                        if getattr(function_delta, "arguments", None):
                            tool_call["function"][
                                "arguments"
                            ] += function_delta.arguments
                    yield {
                        "type": "tool_call_delta",
                        "session_id": session_id,
                        "delta": tool_call,
                    }

            finish_reason = getattr(choice, "finish_reason", None)
            if finish_reason is not None:
                yield {
                    "type": "finish",
                    "session_id": session_id,
                    "finish_reason": finish_reason,
                }

            maybe_usage = getattr(chunk, "usage", None)
            if maybe_usage is not None:
                usage = self._usage_to_dict(maybe_usage)
                yield {"type": "usage", "session_id": session_id, "usage": usage}

        assistant_message: Message = {
            "role": "assistant",
            "content": content,
        }
        if reasoning_content:
            assistant_message["reasoning_content"] = reasoning_content
        if tool_call_buffers:
            assistant_message["tool_calls"] = [
                tool_call_buffers[index] for index in sorted(tool_call_buffers)
            ]

        self.session_store.append_message(session_id, assistant_message)
        yield {
            "type": "message_saved",
            "session_id": session_id,
            "message": assistant_message,
            "usage": usage,
        }

    def chat_with_auto_tools(
        self,
        session_id: str,
        user_text: str,
        *,
        system_prompt: Optional[str] = None,
        tool_choice: str | Dict[str, Any] = "auto",
        max_tool_rounds: int = 8,
        thinking_enabled: Optional[bool] = None,
        reasoning_effort: Optional[str] = None,
        tool_context: Any = None,
    ) -> ChatResult:
        self.session_store.ensure_session(session_id)
        if system_prompt:
            self.append_system_prompt(session_id, system_prompt)

        self.session_store.append_message(
            session_id, {"role": "user", "content": user_text}
        )

        if not self.tool_registry.has_tools():
            raise ValueError("当前没有注册任何工具，无法进行自动函数调用。")

        for _ in range(max_tool_rounds):
            messages = self.session_store.get_messages(session_id)
            response = self.client.chat.completions.create(
                **self._build_chat_request_kwargs(
                    session_id=session_id,
                    messages=messages,
                    tools=self.tool_registry.as_deepseek_tools(),
                    tool_choice=tool_choice,
                    thinking_enabled=thinking_enabled,
                    reasoning_effort=reasoning_effort,
                )
            )

            message = response.choices[0].message
            assistant_message = self._message_to_dict(message)
            self.session_store.append_message(session_id, assistant_message)

            tool_calls = assistant_message.get("tool_calls")
            if not tool_calls:
                return ChatResult(
                    session_id=session_id,
                    content=str(assistant_message.get("content", "")),
                    reasoning_content=str(
                        assistant_message.get("reasoning_content", "") or ""
                    ),
                    tool_calls=None,
                    usage=self._usage_to_dict(getattr(response, "usage", None)),
                )

            for tool_call in tool_calls:
                function_name = tool_call.get("function", {}).get("name", "")
                raw_arguments = tool_call.get("function", {}).get("arguments", "")
                try:
                    arguments = self._loads_tool_arguments(raw_arguments)
                except ValueError as exc:
                    # 参数非法 JSON：不中断，返回错误给 AI 自行修正
                    arguments = {}
                    tool_result = json.dumps(
                        {"ok": False, "message": str(exc), "tool_name": function_name},
                        ensure_ascii=False,
                        default=str,
                    )
                    self.session_store.append_message(
                        session_id,
                        {
                            "role": "tool",
                            "tool_call_id": tool_call.get("id", ""),
                            "content": tool_result,
                        },
                    )
                    continue
                tool_result = self.tool_registry.execute(
                    function_name,
                    arguments,
                    ctx=tool_context,
                )
                self.session_store.append_message(
                    session_id,
                    {
                        "role": "tool",
                        "tool_call_id": tool_call.get("id", ""),
                        "content": tool_result,
                    },
                )

        raise RuntimeError("超过最大工具调用轮数，可能出现了循环调用。")

    def chat_with_auto_tools_stream(
        self,
        session_id: str,
        user_text: str,
        *,
        system_prompt: Optional[str] = None,
        tool_choice: str | Dict[str, Any] = "auto",
        max_tool_rounds: int = 8,
        thinking_enabled: Optional[bool] = None,
        reasoning_effort: Optional[str] = None,
        tool_context: Any = None,
        stream_reasoning: bool = False,
    ) -> Generator[Dict[str, Any], None, None]:
        self.session_store.ensure_session(session_id)
        if system_prompt:
            self.append_system_prompt(session_id, system_prompt)

        self.session_store.append_message(
            session_id, {"role": "user", "content": user_text}
        )

        if not self.tool_registry.has_tools():
            raise ValueError("当前没有注册任何工具，无法进行自动函数调用。")

        for round_no in range(1, max_tool_rounds + 1):
            messages = self.session_store.get_messages(session_id)
            yield {
                "type": "status",
                "session_id": session_id,
                "message": (
                    "AI 正在准备回复..."
                    if round_no == 1
                    else "AI 正在结合工具结果继续生成回复..."
                ),
                "round": round_no,
            }

            response = self.client.chat.completions.create(
                **self._build_chat_request_kwargs(
                    session_id=session_id,
                    messages=messages,
                    tools=self.tool_registry.as_deepseek_tools(),
                    tool_choice=tool_choice,
                    stream=True,
                    stream_options={"include_usage": True},
                    thinking_enabled=thinking_enabled,
                    reasoning_effort=reasoning_effort,
                )
            )

            streamed = self._collect_streamed_assistant_message(
                response,
                session_id=session_id,
                stream_reasoning=stream_reasoning,
            )
            for event in streamed["events"]:
                yield event

            assistant_message = streamed["message"]
            usage = streamed["usage"]
            self.session_store.append_message(session_id, assistant_message)
            yield {
                "type": "message_saved",
                "session_id": session_id,
                "message": assistant_message,
                "usage": usage,
            }

            tool_calls = assistant_message.get("tool_calls")
            if not tool_calls:
                yield {
                    "type": "done",
                    "session_id": session_id,
                    "answer": str(assistant_message.get("content", "") or ""),
                    "reasoning_content": str(
                        assistant_message.get("reasoning_content", "") or ""
                    ),
                    "usage": usage,
                }
                return

            yield {
                "type": "status",
                "session_id": session_id,
                "message": "AI 正在调用工具并整理结果...",
                "round": round_no,
                "tool_count": len(tool_calls),
            }

            for tool_call in tool_calls:
                function_name = tool_call["function"].get("name", "")
                raw_arguments = tool_call["function"].get("arguments", "")
                # 参数非法 JSON 时不能中断整个流：降级为"空参数+错误提示"，
                # 让 AI 看到工具返回的错误，下一轮自行修正参数。
                try:
                    arguments = self._loads_tool_arguments(raw_arguments)
                except ValueError as exc:
                    arguments = {}
                    yield {
                        "type": "tool_start",
                        "session_id": session_id,
                        "tool_name": function_name,
                    }
                    self.session_store.append_message(
                        session_id,
                        {
                            "role": "tool",
                            "tool_call_id": tool_call.get("id", ""),
                            "content": json.dumps(
                                {"ok": False, "message": str(exc), "tool_name": function_name},
                                ensure_ascii=False,
                                default=str,
                            ),
                        },
                    )
                    yield {
                        "type": "tool_result",
                        "session_id": session_id,
                        "tool_name": function_name,
                    }
                    continue

                yield {
                    "type": "tool_start",
                    "session_id": session_id,
                    "tool_name": function_name,
                }
                tool_result = self.tool_registry.execute(
                    function_name,
                    arguments,
                    ctx=tool_context,
                )
                self.session_store.append_message(
                    session_id,
                    {
                        "role": "tool",
                        "tool_call_id": tool_call["id"],
                        "content": tool_result,
                    },
                )
                yield {
                    "type": "tool_result",
                    "session_id": session_id,
                    "tool_name": function_name,
                }

        raise RuntimeError("超过最大工具调用轮数，可能出现了循环调用。")

    def _collect_streamed_assistant_message(
        self,
        response: Any,
        *,
        session_id: str,
        stream_reasoning: bool = False,
    ) -> Dict[str, Any]:
        reasoning_content = ""
        content = ""
        tool_call_buffers: Dict[int, Dict[str, Any]] = {}
        usage: Optional[Dict[str, Any]] = None
        events: List[Dict[str, Any]] = []

        for chunk in response:
            choices = getattr(chunk, "choices", None) or []
            if not choices:
                maybe_usage = getattr(chunk, "usage", None)
                if maybe_usage is not None:
                    usage = self._usage_to_dict(maybe_usage)
                    events.append(
                        {
                            "type": "usage",
                            "session_id": session_id,
                            "usage": usage,
                        }
                    )
                continue

            choice = choices[0]
            delta = getattr(choice, "delta", None)
            if delta is None:
                continue

            reasoning_delta = getattr(delta, "reasoning_content", None)
            if reasoning_delta:
                reasoning_content += reasoning_delta
                if stream_reasoning:
                    events.append(
                        {
                            "type": "reasoning",
                            "session_id": session_id,
                            "delta": reasoning_delta,
                        }
                    )

            content_delta = getattr(delta, "content", None)
            if content_delta:
                content += content_delta
                events.append(
                    {
                        "type": "content",
                        "session_id": session_id,
                        "delta": content_delta,
                    }
                )

            tool_calls_delta = getattr(delta, "tool_calls", None)
            if tool_calls_delta:
                for tool_call_delta in tool_calls_delta:
                    index = getattr(tool_call_delta, "index", 0) or 0
                    tool_call = tool_call_buffers.setdefault(
                        index,
                        {
                            "id": "",
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        },
                    )
                    if getattr(tool_call_delta, "id", None):
                        tool_call["id"] = tool_call_delta.id
                    if getattr(tool_call_delta, "type", None):
                        tool_call["type"] = tool_call_delta.type
                    function_delta = getattr(tool_call_delta, "function", None)
                    if function_delta is not None:
                        if getattr(function_delta, "name", None):
                            tool_call["function"]["name"] += function_delta.name
                        if getattr(function_delta, "arguments", None):
                            tool_call["function"][
                                "arguments"
                            ] += function_delta.arguments

            finish_reason = getattr(choice, "finish_reason", None)
            if finish_reason is not None:
                events.append(
                    {
                        "type": "finish",
                        "session_id": session_id,
                        "finish_reason": finish_reason,
                    }
                )

            maybe_usage = getattr(chunk, "usage", None)
            if maybe_usage is not None:
                usage = self._usage_to_dict(maybe_usage)
                events.append(
                    {
                        "type": "usage",
                        "session_id": session_id,
                        "usage": usage,
                    }
                )

        assistant_message: Message = {
            "role": "assistant",
            "content": content,
        }
        if reasoning_content:
            assistant_message["reasoning_content"] = reasoning_content
        if tool_call_buffers:
            # 丢弃没有 id 且没有函数名的空 tool_call 占位（DeepSeek 流式偶尔先发空占位）。
            # 若全部为空占位，则视为"没有工具调用"，不写 tool_calls 字段，
            # 避免保存/回放时空数组或空对象被 API 拒绝。
            non_empty_calls = [
                tool_call_buffers[index]
                for index in sorted(tool_call_buffers)
                if (tool_call_buffers[index].get("id") or "")
                or (tool_call_buffers[index].get("function", {}).get("name") or "")
            ]
            if non_empty_calls:
                assistant_message["tool_calls"] = non_empty_calls

        return {
            "message": assistant_message,
            "usage": usage,
            "events": events,
        }

    def _build_user_id(self, session_id: str) -> str:
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id)
        return safe[:512] or "default_session"

    def _thinking_kwargs(
        self,
        *,
        thinking_enabled: Optional[bool] = None,
        reasoning_effort: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {}
        if thinking_enabled is not None:
            payload["thinking"] = {
                "type": "enabled" if thinking_enabled else "disabled"
            }
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        return payload

    @staticmethod
    def _sanitize_messages(messages: List[Message]) -> List[Message]:
        """发送前清洗 messages，避免 DeepSeek 拒绝非法结构。

        已知问题：assistant 消息带空数组 tool_calls=[] 会被 API 拒绝
        （Invalid 'messages[i].tool_calls': empty array）。
        这里对每条消息做防御：
        - assistant 消息：tool_calls 为空数组或非法时，删除该字段
        - 其它角色消息保持原样
        """
        cleaned: List[Message] = []
        for msg in messages:
            if not isinstance(msg, dict):
                cleaned.append(msg)
                continue
            msg = dict(msg)
            role = str(msg.get("role") or "")
            tool_calls = msg.get("tool_calls")
            if role == "assistant" and tool_calls is not None:
                if isinstance(tool_calls, list) and not tool_calls:
                    msg.pop("tool_calls", None)  # 空数组 → 删除
                elif not isinstance(tool_calls, list):
                    msg.pop("tool_calls", None)  # 非法结构 → 删除
            cleaned.append(msg)
        return cleaned

    def _build_chat_request_kwargs(
        self,
        *,
        session_id: str,
        messages: List[Message],
        thinking_enabled: Optional[bool] = None,
        reasoning_effort: Optional[str] = None,
        stream: bool = False,
        stream_options: Optional[Dict[str, Any]] = None,
        max_tokens: Optional[int] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[str | Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {
            "model": self.config.model,
            "messages": self._sanitize_messages(messages),
            "user": self._build_user_id(session_id),
        }
        if stream:
            kwargs["stream"] = True
            if stream_options is not None:
                kwargs["stream_options"] = stream_options
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        if tools:
            kwargs["tools"] = tools
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice

        extra_body = self._thinking_kwargs(
            thinking_enabled=thinking_enabled,
            reasoning_effort=reasoning_effort,
        )
        if extra_body:
            kwargs["extra_body"] = extra_body
        return kwargs

    @staticmethod
    def _loads_tool_arguments(raw_arguments: str) -> Dict[str, Any]:
        if not raw_arguments:
            return {}
        try:
            data = json.loads(raw_arguments)
        except json.JSONDecodeError as exc:
            raise ValueError(f"工具参数不是合法 JSON: {raw_arguments}") from exc
        if not isinstance(data, dict):
            raise ValueError("工具参数 JSON 必须是 object。")
        return data

    @staticmethod
    def _message_to_dict(message: Any) -> Message:
        result: Message = {
            "role": getattr(message, "role", "assistant"),
            "content": getattr(message, "content", "") or "",
        }
        reasoning_content = getattr(message, "reasoning_content", None)
        if reasoning_content:
            result["reasoning_content"] = reasoning_content

        tool_calls = getattr(message, "tool_calls", None)
        if tool_calls:
            serialized_tool_calls: List[Dict[str, Any]] = []
            for tool_call in tool_calls:
                tool_call_name = ""
                tool_call_args = ""
                try:
                    tool_call_name = getattr(tool_call.function, "name", "") or ""
                    tool_call_args = getattr(tool_call.function, "arguments", "") or ""
                except Exception:
                    pass
                # 丢弃空 tool_call（无 id 且无函数名）占位，避免回放被 API 拒绝
                if not (getattr(tool_call, "id", "") or tool_call_name):
                    continue
                serialized_tool_calls.append(
                    {
                        "id": getattr(tool_call, "id", ""),
                        "type": getattr(tool_call, "type", "function"),
                        "function": {
                            "name": tool_call_name,
                            "arguments": tool_call_args,
                        },
                    }
                )
            if serialized_tool_calls:
                result["tool_calls"] = serialized_tool_calls
        return result

    @staticmethod
    def _usage_to_dict(usage: Any) -> Optional[Dict[str, Any]]:
        if usage is None:
            return None
        if isinstance(usage, dict):
            return usage
        result: Dict[str, Any] = {}
        for key in (
            "completion_tokens",
            "prompt_tokens",
            "prompt_cache_hit_tokens",
            "prompt_cache_miss_tokens",
            "total_tokens",
            "completion_tokens_details",
        ):
            value = getattr(usage, key, None)
            if value is not None:
                if key == "completion_tokens_details" and not isinstance(value, dict):
                    details = {}
                    reasoning_tokens = getattr(value, "reasoning_tokens", None)
                    if reasoning_tokens is not None:
                        details["reasoning_tokens"] = reasoning_tokens
                    value = details
                result[key] = value
        return result or None
