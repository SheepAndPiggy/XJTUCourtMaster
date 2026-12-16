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


def test_jitter_replays_identical_opening_and_keeps_baseline_independent():
    default = settings(dict(skew_range_ms=300, runs=20))
    earlier = dict(default, early_gap_ms=100, lead_ms=1000)
    a, b = compare(default), compare(earlier)
    assert a['live'] == b['live']
    assert a['example']['open_ms'] == b['example']['open_ms']
    assert a['trial']['first_valid_ms'] >= 0
    assert len({race(default, i)['open_ms'] for i in range(10)}) > 1


def test_early_retry_only_follows_explicit_refusal_and_reports_unreached():
    c = settings(dict(rivals=0, lead_ms=500, early_gap_ms=100, transit_ms=10, jitter_ms=0,
                      service_ms=30, slow_pct=0, connect_pct=0, loss_pct=0, max_rounds=2))
    result = race(c, 1)
    assert [r['at'] for r in result['trace'] if r['event'] == 'send'] == [-500, -350]
    assert result['first_valid_ms'] is None
    assert race(dict(c, loss_pct=100), 1)['attempts'] == 1


def test_shared_link_and_queue_distinguish_clock_from_gate():
    # School 100 ms ahead, release delayed 30 ms: local opening is -70 ms.
    c = settings(dict(clock_ms=100, skew_ms=30, access_ms=4, queue_ms=12))
    edge = Inventory(c)
    head = Inventory(dict(c, judge_after_queue=1))
    assert edge.open_ms == -70
    for server in (edge, head):
        assert server.accept(1, 0, -84) == ("early", 4)
    # Second arrival leaves the link at -76 but reaches the queue head at -68.
    assert edge.accept(2, 0, -84) == ("early", 16)
    assert head.accept(2, 0, -84) == ("won", 16)
    assert head.trace[-1]["access_ms"] == 8 and head.trace[-1]["queue_ms"] == 8


def test_other_venues_add_delay_without_booking_target_courts():
    c = settings(dict(background=5, burst_ms=100, access_ms=5, queue_ms=80))
    stock = Inventory(c, seed=1)
    outcome, wait = stock.accept(0, 1, 100)
    assert outcome == "won" and stock.owners == {1:0}
    assert wait >= 255
    assert stock.trace[0]["queue_ms"] > 0


def test_round_limit_only_optional_in_sandbox_and_score_is_win_rate():
    from app.service.booking_lab import summarize
    config = settings(dict(connect_pct=100, rivals=0))
    r = race(config, 8)
    assert r["attempts"] > 6
    assert all(t["at"] < config["window_ms"] for t in r["trace"] if t["event"]=="send")
    samples = [dict(won=i<3, status='confirmed' if i<3 else 'miss',
                    attempts=9,first_valid_ms=34) for i in range(10)]
    assert summarize(samples)["score"] == 30
