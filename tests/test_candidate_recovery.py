from contextlib import nullcontext
from datetime import datetime
from threading import Barrier, current_thread
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

from app.config.sys_config import Urls
from app.data.data import BookingResult
from services import LegacyBookingBridge, describe_booking_outcome
from test_booking_candidates import DAY, TIME_NO, FakeRuntime, _raw_field
from test_booking_runtime import run_loop


def selection():
    fields = [dict(field_id=str(i), stock_id=88, display_name=f"场地{i}", time_no=TIME_NO,
                   target_day=str(DAY)) for i in (12, 13)]
    return dict(task_kind="candidate", field_id=None, field_ids=["12", "13"],
                candidate_time_groups=[dict(time_no=TIME_NO, field_ids=["12","13"])],
                _creation_snapshot=dict(candidates=fields))


def run(pay, lanes=1, payload=None):
    clock = [datetime(2026, 12, 9, 8, 39, 50, tzinfo=ZoneInfo("Asia/Shanghai"))]
    return run_loop(pay=pay, parallel=lanes, fixed=True, clock=clock, selection=payload or selection())


def receipt(msg):
    return BookingResult.from_dict({"result": "1" if msg=="预订成功" else "0", "message":msg})


def test_2205_two_courts_same_stock_mixed_replies():
    gates = {k: Barrier(3, timeout=4) for k in ("12","13")}
    def pay(*args, **kwargs):
        gates[args[2]].wait()
        return receipt("已被预订" if current_thread().name.endswith("-1") else "数据有误，请重新预订")
    result = run(pay, lanes=3)
    trace = result["submission_trace"]
    assert result["rounds"] == 2 and len(trace) == 6
    assert -1000 <= trace[0]["dispatch_ms"] < -900
    assert trace[1]["dispatch_ms"] >= 0 and trace[2]["dispatch_ms"] >= 100
    assert [t["field_id"] for t in trace] == ["12"]*3 + ["13"]*3
    assert result["attempt_counters"]["missing_cached_candidates"] == 0
    assert describe_booking_outcome(result)["code"] == "CANDIDATES_EXHAUSTED"
    assert "4 次数据错误" in result["message"]


def test_302_then_private_read_only_uses_exact_url_and_owner():
    bridge = LegacyBookingBridge(".")
    payload = dict(selection(), user_key="local", court_id=42, target_day=str(DAY))
    runtime = Mock()
    session = runtime.manager.load.return_value
    session.get.return_value.status_code = 200
    rows = [_raw_field(i, i) for i in (12,13)]
    for row in rows:
        row.update(stockid=88, sname="场地"+row["id"])
    session.get.return_value.json.return_value = dict(result=1,object=rows)
    bridge.runtime = lambda: nullcontext(runtime)
    with patch("services.requests.get") as get:
        get.return_value.status_code = 302
        get.return_value.headers = {"Location":"https://login.xjtu.edu.cn/cas/login?service=private"}
        detail = {}
        assert bridge.check_frozen_slots(payload,detail) == "unavailable"
        assert detail["reason"] == "HTTP_302_login" and "private" not in str(detail)
        assert bridge.check_frozen_slots(payload,{"session_check":True}) == "matched"
        assert bridge.check_frozen_slots(dict(payload,user_key="other")) == "unavailable"
    session.get.assert_called_once_with(Urls.FIELD_URL.value, params={"serviceid":"42","s_date":str(DAY)},
                                         timeout=(1,2),allow_redirects=False)
    runtime.manager.load.assert_called_once_with("local",validate=False)
    session.post.assert_not_called()


def test_empty_or_conflicting_snapshot_never_adds_courts():
    bridge = LegacyBookingBridge(".")
    payload = dict(selection(), court_id=42, target_day=str(DAY), time_no=TIME_NO)
    items = payload["_creation_snapshot"]["candidates"]
    items.extend([dict(items[0],field_id="11"),dict(items[1],time_no="09:00-10:00"),items[0]])
    fields = bridge._load_target_fields_from_db(FakeRuntime(), payload, execution=True)
    assert [f.field_id for f in fields]==["12","13"]
    items.clear()
    assert bridge._load_target_fields_from_db(FakeRuntime(), payload, execution=True)==[]
    del payload["_creation_snapshot"]
    payload["candidate_time_groups"][0]["field_ids"].append("11")
    fields = bridge._load_target_fields_from_db(FakeRuntime(), payload, execution=True)
    assert [f.field_id for f in fields] == ["12","13"]


