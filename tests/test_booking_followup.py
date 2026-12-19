from datetime import datetime, timedelta
import json
from unittest.mock import Mock, patch

from services import BackgroundJobManager, Database, LegacyBookingBridge
from test_court_pages import logged_in
from test_booking_candidates import DAY, TIME_NO, _raw_field


def test_failed_lookup_is_short_lived_and_snapshot_stays_intact():
    bridge = LegacyBookingBridge(".")
    field = dict(target_day=str(DAY), time_no=TIME_NO, field_id="12", stock_id=12, display_name="2号场")
    payload = dict(court_id=42, target_day=str(DAY), _creation_snapshot={"candidates":[field]})
    original = json.dumps(payload)
    with patch("services.requests.get") as get, patch("services.pytime.monotonic") as clock:
        clock.return_value = 100
        get.return_value.status_code = 503
        info = {}
        assert bridge.check_frozen_slots(payload, info) == "unavailable"
        assert info["reason"] == "HTTP_503"
        assert bridge.check_frozen_slots(payload, info) == "unavailable" and info["cached"]
        clock.return_value = 106
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"result":1, "object":[_raw_field(2,12)]}
        assert bridge.check_frozen_slots(payload, info) == "matched"
        assert get.call_count == 2 and not info["cached"]
        clock.return_value = 180
        assert bridge.check_frozen_slots(payload, info) == "matched" and info["cached"]
    assert original == json.dumps(payload)


def test_preflight_one_retry_and_no_task_writes():
    m = object.__new__(BackgroundJobManager)
    m.config = {}
    m.scheduler_enabled = True
    m.scheduler = Mock()
    m.bridge = Mock()
    m.bridge.check_frozen_slots.return_value = "unavailable"
    db = Mock()
    m._db = lambda: db
    row = dict(status_raw="PREPARED", open_day="2099-01-01", payload={})
    db.get_booking_job.return_value = row
    m._check_slot_snapshot(db, row, 9, retry=False)
    m._retry_slot_check(9)
    assert m.scheduler.add_job.call_count == 1
    assert db.add_job_log.call_count == 2
    assert {call[0] for call in db.method_calls} == {"get_booking_job","add_job_log","close"}
    row["status_raw"] = "CANCELLED"
    m._retry_slot_check(9)
    assert m.bridge.check_frozen_slots.call_count == 2


def test_payment_check_batches_by_account_and_never_marks_stale_order_paid():
    m = object.__new__(BackgroundJobManager)
    m.config = {}
    m.bridge = Mock()
    db = Mock()
    m._db = lambda: db
    db.due_payment_checks.return_value = [dict(user_key="a",job_id=i) for i in (1,2)]
    cutoff = datetime(2026,12,19,9,10)
    db.task_payments.return_value = {
        1:dict(pay_expire_at=cutoff,synced_at=cutoff+timedelta(minutes=2),order_status=1),
        2:dict(pay_expire_at=cutoff,synced_at=cutoff-timedelta(minutes=10),order_status=0)}
    m.bridge.sync_user_orders.return_value = {"ok": True}
    with patch("services.datetime") as dt:
        dt.now.return_value = cutoff
        m._check_due_payments()
    m.bridge.sync_user_orders.assert_called_once_with(user_key="a",force_relogin=False)
    assert [c.args[2] for c in db.add_job_log.call_args_list] == ["INFO","WARNING"]
    db.mark_booking_run.assert_not_called()


def test_task_list_separates_created_and_paid_and_groups_lanes(logged_in):
    web, client, db = logged_in
    db.list_booking_jobs.return_value = [dict(id=i,status_raw="SUCCESS") for i in (1,2,3)]
    db.task_payments.return_value = {1:dict(order_status=1,price=10),
        2:dict(order_status=0,price=10,pay_expire_at=datetime.now()-timedelta(minutes=1)),
        3:dict(order_status=2,price=10)}
    db._fetchall.return_value = [dict(lanes=lanes,detail_json=json.dumps(dict(
        submission_trace=[dict(lane=1,response="SUCCESS",round=1)]))) for lanes in (1,3)]
    db.lane_history.return_value = Database.lane_history(db,"demo")
    html = client.get("/tasks").get_data(as_text=True)
    for text in ["已创建 3 单", "校方已完成 1 单", "待支付或待核实 1 单", "已取消 1 单",
                 "已过支付截止时间，待核实", "1 路模式", "3 路模式"]:
        assert text in html


def test_progress_does_not_expose_someone_elses_receipt(logged_in):
    web,client,db = logged_in
    db.get_booking_job.return_value = dict(user_key="other",status_raw="BOOKING")
    assert client.get("/tasks/9/progress").status_code == 404
    db.get_booking_job.return_value = dict(id=9,user_key="demo",status_raw="BOOKING",last_message="已收到下单回执")
    db.list_job_logs.return_value = []
    assert client.get("/tasks/9/progress").json == {"active":True,"receipt":True}
    assert "receipt-progress" in client.get("/tasks/9").get_data(as_text=True)


def test_http_diagnostics_only_expose_timing_and_safe_metadata():
    import requests
    from app.service.crawler import UserSessionManager
    manager = Mock()
    manager.get_captcha_result.return_value = ("fixture", [{"t":1}], None)
    response = requests.Response()
    response.status_code = 404
    response.headers.update({"Content-Type":"text/plain; charset=utf-8", "Set-Cookie":"sensitive"})
    response.elapsed = timedelta(milliseconds=12)
    response._content = b"private body"
    session = Mock()
    session.post.return_value = response
    stats = {}
    result = UserSessionManager.pay_field(manager, "test", 42, 12, 12, do_jump=False,
                                          session_override=session, transport=stats)
    assert result.message == "__network_error__:HTTP404"
    assert stats.pop("total_ms") >= 0
    assert stats == dict(http_status=404, headers_ms=12, content_type="text/plain", body_bytes=12)


def test_throttled_lookup_does_not_schedule_another_check():
    m = object.__new__(BackgroundJobManager)
    m.config = {}
    m.scheduler_enabled = True
    m.scheduler = Mock()
    m.bridge = LegacyBookingBridge(".")
    db = Mock()
    row = dict(open_day="2099-01-01", payload={"court_id":42, "target_day":str(DAY),
               "_creation_snapshot":{"candidates":[{"field_id":"12"}]}})
    with patch("services.requests.get") as get:
        get.return_value.status_code = 429
        m._check_slot_snapshot(db, row, 9, retry=False)
    m.scheduler.add_job.assert_not_called()
    assert db.add_job_log.call_args.args[-1]["reason"] == "HTTP_429"
