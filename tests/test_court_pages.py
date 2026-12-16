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
        (folder / f"42_{view}.png").write_bytes(view.encode())
        db.get_user_order_sync_row.return_value = None
        db.user_can_view_slot_credential.return_value = (False, None)
        url = f"/my-courts/42/screenshot?view={view}"
        assert client.get(url).status_code == 404
        db.get_user_order_sync_row.return_value = dict(order_id="demo")
        response = client.get(url)
        assert response.data == view.encode()
        assert response.mimetype == "image/png"
        response.close()
