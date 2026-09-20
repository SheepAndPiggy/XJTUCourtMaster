# -*- coding: utf-8 -*-
"""验证 #16：probe_online 探测路径行为。

- 正常账号 3125332052：userOnlineDetect 返回 isAlive=true → 应复用本地会话，不重登
- 封号账号 3125103189：userOnlineDetect 返回"已过期" → 应触发重登（会抛 MFA，需捕获）
只调用 userOnlineDetect（学校允许的轻量探测），不实际执行密码登录。
"""
import os, sys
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

from services import LegacyRuntime, MFARequiredError

config = {
    "DB_HOST": os.environ["DB_HOST"], "DB_PORT": os.environ["DB_PORT"],
    "DB_USER": os.environ["DB_USER"], "DB_PASSWORD": os.environ["DB_PASSWORD"],
    "DB_NAME": os.environ["DB_NAME"],
}

# 用 3125332052（正常账号）验证：探测应返回有效，复用会话不重登
with LegacyRuntime(config) as rt:
    print("===== 验证 1：正常账号 3125332052（probe_online=True） =====")
    try:
        # 先确保内存里有从持久化恢复的会话
        sess = rt.manager.get_or_login("3125332052", force_relogin=False, validate=False)
        if sess:
            print(f"  本地会话恢复成功")
        else:
            print(f"  本地无会话")
        # probe_online 路径：get(validate=True) 会调 if_login（userOnlineDetect）
        sess2 = rt.manager.get_or_login("3125332052", force_relogin=False, validate=True)
        if sess2:
            print(f"  ✓ probe_online 探测通过：id_token 有效，复用会话（不重登）")
        else:
            print(f"  ✗ 探测失败，会话无效（会触发重登）")
    except MFARequiredError as e:
        print(f"  MFA 需要：{e.phone}（正常账号不应走到这）")

print()
with LegacyRuntime(config) as rt:
    print("===== 验证 2：封号账号 3125103189（probe_online=True） =====")
    try:
        sess = rt.manager.get_or_login("3125103189", force_relogin=False, validate=False)
        if sess:
            print(f"  本地会话恢复成功")
        sess2 = rt.manager.get_or_login("3125103189", force_relogin=False, validate=True)
        if sess2:
            print(f"  探测通过（意外：封号账号 id_token 仍有效？）")
        else:
            print(f"  ✓ 探测失败：id_token 已被学校判为过期，会触发重登（符合封号特征）")
    except MFARequiredError as e:
        print(f"  MFA 需要：{e.phone}（封号账号探测失败 → 重登 → MFA）——符合预期")
    except Exception as e:
        print(f"  异常：{type(e).__name__}: {e}")
print("\n（本次只探测 userOnlineDetect，未实际执行密码登录）")
