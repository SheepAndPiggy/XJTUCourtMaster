"""The real venue route attaches aggregate advice without blocking booking UI."""
import importlib.util
from pathlib import Path
from unittest.mock import Mock, patch

import pytest


def load_web_module():
    spec = importlib.util.spec_from_file_location(
        'recommendation_route_web', Path(__file__).resolve().parents[1] / 'main.py'
    )
    module = importlib.util.module_from_spec(spec)
    with patch('services.ensure_app_tables'), patch('services.BackgroundJobManager') as jobs:
        jobs.return_value.scheduler_enabled = False
        jobs.return_value.scheduler = None
        spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(("raw_time", "canonical_time"), [
    ("18:01-19:00", "18:01-19:00"),
    ("9:00 — 10:00", "09:00-10:00"),
    ("18：01至19：00", "18:01-19:00"),
])
def test_venue_route_attaches_global_stats_without_modifying_selection(raw_time, canonical_time):
    web = load_web_module()
    app = web.app
    app.config.update(TESTING=True, SECRET_KEY='route-test-only')
    db = Mock()
    db.get_venue.return_value = {'venue_id': 104, 'name': 'Test venue', 'advanceday': 2}
    db.list_favorite_venue_ids.return_value = []
    matrix = {'has_data': True, 'cell_map': {}, 'time_labels': [raw_time], 'field_labels': [], 'rows': []}
    stats = {'available': True, 'lookback_days': 90, 'slots': {canonical_time: {
        'success_count': 18, 'sample_count': 20, 'order_count': 18,
        'success_rate': .9, 'recommended': True, 'label': '历史表现较好'}}}
    with patch.object(web, 'Database', return_value=db), \
         patch.object(web, 'get_slot_matrix', return_value=matrix), \
         patch.object(web, 'get_distinct_days_for_venue', return_value=['2026-12-11']), \
         patch.object(web, 'get_venue_recommendations', create=True, return_value=stats) as get_stats, \
         patch.object(web, 'render_template', side_effect=lambda template, **ctx: ctx['matrix']):
        with app.test_client() as client:
            with client.session_transaction() as session:
                session['user_key'] = 'demo_admin'
                session['is_admin'] = True
            response = client.get('/venues/104?day=2026-12-11')
    assert response.status_code == 200
    assert response.json['recommendations']['slots'][raw_time] == stats['slots'][canonical_time]
    assert set(stats['slots']) == {canonical_time}  # Cached canonical aggregates stay unchanged.
    assert response.json['time_labels'] == [raw_time]
    get_stats.assert_called_once_with(db, 104)
    assert response.json['cell_map'] == {}
