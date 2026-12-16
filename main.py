import base64
import hmac
import html
import io
import json
import logging
import mimetypes
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from functools import wraps
from pathlib import Path
from typing import Any, Dict, List, Optional

from flask import (
    Flask,
    Response,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)

import qrcode
import requests

try:
    from playwright.sync_api import Error as PlaywrightError
    from playwright.sync_api import sync_playwright
except Exception:
    PlaywrightError = Exception
    sync_playwright = None

from app.config.env import build_app_config
from app.service.admin_message_sanitizer import sanitize_admin_message_html
from app.service.booking_recommendations import get_venue_recommendations, normalize_time_no
from app.service.crawler import MFARequiredError, UserSession
from app.service.utils import gen_device_id
from llm_model.config import DeepSeekConfig
from llm_model.router import register_ai_routes
from llm_model.tools import create_openai_client
from services import (
    BackgroundJobManager,
    Database,
    ExcelBootstrapper,
    LegacyBookingBridge,
    LegacyRuntime,
    build_venue_card,
    compute_booking_open_day,
    compute_booking_run_datetime,
    compute_nearest_prepare_datetime,
    ensure_app_tables,
    get_distinct_days_for_venue,
    get_slot_matrix,
    infer_placeholder_image,
    load_site_stats,
    request_slots_for_day,
)

BASE_DIR = Path(__file__).resolve().parent

from daily_challenge import (
    ChallengeError,
    ensure_question_set,
    grade_all,
)


def _json_loads_safe(payload):
    if not payload:
        return {}
    try:
        data = json.loads(payload)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _normalize_admin_message_category(value: str) -> str:
    category = str(value or "").strip().lower()
    return category if category in {"info", "warning", "success", "danger"} else "info"


def _sanitize_admin_message_html(value: str) -> str:
    return sanitize_admin_message_html(value)


_FEEDBACK_CATEGORIES = {
    "problem": "问题反馈",
    "suggestion": "功能建议",
    "booking": "抢场相关",
    "account": "账号问题",
    "other": "其他",
}

_FEEDBACK_STATUS_LABELS = {
    "pending": "待处理",
    "replied": "已回复",
    "closed": "已关闭",
}


def _normalize_feedback_category(value: str) -> str:
    category = str(value or "").strip().lower()
    return category if category in _FEEDBACK_CATEGORIES else "other"


def _guess_payment_label(row, order_data):
    price = row.get("detail_price") if row.get("detail_price") is not None else row.get("price")
    try:
        price_value = float(price or 0)
    except Exception:
        price_value = 0.0

    for key in ("paywayname", "paytypename", "paytype", "payTypeName", "payType"):
        value = str(order_data.get(key) or "").strip()
        if value:
            return value

    return "无" if abs(price_value) < 1e-9 else "已支付"


