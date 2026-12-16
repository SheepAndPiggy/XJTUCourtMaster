from unittest.mock import Mock, patch

import pytest

from test_recommendation_route import load_web_module


@pytest.fixture
def logged_in():
    web = load_web_module()
    web.app.config.update(TESTING=True, SECRET_KEY="fixture")
    db = Mock()
    db.list_pending_feedback_for_user.return_value = []
    db.list_active_admin_messages_for_user.return_value = []
    db.count_pending_mfa_logins.return_value = 0
    with patch.object(web, "Database", return_value=db), web.app.test_client() as client:
        with client.session_transaction() as session:
            session.update(user_key="demo", _csrf_token="demo-csrf")
        yield web, client, db


def test_proof_in_list_and_no_challenge(logged_in):
    web, client, db = logged_in
    db.list_user_order_sync_rows.return_value = [dict(sync_id=42, order_id="demo", detail_price=None, price=0)]
    result = client.get("/my-courts")
    assert result.status_code == 200
    html = result.get_data(as_text=True)
    for view in ("page", "qr"):
        assert f'/my-courts/42/screenshot?view={view}' in html
    assert 'href="/my-courts/42"' not in html
    assert 'id="orderProof"' in html
    assert not any('daily-challenge' in rule.rule for rule in web.app.url_map.iter_rules())
    db.get_question_set_by_date.assert_not_called()
    assert client.get('/daily-challenge').status_code == 404


def test_order_images_require_access_even_on_cache_hit(logged_in, tmp_path):
    web, client, db = logged_in
    web.BASE_DIR = tmp_path
    folder = tmp_path / "data/screenshots"
    folder.mkdir(parents=True)
    for view in ("page", "qr"):
        (folder / web._order_screenshot_name(42, view, dict(order_id="demo"))).write_bytes(view.encode())
        db.get_user_order_sync_row.return_value = None
        db.user_can_view_slot_credential.return_value = (False, None)
        url = f"/my-courts/42/screenshot?view={view}"
        assert client.get(url).status_code == 404
        db.get_user_order_sync_row.return_value = dict(order_id="demo")
        response = client.get(url)
        assert response.data == view.encode()
        assert response.mimetype == "image/png"
        assert response.cache_control.private and response.cache_control.no_store
        response.close()


def test_assets_health_and_simulation_do_not_open_database(logged_in):
    web, client, db = logged_in
    with patch.object(web, "Database", side_effect=AssertionError("unexpected connection")):
        assert client.get("/health").status_code == 200
        asset = client.get("/static/css/venue.css")
        assert asset.status_code == 200
        asset.close()
        assert client.post("/api/booking-lab/compare", json={"unknown": 1},
                           headers={"X-CSRF-Token":"demo-csrf"}).status_code == 400


def test_no_cancel_or_archive_during_submission_or_confirmation(logged_in):
    web, client, db = logged_in
    db.list_booking_jobs.return_value = [
        dict(id=i, status_raw=status, payload={}, time_no="08:00-09:00", venue_id=1)
        for i, status in enumerate(["BOOKING","AWAITING_ORDER","SUCCESS","PREPARED"], 1)]
    html = client.get('/tasks').get_data(as_text=True)
    for job_id in (1, 2):
        for action in ("cancel", "delete", "run-now"):
            assert f"/tasks/{job_id}/{action}" not in html
    assert "/tasks/4/cancel" in html and "/tasks/3/delete" in html
    db.get_booking_job.return_value = dict(user_key="demo", status_raw="PREPARED")
    db.delete_booking_job.return_value = False
    assert client.post("/tasks/4/delete", data={"_csrf_token":"demo-csrf"}).status_code == 302
    web.app.extensions["job_manager"].cancel_booking_pair.assert_not_called()


def test_invalid_date_and_failed_refresh_keep_calendar_usable(logged_in):
    web, client, db = logged_in
    db.get_venue.return_value = dict(venue_id=1, name="Demo", advanceday=2, advancenum=2)
    db.list_favorite_venue_ids.return_value = []
    db.list_days_for_venue.return_value = []
    db.list_active_booking_claims.return_value = []
    db.list_field_rows_for_venue_day.return_value = []
    with patch.object(web, "request_slots_for_day", side_effect=RuntimeError("offline")) as fetch, \
         patch.object(web, "get_venue_recommendations", return_value={}):
        assert client.get('/venues/1?day=2026-02-30&fetch=1').status_code == 302
        fetch.assert_not_called()
        response = client.get('/venues/1?day=2026-12-17&fetch=1')
        assert response.status_code == 200
        assert '实时获取失败' in response.get_data(as_text=True)
        db.list_field_rows_for_venue_day.assert_called_once()
        fetch.side_effect = None
        fetch.return_value = dict(ok=True, fetched=True, rows=[], message="ok")
        assert client.get('/venues/1?day=2026-12-17&fetch=1').status_code == 200
        db.list_field_rows_for_venue_day.assert_called_once()


def test_screenshot_cache_tracks_order_changes_not_poll_time(logged_in):
    web, _, _ = logged_in
    row = dict(order_id="demo", order_status=1, price=100, raw_detail_json='{"checkcode":"A"}')
    name = web._order_screenshot_name
    assert name(1, 'page', row) == name(1, 'page', dict(row, synced_at="today"))
    assert name(1, 'page', row) != name(1, 'page', dict(row, order_status=2))
    assert name(1, 'qr', row) != name(1, 'qr', dict(row, raw_detail_json='{"checkcode":"B"}'))
    assert web._row_payment_status(dict(order_status=0))[0] == "unknown"
