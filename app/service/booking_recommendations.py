"""Aggregate historical automatic reservations without exposing member records.

Rates describe completed automatic tasks, not requests, paid orders or a prediction
for an individual court. Uncertain responses and multi-time jobs without an actual
selected time are deliberately omitted from the resolved denominator.
"""
from __future__ import annotations

import copy
from collections import OrderedDict, defaultdict
from datetime import date, datetime, timedelta
import json
import logging
import math
import re
import threading
import time
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)
MIN_SAMPLES = 10
MIN_ORDERS = 5
CACHE_SECONDS = 60.0
MAX_HISTORY_ROWS = 10_000
MAX_RESULT_ROWS = 30_000
_CACHE: OrderedDict[tuple, tuple[float, dict]] = OrderedDict()
_LOADING: set[tuple] = set()
_CACHE_LOCK = threading.Lock()


def normalize_time_no(value: Any) -> str:
    """Normalize presentation separators without merging distinct time ranges."""
    text = str(value or '').strip().replace('：', ':')
    match = re.fullmatch(r'(\d{1,2}):(\d{2})\s*(?:-|–|—|~|～|至)\s*(\d{1,2}):(\d{2})', text)
    if not match:
        return ''
    h1, m1, h2, m2 = map(int, match.groups())
    if not (0 <= h1 < 24 and 0 <= m1 < 60 and 0 <= h2 <= 24 and 0 <= m2 < 60):
        return ''
    if (h2 == 24 and m2 != 0) or h1 * 60 + m1 >= h2 * 60 + m2:
        return ''
    return f'{h1:02}:{m1:02}-{h2:02}:{m2:02}'


def _mapping(value: Any) -> dict:
    if isinstance(value, Mapping):
        return dict(value)
    try:
        result = json.loads(value or '{}')
    except (TypeError, ValueError):
        return {}
    return dict(result) if isinstance(result, Mapping) else {}


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, date):
        result = datetime.combine(value, datetime.min.time())
    else:
        try:
            result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        except (TypeError, ValueError):
            return None
    if result.tzinfo is not None:
        result = result.astimezone(ZoneInfo('Asia/Shanghai')).replace(tzinfo=None)
    return result


def _truthy(value: Any) -> bool:
    return value is True or str(value or '').strip().lower() in {'true', '1', 'yes'}


def _empty(lookback_days: int, *, available: bool = True) -> dict:
    return dict(available=available, lookback_days=lookback_days, slots={},
                baseline_success_rate=None, min_samples=MIN_SAMPLES, min_orders=MIN_ORDERS,
                scope='global_venue_time', sample_unit='resolved_automatic_task')


def _wilson_lower(successes: int, total: int) -> float:
    if not total:
        return 0.0
    p = successes / total
    z2 = 1.96 ** 2
    return (p + z2 / (2 * total) - 1.96 * math.sqrt((p * (1-p) + z2 / (4*total)) / total)) / (1 + z2 / total)


