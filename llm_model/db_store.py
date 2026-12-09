from __future__ import annotations

import json
from typing import Any, Dict, List

Message = Dict[str, object]


class DatabaseSessionStore:
    """会话与消息落 MySQL，保证多用户与多进程下可用。"""

    def __init__(self, db: Any, *, owner_user_key: str, owner_role: str) -> None:
        self.db = db
        self.owner_user_key = owner_user_key
        self.owner_role = owner_role

    def ensure_session(self, session_id: str) -> None:
        self.db._execute(
            """
            INSERT INTO ai_chat_session (session_id, owner_user_key, owner_role)
            VALUES (%s, %s, %s)
            ON DUPLICATE KEY UPDATE updated_at = CURRENT_TIMESTAMP
            """,
            (session_id, self.owner_user_key, self.owner_role),
        )

    def append_message(self, session_id: str, message: Message) -> None:
        self.ensure_session(session_id)
        content = message.get("content")
        reasoning_content = message.get("reasoning_content")
        tool_calls = message.get("tool_calls")
        tool_call_id = message.get("tool_call_id")
        self.db._execute(
            """
            INSERT INTO ai_chat_message (
                session_id, role, content, reasoning_content, tool_calls_json, tool_call_id
            ) VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (
                session_id,
                str(message.get("role") or "assistant"),
                str(content) if content is not None else None,
                str(reasoning_content) if reasoning_content is not None else None,
                (
                    json.dumps(tool_calls, ensure_ascii=False, default=str)
                    if tool_calls is not None
                    else None
                ),
                str(tool_call_id) if tool_call_id is not None else None,
            ),
        )
        self.db._execute(
            "UPDATE ai_chat_session SET updated_at = CURRENT_TIMESTAMP WHERE session_id = %s",
            (session_id,),
        )

    def get_messages(self, session_id: str) -> List[Message]:
        rows = self.db._fetchall(
            """
            SELECT role, content, reasoning_content, tool_calls_json, tool_call_id
            FROM ai_chat_message
            WHERE session_id = %s
            ORDER BY message_id ASC
            """,
            (session_id,),
        )
        result: List[Message] = []
        for row in rows:
            msg: Message = {
                "role": row.get("role") or "assistant",
                "content": row.get("content") or "",
            }
            if row.get("reasoning_content"):
                msg["reasoning_content"] = row["reasoning_content"]
            if row.get("tool_call_id"):
                msg["tool_call_id"] = row["tool_call_id"]
            if row.get("tool_calls_json"):
                try:
                    parsed = json.loads(row["tool_calls_json"])
                    # 只保留"非空数组"且结构合法的 tool_calls：
                    # - 解析失败或非法结构 → 不设该字段（避免发空数组导致 API 400）
                    # - 空数组 [] → 也不设该字段（DeepSeek 拒绝 messages[].tool_calls 为空数组）
                    # - arguments 不是合法 JSON 字符串 / id 为空 → 丢弃该条 tool_call，
                    #   否则回放时 DeepSeek 会拒绝整段消息历史（Invalid tool_calls）。
                    if isinstance(parsed, list) and parsed:
                        valid_calls: List[Dict[str, Any]] = []
                        for call in parsed:
                            if not isinstance(call, dict):
                                continue
                            fn = call.get("function") or {}
                            if not isinstance(fn, dict):
                                continue
                            args = fn.get("arguments") or ""
                            if not isinstance(args, str):
                                continue
                            try:
                                json.loads(args)
                            except Exception:
                                continue
                            call_id = str(call.get("id") or "")
                            if not call_id:
                                continue
                            valid_calls.append(call)
                        if valid_calls:
                            msg["tool_calls"] = valid_calls
                except Exception:
                    pass
            result.append(msg)
        return result

    def clear_session(self, session_id: str) -> None:
        self.db._execute("DELETE FROM ai_chat_message WHERE session_id = %s", (session_id,))
        self.db._execute(
            "UPDATE ai_chat_session SET updated_at = CURRENT_TIMESTAMP WHERE session_id = %s",
            (session_id,),
        )

    def list_session_ids(self) -> List[str]:
        rows = self.db._fetchall(
            """
            SELECT session_id
            FROM ai_chat_session
            WHERE owner_user_key = %s AND owner_role = %s
            ORDER BY updated_at DESC, session_id DESC
            """,
            (self.owner_user_key, self.owner_role),
        )
        return [str(row["session_id"]) for row in rows if row.get("session_id")]
