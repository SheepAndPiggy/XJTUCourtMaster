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
             reauthenticate=None, probe_valid=False):
    from contextlib import nullcontext
    from pathlib import Path
    from datetime import timezone
    from unittest.mock import Mock, patch
    from services import LegacyBookingBridge
    from test_booking_candidates import DAY, TIME_NO, FakeRuntime
    class Clock(datetime):
        @classmethod
        def now(cls, zone=None):
            return clock[0].astimezone(zone) if zone else clock[0].replace(tzinfo=None)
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
                'field_ids':['12'], 'parallel_submitters':parallel}, immediate=True)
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


def test_connect_retries_have_one_budget_and_stop_at_deadline():
    from requests.exceptions import ConnectTimeout
    from app.service.booking_runtime import LIVE_POLICY
    for duration, expected in [(0, LIVE_POLICY.max_rounds), (11, 1)]:
        clock = [datetime(2026, 12, 9, 8, 39, 50, tzinfo=ZoneInfo('Asia/Shanghai'))]
        def pay(*args, **kwargs):
            clock[0] += timedelta(seconds=duration)
            raise ConnectTimeout()
        result = run_loop(pay=pay, clock=clock)
        assert result['attempts'] == result['rounds'] == expected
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
