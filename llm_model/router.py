from __future__ import annotations

import json
import secrets
from pathlib import Path
from typing import Any

from flask import (
    Blueprint,
    Response,
    current_app,
    g,
    jsonify,
    request,
    session,
    stream_with_context,
)

from services import Database

from .audit import AIToolAuditLogger
from .context import AIRequestContext
from .db_store import DatabaseSessionStore
from .prompts import build_system_prompt, load_manual_text
from .registry_factory import build_registry_for_context
from .service import DeepSeekChatService


def register_ai_routes(app, *, base_dir: str | Path) -> None:
    bp = Blueprint("ai_assistant", __name__)
    manual_text = load_manual_text(base_dir)

    def _identity_scope() -> str:
        user_key = session.get("user_key")
        if not user_key:
            return "anonymous"
        if session.get("is_admin"):
            return f"admin:{user_key}"
        return f"user:{user_key}"

    def _session_store() -> DatabaseSessionStore:
        return DatabaseSessionStore(
            g.db,
            owner_user_key=str(session.get("user_key") or ""),
            owner_role="admin" if session.get("is_admin") else "user",
        )

    def _ensure_ai_enabled() -> tuple[bool, Any]:
        if current_app.extensions.get("ai_enabled"):
            return True, None
        return False, jsonify(
            {
                "ok": False,
                "message": current_app.extensions.get(
                    "ai_disabled_reason", "AI 助手未配置。"
                ),
            }
        )

    def _current_session_id() -> str:
        scope = _identity_scope()
        holder = session.setdefault("ai_session_map", {})
        current_sid = holder.get(scope)
        if current_sid:
            return current_sid
        prefix = "admin" if session.get("is_admin") else "user"
        current_sid = f"{prefix}_{secrets.token_urlsafe(18)}"
        holder[scope] = current_sid
        session.modified = True
        return current_sid

    def _build_ctx(session_id: str) -> AIRequestContext:
        audit_logger = AIToolAuditLogger(
            g.db,
            session_id=session_id,
            user_key=str(session.get("user_key") or ""),
            role_type="admin" if session.get("is_admin") else "user",
        )
        return AIRequestContext(
            session_id=session_id,
            current_user=str(session.get("user_key") or ""),
            is_admin=bool(session.get("is_admin")),
            acting_as_user=bool(session.get("acting_as_user")),
            impersonator_admin=session.get("impersonator_admin"),
            db=g.db,
            job_manager=current_app.extensions.get("job_manager"),
            app_config=dict(current_app.config),
            app_manual_text=manual_text,
            audit_logger=audit_logger,
        )

    def _build_service(session_id: str) -> tuple[DeepSeekChatService, AIRequestContext]:
        ctx = _build_ctx(session_id)
        store = _session_store()
        registry = build_registry_for_context(ctx)
        service = DeepSeekChatService(
            config=current_app.extensions["ai_config"],
            client=current_app.extensions["ai_client"],
            session_store=store,
            tool_registry=registry,
        )
        return service, ctx

    @bp.post("/api/ai/session")
    def ai_session():
        if not session.get("user_key"):
            return jsonify({"ok": False, "message": "请先登录"}), 401
        enabled, resp = _ensure_ai_enabled()
        if not enabled:
            return resp, 503

        session_id = _current_session_id()
        service, ctx = _build_service(session_id)
        service.session_store.ensure_session(session_id)
        history = service.get_session_messages(session_id)
        return jsonify(
            {
                "ok": True,
                "session_id": session_id,
                "role": ctx.role,
                "current_user": ctx.current_user,
                "history": history,
            }
        )

    @bp.get("/api/ai/history")
    def ai_history():
        if not session.get("user_key"):
            return jsonify({"ok": False, "message": "请先登录"}), 401
        enabled, resp = _ensure_ai_enabled()
        if not enabled:
            return resp, 503
        session_id = _current_session_id()
        service, ctx = _build_service(session_id)
        history = service.get_session_messages(session_id)
        return jsonify(
            {
                "ok": True,
                "session_id": session_id,
                "role": ctx.role,
                "current_user": ctx.current_user,
                "history": history,
            }
        )

    @bp.post("/api/ai/chat/stream")
    def ai_chat_stream():
        if not session.get("user_key"):
            return jsonify({"ok": False, "message": "请先登录"}), 401
        enabled, resp = _ensure_ai_enabled()
        if not enabled:
            return resp, 503

        payload = request.get_json(silent=True) or {}
        message = str(payload.get("message") or "").strip()
        if not message:
            return jsonify({"ok": False, "message": "message 不能为空"}), 400

        session_id = _current_session_id()

        # 这些值可以在请求期先拷出来，后面生成器里直接用
        current_user = str(session.get("user_key") or "")
        is_admin = bool(session.get("is_admin"))
        acting_as_user = bool(session.get("acting_as_user"))
        impersonator_admin = session.get("impersonator_admin")
        role = "admin" if is_admin else "user"

        app_config = dict(current_app.config)
        ai_config = current_app.extensions["ai_config"]
        ai_client = current_app.extensions["ai_client"]
        job_manager = current_app.extensions.get("job_manager")
        manual_text_value = manual_text

        def _sse(event: str, data: dict[str, Any]) -> str:
            return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

        @stream_with_context
        def generate():
            db = Database(app_config)
            try:
                audit_logger = AIToolAuditLogger(
                    db,
                    session_id=session_id,
                    user_key=current_user,
                    role_type=role,
                )

                ctx = AIRequestContext(
                    session_id=session_id,
                    current_user=current_user,
                    is_admin=is_admin,
                    acting_as_user=acting_as_user,
                    impersonator_admin=impersonator_admin,
                    db=db,
                    job_manager=job_manager,
                    app_config=app_config,
                    app_manual_text=manual_text_value,
                    audit_logger=audit_logger,
                )

                store = DatabaseSessionStore(
                    db,
                    owner_user_key=current_user,
                    owner_role=role,
                )

                registry = build_registry_for_context(ctx)

                service = DeepSeekChatService(
                    config=ai_config,
                    client=ai_client,
                    session_store=store,
                    tool_registry=registry,
                )

                yield _sse(
                    "ready",
                    {
                        "ok": True,
                        "session_id": session_id,
                        "role": role,
                        "current_user": current_user,
                    },
                )

                for event in service.chat_with_auto_tools_stream(
                    session_id=session_id,
                    user_text=message,
                    system_prompt=build_system_prompt(ctx),
                    max_tool_rounds=8,
                    tool_context=ctx,
                ):
                    event_name = str(event.get("type") or "message")
                    yield _sse(event_name, event)

                yield _sse(
                    "history",
                    {
                        "ok": True,
                        "session_id": session_id,
                        "history": service.get_session_messages(session_id),
                    },
                )

            except Exception as exc:
                current_app.logger.exception("AI stream chat failed: %s", exc)
                yield _sse("error", {"ok": False, "message": f"AI 对话失败：{exc}"})
            finally:
                db.close()

        headers = {
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        }
        return Response(generate(), mimetype="text/event-stream", headers=headers)

    @bp.post("/api/ai/chat")
    def ai_chat():
        if not session.get("user_key"):
            return jsonify({"ok": False, "message": "请先登录"}), 401
        enabled, resp = _ensure_ai_enabled()
        if not enabled:
            return resp, 503

        payload = request.get_json(silent=True) or {}
        message = str(payload.get("message") or "").strip()
        if not message:
            return jsonify({"ok": False, "message": "message 不能为空"}), 400

        session_id = _current_session_id()
        service, ctx = _build_service(session_id)

        try:
            result = service.chat_with_auto_tools(
                session_id=session_id,
                user_text=message,
                system_prompt=build_system_prompt(ctx),
                max_tool_rounds=8,
                tool_context=ctx,
            )
            return jsonify(
                {
                    "ok": True,
                    "session_id": session_id,
                    "role": ctx.role,
                    "current_user": ctx.current_user,
                    "answer": result.content,
                    "reasoning_content": result.reasoning_content,
                    "usage": result.usage,
                    "history": service.get_session_messages(session_id),
                }
            )
        except Exception as exc:
            current_app.logger.exception("AI chat failed: %s", exc)
            return jsonify({"ok": False, "message": f"AI 对话失败：{exc}"}), 500

    @bp.post("/api/ai/clear")
    def ai_clear():
        if not session.get("user_key"):
            return jsonify({"ok": False, "message": "请先登录"}), 401
        enabled, resp = _ensure_ai_enabled()
        if not enabled:
            return resp, 503
        session_id = _current_session_id()
        service, ctx = _build_service(session_id)
        service.clear_session(session_id)
        return jsonify(
            {
                "ok": True,
                "session_id": session_id,
                "role": ctx.role,
                "current_user": ctx.current_user,
                "message": "当前会话已清空",
                "history": [],
            }
        )

    app.register_blueprint(bp)
