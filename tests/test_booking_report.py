"""Report content, numerical checks, and provenance. No access to school services."""
import json
import math
from pathlib import Path

from app.service.booking_lab import settings
from scripts.build_booking_report import CASES, GAPS, LEADS, HOLDOUT, N, TRAIN, check_single_shot, sample
from test_court_pages import logged_in


DATA = json.loads((Path(__file__).resolve().parents[1] / "static/booking-report.json").read_text())


def test_report_links_and_read_only_content(logged_in):
    web, client, db = logged_in
    for admin in (True, False):
        with client.session_transaction() as session:
            session["is_admin"] = admin
        response = client.get("/booking-lab")
        assert response.status_code == 200
        html = response.get_data(as_text=True)
        assert html.count('href="/booking-lab"') == 1
        assert html.index('class="user-pill"') < html.index('href="/booking-lab"') < html.index('href="/guide"')
        assert 'id="labForm"' not in html and '/api/booking-lab/' not in html
        assert 'id="arrivalPlot"' in html and 'id="analyticPlot"' in html
        assert 'id="mapCells"' in html and 'id="timeout"' in html
        assert 'data-source="/static/booking-report.json"' in html
    db.create_booking_job.assert_not_called()
    web.app.extensions["job_manager"].schedule_booking_pair.assert_not_called()


def test_single_shot_integral_and_monte_carlo():
    assert DATA["check"] == check_single_shot()
    rows = DATA["check"]["checks"]
    assert max(rows, key=lambda row: row["exact"])["lead"] == 40
    assert rows[-1]["exact"] == rows[-1]["wins"] == 0
    for row in rows:
        # Midpoint quadrature on the full transit domain, independent of the closed form.
        lead = row["lead"]
        integrand = [math.exp(-(u + .5 - lead)/100) if u + .5 >= lead else 0
                     for u in range(40, 180)]
        assert abs(sum(integrand)/140 - row["exact"]) < 3e-6
        assert abs(row["exact"] - row["wins"]/DATA["check"]["n"]) <= .005


def test_strategy_grid_and_disjoint_validation():
    assert DATA["n"] == N and DATA["train"] == TRAIN and DATA["holdout"] == HOLDOUT
    assert TRAIN + N <= HOLDOUT
    assert set(DATA["cases"]) == set(CASES)
    for name, cells in DATA["cases"].items():
        assert [(c["lead"], c["gap"]) for c in cells] == [(d, g) for g in GAPS for d in LEADS]
        base = next(c for c in cells if c["lead"] == 20 and c["gap"] == 0)
        for c in cells:
            assert 0 <= c["wins"] <= N and 0 <= c["held"] <= N
            assert c["held"] - base["held"] == c["gain"] - c["loss"]
            assert 0 <= c["gain"] + c["loss"] <= N
        winner = max(cells, key=lambda c: (c["wins"], -c["calls"]))
        for c in (base, winner):
            config = settings({**CASES[name], "lead_ms":c["lead"], "early_gap_ms":c["gap"]})
            wins, calls, _ = sample(config, TRAIN, N)
            assert (sum(wins), calls) == (c["wins"], c["calls"])
            wins, calls, unknown = sample(config, HOLDOUT, N)
            assert (sum(wins), calls, unknown) == (c["held"], c["cost"], c["uncertain"])


def test_campus_profiles_share_valid_data_with_the_report():
    from scripts.build_booking_report import campus_experiment
    cases = DATA["campus"]
    assert len(cases) == 40
    assert {(c['clock'], c['background'], c['judge']) for c in cases} == {
        (clock, load, rule) for clock in (-300,-150,0,150,300)
        for load in (0,100,260,450) for rule in (0,1)}
    for c in cases:
        assert c["direct"] <= c["wins"] <= c["reached"] <= N
        assert c["access"] >= 4 and c["queue"] >= 0
        assert c["calls"] >= N
    assert campus_experiment(-300, 260, 0) in cases
