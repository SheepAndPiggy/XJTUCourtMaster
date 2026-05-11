from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any, Iterable

from services import (
    build_venue_card,
    compute_booking_open_day,
    compute_nearest_prepare_datetime,
    get_slot_matrix,
    load_site_stats,
    request_slots_for_day,
)

from .context import AIRequestContext

ACTIVE_STATUSES = ("SCHEDULED", "PREPARING", "PREPARED", "BOOKING")
FAILED_STATUSES = ("FAILED", "PREPARE_FAILED")
FINAL_STATUSES = ("DONE", "FAILED", "CANCELLED")


class AIToolError(RuntimeError):
    pass


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(str(value).strip())
    except Exception as exc:
        raise AIToolError(f"日期 {value!r} 不是合法的 YYYY-MM-DD 格式") from exc


def _normalize_limit(
    value: int | None, *, default: int = 10, max_value: int = 50
) -> int:
    if value is None:
        return default
    try:
        num = int(value)
    except Exception as exc:
        raise AIToolError("limit 必须是整数") from exc
    if num <= 0:
        return default
    return min(num, max_value)


def _resolve_user_key(ctx: AIRequestContext, user_key: str | None = None) -> str:
    requested = (user_key or "").strip()
    if not requested:
        return ctx.current_user
    if not ctx.is_admin and requested != ctx.current_user:
        raise AIToolError("普通用户不能访问其他用户的数据")
    return requested


def _ensure_user_exists(ctx: AIRequestContext, user_key: str) -> None:
    row = ctx.db.load_user_cred(user_key)
    if not row:
        raise AIToolError(f"用户 {user_key} 没有保存登录凭证，无法为其创建或执行任务")


