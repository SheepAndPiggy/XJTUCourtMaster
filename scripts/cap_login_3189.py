# -*- coding: utf-8 -*-
"""用 3125103189 真实登录，捕获完整响应结构（验证 refreshToken 是否存在）。
用户已授权打学校接口 + 用此账号测试。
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

from services import CompatUserCredictStore
from app.config.env import env_str
from app.config.sys_config import Urls
from app.service.crawler import (
    UserSession, encrypt_with_rsa, COURT_CLIENT_APP_ID,
)

config = {
    "DB_HOST": os.environ["DB_HOST"], "DB_PORT": os.environ["DB_PORT"],
    "DB_USER": os.environ["DB_USER"], "DB_PASSWORD": os.environ["DB_PASSWORD"],
    "DB_NAME": os.environ["DB_NAME"],
}
cred = CompatUserCredictStore(config)
U = "3125103189"
c = cred.load(U)
print(f"凭证: password={'有' if c.get('password') else '无'} device_id={'有' if c.get('device_id') else '无'} id_token={'有' if c.get('id_token') else '无'}")

username = str(c["username"] or U)
password = str(c["password"])
device_id = str(c["device_id"])

# 1. 探测 MFA
sess = UserSession()
cry_u = encrypt_with_rsa(username)
cry_p = encrypt_with_rsa(password)
print("\n[1] get_msa_state 探测 MFA...")
resp = sess.post(Urls.MFA_URL.value, params={"username": cry_u, "password": cry_p, "deviceId": device_id}, timeout=10)
print(f"    MFA_URL status={resp.status_code}")
try:
    mfa_data = resp.json()
    print(f"    MFA 完整响应: {json.dumps(mfa_data, ensure_ascii=False)[:600]}")
    need = mfa_data.get("data", {}).get("need")
    state = mfa_data.get("data", {}).get("state")
    print(f"    need(MFA需要)={need} state={state}")
except Exception as e:
    print(f"    MFA 响应非 JSON: {e} | {resp.text[:200]}")

if need:
    print("\n    → 该账号登录需要短信验证码，无法自动完成，跳过真实登录（仅解析响应结构）")
else:
    print("\n[2] 不需要 MFA，直接 passwordLogin...")
    resp2 = sess.post(Urls.LOGIN_URL.value, params={
        "username": cry_u, "password": cry_p, "deviceId": device_id,
        "appId": COURT_CLIENT_APP_ID, "mfaState": state,
    }, timeout=10)
    print(f"    LOGIN_URL status={resp2.status_code}")
    try:
        login_data = resp2.json()
        print(f"    登录完整响应（脱敏后）: {json.dumps(login_data, ensure_ascii=False)[:800]}")
        data = login_data.get("data") or {}
        print(f"\n    data 字段: {sorted(data.keys())}")
        print(f"    idToken 存在: {'idToken' in data}")
        print(f"    refreshToken 存在: {'refreshToken' in data}")
        print(f"    refreshToken 值: {str(data.get('refreshToken'))[:50]}")
    except Exception as e:
        print(f"    登录响应非 JSON: {e} | {resp2.text[:300]}")
cred.close()
