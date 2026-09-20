# -*- coding: utf-8 -*-
"""探测测试场馆 161：尝试联网获取场次，解析学校接口返回。

用户已授权打学校接口。用正常账号 3125332052 的会话。
只读（获取场次/场馆列表），不提交预订。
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

from services import LegacyRuntime

config = {
    "DB_HOST": os.environ["DB_HOST"], "DB_PORT": os.environ["DB_PORT"],
    "DB_USER": os.environ["DB_USER"], "DB_PASSWORD": os.environ["DB_PASSWORD"],
    "DB_NAME": os.environ["DB_NAME"],
}
U = "3125332052"

with LegacyRuntime(config) as rt:
    print("===== 1. 获取场馆列表（真实网络请求） =====")
    try:
        venues = rt.manager.get_courts(user_key=U, random_choice=False, save=True)
        if venues:
            print(f"  获取到 {len(venues)} 个场馆")
            for v in venues:
                vid = getattr(v, "venue_id", None)
                name = getattr(v, "name", "")
                if str(vid) == "161" or "测试" in str(name):
                    print(f"  ★ 找到测试场馆: id={vid} name={name}")
        else:
            print("  未获取到场馆（可能不在开放时间窗口）")
    except Exception as e:
        print(f"  获取场馆失败: {type(e).__name__}: {e}")

    print("\n===== 2. 尝试获取测试场馆 161 的场次 =====")
    try:
        # 用未来 7 天内的日期（161 advanceday=7）
        from datetime import date, timedelta
        for i in range(1, 8):
            d = (date.today() + timedelta(days=i)).isoformat()
            fields = rt.manager.get_fields(U, d, 161, save=True, use_cache=False)
            if fields:
                print(f"  {d}: 获取到 {len(fields)} 个场次")
                for f in fields[:3]:
                    print(f"    field={f.field_id} {f.display_name} {f.time_no} remain={f.remain}")
            else:
                print(f"  {d}: 无场次")
    except Exception as e:
        print(f"  获取场次失败: {type(e).__name__}: {e}")
