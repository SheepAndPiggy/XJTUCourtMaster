#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HTTP 冒烟测试：直接打生产/本地 gunicorn 的 HTTP 端口，验证修改后的代码。

与 scripts/smoke_test.py 的区别：
- smoke_test.py 是在本进程里 create_app() 再用测试客户端（需要抢调度器锁、
  独占 MySQL 连接，生产在跑时会拒绝运行）。
- 本脚本只发真实 HTTP 请求，不启动应用、不碰调度器锁、不写任何业务数据，
  因此可以放心地对"正在运行的 gunicorn"做全链路验证（nginx/端口/模板/路由/CSRF/
  登录态/数据库读取 全部经过真实代码路径）。

安全设计：
- 全程只 GET；登录 /logout 仅修改本脚本自己的 session cookie。
- 用户名/密码从 .env 读取（ADMIN_USERNAME / ADMIN_PASSWORD），脚本不打印凭据。
- 模拟浏览器 CSRF 流程：先 GET 拿会话 cookie 与隐藏 _csrf_token，再带 cookie
  和 token 提交登录表单，完全绕过 CSRF 拦截。

用法：
    python3 scripts/smoke_http.py [BASE_URL] [--timeout 秒]
    默认 BASE_URL=http://127.0.0.1:5000
    例：python3 scripts/smoke_http.py http://100.71.30.26:5000
"""
from __future__ import annotations

import argparse
import html.parser
import http.cookiejar
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]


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


class _CsrfParser(html.parser.HTMLParser):
    """从 HTML 里抽取 <input name="_csrf_token" value="..."> 的值。"""

    def __init__(self) -> None:
        super().__init__()
        self.csrf_token: str | None = None

    def handle_starttag(self, tag, attrs):
        if tag != "input":
            return
        attrs = dict(attrs)
        if attrs.get("name") == "_csrf_token" and attrs.get("value"):
            self.csrf_token = attrs["value"]


def main() -> int:
    ap = argparse.ArgumentParser(description="HTTP 冒烟测试")
    ap.add_argument("base_url", nargs="?", default="http://127.0.0.1:5000")
    ap.add_argument("--timeout", type=float, default=15.0)
    args = ap.parse_args()

    base = args.base_url.rstrip("/")
    load_dotenv_file(BASE_DIR / ".env")
    admin_user = os.environ.get("ADMIN_USERNAME", "admin")
    admin_pass = os.environ.get("ADMIN_PASSWORD", "")

    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(jar),
        urllib.request.HTTPRedirectHandler(),  # 自动跟随 302
    )

    failures: list[str] = []

    def check(name: str, method: str, path: str, *, expect: int = 200,
              data: dict | None = None, headers: dict | None = None,
              no_redirect: bool = False) -> str | None:
        """发请求并断言状态码。返回响应 body（文本）或 None。"""
        url = base + path
        hdrs = {"User-Agent": "smoke_http/1.0", **({} if headers is None else headers)}
        body = None
        if data is not None:
            body = urllib.parse.urlencode(data).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        try:
            with opener.open(req, timeout=args.timeout) as resp:
                status = resp.status
                text = resp.read().decode("utf-8", "replace")
                if no_redirect:
                    # 只取首个跳转状态
                    pass
        except urllib.error.HTTPError as exc:
            status = exc.code
            text = exc.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            print(f"  [FAIL] {method} {path} 请求异常: {exc}")
            failures.append(f"{name} -> 异常 {exc}")
            return None

        ok = status == expect
        mark = "OK " if ok else "FAIL"
        print(f"  [{mark}] {status}  {method} {path}")
        if not ok:
            snippet = re.sub(r"\s+", " ", text)[:120]
            failures.append(f"{name} -> HTTP {status} ({snippet})")
            return text
        return text

    print(f"\n== 冒烟测试目标: {base} ==")

    print("\n-- 无需登录 --")
    check("health", "GET", "/health")
    check("guide", "GET", "/guide")
    check("login_page", "GET", "/login")

    print("\n-- 未登录访问受保护页应重定向到 /login --")
    # urllib 默认跟随 302，因此判断"最终落在哪个 URL"而不是只看状态码
    url = base + "/tasks"
    req = urllib.request.Request(url, headers={"User-Agent": "smoke_http/1.0"})
    try:
        with opener.open(req, timeout=args.timeout) as resp:
            status = resp.status
            final_url = resp.geturl()
    except urllib.error.HTTPError as exc:
        status = exc.code
        final_url = exc.geturl() if hasattr(exc, "geturl") else ""
    ok = "/login" in final_url
    print(f"  [{'OK ' if ok else 'FAIL'}] {status}  GET /tasks 未登录 "
          f"{'重定向到 ' + final_url if ok else '(未重定向到登录页)'}")
    if not ok:
        failures.append(f"未登录 /tasks 应重定向到 /login，实际落在 {final_url}")

    print("\n-- 管理员登录（模拟浏览器 CSRF 流程）--")
    login_html = check("login_page(带token)", "GET", "/login")
    if login_html is None:
        print("  [FAIL] 拿不到登录页，无法登录，后续页面跳过")
        return 1
    parser = _CsrfParser()
    parser.feed(login_html)
    token = parser.csrf_token
    if not token:
        print("  [FAIL] 登录页里没找到 _csrf_token 隐藏字段")
        failures.append("登录页缺 _csrf_token")
        return 1

    resp_text = check(
        "login_submit",
        "POST",
        "/login",
        data={
            "username": admin_user,
            "password": admin_pass,
            "next": "",
            "_csrf_token": token,
        },
        expect=200,  # 登录成功一般 302 到首页；这里自动跟随后应 200
    )
    if resp_text is None:
        print("  [FAIL] 登录提交未按预期成功")
        return 1
    # 登录成功后的页面应包含用户名（去空白后判断）
    if re.search(r"退出|登出|logout", resp_text, re.I):
        print("  [OK ] 登录态已建立（页面含退出入口）")
    else:
        # 可能跳到了 MFA 验证页
        if "短信验证" in resp_text or "phone_code" in resp_text:
            print("  [WARN] 登录被短信验证拦截（MFA），后续管理员页面可能不可用")
        else:
            print("  [WARN] 登录后未检测到退出入口，请人工确认")

    print("\n-- 已登录页面 --")
    for name, path in [
        ("home", "/"),
        ("admin_dashboard", "/admin"),
        ("admin_allowlist", "/admin/allowlist"),
        ("admin_messages", "/admin/messages"),
        ("admin_booked_slots", "/admin/booked-slots"),
        ("favorites", "/favorites"),
        ("tasks", "/tasks"),
        ("my_courts", "/my-courts"),
        ("pending_mfa", "/mfa/pending"),
    ]:
        check(name, "GET", path)

    print("\n-- 数据相关页面（若表里有数据则自动取真实 ID）--")
    # 从任务页找出第一个 /tasks/<id> 链接
    tasks_html = ""
    url = base + "/tasks"
    try:
        with opener.open(url, timeout=args.timeout) as resp:
            tasks_html = resp.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        tasks_html = ""
    m = re.search(r'href="(/tasks/\d+)"', tasks_html)
    if m:
        check("task_detail", "GET", m.group(1))
    else:
        print("  (任务列表里没有任务链接，跳过任务详情页)")

    print("\n-- 登出 --")
    check("logout", "GET", "/logout", expect=200)

    print("\n==========")
    if failures:
        print(f"冒烟测试失败项 {len(failures)}：")
        for f in failures:
            print("  -", f)
        return 1
    print("HTTP 冒烟测试全部通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
