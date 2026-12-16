import json
import sqlite3
import unittest
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock, patch
from pathlib import Path

from requests.exceptions import ReadTimeout
from app.service.crawler import UserSession
from app.data.data import BookingResult
from services import BackgroundJobManager, Database, LegacyBookingBridge, UserBookingCoordinator


class TransactionConnection:
    """Run the application's transaction SQL on the same isolated SQLite database."""
    def __init__(self, connection):
        self.connection = connection

    def begin(self):
        self.connection.execute("BEGIN")

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    @contextmanager
    def cursor(self):
        cursor = self.connection.cursor()
        adapter = Mock()

        def execute(query, params):
            cursor.execute(query.replace('%s', '?').replace(' FOR UPDATE', ''), params)
            adapter.rowcount = cursor.rowcount

        adapter.execute = execute
        adapter.fetchone = cursor.fetchone
        try:
            yield adapter
        finally:
            cursor.close()


class BookingReliability(unittest.TestCase):
    def setUp(self):
        self.sql = sqlite3.connect(':memory:', isolation_level=None)
        self.addCleanup(self.sql.close)
        self.sql.row_factory = sqlite3.Row
        self.sql.executescript('''
            CREATE TABLE booking_job(job_id INTEGER PRIMARY KEY,user_key,venue_id,target_day,time_no,
                field_id,status,last_message,payload_json,updated_at,booking_run_at,last_booking_at);
            CREATE TABLE user_order_sync(user_key,service_id,target_day,stock_id,stockdetail_id,
                order_id,time_no,service_name,field_name,order_status,order_created_at,pay_expire_at);
            CREATE TABLE user_booked_slot(source_job_id UNIQUE, order_id UNIQUE,user_key,venue_id,
                target_day,time_no,field_id,display_name,result_message,order_created_at,venue_name);
            CREATE TABLE booking_slot_profile_stat(venue_id,weekday,time_no,success_count,finished_count);
            CREATE TABLE booking_job_log(job_id,stage,detail_json,created_at,log_id INTEGER PRIMARY KEY);
        ''')
        self.db = object.__new__(Database)
        self.db._fetchall = lambda q, p=(): [dict(r) for r in self.sql.execute(q.replace('%s', '?'), p)]
        self.db._execute = lambda q, p=(): self.sql.execute(q.replace('%s', '?'), p).rowcount
        self.db._ensure_conn = lambda: None
        self.db.conn = TransactionConnection(self.sql)
        self.db.add_job_log = Mock()
        self.day = date.today().isoformat()
        self.now = datetime.now().replace(microsecond=0).isoformat(' ')

    def job(self, job_id, status, field):
        self.sql.execute('INSERT INTO booking_job VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                         (job_id, 'u', 1, self.day, '08:00', field, status, '已被预定',
                          json.dumps({'_submitted_field': {'field_id':field,'stock_id':10,'time_no':'09:00','submitted_at':self.now}}),
                          self.now,self.now,self.now))

    def order(self, status=1):
        self.sql.execute('INSERT INTO user_order_sync VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                         ('u','1',self.day,10,21,'O','09:00','venue','court',status,self.now,None))

    def test_archive_partial_failure_keeps_job_and_logs(self):
        for job_id, status in enumerate(['FAILED', 'FAILED', 'BOOKING', 'AWAITING_ORDER'], 1):
            self.job(job_id, status, str(job_id))
        self.sql.executescript("""
            ALTER TABLE booking_job ADD COLUMN open_day;
            ALTER TABLE booking_job ADD COLUMN display_name;
            ALTER TABLE booking_job ADD COLUMN prepare_run_at;
            ALTER TABLE booking_job ADD COLUMN note;
            ALTER TABLE booking_job ADD COLUMN last_prepare_at;
            ALTER TABLE booking_job ADD COLUMN created_at;
            ALTER TABLE booking_job_log ADD COLUMN level;
            ALTER TABLE booking_job_log ADD COLUMN message;
            CREATE TABLE booking_job_archive AS
                SELECT *, NULL AS deleted_by, NULL AS archived_at FROM booking_job WHERE 0;
            CREATE TABLE booking_job_log_archive AS
                SELECT *, NULL AS archived_at FROM booking_job_log WHERE 0;
            INSERT INTO booking_job_log(job_id,stage) SELECT job_id,'booking' FROM booking_job;
            CREATE TRIGGER fail_log BEFORE INSERT ON booking_job_log_archive
                WHEN NEW.job_id=2 BEGIN SELECT RAISE(ABORT,'full'); END;
        """)
        result = self.db.delete_expired_booking_jobs(
            user_key='u', before_day=(date.today()+timedelta(days=1)).isoformat(), exclude_admin_created=False)
        self.assertEqual(result['deleted_ids'], [1])
        self.assertEqual(result['retained'], 3)
        for table in ['booking_job', 'booking_job_log']:
            self.assertEqual([r[0] for r in self.sql.execute(f'SELECT job_id FROM {table} ORDER BY job_id')], [2,3,4])
            self.assertEqual([r[0] for r in self.sql.execute(f'SELECT job_id FROM {table}_archive')], [1])

    def test_cancel_cannot_hide_live_result(self):
        self.job(1, 'BOOKING', '21')
        self.assertFalse(self.db.update_booking_job_status(1, 'CANCELLED'))
        self.db.mark_booking_run(1, 'SUCCESS')
        self.assertEqual(self.sql.execute('SELECT status FROM booking_job').fetchone()[0], 'SUCCESS')
        self.job(2, 'PREPARED', '22')
        self.assertTrue(self.db.update_booking_job_status(2, 'CANCELLED'))
        self.assertFalse(self.db.try_start_booking_job(2))

    def test_old_receipts_use_one_read_for_all_jobs(self):
        for job_id in range(1, 21):
            self.job(job_id, 'FAILED', str(job_id))
        self.sql.execute("UPDATE booking_job SET payload_json='{}'")
        self.sql.execute("""INSERT INTO booking_job_log(job_id,stage,detail_json)
            SELECT job_id,'booking','{"attempts":0}' FROM booking_job""")
        detail = dict(attempts=1, selected_field=dict(stock_id=10, field_id='21', time_no='09:00'))
        self.sql.execute("INSERT INTO booking_job_log(job_id,stage,detail_json) VALUES(1,'booking',?)",
                         (json.dumps(detail),))
        self.order()
        self.db._fetchall = Mock(wraps=self.db._fetchall)
        self.assertEqual([j['job_id'] for j in self.db.reconcile_booked_slots_with_jobs('u')], [1])
        self.assertEqual(self.db._fetchall.call_count, 2)

    def test_first_log_failure_does_not_skip_booking(self):
        manager = object.__new__(BackgroundJobManager)
        db = Mock()
        manager._db = lambda: db
        db.get_booking_job.return_value = {'payload': {'court_id': 1, 'time_no': '08:00', 'target_day': self.day}}
        manager.bridge = Mock()
        manager.bridge.book_payload.return_value = {'status': 'SUCCESS'}
        manager.schedule_order_sync_after_booking = Mock()
        db.add_job_log.side_effect = [RuntimeError('offline'), None]
        manager.run_booking_job(1)
        manager.bridge.book_payload.assert_called_once()
        self.assertEqual(db.mark_booking_run.call_args.args[1], 'SUCCESS')

    def test_cancelled_order_releases_quota(self):
        self.order(2)
        self.db.get_venue = lambda vid: {'advancenum':1}
        ok, _ = UserBookingCoordinator().check_quota_before_booking(self.db, 'u', venue_id=1,
                            target_day=self.day, running_jobs_for_user=1)
        self.assertTrue(ok)

    def test_prepare_failed_is_recoverable(self):
        self.job(1,'PREPARE_FAILED','21')
        self.assertEqual([r['job_id'] for r in self.db.list_pending_jobs_for_reschedule()], [1])

    def test_log_failure_preserves_committed_success(self):
        manager = object.__new__(BackgroundJobManager)
        db = Mock(); manager._db = lambda: db
        db.get_booking_job.return_value = {'payload':{'court_id':1,'time_no':'08:00','target_day':self.day}}
        manager.bridge = Mock(); manager.bridge.book_payload.return_value={'status':'SUCCESS'}
        manager.schedule_order_sync_after_booking = Mock()
        db.add_job_log.side_effect = [None,RuntimeError('log unavailable'),None]
        manager.run_booking_job(1)
        self.assertEqual([c.args[1] for c in db.mark_booking_run.call_args_list], ['SUCCESS'])

    def test_connectivity_failure_is_not_expired_login(self):
        session = UserSession(); self.addCleanup(session.close)
        session.post = Mock(side_effect=ReadTimeout())
        store = Mock(); store.load.return_value={'device_id':'d','username':'u','id_token':'example'}
        with self.assertRaisesRegex(RuntimeError,'认证'):
            session.if_login('u',store)

    def test_timeout_is_pending_and_terminal(self):
        bridge = object.__new__(LegacyBookingBridge)
        timeout = BookingResult.from_dict({'result':'0','message':'__network_error__:ReadTimeout'})
        self.assertTrue(bridge._is_terminal_result(timeout))
        self.assertEqual(bridge._booking_status_from_result(timeout)[0], 'AWAITING_ORDER')

    def test_only_matching_submitted_field_in_actual_time_slot_is_reconciled(self):
        self.job(1,'AWAITING_ORDER','21'); self.job(2,'AWAITING_ORDER','22'); self.order()
        self.assertEqual([r['job_id'] for r in self.db.reconcile_booked_slots_with_jobs('u')], [1])
        self.assertEqual(self.db.reconcile_booked_slots_with_jobs('u'), [])

    def test_ambiguous_jobs_are_left_pending(self):
        self.job(1,'AWAITING_ORDER','21'); self.job(2,'AWAITING_ORDER','21'); self.order()
        self.assertEqual(self.db.reconcile_booked_slots_with_jobs('u'), [])

    def test_earlier_cancelled_or_already_attributed_order_is_not_reused(self):
        self.job(1,'AWAITING_ORDER','21'); self.order(2)
        self.assertEqual(self.db.reconcile_booked_slots_with_jobs('u'), [])
        self.sql.execute("UPDATE user_order_sync SET order_status=1, order_created_at='2000-01-01 09:00:00'")
        self.assertEqual(self.db.reconcile_booked_slots_with_jobs('u'), [])
        self.sql.execute("UPDATE user_order_sync SET order_created_at=?", (self.now,))
        self.sql.execute("INSERT INTO user_booked_slot(source_job_id,order_id) VALUES(2,'O')")
        self.assertEqual(self.db.reconcile_booked_slots_with_jobs('u'), [])

    def test_read_timeout_takes_priority_over_occupied_but_not_success(self):
        bridge = object.__new__(LegacyBookingBridge)
        def lane(flag, message):
            return {'result': BookingResult.from_dict({'result':flag,'message':message})}
        timeout = lane('0','__network_error__:ReadTimeout')
        occupied = lane('0','已被预订')
        success = lane('1','预约成功')
        self.assertIs(min([occupied,timeout], key=bridge._lane_result_rank),timeout)
        self.assertIs(min([timeout,success], key=bridge._lane_result_rank),success)
        self.assertFalse(bridge._is_terminal_result(lane('0','__network_error__:ConnectTimeout')['result']))

    def test_quota_exhaustion_and_registration_are_scoped(self):
        coord = UserBookingCoordinator()
        day = date.today()
        with coord.booking_slot('u',1,1,day,'08:00') as (first, n1):
            with coord.booking_slot('u',2,2,day,'08:00') as (other_venue, n2):
                with coord.booking_slot('u',3,1,day + timedelta(days=1),'08:00') as (tomorrow, n3):
                    with coord.booking_slot('u',4,1,day,'09:00') as (same, n4):
                        self.assertEqual((n1,n2,n3,n4),(1,1,1,2))
                        coord.on_quota_exhausted('u',1,day)
                        self.assertTrue(first.is_set() and same.is_set())
                        self.assertFalse(other_venue.is_set() or tomorrow.is_set())
        self.assertEqual(coord._active_jobs, {})

    def test_booking_loop_stops_on_lost_receipt_with_two_candidates(self):
        from test_booking_candidates import DAY, TIME_NO, FakeRuntime

        bridge = LegacyBookingBridge(Path.cwd(), config={
            'BOOKING_IMMEDIATE_OPEN_DELAY_SECONDS': 1, 'CAPTCHA_REALTIME_REFILL_ENABLED': False,
        })
        runtime = FakeRuntime()
        runtime.manager = Mock()
        base_session = UserSession()
        self.addCleanup(base_session.close)
        runtime.manager.get.return_value = base_session
        runtime.manager.get_captcha_pool_snapshot.return_value = {'pool_size': 10}
        runtime.manager.acquire_captcha_bundle.return_value = Mock(fetched_at=datetime.now(timezone.utc))
        runtime.manager.pay_field.return_value = BookingResult.from_dict(
            {'result': '0', 'message': '__network_error__:ReadTimeout'}
        )
        bridge.runtime = lambda: nullcontext(runtime)
        bridge._ensure_booking_app_ready = Mock()
        payload = {'user_key':'u','court_id':42,'target_day':str(DAY),'advance_day':1,
                   'time_no':TIME_NO,'field_ids':['12','11']}
        with patch('services.Database') as database:
            database.return_value.get_venue.return_value = {'advancenum': 0}
            database.return_value.count_recent_similar_jobs.return_value = 0
            database.return_value.get_booking_slot_profile_stat.return_value = None
            result = bridge.book_payload(payload, immediate=True)
        self.assertEqual(result['status'],'AWAITING_ORDER')
        self.assertEqual(result['selected_field']['field_id'],'12')
        self.assertEqual(result['attempts'],1)
        self.assertEqual(runtime.manager.pay_field.call_count,1)

    def test_cancel_does_not_discard_pending_confirmation(self):
        self.job(1, 'AWAITING_ORDER', '21')
        self.assertFalse(self.db.update_booking_job_status(1, 'CANCELLED', '用户取消'))
        status = self.sql.execute('SELECT status FROM booking_job').fetchone()['status']
        self.assertEqual(status, 'AWAITING_ORDER')

    def test_restart_only_schedules_remaining_order_checks(self):
        self._check_restart_budget({}, 5)

    def test_restart_respects_custom_order_check_budget(self):
        self._check_restart_budget({'ORDER_SYNC_MAX_RETRIES': 3}, 3)

    def _check_restart_budget(self, config, budget):
        self.job(1, 'AWAITING_ORDER', '21')
        manager = object.__new__(BackgroundJobManager)
        manager.config = {'TZ_NAME': 'Asia/Shanghai', **config}
        manager.scheduler_enabled = True
        manager.scheduler = Mock()
        manager.scheduler.get_job.return_value = None
        manager._db = lambda: self.db
        self.db.close = Mock()
        for checks in range(budget + 1):
            with self.subTest(checks=checks):
                manager.scheduler.reset_mock()
                manager._reschedule_pending_jobs()
                if checks < budget:
                    args, kwargs = manager.scheduler.add_job.call_args
                    self.assertEqual(args, (manager.run_order_sync_job,))
                    self.assertEqual(kwargs['args'], [1])
                else:
                    manager.scheduler.add_job.assert_not_called()
                    self.assertEqual(self.sql.execute(
                        'SELECT status FROM booking_job WHERE job_id=1').fetchone()['status'],
                        'ORDER_UNCONFIRMED')
                self.sql.execute("INSERT INTO booking_job_log(job_id,stage) VALUES(1,'order_check')")

    def test_failed_order_check_does_not_consume_confirmation_budget(self):
        self.job(1, 'AWAITING_ORDER', '21')
        manager = object.__new__(BackgroundJobManager)
        manager._db = lambda: self.db
        self.db.close = Mock()
        self.db.get_booking_job = Mock(return_value={
            'user_key': 'u', 'payload': {}, 'status_raw': 'AWAITING_ORDER'})
        self.db.add_job_log = lambda job_id, stage, *args: self.sql.execute(
            'INSERT INTO booking_job_log(job_id,stage) VALUES(?,?)', (job_id, stage))
        manager.bridge = Mock()
        manager.bridge.sync_user_orders.side_effect = RuntimeError('offline')
        manager.run_order_sync_job(1)
        stages = [r['stage'] for r in self.sql.execute('SELECT stage FROM booking_job_log')]
        self.assertNotIn('order_check', stages)
        self.assertNotIn('order_check_done', stages)

    def test_late_order_can_reconcile_closed_confirmation(self):
        self.job(1, 'ORDER_UNCONFIRMED', '21')
        self.order()
        self.assertEqual([r['job_id'] for r in self.db.reconcile_booked_slots_with_jobs('u')], [1])

    def test_unexpected_auth_redirect_preserves_session(self):
        from app.service.crawler import BookingAuthUnavailable
        session = UserSession()
        self.addCleanup(session.close)
        session.get = Mock(return_value=Mock(status_code=302, url='https://example.invalid',
                          headers={'Location':'http://unexpected.invalid/login'}))
        store = Mock()
        store.load.return_value = {'id_token':'example','username':'u'}
        with self.assertRaisesRegex(BookingAuthUnavailable, '非预期主机'):
            session.jump_to_app('u', store)
        self.assertEqual(session.get.call_count, 1)