def test_single_lane_candidate_retries_only_frozen_court_on_missing_preflight():
    calls = []
    def pay(*args, **kwargs):
        calls.append(args[2])
        return receipt("预订成功" if len(calls)==2 else "数据有误，请重新预订")
    result = run(pay)
    assert calls == ["12","12"] and result["status"] == "SUCCESS"
    first,second = result["submission_trace"]
    assert first["dispatch_ms"] < -900 and first["retry_basis"]=="snapshot"
    assert second["data_retry"] and second["dispatch_ms"]>=0


def test_2208_fixed_unavailable_preflight_uses_frozen_id_once():
    payload = selection()
    payload.update(task_kind="single",field_id="12",field_ids=["12"],candidate_time_groups=[])
    result = run(lambda *a,**k:receipt("数据有误，请重新预订"),payload=payload)
    assert [t["field_id"] for t in result["submission_trace"]]==["12","12"]
    assert result["status"]=="FINISHED"


def test_all_data_rejected_moves_to_next_permitted_choice_after_one_retry():
    calls = []
    def pay(*args, **kwargs):
        calls.append(args[2])
        return receipt("数据有误，请重新预订" if args[2]=="12" else "预订成功")
    assert run(pay)["status"]=="SUCCESS"
    assert calls==["12","12","13"]


@pytest.mark.parametrize("message,kind", [("网络有误，请稍后重新预订","ServerNetworkError"),
                                          ("验证码有误！","VerificationRejected")])
def test_unclear_business_message_keeps_confirmation_path(message,kind):
    result = run(lambda *a,**k:receipt(message))
    assert result["status"]=="AWAITING_ORDER" and result["attempts"]==1
    assert result["submission_trace"][0]["error_type"]==kind


def test_scheduler_rechecks_redirect_once_without_touching_task():
    from services import BackgroundJobManager
    m = object.__new__(BackgroundJobManager)
    m.config = {}
    m.scheduler_enabled = True
    m.scheduler = Mock()
    m.bridge = LegacyBookingBridge(".")
    db = Mock()
    m._db = lambda: db
    payload = dict(selection(), user_key="local", court_id=42, target_day=str(DAY))
    row = dict(status_raw="PREPARED", open_day="2099-01-01", payload=payload)
    db.get_booking_job.return_value = row
    runtime = Mock()
    session = runtime.manager.load.return_value
    m.bridge.runtime = lambda: nullcontext(runtime)
    with patch("services.requests.get") as get:
        get.return_value.status_code = 302
        get.return_value.headers = {"Location":"https://outside.invalid/?secret=abc"}
        session.get.return_value = get.return_value
        m._check_slot_snapshot(db, row, 9, retry=False)
        args = m.scheduler.add_job.call_args.kwargs["args"]
        assert args == [9, True]
        m._retry_slot_check(*args)
        assert get.call_count == 1 and session.get.call_count == 1
    assert m.scheduler.add_job.call_count == 1
    assert "secret" not in str(db.add_job_log.call_args_list)
    assert {c[0] for c in db.method_calls} == {"get_booking_job","add_job_log","close"}


def test_cross_time_candidates_require_the_exact_pair():
    bridge = LegacyBookingBridge(".")
    payload = dict(selection(), court_id=42, target_day=str(DAY), time_no=TIME_NO)
    other="20:01-21:00"
    payload["candidate_time_groups"]=[dict(time_no=TIME_NO,field_ids=["12"]),
                                      dict(time_no=other,field_ids=["13"])]
    items=payload["_creation_snapshot"]["candidates"]
    items.append(dict(items[1],time_no=other))
    fields=bridge._load_target_fields_from_db(FakeRuntime(),payload,execution=True)
    assert [(f.field_id, f.time_no) for f in fields]==[("12",TIME_NO),("13",other)]


def test_live_id_mismatch_does_not_authorize_data_retry():
    payload=selection()
    payload.update(task_kind="single",field_id="12",field_ids=["12"],candidate_time_groups=[])
    with patch("services.LegacyBookingBridge._slot_verified",return_value=False):
        result=run(lambda *a,**k:receipt("数据有误，请重新预订"),payload=payload)
    assert result["attempts"]==1 and result["status"]=="FINISHED"


def test_unknown_receipt_on_recovery_never_switches_courts():
    calls=[]
    def pay(*args, **kwargs):
        calls.append(args[2])
        return receipt("数据有误，请重新预订") if len(calls)==1 else None
    result=run(pay)
    assert calls==["12","12"] and result["status"]=="AWAITING_ORDER"
