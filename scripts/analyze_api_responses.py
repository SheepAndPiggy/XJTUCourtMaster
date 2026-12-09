# -*- coding: utf-8 -*-
"""深度解析学校接口返回结构，用于优化抢场流程。

用 XJTU_TEST_USERNAME 指定的测试账号走读取链路（建立会话 → 获取场馆101场次 → 获取验证码），
捕获并打印每个接口的完整返回结构，重点分析：
- findOkArea 场次返回（remain/stock_status 等可优化字段）
- /gen 验证码返回（滑块参数）
- 不提交预订（避免风险）
"""
import os, sys, json
from pathlib import Path
sys.path.insert(0, "/opt/XJTUCourtMaster")
os.chdir("/opt/XJTUCourtMaster")

def load_dotenv_file(path):
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line: continue
        k, _, v = line.partition("="); k=k.strip(); v=v.strip()
        if (v.startswith('"') and v.endswith('"')) or (v.startswith("'") and v.endswith("'")): v=v[1:-1]
        os.environ.setdefault(k, v)
load_dotenv_file("/opt/XJTUCourtMaster/.env")
test_username = os.environ["XJTU_TEST_USERNAME"]

from services import LegacyRuntime, LegacyBookingBridge
from app.config.sys_config import Urls

config = {
    "DB_HOST": os.environ["DB_HOST"], "DB_PORT": os.environ["DB_PORT"],
    "DB_USER": os.environ["DB_USER"], "DB_PASSWORD": os.environ["DB_PASSWORD"],
    "DB_NAME": os.environ["DB_NAME"],
}
U = test_username

bridge = LegacyBookingBridge("/opt/XJTUCourtMaster", config)

# 1. 建立会话（probe_online 复用，若有效则不重登）
print("===== 1. 建立会话 =====")
with LegacyRuntime(config) as rt:
    sess = rt.manager.get_or_login(U, force_relogin=False, validate=False)
    print(f"  会话: {'有' if sess else '无'}")

# 2. 获取真实场馆 101 的场次（只读）
print("\n===== 2. 获取场馆101场次（只读） =====")
from datetime import date, timedelta
d = (date.today() + timedelta(days=3)).isoformat()  # 101 advanceday=2 → 3天后开放
print(f"  目标日期: {d}")
try:
    result = bridge.fetch_fields_for_day(
        user_key=U, venue_id=101, target_day=d,
        force_relogin=False, cache_only=False, retry_window_seconds=20,
    )
    print(f"  ok={result.get('ok')} count={result.get('count')} source={result.get('source')}")
    rows = result.get("rows") or []
    if rows:
        print(f"\n  首条场次原始结构:")
        print(json.dumps(rows[0], ensure_ascii=False, indent=2)[:1500])
        print(f"\n  全部字段名: {sorted(rows[0].keys())}")
        # 统计 remain 分布
        remains = [int(r.get("remain") or 0) for r in rows]
        print(f"  remain: min={min(remains)} max={max(remains)} 有余量={sum(1 for r in remains if r>0)}/{len(remains)}")
        stock_status = set(str(r.get("stock_status")) for r in rows)
        field_status = set(str(r.get("field_status")) for r in rows)
        print(f"  stock_status 取值: {stock_status}")
        print(f"  field_status 取值: {field_status}")
except Exception as e:
    print(f"  获取场次失败: {type(e).__name__}: {e}")

# 3. 获取验证码（只读，解析滑块返回）
print("\n===== 3. 获取验证码 /gen（只读） =====")
try:
    with LegacyRuntime(config) as rt:
        sess = rt.manager.get(U, validate=False)
        if sess:
            resp = sess.get(Urls.CAPTCHA_URL.value, timeout=10)
            print(f"  HTTP {resp.status_code}")
            try:
                data = resp.json()
                print(f"  /gen 返回顶层字段: {sorted(data.keys())}")
                print(f"  id: {str(data.get('id'))[:20]}...")
                captcha = data.get("captcha")
                if isinstance(captcha, dict):
                    print(f"  captcha 字段: {sorted(captcha.keys())}")
                    for k, v in captcha.items():
                        vs = str(v)
                        print(f"    {k}: {vs[:120]}")
                elif isinstance(captcha, str):
                    print(f"  captcha (str): {captcha[:120]}")
            except Exception as e:
                print(f"  /gen 非 JSON: {e} | {resp.text[:200]}")
        else:
            print("  无会话，跳过验证码")
except Exception as e:
    print(f"  验证码获取失败: {type(e).__name__}: {e}")

print("\n（只读解析完成，未提交任何预订）")
