from __future__ import annotations

import json
from typing import Any


class AIToolAuditLogger:
    def __init__(self, db: Any, *, session_id: str, user_key: str, role_type: str) -> None:
        self.db = db
        self.session_id = session_id
        self.user_key = user_key
        self.role_type = role_type

    def log(
        self,
        *,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        result: Any = None,
        ok: bool = True,
        error_message: str = "",
    ) -> None:
        self.db._execute(
            """
            INSERT INTO ai_tool_audit_log (
                session_id, user_key, role_type, tool_name,
                arguments_json, result_json, ok, error_message
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                self.session_id,
                self.user_key,
                self.role_type,
                tool_name,
                json.dumps(arguments or {}, ensure_ascii=False, default=str),
                json.dumps(result, ensure_ascii=False, default=str),
                1 if ok else 0,
                error_message[:255] if error_message else None,
            ),
        )
