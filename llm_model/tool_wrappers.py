from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any, Iterable

from services import (
    build_venue_card,
    compute_booking_open_day,
    compute_booking_run_datetime,
    compute_nearest_prepare_datetime,
    get_slot_matrix,
    load_site_stats,
    request_slots_for_day,
)

from .context import AIRequestContext

ACTIVE_STATUSES = ("SCHEDULED", "PREPARING", "PREPARED", "BOOKING")
FAILED_STATUSES = ("FAILED", "PREPARE_FAILED")
FINAL_STATUSES = ("SUCCESS", "FINISHED", "DONE", "FAILED", "CANCELLED")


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
    parallel_submitters: int = 1,
    note: str = "",
    created_by_admin: str = "",
) -> dict[str, Any]:
    venue = ctx.db.get_venue(int(venue_id))
    if not venue:
        raise AIToolError(f"场馆 {venue_id} 不存在")

    advanceday = venue.get("advanceday")
    if advanceday is None:
        raise AIToolError("该场馆 advanceday 为空，无法自动计算开放日")
    try:
        advanceday_int = int(advanceday)
    except (TypeError, ValueError) as exc:
        raise AIToolError(
            f"场馆 {venue_id} 的 advanceday 不是合法整数（{advanceday!r}），无法计算开放日"
        ) from exc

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
    try:
        parallel_submitters = int(parallel_submitters or 1)
    except (TypeError, ValueError) as exc:
        raise AIToolError("parallel_submitters 必须是整数") from exc
    if parallel_submitters not in (1, 3):
        raise AIToolError("parallel_submitters 只支持 1（默认）或 3（极强竞争模式）")
    note = (note or "").strip()

    open_day = compute_booking_open_day(target_day, advanceday_int)
    prepare_at = compute_nearest_prepare_datetime(
        (ctx.app_config or {}).get("TZ_NAME", "Asia/Shanghai")
    )
    booking_at = compute_booking_run_datetime(
        open_day,
        boot_lead_seconds=float(
            (ctx.app_config or {}).get("BOOKING_BOOT_LEAD_SECONDS", 45.0)
        ),
    )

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
        "parallel_submitters": parallel_submitters,
        "note": note,
    }
    created_by_admin = str(created_by_admin or "").strip()
    if created_by_admin:
        payload["created_by_admin"] = created_by_admin
        payload["admin_created"] = True

    duplicate_lock_name = ctx.db.booking_create_lock_name(
        user_key=user_key,
        venue_id=int(venue_id),
        target_day=target_day,
        time_no=time_no,
        selector=payload,
    )
    lock_acquired = ctx.db.acquire_named_lock(duplicate_lock_name, timeout_seconds=2)
    if not lock_acquired:
        raise AIToolError("相同预约任务正在创建中，请稍后刷新任务列表确认结果。")

    try:
        duplicate = ctx.db.find_active_duplicate_booking_job(
            user_key=user_key,
            venue_id=int(venue_id),
            target_day=target_day,
            time_no=time_no,
            selector=payload,
        )
        if duplicate:
            return {
                "ok": True,
                "duplicate": True,
                "job_id": int(duplicate["id"]),
                "message": f"已存在相同的活跃预约任务 #{duplicate['id']}，本次没有重复创建。",
            }

        try:
            slot_prepare_result = request_slots_for_day(
                db=ctx.db,
                bridge=ctx.job_manager.bridge,
                user_key=user_key,
                venue_id=int(venue_id),
                target_day=target_day,
                force_relogin=bool(force_relogin),
                force_refresh=False,
                strict_network=False,
                retry_window_seconds=12,
                min_interval=2.0,
                max_interval=2.0,
            )
        except Exception as exc:
            slot_prepare_result = {
                "ok": False,
                "count": 0,
                "message": f"创建任务时准备场次失败：{exc}",
            }

        try:
            candidate_summary = ctx.job_manager.bridge.summarize_cached_booking_candidates(
                payload
            )
        except Exception as exc:
            candidate_summary = {
                "ok": False,
                "count": 0,
                "message": f"校验数据库候选场次失败：{exc}",
            }

        if not candidate_summary.get("ok"):
            # 明确区分两条失败路径，避免 AI 被误导：
            # 1) 网络准备场次失败（slot_prepare_result 非致命，但候选校验仍可能通过）
            # 2) 数据库候选场次确实缺失（候选校验失败，创建被阻断）
            candidate_msg = str(candidate_summary.get("message") or "")
            prepare_msg = str(slot_prepare_result.get("message") or "")
            if slot_prepare_result.get("ok") is False:
                hint = (
                    f"网络准备场次失败（{prepare_msg}），且数据库候选场次校验失败（{candidate_msg}）。"
                    "请先到场馆场次矩阵点击“获取当前日期”刷新并确认该时段有缓存场次后，再创建任务。"
                )
            else:
                hint = (
                    "数据库候选场次校验失败（"
                    + candidate_msg
                    + "）。该目标日期/场馆/时段在缓存中无可订场次，"
                    "抢场阶段不会联网拉取，请先刷新场次缓存或调整参数。"
                )
            raise AIToolError(hint)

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
        ctx.db.add_job_log(
            booking_job_id,
            "create",
            "INFO",
            "创建任务时已完成场次准备校验，抢场阶段仅使用数据库缓存",
            {
                "slot_prepare_result": slot_prepare_result,
                "candidate_summary": candidate_summary,
                "network_slot_refresh_during_booking": False,
                "parallel_submitters": parallel_submitters,
            },
        )
        ctx.job_manager.schedule_booking_pair(booking_job_id)
    finally:
        ctx.db.release_named_lock(duplicate_lock_name)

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
        "parallel_submitters": parallel_submitters,
        "slot_prepare_result": slot_prepare_result,
        "candidate_summary": candidate_summary,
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
    if last_job:
        # 与 list_booking_jobs 口径统一：暴露原始状态 status_raw，
        # 避免 SUCCESS/FINISHED 被展示成 DONE 后 AI 无法区分。
        last_job = dict(last_job)
        last_job["status_raw"] = str(last_job.get("status") or "").upper()
        last_job["status"] = str(last_job.get("status") or "").upper()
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
    parsed_day = _parse_date(day)
    # 校验场馆存在性，避免任意 venue_id 触发对学校的意外真实网络请求
    venue = ctx.db.get_venue(int(venue_id))
    if not venue:
        raise AIToolError(f"场馆 {venue_id} 不存在")
    # 校验日期范围：预约系统只受理合理范围内的日期
    if not (1900 <= parsed_day.year <= 2100):
        raise AIToolError(f"日期 {day!r} 超出合理范围")
    result = request_slots_for_day(
        db=ctx.db,
        bridge=ctx.job_manager.bridge,
        user_key=user_key,
        venue_id=int(venue_id),
        target_day=parsed_day.isoformat(),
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
        # 用原始状态(status_raw)过滤：_normalize_booking_job_row 会把
        # SUCCESS/FINISHED 统一展示成 DONE，若按展示态过滤会导致
        # AI 用 SUCCESS 查询永远匹配不到任何任务（诊断失真）。
        # 这里做别名归一化：DONE 匹配 SUCCESS/FINISHED/DONE 三种。
        if status == "DONE":
            alias = {"SUCCESS", "FINISHED", "DONE"}
        else:
            alias = {status}
        rows = [
            row
            for row in rows
            if str(row.get("status_raw") or row.get("status") or "").upper() in alias
        ]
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
    # 只返回对 AI 有用的精简字段：剔除完整 payload 内部明细（候选场次快照等），
    # 避免上下文膨胀；同时暴露 status_raw（原始状态）避免展示态 DONE 造成口径混乱。
    job_summary: dict[str, Any] = {
        "job_id": row.get("job_id"),
        "user_key": row.get("user_key"),
        "venue_id": row.get("venue_id"),
        "venue_name": row.get("venue_name") or "",
        "target_day": row.get("target_day"),
        "time_no": row.get("time_no"),
        "status": row.get("status"),
        "status_raw": row.get("status_raw") or row.get("status"),
        "prepare_status": row.get("prepare_status"),
        "booking_status": row.get("booking_status"),
        "last_message": row.get("last_message") or "",
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "last_prepare_at": row.get("last_prepare_at"),
        "last_booking_at": row.get("last_booking_at"),
    }
    return {
        "ok": True,
        "job": job_summary,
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


_SENSITIVE_KEYS = {
    "token",
    "id_token",
    "access_token",
    "refresh_token",
    "cookie",
    "authorization",
    "password",
    "secret",
    "api_key",
    "x-auth-token",
    "session_id",
}


def _redact_detail(detail: Any, *, max_len: int = 600) -> str:
    """把日志 detail 转成给模型看的文本：脱敏敏感 key、控制长度。

    日志 detail_json 常含请求头/cookie/token 等内部凭据，直接整段喂给
    模型既膨胀上下文又可能暴露敏感信息。这里对敏感 key 打码、超长截断。
    """
    text: str = ""
    if isinstance(detail, dict):
        redacted: dict[str, Any] = {}
        for key, value in detail.items():
            if str(key).lower() in _SENSITIVE_KEYS:
                redacted[str(key)] = "<redacted>"
            else:
                redacted[str(key)] = value
        text = json.dumps(redacted, ensure_ascii=False, default=str)
    else:
        text = str(detail)
    if len(text) > max_len:
        text = text[:max_len] + "…(截断)"
    return text


def _collect_log_text(logs: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for item in logs:
        parts.append(str(item.get("stage") or ""))
        parts.append(str(item.get("level") or ""))
        parts.append(str(item.get("message") or ""))
        detail = item.get("detail")
        if detail is None:
            detail = item.get("detail_json")
        if detail:
            parts.append(_redact_detail(detail))
    return "\n".join(parts)


def _diagnose_log_patterns(log_text: str, *, status: str, last_message: str) -> list[dict[str, str]]:
    text = f"{log_text}\n{status}\n{last_message}"
    findings: list[dict[str, str]] = []

    def add(level: str, title: str, detail: str) -> None:
        findings.append({"level": level, "title": title, "detail": detail})

    if "USERNOTLOGINYET" in text or "未登录" in text:
        add(
            "high",
            "预约应用登录态失效",
            "日志出现未登录/USERNOTLOGINYET，通常说明提交时预约子系统登录态没有建立好。优先检查抢场前置准备和 OAuth 预约应用跳转是否完成。",
        )
    if (
        "验证码池预取失败" in text
        or "验证码校验失败" in text
        or "验证码获取失败" in text
        or "验证码识别失败" in text
        or "captcha_prefetch_error" in text
    ):
        add(
            "medium",
            "验证码链路异常",
            "日志出现验证码错误或预取异常。需要看验证码池是否过早预取、是否过期、以及滑块识别服务是否稳定。",
        )
    if "已被预" in text or "已预约" in text:
        add(
            "medium",
            "目标场次竞争失败",
            "日志出现已被预订/已预约，通常说明请求到达时目标库存已被占用。可以增加候选场地、提前确认缓存场次、优化提交前置准备。",
        )
    if "数据有误" in text:
        add(
            "medium",
            "接口认为提交数据无效",
            "日志出现数据有误。常见原因是场次缓存已变化、提交时间偏早/偏晚、stock_id/field_id 对应关系变化。",
        )
    if "解析json数据失败" in text or "Read timed out" in text or "ConnectTimeout" in text:
        add(
            "medium",
            "学校接口网络抖动",
            "日志出现解析失败或超时，说明学校接口在关键窗口不稳定。当前提交请求已禁用内部自动重试，外层抢场循环会继续尝试。",
        )
    if ("数据库缓存中没有匹配" in text) or ("候选场次" in text and "candidates=0" in text):
        add(
            "high",
            "候选场次缓存缺失",
            "抢场阶段只使用数据库缓存。如果候选场次为空，需要在创建任务前刷新目标日期场次，或重新创建任务。",
        )
    if not findings and status in FAILED_STATUSES:
        add(
            "medium",
            "失败原因不够明确",
            "日志没有命中常见模式。建议查看更多日志、运行快照和预约请求耗时，判断失败发生在预热、验证码还是提交阶段。",
        )
    if not findings:
        add("info", "未发现明显异常模式", "任务日志没有命中常见故障特征。")
    return findings


def tool_diagnose_booking_job(
    *, ctx: AIRequestContext, job_id: int, log_limit: int = 80
) -> dict[str, Any]:
    row = ctx.db.get_booking_job(int(job_id))
    if not row:
        raise AIToolError(f"任务 {job_id} 不存在")
    if not ctx.is_admin and row.get("user_key") != ctx.current_user:
        raise AIToolError("无权诊断该任务")

    limit = _normalize_limit(log_limit, default=80, max_value=200)
    logs = ctx.db.list_job_logs(int(job_id))[:limit]
    snapshot = ctx.job_manager.bridge.get_runtime_snapshot(job_id=int(job_id))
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

    status = str(row.get("status") or "")
    last_message = str(row.get("last_message") or "")
    findings = _diagnose_log_patterns(
        _collect_log_text(logs), status=status, last_message=last_message
    )
    next_actions: list[str] = []
    titles = {item["title"] for item in findings}
    if "预约应用登录态失效" in titles:
        next_actions.append("重新测试模拟抢场，确认日志中前置准备阶段已经出现预约应用跳转完成。")
        next_actions.append("正式抢场前不要勾选 force_relogin，除非你明确需要重新认证。")
    if "候选场次缓存缺失" in titles:
        next_actions.append("在目标日期可获取场次后点击“获取当前日期”，再重新创建任务。")
    if "目标场次竞争失败" in titles:
        next_actions.append("为同一时段设置多个候选场地或 field_priority，减少单一场地被抢占的风险。")
    if "学校接口网络抖动" in titles:
        next_actions.append("查看首次提交实际时间和 submit 耗时，确认是否被网络超时拖住。")
    if not next_actions:
        next_actions.append("查看任务详情里的完整日志，重点关注首次提交实际时间、验证码来源和最终接口 message。")

    return {
        "ok": True,
        "job": row,
        "strategy_profile": strategy_profile,
        "runtime_snapshot": snapshot,
        "log_count": len(logs),
        "findings": findings,
        "next_actions": next_actions,
    }


def tool_get_booking_runtime_config(*, ctx: AIRequestContext) -> dict[str, Any]:
    cfg = ctx.app_config or {}
    if ctx.is_admin:
        keys = [
            "BOOKING_BOOT_LEAD_SECONDS",
            "BOOKING_LOOP_LEAD_SECONDS",
            "BOOKING_IMMEDIATE_OPEN_DELAY_SECONDS",
            "BOOKING_APP_JUMP_REUSE_SECONDS",
            "BOOKING_EARLY_SUBMIT_SECONDS",
            "BOOKING_MAX_PARALLEL_SUBMITTERS",
            "BOOKING_TIME_SYNC_SAMPLES",
            "BOOKING_APP_READY_LOCK_TIMEOUT",
            "BOOKING_STALE_SECONDS",
            "BOOKING_HOT_LEAD_SECONDS",
            "BOOKING_WARM_LEAD_SECONDS",
            "BOOKING_NORMAL_LEAD_SECONDS",
            "CAPTCHA_PREFILL_EXTRA_SECONDS",
            "CAPTCHA_LOW_HOT",
            "CAPTCHA_HIGH_HOT",
            "CAPTCHA_LOW_WARM",
            "CAPTCHA_HIGH_WARM",
            "CAPTCHA_LOW_NORMAL",
            "CAPTCHA_HIGH_NORMAL",
            "CAPTCHA_MAX_AGE_HOT",
            "CAPTCHA_MAX_AGE_WARM",
            "CAPTCHA_MAX_AGE_NORMAL",
            "CAPTCHA_SUBMIT_RESERVE_PER_LANE",
            "CAPTCHA_REALTIME_REFILL_ENABLED",
            "CAPTCHA_REALTIME_REFILL_INTERVAL",
            "CAPTCHA_REALTIME_REFILL_TRIGGER_RATIO",
            "CAPTCHA_REALTIME_REFILL_BATCH_SIZE",
            "CAPTCHA_FETCH_WORKERS",
            "COURT_PAY_CONNECT_TIMEOUT",
            "COURT_PAY_READ_TIMEOUT",
            "SCHEDULER_WORKERS",
            "SCHEDULER_HOT_WORKERS",
            "SCHEDULER_RECONCILE_SECONDS",
        ]
        config = {key: cfg.get(key) for key in keys}
    else:
        # 普通用户只给基础说明性配置，不暴露验证码池/调度器内部调优参数，
        # 避免诱导用户/模型进行不当调优。
        keys = [
            "BOOKING_BOOT_LEAD_SECONDS",
            "BOOKING_IMMEDIATE_OPEN_DELAY_SECONDS",
            "BOOKING_EARLY_SUBMIT_SECONDS",
            "BOOKING_MAX_PARALLEL_SUBMITTERS",
        ]
        config = {key: cfg.get(key) for key in keys}
    return {
        "ok": True,
        "config": config,
        "notes": [
            "boot_lead 控制正式任务提前启动预热。",
            "hot/warm/normal lead 控制验证码预取节奏；实际首次提交会被 early_submit 精准限制在开放前很短时间。",
            "immediate_open_delay 控制模拟抢场点击后多久作为模拟开放时间。",
        ],
    }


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
    # 普通用户只能看自己的快照：user_key 强制解析为自己（含空串兜底），
    # 避免 get_runtime_snapshot 内部 user_key="" 时退化为全站快照列表。
    if not ctx.is_admin:
        resolved_user = ctx.current_user
    else:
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
    # 裁剪 raw_result_json 等 LONGTEXT 大字段，避免把完整抢场响应 JSON 塞进上下文
    slim: list[dict[str, Any]] = []
    for row in rows:
        slim.append(
            {
                "booked_id": row.get("booked_id"),
                "user_key": row.get("user_key"),
                "venue_id": row.get("venue_id"),
                "venue_name": row.get("venue_name") or "",
                "target_day": row.get("target_day"),
                "time_no": row.get("time_no"),
                "field_id": row.get("field_id"),
                "display_name": row.get("display_name") or "",
                "order_id": row.get("order_id"),
                "result_message": row.get("result_message") or "",
                "price": row.get("price"),
                "start_at": row.get("start_at"),
                "end_at": row.get("end_at"),
                "order_created_at": row.get("order_created_at"),
            }
        )
    return {"ok": True, "user_key": user_key, "count": len(slim), "booked_slots": slim}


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
    parallel_submitters: int = 1,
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
        parallel_submitters=parallel_submitters,
        note=note,
        created_by_admin=ctx.current_user if ctx.is_admin else "",
    )


def tool_cancel_booking_task(*, ctx: AIRequestContext, job_id: int) -> dict[str, Any]:
    row = ctx.db.get_booking_job(int(job_id))
    if not row:
        raise AIToolError(f"任务 {job_id} 不存在")
    if not ctx.is_admin and row.get("user_key") != ctx.current_user:
        raise AIToolError("无权取消该任务")
    status = str(row.get("status") or "")
    if status in FINAL_STATUSES:
        # 终态任务（已成功/已失败/已取消）不应再被覆盖成 CANCELLED，
        # 否则会把"真实预约已生成"的 SUCCESS 误标成取消，误导 AI 与用户。
        return {
            "ok": False,
            "job_id": int(job_id),
            "message": f"任务当前状态为 {status}（已结束），无需取消。",
        }
    cancel_message = "AI 助手取消任务（注：可能已提交真实预约请求）" if status == "BOOKING" else "AI 助手取消任务"
    if not ctx.db.update_booking_job_status(int(job_id), "CANCELLED", cancel_message):
        return {"ok": False, "job_id": int(job_id), "message": "任务已结束或正在核对订单，请查看任务详情。"}
    ctx.job_manager.cancel_booking_pair(int(job_id))
    if status == "BOOKING":
        # 正在真实抢场的任务：已发出的学校请求无法中止，如实告知，
        # 避免用户以为"已取消"实际预约却照常提交。
        return {
            "ok": True,
            "job_id": int(job_id),
            "message": (
                "任务已标记取消。但任务正处于真实抢场执行中，若学校请求已发出，"
                "预约结果以实际返回为准，请到“我的场次”确认。"
            ),
        }
    return {"ok": True, "job_id": int(job_id), "message": "任务已取消"}


def tool_run_booking_task_now(*, ctx: AIRequestContext, job_id: int) -> dict[str, Any]:
    if not ctx.is_admin:
        raise AIToolError("立即模拟抢场会提交真实预约请求，仅管理员可通过 AI 助手执行。")
    row = ctx.db.get_booking_job(int(job_id))
    if not row:
        raise AIToolError(f"任务 {job_id} 不存在")
    ctx.job_manager.trigger_booking_now(int(job_id))
    return {
        "ok": True,
        "job_id": int(job_id),
        "message": (
            "任务已设置为立即模拟抢场，会按正式链路预热并等待模拟开放时间后向学校提交真实预约请求。"
            "⚠️ 提交的是真实请求，频繁使用可能触发学校风控（已有账号因此被封号），"
            "请仅在排查问题时使用，并优先用测试场馆(venue_id=161)验证。"
        ),
    }


def tool_delete_booking_task(*, ctx: AIRequestContext, job_id: int) -> dict[str, Any]:
    row = ctx.db.get_booking_job(int(job_id))
    if not row:
        raise AIToolError(f"任务 {job_id} 不存在")
    if not ctx.is_admin and row.get("user_key") != ctx.current_user:
        raise AIToolError("无权删除该任务")
    status = str(row.get("status") or "")
    if status == "BOOKING":
        # 正在真实抢场：删除任务无法中止已发出的请求，且运行中线程
        # 结束后仍可能把预约写进"我的场次"造成数据不一致。
        raise AIToolError(
            "任务正处于真实抢场执行中，无法删除。请先等待抢场结束（状态变为成功/失败/超时）再删除。"
        )
    if status not in FINAL_STATUSES:
        ctx.job_manager.cancel_booking_pair(int(job_id))
    # 软删除：归档到独立分析库（booking_job_archive），数据保留供分析
    ctx.db.delete_booking_job(
        int(job_id),
        delete_logs=True,
        archive=True,
    )
    return {
        "ok": True,
        "job_id": int(job_id),
        "message": "任务已删除（已归档，数据保留在 booking_job_archive 供后续分析）",
    }


def tool_list_archived_booking_jobs(
    *, ctx: AIRequestContext, user_key: str | None = None, limit: int = 50
) -> dict[str, Any]:
    """查询已删除（归档）的任务，用于分析历史抢场数据。"""
    if not ctx.is_admin:
        raise AIToolError("只有管理员可以查看归档任务")
    rows = ctx.db.list_archived_booking_jobs(
        user_key=user_key or None,
        status=None,
        limit=_normalize_limit(limit, default=50, max_value=200),
    )
    serialized = []
    for r in rows:
        serialized.append(
            {
                "job_id": r.get("id"),
                "user_key": r.get("user_key"),
                "venue_id": r.get("venue_id"),
                "target_day": str(r.get("target_day") or ""),
                "time_no": r.get("time_no"),
                "status": r.get("status"),
                "last_message": (r.get("last_message") or "")[:120],
                "archived_at": str(r.get("archived_at") or r.get("updated_at") or ""),
            }
        )
    return {"ok": True, "count": len(serialized), "archived": serialized}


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


def tool_admin_create_user_message(
    *,
    ctx: AIRequestContext,
    user_key: str,
    body: str,
    title: str = "",
    category: str = "info",
    is_pinned: bool = False,
) -> dict[str, Any]:
    if not ctx.is_admin:
        raise AIToolError("只有管理员可以给用户留言")
    user_key = (user_key or "").strip()
    body = (body or "").strip()
    title = (title or "").strip()
    category = (category or "info").strip().lower()
    if category not in {"info", "warning", "success", "danger"}:
        category = "info"
    if not user_key:
        raise AIToolError("user_key 不能为空")
    if not body:
        raise AIToolError("留言内容不能为空")
    message_id = ctx.db.create_admin_user_message(
        user_key=user_key,
        admin_key=ctx.current_user,
        title=title,
        body=body,
        category=category,
        is_pinned=bool(is_pinned),
    )
    return {
        "ok": True,
        "message_id": int(message_id),
        "user_key": user_key,
        "message": "留言已发送，用户登录后会在页面顶部看到。",
    }


def tool_admin_list_user_messages(
    *,
    ctx: AIRequestContext,
    user_key: str = "",
    include_inactive: bool = True,
    limit: int = 30,
) -> dict[str, Any]:
    if not ctx.is_admin:
        raise AIToolError("只有管理员可以查看用户留言")
    rows = ctx.db.list_admin_user_messages(
        user_key=(user_key or "").strip(),
        include_inactive=bool(include_inactive),
        limit=_normalize_limit(limit, default=30, max_value=120),
    )
    return {"ok": True, "count": len(rows), "messages": rows}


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
        # 管理员误传不存在的用户名时直接报错，避免 AI 静默给出
        # “该用户没有失败任务”的错误结论。
        _ensure_user_exists(ctx, user_key)
        sql += " AND user_key = %s"
        params.append(user_key)
    sql += " ORDER BY updated_at DESC, job_id DESC LIMIT %s"
    params.append(_normalize_limit(limit, default=20, max_value=100))
    rows = ctx.db._fetchall(sql, tuple(params))
    # 补 status_raw 归一化：与其他工具（list_booking_jobs 用展示态 DONE）口径统一，
    # 避免 AI 跨工具对比时对 SUCCESS/DONE 混淆。这里本身就是查 FAILED 系，直接补原始值。
    for row in rows:
        if isinstance(row, dict):
            row["status_raw"] = str(row.get("status") or "").upper()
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
    parallel_submitters: int = 1,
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
                result = _create_booking_job_for_user(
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
                    parallel_submitters=parallel_submitters,
                    note=note,
                    created_by_admin=ctx.current_user,
                )
                # 只保留精简字段，避免一次批量返回数万 token 撑爆上下文
                created.append(
                    {
                        "user_key": username,
                        "day": day,
                        "job_id": result.get("job_id"),
                        "venue_id": result.get("venue_id"),
                        "status": result.get("status"),
                        "message": (result.get("message") or "")[:300],
                    }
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