def aggregate_recommendations(
    jobs: Iterable[Mapping[str, Any]], orders: Iterable[Mapping[str, Any]] = (),
    results: Iterable[Mapping[str, Any]] = (), *, venue_id: int,
    lookback_days: int = 90, now: datetime | None = None,
) -> dict:
    """Build public aggregates from private history rows, leaving inputs untouched.

    An attributed school order makes a stale failed/unconfirmed task a success.
    School order creation is the success criterion, regardless of later payment or
    cancellation. Orders without an unambiguous automatic task are not counted.
    """
    days = max(1, min(int(lookback_days), 365))
    end = _timestamp(now or datetime.now(ZoneInfo('Asia/Shanghai')))
    start = end - timedelta(days=days)
    output = _empty(days)
    by_job: dict[str, dict] = {}
    for item in jobs:
        row = dict(item)
        if str(row.get('venue_id')) != str(venue_id):
            continue
        jid = str(row.get('job_id') or '')
        if not jid:
            continue
        previous = by_job.get(jid)
        rank = (_timestamp(row.get('updated_at')) or datetime.min,
                row.get('history_source') == 'active')
        old_rank = ((_timestamp(previous.get('updated_at')) or datetime.min,
                     previous.get('history_source') == 'active') if previous else None)
        if previous is None or rank > old_rank:
            by_job[jid] = row

    final_by_job: dict[str, dict] = {}
    manual: set[str] = set()
    for item in results:
        jid = str(item.get('job_id') or '')
        detail = _mapping(item.get('detail', item.get('detail_json')))
        if _truthy(detail.get('immediate')):
            manual.add(jid)
        if 'status' not in detail and 'attempts' not in detail:
            continue
        stamp = _timestamp(item.get('created_at')) or datetime.min
        previous = final_by_job.get(jid)
        if previous is None or stamp >= previous['stamp']:
            final_by_job[jid] = {'stamp': stamp, 'detail': detail}

    eligible = {}
    for jid, row in by_job.items():
        payload = _mapping(row.get('payload', row.get('payload_json')))
        if jid in manual or _truthy(payload.get('immediate')) or _truthy(row.get('immediate')):
            continue
        executed = _timestamp(row.get('last_booking_at')) or _timestamp(row.get('booking_run_at'))
        if executed is None or not start <= executed <= end:
            continue
        row['payload'] = payload
        row['final'] = final_by_job.get(jid, {}).get('detail', {})
        eligible[jid] = row

    school_orders = [dict(row) for row in orders]
    # A valid direct success receipt can survive a failed user_booked_slot insert.
    for jid, row in eligible.items():
        result = _mapping(row['final'].get('result'))
        nested_order = _mapping(result.get('order'))
        order_id = result.get('order_id') or nested_order.get('order_id')
        if order_id and str(row['final'].get('status') or '').upper() == 'SUCCESS':
            selected = _mapping(row['final'].get('selected_field'))
            school_orders.append(dict(source_job_id=jid, order_id=order_id, venue_id=venue_id,
                time_no=selected.get('time_no') or row.get('time_no'),
                order_created_at=nested_order.get('created_at') or row.get('last_booking_at')))

    submission_index: dict[tuple, list[tuple[str, datetime, datetime]]] = defaultdict(list)
    for jid, job in eligible.items():
        selected = _mapping(job['payload'].get('_submitted_field')) or _mapping(job['final'].get('selected_field'))
        sent = _timestamp(selected.get('submitted_at'))
        finished = _timestamp(job.get('last_booking_at'))
        slot = normalize_time_no(selected.get('time_no'))
        if sent and finished and slot and selected.get('field_id') and selected.get('stock_id'):
            key = (str(job.get('user_key') or ''), str(job.get('target_day')), slot,
                   str(selected['field_id']), str(selected['stock_id']))
            submission_index[key].append((jid, sent, finished))

    order_jobs: dict[str, set[str]] = defaultdict(set)
    order_times: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in school_orders:
        if str(row.get('venue_id', row.get('service_id'))) != str(venue_id):
            continue
        oid = str(row.get('order_id') or '').strip()
        slot = normalize_time_no(row.get('time_no'))
        stamp = _timestamp(row.get('order_created_at'))
        if not oid or not slot or stamp is None or not start <= stamp <= end:
            continue
        jid = str(row.get('source_job_id') or '')
        if not jid:
            # Match unlinked synced orders only with the same member, day, exact
            # submitted field/stock/time and a narrow actual submission window.
            key = (str(row.get('user_key') or ''), str(row.get('target_day')), slot,
                   str(row.get('stockdetail_id') or ''), str(row.get('stock_id') or ''))
            candidates = [candidate for candidate, sent, finished in submission_index.get(key, [])
                          if sent - timedelta(seconds=5) <= stamp <= finished + timedelta(seconds=10)]
            if len(candidates) == 1:
                jid = candidates[0]
        if jid in eligible:
            order_jobs[oid].add(jid)
            order_times[(jid, oid)].add(slot)

    # Corrupt or duplicate historical attribution never counts one order twice.
    job_orders: dict[str, dict[str, str]] = defaultdict(dict)
    for oid, jids in order_jobs.items():
        if len(set().union(*(order_times[(jid, oid)] for jid in jids))) != 1:
            continue
        winner = min(jids, key=lambda value: (int(value) if value.isdigit() else math.inf, value))
        job_orders[winner][oid] = next(iter(order_times[(winner, oid)]))
    duplicate_success_jobs = {jid for oid, jids in order_jobs.items() for jid in jids
                              if jid not in job_orders or oid not in job_orders[jid]}

    totals: dict[str, dict] = {}
    for jid, row in eligible.items():
        status = str(row.get('status') or '').upper()
        final = row['final']
        payload = row['payload']
        selected = _mapping(final.get('selected_field')) or _mapping(payload.get('_submitted_field'))
        groups = payload.get('candidate_time_groups') or []
        candidate_times = {normalize_time_no(g.get('time_no')) for g in groups if isinstance(g, Mapping)} - {''}
        confirmed = job_orders.get(jid, {})
        # SQL JSON projections represent an absent count as null. Only explicit
        # zero is evidence that a failed task never made a booking request;
        # preserve older records with unknown counts and any confirmed order.
        attempt_count = final.get('attempts')
        explicitly_unsubmitted = (
            type(attempt_count) in (int, float) and attempt_count == 0
        ) or (isinstance(attempt_count, str) and attempt_count.strip() == '0')
        if status in {'FAILED', 'FINISHED'} and explicitly_unsubmitted and not confirmed:
            continue
        actual_times = set(confirmed.values())
        if len(actual_times) > 1:
            # One multi-time task with several orders is not a per-slot trial.
            continue
        slot = next(iter(actual_times), '') or normalize_time_no(selected.get('time_no'))
        if not slot and len(candidate_times) > 1:
            continue
        slot = slot or normalize_time_no(row.get('time_no'))
        if not slot or status == 'CANCELLED' and not confirmed:
            continue
        count = totals.setdefault(slot, dict(sample_count=0, success_count=0, order_ids=set(), unresolved_count=0))
        if jid in duplicate_success_jobs:
            continue
        success = bool(confirmed) or status == 'SUCCESS'
        last_message = str(row.get('last_message') or '')
        uncertain = (any(marker in last_message for marker in ('未获得有效结果','结果未确认','未收到完整回执','响应超时','__network_error__'))
                     or status in {'SCHEDULED','PREPARING','PREPARED','PREPARE_FAILED','BOOKING','AWAITING_ORDER','ORDER_UNCONFIRMED'}
                     or final.get('outcome_code') in {'UNCONFIRMED_RESPONSE','AWAITING_ORDER','ORDER_UNCONFIRMED'}
                     or str(_mapping(final.get('result')).get('message') or '').startswith('__network_error__:'))
        if success:
            count['sample_count'] += 1
            count['success_count'] += 1
            count['order_ids'].update(confirmed)
        elif uncertain:
            count['unresolved_count'] += 1
        elif status in {'FINISHED','FAILED'}:
            count['sample_count'] += 1

    total_samples = sum(row['sample_count'] for row in totals.values())
    total_successes = sum(row['success_count'] for row in totals.values())
    baseline = total_successes / total_samples if total_samples else None
    output['baseline_success_rate'] = baseline
    output['sample_count'] = total_samples
    candidates = []
    for slot, count in sorted(totals.items()):
        n, wins = count['sample_count'], count['success_count']
        rate = wins / n if n else None
        record = dict(sample_count=n, success_count=wins, order_count=len(count['order_ids']),
                      unresolved_count=count['unresolved_count'], success_rate=rate,
                      recommended=False, label='样本积累中' if n < MIN_SAMPLES else '历史参考')
        output['slots'][slot] = record
        if n >= MIN_SAMPLES and record['order_count'] >= MIN_ORDERS:
            candidates.append((_wilson_lower(wins,n), slot))
    # Comparison needs another observed slot, and the confidence-adjusted rate
    # must exceed the pooled venue rate. This avoids highlighting 1/1 samples.
    if len([c for c in totals.values() if c['sample_count'] >= MIN_SAMPLES]) >= 2 and baseline is not None:
        candidates.sort(reverse=True)
        cap = max(1, math.ceil(len(candidates) / 3))
        for lower, slot in candidates[:cap]:
            if lower > baseline:
                output['slots'][slot].update(recommended=True, label='历史表现较好')
    return output


