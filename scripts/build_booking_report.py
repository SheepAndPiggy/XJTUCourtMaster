"""Regenerate the public, synthetic figures with python -m scripts.build_booking_report."""
import json
import math
from pathlib import Path
from random import Random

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


def build():
    return dict(n=N, train=TRAIN, holdout=HOLDOUT, leads=LEADS, gaps=GAPS,
                check=check_single_shot(), cases={
                    key: sweep(settings(changes)) for key, changes in CASES.items()
                })


if __name__ == "__main__":
    target = Path(__file__).resolve().parents[1] / "static" / "booking-report.json"
    target.write_text(json.dumps(build(), separators=(",", ":")) + "\n", encoding="utf-8")
    print(target.name, target.stat().st_size, "bytes")
