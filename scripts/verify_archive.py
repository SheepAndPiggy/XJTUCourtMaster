# -*- coding: utf-8 -*-
"""验证 #18 软删除归档：创建测试任务 → 删除（归档）→ 验证归档表有数据。

用 XJTU_TEST_USERNAME 指定的测试账号创建后立即删除。
此历史脚本含固定测试日期，执行前必须调整日期并使用隔离测试数据库。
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

import pymysql
conn = pymysql.connect(host=os.environ["DB_HOST"], port=int(os.environ["DB_PORT"]),
    user=os.environ["DB_USER"], password=os.environ["DB_PASSWORD"],
    database=os.environ["DB_NAME"], charset="utf8mb4", autocommit=False)
cur = conn.cursor(pymysql.cursors.DictCursor)
def q(sql, *a):
    cur.execute(sql, a); return cur.fetchall()

from services import Database

U = test_username
db = Database({
    "DB_HOST": os.environ["DB_HOST"], "DB_PORT": os.environ["DB_PORT"],
    "DB_USER": os.environ["DB_USER"], "DB_PASSWORD": os.environ["DB_PASSWORD"],
    "DB_NAME": os.environ["DB_NAME"],
})

print("===== 1. 创建测试任务（安全日期 9-23，纯本地） =====")
payload = {
    "user_key": U,
    "court_id": 101,
    "target_day": "2026-09-23",
    "time_no": "19:31-20:30",
    "advance_day": 2,
    "field_id": None,
    "display_name": None,
    "code_name": None,
    "num": None,
    "field_priority": "",
    "force_relogin": False,
    "parallel_submitters": 1,
    "note": "软删除验证-测试",
}
try:
    job_id = db.create_booking_job(
        user_key=U,
        venue_id=101,
        target_day="2026-09-23",
        open_day="2026-09-21",
        time_no="19:31-20:30",
        field_id=None,
        display_name=None,
        payload=payload,
        prepare_run_at="2026-09-21 08:20:00",
        booking_run_at="2026-09-21 08:39:15",
        note="软删除验证-测试",
    )
    print(f"  创建成功 job_id={job_id}")
except Exception as e:
    print(f"  创建失败: {e}")
    sys.exit(1)

print("\n===== 2. 写入一条测试日志 =====")
try:
    db.add_job_log(job_id, "create", "INFO", "软删除验证日志")
    print("  日志写入成功")
except Exception as e:
    print(f"  日志写入失败: {e}")

print("\n===== 3. 删除（归档） =====")
db.delete_booking_job(job_id, delete_logs=True, archive=True)
print("  删除（归档）完成")

print("\n===== 4. 验证归档表 =====")
arch = q("SELECT job_id, user_key, status, note, archived_at FROM booking_job_archive WHERE job_id=%s", job_id)
print(f"  booking_job_archive: {arch}")
logs_arch = q("SELECT COUNT(*) c FROM booking_job_log_archive WHERE job_id=%s", job_id)
print(f"  booking_job_log_archive 日志数: {logs_arch[0]['c']}")
main_row = q("SELECT COUNT(*) c FROM booking_job WHERE job_id=%s", job_id)
print(f"  主表 booking_job 残留: {main_row[0]['c']}")
main_log = q("SELECT COUNT(*) c FROM booking_job_log WHERE job_id=%s", job_id)
print(f"  主表 booking_job_log 残留: {main_log[0]['c']}")

print("\n===== 5. 归档查询 API =====")
archived = db.list_archived_booking_jobs(user_key=U, limit=5)
print(f"  list_archived_booking_jobs 返回 {len(archived)} 条")
for a in archived[:3]:
    print(f"    #{a['id']} {a['user_key']} {a['target_day']} {a['time_no']} {a['status']}")

print("\n===== 6. 删除归档数据（清理测试痕迹） =====")
with conn.cursor() as c2:
    c2.execute("DELETE FROM booking_job_log_archive WHERE job_id=%s", (job_id,))
    c2.execute("DELETE FROM booking_job_archive WHERE job_id=%s", (job_id,))
conn.commit()
print("  测试归档数据已清理")

db.close()
conn.close()
print("\n软删除验证完成 ✓")