def _serialize_rows(
    rows: Iterable[dict[str, Any]], *, limit: int
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for idx, row in enumerate(rows):
        if idx >= limit:
            break
        result.append(dict(row))
    return result


def _create_booking_job_for_user(
    ctx: AIRequestContext,
    *,
    user_key: str,
    venue_id: int,
    target_day: str,
    time_no: str,
    field_id: str | None = None,
    display_name: str | None = None,
    code_name: str | None = None,
    num: int | None = None,
    field_priority: str = "",
    force_relogin: bool = False,
    note: str = "",
) -> dict[str, Any]:
    venue = ctx.db.get_venue(int(venue_id))
    if not venue:
        raise AIToolError(f"场馆 {venue_id} 不存在")

    advanceday = venue.get("advanceday")
    if advanceday is None:
        raise AIToolError("该场馆 advanceday 为空，无法自动计算开放日")

    user_key = _resolve_user_key(ctx, user_key)
    _ensure_user_exists(ctx, user_key)

    target_day = _parse_date(target_day).isoformat()
    time_no = str(time_no or "").strip()
    if not time_no:
        raise AIToolError("time_no 不能为空")

    num_value = None if num in (None, "") else int(num)
    field_id = (field_id or "").strip() or None
    display_name = (display_name or "").strip() or None
    code_name = (code_name or "").strip() or None
    field_priority = (field_priority or "").strip()
    note = (note or "").strip()

    open_day = compute_booking_open_day(target_day, int(advanceday))
    prepare_at = compute_nearest_prepare_datetime(
        (ctx.app_config or {}).get("TZ_NAME", "Asia/Shanghai")
    )
    booking_at = f"{open_day} 08:39:50"

    payload = {
        "user_key": user_key,
        "court_id": int(venue_id),
        "target_day": target_day,
        "time_no": time_no,
        "advance_day": int(advanceday),
        "field_id": field_id,
        "display_name": display_name,
        "code_name": code_name,
        "num": num_value,
        "field_priority": field_priority,
        "force_relogin": bool(force_relogin),
        "note": note,
    }

    booking_job_id = ctx.db.create_booking_job(
        user_key=user_key,
        venue_id=int(venue_id),
        target_day=target_day,
        open_day=open_day,
        time_no=time_no,
        field_id=field_id,
        display_name=display_name,
        payload=payload,
        prepare_run_at=prepare_at,
        booking_run_at=booking_at,
        note=note,
    )
    ctx.job_manager.schedule_booking_pair(booking_job_id)

    return {
        "ok": True,
        "job_id": booking_job_id,
        "user_key": user_key,
        "venue_id": int(venue_id),
        "venue_name": venue.get("name"),
        "target_day": target_day,
        "time_no": time_no,
        "open_day": open_day,
        "prepare_run_at": prepare_at,
        "booking_run_at": booking_at,
        "field_id": field_id,
        "display_name": display_name,
        "field_priority": field_priority,
        "strategy_profile": ctx.job_manager.bridge.analyze_booking_strategy(
            venue_id=int(venue_id),
            target_day=target_day,
            time_no=time_no,
        ),
        "message": "预约任务已创建并加入调度。该任务可以提前布置，系统会在 open_day 自动执行，不需要等开放日当天再创建。",
    }


def tool_read_app_manual(
    *, ctx: AIRequestContext, section_keyword: str = ""
) -> dict[str, Any]:
    manual = ctx.app_manual_text or ""
    keyword = (section_keyword or "").strip()
    if not keyword:
        return {"ok": True, "manual": manual}
    lines = [line for line in manual.splitlines() if keyword.lower() in line.lower()]
    return {"ok": True, "keyword": keyword, "matched_lines": lines[:50]}


def tool_get_user_summary(
    *, ctx: AIRequestContext, user_key: str = ""
) -> dict[str, Any]:
    user_key = _resolve_user_key(ctx, user_key)
    favorite_count = int(
        (
            ctx.db._fetchone(
                "SELECT COUNT(*) AS c FROM favorite_venue WHERE user_key = %s",
                (user_key,),
            )
            or {}
        ).get("c")
        or 0
    )
    task_count = int(
        (
            ctx.db._fetchone(
                "SELECT COUNT(*) AS c FROM booking_job WHERE user_key = %s", (user_key,)
            )
            or {}
        ).get("c")
        or 0
    )
    active_task_count = int(
        (
            ctx.db._fetchone(
                """
            SELECT COUNT(*) AS c FROM booking_job
            WHERE user_key = %s AND status IN ('SCHEDULED','PREPARING','PREPARED','BOOKING')
            """,
                (user_key,),
            )
            or {}
        ).get("c")
        or 0
    )
    booked_count = int(
        (
            ctx.db._fetchone(
                "SELECT COUNT(*) AS c FROM user_booked_slot WHERE user_key = %s",
                (user_key,),
            )
            or {}
        ).get("c")
        or 0
    )
    last_job = ctx.db._fetchone(
        """
        SELECT job_id, status, last_message, updated_at, target_day, time_no
        FROM booking_job WHERE user_key = %s
        ORDER BY updated_at DESC, job_id DESC LIMIT 1
        """,
        (user_key,),
    )
    last_booked = ctx.db._fetchone(
        """
        SELECT venue_name, target_day, time_no, created_at
        FROM user_booked_slot WHERE user_key = %s
        ORDER BY created_at DESC, booked_id DESC LIMIT 1
        """,
        (user_key,),
    )
    return {
        "ok": True,
        "user_key": user_key,
        "favorite_count": favorite_count,
        "task_count": task_count,
        "active_task_count": active_task_count,
        "booked_count": booked_count,
        "last_job": last_job,
        "last_booked_slot": last_booked,
    }


def tool_search_venues(
    *, ctx: AIRequestContext, keyword: str = "", limit: int = 10
) -> dict[str, Any]:
    rows = ctx.db.list_venues((keyword or "").strip())
    rows = [build_venue_card(row) for row in rows[: _normalize_limit(limit)]]
    return {"ok": True, "count": len(rows), "venues": rows}


def tool_get_venue_detail(*, ctx: AIRequestContext, venue_id: int) -> dict[str, Any]:
    row = ctx.db.get_venue(int(venue_id))
    if not row:
        raise AIToolError(f"场馆 {venue_id} 不存在")
    return {"ok": True, "venue": build_venue_card(row)}


def tool_get_slot_matrix(
    *, ctx: AIRequestContext, venue_id: int, day: str
) -> dict[str, Any]:
    day = _parse_date(day).isoformat()
    venue = ctx.db.get_venue(int(venue_id))
    if not venue:
        raise AIToolError(f"场馆 {venue_id} 不存在")
    matrix = get_slot_matrix(ctx.db, int(venue_id), day)
    return {
        "ok": True,
        "venue": {"venue_id": int(venue_id), "name": venue.get("name")},
        "day": day,
        "time_labels": matrix.get("time_labels", []),
        "field_labels": matrix.get("field_labels", []),
        "rows": _serialize_rows(matrix.get("rows", []), limit=200),
        "cell_map": {
            f"{time_no}__{field_name}": cell
            for (time_no, field_name), cell in matrix.get("cell_map", {}).items()
        },
    }


def tool_refresh_slots_for_day(
    *,
    ctx: AIRequestContext,
    venue_id: int,
    day: str,
    user_key: str = "",
    force_relogin: bool = False,
    force_refresh: bool = True,
) -> dict[str, Any]:
    user_key = _resolve_user_key(ctx, user_key)
    _ensure_user_exists(ctx, user_key)
    day = _parse_date(day).isoformat()
    result = request_slots_for_day(
        db=ctx.db,
        bridge=ctx.job_manager.bridge,
        user_key=user_key,
        venue_id=int(venue_id),
        target_day=day,
        force_relogin=bool(force_relogin),
        force_refresh=bool(force_refresh),
    )
    return {"ok": True, "requested_by": user_key, "result": result}


def tool_list_favorite_venues(
    *, ctx: AIRequestContext, user_key: str = "", limit: int = 20
) -> dict[str, Any]:
    user_key = _resolve_user_key(ctx, user_key)
    rows = [build_venue_card(row) for row in ctx.db.list_favorite_venues(user_key)]
    rows = rows[: _normalize_limit(limit, default=20)]
    return {"ok": True, "user_key": user_key, "count": len(rows), "venues": rows}


def tool_toggle_favorite_venue(
    *, ctx: AIRequestContext, venue_id: int
) -> dict[str, Any]:
    if ctx.is_admin:
        raise AIToolError("管理员模式下不提供收藏功能")
    state = ctx.db.toggle_favorite(ctx.current_user, int(venue_id))
    return {
        "ok": True,
        "venue_id": int(venue_id),
        "is_favorite": bool(state),
        "message": "已加入收藏" if state else "已取消收藏",
    }


def tool_list_booking_jobs(
    *,
    ctx: AIRequestContext,
    user_key: str = "",
    status: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    user_key = _resolve_user_key(ctx, user_key)
    rows = ctx.db.list_booking_jobs(user_key)
    status = (status or "").strip().upper()
    if status:
        rows = [row for row in rows if str(row.get("status") or "").upper() == status]
    rows = rows[: _normalize_limit(limit, default=20)]
    return {"ok": True, "user_key": user_key, "count": len(rows), "jobs": rows}


def tool_get_booking_job_detail(
    *, ctx: AIRequestContext, job_id: int
) -> dict[str, Any]:
    row = ctx.db.get_booking_job(int(job_id))
    if not row:
        raise AIToolError(f"任务 {job_id} 不存在")
    if not ctx.is_admin and row.get("user_key") != ctx.current_user:
        raise AIToolError("无权查看该任务")
    payload = row.get("payload") or {}
    strategy_profile = {}
    if payload:
        try:
            strategy_profile = ctx.job_manager.bridge.analyze_booking_strategy(
                venue_id=int(payload.get("court_id") or row.get("venue_id") or 0),
                target_day=str(payload.get("target_day") or row.get("target_day") or ""),
                time_no=str(payload.get("time_no") or row.get("time_no") or ""),
            )
        except Exception:
            strategy_profile = {}
    runtime_snapshot = ctx.job_manager.bridge.get_runtime_snapshot(job_id=int(job_id))
    return {
        "ok": True,
        "job": row,
        "strategy_profile": strategy_profile,
        "runtime_snapshot": runtime_snapshot,
    }


def tool_get_booking_job_logs(
    *, ctx: AIRequestContext, job_id: int, limit: int = 30
) -> dict[str, Any]:
    row = ctx.db.get_booking_job(int(job_id))
    if not row:
        raise AIToolError(f"任务 {job_id} 不存在")
    if not ctx.is_admin and row.get("user_key") != ctx.current_user:
        raise AIToolError("无权查看该任务日志")
    logs = ctx.db.list_job_logs(int(job_id))[: _normalize_limit(limit, default=30)]
    return {"ok": True, "job_id": int(job_id), "logs": logs, "job": row}


def tool_analyze_booking_strategy(
    *,
    ctx: AIRequestContext,
    venue_id: int,
    target_day: str,
    time_no: str,
) -> dict[str, Any]:
    profile = ctx.job_manager.bridge.analyze_booking_strategy(
        venue_id=int(venue_id),
        target_day=_parse_date(target_day).isoformat(),
        time_no=str(time_no or "").strip(),
    )
    suggestions: list[str] = []
    if profile.get("tier") == "HOT":
        suggestions.append("建议提前确认候选场地优先级，避免热门时段被单一场地卡住。")
        suggestions.append("系统会自动启用更大的验证码预取池和热点执行器。")
    elif profile.get("tier") == "WARM":
        suggestions.append("建议至少给出 1 到 2 个候选场地，提升中等竞争时段成功率。")
    else:
        suggestions.append("该时段竞争度较常规，系统会采用标准重试与验证码策略。")
    return {
        "ok": True,
        "venue_id": int(venue_id),
        "target_day": _parse_date(target_day).isoformat(),
        "time_no": str(time_no or "").strip(),
        "strategy_profile": profile,
        "suggestions": suggestions,
    }


def tool_get_booking_runtime_snapshot(
    *, ctx: AIRequestContext, job_id: int = 0, user_key: str = ""
) -> dict[str, Any]:
    resolved_user = _resolve_user_key(ctx, user_key) if user_key else ctx.current_user
    snapshot = ctx.job_manager.bridge.get_runtime_snapshot(
        job_id=int(job_id) if job_id else None,
        user_key=resolved_user if not job_id else "",
    )
    if job_id:
        row = ctx.db.get_booking_job(int(job_id))
        if not row:
            raise AIToolError(f"任务 {job_id} 不存在")
        if not ctx.is_admin and row.get("user_key") != ctx.current_user:
            raise AIToolError("无权查看该任务的运行快照")
    if not snapshot:
        return {
            "ok": True,
            "job_id": int(job_id) if job_id else None,
            "user_key": resolved_user,
            "message": "当前没有可用的运行中快照；任务可能尚未开始或已结束。",
            "snapshot": {},
        }
    return {
        "ok": True,
        "job_id": int(job_id) if job_id else snapshot.get("job_id"),
        "user_key": snapshot.get("user_key") or resolved_user,
        "snapshot": snapshot,
    }


def tool_list_booked_slots(
    *,
    ctx: AIRequestContext,
    user_key: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    user_key = _resolve_user_key(ctx, user_key)
    rows = ctx.db.list_user_booked_slots(user_key)
    rows = rows[: _normalize_limit(limit, default=20)]
    return {"ok": True, "user_key": user_key, "count": len(rows), "booked_slots": rows}


def tool_create_booking_task(
    *,
    ctx: AIRequestContext,
    venue_id: int,
    target_day: str,
    time_no: str,
    user_key: str = "",
    field_id: str = "",
    display_name: str = "",
    code_name: str = "",
    num: int | None = None,
    field_priority: str = "",
    force_relogin: bool = False,
    note: str = "",
) -> dict[str, Any]:
    return _create_booking_job_for_user(
        ctx,
        user_key=_resolve_user_key(ctx, user_key),
        venue_id=int(venue_id),
        target_day=target_day,
        time_no=time_no,
        field_id=field_id,
        display_name=display_name,
        code_name=code_name,
        num=num,
        field_priority=field_priority,
        force_relogin=bool(force_relogin),
        note=note,
    )


def tool_cancel_booking_task(*, ctx: AIRequestContext, job_id: int) -> dict[str, Any]:
    row = ctx.db.get_booking_job(int(job_id))
    if not row:
        raise AIToolError(f"任务 {job_id} 不存在")
    if not ctx.is_admin and row.get("user_key") != ctx.current_user:
        raise AIToolError("无权取消该任务")
    ctx.job_manager.cancel_booking_pair(int(job_id))
    ctx.db.update_booking_job_status(int(job_id), "CANCELLED", "AI 助手取消任务")
    return {"ok": True, "job_id": int(job_id), "message": "任务已取消"}


def tool_run_booking_task_now(*, ctx: AIRequestContext, job_id: int) -> dict[str, Any]:
    row = ctx.db.get_booking_job(int(job_id))
    if not row:
        raise AIToolError(f"任务 {job_id} 不存在")
    if not ctx.is_admin and row.get("user_key") != ctx.current_user:
        raise AIToolError("无权立即执行该任务")
    ctx.job_manager.trigger_booking_now(int(job_id))
    return {"ok": True, "job_id": int(job_id), "message": "任务已设置为立即执行"}


def tool_delete_booking_task(*, ctx: AIRequestContext, job_id: int) -> dict[str, Any]:
    row = ctx.db.get_booking_job(int(job_id))
    if not row:
        raise AIToolError(f"任务 {job_id} 不存在")
    if not ctx.is_admin and row.get("user_key") != ctx.current_user:
        raise AIToolError("无权删除该任务")
    if str(row.get("status") or "") not in FINAL_STATUSES:
        ctx.job_manager.cancel_booking_pair(int(job_id))
    ctx.db.delete_booking_job(int(job_id), delete_logs=True)
    return {"ok": True, "job_id": int(job_id), "message": "任务已删除"}


def tool_get_site_stats(*, ctx: AIRequestContext) -> dict[str, Any]:
    if not ctx.is_admin:
        raise AIToolError("只有管理员可以查看全站统计")
    return {"ok": True, "stats": load_site_stats(ctx.db)}


def tool_list_users_summary(
    *, ctx: AIRequestContext, limit: int = 50
) -> dict[str, Any]:
    if not ctx.is_admin:
        raise AIToolError("只有管理员可以查看用户概览")
    rows = ctx.db.list_users_for_admin()[
        : _normalize_limit(limit, default=50, max_value=200)
    ]
    return {"ok": True, "count": len(rows), "users": rows}


def tool_list_allowed_users(*, ctx: AIRequestContext) -> dict[str, Any]:
    if not ctx.is_admin:
        raise AIToolError("只有管理员可以查看允许名单")
    return {"ok": True, "rows": ctx.db.list_allowed_users()}


def tool_upsert_allowed_user(
    *, ctx: AIRequestContext, username: str, note: str = ""
) -> dict[str, Any]:
    if not ctx.is_admin:
        raise AIToolError("只有管理员可以维护允许名单")
    username = (username or "").strip()
    if not username:
        raise AIToolError("username 不能为空")
    ctx.db.upsert_allowed_user(username, (note or "").strip())
    return {"ok": True, "username": username, "message": "已加入或更新允许名单"}


def tool_toggle_allowed_user(*, ctx: AIRequestContext, username: str) -> dict[str, Any]:
    if not ctx.is_admin:
        raise AIToolError("只有管理员可以维护允许名单")
    username = (username or "").strip()
    if not username:
        raise AIToolError("username 不能为空")
    ctx.db.toggle_allowed_user(username)
    enabled = ctx.db.is_allowed_user(username)
    return {
        "ok": True,
        "username": username,
        "enabled": enabled,
        "message": "允许名单状态已切换",
    }


def tool_admin_find_failed_jobs(
    *,
    ctx: AIRequestContext,
    days: int = 7,
    user_key: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    if not ctx.is_admin:
        raise AIToolError("只有管理员可以查看失败任务")
    try:
        days = max(1, min(int(days), 90))
    except Exception as exc:
        raise AIToolError("days 必须是整数") from exc
    sql = """
        SELECT job_id, user_key, venue_id, target_day, time_no, status, last_message, updated_at
        FROM booking_job
        WHERE status IN ('FAILED', 'PREPARE_FAILED')
          AND updated_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
    """
    params: list[Any] = [days]
    user_key = (user_key or "").strip()
    if user_key:
        sql += " AND user_key = %s"
        params.append(user_key)
    sql += " ORDER BY updated_at DESC, job_id DESC LIMIT %s"
    params.append(_normalize_limit(limit, default=20, max_value=100))
    rows = ctx.db._fetchall(sql, tuple(params))
    return {"ok": True, "days": days, "count": len(rows), "rows": rows}


def tool_admin_analyze_failure_patterns(
    *, ctx: AIRequestContext, days: int = 7
) -> dict[str, Any]:
    if not ctx.is_admin:
        raise AIToolError("只有管理员可以分析失败任务")
    try:
        days = max(1, min(int(days), 90))
    except Exception as exc:
        raise AIToolError("days 必须是整数") from exc

    status_rows = ctx.db._fetchall(
        """
        SELECT status, COUNT(*) AS cnt
        FROM booking_job
        WHERE status IN ('FAILED', 'PREPARE_FAILED')
          AND updated_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
        GROUP BY status
        ORDER BY cnt DESC
        """,
        (days,),
    )
    message_rows = ctx.db._fetchall(
        """
        SELECT COALESCE(NULLIF(last_message, ''), '（空）') AS failure_message, COUNT(*) AS cnt
        FROM booking_job
        WHERE status IN ('FAILED', 'PREPARE_FAILED')
          AND updated_at >= DATE_SUB(NOW(), INTERVAL %s DAY)
        GROUP BY failure_message
        ORDER BY cnt DESC
        LIMIT 12
        """,
        (days,),
    )
    return {
        "ok": True,
        "days": days,
        "status_breakdown": status_rows,
        "top_failure_messages": message_rows,
    }


def tool_admin_batch_create_booking_tasks(
    *,
    ctx: AIRequestContext,
    usernames: list[str],
    venue_id: int,
    start_day: str,
    days: int,
    time_no: str,
    field_id: str = "",
    display_name: str = "",
    code_name: str = "",
    num: int | None = None,
    field_priority: str = "",
    force_relogin: bool = False,
    note_prefix: str = "AI批量任务",
) -> dict[str, Any]:
    if not ctx.is_admin:
        raise AIToolError("只有管理员可以批量为多个用户创建任务")
    if not isinstance(usernames, list) or not usernames:
        raise AIToolError("usernames 必须是非空数组")
    try:
        days = int(days)
    except Exception as exc:
        raise AIToolError("days 必须是整数") from exc
    if days <= 0 or days > 30:
        raise AIToolError("days 只能在 1 到 30 之间")

    start = _parse_date(start_day)
    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    clean_usernames = []
    seen = set()
    for raw_name in usernames:
        name = str(raw_name or "").strip()
        if name and name not in seen:
            clean_usernames.append(name)
            seen.add(name)

    if not clean_usernames:
        raise AIToolError("没有有效的用户名")

    for username in clean_usernames:
        cred = ctx.db.load_user_cred(username)
        if not cred:
            skipped.append({"user_key": username, "reason": "未找到保存的登录凭证"})
            continue
        for offset in range(days):
            day = (start + timedelta(days=offset)).isoformat()
            note = f"{note_prefix}｜{username}｜第{offset + 1}天"
            try:
                created.append(
                    _create_booking_job_for_user(
                        ctx,
                        user_key=username,
                        venue_id=int(venue_id),
                        target_day=day,
                        time_no=time_no,
                        field_id=field_id,
                        display_name=display_name,
                        code_name=code_name,
                        num=num,
                        field_priority=field_priority,
                        force_relogin=bool(force_relogin),
                        note=note,
                    )
                )
            except Exception as exc:
                skipped.append({"user_key": username, "day": day, "reason": str(exc)})

    return {
        "ok": True,
        "requested_users": clean_usernames,
        "created_count": len(created),
        "skipped_count": len(skipped),
        "created": created,
        "skipped": skipped,
    }
