from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional


@dataclass(slots=True)
class AIRequestContext:
    session_id: str
    current_user: str
    is_admin: bool
    acting_as_user: bool = False
    impersonator_admin: Optional[str] = None
    db: Any = None
    job_manager: Any = None
    app_config: Optional[dict[str, Any]] = None
    app_manual_text: str = ""
    audit_logger: Any = None

    @property
    def role(self) -> str:
        return "admin" if self.is_admin else "user"

    @property
    def role_label(self) -> str:
        return "管理员" if self.is_admin else "普通用户"

    @property
    def scope_label(self) -> str:
        if self.is_admin:
            return f"admin:{self.current_user}"
        return f"user:{self.current_user}"
