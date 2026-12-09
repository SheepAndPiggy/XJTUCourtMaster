# -*- coding: utf-8 -*-
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services import Database

CASE = "A" * 300  # 超长字符串

def run(sql, params):
    return Database._clip_long_params(sql, list(params))

ok = True
def check(name, sql, params, expect_truncated_idx):
    """expect_truncated_idx: 应被截断的参数下标集合"""
    out = run(sql, params)
    for i in range(len(params)):
        v = params[i]
        should = i in expect_truncated_idx and isinstance(v, str) and len(v) > 255
        got = isinstance(out[i], str) and len(out[i]) == 255
        status = "OK" if (got == should) else "FAIL"
        global ok
        if status == "FAIL": ok = False
        print(f"  [{status}] param{i}: {'截断' if got else '保留'} (期望{'截断' if should else '保留'})  {name}")
    print()

# 1. ai_chat_message INSERT —— 绝不截断（核心修复目标）
check("ai_chat_message INSERT",
    """INSERT INTO ai_chat_message (session_id, role, content, reasoning_content, tool_calls_json, tool_call_id) VALUES (%s, %s, %s, %s, %s, %s)""",
    ["sess", "tool", CASE, None, "[" + CASE + "]", "tc1"], set())

# 2. booking_job UPDATE last_message —— 截断参数1
check("booking_job UPDATE last_message",
    "UPDATE booking_job SET status = %s, last_message = %s, updated_at = CURRENT_TIMESTAMP WHERE job_id = %s",
    ["BOOKING", CASE, 5], {1})

# 3. heartbeat IF(%s='', last_message, %s) —— 两个 %s 都绑定 last_message，都截断
check("heartbeat last_message IF",
    "UPDATE booking_job SET updated_at = CURRENT_TIMESTAMP, last_message = IF(%s = '', last_message, %s) WHERE job_id = %s AND status = 'BOOKING'",
    [CASE, CASE, 7], {0, 1})

# 4. user_booked_slot INSERT：result_message(截断) + raw_result_json(不截断)
check("user_booked_slot INSERT result_message+raw_json",
    """INSERT INTO user_booked_slot (user_key, source_job_id, venue_id, venue_name, target_day, time_no, field_id, display_name, order_id, result_message, price, start_at, end_at, order_created_at, raw_result_json) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
    ["u", 1, 2, "v", "2026-09-20", "18:00", "f1", "name", "ord", CASE, "10.0", "2026-09-20 18:00:00", "2026-09-20 19:00:00", "2026-09-20 18:00:00", "{" + CASE + "}"], {9})

# 5. pending_mfa_login INSERT（VALUES 混字面量，last_message 为字面 NULL 不占参数）
check("pending_mfa_login INSERT (last_message literal NULL)",
    """INSERT INTO pending_mfa_login (challenge_id, purpose, username, password, device_id, mfa_state, gid, phone, next_url, expire_at, session_state, browser_nonce, status, last_message, phone_code, code_source, raw_sms_json, resolved_at, code_received_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'PENDING', NULL, NULL, NULL, NULL, NULL, NULL)""",
    ["c1", "login", "user", "pass", "dev", "st", "g", "phone", "next", "2026-09-20 12:00:00", "{}", "nonce"], set())

# 6. pending_mfa_login UPDATE：last_message(截断) + raw_sms_json(不截断)
check("pending_mfa_login UPDATE last_message+raw_sms_json",
    """UPDATE pending_mfa_login SET status = %s, last_message = %s, phone_code = COALESCE(%s, phone_code), code_source = COALESCE(%s, code_source), raw_sms_json = COALESCE(%s, raw_sms_json), resolved_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE challenge_id = %s""",
    ["SUCCESS", CASE, "123456", "sms", "{" + CASE + "}", "c1"], {1})

# 7. slot_profile_stat INSERT 含 last_message 列 —— 只截最后一个
check("slot_profile_stat INSERT last_message",
    """INSERT INTO booking_slot_profile_stat (venue_id, weekday, time_no, total_count, success_count, finished_count, occupied_count, login_expired_count, null_result_count, unknown_count, immediate_count, last_status, last_message) VALUES (%s, %s, %s, 1, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
    [1, 0, "18:00", 1, 0, 0, 0, 0, 0, 0, "SUCCESS", CASE], {11})

print("=" * 50)
print("总体结果:", "全部通过 ✅" if ok else "存在失败 ❌")
def test_clip_long_params():
    assert ok


if __name__ == "__main__":
    sys.exit(0 if ok else 1)