def _queries() -> tuple[str, str, str]:
    payload = "IF(JSON_VALID(payload_json), JSON_OBJECT('candidate_time_groups',JSON_EXTRACT(payload_json,'$.candidate_time_groups'),'_submitted_field',JSON_EXTRACT(payload_json,'$._submitted_field'),'immediate',JSON_EXTRACT(payload_json,'$.immediate')),NULL)"
    branches=[]
    for table,source in [('booking_job','active'),('booking_job_archive','archive')]:
        branches.append(f"SELECT job_id,venue_id,user_key,target_day,time_no,status,last_message,booking_run_at,last_booking_at,updated_at,{payload} AS payload_json,'{source}' AS history_source FROM {table} WHERE venue_id=%s AND ((booking_run_at >= %s AND booking_run_at <= %s) OR (last_booking_at >= %s AND last_booking_at <= %s))")
    jobs = 'SELECT * FROM ('+' UNION ALL '.join(branches)+f') AS recommendation_jobs LIMIT {MAX_HISTORY_ROWS+1}'
    detail = "JSON_OBJECT('immediate',JSON_EXTRACT(l.detail_json,'$.immediate'),'status',JSON_EXTRACT(l.detail_json,'$.status'),'attempts',JSON_EXTRACT(l.detail_json,'$.attempts'),'outcome_code',JSON_EXTRACT(l.detail_json,'$.outcome_code'),'selected_field',JSON_EXTRACT(l.detail_json,'$.selected_field'),'result',JSON_OBJECT('order_id',JSON_EXTRACT(l.detail_json,'$.result.order_id'),'order',JSON_OBJECT('order_id',JSON_EXTRACT(l.detail_json,'$.result.order.order_id'),'created_at',JSON_EXTRACT(l.detail_json,'$.result.order.created_at')),'message',JSON_EXTRACT(l.detail_json,'$.result.message')))"
    branches=[]
    for logs,jobs_table in [('booking_job_log','booking_job'),('booking_job_log_archive','booking_job_archive')]:
        branches.append(f"SELECT l.job_id,l.log_id,l.created_at,IF(JSON_VALID(l.detail_json),{detail},NULL) AS detail_json FROM {logs} l JOIN {jobs_table} j ON j.job_id=l.job_id WHERE j.venue_id=%s AND l.stage='booking' AND l.created_at >= %s AND l.created_at <= %s AND JSON_VALID(l.detail_json) AND (JSON_CONTAINS_PATH(IF(JSON_VALID(l.detail_json),l.detail_json,'{{}}'),'one','$.immediate','$.status','$.attempts'))")
    results='SELECT * FROM ('+' UNION ALL '.join(branches)+f') AS recommendation_results LIMIT {MAX_RESULT_ROWS+1}'
    orders=f"""SELECT * FROM (
        SELECT b.source_job_id,b.order_id,b.venue_id,b.time_no,b.target_day,b.user_key,
               b.field_id AS stockdetail_id,NULL AS stock_id,COALESCE(b.order_created_at,b.created_at) AS order_created_at
        FROM user_booked_slot b WHERE b.venue_id=%s AND COALESCE(b.order_created_at,b.created_at) >= %s AND COALESCE(b.order_created_at,b.created_at) <= %s
        UNION ALL
        SELECT b.source_job_id,u.order_id,u.service_id AS venue_id,u.time_no,u.target_day,u.user_key,u.stockdetail_id,u.stock_id,u.order_created_at
        FROM user_order_sync u LEFT JOIN user_booked_slot b ON b.order_id=u.order_id
        WHERE u.service_id=%s AND u.order_created_at >= %s AND u.order_created_at <= %s
        ) AS recommendation_orders LIMIT {MAX_HISTORY_ROWS+1}"""
    return jobs,results,orders


