"""Runtime timing and HTTP ownership regressions; transport is local-only."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.service.booking_runtime import BookingLaneSessions, BookingTiming
from app.service.crawler import UserSession


def test_early_send_does_not_move_nominal_open_or_slow_preopen_retries():
    nominal = datetime(2026, 12, 9, 8, 40, tzinfo=ZoneInfo('Asia/Shanghai'))
    timing = BookingTiming(nominal_open=nominal, send_lead_seconds=3.85)
    assert timing.submit_at == datetime(2026, 12, 9, 8, 39, 56, 150000,
                                       tzinfo=ZoneInfo('Asia/Shanghai'))
    # At 59.622 the school just rejected an early request: 378ms remain.
    bounds = []
    delay = timing.retry_wait(nominal - timedelta(seconds=0.378),
                             uniform=lambda low, high: bounds.append((low, high)) or high)
    assert bounds == [(0.05, 0.07)]
    assert delay == 0.07
    bounds.clear()
    timing.retry_wait(nominal + timedelta(seconds=3),
                      uniform=lambda low, high: bounds.append((low, high)) or low)
    assert bounds == [(0.4, 0.6)]


def test_timing_keeps_wide_receipt_timeout_at_early_send_and_nominal_open():
    nominal = datetime(2026, 12, 9, 8, 40)
    timing = BookingTiming(nominal_open=nominal, send_lead_seconds=8.85)
    assert timing.pay_timeout(timing.submit_at) == ((1.0, 2.0), 'congestion_connect_1_0_read_2_0')
    assert timing.pay_timeout(nominal + timedelta(seconds=9)) == ((1.0, 2.0), 'congestion_connect_1_0_read_2_0')
    assert timing.pay_timeout(nominal + timedelta(seconds=11)) == ((1.0, 1.0), 'tail_1_0')


def test_lane_sessions_reuse_each_adapter_and_isolate_cookie_changes():
    base = UserSession()
    base.cookies.set('session', 'initial', domain='example.invalid', path='/')
    pool = BookingLaneSessions(2)
    try:
        pool.rebuild(base)
        first, second = pool.get(1), pool.get(2)
        assert first is pool.get(1)
        assert second is pool.get(2)
        assert first.get_adapter('http://example.invalid') is pool.get(1).get_adapter('http://example.invalid')
        assert first.get_adapter('http://example.invalid') is not second.get_adapter('http://example.invalid')
        assert first.get_adapter('http://example.invalid') is not base.get_adapter('http://example.invalid')
        first.cookies.set('session', 'lane-one', domain='example.invalid', path='/')
        assert second.cookies.get('session') == 'initial'
        assert base.cookies.get('session') == 'initial'
    finally:
        pool.close()
        base.close()


def test_relogin_replaces_lane_sessions_and_closes_old_connections_once():
    created, closed = [], []
    class TrackedSession(UserSession):
        def close(self):
            closed.append(self)
            super().close()
    def factory(state):
        value = TrackedSession.from_state(state)
        created.append(value)
        return value
    base = UserSession()
    pool = BookingLaneSessions(2, factory=factory)
    try:
        base.cookies.set('session', 'before')
        pool.rebuild(base)
        old = [pool.get(1), pool.get(2)]
        base.cookies.set('session', 'after')
        pool.rebuild(base)
        assert closed == old
        assert pool.get(1).cookies.get('session') == 'after'
        assert pool.get(1) not in old
        pool.close()
        pool.close()
        assert closed == created
    finally:
        base.close()


def test_partial_lane_creation_failure_closes_completed_clones_without_base():
    base = UserSession()
    created, closed = [], []
    class TrackedSession(UserSession):
        def close(self):
            closed.append(self)
            super().close()
    def factory(state):
        if created:
            raise RuntimeError('construction failed')
        value = TrackedSession.from_state(state)
        created.append(value)
        return value
    pool = BookingLaneSessions(2, factory=factory)
    try:
        with pytest.raises(RuntimeError, match='construction failed'):
            pool.rebuild(base)
        assert closed == created
        with pytest.raises(RuntimeError, match='not ready'):
            pool.get(1)
        assert base not in closed
    finally:
        pool.close()
        base.close()


def run_loop(*, parallel=1, pay, clock, bias=3.85, session_factory=None,
             reauthenticate=None, probe_valid=False, fixed=False, limit=3, selection=None):
    from contextlib import nullcontext
    from pathlib import Path
    from datetime import timezone
    from unittest.mock import Mock, patch
    from services import LegacyBookingBridge
    from test_booking_candidates import DAY, TIME_NO, FakeRuntime
    import time
    started = time.monotonic()
    class Clock(datetime):
        @classmethod
        def now(cls, zone=None):
            now = clock[0]
            if fixed:
                now += timedelta(seconds=time.monotonic()-started)
            return now.astimezone(zone) if zone else now.replace(tzinfo=None)
    base = UserSession()
    # Login diagnostics are an external boundary; never contact a school API.
    base.probe_booking_app_login = lambda: probe_valid
    runtime = FakeRuntime()
    runtime.manager = Mock()
    runtime.manager.get.return_value = base
    runtime.manager.get_captcha_pool_snapshot.return_value = {'pool_size': 10}
    runtime.manager.fill_captcha_pool.return_value = {'pool_size': 10}
    runtime.manager.acquire_captcha_bundle.side_effect = lambda *a, **k: Mock(
        fetched_at=clock[0].astimezone(timezone.utc))
    runtime.manager.pay_field.side_effect = pay
    bridge = LegacyBookingBridge(Path.cwd(), config={
        'BOOKING_IMMEDIATE_OPEN_DELAY_SECONDS': 10,
        'BOOKING_MAX_PARALLEL_SUBMITTERS': limit,
        'BOOKING_LOCAL_OPEN_BIAS_SECONDS': bias, 'BOOKING_EARLY_SUBMIT_SECONDS': 0,
        'CAPTCHA_REALTIME_REFILL_ENABLED': False})
    bridge.runtime = lambda: nullcontext(runtime)
    def ensure_ready(*args, **kwargs):
        if kwargs.get('force_relogin') and reauthenticate:
            reauthenticate(base)
    bridge._ensure_booking_app_ready = ensure_ready
    make_pool = lambda count: BookingLaneSessions(count, factory=session_factory)
    try:
        with patch('services.BookingLaneSessions', side_effect=make_pool), \
             patch('services.Database') as database, patch('services.datetime', Clock), \
             patch('services.pytime.sleep', side_effect=lambda seconds: clock.__setitem__(
                 0, clock[0] + timedelta(seconds=seconds))), \
             patch('services.random.uniform', side_effect=lambda low, high: high):
            database.return_value.count_recent_similar_jobs.return_value = 0
            database.return_value.get_booking_slot_profile_stat.return_value = None
            result = bridge.book_payload({'user_key':'u', 'court_id':42,
                'target_day':str(DAY), 'time_no':TIME_NO, 'advance_day':1,
                'field_ids':['12'], 'field_id':'12' if fixed else None, 'parallel_submitters':parallel,
                **(selection or {})}, immediate=True)
        return result
    finally:
        base.close()


def test_loop_caps_legacy_lead_and_waits_for_open_after_early_rejection():
    from app.data.data import BookingResult
    zone = ZoneInfo('Asia/Shanghai')
    clock = [datetime(2026,12,9,8,39,50,tzinfo=zone)]
    calls = []
    def pay(*args, **kwargs):
        calls.append(clock[0])
        if len(calls) == 1:
            clock[0] += timedelta(milliseconds=11)
            return BookingResult.from_dict({'result':'0','message':'请到8:40-21:40再来预订！'})
        return BookingResult.from_dict({'result':'1','message':'预订成功'})
    result = run_loop(pay=pay, clock=clock)
    assert result['status'] == 'SUCCESS'
    assert calls[0] == datetime(2026,12,9,8,39,59,980000,tzinfo=zone)
    assert calls[1] == datetime(2026,12,9,8,40,tzinfo=zone)


def test_loop_reuses_lane_session_after_preopen_rejection():
    from app.data.data import BookingResult
    from threading import Lock
    zone=ZoneInfo('Asia/Shanghai')
    clock=[datetime(2026,12,9,8,39,50,tzinfo=zone)]
    sessions=[]
    lock=Lock()
    def pay(*args, **kwargs):
        session=kwargs.get('session_override')
        with lock:
            sessions.append(session)
            seen=sum(s is session for s in sessions)
        return BookingResult.from_dict({'result':'0' if seen == 1 else '1',
            'message':'请到8:40-21:40再来预订！' if seen == 1 else '预订成功'})
    result=run_loop(parallel=3,pay=pay,clock=clock)
    assert result['status']=='SUCCESS'
    assert sessions and all(isinstance(s,UserSession) for s in sessions)
    assert len({id(s) for s in sessions}) == 3
    assert len(sessions)>3


def test_lane_adapters_keep_real_local_http_connections_between_rounds():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    clients = {}
    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        def do_GET(self):
            clients.setdefault(self.headers['X-Lane'], []).append(self.client_address)
            self.send_response(200)
            self.send_header('Content-Length', '2')
            self.end_headers()
            self.wfile.write(b'ok')
        def log_message(self, *args):
            pass
    server=ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    worker=Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base=UserSession()
    pool=BookingLaneSessions(2)
    try:
        pool.rebuild(base)
        url=f'http://127.0.0.1:{server.server_port}/'
        for lane in [1,2,1,2]:
            response=pool.get(lane).get(url, headers={'X-Lane':str(lane)}, timeout=2)
            assert response.content==b'ok'
        assert clients['1'][0]==clients['1'][1]
        assert clients['2'][0]==clients['2'][1]
        assert clients['1'][0]!=clients['2'][0]
    finally:
        pool.close()
        base.close()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)


def test_loop_closes_sessions_after_lost_receipt_without_retrying():
    from app.data.data import BookingResult
    closed=[]
    class TrackedSession(UserSession):
        def close(self):
            closed.append(self)
            super().close()
    calls=[]
    def pay(*args, **kwargs):
        calls.append(kwargs['session_override'])
        return BookingResult.from_dict({'result':'0','message':'__network_error__:ReadTimeout'})
    result=run_loop(pay=pay,clock=[datetime(2026,12,9,8,39,50,tzinfo=ZoneInfo('Asia/Shanghai'))],
                    session_factory=TrackedSession.from_state)
    assert result['status']=='AWAITING_ORDER'
    assert len(calls)==1
    assert closed==calls


def test_loop_discards_stale_lane_session_after_confirmed_relogin():
    from app.data.data import BookingResult
    closed=[]
    class TrackedSession(UserSession):
        def close(self):
            closed.append(self)
            super().close()
    calls=[]
    def pay(*args, **kwargs):
        calls.append(kwargs['session_override'])
        if len(calls)==1:
            return BookingResult.from_dict({'result':'0','message':'USERNOTLOGINYET'})
        assert calls[-1].cookies.get('reauth')=='fresh'
        return BookingResult.from_dict({'result':'1','message':'预订成功'})
    result=run_loop(pay=pay,clock=[datetime(2026,12,9,8,39,50,tzinfo=ZoneInfo('Asia/Shanghai'))],
                   session_factory=TrackedSession.from_state,
                   reauthenticate=lambda base:base.cookies.set('reauth','fresh'))
    assert result['status']=='SUCCESS'
    assert len(calls)==2
    assert calls[0] is not calls[1]
    assert closed==calls


def test_valid_base_probe_refreshes_stale_lane_after_login_rejection():
    from app.data.data import BookingResult
    calls=[]
    def pay(*args, **kwargs):
        session=kwargs['session_override']
        calls.append(session)
        if len(calls)==1:
            session.cookies.set('lane-stale', 'yes')
            return BookingResult.from_dict({'result':'0','message':'USERNOTLOGINYET'})
        assert session.cookies.get('lane-stale') is None
        return BookingResult.from_dict({'result':'1','message':'预订成功'})
    result=run_loop(pay=pay,clock=[datetime(2026,12,9,8,39,50,tzinfo=ZoneInfo('Asia/Shanghai'))],
                    probe_valid=True)
    assert result['status']=='SUCCESS'
    assert len(calls)==2 and calls[0] is not calls[1]


def test_lost_receipt_is_never_replayed_even_when_transport_raises():
    from requests.exceptions import ReadTimeout
    for response in [ReadTimeout(), None, {"result": "0", "message": "未知回执"}]:
        def pay(*args, **kwargs):
            if isinstance(response, Exception):
                raise response
            return response
        result = run_loop(pay=pay, clock=[datetime(2026, 12, 9, 8, 39, 50, tzinfo=ZoneInfo('Asia/Shanghai'))])
        assert result['status'] == 'AWAITING_ORDER'
        assert result['attempts'] == 1
        assert result['submission_trace'][0]['response'] == 'AWAITING_ORDER'


def test_connect_retries_continue_past_six_and_stop_at_deadline():
    from requests.exceptions import ConnectTimeout
    from app.service.booking_runtime import LIVE_POLICY
    for duration in (0, 11):
        clock = [datetime(2026, 12, 9, 8, 39, 50, tzinfo=ZoneInfo('Asia/Shanghai'))]
        def pay(*args, **kwargs):
            clock[0] += timedelta(seconds=duration)
            raise ConnectTimeout()
        result = run_loop(pay=pay, clock=clock)
        assert result['attempts'] == result['rounds']
        if duration:
            assert result['rounds'] == 1
        else:
            assert result['rounds'] > 6
        assert all(-LIVE_POLICY.lead_ms <= r['dispatch_ms'] < LIVE_POLICY.window_ms
                   for r in result['submission_trace'])
        assert all(r['response'] == 'connect' for r in result['submission_trace'])
        assert result['status'] == 'FAILED'


def test_exact_cas_login_can_return_to_supported_flow_only_over_https():
    from unittest.mock import Mock
    from app.service.crawler import BookingAuthUnavailable
    for target, expected in [('https://login.xjtu.edu.cn/cas/login?service=x', 3),
                             ('http://login.xjtu.edu.cn/cas/login', 2),
                             ('https://login.xjtu.edu.cn/other', 2)]:
        session = UserSession()
        def redirect(url):
            return Mock(status_code=302, url='https://login.xjtu.edu.cn/',
                        headers={'Location': url})
        session.get = Mock(side_effect=[
            redirect('https://login.xjtu.edu.cn/cas/oauth2.0/authorize'),
            redirect(target), redirect('https://unexpected.invalid/')])
        store = Mock()
        store.load.return_value = dict(id_token='fake', username='demo')
        with pytest.raises(BookingAuthUnavailable):
            session.jump_to_app('demo', store)
        assert session.get.call_count == expected
        session.close()


def test_late_open_success_after_seven_explicit_rejections():
    from app.data.data import BookingResult
    clock = [datetime(2026, 12, 9, 8, 39, 50, tzinfo=ZoneInfo("Asia/Shanghai"))]
    sends = []

    def pay(*args, **kwargs):
        sends.append(clock[0])
        clock[0] += timedelta(milliseconds=350)
        if len(sends) <= 7:
            return BookingResult.from_dict({"result":"0", "message":"请到08：40-21：40再来预订！"})
        return BookingResult.from_dict({"result":"1", "message":"成功"})

    result = run_loop(pay=pay, clock=clock)
    assert result["status"] == "SUCCESS" and result["rounds"] == 8
    assert result["attempt_counters"]["before_open_rejected"] == 7
    assert sends[1] - sends[0] == timedelta(milliseconds=350)
    assert result["submission_trace"][0]["retry_wait_ms"] == 0
    assert result["submission_trace"][-1]["dispatch_ms"] < 10000


def test_open_window_spacing_includes_time_in_flight():
    from app.service.booking_runtime import LIVE_POLICY as p
    middle = lambda low, high: (low + high) / 2
    assert p.retry_delay(-8, 1, middle, last_dispatch_ms=-20) == 8
    assert p.retry_delay(55, 1, middle, last_dispatch_ms=0) == 45
    assert p.retry_delay(355, 1, middle, last_dispatch_ms=0) == 0
    assert p.retry_delay(9997, 20, middle, last_dispatch_ms=9800) == 3
    assert not p.can_send(10000)


def test_clock_interval_excludes_stale_and_inconsistent_samples():
    from collections import deque
    from email.utils import formatdate
    from types import SimpleNamespace
    from threading import Lock
    from unittest.mock import patch
    from app.service.crawler import UserSessionManager
    manager = object.__new__(UserSessionManager)
    manager._clock_offset_samples = deque(maxlen=24)
    manager._lock = Lock()
    base = 1760000000

    def add(start, latency=.04, offset=.27, age="0"):
        response = SimpleNamespace(
            _xjt_recorded_before_ts=base+start, history=[], status_code=200,
            headers={"Date": formatdate(base+start+latency/2+offset, usegmt=True), "Age":age})
        with patch("app.service.crawler.time.time", return_value=base+start+latency):
            manager._record_clock_offset_sample(response)

    for start in (.09, .69, .74, .86):
        add(start)
    add(1.3, latency=.95, offset=5)
    add(2.3, offset=5, age="1")
    with patch("app.service.crawler.time.time", return_value=base+3):
        obs = manager.clock_observation()
        assert obs["samples"] == 4
        assert obs["lower_ms"] <= 270 <= obs["upper_ms"]
    with patch("app.service.crawler.time.time", return_value=base+40):
        assert manager.clock_observation() is None
    add(3.5, offset=-2)
    with patch("app.service.crawler.time.time", return_value=base+4):
        assert manager.clock_observation() is None


def test_receipt_recovery_is_read_only_and_uses_consistent_offsets():
    from services import _order_check_offsets, BackgroundJobManager
    from app.service.booking_runtime import ORDER_CHECK_SECONDS
    assert _order_check_offsets({}) == ORDER_CHECK_SECONDS == (3, 15, 60, 180, 600)
    manager = object.__new__(BackgroundJobManager)
    manager.config = {}
    before = datetime.now(ZoneInfo("Asia/Shanghai"))
    due = manager._compute_order_sync_run_at({"status_raw":"AWAITING_ORDER"})
    assert 3 <= (due - before).total_seconds() < 4
    assert _order_check_offsets({"ORDER_SYNC_DELAY_SECONDS":4, "ORDER_SYNC_RETRY_INTERVALS":"3,6,12"}) == (4,6,12)
    assert _order_check_offsets({"ORDER_SYNC_RETRY_INTERVALS":"bad"}) == ORDER_CHECK_SECONDS


def test_failed_order_association_never_counts_as_verified_check():
    from unittest.mock import Mock
    from services import BackgroundJobManager
    manager = object.__new__(BackgroundJobManager)
    db = Mock()
    db.get_booking_job.return_value = dict(status_raw="AWAITING_ORDER", user_key="demo")
    manager._db = lambda: db
    manager.bridge = Mock()
    manager.bridge.sync_user_orders.return_value = dict(ok=True, reconciliation_ok=False)
    manager.run_order_sync_job(42)
    assert not any(call.args[1] == "order_check_done" for call in db.add_job_log.call_args_list)
    manager.bridge.book_payload.assert_not_called()


def fixed_field_loop(pay, lanes=3):
    return run_loop(pay=pay, parallel=lanes, fixed=True,
                    clock=[datetime(2026, 12, 9, 8, 39, 50, tzinfo=ZoneInfo("Asia/Shanghai"))])


@pytest.mark.parametrize("first,expected", [
    ("预定成功", "SUCCESS"), ("已被预订", "FINISHED"), ("无效回执", "AWAITING_ORDER"),
])
def test_fixed_field_stops_pending_sends(first, expected):
    from app.data.data import BookingResult
    calls = []
    def pay(*args, **kwargs):
        calls.append(args)
        return BookingResult.from_dict({"result": "1" if expected=="SUCCESS" else "0", "message":first})
    result = fixed_field_loop(pay)
    assert result["status"] == expected
    assert len(calls)==1
    assert str(calls[0][2])=="12"
    assert -1000 <= result["submission_trace"][0]["dispatch_ms"] < -900


@pytest.mark.parametrize("retry", ["early","connect"])
def test_fixed_field_retries_while_another_lane_is_still_waiting(retry):
    from threading import Event, current_thread
    from requests.exceptions import ConnectTimeout
    from app.data.data import BookingResult
    won = Event()
    calls = []
    def pay(*args, **kwargs):
        lane = current_thread().name.rsplit("-",1)[-1]
        calls.append((lane, str(args[2]), args[3]))
        if lane=="1":
            won.wait(3)
            return BookingResult.from_dict({"result":"0","message":"已被预订"})
        if len([x for x in calls if x[0]==lane])==1:
            if retry=="connect":
                raise ConnectTimeout()
            return BookingResult.from_dict({"result":"0","message":"未到可预约时间"})
        won.set()
        return BookingResult.from_dict({"result":"1","message":"预定成功"})
    result=fixed_field_loop(pay,lanes=2)
    assert result["status"]=="SUCCESS"
    assert [c[0] for c in calls]==["1","2","2"]
    assert {c[1:] for c in calls}=={("12",12)}
    trace=result["submission_trace"]
    assert trace[1]["dispatch_ms"]>=0
    assert trace[2]["dispatch_ms"]>=200 and trace[2]["round"]==2
    assert trace[2]["dispatch_ms"]<trace[0]["dispatch_ms"]+trace[0]["duration_ms"]


def test_fixed_field_late_success_beats_occupied_and_no_more_dispatch():
    from threading import Event, current_thread
    from app.data.data import BookingResult
    occupied=Event()
    def pay(*args, **kwargs):
        if current_thread().name.endswith("-1"):
            occupied.wait(3)
            return BookingResult.from_dict({"result":"1","message":"预订成功"})
        occupied.set()
        return BookingResult.from_dict({"result":"0","message":"已被预定"})
    result=fixed_field_loop(pay)
    assert result["status"]=="SUCCESS" and result["attempts"]==2


def test_three_inflight_sends_span_open_without_exceeding_requested_lanes():
    from threading import Barrier
    from app.data.data import BookingResult
    started=Barrier(3,timeout=2)
    def pay(*args, **kwargs):
        started.wait()
        return BookingResult.from_dict({"result":"0","message":"已被预定"})
    result=fixed_field_loop(pay)
    assert result["status"]=="FINISHED"
    trace=result["submission_trace"]
    assert len(trace)==3
    assert -1000 <= trace[0]["dispatch_ms"] < -900
    assert 0<=trace[1]["dispatch_ms"] and 100<=trace[2]["dispatch_ms"]


def test_rolling_retries_obey_deadline_even_with_clock_jump():
    from app.data.data import BookingResult
    clock=[datetime(2026,12,9,8,39,50,tzinfo=ZoneInfo("Asia/Shanghai"))]
    def pay(*args, **kwargs):
        clock[0]+=timedelta(seconds=11)
        return BookingResult.from_dict({"result":"0","message":"未到可预定时间"})
    result=run_loop(pay=pay,clock=clock,fixed=True,parallel=3)
    assert result["attempts"]==1 and result["status"]=="FAILED"


@pytest.mark.parametrize("requested,limit,expected", [
    (6, 6, 3), (3, 2, 2), (3, 1, 1), (1, 6, 1), (3, 0, 1),
])
def test_task_concurrency_respects_hard_config_and_user_limits(requested, limit, expected):
    from threading import Barrier
    from app.data.data import BookingResult

    # Hold every permitted lane in flight until all of them reach the transport.
    gate = Barrier(expected, timeout=2)
    created = []
    sessions = []

    def factory(state):
        session = UserSession.from_state(state)
        created.append(session)
        return session

    def pay(*args, **kwargs):
        sessions.append(kwargs["session_override"])
        gate.wait()
        return BookingResult.from_dict({"result": "0", "message": "已被预定"})

    result = run_loop(pay=pay, parallel=requested, limit=limit, fixed=True, session_factory=factory,
                      clock=[datetime(2026, 12, 9, 8, 39, 50, tzinfo=ZoneInfo("Asia/Shanghai"))])
    assert result["status"] == "FINISHED"
    assert len(created) == expected
    assert result["attempts"] == len(sessions) == expected
    assert len({id(session) for session in sessions}) == expected


def test_readonly_preflight_deduplicates_and_never_rewrites_snapshots():
    import copy
    from unittest.mock import patch
    from services import LegacyBookingBridge
    from test_booking_candidates import DAY, TIME_NO, _raw_field
    bridge = LegacyBookingBridge(".")
    item = dict(target_day=str(DAY), time_no=TIME_NO, field_id="12", stock_id=12, display_name="2号场")
    payload = dict(court_id=42, target_day=str(DAY), _creation_snapshot={"candidates":[item]})
    original = copy.deepcopy(payload)
    with patch("services.requests.get") as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"result":1, "object":[_raw_field(2,12)]}
        assert bridge.check_frozen_slots(payload) == "matched"
        assert bridge.check_frozen_slots(payload) == "matched"
        assert get.call_count == 1
        other = copy.deepcopy(payload)
        other["_creation_snapshot"]["candidates"][0]["stock_id"] = 55
        assert bridge.check_frozen_slots(other) == "mismatch"
        assert other["_creation_snapshot"]["candidates"][0]["stock_id"] == 55
    assert payload == original


@pytest.mark.parametrize("outcome", ["timeout", "empty", "broken"])
def test_bad_preflight_never_changes_task(outcome):
    from unittest.mock import patch
    from requests.exceptions import Timeout
    from services import LegacyBookingBridge
    bridge = LegacyBookingBridge(".")
    snapshot = {"candidates":[{"field_id":"11"}]}
    payload = dict(court_id=42, target_day="2026-12-20", _creation_snapshot=snapshot)
    with patch("services.requests.get") as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"result":1, "object":[None] if outcome=="broken" else []}
        if outcome == "timeout":
            get.side_effect = Timeout()
        assert bridge.check_frozen_slots(payload) == "unavailable"
    assert snapshot == {"candidates":[{"field_id":"11"}]}


@pytest.mark.parametrize("verified,win,count,status", [
    (False,False,1,"FINISHED"), (True,False,2,"FINISHED"), (True,True,2,"SUCCESS"),
])
def test_data_error_recovery_is_verified_single_and_fixed(verified,win,count,status):
    from unittest.mock import patch
    from app.data.data import BookingResult
    calls=[]
    def pay(*args,**kwargs):
        calls.append(args[2:4])
        if win and len(calls)==2:
            return BookingResult.from_dict({"result":"1","message":"预订成功"})
        return BookingResult.from_dict({"result":"0","message":"数据有误，请重新预订"})
    with patch("services.LegacyBookingBridge._slot_verified",return_value=verified):
        result=fixed_field_loop(pay,lanes=1)
    assert result["status"]==status
    assert len(calls)==count and len(set(calls))==1
    assert result["submission_trace"][0]["response"]=="data_rejected"


@pytest.mark.parametrize("peer,status", [("已被预订","FINISHED"), ("未知","AWAITING_ORDER"), ("预订成功","SUCCESS")])
def test_data_error_never_overrides_other_lanes(peer,status):
    from threading import Barrier,current_thread
    from unittest.mock import patch
    from app.data.data import BookingResult
    barrier=Barrier(2,timeout=2)
    def pay(*args,**kwargs):
        barrier.wait()
        msg=peer if current_thread().name.endswith("-2") else "数据有误，请重新预订"
        return BookingResult.from_dict({"result":"0","message":msg})
    with patch("services.LegacyBookingBridge._slot_verified",return_value=True):
        result=fixed_field_loop(pay,lanes=2)
    assert result["status"]==status and result["attempts"]==2
    if peer=="已被预订":
        assert result["message"]=="已被预定"


def test_delayed_peer_does_not_delay_same_account_success_notification():
    from threading import Event, current_thread
    from unittest.mock import patch
    from app.data.data import BookingResult
    announced = Event()
    observed = []
    def pay(*args, **kwargs):
        if current_thread().name.endswith("-1"):
            observed.append(announced.wait(3))
            return BookingResult.from_dict({"result":"0","message":"已被预订"})
        return BookingResult.from_dict({"result":"1","message":"预订成功"})
    with patch("services.BOOKING_COORDINATOR.on_success", side_effect=lambda *args: announced.set()):
        result = fixed_field_loop(pay,lanes=2)
    assert observed == [True] and result["status"] == "SUCCESS"


@pytest.mark.parametrize("code,body,kind", [
    (503,b"busy","HTTP503"), (200,b"","EmptyBody"),
    (200,b"<html>","InvalidJSON"), (200,b"[]","InvalidStructure"),
])
def test_invalid_receipts_stay_pending(code,body,kind):
    import requests
    from unittest.mock import Mock
    from services import LegacyBookingBridge
    from app.service.crawler import UserSessionManager
    manager = Mock()
    manager.get_captcha_result.return_value = ("fixture", [{"t":1}], None)
    response = requests.Response()
    response.status_code, response._content = code, body
    session = Mock()
    session.post.return_value = response
    receipt = UserSessionManager.pay_field(manager,"test",42,12,12,do_jump=False,session_override=session)
    assert receipt.message == "__network_error__:" + kind
    assert LegacyBookingBridge(".")._submission_needs_confirmation(receipt)


def test_failed_warmup_check_only_writes_activity_log():
    from unittest.mock import Mock
    from services import BackgroundJobManager
    manager = object.__new__(BackgroundJobManager)
    manager.config = {}
    manager.bridge = Mock()
    manager.bridge.check_frozen_slots.return_value = "mismatch"
    db = Mock()
    manager._db = lambda: db
    db.get_booking_job.return_value = dict(status="PREPARED", open_day="2099-01-01",payload={})
    manager.run_booking_auth_warm_job(123,120)
    manager.bridge.check_frozen_slots.assert_called_once()
    assert db.add_job_log.call_args.args[1:3] == ("slot_check","WARNING")
    assert {c[0] for c in db.method_calls} == {"get_booking_job","add_job_log","close"}
