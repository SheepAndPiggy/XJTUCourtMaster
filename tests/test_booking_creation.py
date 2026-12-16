"""Exercise the web and assistant entry points without a scheduler or school requests."""
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

from llm_model.context import AIRequestContext
from llm_model.tool_wrappers import AIToolError, _create_booking_job_for_user
from services import Database, LegacyBookingBridge
from test_booking_audit import CaptureConnection
from test_booking_candidates import TIME_NO, _raw_field
from test_recommendation_route import load_web_module

LATE = "20:01-21:00"


@pytest.fixture
def booking():
    web = load_web_module()
    web.app.config.update(TESTING=True, SECRET_KEY="test")
    manager = web.app.extensions["job_manager"]
    manager.bridge = LegacyBookingBridge(Path.cwd())
    manager.bridge.analyze_booking_strategy = Mock(return_value={})
    day = (datetime.now(ZoneInfo("Asia/Shanghai")).date() + timedelta(days=1)).isoformat()
    rows = []
    for i in range(1, 12):
        raw = _raw_field(i, i)
        raw["stock"].update(s_date=day, time_no=LATE if i == 11 else TIME_NO)
        rows.append(dict(field_id=str(i), raw_json=raw))
    db = Mock()
    db.conn = CaptureConnection()
    db.get_venue.return_value = dict(advanceday=2, advancenum=2)
    db.list_field_rows_for_venue_day.return_value = rows
    db.find_active_duplicate_booking_job.return_value = None
    db.list_active_booking_claims.return_value = []
    db.booking_create_lock_name = Database.booking_create_lock_name
    db.create_booking_job.side_effect = lambda **kw: Database.create_booking_job(db, **kw)
    with patch.object(web, "Database", return_value=db), web.app.test_client() as client:
        with client.session_transaction() as session:
            session.update(user_key="demo", is_admin=True, _csrf_token="test")

        def post(**kwargs):
            data = dict(target_day=day, time_no=TIME_NO, field_ids=["1"])
            data.update(kwargs)
            return client.post("/venues/42/book", json=data, headers={"X-CSRF-Token": "test"})

        yield post, db, manager, rows, day


def test_ordered_snapshot_uses_one_read_and_no_raw_log(booking):
    post, db, manager, rows, day = booking
    result = post(field_ids=["2", "11", "1"], candidate_time_groups=[
        dict(time_no=TIME_NO, field_ids=["2", "1"]), dict(time_no=LATE, field_ids=["11"])])
    assert result.status_code == 200 and result.json["task_type"] == "candidate"
    db.list_field_rows_for_venue_day.assert_called_once()
    db.release_named_lock.assert_called_once_with(f"xjtu_booking_create:42:{day}")
    manager.schedule_booking_pair.assert_called_once_with(1)
    saved = db.conn.payloads[0]["_creation_snapshot"]["candidates"]
    assert [(f["time_no"], f["field_id"]) for f in saved] == [(TIME_NO, "2"), (LATE, "11"), (TIME_NO, "1")]
    assert "rows" not in db.add_job_log.call_args.args[-1]["slot_prepare_result"]


@pytest.mark.parametrize("group", [
    dict(time_no="25:00-26:00", field_ids=["11"]),
    dict(time_no=TIME_NO, field_ids=["11"]),
    dict(time_no=LATE, field_ids=["1"]),
    dict(time_no=LATE, field_ids=[]), None,
])
def test_bad_second_group_never_creates_a_partial_task(booking, group):
    post, db, manager, *_ = booking
    response = post(field_ids=["1", "11"], candidate_time_groups=[
        dict(time_no=TIME_NO, field_ids=["1"]), group])
    assert response.status_code == 400
    db.create_booking_job.assert_not_called()
    manager.schedule_booking_pair.assert_not_called()


def test_unavailable_or_wrong_venue_cannot_silently_drop_a_pick(booking):
    post, db, manager, rows, day = booking
    rows[1]["raw_json"]["stock"]["using_num"] = 1
    rows[2]["raw_json"]["stock"]["serviceid"] = 99
    for ids in (["1", "2"], ["1", "3"], ["1", "1"], ["1", "999"]):
        assert post(field_ids=ids).status_code == 400
    db.create_booking_job.assert_not_called()


def test_duplicate_json_and_daily_limit_release_lock(booking):
    post, db, *_ = booking
    db.find_active_duplicate_booking_job.return_value = dict(id=78)
    result = post()
    assert result.status_code == 409 and result.json["job_id"] == 78
    db.find_active_duplicate_booking_job.return_value = None
    db.list_active_booking_claims.return_value = [
        dict(job_id=i, user_key="demo", time_no=LATE) for i in (1, 2)]
    assert post().status_code == 409
    assert db.release_named_lock.call_count == 2
    db.create_booking_job.assert_not_called()


def test_summary_counts_beyond_preview_and_does_not_double_count_stock(booking):
    post, db, manager, rows, day = booking
    rows[1]["raw_json"]["stock"]["id"] = 1
    assert post(field_ids=[str(i) for i in range(1, 11)]).status_code == 200
    stats = db.add_job_log.call_args.args[-1]["candidate_summary"]
    assert len(stats["preview"]) == 8
    assert stats["available_count"] == stats["count"] == 10
    assert stats["total_remain"] == 9


def test_assistant_reuses_candidates_and_rejects_busy_time(booking):
    _, db, manager, _, day = booking
    ctx = AIRequestContext("test", "demo", False, db=db, job_manager=manager)
    args = dict(user_key="demo", venue_id=42, target_day=day, time_no=TIME_NO, field_id="1")
    assert _create_booking_job_for_user(ctx, **args)["ok"]
    db.list_field_rows_for_venue_day.assert_called_once()
    db.list_active_booking_claims.return_value = [dict(job_id=1, user_key="demo", time_no=TIME_NO)]
    with pytest.raises(AIToolError, match="已有"):
        _create_booking_job_for_user(ctx, **args)
    db.create_booking_job.assert_called_once()


def test_post_commit_failure_does_not_prompt_another_submission(booking):
    post, db, manager, *_ = booking
    db.add_job_log.side_effect = RuntimeError("log offline")
    manager.schedule_booking_pair.side_effect = RuntimeError("scheduler offline")
    response = post()
    assert response.status_code == 200 and response.json["job_id"] == 1
    manager.schedule_booking_pair.assert_called_once_with(1)
    assert len(db.conn.payloads) == 1


def test_can_schedule_five_days_ahead_when_venue_opens_three_days_ahead(booking):
    post, db, manager, rows, tomorrow = booking
    db.get_venue.return_value = dict(advanceday=3, advancenum=2)
    today = datetime.fromisoformat(tomorrow).date() - timedelta(days=1)
    target = today + timedelta(days=5)
    for row in rows:
        row["raw_json"]["stock"]["s_date"] = target.isoformat()
    response = post(target_day=target.isoformat())
    assert response.status_code == 200, response.get_json()
    created = db.create_booking_job.call_args.kwargs
    assert created["target_day"] == target.isoformat()
    assert created["open_day"] == (today + timedelta(days=2)).isoformat()
    assert created["booking_run_at"].startswith(created["open_day"])
    manager.schedule_booking_pair.assert_called_once_with(1)


def test_past_date_is_still_rejected(booking):
    post, db, manager, _, tomorrow = booking
    yesterday = datetime.fromisoformat(tomorrow).date() - timedelta(days=2)
    assert post(target_day=yesterday.isoformat()).status_code == 400
    db.create_booking_job.assert_not_called()
    manager.schedule_booking_pair.assert_not_called()
