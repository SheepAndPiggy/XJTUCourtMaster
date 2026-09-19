#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读冒烟测试：启动 Flask 应用并用测试客户端逐个 GET 关键页面。

安全设计：
1. 在导入应用之前先抢占调度器进程锁 (SCHEDULER_LOCK_FILE)。
   create_app() 内部 _acquire_scheduler_leadership 会因此失败，
   从而不会在本进程内启动后台抢场调度器 —— 无论生产进程是否在跑，
   本脚本都不会调度任何真实预约任务。
2. 全程只做 GET（登录 /logout 除外，仅改 session cookie），不触碰业务写库。

用法（在能连上生产 MySQL 的主机上运行）：
    .venv/bin/python scripts/smoke_test.py

注意：
- 应用在 create_app() 阶段连接 MySQL（表初始化），本脚本必须在 DB 可达且
  DB_* 环境变量 / .env 有效的主机上运行。
- 脚本自己会先抢调度器锁，因此不会启动后台抢场调度器，不会调度任何真实任务。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))


def load_dotenv_file(path: Path) -> None:
    """像 start.sh 一样把 .env 以 shell 语义加载进 os.environ（不打印任何值）。"""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if (value.startswith('"') and value.endswith('"')) or (
            value.startswith("'") and value.endswith("'")
        ):
            value = value[1:-1]
        os.environ.setdefault(key, value)


def main() -> int:
    load_dotenv_file(BASE_DIR / ".env")

    lock_path = os.environ.get(
        "SCHEDULER_LOCK_FILE", "/tmp/xjtucourtmaster_scheduler.lock"
    )

    # 第一步：抢占调度器进程锁，确保本进程不启动调度器
    import fcntl

    os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)
    lock_file = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("!!! 无法获取调度器锁，说明生产进程正在运行中。", file=sys.stderr)
        print("!!! 为避免干扰，冒烟测试直接退出，不启动应用。", file=sys.stderr)
        return 3
    lock_file.truncate(0)
    lock_file.seek(0)
    lock_file.write(f"{os.getpid()}\n")
    lock_file.flush()
    print(f"[smoke] 已获取调度器锁 {lock_path} (pid={os.getpid()})，调度器不会启动。")

    try:
        from main import create_app

        app = create_app()
    except Exception as exc:
        print(f"!!! create_app() 启动失败: {exc}", file=sys.stderr)
        import traceback

        traceback.print_exc()
        print(
            "\n提示：应用在 import 阶段就会连接 MySQL（crawler.py 的 UserCredictStore），\n"
            "     因此请确保本机的 DB_HOST/DB_PORT/DB_USER/DB_PASSWORD/DB_NAME 环境变量或 .env 可用，\n"
            "     且能连上数据库再运行本脚本。",
            file=sys.stderr,
        )
        return 2

    admin_user = app.config.get("ADMIN_USERNAME", "admin")
    admin_pass = app.config.get("ADMIN_PASSWORD", "admin")

    failures: list[str] = []

    def check(name: str, resp) -> None:
        status = resp.status_code
        ok = status == 200
        mark = "OK " if ok else "FAIL"
        print(f"  [{mark}] {status}  {name}")
        if not ok:
            failures.append(f"{name} -> HTTP {status}")

    client = app.test_client()

    print("\n== 无需登录 ==")
    check("GET /login", client.get("/login"))
    check("GET /guide", client.get("/guide"))
    check("GET /health", client.get("/health"))

    # 未登录访问受保护页应重定向到 /login
    r = client.get("/tasks")
    if r.status_code in (301, 302) and "/login" in (r.headers.get("Location") or ""):
        print(f"  [OK ] {r.status_code}  GET /tasks (未登录正确重定向到登录页)")
    else:
        print(f"  [FAIL] {r.status_code}  GET /tasks 未登录未重定向到登录页")
        failures.append("未登录 /tasks 未重定向")

    print("\n== 管理员登录 ==")
    r = client.post(
        "/login",
        data={"username": admin_user, "password": admin_pass},
        follow_redirects=True,
    )
    if r.status_code == 200:
        print(f"  [OK ] {r.status_code}  登录 {admin_user} 成功")
    else:
        print(f"  [FAIL] {r.status_code}  登录失败")
        failures.append(f"登录失败 -> HTTP {r.status_code}")

    print("\n== 管理员页面 ==")
    for name, path in [
        ("admin_dashboard", "/admin"),
        ("admin_allowlist", "/admin/allowlist"),
        ("admin_user_messages", "/admin/messages"),
        ("admin_booked_slots", "/admin/booked-slots"),
        ("home", "/"),
        ("favorites", "/favorites"),
        ("tasks", "/tasks"),
        ("my_courts", "/my-courts"),
        ("pending_mfa_list", "/mfa/pending"),
    ]:
        check(name, client.get(path))

    # 从库里取真实数据，拼出数据相关页面
    print("\n== 数据相关页面（取库中真实数据）==")
    from app.data.db import Database

    with app.app_context():
        db = Database(app.config)

        venues = db.list_venues(keyword="") or []
        if venues:
            vid = venues[0]["venue_id"]
            check("venue_detail", client.get(f"/venues/{vid}"))
            days = db.list_days_for_venue(vid) or []
            if days:
                check(
                    "venue_detail?day=",
                    client.get(f"/venues/{vid}?day={days[0]}"),
                )
                # 用该日期下真实存在的时段
                time_no = "19:00-20:00"
                fields = db.list_field_rows_for_venue_day(vid, days[0]) or []
                if fields:
                    time_no = fields[0]["time_no"]
                check(
                    "book_form",
                    client.get(
                        f"/venues/{vid}/book?day={days[0]}&time_no={time_no}"
                    ),
                )
        else:
            print("  (venues 表为空，跳过场馆相关页面)")

        jobs = db.list_booking_jobs_for_admin() or []
        if jobs:
            jid = jobs[0]["job_id"]
            check("task_detail", client.get(f"/tasks/{jid}"))
        else:
            print("  (无任务记录，跳过任务详情页)")

        # 我的场次详情页需要真实 sync_id
        rows = db.list_user_order_sync_rows(admin_user) or []
        if rows:
            sid = rows[0]["sync_id"]
            check("my_court_detail", client.get(f"/my-courts/{sid}"))
        else:
            print("  (admin 无同步订单记录，跳过我的场次详情页)")

        # 场馆收藏页
        faves = db.list_favorite_venues(admin_user) or []
        if faves:
            check("favorites(有数据)", client.get("/favorites"))
        else:
            print("  (admin 无收藏场馆，favorites 页已测空态)")

    print("\n== 登出 ==")
    check("GET /logout", client.get("/logout", follow_redirects=True))

    print("\n==========")
    if failures:
        print(f"冒烟测试失败项 {len(failures)}：")
        for f in failures:
            print("  -", f)
        return 1
    print("冒烟测试全部通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