def _row_payment_status(row):
    """根据 user_order_sync 行的状态与支付截止时间推导"支付状态"，供列表/详情展示。

    优先级：
      1. status=0（待处理）且 pay_expire_at 尚未到达 -> 未支付，附剩余分钟
      2. status=0（待处理）但支付窗口已过           -> 已过期未支付
      3. status=2（已取消）且原价>0                 -> 已过期未支付（极可能因未付款被取消）
      4. status=1（完成）且 price>0                 -> 已支付
      5. 其余                                        -> 免费/已完成
    返回 (code, label, minutes_left, pay_expire_at)
      code: paid | pending | expired | free | unknown
    """
    status = row.get("order_status")
    try:
        price = float(row.get("price") or 0)
    except Exception:
        price = 0.0
    if row.get("detail_price") is not None:
        try:
            price = float(row["detail_price"])
        except Exception:
            pass

    pay_expire_at = row.get("pay_expire_at")
    minutes_left = None
    if pay_expire_at is not None:
        try:
            seconds_left = (pay_expire_at - datetime.now()).total_seconds()
            minutes_left = max(0, int(seconds_left // 60))
        except Exception:
            seconds_left = -1
    else:
        seconds_left = -1

    if status == 0:
        if seconds_left >= 0 and pay_expire_at is not None:
            return "pending", f"未支付 · {minutes_left} 分钟后过期", minutes_left, pay_expire_at
        return "expired", "已过期未支付", None, pay_expire_at
    if status == 2:
        if price > 0:
            return "expired", "已取消（可能未付款）", None, pay_expire_at
        return "free", "已取消", None, pay_expire_at
    if status == 1:
        if price > 0:
            return "paid", "已支付", None, pay_expire_at
        return "free", "免费场次", None, pay_expire_at
    return "unknown", str(row.get("order_status_text") or "未知"), None, pay_expire_at


def _order_payment_badge(code):
    """把支付状态码映射为 bootstrap 徽章样式（作为 Jinja 过滤器接收单个 code 参数）。"""
    style = {
        "paid": "text-bg-success-subtle text-success-emphasis border border-success-subtle",
        "pending": "text-bg-danger-subtle text-danger-emphasis border border-danger-subtle",
        "expired": "text-bg-secondary text-white border",
        "free": "text-bg-light text-secondary border",
        "unknown": "text-bg-light border",
    }
    return style.get(code, "text-bg-light border")


def _booking_status_badge(code):
    """任务状态 → 徽章配色（成功绿/抢场中蓝/失败红/取消灰）。"""
    key = str(code or "").strip().upper()
    style = {
        "SUCCESS": "text-bg-success",
        "BOOKING": "text-bg-primary",
        "AWAITING_ORDER": "text-bg-warning",
        "ORDER_UNCONFIRMED": "text-bg-warning",
        "SCHEDULED": "text-bg-info",
        "PREPARING": "text-bg-info",
        "PREPARED": "text-bg-info",
        "FINISHED": "text-bg-secondary",
        "DONE": "text-bg-secondary",
        "FAILED": "text-bg-danger",
        "CANCELLED": "text-bg-light text-secondary border",
    }
    return style.get(key, "text-bg-light border")


def _booking_status_text(code):
    """任务状态码 → 中文文本（作为 Jinja 过滤器，与总表/任务详情口径一致）。"""
    mapping = {
        "SCHEDULED": "已排程",
        "PREPARING": "准备中",
        "PREPARED": "待执行",
        "BOOKING": "抢场中",
        "AWAITING_ORDER": "待订单确认",
        "ORDER_UNCONFIRMED": "核对结束·结果未确认",
        "SUCCESS": "成功",
        "FINISHED": "已结束",
        "FAILED": "失败",
        "CANCELLED": "已取消",
        "DONE": "已结束",
    }
    key = str(code or "").strip().upper()
    return mapping.get(key, key or "-")


def _make_qr_data_uri(content: str) -> str:
    qr = qrcode.QRCode(border=2, box_size=8)
    qr.add_data(content)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _extract_sms_message(payload) -> str:
    if isinstance(payload, str):
        return payload.strip()
    if not isinstance(payload, dict):
        return ""

    queue = [payload]
    preferred_keys = (
        "sms",
        "body",
        "content",
        "message",
        "msg",
        "text",
        "data",
    )
    while queue:
        cur = queue.pop(0)
        if isinstance(cur, dict):
            for key in preferred_keys:
                val = cur.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            for val in cur.values():
                if isinstance(val, dict):
                    queue.append(val)
                elif isinstance(val, list):
                    queue.extend(v for v in val if isinstance(v, dict))
    return ""


def _extract_sms_code(message: str) -> str:
    msg = str(message or "")
    patterns = [
        r"(?:验证码|校验码|动态码|动态验证码|verification code|code)[^0-9]{0,10}(\d{4,8})",
        r"\b(\d{4,8})\b",
    ]
    for pattern in patterns:
        match = re.search(pattern, msg, flags=re.IGNORECASE)
        if match:
            return match.group(1)
    return ""


def _safe_redirect_target(value: str) -> Optional[str]:
    """仅允许站内相对路径的跳转目标，防开放重定向。
    拒绝：//evil.com（协议相对）、https://evil.com（绝对 URL）、
    含反斜杠或控制字符的路径。返回 None 表示不安全，调用方应回退到默认页。"""
    if not value:
        return None
    v = str(value).strip()
    if not v.startswith("/"):
        return None
    if v.startswith("//") or "\\" in v:
        return None
    if any(ord(c) < 0x20 for c in v):
        return None
    return v


def _build_school_asset_url(app_host: str, asset_path: str) -> str:
    return f"{app_host}/{asset_path.lstrip('/')}"


def _build_order_detail_context(row, app_host: str):
    order_source_url = f"{app_host}/web/order/myorder_view.html?id={row['order_id']}"

    order_data = _json_loads_safe(row.get("raw_order_json"))
    detail_data = _json_loads_safe(row.get("raw_detail_json"))
    stock_data = (
        detail_data.get("stock") if isinstance(detail_data.get("stock"), dict) else {}
    )
    stockdetail_data = (
        detail_data.get("stockdetail")
        if isinstance(detail_data.get("stockdetail"), dict)
        else {}
    )

    service_id = str(
        row.get("service_id")
        or detail_data.get("serviceid")
        or (detail_data.get("service") or {}).get("id")
        or ""
    ).strip()
    merccode = str(
        order_data.get("merccode")
        or order_data.get("mercCode")
        or order_data.get("mercid")
        or order_data.get("mercId")
        or ""
    ).strip()

    verification_code = str(
        detail_data.get("checkcode")
        or detail_data.get("checkCode")
        or order_data.get("checkcode")
        or order_data.get("checkCode")
        or row.get("order_id")
        or ""
    ).strip()
    qr_payload = str(
        detail_data.get("qrcontent")
        or detail_data.get("qrContent")
        or detail_data.get("qrcode")
        or detail_data.get("qrCode")
        or detail_data.get("barcode")
        or detail_data.get("barCode")
        or order_data.get("qrcontent")
        or order_data.get("qrContent")
        or order_data.get("qrcode")
        or order_data.get("qrCode")
        or verification_code
    ).strip()
    if not qr_payload:
        qr_payload = str(row.get("order_id") or "")

    money_value = (
        row.get("detail_price")
        if row.get("detail_price") is not None
        else (row.get("price") or 0)
    )
    try:
        money_text = f"{float(money_value):.2f}"
    except Exception:
        money_text = "0.00"

    template_data = {
        "order_id": str(row.get("order_id") or ""),
        "service_id": service_id,
        "merccode": merccode,
        "order_status_text": row.get("order_status_text") or "完成",
        "order_success_at": row.get("order_success_at"),
        "service_name": row.get("service_name")
        or order_data.get("servicenames")
        or "未命名场馆",
        "target_day": row.get("target_day"),
        "time_no": row.get("time_no") or stock_data.get("time_no") or "-",
        "field_name": row.get("field_name")
        or stockdetail_data.get("sname")
        or stockdetail_data.get("name")
        or "-",
        "money_text": money_text,
        "user_name": row.get("user_name")
        or ((order_data.get("user") or {}).get("name") if isinstance(order_data.get("user"), dict) else "")
        or "-",
        "user_sno": row.get("user_sno")
        or ((order_data.get("user") or {}).get("sno") if isinstance(order_data.get("user"), dict) else "")
        or "-",
        "merchant_contact": str(
            order_data.get("mercmobile")
            or order_data.get("mercmobilephone")
            or order_data.get("mercphone")
            or order_data.get("mercPhone")
            or ""
        ).strip(),
        "payment_text": _guess_payment_label(row, order_data),
        "pay_status_code": _row_payment_status(row)[0],
        "pay_status_label": _row_payment_status(row)[1],
        "pay_expire_at": row.get("pay_expire_at"),
        "verification_code": verification_code,
        "qr_data_uri": _make_qr_data_uri(qr_payload),
        "school_home_url": f"{app_host}/web/",
        "school_showprocess_url": f"{app_host}/web/order/showprocess.html?orderid={row['order_id']}",
        "school_product_url": (
            f"{app_host}/web/product/show.html?id={service_id}"
            if service_id
            else order_source_url
        ),
    }
    return template_data, order_source_url


def create_app() -> Flask:
    app = Flask(__name__)
    app.config.update(build_app_config(BASE_DIR))

    # 模板过滤器：订单支付状态推导与徽章样式
    app.add_template_filter(_row_payment_status, name="payment_status")
    app.add_template_filter(_order_payment_badge, name="payment_badge")
    app.add_template_filter(_booking_status_text, name="booking_status_text")
    app.add_template_filter(_booking_status_badge, name="booking_status_badge")

    ensure_app_tables(app.config)
    if app.config["AUTO_IMPORT_XLSX"]:
        ExcelBootstrapper(app.config).bootstrap_if_needed(
            venue_xlsx=app.config["VENUE_XLSX"],
            field_xlsx=app.config["FIELD_XLSX"],
        )

    job_manager = BackgroundJobManager(
        config=app.config,
        bridge=LegacyBookingBridge(base_dir=BASE_DIR),
    )
    app.extensions["job_manager"] = job_manager

    try:
        ai_config = DeepSeekConfig.from_env()
        ai_client = create_openai_client(ai_config)
        app.extensions["ai_enabled"] = True
        app.extensions["ai_config"] = ai_config
        app.extensions["ai_client"] = ai_client
        app.logger.info("DeepSeek AI assistant enabled.")
    except Exception as exc:
        app.extensions["ai_enabled"] = False
        app.extensions["ai_disabled_reason"] = str(exc)
        app.logger.warning(f"DeepSeek AI assistant disabled: {exc}")

    # ------------------------------------------------------------------
    # 每日思维挑战：定时预生成题包（不依赖用户访问）。
    # 只在调度主进程注册（拥有 scheduler 的进程），每天固定时间生成当天题包，
    # 用户访问时直接读库秒进，绝不阻塞在请求里等 LLM。
    # ------------------------------------------------------------------
    try:
        if job_manager.scheduler_enabled and job_manager.scheduler is not None:
            daily_challenge_hour = int(app.config.get("CHALLENGE_GEN_HOUR", 0))
            daily_challenge_minute = int(app.config.get("CHALLENGE_GEN_MINUTE", 5))

            def _generate_today_question_set() -> None:
                db = None
                try:
                    from daily_challenge import ensure_question_set
                    db = Database(app.config)
                    client = app.extensions.get("ai_client")
                    if not client:
                        app.logger.warning("每日挑战定时出题：ai_client 不可用，跳过")
                        return
                    today = datetime.now(
                        ZoneInfo(str(app.config.get("TZ_NAME", "Asia/Shanghai")))
                    ).strftime("%Y-%m-%d")
                    tz = str(app.config.get("TZ_NAME", "Asia/Shanghai"))
                    app.logger.info(f"每日挑战定时出题开始 date={today}")
                    qs = ensure_question_set(
                        db, client, date_str=today, tz_name=tz
                    )
                    app.logger.info(
                        f"每日挑战定时出题完成 date={today} id={qs.get('id')} model={qs.get('model')}"
                    )
                except Exception as exc:  # noqa: BLE001
                    app.logger.error(f"每日挑战定时出题异常: {exc}", exc_info=True)
                finally:
                    try:
                        if db is not None:
                            db.close()
                    except Exception:
                        pass

            job_manager.scheduler.add_job(
                _generate_today_question_set,
                trigger="cron",
                hour=daily_challenge_hour,
                minute=daily_challenge_minute,
                id="daily_challenge_generate",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
                misfire_grace_time=3600,
            )
            app.logger.info(
                f"每日挑战定时出题已注册：每天 {daily_challenge_hour:02d}:{daily_challenge_minute:02d}"
            )
    except Exception as exc:
        app.logger.warning(f"注册每日挑战定时出题失败（不影响网站）: {exc}")

    def _ensure_venue_catalog(user_key: str, *, force: bool = False) -> None:
        if not user_key:
            return

        # 管理员不需要拉体育场馆目录
        if session.get("is_admin"):
            return

        try:
            count = g.db.count_venues()
        except Exception as e:
            app.logger.warning(f"统计 venue 表失败，尝试直接补齐场馆目录：{e}")
            count = 0

        if count > 0 and not force:
            return

        try:
            result = job_manager.bridge.fetch_venues(user_key, force_relogin=False)
            if result.get("ok"):
                app.logger.info(
                    f"已自动补齐场馆目录：count={result.get('count', 0)} user={user_key}"
                )
            else:
                app.logger.warning(
                    f"自动补齐场馆目录失败：{result.get('message', '未知原因')}"
                )
        except Exception as e:
            app.logger.warning(f"自动补齐场馆目录异常：{e}")

    def _is_ajax_request() -> bool:
        return request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def _today_local_str() -> str:
        tz_name = str(app.config.get("TZ_NAME", "Asia/Shanghai"))
        return datetime.now(ZoneInfo(tz_name)).strftime("%Y-%m-%d")

    def _get_or_fallback_question_set():
        """用户请求路径取当天题包：查库优先，绝不阻塞在请求里等 LLM。

        定时任务（每天 00:05，主进程）会提前生成题包；正常情况下直接读库。
        极端情况（定时任务失败/未跑）下，立即降级到内置题包让用户能进，
        生成只由定时任务负责，请求路径从不调用 LLM（绝不卡用户）。
        """
        from daily_challenge import _fallback_question_set
        today = _today_local_str()
        qs = g.db.get_question_set_by_date(today)
        if qs:
            return qs
        app.logger.warning(
            f"今日({today})题包尚未生成，请求路径使用内置兜底题包（不阻塞用户）"
        )
        return _fallback_question_set(g.db, date_str=today)

    # ------------------------------------------------------------------
    # CSRF 防护：服务端签名 cookie 存 token + 请求头校验（无状态、无 DB 依赖）
    # ------------------------------------------------------------------
    CSRF_EXEMPT_ENDPOINTS = {"sms_forwarder_mfa"}

    def _generate_csrf_token() -> str:
        """生成或复用当前浏览器会话的 CSRF token，并写入签名 cookie。

        Flask 的 session cookie 本身是签名（HMAC-SHA1 + SECRET_KEY）的，
        我们只需保证 token 随机且不可被伪造即可。
        """
        token = session.get("_csrf_token")
        if not token:
            token = secrets.token_urlsafe(32)
            session["_csrf_token"] = token
        return token

    @app.before_request
    def _protect_csrf():
        if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
            return None
        if request.endpoint in CSRF_EXEMPT_ENDPOINTS:
            return None

        expected = session.get("_csrf_token")
        if not expected:
            # 匿名 POST（如未渲染过登录页直接提交）没有 token，明确拒绝
            return jsonify({"ok": False, "message": "CSRF token 缺失，请刷新页面后重试。"}), 403

        supplied = (
            request.headers.get("X-CSRF-Token")
            or request.headers.get("X-CSRFToken")
            or request.form.get("_csrf_token")
        )
        if not supplied or not hmac.compare_digest(str(supplied), str(expected)):
            return jsonify({"ok": False, "message": "CSRF 校验失败，请刷新页面后重试。"}), 403
        return None

    def _cleanup_pending_mfa():
        g.db.cleanup_expired_pending_mfa_logins()

    def _new_mfa_challenge(
        *,
        purpose: str,
        username: str,
        password: str,
        device_id: str,
        mfa_state: str,
        gid: str,
        phone: Optional[str],
        next_url: Optional[str],
        session_state=None,
    ) -> dict:
        """创建短信验证码挑战，并把一个随机 nonce 绑定到当前浏览器会话。

        nonce 同时写入数据库行和 session。只有持有该 nonce 的浏览器
        （即发起挑战的那个浏览器）才能通过轮询/手动提交让登录自动完成，
        防止其他浏览器拿着 challenge_id 消费别人的验证码。
        SmsForwarder / 后台任务（booking_login）不走浏览器，不受此限制。
        """
        challenge_id = secrets.token_urlsafe(24)
        browser_nonce = secrets.token_urlsafe(24)
        g.db.save_pending_mfa_login(
            challenge_id=challenge_id,
            purpose=purpose,
            username=username,
            password=password,
            device_id=device_id,
            mfa_state=mfa_state,
            gid=gid,
            phone=phone,
            next_url=next_url,
            expire_at=datetime.now() + timedelta(minutes=5),
            session_state=session_state,
            browser_nonce=browser_nonce,
        )
        session["_mfa_browser_nonce"] = browser_nonce
        return {
            "challenge_id": challenge_id,
            "browser_nonce": browser_nonce,
            "masked_phone": phone,
            "username": username,
            "status_url": url_for("pending_mfa_status", challenge_id=challenge_id),
            "mfa_status_url": url_for("pending_mfa_status", challenge_id=challenge_id),
        }

    def _complete_pending_mfa_challenge(
        challenge_id: str,
        phone_code: str,
        *,
        source: str = "manual",
        raw_payload=None,
        require_browser_nonce: bool = True,
    ) -> dict:
        challenge_id = str(challenge_id or "").strip()
        phone_code = str(phone_code or "").strip()
        if not challenge_id or not phone_code:
            return {"ok": False, "message": "challenge_id 或验证码为空"}

        item = g.db.get_pending_mfa_login(challenge_id)
        if not item:
            return {"ok": False, "message": "验证码会话不存在或已过期", "status": "EXPIRED"}

        purpose = str(item.get("purpose") or "").strip()
        # 浏览器发起的挑战必须由发起它的浏览器消费。
        # SmsForwarder（已鉴权外部服务）与后台 booking_login 任务不受此限制。
        if require_browser_nonce and purpose in {"login", "force_refresh_login"}:
            expected_nonce = session.get("_mfa_browser_nonce")
            row_nonce = item.get("browser_nonce")
            if not expected_nonce or not row_nonce or not hmac.compare_digest(
                str(expected_nonce), str(row_nonce)
            ):
                return {
                    "ok": False,
                    "message": "该验证码挑战不属于当前浏览器，请在发起验证的页面操作。",
                    "status": "FORBIDDEN",
                    "item": item,
                }

        status = str(item.get("status") or "PENDING").upper()
        if status == "SUCCESS":
            return {
                "ok": True,
                "message": str(item.get("last_message") or "验证码已处理完成"),
                "status": "SUCCESS",
                "item": item,
            }
        if status == "CANCELLED":
            return {
                "ok": False,
                "message": str(item.get("last_message") or "验证码挑战已删除"),
                "status": "CANCELLED",
                "item": item,
            }

        claimed = g.db.claim_pending_mfa_login(
            challenge_id,
            phone_code=phone_code,
            code_source=source,
            raw_sms_json=raw_payload,
        )
        if not claimed:
            refreshed = g.db.get_pending_mfa_login(challenge_id)
            if refreshed and str(refreshed.get("status") or "").upper() == "SUCCESS":
                return {
                    "ok": True,
                    "message": str(refreshed.get("last_message") or "验证码已处理完成"),
                    "status": "SUCCESS",
                    "item": refreshed,
                }
            return {
                "ok": False,
                "message": str((refreshed or {}).get("last_message") or "验证码正在被其他请求处理，请稍后刷新"),
                "status": str((refreshed or {}).get("status") or "PROCESSING").upper(),
                "item": refreshed,
            }

        try:
            with LegacyRuntime(app.config) as rt:
                session_state = item.get("session_state")
                sess_obj = (
                    UserSession.from_state(session_state)
                    if isinstance(session_state, dict)
                    else UserSession()
                )
                sess_obj = sess_obj.finish_web_login(
                    username=item["username"],
                    password=item["password"],
                    device_id=item["device_id"],
                    mfa_state=item["mfa_state"],
                    gid=item["gid"],
                    phone_code=phone_code,
                    credict_store=rt.cred_store,
                )
                rt.manager.set(item["username"], sess_obj, ttl_seconds=3600, persist=True)
        except Exception as exc:
            message = f"验证码校验失败：{exc}"
            g.db.set_pending_mfa_login_status(
                challenge_id,
                status="FAILED",
                last_message=message,
                phone_code=phone_code,
                code_source=source,
                raw_sms_json=raw_payload,
            )
            return {"ok": False, "message": message, "status": "FAILED", "item": item}

        success_message = {
            "login": "验证码验证成功，已完成登录并保存凭证。",
            "force_refresh_login": "验证码验证成功，已完成强制刷新登录。",
            "booking_login": "验证码验证成功，后台登录已恢复。",
        }.get(str(item.get("purpose") or "").strip(), "验证码验证成功。")
        g.db.set_pending_mfa_login_status(
            challenge_id,
            status="SUCCESS",
            last_message=success_message,
            phone_code=phone_code,
            code_source=source,
            raw_sms_json=raw_payload,
        )
        refreshed = g.db.get_pending_mfa_login(challenge_id) or item
        refreshed["status"] = "SUCCESS"
        refreshed["last_message"] = success_message
        refreshed["phone_code"] = phone_code
        refreshed["code_source"] = source
        return {"ok": True, "message": success_message, "status": "SUCCESS", "item": refreshed}

    @app.before_request
    def _open_db():
        g.db = Database(app.config)
        g.request_start = time.monotonic()

    # ------------------------------------------------------------------
    # Daily Challenge 强制门（服务端权限控制）
    # 必须在 _open_db 之后注册，否则 g.db 不可用（之前 g.db 为 None，
    # _today_challenge_status 抛异常被吞 → gate 静默放行 = 绕过漏洞）。
    # 登录用户当天未完成挑战时，除白名单接口外一律拦截：
    #   - 页面/HTML 请求 → 302 跳转挑战页
    #   - API (X-Requested-With=XMLHttpRequest) → 403 DAILY_CHALLENGE_REQUIRED
    # ------------------------------------------------------------------
    CHALLENGE_EXEMPT_ENDPOINTS = {
        "login",
        "logout",
        "static",
        "health",
        "daily_challenge",
        "daily_challenge_status",
        "daily_challenge_answer",
        "daily_challenge_submit",
        "daily_challenge_skip",
        "daily_challenge_result",
        "daily_challenge_leaderboard",
        "guide",
    }

    def _today_challenge_status():
        """返回 (needs_challenge, question_set_id, attempt_status)。

        attempt_status: completed=已完成, skipped=已跳过, in_progress=答题中, none=未开始。
        completed / skipped 都视为"当天已处理"，门控放行。
        """
        try:
            today = _today_local_str()
            qs = g.db.get_question_set_by_date(today)
            if not qs:
                return True, None, "none"
            qsid = int(qs["id"])
            attempt = g.db.get_attempt(session.get("user_key"), qsid)
            st = str(attempt.get("status") or "") if attempt else ""
            if st in {"completed", "skipped"}:
                return False, qsid, st
            return True, qsid, (
                "in_progress" if attempt else "none"
            )
        except Exception:
            # 防御：查询失败时不拦截（避免因异常把用户挡在门外），
            # 但确保 g.db 已由 _open_db 初始化（本函数在其后注册）。
            return False, None, "none"

    @app.before_request
    def _protect_daily_challenge():
        if request.endpoint in CHALLENGE_EXEMPT_ENDPOINTS:
            return None
        user_key = session.get("user_key")
        if not user_key:
            return None
        if session.get("is_admin"):
            # 管理员默认不强制挑战（避免影响管理操作）
            return None
        if _is_ajax_request():
            needs, _qsid, _ast = _today_challenge_status()
            if needs:
                return (
                    jsonify(
                        {
                            "ok": False,
                            "error": "DAILY_CHALLENGE_REQUIRED",
                            "message": "请先完成今日思维挑战。",
                        }
                    ),
                    403,
                )
            return None
        needs, _qsid, _ast = _today_challenge_status()
        if needs:
            return redirect(url_for("daily_challenge"))
        return None

    @app.after_request
    def _log_request(resp):
        """记录 HTTP 访问日志到 access.log（不记录 /static 与 /health 以避免刷屏）。"""
        try:
            start = getattr(g, "request_start", None)
            duration_ms = (
                round((time.monotonic() - start) * 1000, 1) if start else 0.0
            )
            if request.path.startswith(("/static/", "/health")):
                return resp
            remote = request.headers.get(
                "X-Forwarded-For", request.remote_addr or "-"
            )
            ua = request.user_agent
            ua_str = ua.string[:60] if ua and ua.string else "-"
            logging.getLogger("access").info(
                "%s %s -> %d %.1fms from %s ua=%s",
                request.method,
                request.path,
                resp.status_code,
                duration_ms,
                remote,
                ua_str,
            )
        except Exception:
            pass  # 访问日志失败绝不影响业务
        return resp

    @app.teardown_request
    def _close_db(exc):
        db = g.pop("db", None)
        if db:
            db.close()

    @app.context_processor
    def inject_globals():
        pending_mfa_count = 0
        admin_user_messages = []
        pending_feedback_count = 0
        admin_pending_feedback_count = 0
        try:
            if session.get("user_key") and not session.get("is_admin"):
                pending_mfa_count = g.db.count_pending_mfa_logins(session.get("user_key"))
                admin_user_messages = g.db.list_active_admin_messages_for_user(
                    session.get("user_key"), limit=5
                )
                pending_feedback_count = len(
                    g.db.list_pending_feedback_for_user(session.get("user_key"), limit=10)
                )
            elif session.get("is_admin"):
                admin_pending_feedback_count = g.db.count_unreplied_feedback()
        except Exception:
            pending_mfa_count = 0
            admin_user_messages = []
            pending_feedback_count = 0
            admin_pending_feedback_count = 0
        return {
            "current_user_key": session.get("user_key"),
            "is_admin": session.get("is_admin", False),
            "today_str": date.today().isoformat(),
            "admin_username": app.config["ADMIN_USERNAME"],
            "ai_enabled": app.extensions.get("ai_enabled", False),
            "ai_disabled_reason": app.extensions.get("ai_disabled_reason", ""),
            "pending_mfa_count": pending_mfa_count,
            "admin_user_messages": admin_user_messages,
            "pending_feedback_count": pending_feedback_count,
            "admin_pending_feedback_count": admin_pending_feedback_count,
            "csrf_token": _generate_csrf_token(),
        }

    def login_required(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not session.get("user_key"):
                flash("请先登录。", "warning")
                return redirect(url_for("login", next=request.path))
            return fn(*args, **kwargs)

        return wrapper

    def admin_required(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not session.get("is_admin"):
                abort(403)
            return fn(*args, **kwargs)

        return wrapper

    @app.post("/admin/users/<username>/delete")
    @admin_required
    def admin_delete_user(username: str):
        # 防止误删管理员自己
        if username == app.config["ADMIN_USERNAME"]:
            flash("不能删除管理员账号。", "danger")
            return redirect(url_for("admin_dashboard"))

        # 先把这个用户还挂在调度器里的任务全部移除
        rows = g.db.list_booking_jobs(username)
        for row in rows:
            status = str(row.get("status") or "")
            job_id = int(row["job_id"])
            if status not in ["DONE", "FAILED", "CANCELLED"]:
                job_manager.cancel_booking_pair(job_id)

        result = g.db.delete_user_cascade(username)

        flash(
            f"用户 {username} 已删除："
            f"凭证 {result['creds']} 条，"
            f"会话 {result['sessions']} 条，"
            f"收藏 {result['favorites']} 条，"
            f"任务 {result['jobs']} 条，"
            f"日志 {result['logs']} 条，"
            f"允许名单 {result['allowlist']} 条，"
            f"留言 {result['admin_messages']} 条。",
            "success",
        )
        return redirect(url_for("admin_dashboard"))

    @app.post("/admin/users/<username>/impersonate")
    @admin_required
    def admin_impersonate_user(username: str):
        # 不允许代入管理员自己
        if username == app.config["ADMIN_USERNAME"]:
            flash("管理员账号无需代入登录。", "warning")
            return redirect(url_for("admin_dashboard"))

        # 用户必须存在于本站允许名单中
        if not g.db.is_allowed_user(username):
            flash(f"用户 {username} 不在允许登录名单中。", "danger")
            return redirect(url_for("admin_dashboard"))

        # 保存当前管理员身份，用于稍后返回
        session["impersonator_admin"] = session.get("user_key")
        session["impersonator_is_admin"] = True

        # 切换为普通用户视角
        session["user_key"] = username
        session["is_admin"] = False
        session["acting_as_user"] = True

        flash(f"已切换到用户 {username} 的视角。", "success")
        return redirect(url_for("home"))

    @app.post("/admin/return")
    @login_required
    def return_to_admin():
        admin_name = session.get("impersonator_admin")
        if not admin_name:
            flash("当前不是代入用户状态。", "warning")
            return redirect(url_for("home"))

        session["user_key"] = admin_name
        session["is_admin"] = True

        session.pop("acting_as_user", None)
        session.pop("impersonator_admin", None)
        session.pop("impersonator_is_admin", None)

        flash("已返回管理员账号。", "success")
        return redirect(url_for("admin_dashboard"))

    @app.post("/user/messages/<int:message_id>/read")
    @login_required
    def mark_admin_message_read(message_id: int):
        if session.get("is_admin"):
            flash("管理员账号没有用户留言需要确认。", "warning")
            return redirect(url_for("admin_dashboard"))
        if session.get("acting_as_user"):
            flash("当前是管理员代入用户视角，不能替用户确认留言。", "warning")
            return redirect(_safe_redirect_target(request.referrer) or url_for("home"))

        ok = g.db.mark_admin_user_message_read(message_id, session.get("user_key"))
        flash("留言已确认。" if ok else "这条留言已经处理或不存在。", "success" if ok else "warning")
        return redirect(_safe_redirect_target(request.referrer) or url_for("home"))

    # ---------------------------
    # 用户工单：用户 → 管理员（反馈 / 建议 / 问题）
    # ---------------------------
    @app.get("/user/feedback")
    @login_required
    def user_feedback_list():
        if session.get("is_admin"):
            return redirect(url_for("admin_feedback"))
        user_key = session.get("user_key")
        items = g.db.list_user_feedback_for_user(user_key)
        return render_template(
            "user_feedback.html",
            items=items,
            feedback_categories=_FEEDBACK_CATEGORIES,
            status_labels=_FEEDBACK_STATUS_LABELS,
        )

    @app.post("/user/feedback")
    @login_required
    def user_feedback_create():
        if session.get("is_admin"):
            return redirect(url_for("admin_feedback"))
        if session.get("acting_as_user"):
            flash("当前是管理员代入用户视角，不能替用户提交工单。", "warning")
            return redirect(url_for("user_feedback_list"))
        user_key = session.get("user_key")
        title = (request.form.get("title") or "").strip()
        body = (request.form.get("body") or "").strip()
        category = _normalize_feedback_category(request.form.get("category") or "")
        if not body:
            flash("请填写反馈内容。", "danger")
            return redirect(url_for("user_feedback_list"))
        feedback_id = g.db.create_user_feedback(
            user_key=user_key,
            title=title,
            body=body,
            category=category,
        )
        flash("反馈已提交，管理员会尽快处理。", "success")
        return redirect(url_for("user_feedback_detail", feedback_id=feedback_id))

    @app.get("/user/feedback/<int:feedback_id>")
    @login_required
    def user_feedback_detail(feedback_id: int):
        if session.get("is_admin"):
            return redirect(url_for("admin_feedback"))
        user_key = session.get("user_key")
        items = g.db.list_user_feedback_for_user(user_key)
        item = next((it for it in items if int(it.get("feedback_id") or 0) == feedback_id), None)
        if not item:
            abort(404)
        return render_template(
            "user_feedback_detail.html",
            item=item,
            status_labels=_FEEDBACK_STATUS_LABELS,
        )

    @app.post("/user/feedback/<int:feedback_id>/close")
    @login_required
    def user_feedback_close(feedback_id: int):
        if session.get("is_admin"):
            return redirect(url_for("admin_feedback"))
        if session.get("acting_as_user"):
            flash("当前是管理员代入用户视角，不能操作工单。", "warning")
            return redirect(url_for("user_feedback_list"))
        user_key = session.get("user_key")
        items = g.db.list_user_feedback_for_user(user_key)
        item = next((it for it in items if int(it.get("feedback_id") or 0) == feedback_id), None)
        if not item:
            abort(404)
        g.db.close_user_feedback(feedback_id)
        flash("工单已关闭。", "success")
        return redirect(url_for("user_feedback_detail", feedback_id=feedback_id))

    @app.get("/health")
    def health():
        return {"ok": True, "time": datetime.now().isoformat(timespec="seconds")}

    # ------------------------------------------------------------------
    # Daily Challenge 路由
    # ------------------------------------------------------------------
    @app.get("/daily-challenge")
    @login_required
    def daily_challenge():
        """挑战主页面（全屏）。若今天已完成则跳回主页。"""
        if session.get("is_admin"):
            return redirect(url_for("home"))
        today = _today_local_str()
        qs = _get_or_fallback_question_set()
        attempt = g.db.get_attempt(session["user_key"], int(qs["id"]))
        st = str(attempt.get("status") or "") if attempt else ""
        if st == "completed":
            return redirect(url_for("daily_challenge_result"))
        if st == "skipped":
            # 已跳过：渲染只读挑战页（不可作答，展示题目/答案/排行榜 + 已跳过提示）
            return render_template(
                "daily_challenge.html",
                date_str=today,
                question_set=qs,
                attempt=attempt,
                title=qs.get("title") or f"{today} 每日思维挑战",
                skipped_view=True,
            )
        return render_template(
            "daily_challenge.html",
            date_str=today,
            question_set=qs,
            attempt=attempt,
            title=qs.get("title") or f"{today} 每日思维挑战",
            skipped_view=False,
        )

    @app.get("/api/daily-challenge/status")
    @login_required
    def daily_challenge_status():
        today = _today_local_str()
        qs = g.db.get_question_set_by_date(today)
        qsid = int(qs["id"]) if qs else None
        attempt = g.db.get_attempt(session["user_key"], qsid) if qsid else None
        status = "completed" if attempt and str(attempt.get("status") or "") == "completed" else (
            "in_progress" if attempt else "none"
        )
        return jsonify(
            {
                "ok": True,
                "date": today,
                "needs_challenge": status != "completed",
                "question_set_id": qsid,
                "attempt_status": status,
            }
        )

    @app.post("/api/daily-challenge/answer")
    @login_required
    def daily_challenge_answer():
        """保存答题进度（草稿），供刷新恢复。幂等。"""
        payload = request.get_json(silent=True) or {}
        today = _today_local_str()
        qs = _get_or_fallback_question_set()
        qsid = int(qs["id"])
        attempt = g.db.get_attempt(session["user_key"], qsid)
        if not attempt:
            attempt_id = g.db.create_attempt(user_key=session["user_key"], question_set_id=qsid)
        else:
            attempt_id = int(attempt["id"])
        if attempt and str(attempt.get("status") or "") == "completed":
            return jsonify({"ok": False, "message": "今日挑战已完成，不能修改答案。"}), 400

        answers = payload.get("answers") or {}
        current_question = int(payload.get("current_question") or 0)
        # 只保存字符串/数组等可序列化数据
        sanitized: Dict[str, Any] = {}
        for k, v in answers.items():
            if isinstance(v, (str, int, float, list)):
                sanitized[str(k)] = v
        g.db.save_attempt_answers(attempt_id, sanitized, current_question)
        return jsonify({"ok": True, "attempt_id": attempt_id})

    @app.post("/api/daily-challenge/submit")
    @login_required
    def daily_challenge_submit():
        """正式提交 4 题答案并评分。幂等：重复提交返回已有结果。"""
        payload = request.get_json(silent=True) or {}
        today = _today_local_str()
        qs = _get_or_fallback_question_set()
        qsid = int(qs["id"])
        attempt = g.db.get_attempt(session["user_key"], qsid)
        if not attempt:
            attempt_id = g.db.create_attempt(user_key=session["user_key"], question_set_id=qsid)
            attempt = g.db.get_attempt(session["user_key"], qsid)
        else:
            attempt_id = int(attempt["id"])

        # 幂等：已完成直接返回结果
        if str(attempt.get("status") or "") == "completed":
            return jsonify(
                {
                    "ok": True,
                    "already_submitted": True,
                    "total_score": attempt.get("total_score"),
                    "attempt_id": attempt_id,
                }
            )

        answers = payload.get("answers") or {}
        # 从草稿合并（提交时以请求为准，缺失的从草稿补）
        saved = attempt.get("answers") or {}
        saved_inner = saved.get("answers") if isinstance(saved, dict) else {}
        merged: Dict[str, Any] = {}
        if isinstance(saved_inner, dict):
            merged.update(saved_inner)
        for k, v in (answers or {}).items():
            if isinstance(v, (str, int, float, list)):
                merged[str(k)] = v

        # 校验 4 题都有答案
        questions = qs.get("questions") or []
        missing = [str(q.get("id")) for q in questions if str(merged.get(str(q.get("id"))) or "").strip() == ""]
        if missing:
            return jsonify({"ok": False, "message": f"还有未作答的题目: {missing}"}), 400

        # 开始评分（状态置 grading）
        g.db._execute(
            "UPDATE daily_challenge_attempt SET status='grading' WHERE id=%s",
            (attempt_id,),
        )
        try:
            grading, total = grade_all(
                current_app.extensions["ai_client"],
                question_set=qs,
                answers=merged,
            )
        except ChallengeError as exc:
            g.db._execute(
                "UPDATE daily_challenge_attempt SET status='in_progress' WHERE id=%s",
                (attempt_id,),
            )
            return jsonify({"ok": False, "message": f"评分失败，请重试: {exc}"}), 502

        # 计算时长
        started_at = attempt.get("started_at")
        duration_seconds = 0
        try:
            from datetime import datetime as _dt
            if started_at:
                started_dt = _dt.fromisoformat(str(started_at).replace("Z", "+00:00"))
                now_dt = _dt.now()
                duration_seconds = max(0, int((now_dt - started_dt).total_seconds()))
        except Exception:
            duration_seconds = 0

        g.db.complete_attempt(
            attempt_id=attempt_id,
            grading=grading,
            total_score=int(total),
            duration_seconds=duration_seconds,
            grading_model="ds4.1f-1017",
            grading_raw_json=grading,
        )
        return jsonify(
            {
                "ok": True,
                "attempt_id": attempt_id,
                "total_score": int(total),
                "duration_seconds": duration_seconds,
            }
        )

    @app.get("/api/daily-challenge/result")
    @login_required
    def daily_challenge_result_api():
        today = _today_local_str()
        qs = g.db.get_question_set_by_date(today)
        if not qs:
            return jsonify({"ok": False, "message": "今日挑战尚未生成"}), 404
        attempt = g.db.get_attempt(session["user_key"], int(qs["id"]))
        if not attempt or str(attempt.get("status") or "") != "completed":
            return jsonify({"ok": False, "message": "尚未完成挑战"}), 400
        return jsonify(
            {
                "ok": True,
                "attempt": {
                    "total_score": attempt.get("total_score"),
                    "duration_seconds": attempt.get("duration_seconds"),
                    "submitted_at": str(attempt.get("submitted_at") or ""),
                },
                "grading": attempt.get("grading"),
            }
        )

    @app.post("/api/daily-challenge/skip")
    @login_required
    def daily_challenge_skip():
        """跳过当天挑战。计 0 分入榜，门控放行。"""
        today = _today_local_str()
        qs = g.db.get_question_set_by_date(today)
        if not qs:
            # 题包都没有时无需跳过，直接放行（返回 skipped 语义）
            return jsonify({"ok": True, "skipped": True, "question_set_id": None})
        qsid = int(qs["id"])
        attempt_id = g.db.skip_attempt(session["user_key"], qsid)
        return jsonify(
            {
                "ok": True,
                "skipped": True,
                "attempt_id": attempt_id,
                "question_set_id": qsid,
            }
        )

    @app.get("/api/daily-challenge/leaderboard")
    @login_required
    def daily_challenge_leaderboard():
        today = _today_local_str()
        qs = g.db.get_question_set_by_date(today)
        if not qs:
            return jsonify({"ok": True, "rows": []})
        rows = g.db.get_leaderboard(int(qs["id"]), limit=50)
        # 计算当前用户排名
        user_key = session.get("user_key")
        rank = None
        for i, r in enumerate(rows):
            if r.get("user_key") == user_key:
                rank = i + 1
                break
        return jsonify({"ok": True, "rows": rows, "current_user_rank": rank})

    @app.get("/daily-challenge/result")
    @login_required
    def daily_challenge_result():
        today = _today_local_str()
        qs = g.db.get_question_set_by_date(today)
        if not qs:
            return redirect(url_for("daily_challenge"))
        attempt = g.db.get_attempt(session["user_key"], int(qs["id"]))
        if not attempt or str(attempt.get("status") or "") != "completed":
            return redirect(url_for("daily_challenge"))
        return render_template(
            "daily_challenge_result.html",
            date_str=today,
            attempt=attempt,
            question_set=qs,
        )

    @app.get("/guide")
    def guide():
        return render_template("guide.html")

    @app.post("/account/force-refresh-login")
    @login_required
    def force_refresh_login():
        _cleanup_pending_mfa()
        referrer = _safe_redirect_target(request.referrer) or url_for("home")

        if session.get("is_admin"):
            message = "管理员账号不支持强制刷新登录。"
            if _is_ajax_request():
                return jsonify({"ok": False, "message": message}), 400
            flash(message, "warning")
            return redirect(_safe_redirect_target(request.referrer) or url_for("admin_dashboard"))

        user_key = session["user_key"]

        try:
            user = g.db.load_user_cred(user_key)
            if not user:
                raise RuntimeError(
                    "当前用户缺少已保存的登录凭证，请重新在登录页完成一次登录。"
                )

            password = user.get("password") or ""
            device_id = user.get("device_id") or ""
            if not password or not device_id:
                raise RuntimeError(
                    "当前用户登录凭证不完整，请重新在登录页完成一次登录。"
                )

            # 清掉持久化 session，避免直接 restore 旧会话
            g.db.delete_user_session_cache(user_key)

            with LegacyRuntime(app.config) as rt:
                sess_obj = UserSession()

                try:
                    step1 = sess_obj.begin_web_login(user_key, password, device_id)

                    sess_obj = sess_obj._do_login_request(
                        username=user_key,
                        password=password,
                        device_id=device_id,
                        mfa_state=step1["mfa_state"],
                        credict_store=rt.cred_store,
                    )
                    rt.manager.set(user_key, sess_obj, ttl_seconds=3600, persist=True)

                    message = "已强制刷新登录成功。"
                    if _is_ajax_request():
                        return jsonify(
                            {"ok": True, "mfa_required": False, "message": message}
                        )
                    flash(message, "success")
                    return redirect(referrer)

                except MFARequiredError as e:
                    challenge = _new_mfa_challenge(
                        purpose="force_refresh_login",
                        username=user_key,
                        password=password,
                        device_id=e.device_id,
                        mfa_state=e.mfa_state,
                        gid=e.gid,
                        phone=e.phone,
                        next_url=referrer,
                        session_state=sess_obj.export_state(),
                    )
                    challenge_id = challenge["challenge_id"]

                    message = "该账号需要手机验证码，请输入验证码继续完成强制刷新登录。"

                    if _is_ajax_request():
                        return jsonify(
                            {
                                "ok": False,
                                "mfa_required": True,
                                "message": message,
                                "challenge_id": challenge_id,
                                "masked_phone": e.phone,
                                "username": user_key,
                                "status_url": challenge["status_url"],
                            }
                        )

                    flash(message, "warning")
                    return render_template(
                        "login.html",
                        mfa_required=True,
                        challenge_id=challenge_id,
                        masked_phone=e.phone,
                        username=user_key,
                        mfa_status_url=challenge["mfa_status_url"],
                    )

        except Exception as e:
            message = f"强制刷新登录失败：{e}"
            if _is_ajax_request():
                return jsonify({"ok": False, "message": message}), 400
            flash(message, "danger")
            return redirect(referrer)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            _cleanup_pending_mfa()

            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""

            if not username or not password:
                flash("请输入账号和密码。", "danger")
                return render_template("login.html")

            if (
                username == app.config["ADMIN_USERNAME"]
                and password == app.config["ADMIN_PASSWORD"]
            ):
                session.clear()
                session["user_key"] = username
                session["is_admin"] = True
                flash("管理员登录成功。", "success")
                return redirect(url_for("admin_dashboard"))

            if not g.db.is_allowed_user(username):
                flash("该用户未被管理员加入允许登录名单。", "danger")
                return render_template("login.html")

            next_url = _safe_redirect_target(
                request.args.get("next") or request.form.get("next")
            )

            user = g.db.load_user_cred(username)

            # 已存在 user_cred：保持你当前逻辑
            if user:
                if password != (user.get("password") or ""):
                    flash("账号或密码错误。", "danger")
                    return render_template("login.html")

                session.clear()
                session["user_key"] = username
                session["is_admin"] = False

                try:
                    _ensure_venue_catalog(username)
                except Exception:
                    pass

                flash("登录成功。", "success")
                # 每日挑战：登录后若今天未完成则先进入挑战
                if not session.get("is_admin"):
                    try:
                        needs, _qsid, _ast = _today_challenge_status()
                        if needs:
                            return redirect(url_for("daily_challenge"))
                    except Exception:
                        pass
                return redirect(next_url or url_for("home"))

            # 不存在 user_cred：首次网页登录建档
            device_id = gen_device_id()
            try:
                with LegacyRuntime(app.config) as rt:
                    sess_obj = UserSession()
                    step1 = sess_obj.begin_web_login(username, password, device_id)

                    # 不需要验证码，直接完成登录
                    sess_obj = sess_obj._do_login_request(
                        username=username,
                        password=password,
                        device_id=device_id,
                        mfa_state=step1["mfa_state"],
                        credict_store=rt.cred_store,
                    )
                    rt.manager.set(username, sess_obj, ttl_seconds=3600, persist=True)

                session.clear()
                session["user_key"] = username
                session["is_admin"] = False

                try:
                    _ensure_venue_catalog(username)
                except Exception:
                    pass

                flash("首次登录成功，已保存登录凭证。", "success")
                # 每日挑战：登录后先进入挑战
                if not session.get("is_admin"):
                    try:
                        needs, _qsid, _ast = _today_challenge_status()
                        if needs:
                            return redirect(url_for("daily_challenge"))
                    except Exception:
                        pass
                return redirect(next_url or url_for("home"))

            except MFARequiredError as e:
                challenge = _new_mfa_challenge(
                    purpose="login",
                    username=username,
                    password=password,
                    device_id=e.device_id,
                    mfa_state=e.mfa_state,
                    gid=e.gid,
                    phone=e.phone,
                    next_url=next_url,
                    session_state=sess_obj.export_state(),
                )
                challenge_id = challenge["challenge_id"]
                flash("该账号需要手机验证码，请输入验证码继续登录。", "warning")
                return render_template(
                    "login.html",
                    mfa_required=True,
                    challenge_id=challenge_id,
                    masked_phone=e.phone,
                    username=username,
                    mfa_status_url=challenge["mfa_status_url"],
                )

            except Exception as e:
                flash(f"首次登录失败：{e}", "danger")
                return render_template("login.html")

        return render_template("login.html")

    @app.post("/login/mfa")
    def login_mfa():
        _cleanup_pending_mfa()

        challenge_id = (request.form.get("challenge_id") or "").strip()
        phone_code = (request.form.get("phone_code") or "").strip()

        if not challenge_id or not phone_code:
            flash("请输入验证码。", "danger")
            return redirect(url_for("login"))

        item = g.db.get_pending_mfa_login(challenge_id)
        if not item or item.get("purpose") != "login":
            flash("验证码会话不存在或已过期，请重新登录。", "danger")
            return redirect(url_for("login"))

        result = _complete_pending_mfa_challenge(
            challenge_id,
            phone_code,
            source="manual",
            raw_payload={"source": "manual_form", "route": "login_mfa"},
        )
        if result.get("ok"):
            session.clear()
            session["user_key"] = item["username"]
            session["is_admin"] = False
            flash(str(result.get("message") or "验证码验证成功，已完成登录并保存凭证。"), "success")
            return redirect(item.get("next_url") or url_for("home"))

        flash(str(result.get("message") or "验证码校验失败"), "danger")
        return render_template(
            "login.html",
            mfa_required=True,
            challenge_id=challenge_id,
            masked_phone=item.get("phone"),
            username=item.get("username"),
            mfa_status_url=url_for("pending_mfa_status", challenge_id=challenge_id),
        )

    @app.post("/account/force-refresh-login/mfa")
    @login_required
    def force_refresh_login_mfa():
        _cleanup_pending_mfa()

        challenge_id = (request.form.get("challenge_id") or "").strip()
        phone_code = (request.form.get("phone_code") or "").strip()

        if not challenge_id or not phone_code:
            return jsonify({"ok": False, "message": "请输入验证码。"}), 400

        item = g.db.get_pending_mfa_login(challenge_id)
        if not item or item.get("purpose") != "force_refresh_login":
            return (
                jsonify(
                    {
                        "ok": False,
                        "message": "验证码会话不存在或已过期，请重新点击强制刷新登录。",
                    }
                ),
                400,
            )

        if item.get("username") != session.get("user_key"):
            return (
                jsonify({"ok": False, "message": "当前验证码会话与登录用户不匹配。"}),
                403,
            )

        result = _complete_pending_mfa_challenge(
            challenge_id,
            phone_code,
            source="manual",
            raw_payload={"source": "manual_form", "route": "force_refresh_login_mfa"},
        )
        if result.get("ok"):
            return jsonify({"ok": True, "message": str(result.get("message") or "验证码验证成功，已完成强制刷新登录。")})

        return jsonify({"ok": False, "message": str(result.get("message") or "验证码校验失败")}), 400

    @app.get("/mfa/status/<challenge_id>")
    def pending_mfa_status(challenge_id: str):
        _cleanup_pending_mfa()
        item = g.db.get_pending_mfa_login(challenge_id)
        if not item:
            return jsonify({"ok": False, "status": "EXPIRED", "resolved": False, "message": "验证码会话不存在或已过期"}), 404

        purpose = str(item.get("purpose") or "").strip()
        status = str(item.get("status") or "PENDING").upper()
        message = str(item.get("last_message") or "")
        response = {
            "ok": True,
            "challenge_id": challenge_id,
            "purpose": purpose,
            "status": status,
            "resolved": status == "SUCCESS",
            "message": message,
            "username": item.get("username"),
        }

        # 只有发起挑战的浏览器（持有匹配 nonce）才能在验证码成功后自动完成登录
        is_bound_browser = bool(
            purpose in {"login", "force_refresh_login"}
            and session.get("_mfa_browser_nonce")
            and item.get("browser_nonce")
            and hmac.compare_digest(
                str(session.get("_mfa_browser_nonce")), str(item.get("browser_nonce"))
            )
        )
        if status == "SUCCESS" and purpose == "login":
            if is_bound_browser:
                session.clear()
                session["user_key"] = item["username"]
                session["is_admin"] = False
                response["redirect_url"] = item.get("next_url") or url_for("home")
            else:
                # 非绑定浏览器只能看到已处理完成，不执行自动登录
                response["resolved"] = False
                response["auto_login"] = False
        elif status == "SUCCESS" and purpose == "force_refresh_login":
            response["reload"] = True
        return jsonify(response)

    @app.post("/sms-forwarder/mfa")
    def sms_forwarder_mfa():
        payload = request.get_json(silent=True)
        if payload is None:
            payload = request.form.to_dict(flat=True)
        if not payload:
            payload = {"raw": request.get_data(as_text=True) or ""}

        secret = (app.config.get("SMS_FORWARDER_SECRET") or "").strip()
        provided_secret = (
            request.headers.get("X-SmsForwarder-Secret")
            or request.headers.get("X-SMS-SECRET")
            or request.args.get("token")
            or (payload.get("token") if isinstance(payload, dict) else None)
            or ""
        ).strip()
        # 未配置 SMS_FORWARDER_SECRET 时默认拒绝，避免匿名可触发短信验证码处理
        if not secret:
            app.logger.warning("SMS_FORWARDER_SECRET 未配置，拒绝 SmsForwarder 推送请求。")
            return jsonify({"ok": False, "message": "SmsForwarder 未配置鉴权密钥"}), 403
        if not hmac.compare_digest(provided_secret, secret):
            return jsonify({"ok": False, "message": "unauthorized"}), 403

        message = _extract_sms_message(payload)
        phone_code = str((payload or {}).get("code") or _extract_sms_code(message)).strip()
        if not phone_code:
            return jsonify({"ok": False, "message": "未识别到验证码", "message_text": message}), 400

        challenge_id = str((payload or {}).get("challenge_id") or "").strip()
        username = str((payload or {}).get("username") or "").strip()

        if challenge_id:
            candidates = [g.db.get_pending_mfa_login(challenge_id)]
        else:
            candidates = g.db.list_pending_mfa_logins(username=username or None, include_resolved=False, limit=10)
        candidates = [item for item in (candidates or []) if item]
        if not candidates:
            return jsonify({"ok": True, "matched": 0, "success": 0, "message": "当前没有待处理的短信验证码挑战", "code": phone_code})

        results = []
        success_count = 0
        for item in candidates:
            result = _complete_pending_mfa_challenge(
                str(item.get("challenge_id") or ""),
                phone_code,
                source="smsforwarder",
                raw_payload=payload,
                require_browser_nonce=False,
            )
            results.append(
                {
                    "challenge_id": item.get("challenge_id"),
                    "username": item.get("username"),
                    "purpose": item.get("purpose"),
                    "ok": bool(result.get("ok")),
                    "status": result.get("status"),
                    "message": result.get("message"),
                }
            )
            if result.get("ok"):
                success_count += 1

        return jsonify({
            "ok": True,
            "code": phone_code,
            "matched": len(candidates),
            "success": success_count,
            "results": results,
        })

    @app.get("/mfa/pending")
    @login_required
    def pending_mfa_list():
        if session.get("is_admin"):
            flash("管理员账号当前没有短信验证队列。", "warning")
            return redirect(url_for("admin_dashboard"))
        rows = g.db.list_pending_mfa_logins(username=session.get("user_key"), include_resolved=False, limit=20)
        return render_template("mfa_pending.html", rows=rows)

    @app.post("/mfa/pending/<challenge_id>/submit")
    @login_required
    def pending_mfa_submit(challenge_id: str):
        if session.get("is_admin"):
            abort(403)
        item = g.db.get_pending_mfa_login(challenge_id)
        if not item or item.get("username") != session.get("user_key"):
            abort(404)
        phone_code = (request.form.get("phone_code") or "").strip()
        if not phone_code:
            flash("请输入验证码。", "danger")
            return redirect(url_for("pending_mfa_list"))
        result = _complete_pending_mfa_challenge(
            challenge_id,
            phone_code,
            source="manual",
            raw_payload={"source": "pending_page", "route": "pending_mfa_submit"},
        )
        flash(str(result.get("message") or ("验证码验证成功。" if result.get("ok") else "验证码校验失败。")), "success" if result.get("ok") else "danger")
        return redirect(url_for("pending_mfa_list"))

    @app.post("/mfa/pending/<challenge_id>/delete")
    @login_required
    def pending_mfa_delete(challenge_id: str):
        if session.get("is_admin"):
            abort(403)
        item = g.db.get_pending_mfa_login(challenge_id)
        if not item or item.get("username") != session.get("user_key"):
            abort(404)

        status = str(item.get("status") or "PENDING").upper()
        if status == "SUCCESS":
            flash("该短信验证已经处理成功，不能删除。", "warning")
            return redirect(url_for("pending_mfa_list"))

        g.db.set_pending_mfa_login_status(
            challenge_id,
            status="CANCELLED",
            last_message="用户已在短信验证队列中删除该挑战",
        )
        flash("短信验证卡片已删除。", "success")
        return redirect(url_for("pending_mfa_list"))

    @app.get("/admin/booked-slots")
    @admin_required
    def admin_booked_slots():
        # 仅从本地数据库读取 user_order_sync 与 booking_job；不在该页面触发任何网络同步。
        user_options = g.db.list_users_with_booked_slot_summary()
        user_map = {str(row.get("username") or ""): row for row in user_options}

        raw_day = (request.args.get("day") or date.today().isoformat()).strip()
        try:
            selected_day = date.fromisoformat(raw_day).isoformat()
        except ValueError:
            selected_day = date.today().isoformat()
            flash("日期格式不正确，已自动切换为今天。", "warning")

        # 新版表格视图：不传 users 参数时自动列出"当日有场次"的全部成员。
        # 传了 users（旧链接/手动筛选）则按旧口径只看选中成员。
        selected_users: list[str] = []
        for username in request.args.getlist("users"):
            username = (username or "").strip()
            if username and username in user_map and username not in selected_users:
                selected_users.append(username)

        # 表格视图：URL 未指定 users 时,自动列出"当日有场次"的全部成员。
        # 传了 users（手动筛选/旧链接）则按选中成员口径。
        auto_mode = not selected_users
        day_summary = (
            g.db.list_users_with_slots_on_day(selected_day) if auto_mode else []
        )
        if auto_mode:
            selected_users = [str(r.get("user_key") or "") for r in day_summary]

        booked_rows = []
        task_rows = []
        grouped_rows = []
        if selected_users:
            booked_rows = g.db.list_booked_slots_for_admin(
                user_keys=selected_users,
                target_day=selected_day,
            )
            task_rows = [
                r
                for r in g.db.list_booking_jobs_for_admin(
                    user_keys=selected_users,
                    target_day=selected_day,
                )
                # 与总表口径一致：已取消任务不计入"目标任务"
                if str(r.get("status") or "").upper() != "CANCELLED"
            ]
            grouped_map = {
                username: {
                    "username": username,
                    "note": (user_map.get(username) or {}).get("user_note") or "",
                    "booked_rows": [],
                    "task_rows": [],
                    "booked_count": 0,
                    "task_count": 0,
                }
                for username in selected_users
            }
            for row in booked_rows:
                username = str(row.get("user_key") or "")
                if username not in grouped_map:
                    grouped_map[username] = {
                        "username": username,
                        "note": row.get("user_note") or "",
                        "booked_rows": [],
                        "task_rows": [],
                        "booked_count": 0,
                        "task_count": 0,
                    }
                grouped_map[username]["booked_rows"].append(row)
                grouped_map[username]["booked_count"] += 1

            for row in task_rows:
                username = str(row.get("user_key") or "")
                if username not in grouped_map:
                    grouped_map[username] = {
                        "username": username,
                        "note": row.get("user_note") or "",
                        "booked_rows": [],
                        "task_rows": [],
                        "booked_count": 0,
                        "task_count": 0,
                    }
                grouped_map[username]["task_rows"].append(row)
                grouped_map[username]["task_count"] += 1

            grouped_rows = [grouped_map[username] for username in selected_users]

        attempt_stats = []
        if selected_users:
            try:
                attempt_stats = g.db.list_booked_slot_attempt_stats(
                    user_keys=selected_users,
                    target_day=selected_day,
                )
            except Exception:
                current_app.logger.exception("加载抢场过程统计失败")
                attempt_stats = []
        attempt_map = {str(r.get("user_key") or ""): r for r in attempt_stats}

        return render_template(
            "admin_booked_slots.html",
            user_options=user_options,
            selected_users=selected_users,
            selected_day=selected_day,
            grouped_rows=grouped_rows,
            has_query=bool(selected_users),
            total_count=len(booked_rows),
            total_task_count=len(task_rows),
            attempt_map=attempt_map,
            auto_mode=auto_mode,
            day_summary=day_summary,
        )

    @app.get("/logout")
    def logout():
        session.clear()
        flash("已退出登录。", "success")
        return redirect(url_for("login"))

    @app.get("/")
    @login_required
    def home():
        keyword = (request.args.get("keyword") or "").strip()
        favorites = set(g.db.list_favorite_venue_ids(session["user_key"]))
        venues = [build_venue_card(v) for v in g.db.list_venues(keyword=keyword)]
        for v in venues:
            v["is_favorite"] = v["venue_id"] in favorites
            v["cover_url"] = infer_placeholder_image(v)
        return render_template("home.html", venues=venues, keyword=keyword)

    @app.get("/favorites")
    @login_required
    def favorites():
        venue_rows = [
            build_venue_card(v) for v in g.db.list_favorite_venues(session["user_key"])
        ]
        for v in venue_rows:
            v["is_favorite"] = True
            v["cover_url"] = infer_placeholder_image(v)
        return render_template("favorites.html", venues=venue_rows)

    @app.post("/favorites/toggle/<int:venue_id>")
    @login_required
    def toggle_favorite(venue_id: int):
        is_now_favorite = g.db.toggle_favorite(session["user_key"], venue_id)
        if request.headers.get("X-Requested-With") == "fetch":
            return jsonify({"ok": True, "is_favorite": is_now_favorite})
        return redirect(_safe_redirect_target(request.referrer) or url_for("home"))

    @app.get("/venues/<int:venue_id>")
    @login_required
    def venue_detail(venue_id: int):
        venue = g.db.get_venue(venue_id)
        if not venue:
            abort(404)

        venue_card = build_venue_card(venue)
        venue_card["cover_url"] = infer_placeholder_image(venue_card)
        venue_card["is_favorite"] = venue_id in set(
            g.db.list_favorite_venue_ids(session["user_key"])
        )

        selected_day = (request.args.get("day") or date.today().isoformat()).strip()
        trigger_fetch = (request.args.get("fetch") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

        matrix = get_slot_matrix(g.db, venue_id=venue_id, day=selected_day)

        if trigger_fetch:
            result = request_slots_for_day(
                db=g.db,
                venue_id=venue_id,
                day=selected_day,
                user_key=session["user_key"],
                force_refresh=True,
                strict_network=True,
            )
            flash(result["message"], "success" if result["ok"] else "warning")

            # 不管成功失败，都重新从数据库读一次矩阵
            # 成功的话会显示新数据；失败的话仍显示数据库已有缓存
            matrix = get_slot_matrix(g.db, venue_id=venue_id, day=selected_day)

        # Read-only global history; recommendation failures must not block booking.
        recommendations = get_venue_recommendations(g.db, venue_id)
        # Keep booking labels untouched, while matching canonical history keys.
        slots = dict(recommendations.get("slots", {}))
        for label in matrix.get("time_labels", []):
            canonical = normalize_time_no(label)
            if canonical in slots:
                slots[label] = slots[canonical]
        matrix["recommendations"] = {**recommendations, "slots": slots}

        available_days = get_distinct_days_for_venue(g.db, venue_id)
        if (
            selected_day
            and selected_day not in available_days
            and matrix.get("has_data")
        ):
            available_days = sorted(set([*available_days, selected_day]))

        open_day = None
        if venue_card.get("advanceday") is not None:
            open_day = compute_booking_open_day(
                selected_day, int(venue_card["advanceday"])
            )

        return render_template(
            "venue_detail.html",
            venue=venue_card,
            selected_day=selected_day,
            available_days=available_days,
            matrix=matrix,
            open_day=open_day,
            state_legend=[
                {"label": "可预约", "color": "green"},
                {"label": "某用户预约中", "color": "gold"},
                {"label": "已被预定", "color": "yellow"},
                {"label": "不可预约", "color": "red"},
            ],
        )

    @app.get("/venues/<int:venue_id>/book")
    @login_required
    def book_form(venue_id: int):
        venue = g.db.get_venue(venue_id)
        if not venue:
            abort(404)

        target_day = (request.args.get("day") or date.today().isoformat()).strip()
        return redirect(
            url_for(
                "venue_detail",
                venue_id=venue_id,
                day=target_day,
            )
        )

    @app.post("/tasks/<int:job_id>/delete")
    @login_required
    def delete_task(job_id: int):
        row = g.db.get_booking_job(job_id)
        if not row:
            abort(404)

        if not session.get("is_admin") and row["user_key"] != session["user_key"]:
            abort(403)

        # 如果任务还在调度/执行中，先移除调度器里的任务
        if row["status"] not in ["DONE", "FAILED", "CANCELLED"]:
            job_manager.cancel_booking_pair(job_id)

        # 软删除：任务和日志归档到 booking_job_archive / booking_job_log_archive
        # （保留完整数据供分析），再从主表移除。已归档数据可在管理后台查看。
        g.db.delete_booking_job(
            job_id,
            delete_logs=True,
            archive=True,
        )

        flash("任务已删除（已归档，数据保留供分析）。", "success")
        return redirect(url_for("tasks"))

    @app.post("/venues/<int:venue_id>/book")
    @login_required
    def create_booking_job(venue_id: int):
        venue = g.db.get_venue(venue_id)
        if not venue:
            abort(404)

        is_json = request.is_json
        source = request.get_json(silent=True) if is_json else request.form
        source = source or {}

        def _text(key: str) -> str:
            value = source.get(key)
            return "" if value is None else str(value).strip()

        target_day = _text("target_day")
        time_no = _text("time_no")
        field_id = _text("field_id") or None
        display_name = _text("display_name") or None
        code_name = _text("code_name") or None
        num_raw = _text("num")
        field_priority_raw = _text("field_priority")
        field_priority_only = bool(source.get("field_priority_only"))
        field_ids = source.get("field_ids") or []
        if isinstance(field_ids, str):
            field_ids = [value.strip() for value in field_ids.split(",") if value.strip()]
        elif not isinstance(field_ids, list):
            field_ids = []
        candidate_time_groups_raw = source.get("candidate_time_groups")
        candidate_time_groups: List[Dict[str, Any]] = []
        if isinstance(candidate_time_groups_raw, list):
            for group in candidate_time_groups_raw:
                if not isinstance(group, dict):
                    continue
                group_time = str(group.get("time_no") or "").strip()
                group_ids = group.get("field_ids") or []
                if isinstance(group_ids, str):
                    group_ids = [
                        value.strip()
                        for value in group_ids.split(",")
                        if value.strip()
                    ]
                elif not isinstance(group_ids, list):
                    group_ids = []
                group_ids = [str(value).strip() for value in group_ids if str(value).strip()]
                if group_time and group_ids:
                    candidate_time_groups.append(
                        {"time_no": group_time, "field_ids": group_ids}
                    )
        if candidate_time_groups:
            time_no = candidate_time_groups[0]["time_no"]
        if not field_priority_raw and not is_json:
            selected_nums = []
            for value in request.form.getlist("selected_num"):
                value = str(value).strip()
                if value and value not in selected_nums:
                    selected_nums.append(value)
            field_priority_raw = ",".join(selected_nums)
        num_value = None
        if num_raw:
            try:
                num_value = int(num_raw)
            except ValueError:
                message = "锁定 num 必须填写纯数字，例如 3。不要填写“3号场”或多个编号。"
                if is_json:
                    return jsonify({"ok": False, "message": message}), 400
                flash(message, "danger")
                return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))
        force_relogin = bool(source.get("force_relogin")) if is_json else request.form.get("force_relogin") == "on"
        parallel_submitters = 3 if str(source.get("parallel_submitters") or "") == "3" else 1
        note = _text("note")
        if candidate_time_groups:
            field_id = None
            display_name = None
            code_name = None
            num_value = None

        # Enhanced parameter validation (early rejection of invalid requests)
        if not target_day or not time_no:
            message = "target_day 和 time_no 不能为空。"
            if is_json:
                return jsonify({"ok": False, "message": message}), 400
            flash(message, "danger")
            return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))

        # Validate date format and range
        try:
            from datetime import datetime as dt_parser, timedelta as td
            target_date = dt_parser.strptime(target_day, "%Y-%m-%d").date()
            today = date.today()
            if target_date < today:
                message = f"目标日期不能早于今天（{today.isoformat()}）。"
                if is_json:
                    return jsonify({"ok": False, "message": message}), 400
                flash(message, "danger")
                return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))
        except (ValueError, TypeError):
            message = f"日期格式错误：期望 YYYY-MM-DD 格式，实际收到 '{target_day}'。"
            if is_json:
                return jsonify({"ok": False, "message": message}), 400
            flash(message, "danger")
            return redirect(url_for("venue_detail", venue_id=venue_id))

        # Validate time slot format
        import re
        if not re.match(r'^\d{1,2}:\d{2}-\d{1,2}:\d{2}$', str(time_no)):
            message = f"时段格式错误：期望 HH:MM-HH:MM 格式，实际收到 '{time_no}'。"
            if is_json:
                return jsonify({"ok": False, "message": message}), 400
            flash(message, "danger")
            return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))

        advanceday = venue.get("advanceday")
        if advanceday is None:
            flash("该场馆 advanceday 为空，无法自动计算开放日。", "danger")
            return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))

        # Validate target date is within booking window
        from datetime import timedelta as td
        max_advance = int(advanceday) + 1
        if target_date > today + td(days=max_advance):
            message = f"目标日期超出预约范围：最多提前 {max_advance} 天预约（至 {(today + td(days=max_advance)).isoformat()}）。"
            if is_json:
                return jsonify({"ok": False, "message": message}), 400
            flash(message, "danger")
            return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))

        open_day = compute_booking_open_day(target_day, int(advanceday))
        prepare_at = compute_nearest_prepare_datetime(app.config["TZ_NAME"])
        booking_at = compute_booking_run_datetime(
            open_day,
            boot_lead_seconds=float(app.config.get("BOOKING_BOOT_LEAD_SECONDS", 45.0)),
        )

        payload = {
            "user_key": session["user_key"],
            "court_id": venue_id,
            "target_day": target_day,
            "time_no": time_no,
            "advance_day": int(advanceday),
            "field_id": field_id,
            "display_name": display_name,
            "code_name": code_name,
            "num": num_value,
            "field_priority": field_priority_raw,
            "field_priority_only": field_priority_only,
            "field_ids": field_ids,
            "candidate_time_groups": candidate_time_groups,
            "task_kind": str(source.get("task_kind") or (
                "candidate" if len(field_ids) > 1 else "single"
            )),
            "candidate_task_id": str(source.get("candidate_task_id") or ""),
            "force_relogin": force_relogin,
            "parallel_submitters": parallel_submitters,
            "note": note,
        }
        if session.get("impersonator_admin"):
            payload["created_by_admin"] = session.get("impersonator_admin")
            payload["admin_created"] = True

        duplicate_lock_name = g.db.booking_create_lock_name(
            user_key=session["user_key"],
            venue_id=venue_id,
            target_day=target_day,
            time_no=time_no,
            selector=payload,
        )
        lock_acquired = g.db.acquire_named_lock(duplicate_lock_name, timeout_seconds=2)
        if not lock_acquired:
            message = "相同预约任务正在创建中，请稍后刷新任务列表确认结果。"
            if is_json:
                return jsonify({"ok": False, "message": message}), 409
            flash(message, "warning")
            return redirect(url_for("tasks"))

        try:
            duplicate = g.db.find_active_duplicate_booking_job(
                user_key=session["user_key"],
                venue_id=venue_id,
                target_day=target_day,
                time_no=time_no,
                selector=payload,
            )
            if duplicate:
                flash(
                    f"已存在相同的活跃预约任务 #{duplicate['id']}，本次没有重复创建。",
                    "warning",
                )
                return redirect(url_for("task_detail", job_id=int(duplicate["id"])))

            try:
                slot_prepare_result = request_slots_for_day(
                    db=g.db,
                    venue_id=venue_id,
                    day=target_day,
                    user_key=session["user_key"],
                    force_refresh=False,
                    strict_network=False,
                    retry_window_seconds=12,
                    min_interval=2.0,
                    max_interval=2.0,
                )
            except Exception as exc:
                current_app.logger.exception("创建任务时准备场次失败")
                slot_prepare_result = {
                    "ok": False,
                    "count": 0,
                    "message": "创建任务时准备场次失败，请查看服务端日志。",
                }

            try:
                if hasattr(job_manager.bridge, "summarize_cached_booking_candidates"):
                    candidate_summary = job_manager.bridge.summarize_cached_booking_candidates(payload)
                else:
                    candidate_summary = {
                        "ok": False,
                        "count": 0,
                        "message": "当前 bridge 不支持数据库候选场次校验",
                    }
            except Exception as exc:
                current_app.logger.exception("创建任务时校验数据库候选场次失败")
                candidate_summary = {
                    "ok": False,
                    "count": 0,
                    "message": "校验数据库候选场次失败，请查看服务端日志。",
                }

            if not candidate_summary.get("ok"):
                message = (
                    "创建任务失败：没有在数据库中找到该目标日期、场馆和时段的候选场次。"
                    "抢场阶段不会再联网拉取场次，请先在 08:40–21:40 点击“获取当前日期”或稍后重新创建任务。"
                    f"本次场次准备结果：{slot_prepare_result.get('message')}"
                )
                if is_json:
                    return jsonify({"ok": False, "message": message}), 400
                flash(message, "danger")
                return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))

            candidate_field_ids = field_ids or ([field_id] if field_id else [])
            if candidate_time_groups:
                field_rows = g.db.list_field_rows_for_venue_day(venue_id, target_day)
                rows_by_field_id: Dict[str, List[Dict[str, Any]]] = {}
                for row in field_rows:
                    rows_by_field_id.setdefault(str(row.get("field_id") or ""), []).append(row)
                invalid_field_ids: List[str] = []
                for group in candidate_time_groups:
                    group_time = str(group["time_no"])
                    for value in group["field_ids"]:
                        if not any(
                            str(row.get("time_no") or "") == group_time
                            for row in rows_by_field_id.get(str(value), [])
                        ):
                            invalid_field_ids.append(str(value))
                if invalid_field_ids:
                    message = "候选场次与所属时段不匹配。"
                    if is_json:
                        return jsonify({"ok": False, "message": message}), 400
                    flash(message, "danger")
                    return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))
            elif candidate_field_ids:
                field_rows = g.db.list_field_rows_for_venue_day(venue_id, target_day)
                row_by_field_id = {
                    str(row.get("field_id") or ""): str(row.get("time_no") or "")
                    for row in field_rows
                }
                invalid_field_ids = [
                    str(value) for value in candidate_field_ids
                    if row_by_field_id.get(str(value)) != str(time_no)
                ]
                if invalid_field_ids:
                    message = "一个候选任务只能包含同一时段的候选场次。"
                    if is_json:
                        return jsonify({"ok": False, "message": message}), 400
                    flash(message, "danger")
                    return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))

            active_claims = g.db.list_active_booking_claims(venue_id, target_day)
            def active_task_identity(claim: Dict[str, Any]) -> str:
                if claim.get("task_type") == "candidate" and claim.get("candidate_task_id"):
                    return f"candidate:{claim['candidate_task_id']}"
                return f"job:{claim.get('job_id')}"

            user_active_claims = [
                claim for claim in active_claims
                if str(claim.get("user_key") or "") == str(session["user_key"])
            ]
            requested_times = [
                str(group["time_no"]) for group in candidate_time_groups
            ] or [str(time_no)]
            row_claims = [
                claim for claim in user_active_claims
                if str(claim.get("time_no") or "") in requested_times
            ]
            candidate_task_id = str(payload.get("candidate_task_id") or "")
            duplicate_candidate = next(
                (
                    claim for claim in user_active_claims
                    if candidate_task_id
                    and str(claim.get("candidate_task_id") or "") == candidate_task_id
                ),
                None,
            )
            if duplicate_candidate:
                message = f"已存在相同的候选任务 #{duplicate_candidate.get('job_id')}。"
                if is_json:
                    return jsonify({"ok": False, "message": message}), 409
                flash(message, "warning")
                return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))
            if row_claims:
                message = (
                    "同一时段同一用户最多只能有一个任务：不能创建两个金色任务，"
                    "金色任务也不能与紫色任务同行，两个紫色任务也不能同行；"
                    "紫色任务内部的多个候选可以同行。"
                )
                if is_json:
                    return jsonify({"ok": False, "message": message}), 409
                flash(message, "danger")
                return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))

            daily_limit = int(venue.get("advancenum") or 0)
            active_task_identities = {
                active_task_identity(claim) for claim in user_active_claims
            }
            proposed_task_count = len(active_task_identities) + 1
            if daily_limit > 0 and proposed_task_count > daily_limit:
                message = (
                    f"该场馆当日金色 + 候选任务数量已达上限：最多 {daily_limit} 个，"
                            f"当前已有 {len(active_task_identities)} 个。"
                        )
                if is_json:
                    return jsonify({"ok": False, "message": message}), 409
                flash(message, "danger")
                return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))

            group_priority_offset = 0
            candidate_rank_by_id = {
                field_id: index + 1
                for index, field_id in enumerate(candidate_field_ids)
            }
            for group in candidate_time_groups or [{"time_no": time_no, "field_ids": candidate_field_ids}]:
                group_time = str(group["time_no"])
                group_ids = [str(value) for value in group["field_ids"]]
                for claim in active_claims:
                    if str(claim.get("user_key") or "") == str(session["user_key"]):
                        continue
                    if str(claim.get("task_type") or "") != "candidate":
                        continue
                    if str(claim.get("time_no") or "") != group_time:
                        continue
                    existing_ids = [str(value) for value in (claim.get("field_ids") or [])]
                    existing_priority_offset = int(claim.get("priority_offset") or 0)
                    existing_priority_by_id = {
                        field_id: existing_priority_offset + index + 1
                        for index, field_id in enumerate(existing_ids)
                    }
                    new_priority_by_id = {
                        field_id: candidate_rank_by_id.get(
                            field_id, group_priority_offset + index + 1
                        )
                        for index, field_id in enumerate(group_ids)
                    }
                    conflicts = [
                        (field_id, existing_priority_by_id[field_id], new_priority_by_id[field_id])
                        for field_id in new_priority_by_id
                        if field_id in existing_priority_by_id
                        and new_priority_by_id[field_id] <= existing_priority_by_id[field_id]
                    ]
                    if conflicts:
                        message = (
                            "重叠场次优先级冲突：后创建任务在相同场次上的序号，"
                            "必须大于已有任务的优先级序号。"
                        )
                        if is_json:
                            return jsonify({"ok": False, "message": message}), 409
                        flash(message, "danger")
                        return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))
                group_priority_offset += len(group_ids)

            if (
                not candidate_time_groups
                and field_id
                and str(payload.get("task_kind") or "") == "single"
            ):
                first_priority_owner = next(
                    (
                        claim for claim in active_claims
                        if str(claim.get("task_type") or "") == "candidate"
                        and str(claim.get("user_key") or "") != str(session["user_key"])
                        and int(claim.get("priority_offset") or 0) == 0
                        and str(claim.get("time_no") or "") == str(time_no)
                        and (claim.get("field_ids") or [])
                        and str((claim.get("field_ids") or [])[0]) == str(field_id)
                    ),
                    None,
                )
                if first_priority_owner:
                    message = "该场次是其他用户紫色任务的第 1 优先级候选，不能创建金色任务。"
                    if is_json:
                        return jsonify({"ok": False, "message": message}), 409
                    flash(message, "danger")
                    return redirect(url_for("venue_detail", venue_id=venue_id, day=target_day))

            booking_job_id = g.db.create_booking_job(
                user_key=session["user_key"],
                venue_id=venue_id,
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
            g.db.add_job_log(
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
            job_manager.schedule_booking_pair(booking_job_id)
            c_remain = candidate_summary.get("total_remain")
            c_avail = candidate_summary.get("available_count")
            c_count = candidate_summary.get("count") or 0
            remain_hint = ""
            if c_count:
                remain_hint = (
                    f" 该时段缓存共 {c_count} 个候选场次"
                    f"，余量合计 {c_remain}，有余量场次 {c_avail}/{c_count}。"
                )
            message = "任务已创建：场次信息已在创建任务时确认，抢场阶段只使用数据库缓存并直接执行验证码池和提交预约。" + remain_hint
            if is_json:
                return jsonify(
                    {
                        "ok": True,
                        "job_id": booking_job_id,
                        "user_key": session["user_key"],
                        "time_no": time_no,
                        "field_ids": candidate_field_ids,
                        "candidate_task_id": str(payload.get("candidate_task_id") or ""),
                        "task_type": str(payload.get("task_kind") or (
                            "candidate" if len(candidate_field_ids) > 1 else "single"
                        )),
                        "message": message,
                    }
                )
            flash(message, "success")
            return redirect(url_for("tasks"))
        finally:
            g.db.release_named_lock(duplicate_lock_name)

    @app.get("/tasks")
    @login_required
    def tasks():
        rows = g.db.list_booking_jobs(session["user_key"])
        return render_template("tasks.html", rows=rows)

    @app.post("/tasks/delete-expired")
    @login_required
    def delete_expired_tasks():
        # 管理员账号也可以使用（会归档管理员自己名下的过期任务）
        result = g.db.delete_expired_booking_jobs(
            user_key=session["user_key"],
            before_day=date.today(),
            exclude_admin_created=False,
        )
        deleted = int(result.get("deleted") or 0)
        archived = int(result.get("archived") or 0)
        if deleted:
            flash(
                f"已归档 {deleted} 个过期任务（数据保留在归档库供分析）。"
                if archived >= deleted
                else f"已删除 {deleted} 个过期任务。",
                "success",
            )
        else:
            flash("没有可归档的过期任务。", "info")
        return redirect(url_for("tasks"))

    @app.get("/tasks/<int:job_id>")
    @login_required
    def task_detail(job_id: int):
        row = g.db.get_booking_job(job_id)
        if not row:
            abort(404)
        if not session.get("is_admin") and row["user_key"] != session["user_key"]:
            abort(403)
        logs = g.db.list_job_logs(job_id)
        # 候选场次竞争状态：按任务的目标日期+时段，从场次缓存表拉取该场馆全部场次，
        # 展示每个候选场地的实时 remain / field_status / stock_status，便于用户了解
        # 竞争情况（哪些候选已被占用、余量还剩多少）。
        payload = row.get("payload") or {}
        candidate_rows: List[Dict[str, Any]] = []
        try:
            target_day = row.get("target_day")
            time_no = row.get("time_no")
            venue_id = row.get("venue_id")
            if target_day and time_no and venue_id:
                all_rows = g.db.list_field_rows_for_venue_day(int(venue_id), target_day)
                same_slot = [
                    r for r in all_rows if (r.get("time_no") or "") == str(time_no)
                ]
                # 竞争面板应展示"该任务实际会抢的场地"，而不是同场馆同时段的所有场地：
                # - field_priority（多候选优先级）→ 展示优先级列表中的场地
                # - 锁定单场地（field_id/display_name/code_name/num 之一非空）→ 只展示锁定场地
                # - 都未指定 → 展示全部同场馆同时段候选（兜底）
                def _field_priority_nums() -> List[int]:
                    nums: List[int] = []
                    for item in str(payload.get("field_priority") or "").replace(
                        "，", ","
                    ).split(","):
                        item = item.strip()
                        if not item:
                            continue
                        m = re.search(r"\d+", item)
                        if m:
                            nums.append(int(m.group()))
                    return nums

                selected_field_ids = [str(item) for item in (payload.get("field_ids") or [])]
                prio_nums = _field_priority_nums()
                priority_only = bool(payload.get("field_priority_only"))
                locked_id = str(payload.get("field_id") or "").strip()
                locked_display = str(payload.get("display_name") or "").strip()
                locked_code = str(payload.get("code_name") or "").strip()
                locked_num = payload.get("num")
                time_groups = payload.get("candidate_time_groups")
                if isinstance(time_groups, list) and time_groups:
                    row_by_slot = {
                        (str(r.get("time_no") or ""), str(r.get("field_id") or "")): r
                        for r in all_rows
                    }
                    running_priority = 0
                    for group_index, group in enumerate(time_groups, start=1):
                        if not isinstance(group, dict):
                            continue
                        group_time = str(group.get("time_no") or "").strip()
                        group_ids = group.get("field_ids") or []
                        if isinstance(group_ids, str):
                            group_ids = [
                                item.strip()
                                for item in group_ids.split(",")
                                if item.strip()
                            ]
                        for field_index, field_id in enumerate(group_ids, start=1):
                            matched = row_by_slot.get((group_time, str(field_id)))
                            if matched:
                                candidate_rows.append(
                                    {
                                        **matched,
                                        "group_priority": group_index,
                                        "field_priority": running_priority + field_index,
                                    }
                                )
                        running_priority += len(group_ids)
                elif selected_field_ids:
                    field_id_index = {
                        value: idx for idx, value in enumerate(selected_field_ids)
                    }
                    candidate_rows = [
                        r
                        for r in same_slot
                        if str(r.get("field_id") or "") in field_id_index
                    ]
                    candidate_rows.sort(
                        key=lambda r: field_id_index[str(r.get("field_id") or "")]
                    )
                elif prio_nums:
                    priority_index = {num: idx for idx, num in enumerate(prio_nums)}
                    if priority_only:
                        candidate_rows = [
                            r
                            for r in same_slot
                            if (
                                r.get("num") is not None
                                and int(r.get("num") or 0) in priority_index
                            )
                        ]
                        candidate_rows.sort(
                            key=lambda r: priority_index[int(r.get("num") or 0)]
                        )
                    else:
                        def _priority_display_order(r):
                            if r.get("num") is None:
                                return (1, len(prio_nums), 9999)
                            num = int(r.get("num") or 0)
                            idx = priority_index.get(num)
                            if idx is None:
                                return (1, len(prio_nums), num)
                            return (0, idx, num)

                        candidate_rows = sorted(same_slot, key=_priority_display_order)
                elif locked_id or locked_display or locked_code or locked_num is not None:
                    candidate_rows = [
                        r
                        for r in same_slot
                        if (
                            (locked_id and (r.get("field_id") or "") == locked_id)
                            or (locked_display and (r.get("display_name") or "") == locked_display)
                            or (locked_code and (r.get("code_name") or "") == locked_code)
                            or (
                                locked_num is not None
                                and r.get("num") is not None
                                and int(r.get("num") or 0) == int(locked_num)
                            )
                        )
                    ]
                else:
                    candidate_rows = same_slot
        except Exception:
            current_app.logger.exception("任务详情加载候选场次状态失败")
            candidate_rows = []
        booking_outcome = None
        for log in logs:
            detail = log.get("detail")
            if log.get("stage") == "booking" and isinstance(detail, dict) and "attempts" in detail:
                if str(detail.get("status")) == str(row.get("status_raw")):
                    from services import describe_booking_outcome
                    booking_outcome = describe_booking_outcome(detail)
                break
        return render_template(
            "task_detail.html", row=row, logs=logs, candidate_rows=candidate_rows, booking_outcome=booking_outcome
        )

    @app.post("/tasks/<int:job_id>/cancel")
    @login_required
    def cancel_task(job_id: int):
        row = g.db.get_booking_job(job_id)
        if not row:
            abort(404)
        if not session.get("is_admin") and row["user_key"] != session["user_key"]:
            abort(403)
        if g.db.update_booking_job_status(job_id, "CANCELLED", "用户手动取消"):
            job_manager.cancel_booking_pair(job_id)
            flash("任务已取消。", "success")
        else:
            flash("任务已结束或正在核对订单，请查看任务详情。", "info")
        return redirect(_safe_redirect_target(request.referrer) or url_for("tasks"))

    @app.post("/tasks/<int:job_id>/run-now")
    @login_required
    def run_task_now(job_id: int):
        row = g.db.get_booking_job(job_id)
        if not row:
            abort(404)

        if not session.get("is_admin") and row["user_key"] != session["user_key"]:
            abort(403)

        try:
            job_manager.trigger_booking_now(job_id)
            flash(
                "任务已设置为立即模拟抢场：系统会立刻启动，但按正式抢场链路预热、等待模拟开放时间并提交。",
                "success",
            )
        except Exception as e:
            flash(f"立即执行失败：{e}", "danger")

        return redirect(_safe_redirect_target(request.referrer) or url_for("tasks"))

    # ---------------------------
    # 场次交易市场 (slot market)
    # ---------------------------

    @app.get("/market")
    @login_required
    def market_page():
        day_raw = (request.args.get("day") or "").strip()
        day_val = None
        if day_raw:
            try:
                day_val = date.fromisoformat(day_raw).isoformat()
            except ValueError:
                day_val = None
        rows = g.db.list_all_future_slots(
            target_day=day_val, viewer_key=session["user_key"]
        )
        my = g.db.list_my_market_trades(session["user_key"])

        # 日历矩阵：行 = 今日之后 7 日（或筛选日），列 = 时段(按起始时间排序去重)。
        # 用户选场次最关心"哪天+几点"，矩阵比卡片列表直观得多。
        from collections import defaultdict
        if day_val:
            calendar_days = [day_val]
        else:
            calendar_days = [
                (date.today() + timedelta(days=i)).isoformat() for i in range(4)
            ]
        day_set = set(calendar_days)
        slots_in_days = [r for r in rows if str(r.get("target_day")) in day_set]

        def _time_sort_key(t):
            m = re.match(r"^(\d{1,2}):(\d{2})", str(t or ""))
            return (int(m.group(1)), int(m.group(2))) if m else (99, 99)

        # 时段归并：学校数据里存在 18:00-19:00 与 18:01-19:00 这类
        # "整点/整点+1分" 的两种写法（不同场馆各用一套）。它们在业务上是
        # 同一时段，若按字面值分列会让日历出现两列、用户误以为场次丢失。
        # 归并规则：同一小时内（起始 HH 相同、结束 HH 相同）的时段合并，
        # 表头采用该组内"最早起点到最晚终点"的展示形式。
        def _slot_group_key(time_no: str):
            m = re.match(
                r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$", str(time_no or "").strip()
            )
            if not m:
                return str(time_no or "")
            # 以起始小时 + 结束小时作为归并键（忽略分钟差异）
            return f"{int(m.group(1)):02d}-{int(m.group(3)):02d}"

        # group_key -> 该组内所有原始 time_no（用于表头显示与格内标签）
        groups: Dict[str, List[str]] = defaultdict(list)
        for r in slots_in_days:
            t = str(r.get("time_no") or "")
            if not t:
                continue
            grp = _slot_group_key(t)
            if t not in groups[grp]:
                groups[grp].append(t)

        def _group_label(group_key: str) -> str:
            items = sorted(groups.get(group_key) or [], key=_time_sort_key)
            if not items:
                return group_key
            if len(items) == 1:
                return items[0]
            # 多个写法合并：显示 "18:00-19:00"（取最早起点）
            first = items[0]
            m = re.match(r"^(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})$", first)
            if not m:
                return first
            starts = []
            ends = []
            for it in items:
                mm = re.match(r"^(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})$", it)
                if mm:
                    starts.append(mm.group(1))
                    ends.append(mm.group(2))
            if not starts:
                return first
            return f"{min(starts, key=lambda x: tuple(map(int, x.split(':'))))}-{max(ends, key=lambda x: tuple(map(int, x.split(':'))))}"

        group_keys = sorted(
            groups.keys(),
            key=lambda k: _time_sort_key((groups[k] or [k])[0]),
        )
        time_slots = [{"key": k, "label": _group_label(k)} for k in group_keys]

        # cells[(day, group_key)] = [slot,...]（同一时段的所有写法合并到一列）
        cells = defaultdict(list)
        for r in slots_in_days:
            t = str(r.get("time_no") or "")
            if not t:
                continue
            cells[(str(r["target_day"]), _slot_group_key(t))].append(r)

        weekday_names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
        calendar_rows = []
        for d in calendar_days:
            dd = date.fromisoformat(d)
            calendar_rows.append(
                {
                    "day": d,
                    "label": f"{dd.month}/{dd.day}",
                    "weekday": weekday_names[dd.weekday()],
                    "is_today": d == date.today().isoformat(),
                }
            )

        return render_template(
            "market.html",
            trades=slots_in_days,
            calendar_rows=calendar_rows,
            time_slots=time_slots,
            cells=cells,
            my_received=my.get("received") or [],
            my_sent=my.get("sent") or [],
            selected_day=day_val or "",
            today=date.today().isoformat(),
        )

    @app.post("/market/api/slot/<int:sync_id>/request")
    @login_required
    def market_api_request(sync_id: int):
        payload = request.get_json(silent=True) or {}
        message = str(payload.get("message") or "").strip()
        ok, msg = g.db.request_slot_use(sync_id, session["user_key"], message)
        return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

    @app.post("/market/api/request/<int:request_id>/respond")
    @login_required
    def market_api_respond(request_id: int):
        payload = request.get_json(silent=True) or {}
        accept = bool(payload.get("accept"))
        ok, msg = g.db.respond_slot_use(request_id, session["user_key"], accept)
        return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

    @app.post("/market/api/request/<int:request_id>/withdraw")
    @login_required
    def market_api_withdraw(request_id: int):
        ok, msg = g.db.withdraw_slot_use(request_id, session["user_key"])
        return jsonify({"ok": ok, "message": msg}), (200 if ok else 400)

    @app.get("/market/api/slot/<int:sync_id>/credential")
    @login_required
    def market_api_credential(sync_id: int):
        """使用凭证：仅场次持有者或被同意的请求方可获取两个截图的 URL。"""
        ok, _ = g.db.user_can_view_slot_credential(sync_id, session["user_key"])
        if not ok:
            return jsonify({"ok": False, "message": "无权查看该凭证"}), 403
        return jsonify({
            "ok": True,
            "page_screenshot": url_for("download_my_court_screenshot", sync_id=sync_id, view="page"),
            "qr_screenshot": url_for("download_my_court_screenshot", sync_id=sync_id, view="qr"),
        })

    @app.get("/my-courts")
    @login_required
    def my_courts():
        rows = g.db.list_user_order_sync_rows(session["user_key"])
        return render_template("my_courts.html", rows=rows)

    @app.post("/my-courts/sync")
    @login_required
    def sync_my_courts():
        if session.get("is_admin"):
            flash("管理员账号不支持同步个人订单。", "warning")
            return redirect(url_for("admin_dashboard"))

        try:
            result = job_manager.bridge.sync_user_orders(session["user_key"])
            flash(str(result.get("message") or "订单同步完成"), "success")
        except Exception as e:
            flash(f"订单同步失败：{e}", "danger")
        return redirect(url_for("my_courts"))

    def _school_proxy_url(asset_path: str, **query) -> str:
        return url_for("school_asset_proxy", asset_path=asset_path.lstrip("/"), **query)

    @app.get("/school-proxy/<path:asset_path>")
    @login_required
    def school_asset_proxy(asset_path: str):
        normalized = asset_path.lstrip("/")
        if not normalized.startswith("web/"):
            abort(404)

        app_host = app.config.get("XJTU_APP_HOST", "http://202.117.17.144:8080").rstrip("/")
        target_url = f"{app_host}/{normalized}"

        try:
            upstream = requests.get(
                target_url,
                params=request.args,
                timeout=(3.0, 15.0),
                allow_redirects=False,
                headers={"User-Agent": request.headers.get("User-Agent", "Mozilla/5.0")},
            )
        except requests.RequestException as exc:
            app.logger.warning(f"代理学校静态资源失败：{target_url} -> {exc}")
            return Response("upstream unavailable", status=502, mimetype="text/plain")

        content_type = upstream.headers.get("Content-Type")
        if not content_type:
            guessed, _ = mimetypes.guess_type(normalized)
            content_type = guessed or "application/octet-stream"

        headers = {
            "Content-Type": content_type,
            "Cache-Control": "public, max-age=3600",
        }
        return Response(upstream.content, status=upstream.status_code, headers=headers)

    @app.get("/my-courts/<int:sync_id>")
    @login_required
    def my_court_detail(sync_id: int):
        row = (
            g.db.get_user_order_sync_row(sync_id)
            if session.get("is_admin")
            else g.db.get_user_order_sync_row(sync_id, session["user_key"])
        )
        if not row:
            abort(404)

        app_host = app.config.get("XJTU_APP_HOST", "http://202.117.17.144:8080").rstrip("/")
        template_data, order_source_url = _build_order_detail_context(row, app_host)

        return render_template(
            "my_court_detail.html",
            row=row,
            order_source_url=order_source_url,
            school_asset_url=_school_proxy_url,
            detail=template_data,
            download_page_url=url_for(
                "download_my_court_screenshot", sync_id=sync_id, view="page"
            ),
            download_qr_url=url_for(
                "download_my_court_screenshot", sync_id=sync_id, view="qr"
            ),
            show_qr_initial=(request.args.get("view") == "qr"),
            capture_backend=False,
        )

    @app.get("/my-courts/<int:sync_id>/screenshot")
    @login_required
    def download_my_court_screenshot(sync_id: int):
        row = (
            g.db.get_user_order_sync_row(sync_id)
            if session.get("is_admin")
            else g.db.get_user_order_sync_row(sync_id, session["user_key"])
        )
        if not row:
            # 交易市场授权：若该场次存在"已同意"的使用请求且请求者是当前用户，
            # 也允许查看凭证（市场凭证弹窗的截图走这里）。
            try:
                ok, _ = g.db.user_can_view_slot_credential(sync_id, session["user_key"])
            except Exception:
                ok = False
            if not ok:
                abort(404)
            row = g.db.get_user_order_sync_row(sync_id)
        if not row:
            abort(404)

        view_mode = (request.args.get("view") or "page").strip().lower()
        if view_mode not in {"page", "qr"}:
            view_mode = "page"

        # 磁盘缓存：凭证截图内容是静态的（订单号/二维码/场地信息固定），
        # 按 (sync_id, view) 缓存到 data/screenshots/。命中直接回图，
        # 未命中才起 Playwright 渲染——省掉每次点击 2~3s 和 chromium 进程开销。
        cache_dir = BASE_DIR / "data" / "screenshots"
        cache_path = cache_dir / f"{sync_id}_{view_mode}.png"
        if cache_path.exists() and cache_path.stat().st_size > 0:
            return send_file(
                cache_path,
                mimetype="image/png",
                as_attachment=True,
                download_name=f"court-order-{row['order_id']}.png",
                conditional=False,
            )

        if sync_playwright is None:
            return (
                "当前环境未安装 Playwright。请先执行：python -m pip install playwright && python -m playwright install chromium",
                500,
                {"Content-Type": "text/plain; charset=utf-8"},
            )

        app_host = app.config.get("XJTU_APP_HOST", "http://202.117.17.144:8080").rstrip("/")
        template_data, order_source_url = _build_order_detail_context(row, app_host)

        html = render_template(
            "my_court_detail.html",
            row=row,
            order_source_url=order_source_url,
            school_asset_url=lambda asset_path, **query: _build_school_asset_url(
                app_host, asset_path
            ),
            detail=template_data,
            download_page_url="",
            download_qr_url="",
            show_qr_initial=(view_mode == "qr"),
            capture_backend=True,
        )

        viewport = {"width": 430, "height": 1200}
        output = io.BytesIO()
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                try:
                    context = browser.new_context(
                        viewport=viewport,
                        device_scale_factor=2,
                        is_mobile=True,
                        has_touch=True,
                        locale="zh-CN",
                        user_agent=(
                            "Mozilla/5.0 (Linux; Android 12; ANG-AN00 Build/HUAWEIANG-AN00; wv) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/114.0.5735.196 "
                            "Mobile Safari/537.36 SuperApp"
                        ),
                    )
                    try:
                        page = context.new_page()
                        page.set_content(html, wait_until="networkidle")
                        page.evaluate(
                            "() => document.fonts && document.fonts.ready ? document.fonts.ready : Promise.resolve()"
                        )
                        page.wait_for_timeout(350)

                        if view_mode == "qr":
                            locator = page.locator("#qrModal")
                            filename = f"court-order-qr-{row['order_id']}.png"
                        else:
                            locator = page.locator("#pageWrapper")
                            filename = f"court-order-{row['order_id']}.png"

                        image_bytes = locator.screenshot(
                            type="png", animations="disabled"
                        )
                        try:
                            cache_dir.mkdir(parents=True, exist_ok=True)
                            tmp_path = cache_path.with_suffix(".tmp")
                            tmp_path.write_bytes(image_bytes)
                            tmp_path.replace(cache_path)  # 原子落盘
                        except Exception:
                            app.logger.warning(
                                f"凭证截图缓存写入失败：sync_id={sync_id} view={view_mode}"
                            )
                        output.write(image_bytes)
                        output.seek(0)
                    finally:
                        context.close()
                finally:
                    browser.close()
        except PlaywrightError:
            app.logger.warning(
                f"Playwright 截图失败：sync_id={sync_id} view={view_mode}"
            )
            return (
                "截图失败。若是首次启用，请先执行：python -m playwright install chromium",
                500,
                {"Content-Type": "text/plain; charset=utf-8"},
            )
        except Exception as exc:
            app.logger.exception(
                f"生成订单截图失败：sync_id={sync_id} view={view_mode}"
            )
            return (
                f"截图失败：{exc}",
                500,
                {"Content-Type": "text/plain; charset=utf-8"},
            )

        return send_file(
            output,
            mimetype="image/png",
            as_attachment=True,
            download_name=filename,
            max_age=0,
        )

    @app.get("/admin")
    @admin_required
    def admin_dashboard():
        stats = load_site_stats(g.db)
        users = g.db.list_users_for_admin()
        return render_template("admin_dashboard.html", stats=stats, users=users)

    @app.get("/admin/archived-tasks")
    @admin_required
    def admin_archived_tasks():
        """归档任务分析页：用户删除的任务不会物理消失，这里可按用户/状态筛选查看。"""
        user_filter = (request.args.get("user_key") or "").strip() or None
        status_filter = (request.args.get("status") or "").strip() or None
        archived = g.db.list_archived_booking_jobs(
            user_key=user_filter, status=status_filter, limit=300
        )
        return render_template(
            "admin_archived_tasks.html",
            archived=archived,
            user_filter=user_filter,
            status_filter=status_filter,
        )

    @app.get("/admin/messages")
    @admin_required
    def admin_user_messages():
        selected_user = (request.args.get("user_key") or "").strip()
        category_filter = (request.args.get("category") or "").strip()
        state_filter = (request.args.get("state") or "").strip()
        users = g.db.list_users_for_admin()
        all_messages = g.db.list_admin_user_messages(
            user_key=selected_user,
            include_inactive=True,
            limit=500,
        )
        # 分类 / 状态筛选
        if category_filter:
            all_messages = [
                m for m in all_messages if str(m.get("category") or "") == category_filter
            ]
        if state_filter == "active":
            all_messages = [m for m in all_messages if m.get("is_active")]
        elif state_filter == "inactive":
            all_messages = [m for m in all_messages if not m.get("is_active")]
        unread_count = sum(1 for m in all_messages if m.get("is_active"))
        return render_template(
            "admin_messages.html",
            users=users,
            enabled_user_count=sum(
                1 for row in users if int(row.get("enabled") or 0) == 1
            ),
            unread_count=unread_count,
            category_filter=category_filter,
            state_filter=state_filter,
            messages=all_messages,
            selected_user=selected_user,
        )

    @app.post("/admin/messages")
    @admin_required
    def create_admin_user_message():
        target_scope = (request.form.get("target_scope") or "single").strip()
        user_key = (request.form.get("user_key") or "").strip()
        title = (request.form.get("title") or "").strip()
        body = (request.form.get("body") or "").strip()
        body_html = _sanitize_admin_message_html(request.form.get("body_html") or "")
        category = _normalize_admin_message_category(request.form.get("category") or "")
        is_pinned = bool(request.form.get("is_pinned"))

        if target_scope not in {"single", "all"}:
            target_scope = "single"
        if target_scope == "single" and not user_key:
            flash("请选择或填写目标用户。", "danger")
            return redirect(url_for("admin_user_messages"))
        if not body:
            flash("留言内容不能为空。", "danger")
            return redirect(url_for("admin_user_messages", user_key=user_key))

        if target_scope == "all":
            created_count = g.db.create_admin_user_messages_for_all_enabled_users(
                admin_key=session.get("user_key") or app.config["ADMIN_USERNAME"],
                title=title,
                body=body,
                body_html=body_html,
                category=category,
                is_pinned=is_pinned,
            )
            if created_count <= 0:
                flash("当前没有启用中的成员，未发送全体留言。", "warning")
                return redirect(url_for("admin_user_messages"))
            flash(f"已向 {created_count} 位启用成员发送全体留言。", "success")
            return redirect(url_for("admin_user_messages"))

        message_id = g.db.create_admin_user_message(
            user_key=user_key,
            admin_key=session.get("user_key") or app.config["ADMIN_USERNAME"],
            title=title,
            body=body,
            body_html=body_html,
            category=category,
            is_pinned=is_pinned,
        )
        flash(f"已给用户 {user_key} 添加留言 #{message_id}。", "success")
        return redirect(url_for("admin_user_messages", user_key=user_key))

    @app.post("/admin/messages/<int:message_id>/deactivate")
    @admin_required
    def deactivate_admin_user_message(message_id: int):
        count = g.db.deactivate_admin_user_message([message_id])
        flash("留言已关闭。" if count else "这条留言已经关闭或不存在。", "success" if count else "warning")
        return redirect(_safe_redirect_target(request.referrer) or url_for("admin_user_messages"))

    @app.post("/admin/messages/deactivate-bulk")
    @admin_required
    def deactivate_admin_user_messages_bulk():
        raw_ids = request.form.get("message_ids") or ""
        message_ids = []
        for raw in raw_ids.split(","):
            try:
                value = int(raw.strip())
            except ValueError:
                continue
            if value > 0 and value not in message_ids:
                message_ids.append(value)
        if not message_ids:
            flash("请先勾选要批量关闭的留言。", "warning")
            return redirect(_safe_redirect_target(request.referrer) or url_for("admin_user_messages"))
        count = g.db.deactivate_admin_user_message(message_ids)
        flash(f"已批量关闭 {count} 条留言。", "success" if count else "warning")
        return redirect(_safe_redirect_target(request.referrer) or url_for("admin_user_messages"))

    @app.post("/admin/messages/render-preview")
    @admin_required
    def admin_message_render_preview():
        payload = request.get_json(silent=True) or {}
        content = str(payload.get("content") or "").strip()
        user_key = str(payload.get("user_key") or "").strip()
        if not content:
            return jsonify({"ok": False, "message": "留言内容不能为空。"}), 400
        ai_config = current_app.extensions.get("ai_config")
        ai_client = current_app.extensions.get("ai_client")
        if not ai_config or not ai_client:
            return jsonify({"ok": False, "message": "AI 助手未配置。"}), 503
        try:
            response = ai_client.chat.completions.create(
                model=ai_config.model,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "你是管理员站内留言排版助手。把管理员提供的说明改写成美观、清晰、适合嵌入站内留言卡片的 HTML 片段。"
                            "只返回一个 <div> 根节点，不要返回 markdown、说明或代码块。"
                            "允许使用 div/section/p/ul/ol/li/table/strong/em/small/hr/h3/h4/span/a/br。"
                            "禁止 script/style/iframe/form/button/input/link/meta/object/embed，禁止事件属性和内联样式。"
                            "可使用 class：admin-message-rich、admin-message-hero、admin-message-grid、admin-message-card、"
                            "admin-message-note、admin-message-chip、admin-message-title、admin-message-text、admin-message-footer。"
                            "链接必须使用 http/https/mailto/tel 协议。保留事实，不编造数据，语言简洁友好。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"目标用户：{user_key or '未指定'}\n原始留言：\n{content}",
                    },
                ],
                temperature=0.2,
                timeout=ai_config.timeout,
            )
            answer = str(response.choices[0].message.content or "").strip()
            answer = re.sub(
                r"^```(?:html)?\s*|\s*```$",
                "",
                answer,
                flags=re.I,
            )
            return jsonify({"ok": True, "body_html": _sanitize_admin_message_html(answer)})
        except Exception as exc:
            current_app.logger.exception("AI 渲染站内留言失败")
            return jsonify({"ok": False, "message": f"AI 渲染失败：{exc}"}), 500

    # ---------------------------
    # 管理员工单管理：用户 → 管理员 的反馈
    # ---------------------------
    @app.get("/admin/feedback")
    @admin_required
    def admin_feedback():
        status_filter = (request.args.get("status") or "").strip()
        user_filter = (request.args.get("user_key") or "").strip()
        items = g.db.list_user_feedback(
            user_key=user_filter or "",
            status=status_filter if status_filter in {"pending", "replied", "closed"} else "",
            include_inactive=True,
            limit=200,
        )
        users = g.db.list_users_for_admin()
        return render_template(
            "admin_feedback.html",
            items=items,
            users=users,
            selected_user=user_filter,
            status_filter=status_filter,
            feedback_categories=_FEEDBACK_CATEGORIES,
            status_labels=_FEEDBACK_STATUS_LABELS,
        )

    @app.post("/admin/feedback/<int:feedback_id>/reply")
    @admin_required
    def admin_feedback_reply(feedback_id: int):
        reply = (request.form.get("reply") or "").strip()
        if not reply:
            flash("回复内容不能为空。", "danger")
            return redirect(url_for("admin_feedback_detail", feedback_id=feedback_id))
        ok = g.db.reply_user_feedback(
            feedback_id,
            admin_key=session.get("user_key") or app.config["ADMIN_USERNAME"],
            reply=reply,
        )
        flash("已回复用户。" if ok else "工单不存在或已关闭。", "success" if ok else "warning")
        return redirect(url_for("admin_feedback_detail", feedback_id=feedback_id))

    @app.get("/admin/feedback/<int:feedback_id>")
    @admin_required
    def admin_feedback_detail(feedback_id: int):
        item = g.db.get_user_feedback_by_id(feedback_id)
        if not item:
            abort(404)
        return render_template(
            "admin_feedback_detail.html",
            item=item,
            feedback_categories=_FEEDBACK_CATEGORIES,
            status_labels=_FEEDBACK_STATUS_LABELS,
        )

    @app.post("/admin/feedback/<int:feedback_id>/close")
    @admin_required
    def admin_feedback_close(feedback_id: int):
        ok = g.db.close_user_feedback(feedback_id)
        flash("工单已关闭。" if ok else "工单不存在或已关闭。", "success" if ok else "warning")
        return redirect(_safe_redirect_target(request.referrer) or url_for("admin_feedback"))

    @app.post("/admin/feedback/<int:feedback_id>/reopen")
    @admin_required
    def admin_feedback_reopen(feedback_id: int):
        ok = g.db.reopen_user_feedback(feedback_id)
        flash("工单已重新打开。" if ok else "工单不存在。", "success" if ok else "warning")
        return redirect(_safe_redirect_target(request.referrer) or url_for("admin_feedback"))

    @app.get("/admin/allowlist")
    @admin_required
    def admin_allowlist():
        rows = g.db.list_allowed_users()
        return render_template("admin_allowlist.html", rows=rows)

    @app.post("/admin/allowlist")
    @admin_required
    def add_allowed_user():
        username = (request.form.get("username") or "").strip()
        note = (request.form.get("note") or "").strip()
        if not username:
            flash("用户名不能为空。", "danger")
            return redirect(url_for("admin_allowlist"))
        g.db.upsert_allowed_user(username, note)
        flash(f"{username} 已加入允许登录名单。", "success")
        return redirect(url_for("admin_allowlist"))

    @app.post("/admin/allowlist/<username>/toggle")
    @admin_required
    def toggle_allowed_user(username: str):
        g.db.toggle_allowed_user(username)
        flash(f"{username} 的允许登录状态已切换。", "success")
        return redirect(url_for("admin_allowlist"))

    register_ai_routes(app, base_dir=BASE_DIR)

    @app.errorhandler(403)
    def forbidden(e):
        return (
            render_template("error.html", title="403", message="无权限访问该页面。"),
            403,
        )

    @app.errorhandler(404)
    def not_found(e):
        return render_template("error.html", title="404", message="页面不存在。"), 404

    return app


app = create_app()


if __name__ == "__main__":
    app.run(
        host=app.config["APP_HOST"],
        port=int(app.config["PORT"]),
        debug=bool(app.config["FLASK_DEBUG"]),
        use_reloader=False,
    )
