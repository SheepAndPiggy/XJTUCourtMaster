import os
import secrets
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path

from flask import (
    Flask,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.config.env import build_app_config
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
    compute_nearest_prepare_datetime,
    ensure_app_tables,
    get_distinct_days_for_venue,
    get_slot_matrix,
    infer_placeholder_image,
    load_site_stats,
    request_slots_for_day,
)

BASE_DIR = Path(__file__).resolve().parent


def create_app() -> Flask:
    app = Flask(__name__)
    app.config.update(build_app_config(BASE_DIR))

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

    def _cleanup_pending_mfa():
        g.db.cleanup_expired_pending_mfa_logins()

    @app.before_request
    def _open_db():
        g.db = Database(app.config)

    @app.teardown_request
    def _close_db(exc):
        db = g.pop("db", None)
        if db:
            db.close()

    @app.context_processor
    def inject_globals():
        return {
            "current_user_key": session.get("user_key"),
            "is_admin": session.get("is_admin", False),
            "today_str": date.today().isoformat(),
            "admin_username": app.config["ADMIN_USERNAME"],
            "ai_enabled": app.extensions.get("ai_enabled", False),
            "ai_disabled_reason": app.extensions.get("ai_disabled_reason", ""),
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
            f"允许名单 {result['allowlist']} 条。",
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

    @app.get("/health")
    def health():
        return {"ok": True, "time": datetime.now().isoformat(timespec="seconds")}

    @app.get("/guide")
    def guide():
        return render_template("guide.html")

    @app.post("/account/force-refresh-login")
    @login_required
    def force_refresh_login():
        _cleanup_pending_mfa()
        referrer = request.referrer or url_for("home")

        if session.get("is_admin"):
            message = "管理员账号不支持强制刷新登录。"
            if _is_ajax_request():
                return jsonify({"ok": False, "message": message}), 400
            flash(message, "warning")
            return redirect(request.referrer or url_for("admin_dashboard"))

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
                    challenge_id = secrets.token_urlsafe(24)
                    g.db.save_pending_mfa_login(
                        challenge_id=challenge_id,
                        purpose="force_refresh_login",
                        username=user_key,
                        password=password,
                        device_id=e.device_id,
                        mfa_state=e.mfa_state,
                        gid=e.gid,
                        phone=e.phone,
                        next_url=referrer,
                        expire_at=datetime.now() + timedelta(minutes=5),
                        session_state=sess_obj.export_state(),
                    )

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
                            }
                        )

                    flash(message, "warning")
                    return render_template(
                        "login.html",
                        mfa_required=True,
                        challenge_id=challenge_id,
                        masked_phone=e.phone,
                        username=user_key,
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

            next_url = request.args.get("next") or request.form.get("next")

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
                return redirect(next_url or url_for("home"))

            except MFARequiredError as e:
                challenge_id = secrets.token_urlsafe(24)
                g.db.save_pending_mfa_login(
                    challenge_id=challenge_id,
                    purpose="login",
                    username=username,
                    password=password,
                    device_id=e.device_id,
                    mfa_state=e.mfa_state,
                    gid=e.gid,
                    phone=e.phone,
                    next_url=next_url,
                    expire_at=datetime.now() + timedelta(minutes=5),
                    session_state=sess_obj.export_state(),
                )
                flash("该账号需要手机验证码，请输入验证码继续登录。", "warning")
                return render_template(
                    "login.html",
                    mfa_required=True,
                    challenge_id=challenge_id,
                    masked_phone=e.phone,
                    username=username,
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
                rt.manager.set(
                    item["username"], sess_obj, ttl_seconds=3600, persist=True
                )

            g.db.delete_pending_mfa_login(challenge_id)

            session.clear()
            session["user_key"] = item["username"]
            session["is_admin"] = False
            flash("验证码验证成功，已完成登录并保存凭证。", "success")
            return redirect(item.get("next_url") or url_for("home"))

        except Exception as e:
            flash(f"验证码校验失败：{e}", "danger")
            return render_template(
                "login.html",
                mfa_required=True,
                challenge_id=challenge_id,
                masked_phone=item.get("phone"),
                username=item.get("username"),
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
                rt.manager.set(
                    item["username"], sess_obj, ttl_seconds=3600, persist=True
                )

            g.db.delete_pending_mfa_login(challenge_id)

            return jsonify(
                {"ok": True, "message": "验证码验证成功，已完成强制刷新登录。"}
            )

        except Exception as e:
            return jsonify({"ok": False, "message": f"验证码校验失败：{e}"}), 400

    @app.get("/admin/booked-slots")
    @admin_required
    def admin_booked_slots():
        user_options = g.db.list_users_with_booked_slot_summary()
        user_map = {str(row.get("username") or ""): row for row in user_options}

        raw_day = (request.args.get("day") or date.today().isoformat()).strip()
        try:
            selected_day = date.fromisoformat(raw_day).isoformat()
        except ValueError:
            selected_day = date.today().isoformat()
            flash("日期格式不正确，已自动切换为今天。", "warning")

        selected_users: list[str] = []
        for username in request.args.getlist("users"):
            username = (username or "").strip()
            if username and username in user_map and username not in selected_users:
                selected_users.append(username)

        rows = []
        grouped_rows = []
        if selected_users:
            rows = g.db.list_booked_slots_for_admin(
                user_keys=selected_users, target_day=selected_day
            )
            grouped_map = {
                username: {
                    "username": username,
                    "note": (user_map.get(username) or {}).get("user_note") or "",
                    "rows": [],
                }
                for username in selected_users
            }
            for row in rows:
                username = str(row.get("user_key") or "")
                if username not in grouped_map:
                    grouped_map[username] = {
                        "username": username,
                        "note": row.get("user_note") or "",
                        "rows": [],
                    }
                grouped_map[username]["rows"].append(row)

            grouped_rows = [grouped_map[username] for username in selected_users]

        return render_template(
            "admin_booked_slots.html",
            user_options=user_options,
            selected_users=selected_users,
            selected_day=selected_day,
            grouped_rows=grouped_rows,
            has_query=bool(selected_users),
            total_count=len(rows),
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
        return redirect(request.referrer or url_for("home"))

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

        selected_day = (request.args.get("day") or date.today().isoformat()).strip()
        trigger_fetch = (request.args.get("fetch") or "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }

        matrix = get_slot_matrix(g.db, venue_id=venue_id, day=selected_day)

        if trigger_fetch:
            is_today = selected_day == date.today().isoformat()

            result = request_slots_for_day(
                db=g.db,
                venue_id=venue_id,
                day=selected_day,
                user_key=session["user_key"],
                force_refresh=True,
                strict_network=is_today,  # 只有今天才强制实时网络
            )
            flash(result["message"], "success" if result["ok"] else "warning")

            # 不管成功失败，都重新从数据库读一次矩阵
            # 成功的话会显示新数据；失败的话仍显示数据库已有缓存
            matrix = get_slot_matrix(g.db, venue_id=venue_id, day=selected_day)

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
                {"label": "某用户预约中", "color": "blue"},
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
        time_no = (request.args.get("time_no") or "").strip()
        field_id = (request.args.get("field_id") or "").strip()
        display_name = (request.args.get("display_name") or "").strip()
        slot_preview = None
        if target_day and time_no and field_id:
            slot_preview = g.db.find_field_slot(
                field_id=field_id, day=target_day, time_no=time_no
            )

        return render_template(
            "booking_form.html",
            venue=build_venue_card(venue),
            target_day=target_day,
            time_no=time_no,
            field_id=field_id,
            display_name=display_name,
            slot_preview=slot_preview,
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

        # 再彻底删除数据库里的任务和日志
        g.db.delete_booking_job(job_id, delete_logs=True)

        flash("任务已删除。", "success")
        return redirect(url_for("tasks"))

    @app.post("/venues/<int:venue_id>/book")
    @login_required
    def create_booking_job(venue_id: int):
        venue = g.db.get_venue(venue_id)
        if not venue:
            abort(404)

        target_day = (request.form.get("target_day") or "").strip()
        time_no = (request.form.get("time_no") or "").strip()
        field_id = (request.form.get("field_id") or "").strip() or None
        display_name = (request.form.get("display_name") or "").strip() or None
        code_name = (request.form.get("code_name") or "").strip() or None
        num_raw = (request.form.get("num") or "").strip()
        field_priority_raw = (request.form.get("field_priority") or "").strip()
        num_value = None
        if num_raw:
            try:
                num_value = int(num_raw)
            except ValueError:
                flash(
                    "锁定 num 必须填写纯数字，例如 3。不要填写“3号场”或多个编号。",
                    "danger",
                )
                return redirect(
                    url_for(
                        "book_form",
                        venue_id=venue_id,
                        day=target_day,
                        time_no=time_no,
                        field_id=field_id or "",
                        display_name=display_name or "",
                    )
                )
        force_relogin = request.form.get("force_relogin") == "on"
        note = (request.form.get("note") or "").strip()

        if not target_day or not time_no:
            flash("target_day 和 time_no 不能为空。", "danger")
            return redirect(
                url_for("book_form", venue_id=venue_id, day=target_day, time_no=time_no)
            )

        advanceday = venue.get("advanceday")
        if advanceday is None:
            flash("该场馆 advanceday 为空，无法自动计算开放日。", "danger")
            return redirect(
                url_for("book_form", venue_id=venue_id, day=target_day, time_no=time_no)
            )

        open_day = compute_booking_open_day(target_day, int(advanceday))
        prepare_at = compute_nearest_prepare_datetime(app.config["TZ_NAME"])
        booking_at = f"{open_day} 08:39:50"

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
            "force_relogin": force_relogin,
            "note": note,
        }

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
        job_manager.schedule_booking_pair(booking_job_id)
        flash(
            "任务已创建：系统会先尝试预取场次，并在开放日前后按计划执行抢场任务。",
            "success",
        )
        return redirect(url_for("tasks"))

    @app.get("/tasks")
    @login_required
    def tasks():
        rows = g.db.list_booking_jobs(session["user_key"])
        return render_template("tasks.html", rows=rows)

    @app.get("/tasks/<int:job_id>")
    @login_required
    def task_detail(job_id: int):
        row = g.db.get_booking_job(job_id)
        if not row:
            abort(404)
        if not session.get("is_admin") and row["user_key"] != session["user_key"]:
            abort(403)
        logs = g.db.list_job_logs(job_id)
        return render_template("task_detail.html", row=row, logs=logs)

    @app.post("/tasks/<int:job_id>/cancel")
    @login_required
    def cancel_task(job_id: int):
        row = g.db.get_booking_job(job_id)
        if not row:
            abort(404)
        if not session.get("is_admin") and row["user_key"] != session["user_key"]:
            abort(403)
        job_manager.cancel_booking_pair(job_id)
        g.db.update_booking_job_status(job_id, "CANCELLED", "用户手动取消")
        flash("任务已取消。", "success")
        return redirect(request.referrer or url_for("tasks"))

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
            flash("任务已设置为立即执行，系统将立刻发起预约请求。", "success")
        except Exception as e:
            flash(f"立即执行失败：{e}", "danger")

        return redirect(request.referrer or url_for("tasks"))

    @app.get("/my-courts")
    @login_required
    def my_courts():
        rows = g.db.list_user_booked_slots(session["user_key"])
        return render_template("my_courts.html", rows=rows)

    @app.get("/admin")
    @admin_required
    def admin_dashboard():
        stats = load_site_stats(g.db)
        users = g.db.list_users_for_admin()
        return render_template("admin_dashboard.html", stats=stats, users=users)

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