def get_venue_recommendations(db: Any, venue_id: int, *, lookback_days: int = 90, now: datetime | None = None) -> dict:
    """Read bounded history in three queries, caching aggregate values for 60 s.

    No database connection is retained. Concurrent refreshes reuse stale aggregates
    or temporarily omit recommendations; a database error never blocks selection.
    """
    days=max(1,min(int(lookback_days),365))
    end=_timestamp(now or datetime.now(ZoneInfo('Asia/Shanghai')))
    start=end-timedelta(days=days)
    config=getattr(db,'config',{}) or {}
    identity=tuple(str(config.get(k,'')) for k in ('DB_HOST','DB_PORT','DB_NAME','DB_USER'))
    key=identity+(int(venue_id),days,end.date().isoformat()) if any(identity) else None
    current=time.monotonic()
    if key is not None:
        with _CACHE_LOCK:
            cached=_CACHE.get(key)
            if cached and cached[0] > current:
                _CACHE.move_to_end(key)
                return copy.deepcopy(cached[1])
            if key in _LOADING:
                return copy.deepcopy(cached[1]) if cached else _empty(days,available=False)
            _LOADING.add(key)
    try:
        jobs_sql,results_sql,orders_sql=_queries()
        jobs=db._fetchall(jobs_sql,(venue_id,start,end,start,end)*2)
        results=db._fetchall(results_sql,(venue_id,start,end)*2)
        orders=db._fetchall(orders_sql,(venue_id,start,end)*2)
        if len(jobs)>MAX_HISTORY_ROWS or len(results)>MAX_RESULT_ROWS or len(orders)>MAX_HISTORY_ROWS:
            # Partial samples would silently bias rankings; refuse them instead.
            result=_empty(days,available=False)
        else:
            result=aggregate_recommendations(jobs,orders,results,venue_id=venue_id,lookback_days=days,now=end)
    except Exception:
        logger.warning('Historical booking recommendations temporarily unavailable',exc_info=False)
        result=_empty(days,available=False)
    if key is not None:
        with _CACHE_LOCK:
            _LOADING.discard(key)
            _CACHE[key]=(time.monotonic()+(CACHE_SECONDS if result['available'] else 10.0),copy.deepcopy(result))
            _CACHE.move_to_end(key)
            while len(_CACHE)>128:
                _CACHE.popitem(last=False)
    return result
