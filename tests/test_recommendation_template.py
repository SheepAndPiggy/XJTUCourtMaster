"""Regression tests for the public, aggregate-only recommendation surface."""
from html.parser import HTMLParser
from pathlib import Path

from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader


class Elements(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.nodes = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.nodes.append((tag, dict(attrs)))


def render(recommendations=None):
    environment = Environment(loader=ChoiceLoader([
        DictLoader({"layout.html": "{% block content %}{% endblock %}"}),
        FileSystemLoader(str(Path(__file__).resolve().parents[1] / "templates")),
    ]), autoescape=True)
    environment.globals["url_for"] = lambda endpoint, **kwargs: "/" + endpoint
    times = ["18:01-19:00", "19:01-20:00"]
    matrix = {
        "has_data": True, "time_labels": times, "field_labels": ["1号场", "2号场"],
        "candidate_claimers_by_time": {}, "active_task_cells": [],
        "cell_map": {(time, field): dict(state="green" if field == "1号场" else "yellow",
            field_id=f"{i}{j}", display_name=field, num=j, remain=1, state_label="已被预定")
            for i, time in enumerate(times) for j, field in enumerate(["1号场", "2号场"])},
    }
    if recommendations is not None:
        matrix["recommendations"] = recommendations
    return environment.get_template("venue_detail.html").render(
        matrix=matrix, venue={"name": "演示场馆", "venue_id": 1, "advanceday": 2, "advancenum": 2},
        selected_day="2026-12-11", available_days=[], state_legend=[], session={})


def test_only_available_cells_in_recommended_time_are_highlighted():
    html = render({"available": True, "lookback_days": 90, "slots": {
        "18:01-19:00": {"sample_count": 20, "success_count": 16, "order_count": 16,
                          "success_rate": .8, "recommended": True, "label": "历史表现较好"},
        "19:01-20:00": {"sample_count": 1, "success_count": 1, "order_count": 1,
                          "success_rate": 1., "recommended": False, "label": "样本较少"},
    }})
    nodes = Elements(html).nodes
    picks = [attrs for tag, attrs in nodes if tag == "button" and "slot-pick" in attrs.get("class", "").split()]
    assert len(picks) == 2
    assert "is-recommended" in picks[0]["class"].split()
    assert "is-recommended" not in picks[1]["class"].split()
    assert picks[0]["data-field-id"] == "00"
    assert picks[0]["data-time"] == "18:01-19:00"
    assert picks[0]["aria-describedby"]
    assert 'id="slotRecommendationInsight"' in html
    assert "16 / 20" in html
    assert "确认订单 16" in html


def test_missing_statistics_preserves_selectable_cells_without_recommendation():
    html = render()
    picks = [attrs for tag, attrs in Elements(html).nodes
             if tag == "button" and "slot-pick" in attrs.get("class", "").split()]
    assert len(picks) == 2
    assert all("is-recommended" not in attrs["class"].split() for attrs in picks)
    assert all(attrs["data-state"] == "none" for attrs in picks)


def test_recommendation_data_cannot_break_out_of_embedded_json():
    html = render({"available": True, "lookback_days": 90, "slots": {
        "18:01-19:00": {"sample_count": 20, "success_count": 16, "order_count": 16,
                          "success_rate": .8, "recommended": True, "label": "</script><script>bad()</script>"},
    }})
    assert "<script>bad()</script>" not in html
    assert "\\u003c/script\\u003e" in html
