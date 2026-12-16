from datetime import datetime
from unittest.mock import patch

import pytest

from app.service.booking_lab import Inventory, compare, race, settings
from test_court_pages import logged_in


def test_reproduction_and_isolated_baseline():
    a = compare(settings({"runs": 20}))
    assert a == compare(settings({"runs": 20}))
    assert a["trial"] == a["live"]
    b = compare(settings({"runs": 20, "lead_ms": 3000, "retry_ms": 320}))
    assert b["trial"] != a["trial"]
    assert b["live"] == a["live"] and b["legacy"] == a["legacy"]


def test_no_double_allocation_and_no_replay_after_lost_receipt():
    server = Inventory(settings({}))
    assert server.accept(1, 0, -1)[0] == "early"
    assert server.accept(1, 0, 1)[0] == "won"
    assert server.accept(1, 1, 2)[0] == "duplicate"
    assert server.accept(2, 0, 3)[0] == "occupied"
    assert server.owners == {0: 1}
    result = race(settings(dict(rivals=0, lead_ms=0, loss_pct=100, connect_pct=0)), 7)
    assert result["status"] == "reconciled" and result["attempts"] == 1


def test_preparation_and_retry_bounds():
    assert race(settings({"warm_ms": 0, "prepare_ms": 25000}), 4)["attempts"] == 0
    r = race(settings(dict(rivals=0, max_rounds=2, connect_pct=100)), 2)
    assert not r["won"] and r["attempts"] == 2


@pytest.mark.parametrize("bad", [None, [], {"url": "https://example.invalid"}, {"runs": 301},
                                 {"max_rounds": True}, {"lead_ms": -1}, {"rivals": 2.5}])
def test_reject_invalid_controls(bad):
    with pytest.raises(ValueError):
        settings(bad)


def test_loopback_race():
    config = settings(dict(rivals=4, courts=1, lead_ms=0, connect_pct=0, loss_pct=0,
                           slow_pct=0, skew_ms=-200, transit_ms=20, jitter_ms=0))
    result = race(config, 2, http=True)
    assert sum(row["event"] == "won" for row in result["trace"]) == 1
    assert any(row["actor"] > 0 for row in result["trace"])


def test_lab_login_csrf_and_opening_pause(logged_in):
    web, client, db = logged_in
    url = "/api/booking-lab/compare"
    assert client.get("/booking-lab").status_code == 200
    assert client.post(url, json={}).status_code == 403
    headers = {"X-CSRF-Token": "demo-csrf"}
    with patch.object(web, "datetime") as clock:
        clock.now.return_value = datetime(2026, 12, 16, 8, 39)
        assert client.post(url, headers=headers, json={}).status_code == 503
        clock.now.return_value = datetime(2026, 12, 16, 9)
        assert client.post(url, headers=headers, json={"user_key":"other"}).status_code == 400
        assert client.post(url, headers=headers, json={"runs":10}).json["ok"]
    db.create_booking_job.assert_not_called()
    db.load_user_cred.assert_not_called()
    with client.session_transaction() as session:
        session.clear()
    assert client.get("/booking-lab").status_code == 302
