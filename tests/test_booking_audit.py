import json
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

from services import Database, LegacyBookingBridge, describe_booking_outcome
from test_booking_candidates import DAY, TIME_NO, _raw_field


class CaptureConnection:
    def __init__(self):
        self.payloads = []

    @contextmanager
    def cursor(self):
        cursor = Mock(lastrowid=1)
        cursor.execute.side_effect = lambda sql, params: self.payloads.append(json.loads(params[7]))
        yield cursor

    def commit(self):
        pass

    def rollback(self):
        pass


class BookingAuditTests(unittest.TestCase):
    def test_creation_records_ordered_candidates_without_mutating_input(self):
        database = object.__new__(Database)
        database.conn = CaptureConnection()
        raw_rows = [_raw_field(n, n + 10) for n in range(1, 4)]
        database.list_field_rows_for_venue_day = Mock(
            return_value=[{'raw_json': json.dumps(row)} for row in raw_rows]
        )
        payload = {'target_day': DAY.isoformat(), 'court_id': 42,
                   'time_no': TIME_NO, 'field_ids': ['13', '11']}
        database.create_booking_job(user_key='u', venue_id=42, target_day=DAY.isoformat(),
                                    open_day=DAY.isoformat(), time_no=TIME_NO, field_id=None,
                                    display_name=None, payload=payload,
                                    prepare_run_at='2026-10-22 08:40:00',
                                    booking_run_at='2026-10-23 08:39:15')
        saved = database.conn.payloads[0]
        self.assertNotIn('_creation_snapshot', payload)
        fields = saved['_creation_snapshot']['candidates']
        self.assertEqual([field['field_id'] for field in fields], ['13', '11'])
        self.assertEqual([field['stock_id'] for field in fields], [13, 11])
        raw_rows[2]['sname'] = 'changed later'
        self.assertEqual(fields[0]['display_name'], '3号场')

    def test_missing_verification_before_any_submission_is_not_network_timeout(self):
        result = {'status': 'FAILED', 'message': '预约服务器响应超时/不可达', 'attempts': 0,
                  'attempt_counters': {'null_result': 3},
                  'captcha_pool': {'captcha_stats': {'miss': 9}}}
        summary = describe_booking_outcome(result)
        self.assertEqual(summary['code'], 'NOT_SUBMITTED_VERIFICATION')
        self.assertIn('未发出', summary['message'])
        self.assertNotIn('服务器响应超时', summary['message'])
        self.assertEqual(result['message'], '预约服务器响应超时/不可达')

    def test_response_loss_retains_unknown_result(self):
        summary = describe_booking_outcome({'status': 'AWAITING_ORDER', 'attempts': 3})
        self.assertEqual(summary['code'], 'AWAITING_ORDER')
        self.assertIn('订单', summary['message'])

    def test_pending_payment_is_an_ordered_result(self):
        summary = describe_booking_outcome({'status': 'SUCCESS', 'attempts': 1})
        self.assertEqual(summary['code'], 'ORDER_CREATED')

    def test_attempted_empty_response_is_not_called_not_submitted(self):
        summary = describe_booking_outcome({'status': 'FAILED', 'attempts': 3,
            'captcha_pool': {'captcha_stats': {'miss': 2}}, 'message': '未获得有效结果'})
        self.assertEqual(summary['code'], 'UNCONFIRMED_RESPONSE')

    def test_original_creation_checks_keep_unavailable_fields_excluded(self):
        rows = [_raw_field(1, 11), _raw_field(2, 12)]
        rows[0]['stock']['using_num'] = 1
        fields = LegacyBookingBridge(Path.cwd())._select_target_fields_from_rows(
            rows, {'target_day': DAY.isoformat(), 'court_id': 42, 'time_no': TIME_NO}
        )
        self.assertEqual([f.field_id for f in fields], ['12'])

    def test_task_detail_shows_snapshot_and_corrected_failure(self):
        from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader

        environment = Environment(loader=ChoiceLoader([
            DictLoader({'layout.html': '{% block content %}{% endblock %}'}),
            FileSystemLoader(str(Path(__file__).resolve().parents[1] / 'templates')),
        ]), autoescape=True)
        environment.filters['booking_status_text'] = str
        environment.globals['url_for'] = lambda endpoint, **kwargs: '/' + endpoint
        row = {'id': 1, 'status_raw': 'FAILED', 'status': 'FAILED', 'prepare_status': 'DONE',
               'booking_status': 'FAILED', 'task_kind': 'single', 'candidate_time_groups': [],
               'payload': {'_creation_snapshot': {'captured_at': '2026-12-01 12:00:00',
                  'candidates': [{'field_id': '31', 'stock_id': 42,
                                  'display_name': '<court>', 'time_no': '09:00-10:00'}]}}}
        html = environment.get_template('task_detail.html').render(
            row=row, logs=[], candidate_rows=[],
            booking_outcome={'message': '未发出预约请求：提交前缺少可用验证码'})
        self.assertIn('创建时的候选参数', html)
        self.assertIn('未发出预约请求', html)
        self.assertIn('&lt;court&gt;', html)
        self.assertNotIn('<court>', html)
