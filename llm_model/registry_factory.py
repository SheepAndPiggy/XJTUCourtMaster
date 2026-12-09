from __future__ import annotations

from .context import AIRequestContext
from .tool_wrappers import (
    tool_analyze_booking_strategy,
    tool_admin_analyze_failure_patterns,
    tool_admin_batch_create_booking_tasks,
    tool_admin_create_user_message,
    tool_admin_find_failed_jobs,
    tool_admin_list_user_messages,
    tool_cancel_booking_task,
    tool_create_booking_task,
    tool_delete_booking_task,
    tool_diagnose_booking_job,
    tool_get_booking_job_detail,
    tool_get_booking_job_logs,
    tool_get_booking_runtime_snapshot,
    tool_get_booking_runtime_config,
    tool_get_site_stats,
    tool_get_slot_matrix,
    tool_get_user_summary,
    tool_get_venue_detail,
    tool_list_allowed_users,
    tool_list_archived_booking_jobs,
    tool_list_booked_slots,
    tool_list_booking_jobs,
    tool_list_favorite_venues,
    tool_list_users_summary,
    tool_read_app_manual,
    tool_refresh_slots_for_day,
    tool_run_booking_task_now,
    tool_search_venues,
    tool_toggle_allowed_user,
    tool_toggle_favorite_venue,
    tool_upsert_allowed_user,
)
from .tools import ToolRegistry


def _basic_object_schema(properties: dict, required: list[str] | None = None) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


