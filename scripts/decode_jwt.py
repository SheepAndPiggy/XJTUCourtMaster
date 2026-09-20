# -*- coding: utf-8 -*-
"""解码 user_cred 中 id_token 的 JWT，查看过期时间等 claims。"""
import os, sys, json, base64, datetime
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

import pymysql
conn = pymysql.connect(host=os.environ["DB_HOST"], port=int(os.environ["DB_PORT"]),
    user=os.environ["DB_USER"], password=os.environ["DB_PASSWORD"],
    database=os.environ["DB_NAME"], charset="utf8mb4")
cur = conn.cursor()
cur.execute("SELECT username, id_token, updated_at FROM user_cred WHERE id_token IS NOT NULL ORDER BY updated_at DESC LIMIT 3")
rows = cur.fetchall()
now = int(datetime.datetime.now().timestamp())
for u, tok, upd in rows:
    print(f"\n===== 账号 {u} (id_token 更新于 {upd}) =====")
    try:
        parts = tok.split(".")
        if len(parts) < 2:
            print("  不是标准 JWT")
            continue
        p = parts[1]
        p += "=" * (-len(p) % 4)
        data = json.loads(base64.urlsafe_b64decode(p))
        exp = data.get("exp")
        if exp:
            remain = (exp - now) / 3600.0
            print(f"  exp = {exp} ({datetime.datetime.fromtimestamp(exp)})")
            print(f"  距现在还有 {remain:.1f} 小时")
            print(f"  iat = {data.get('iat')}")
        print(f"  iss = {data.get('iss')}")
        print(f"  deviceId 匹配 = {data.get('deviceId')}")
        print(f"  userNo = {data.get('ATTR_userNo')}")
    except Exception as e:
        print(f"  解码失败: {e}")
conn.close()
