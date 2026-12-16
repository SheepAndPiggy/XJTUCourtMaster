"""Regenerate the public, synthetic figures with python -m scripts.build_booking_report."""
import json
import math
from pathlib import Path
from random import Random
from statistics import median

from app.service.booking_lab import race, settings

LEADS = (0, 20, 40, 60, 80, 100, 150, 250, 500, 1000)
GAPS = (0, 50, 100, 200, 400)
CASES = {
    "steady": {},
    "variable": {"skew_range_ms": 300},
    "congested": {"skew_range_ms": 300, "transit_ms": 240, "jitter_ms": 180,
                  "slow_pct": 55, "loss_pct": 20, "visible_ms": 45000},
}
N = 1024
TRAIN = 20000
HOLDOUT = 50000


def sample(config, start, n):
    wins = []
    calls = unknown = 0
    for seed in range(start, start + n):
        result = race(config, seed)
        calls += result["attempts"]
        wins.append(result["won"])
        unknown += result["status"] == "uncertain"
    return wins, calls, unknown


def sweep(config, n=N):
    # The baseline shares every opening and rival seed with the trial policy.
    reference, _, _ = sample(dict(config, lead_ms=20, early_gap_ms=0), HOLDOUT, n)
    cells = []
    for gap in GAPS:
        for lead in LEADS:
            trial = dict(config, lead_ms=lead, early_gap_ms=gap)
            train, calls, _ = sample(trial, TRAIN, n)
            test, cost, unknown = sample(trial, HOLDOUT, n)
            cells.append(dict(lead=lead, gap=gap, wins=sum(train), calls=calls,
                              held=sum(test), cost=cost, uncertain=unknown,
                              gain=sum(a and not b for a, b in zip(test, reference)),
                              loss=sum(b and not a for a, b in zip(test, reference))))
    return cells


def check_single_shot():
    # Exact integral versus direct sampling of independent transit and rival clocks.
    rng = Random(840)
    n = 100000
    delays = [(rng.uniform(40, 180), rng.expovariate(1/100)) for _ in range(n)]
    checks = []
    for lead in (0, 20, 40, 80, 120, 180):
        a, b = max(0, 40 - lead), max(0, 180 - lead)
        exact = (math.exp(-a/100) - math.exp(-b/100)) * 100/140
        wins = sum(0 <= delay - lead < other for delay, other in delays)
        checks.append(dict(lead=lead, exact=exact, wins=wins))
    return dict(n=n, checks=checks)


def campus_experiment(clock, background, judge, n=N):
    """Paired comparison, with separate diagnostics for each leg of the first attempt."""
    config = settings(dict(clock_ms=clock, background=background, access_ms=4,
                           queue_ms=12, judge_after_queue=judge))
    previous = dict(config, read_ms=4500, confirm_ms=15000, max_rounds=6)
    stats = dict(clock=clock, background=background, judge=judge, wins=0, direct=0,
                 unknown=0, calls=0, previous_wins=0, previous_unknown=0, previous_calls=0)
    access, queue, valid = [], [], []
    for seed in range(100000, 100000 + n):
        before = race(previous, seed, wait_after_reply=True)
        after = race(config, seed)
        stats["previous_wins"] += before["won"]
        stats["previous_unknown"] += before["status"] == "uncertain"
        stats["previous_calls"] += before["attempts"]
        stats["wins"] += after["won"]
        stats["direct"] += after["status"] == "confirmed"
        stats["unknown"] += after["status"] == "uncertain"
        stats["calls"] += after["attempts"]
        if after["first_valid_ms"] is not None:
            valid.append(after["first_valid_ms"])
        first = next((event for event in after["trace"] if not event["actor"] and "queue_ms" in event), None)
        if first:
            access.append(first["access_ms"])
            queue.append(first["queue_ms"])
    stats.update(access=round(median(access), 1) if access else None,
                 queue=round(median(queue), 1) if queue else None, observed=len(queue),
                 valid=round(median(valid), 1) if valid else None, reached=len(valid))
    return stats


def build():
    campus = [campus_experiment(clock, background, judge)
              for judge in (0, 1) for clock in (-300, -150, 0, 150, 300)
              for background in (0, 100, 260, 450)]
    return dict(n=N, train=TRAIN, holdout=HOLDOUT, leads=LEADS, gaps=GAPS, campus=campus,
                check=check_single_shot(), cases={
                    key: sweep(settings(changes)) for key, changes in CASES.items()
                })


if __name__ == "__main__":
    target = Path(__file__).resolve().parents[1] / "static" / "booking-report.json"
    target.write_text(json.dumps(build(), separators=(",", ":")) + "\n", encoding="utf-8")
    print(target.name, target.stat().st_size, "bytes")
