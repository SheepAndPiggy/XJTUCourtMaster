import threading
import unittest
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from unittest.mock import Mock, patch

from app.data.data import BookingResult
from app.service.crawler import CaptchaBundle, UserSession, UserSessionManager
from services import LegacyBookingBridge, UserBookingCoordinator
from test_booking_candidates import DAY, TIME_NO, FakeRuntime, _raw_field


class BookingSubmissionTests(unittest.TestCase):
    def test_execution_uses_snapshot_even_when_cache_changes(self):
        runtime = FakeRuntime()
        runtime.field_store = Mock()
        runtime.field_store.load_all_raw.return_value = []
        payload = {'court_id': 42, 'target_day': str(DAY), 'time_no': TIME_NO,
                   '_creation_snapshot': {'candidates': [
                       {'field_id': '12', 'stock_id': 99, 'target_day': str(DAY),
                        'time_no': TIME_NO, 'display_name': '2号场', 'remain': 0,
                        'field_status': 0, 'stock_status': 0}]}}
        fields = LegacyBookingBridge(Path.cwd())._load_target_fields_from_db(
            runtime, payload, execution=True)
        self.assertEqual([(f.field_id, f.stock_id, f.time_no) for f in fields],
                         [('12', 99, '19:00-20:00')])
        runtime.field_store.load_all_raw.assert_not_called()

    def test_old_jobs_ignore_stale_availability_during_execution(self):
        runtime = FakeRuntime()
        runtime.field_store = Mock()
        row = _raw_field(1, 11)
        row['stock']['using_num'] = 1
        runtime.field_store.load_all_raw.return_value = [row]
        payload = {'court_id': 42, 'target_day': str(DAY), 'time_no': TIME_NO}
        fields = LegacyBookingBridge(Path.cwd())._load_target_fields_from_db(
            runtime, payload, execution=True)
        self.assertEqual([f.field_id for f in fields], ['11'])

    def test_pending_jobs_do_not_consume_actual_order_quota(self):
        db = Mock()
        db.get_venue.return_value = {'advancenum': 1}
        db._fetchall.return_value = [{'c': 0}]
        allowed, _ = UserBookingCoordinator().check_quota_before_booking(
            db, 'u', venue_id=42, target_day=DAY, running_jobs_for_user=5)
        self.assertTrue(allowed)

    def test_unknown_time_does_not_cancel_sibling(self):
        coordinator = UserBookingCoordinator()
        with coordinator.booking_slot('u', 1, 42, DAY, ''):
            with coordinator.booking_slot('u', 2, 42, DAY, TIME_NO) as (stop, _):
                coordinator.on_success('u', 1, '')
                self.assertFalse(stop.is_set())

    def test_weekly_quota_is_an_explicit_terminal_result(self):
        bridge = object.__new__(LegacyBookingBridge)
        result = BookingResult.from_dict({'result': '0', 'message': '本周预订数量超过限制！'})
        self.assertTrue(bridge._is_terminal_result(result))
        self.assertEqual(bridge._booking_status_from_result(result)[0], 'FINISHED')

    def test_captcha_is_available_while_next_fetch_is_still_running(self):
        manager = object.__new__(UserSessionManager)
        manager._lock = threading.Lock()
        manager._captcha_pools = {}
        manager._captcha_pool_locks = {}
        manager._captcha_stats = {}
        now = datetime.now(timezone.utc)
        first = CaptchaBundle(captcha_id='c1', track_list=[], track_position={},
                              fetched_at=now, expire_at=now + timedelta(seconds=30))
        acquired = []
        def fetch(*args, **kwargs):
            if not acquired:
                acquired.append('fetching')
                return first
            acquired.append(manager.acquire_captcha_bundle('u'))
            return None
        manager.prefetch_captcha_once = fetch
        manager.fill_captcha_pool('u', low_watermark=1, high_watermark=2)
        self.assertIs(acquired[1], first)

    def run_submission(self, missing=0):
        runtime = FakeRuntime()
        runtime.field_store = Mock()
        runtime.field_store.load_all_raw.return_value = [_raw_field(1, 11)]
        runtime.manager = Mock()
        base_session = UserSession()
        self.addCleanup(base_session.close)
        runtime.manager.get.return_value = base_session
        runtime.manager.get_captcha_pool_snapshot.return_value = {'pool_size': 10}
        bundles = [None] * missing + [Mock(fetched_at=datetime.now(timezone.utc))]
        runtime.manager.acquire_captcha_bundle.side_effect = bundles
        runtime.manager.pay_field.return_value = BookingResult.from_dict(
            {'result': '1', 'message': '预订成功'})
        runtime.manager.get_fields.return_value = []
        bridge = LegacyBookingBridge(Path.cwd(), config={
            'BOOKING_IMMEDIATE_OPEN_DELAY_SECONDS': 1,
            'CAPTCHA_REALTIME_REFILL_ENABLED': False})
        bridge.runtime = lambda: nullcontext(runtime)
        bridge._ensure_booking_app_ready = Mock()
        payload = {'user_key': 'u', 'court_id': 42, 'target_day': str(DAY),
                   'advance_day': 1, 'time_no': TIME_NO, 'field_ids': ['11']}
        with patch('services.Database') as database, \
             patch('services.BOOKING_COORDINATOR.acquire_pay_slot',
                   side_effect=AssertionError('submission must not queue'), create=True), \
             patch('services.pytime.sleep'):
            database.return_value.get_venue.return_value = {'advancenum': 1}
            database.return_value._fetchall.return_value = [{'c': 99}]
            database.return_value.count_recent_similar_jobs.return_value = 0
            database.return_value.get_booking_slot_profile_stat.return_value = None
            result = bridge.book_payload(payload, immediate=True)
        return result, runtime

    def test_submission_is_not_blocked_by_cached_quota_or_extra_queue(self):
        result, runtime = self.run_submission()
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(result['attempts'], 1)
        runtime.manager.get_fields.assert_not_called()

    def test_missing_captcha_does_not_exhaust_candidate_before_submission(self):
        result, _ = self.run_submission(missing=4)
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(result['attempts'], 1)
        self.assertEqual(result['attempt_counters']['null_result'], 0)
        self.assertEqual(result['attempt_counters']['captcha_unavailable'], 4)

    def test_first_submission_is_due_on_time_and_before_open_response_retries(self):
        tz = ZoneInfo('Asia/Shanghai')
        clock = [datetime(2026, 12, 7, 8, 39, 50, tzinfo=tz)]
        class Clock(datetime):
            @classmethod
            def now(cls, zone=None):
                return clock[0].astimezone(zone) if zone else clock[0].replace(tzinfo=None)
        runtime = FakeRuntime()
        runtime.manager = Mock()
        base_session = UserSession()
        self.addCleanup(base_session.close)
        runtime.manager.get.return_value = base_session
        runtime.manager.get_captcha_pool_snapshot.return_value = {'pool_size': 10}
        runtime.manager.fill_captcha_pool.return_value = {'pool_size': 10}
        runtime.manager.acquire_captcha_bundle.side_effect = lambda *a, **k: Mock(
            fetched_at=clock[0].astimezone(timezone.utc))
        submitted = []
        def pay(*args, **kwargs):
            submitted.append(clock[0])
            return BookingResult.from_dict({'result': '0' if len(submitted) == 1 else '1',
                'message': '请到8:40-21:40再来预订！' if len(submitted) == 1 else '预订成功'})
        runtime.manager.pay_field.side_effect = pay
        bridge = LegacyBookingBridge(Path.cwd(), config={
            'BOOKING_IMMEDIATE_OPEN_DELAY_SECONDS': 10,
            'BOOKING_LOCAL_OPEN_BIAS_SECONDS': 0, 'BOOKING_EARLY_SUBMIT_SECONDS': 0,
            'CAPTCHA_REALTIME_REFILL_ENABLED': False})
        bridge.runtime = lambda: nullcontext(runtime)
        bridge._ensure_booking_app_ready = Mock()
        with patch('services.Database') as database, patch('services.datetime', Clock), \
             patch('services.pytime.sleep', side_effect=lambda seconds: clock.__setitem__(
                 0, clock[0] + timedelta(seconds=seconds))), \
             patch('services.random.uniform', side_effect=lambda low, high: high):
            database.return_value.count_recent_similar_jobs.return_value = 0
            database.return_value.get_booking_slot_profile_stat.return_value = None
            result = bridge.book_payload({'user_key': 'u', 'court_id': 42,
                'target_day': str(DAY), 'time_no': TIME_NO, 'advance_day': 1,
                'field_ids': ['12', '11']}, immediate=True)
        self.assertEqual(result['status'], 'SUCCESS')
        self.assertEqual(len(submitted), 2)
        self.assertGreaterEqual(submitted[0], datetime(2026, 12, 7, 8, 40, tzinfo=tz))
        self.assertLessEqual(submitted[0], datetime(2026, 12, 7, 8, 40, 0, 50000, tzinfo=tz))
