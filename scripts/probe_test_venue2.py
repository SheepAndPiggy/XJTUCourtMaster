# -*- coding: utf-8 -*-
"""探测测试场馆 161：通过 bridge 建立会话后联网获取场馆和场次。"""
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

from services import LegacyRuntime, LegacyBookingBridge, Database

config = {
    "DB_HOST": os.environ["DB_HOST"], "DB_PORT": os.environ["DB_PORT"],
    "DB_USER": os.environ["DB_USER"], "DB_PASSWORD": os.environ["DB_PASSWORD"],
    "DB_NAME": os.environ["DB_NAME"],
}
U = "3125332052"

# 直接用 bridge 的方法（它会内部 ensure_booking_app_ready + 建立会话）
bridge = LegacyBookingBridge("/opt/XJTUCourtMaster", config)

print("===== 1. fetch_venues（联网获取场馆） =====")
try:
    result = bridge.fetch_venues(U)
    print(f"  ok={result.get('ok')} count={result.get('count')}")
    if result.get("ok"):
        # fetch_venues 返回的是 count，重新拉原始场馆看 161
        with LegacyRuntime(config) as rt:
            sess = rt.manager.get_or_login(U, force_relogin=False, validate=False)
            print(f"  会话: {'有' if sess else '无'}")
            # 直接调用 manager.get_courts 需要 session 在内存
            venues = rt.manager.get_courts(user_key=U, random_choice=False, save=True)
            if venues:
                for v in venues:
                    vid = getattr(v, "venue_id", None)
                    name = str(getattr(v, "name", ""))
                    if str(vid) == "161" or "测试" in name:
                        print(f"  ★ 测试场馆: id={vid} name={name} remain={getattr(v,'remain',None)}")
            else:
                print("  get_courts 返回空")
except Exception as e:
    print(f"  fetch_venues 失败: {type(e).__name__}: {e}")

print("\n===== 2. fetch_fields_for_day（联网获取 161 场次） =====")
from datetime import date, timedelta
for i in range(1, 6):
    d = (date.today() + timedelta(days=i)).isoformat()
    try:
        result = bridge.fetch_fields_for_day(
            user_key=U, venue_id=161, target_day=d,
            force_relogin=False, cache_only=False, retry_window_seconds=15,
        )
        print(f"  {d}: ok={result.get('ok')} count={result.get('count')} msg={(result.get('message') or '')[:60]}")
    except Exception as e:
        print(f"  {d}: 失败 {type(e).__name__}: {e}")
