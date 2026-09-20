# -*- coding: utf-8 -*-
"""用 3125103189 的 id_token 探测 userOnlineDetect，确认登录态探测接口的响应结构。"""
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
from app.config.sys_config import Urls
from app.service.crawler import UserSession, COURT_CLIENT_APP_ID

config = {
    "DB_HOST": os.environ["DB_HOST"], "DB_PORT": os.environ["DB_PORT"],
    "DB_USER": os.environ["DB_USER"], "DB_PASSWORD": os.environ["DB_PASSWORD"],
    "DB_NAME": os.environ["DB_NAME"],
}
cred = CompatUserCredictStore(config)
U = "3125103189"
c = cred.load(U)
username = str(c["username"] or U)
device_id = str(c["device_id"])
id_token = str(c["id_token"] or "")

sess = UserSession()
params = {"appId": COURT_CLIENT_APP_ID, "deviceId": device_id, "username": username}
headers = {"x-id-token": id_token}
print("[probe] userOnlineDetect...")
resp = sess.post(Urls.IF_LOGIN_URL.value, headers=headers, params=params, timeout=10)
print(f"  status={resp.status_code}")
try:
    data = resp.json()
    print(f"  完整响应: {json.dumps(data, ensure_ascii=False)[:600]}")
    alive = data.get("data", {}).get("isAlive")
    print(f"  isAlive = {alive}")
except Exception as e:
    print(f"  响应非JSON: {e} | {resp.text[:300]}")
cred.close()
