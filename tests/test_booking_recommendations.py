"""Contract tests for global historical booking recommendations."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import pytest

from app.service.booking_recommendations import (
    aggregate_recommendations,
    get_venue_recommendations,
    normalize_time_no,
)

NOW = datetime(2026, 12, 9, 16, 0)


def job(job_id, status='SUCCESS', time_no='18:01-19:00', **extra):
    row = dict(job_id=job_id, venue_id=104, user_key=f'user-{job_id}',
               time_no=time_no, target_day='2026-12-11', status=status,
               booking_run_at='2026-12-09 08:39:15', last_booking_at='2026-12-09 08:40:02',
               updated_at='2026-12-09 08:40:02', payload={})
    row.update(extra)
    return row


def order(job_id, order_id=None, time_no='18:01-19:00', **extra):
    row = dict(source_job_id=job_id, order_id=order_id or f'order-{job_id}',
               venue_id=104, time_no=time_no, order_created_at='2026-12-09 08:40:00')
    row.update(extra)
    return row


def aggregate(jobs, orders=(), results=()):
    return aggregate_recommendations(jobs, orders, results, venue_id=104, now=NOW)


@pytest.mark.parametrize(('raw', 'expected'), [
    (' 9:00 — 10:00 ', '09:00-10:00'), ('18：01至19：00', '18:01-19:00'),
    ('18:01-19:00', '18:01-19:00'), ('24:01-25:00', ''), ('tomorrow', ''),
    ('19:00-18:00', ''), ('23:00-24:00', '23:00-24:00')])
def test_time_normalization_keeps_distinct_ranges(raw, expected):
    assert normalize_time_no(raw) == expected


def test_live_archive_and_duplicate_order_rows_are_counted_once():
    archived = job(1, 'FINISHED', updated_at='2026-12-09 08:40:01', history_source='archive')
    active = job(1, history_source='active')
    output = aggregate([archived, active, job(2, 'FINISHED')], [order(1), order(1)])
    slot = output['slots']['18:01-19:00']
    assert (slot['sample_count'], slot['success_count'], slot['order_count']) == (2, 1, 1)
    assert slot['success_rate'] == 0.5


def test_late_confirmed_order_overrides_unconfirmed_job():
    output = aggregate([job(1, 'ORDER_UNCONFIRMED'), job(2, 'AWAITING_ORDER'), job(3, 'FAILED')], [order(1), order(3)])
    slot = output['slots']['18:01-19:00']
    assert (slot['sample_count'], slot['success_count'], slot['order_count']) == (2, 2, 2)
    assert slot['unresolved_count'] == 1


def test_pending_cancelled_and_manual_runs_do_not_distort_rate():
    rows = [job(1), job(2, 'CANCELLED'), job(3, 'SCHEDULED'), job(4, 'BOOKING'), job(5)]
    result = dict(job_id=5, created_at='2026-12-09 08:40:03', detail={'immediate': True, 'attempts': 1, 'status': 'SUCCESS'})
    slot = aggregate(rows, [order(1), order(5)], [result])['slots']['18:01-19:00']
    assert (slot['sample_count'], slot['success_count'], slot['order_count']) == (1, 1, 1)
    assert slot['unresolved_count'] == 2


def test_manual_start_marker_excludes_job_even_if_final_log_missing():
    output = aggregate([job(1)], [order(1)], [dict(job_id=1, detail={'immediate': True})])
    assert output['slots'] == {}


def test_unconfirmed_response_is_not_a_definitive_failure():
    output = aggregate([job(1, 'FAILED'), job(2, 'FINISHED')], [], [
        dict(job_id=1, detail={'status': 'FAILED', 'attempts': 1, 'outcome_code': 'UNCONFIRMED_RESPONSE'}),
        dict(job_id=2, detail={'status': 'FINISHED', 'attempts': 1, 'outcome_code': 'BOOKING_REJECTED'})])
    slot = output['slots']['18:01-19:00']
    assert (slot['sample_count'], slot['success_count'], slot['unresolved_count']) == (1, 0, 1)


def test_cross_time_success_is_attributed_only_to_actual_order_time():
    rows = [job(1, payload={'candidate_time_groups': [
        {'time_no': '18:01-19:00'}, {'time_no': '19:01-20:00'}]})]
    output = aggregate(rows, [order(1, time_no='19:01-20:00')])
    assert output['slots']['19:01-20:00']['success_count'] == 1
    assert output['slots'].get('18:01-19:00', {}).get('sample_count', 0) == 0


def test_ambiguous_cross_time_result_never_guesses_success_for_all_candidates():
    row = job(1, payload={'candidate_time_groups': [
        {'time_no': '18:01-19:00'}, {'time_no': '19:01-20:00'}]})
    output = aggregate([row])
    assert sum(s['sample_count'] for s in output['slots'].values()) == 0


def test_two_jobs_claiming_one_order_do_not_inflate_success():
    output = aggregate([job(1), job(2)], [order(1, 'same-order'), order(2, 'same-order')])
    slot = output['slots']['18:01-19:00']
    assert slot['order_count'] == 1
    assert slot['success_count'] <= 1


def test_lookback_filters_old_future_and_other_venue_records():
    output = aggregate([
        job(1), job(2, last_booking_at=NOW-timedelta(days=91), booking_run_at=NOW-timedelta(days=91)),
        job(3, last_booking_at=NOW+timedelta(days=1), booking_run_at=NOW+timedelta(days=1)),
        job(4, venue_id=103)], [order(1)])
    assert output['slots']['18:01-19:00']['sample_count'] == 1


def test_high_rate_with_tiny_sample_is_not_recommended():
    output = aggregate([job(1), job(2)], [order(1), order(2)])
    slot = output['slots']['18:01-19:00']
    assert slot['success_rate'] == 1.0
    assert slot['recommended'] is False
    assert slot['label'] == '样本积累中'


def test_relative_recommendation_requires_success_rate_and_order_evidence():
    rows = [job(i, 'SUCCESS' if i <= 16 else 'FINISHED') for i in range(1, 21)]
    rows += [job(i, 'SUCCESS' if i < 105 else 'FINISHED', time_no='19:01-20:00') for i in range(101, 121)]
    orders = [order(i) for i in range(1,17)] + [order(i, time_no='19:01-20:00') for i in range(101,105)]
    output = aggregate(rows, orders)
    assert output['baseline_success_rate'] == 0.5
    assert output['slots']['18:01-19:00']['recommended'] is True
    assert output['slots']['19:01-20:00']['recommended'] is False
    assert output['slots']['18:01-19:00']['label'] == '历史表现较好'


def test_a_single_supported_slot_can_be_recommended_without_false_relative_claim():
    rows = [job(i) for i in range(1,16)]
    output = aggregate(rows, [order(i) for i in range(1,16)])
    # A relative recommendation needs a comparison group in the venue.
    assert output['slots']['18:01-19:00']['recommended'] is False


def test_zero_success_is_zero_not_missing():
    slot = aggregate([job(i, 'FINISHED') for i in range(12)])['slots']['18:01-19:00']
    assert slot['success_rate'] == 0.0
    assert slot['order_count'] == 0
    assert not slot['recommended']


def test_result_contains_no_private_identifiers_or_payload():
    row = job(1, payload={'password':'sensitive', 'token':'secret', 'note':'private note'})
    output = aggregate([row], [order(1)])
    serialized = json.dumps(output)
    for private in ['user-1', 'order-1', 'sensitive', 'private note', 'password', 'token']:
        assert private not in serialized


class FakeDatabase:
    def __init__(self, name, rows=None, failure=False):
        self.config = dict(DB_HOST='db', DB_PORT=3306, DB_NAME=name, DB_USER='app')
        self.rows = rows or [job(1)]
        self.failure = failure
        self.calls = []
    def _fetchall(self, sql, params=()):
        self.calls.append((sql, params))
        if self.failure:
            raise RuntimeError('private database error')
        if 'recommendation_jobs' in sql:
            return deepcopy(self.rows)
        if 'recommendation_results' in sql:
            return []
        if 'recommendation_orders' in sql:
            return [order(1)]
        raise AssertionError('Unexpected query')


def test_reader_cache_reuses_value_without_cross_database_leak():
    a = FakeDatabase('cache-a')
    first = get_venue_recommendations(a,104,now=NOW)
    first['slots'].clear()
    second = get_venue_recommendations(a,104,now=NOW)
    assert second['slots']['18:01-19:00']['sample_count'] == 1
    assert len(a.calls) == 3
    b=FakeDatabase('cache-b',rows=[job(2,'FINISHED')])
    assert get_venue_recommendations(b,104,now=NOW)['slots']['18:01-19:00']['success_rate'] == 0
    assert len(b.calls)==3


def test_reader_fails_open_without_exposing_query_or_database_details():
    output=get_venue_recommendations(FakeDatabase('failed-cache',failure=True),104,now=NOW)
    assert output['available'] is False
    assert output['slots'] == {}
    assert 'private' not in json.dumps(output)


def test_reader_is_select_only_and_bounded():
    db=FakeDatabase('select-cache')
    get_venue_recommendations(db,104,now=NOW)
    assert len(db.calls)==3
    assert all('SELECT' in query.upper() and 'LIMIT' in query.upper() for query,_ in db.calls)
    assert all(not any(word in query.upper().split() for word in ['UPDATE','DELETE','INSERT','ALTER']) for query,_ in db.calls)


def test_legacy_unconfirmed_result_message_is_not_counted_as_failure():
    rows = [job(1, 'FINISHED', last_message='窗口结束，未获得有效结果'), job(2,'FINISHED',last_message='已被预定')]
    result = aggregate(rows)
    assert result['slots']['18:01-19:00']['sample_count'] == 1
    assert result['slots']['18:01-19:00']['unresolved_count'] == 1


def test_one_order_with_conflicting_times_is_not_guessed_into_a_slot():
    rows = [job(1, payload={'candidate_time_groups':[{'time_no':'18:01-19:00'},{'time_no':'19:01-20:00'}]})]
    result = aggregate(rows,[order(1,'same',time_no='18:01-19:00'),order(1,'same',time_no='19:01-20:00')])
    assert sum(s['success_count'] for s in result['slots'].values()) == 0


def test_small_opposing_sample_does_not_create_relative_recommendation():
    rows=[job(i) for i in range(1,21)] + [job(30,'FINISHED',time_no='19:01-20:00')]
    result=aggregate(rows,[order(i) for i in range(1,21)])
    assert not result['slots']['18:01-19:00']['recommended']


def test_bounded_reader_refuses_truncated_history_instead_of_biased_rate(monkeypatch):
    import app.service.booking_recommendations as mod
    monkeypatch.setattr(mod, 'MAX_HISTORY_ROWS', 1)
    db = FakeDatabase('truncated-cache', rows=[job(1),job(2)])
    result=get_venue_recommendations(db,104,now=NOW)
    assert result['available'] is False
    assert result['slots'] == {}


def test_cache_expires_and_refreshes(monkeypatch):
    import app.service.booking_recommendations as mod
    clock=[1000.0]
    monkeypatch.setattr(mod.time,'monotonic',lambda:clock[0])
    db=FakeDatabase('expiry-cache')
    assert get_venue_recommendations(db,104,now=NOW)['slots']['18:01-19:00']['success_count'] == 1
    db.rows=[job(2,'FINISHED')]
    clock[0] += 61
    assert get_venue_recommendations(db,104,now=NOW)['slots']['18:01-19:00']['success_count'] == 0
    assert len(db.calls)==6


def test_input_objects_are_not_mutated():
    rows=[job(1,payload={'candidate_time_groups':[{'time_no':'18:01-19:00'}]})]
    original=deepcopy(rows)
    aggregate(rows,[order(1)])
    assert rows==original


def test_unlinked_school_order_requires_exact_unambiguous_submission():
    selected={'time_no':'18:01-19:00','field_id':'field-1','stock_id':9,'submitted_at':'2026-12-09 08:40:00'}
    row=job(1,'AWAITING_ORDER',payload={'_submitted_field':selected})
    standalone=order(None,'unlinked',user_key='user-1',target_day='2026-12-11',stockdetail_id='field-1',stock_id=9)
    output=aggregate([row],[standalone])
    assert output['slots']['18:01-19:00']['success_count']==1
    assert output['slots']['18:01-19:00']['order_count']==1
    duplicate=job(2,'AWAITING_ORDER',user_key='user-1',payload={'_submitted_field':selected})
    ambiguous=aggregate([row,duplicate],[standalone])
    assert ambiguous['slots']['18:01-19:00']['success_count']==0
    assert ambiguous['slots']['18:01-19:00']['unresolved_count']==2


def test_expired_payment_order_still_counts_successful_order_creation():
    output=aggregate([job(1,'FINISHED')],[order(1,order_status=2)])
    assert output['slots']['18:01-19:00']['success_count']==1


@pytest.mark.parametrize('status', ['FAILED', 'FINISHED'])
@pytest.mark.parametrize('attempts', [0, '0'])
def test_explicit_zero_submissions_are_excluded_from_resolved_samples(status, attempts):
    output=aggregate([job(1,status)],results=[dict(job_id=1,detail={
        'status':status,'attempts':attempts,'outcome_code':'NOT_SUBMITTED'})])
    assert output['sample_count'] == 0
    assert sum(slot['sample_count'] for slot in output['slots'].values()) == 0


@pytest.mark.parametrize('detail', [
    {'status':'FAILED'}, {'status':'FAILED','attempts':None},
    {'status':'FINISHED','attempts':None}, {'status':'FAILED','attempts':''},
])
def test_missing_or_null_attempt_count_keeps_legacy_resolved_records(detail):
    output=aggregate([job(1,detail['status'])],results=[dict(job_id=1,detail=detail)])
    assert output['sample_count'] == 1


def test_late_order_confirmation_overrides_old_zero_attempt_record():
    output=aggregate([job(1,'FAILED')],[order(1)],results=[dict(job_id=1,detail={
        'status':'FAILED','attempts':0,'outcome_code':'NOT_SUBMITTED'})])
    slot=output['slots']['18:01-19:00']
    assert (slot['sample_count'],slot['success_count'],slot['order_count']) == (1,1,1)
