import json
import threading
from pathlib import Path
from typing import Dict, List, Optional

Message = Dict[str, object]


class InMemorySessionStore:
    """Thread-safe in-memory multi-session store."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: Dict[str, List[Message]] = {}

    def ensure_session(self, session_id: str) -> None:
        with self._lock:
            self._sessions.setdefault(session_id, [])

    def append_message(self, session_id: str, message: Message) -> None:
        with self._lock:
            self._sessions.setdefault(session_id, []).append(message)

    def get_messages(self, session_id: str) -> List[Message]:
        with self._lock:
            return [dict(message) for message in self._sessions.get(session_id, [])]

    def set_messages(self, session_id: str, messages: List[Message]) -> None:
        with self._lock:
            self._sessions[session_id] = [dict(message) for message in messages]

    def clear_session(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)

    def list_session_ids(self) -> List[str]:
        with self._lock:
            return list(self._sessions.keys())


class FileSessionStore(InMemorySessionStore):
    """Multi-session store persisted as one JSON file per session."""

    def __init__(self, base_dir: str | Path = ".deepseek_sessions") -> None:
        super().__init__()
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def _session_path(self, session_id: str) -> Path:
        safe_id = "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id)
        return self.base_dir / f"{safe_id}.json"

    def ensure_session(self, session_id: str) -> None:
        with self._lock:
            if session_id in self._sessions:
                return
            path = self._session_path(session_id)
            if path.exists():
                self._sessions[session_id] = json.loads(
                    path.read_text(encoding="utf-8")
                )
            else:
                self._sessions[session_id] = []

    def append_message(self, session_id: str, message: Message) -> None:
        with self._lock:
            self.ensure_session(session_id)
            self._sessions[session_id].append(message)
            self._save(session_id)

    def set_messages(self, session_id: str, messages: List[Message]) -> None:
        with self._lock:
            self._sessions[session_id] = [dict(message) for message in messages]
            self._save(session_id)

    def clear_session(self, session_id: str) -> None:
        with self._lock:
            super().clear_session(session_id)
            path = self._session_path(session_id)
            if path.exists():
                path.unlink()

    def list_session_ids(self) -> List[str]:
        with self._lock:
            disk_ids = [path.stem for path in self.base_dir.glob("*.json")]
            for session_id in list(self._sessions):
                if session_id not in disk_ids:
                    disk_ids.append(session_id)
            return disk_ids

    def _save(self, session_id: str) -> None:
        path = self._session_path(session_id)
        path.write_text(
            json.dumps(self._sessions[session_id], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
