# -*- coding: utf-8 -*-
"""量化 AI 工具返回大小，定位"内容被截断"根因。"""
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

from services import Database, LegacyBookingBridge
from main import create_app

app = create_app()
config = dict(app.config)

# 找最近一个任务
db = Database(config)
rows = db.list_booking_jobs(test_username)
if not rows:
    # 用管理员的或任意
    rows = db._fetchall("SELECT job_id, user_key FROM booking_job ORDER BY job_id DESC LIMIT 5")
print("最近任务:", [(r.get("job_id"), r.get("user_key")) for r in rows[:5]])

bridge = LegacyBookingBridge("/opt/XJTUCourtMaster", config)

# 构造最小 ctx 来跑工具
class FakeCtx:
    is_admin = True
    current_user = "admin"
    def __init__(self, db, bridge, config):
        self.db = db
        self.job_manager = type("JM", (), {"bridge": bridge})()
        self.app_config = config

ctx = FakeCtx(db, bridge, config)

from llm_model.tool_wrappers import (
    tool_get_booking_job_detail, tool_get_booking_job_logs, tool_diagnose_booking_job,
    tool_list_booking_jobs, tool_get_user_summary,
)

# 对最近一个任务测各工具返回大小
if rows:
    job_id = int(rows[0]["job_id"])
    print(f"\n===== 测试任务 job_id={job_id} =====")
    for name, fn in [
        ("get_booking_job_detail", tool_get_booking_job_detail),
        ("get_booking_job_logs(30)", lambda ctx=ctx: tool_get_booking_job_logs(ctx=ctx, job_id=job_id, limit=30)),
        ("diagnose(80)", lambda ctx=ctx: tool_diagnose_booking_job(ctx=ctx, job_id=job_id, log_limit=80)),
        ("diagnose(200)", lambda ctx=ctx: tool_diagnose_booking_job(ctx=ctx, job_id=job_id, log_limit=200)),
        ("list_booking_jobs", lambda ctx=ctx: tool_list_booking_jobs(ctx=ctx, user_key=str(rows[0]["user_key"]), limit=20)),
    ]:
        try:
            result = fn()
            s = json.dumps(result, ensure_ascii=False, default=str)
            print(f"  {name}: {len(s)} 字符, {len(s)//4} tokens(估)")
        except Exception as e:
            print(f"  {name}: 异常 {e}")
db.close()