def build_registry_for_context(ctx: AIRequestContext) -> ToolRegistry:
    registry = ToolRegistry()

    registry.register(
        name="read_app_manual",
        description="读取系统说明文档，用于解释这个体育场馆预约应用的业务规则和功能边界。",
        parameters=_basic_object_schema(
            {
                "section_keyword": {
                    "type": "string",
                    "description": "可选。按关键字筛选说明文档行，例如 任务、管理员、场馆。",
                }
            }
        ),
        handler=tool_read_app_manual,
        roles=("user", "admin"),
    )
    registry.register(
        name="get_user_summary",
        description="读取某个用户的概览信息，包括收藏数、任务数、进行中任务数和成功预约数。普通用户只能读自己，管理员可读任意用户。",
        parameters=_basic_object_schema(
            {
                "user_key": {"type": "string", "description": "可选。目标用户名。"},
            }
        ),
        handler=tool_get_user_summary,
        roles=("user", "admin"),
    )
    registry.register(
        name="search_venues",
        description="按关键词搜索场馆，返回场馆列表和基础信息。",
        parameters=_basic_object_schema(
            {
                "keyword": {"type": "string", "description": "场馆关键词，可为空。"},
                "limit": {"type": "integer", "description": "返回数量上限。"},
            }
        ),
        handler=tool_search_venues,
        roles=("user", "admin"),
    )
    registry.register(
        name="get_venue_detail",
        description="读取指定场馆的详细信息。",
        parameters=_basic_object_schema(
            {
                "venue_id": {"type": "integer", "description": "场馆 ID。"},
            },
            required=["venue_id"],
        ),
        handler=tool_get_venue_detail,
        roles=("user", "admin"),
    )
    registry.register(
        name="get_slot_matrix",
        description="读取指定场馆在指定日期的场次矩阵，包括时间段、场地、剩余数量和当前占用状态。",
        parameters=_basic_object_schema(
            {
                "venue_id": {"type": "integer", "description": "场馆 ID。"},
                "day": {"type": "string", "description": "目标日期，格式 YYYY-MM-DD。"},
            },
            required=["venue_id", "day"],
        ),
        handler=tool_get_slot_matrix,
        roles=("user", "admin"),
    )
    registry.register(
        name="refresh_slots_for_day",
        description="实时刷新某个用户在指定场馆和日期的场次数据。普通用户仅能刷新自己的场次数据；管理员可指定用户。",
        parameters=_basic_object_schema(
            {
                "venue_id": {"type": "integer", "description": "场馆 ID。"},
                "day": {"type": "string", "description": "目标日期 YYYY-MM-DD。"},
                "user_key": {
                    "type": "string",
                    "description": "可选。管理员可指定目标用户。",
                },
                "force_relogin": {"type": "boolean", "description": "是否强制重登。"},
                "force_refresh": {
                    "type": "boolean",
                    "description": "是否强制刷新。建议保持 true。",
                },
            },
            required=["venue_id", "day"],
        ),
        handler=tool_refresh_slots_for_day,
        roles=("user", "admin"),
    )
    registry.register(
        name="list_favorite_venues",
        description="列出某个用户的收藏场馆。普通用户只能读自己，管理员可读任意用户。",
        parameters=_basic_object_schema(
            {
                "user_key": {"type": "string", "description": "可选。目标用户名。"},
                "limit": {"type": "integer", "description": "返回数量上限。"},
            }
        ),
        handler=tool_list_favorite_venues,
        roles=("user", "admin"),
    )
    registry.register(
        name="list_booking_jobs",
        description="列出某个用户的预约任务。普通用户只能读自己，管理员可读任意用户。",
        parameters=_basic_object_schema(
            {
                "user_key": {"type": "string", "description": "可选。目标用户名。"},
                "status": {"type": "string", "description": "可选。按状态过滤。"},
                "limit": {"type": "integer", "description": "返回数量上限。"},
            }
        ),
        handler=tool_list_booking_jobs,
        roles=("user", "admin"),
    )
    registry.register(
        name="get_booking_job_detail",
        description="读取指定任务的详细信息。",
        parameters=_basic_object_schema(
            {"job_id": {"type": "integer", "description": "任务 ID。"}},
            required=["job_id"],
        ),
        handler=tool_get_booking_job_detail,
        roles=("user", "admin"),
    )
    registry.register(
        name="get_booking_job_logs",
        description="读取指定任务的日志，用于分析预取失败、抢场失败、重复执行等问题。",
        parameters=_basic_object_schema(
            {
                "job_id": {"type": "integer", "description": "任务 ID。"},
                "limit": {"type": "integer", "description": "日志条数上限。"},
            },
            required=["job_id"],
        ),
        handler=tool_get_booking_job_logs,
        roles=("user", "admin"),
    )
    registry.register(
        name="diagnose_booking_job",
        description="综合任务详情、日志、运行快照和策略配置，诊断一次预约任务失败或异常的可能原因，并给出下一步处理建议。适合回答‘这次抢场有问题吗’、‘为什么失败’、‘验证码池是不是有问题’。",
        parameters=_basic_object_schema(
            {
                "job_id": {"type": "integer", "description": "任务 ID。"},
                "log_limit": {"type": "integer", "description": "读取多少条任务日志用于诊断。"},
            },
            required=["job_id"],
        ),
        handler=tool_diagnose_booking_job,
        roles=("user", "admin"),
    )
    registry.register(
        name="analyze_booking_strategy",
        description="分析某个场馆、日期和时段的竞争热度，并返回系统将采用的验证码预取、重试和调度策略。适用于回答‘这个时段难不难抢’、‘为什么会走热点策略’这类问题。",
        parameters=_basic_object_schema(
            {
                "venue_id": {"type": "integer", "description": "场馆 ID。"},
                "target_day": {
                    "type": "string",
                    "description": "目标日期 YYYY-MM-DD。",
                },
                "time_no": {"type": "string", "description": "时间段。"},
            },
            required=["venue_id", "target_day", "time_no"],
        ),
        handler=tool_analyze_booking_strategy,
        roles=("user", "admin"),
    )
    registry.register(
        name="get_booking_runtime_snapshot",
        description="读取任务运行期快照，包括当前阶段、候选场地切换、验证码池状态和热点策略信息。适用于回答‘现在任务跑到哪一步了’、‘验证码预取是否生效’这类问题。",
        parameters=_basic_object_schema(
            {
                "job_id": {"type": "integer", "description": "可选。任务 ID。"},
                "user_key": {
                    "type": "string",
                    "description": "可选。普通用户默认自己；管理员可指定用户，读取该用户最近一条运行快照。",
                },
            }
        ),
        handler=tool_get_booking_runtime_snapshot,
        roles=("user", "admin"),
    )
    registry.register(
        name="get_booking_runtime_config",
        description="读取当前抢场关键运行参数，包括提前启动、模拟抢场开放延迟、三种策略首次提交提前量、验证码预取和调度线程配置。",
        parameters=_basic_object_schema({}),
        handler=tool_get_booking_runtime_config,
        roles=("user", "admin"),
    )
    registry.register(
        name="list_booked_slots",
        description="读取某个用户的成功预约记录。普通用户只能读自己，管理员可读任意用户。",
        parameters=_basic_object_schema(
            {
                "user_key": {"type": "string", "description": "可选。目标用户名。"},
                "limit": {"type": "integer", "description": "返回数量上限。"},
            }
        ),
        handler=tool_list_booked_slots,
        roles=("user", "admin"),
    )
    registry.register(
        name="create_booking_task",
        description="为当前用户创建单条预约任务；管理员也可以通过 user_key 为指定用户创建单条任务。该工具支持提前为未来日期创建任务，不需要等到开放日当天；系统会根据场馆 advanceday 自动计算 open_day 并安排执行。",
        parameters=_basic_object_schema(
            {
                "venue_id": {"type": "integer", "description": "场馆 ID。"},
                "target_day": {
                    "type": "string",
                    "description": "目标日期 YYYY-MM-DD。",
                },
                "time_no": {"type": "string", "description": "时间段。"},
                "user_key": {
                    "type": "string",
                    "description": "可选。管理员可指定目标用户。",
                },
                "field_id": {"type": "string", "description": "可选。锁定场地 ID。"},
                "display_name": {"type": "string", "description": "可选。锁定场地名。"},
                "code_name": {"type": "string", "description": "可选。场地编码名。"},
                "num": {"type": "integer", "description": "可选。锁定场地编号。"},
                "field_priority": {
                    "type": "string",
                    "description": "可选。候选场地优先级串，例如 3,4,2,1。",
                },
                "force_relogin": {
                    "type": "boolean",
                    "description": "是否在任务执行时强制重登。",
                },
                "parallel_submitters": {
                    "type": "integer",
                    "description": "可选。极强竞争模式提交路数；普通任务填 1，竞争极强且用户明确要求时填 3。",
                },
                "note": {"type": "string", "description": "任务备注。"},
            },
            required=["venue_id", "target_day", "time_no"],
        ),
        handler=tool_create_booking_task,
        roles=("user", "admin"),
        read_only=False,
    )
    registry.register(
        name="cancel_booking_task",
        description="取消一条任务。普通用户只能取消自己的任务；管理员可以取消任意用户任务。",
        parameters=_basic_object_schema(
            {"job_id": {"type": "integer", "description": "任务 ID。"}},
            required=["job_id"],
        ),
        handler=tool_cancel_booking_task,
        roles=("user", "admin"),
        read_only=False,
    )
    registry.register(
        name="run_booking_task_now",
        description="启动一条任务的立即模拟抢场。系统会立刻开始正式链路测试：预热登录态、预取验证码、等待模拟开放时间后提交真实预约请求。⚠️ 仅管理员可用：提交的是真实请求，频繁使用可能触发学校风控（已有账号因此被封号），请仅在排查问题时使用并优先用测试场馆(venue_id=161)验证。",
        parameters=_basic_object_schema(
            {"job_id": {"type": "integer", "description": "任务 ID。"}},
            required=["job_id"],
        ),
        handler=tool_run_booking_task_now,
        roles=("admin",),
        read_only=False,
    )
    registry.register(
        name="delete_booking_task",
        description="删除一条任务。注意：这是软删除——任务会归档到 booking_job_archive / booking_job_log_archive（数据保留供分析），不会物理消失。普通用户只能删除自己的任务；管理员可以删除任意用户任务。",
        parameters=_basic_object_schema(
            {"job_id": {"type": "integer", "description": "任务 ID。"}},
            required=["job_id"],
        ),
        handler=tool_delete_booking_task,
        roles=("user", "admin"),
        read_only=False,
    )
    registry.register(
        name="list_archived_booking_jobs",
        description="查询已删除（归档）的任务，用于分析历史抢场数据、排查失败根因。仅管理员可用。",
        parameters=_basic_object_schema(
            {
                "user_key": {"type": "string", "description": "可选。按用户筛选。"},
                "limit": {"type": "integer", "description": "返回数量上限。"},
            }
        ),
        handler=tool_list_archived_booking_jobs,
        roles=("admin",),
        read_only=True,
    )

    if not ctx.is_admin:
        registry.register(
            name="toggle_favorite_venue",
            description="为当前用户收藏或取消收藏某个场馆。",
            parameters=_basic_object_schema(
                {"venue_id": {"type": "integer", "description": "场馆 ID。"}},
                required=["venue_id"],
            ),
            handler=tool_toggle_favorite_venue,
            roles=("user",),
            read_only=False,
        )
        return registry

    registry.register(
        name="get_site_stats",
        description="读取全站统计信息，包括用户数、允许名单数、场馆数、进行中任务数等。",
        parameters=_basic_object_schema({}),
        handler=tool_get_site_stats,
        roles=("admin",),
    )
    registry.register(
        name="list_users_summary",
        description="读取管理员用户总览表，包含设备 ID、收藏数、任务数、成功记录数等。",
        parameters=_basic_object_schema(
            {"limit": {"type": "integer", "description": "返回条数上限。"}}
        ),
        handler=tool_list_users_summary,
        roles=("admin",),
    )
    registry.register(
        name="list_allowed_users",
        description="读取允许登录名单。",
        parameters=_basic_object_schema({}),
        handler=tool_list_allowed_users,
        roles=("admin",),
    )
    registry.register(
        name="upsert_allowed_user",
        description="把某个用户名加入允许登录名单，若已存在则更新备注并启用。",
        parameters=_basic_object_schema(
            {
                "username": {"type": "string", "description": "用户名。"},
                "note": {"type": "string", "description": "备注。"},
            },
            required=["username"],
        ),
        handler=tool_upsert_allowed_user,
        roles=("admin",),
        read_only=False,
    )
    registry.register(
        name="toggle_allowed_user",
        description="切换某个用户名在允许登录名单中的启用状态。",
        parameters=_basic_object_schema(
            {"username": {"type": "string", "description": "用户名。"}},
            required=["username"],
        ),
        handler=tool_toggle_allowed_user,
        roles=("admin",),
        read_only=False,
    )
    registry.register(
        name="admin_create_user_message",
        description="管理员给指定用户发送站内留言。适合记录管理员代操作内容、账号调整说明、抢场任务注意事项；用户登录后会在页面顶部看到并确认。",
        parameters=_basic_object_schema(
            {
                "user_key": {"type": "string", "description": "目标用户名。"},
                "body": {"type": "string", "description": "留言正文。"},
                "title": {"type": "string", "description": "可选标题。"},
                "category": {
                    "type": "string",
                    "description": "info、warning、success、danger 之一。",
                },
                "is_pinned": {"type": "boolean", "description": "是否标记为重要。"},
            },
            required=["user_key", "body"],
        ),
        handler=tool_admin_create_user_message,
        roles=("admin",),
        read_only=False,
    )
    registry.register(
        name="admin_list_user_messages",
        description="管理员查看用户留言记录，可按用户筛选，也可只看未关闭留言。",
        parameters=_basic_object_schema(
            {
                "user_key": {"type": "string", "description": "可选。目标用户名。"},
                "include_inactive": {
                    "type": "boolean",
                    "description": "是否包含已确认或已关闭留言。",
                },
                "limit": {"type": "integer", "description": "返回条数上限。"},
            }
        ),
        handler=tool_admin_list_user_messages,
        roles=("admin",),
    )
    registry.register(
        name="admin_find_failed_jobs",
        description="管理员读取最近几天的失败任务，便于诊断错误。",
        parameters=_basic_object_schema(
            {
                "days": {"type": "integer", "description": "统计最近多少天。"},
                "user_key": {"type": "string", "description": "可选。按用户过滤。"},
                "limit": {"type": "integer", "description": "返回条数上限。"},
            }
        ),
        handler=tool_admin_find_failed_jobs,
        roles=("admin",),
    )
    registry.register(
        name="admin_analyze_failure_patterns",
        description="管理员统计最近几天失败任务的状态分布和高频失败消息。",
        parameters=_basic_object_schema(
            {"days": {"type": "integer", "description": "统计最近多少天。"}}
        ),
        handler=tool_admin_analyze_failure_patterns,
        roles=("admin",),
    )
    registry.register(
        name="admin_batch_create_booking_tasks",
        description="为多个用户批量创建多天预约任务。支持提前为未来日期布置任务，不需要等到开放日当天；系统会自动按各场馆 advanceday 计算 open_day 并安排执行。",
        parameters=_basic_object_schema(
            {
                "usernames": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "目标用户名数组。",
                },
                "venue_id": {"type": "integer", "description": "场馆 ID。"},
                "start_day": {"type": "string", "description": "起始日期 YYYY-MM-DD。"},
                "days": {"type": "integer", "description": "连续创建多少天。"},
                "time_no": {"type": "string", "description": "时间段。"},
                "field_id": {"type": "string", "description": "可选。锁定场地 ID。"},
                "display_name": {"type": "string", "description": "可选。锁定场地名。"},
                "code_name": {"type": "string", "description": "可选。场地编码名。"},
                "num": {"type": "integer", "description": "可选。锁定场地编号。"},
                "field_priority": {
                    "type": "string",
                    "description": "可选。候选场地优先级串。",
                },
                "force_relogin": {
                    "type": "boolean",
                    "description": "执行时是否强制重登。",
                },
                "parallel_submitters": {
                    "type": "integer",
                    "description": "可选。极强竞争模式提交路数；普通任务填 1，竞争极强且用户明确要求时填 3。",
                },
                "note_prefix": {"type": "string", "description": "批量任务备注前缀。"},
            },
            required=["usernames", "venue_id", "start_day", "days", "time_no"],
        ),
        handler=tool_admin_batch_create_booking_tasks,
        roles=("admin",),
        read_only=False,
    )
    return registry
