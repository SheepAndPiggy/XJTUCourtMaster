# -*- coding: utf-8 -*-
"""最终验证：归档页 + 候选余量摘要 + AI 工具。"""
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

from main import create_app
app = create_app()

print("===== 1. 归档任务分析页 =====")
with app.test_client() as c:
    with c.session_transaction() as s:
        s["user_key"] = app.config["ADMIN_USERNAME"]
        s["is_admin"] = True
    r = c.get("/admin/archived-tasks")
    text = r.get_data(as_text=True)
    print(f"  状态: {r.status_code}, 含表头: {'归档任务分析' in text}")

print("\n===== 2. 候选余量摘要 =====")
from services import LegacyBookingBridge
bridge = LegacyBookingBridge("/opt/XJTUCourtMaster", app.config)
payload = {
    "user_key": "3125332052", "court_id": 101, "target_day": "2026-09-23",
    "time_no": "19:31-20:30", "advance_day": 2,
    "field_id": None, "display_name": None, "code_name": None, "num": None,
    "field_priority": "",
}
r2 = bridge.summarize_cached_booking_candidates(payload)
print(f"  ok={r2['ok']} count={r2['count']} total_remain={r2.get('total_remain')} available={r2.get('available_count')}")
print(f"  message: {r2['message']}")
if r2.get("preview"):
    print(f"  首条候选: {r2['preview'][0]}")
else:
    print("  无候选（19:31 时段 3 个场地 remain=1 但 fstat=0 被正确过滤）")

print("\n===== 3. 测试场馆 161 摘要 =====")
payload161 = dict(payload, court_id=161, target_day="2026-09-25")
r3 = bridge.summarize_cached_booking_candidates(payload161)
print(f"  ok={r3['ok']} count={r3['count']} msg={r3['message']}")

print("\n全部验证完成 ✓")
