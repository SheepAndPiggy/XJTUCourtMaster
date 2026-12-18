"""Booking clock semantics and request-session ownership.

Preparing or sending early never establishes that the upstream has opened.
Each submission lane owns a session, and therefore an independent connection
pool, for one authenticated generation of a booking task.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
import random
from typing import Callable, Optional

from app.service.crawler import UserSession


@dataclass(frozen=True)
class WindowPolicy:
    """Shared by scheduled bookings and the isolated race simulator. Units: ms."""
    lead_ms: int = 20
    connect_ms: int = 800
    read_ms: int = 6500
    retry_ms: int = 100
    window_ms: int = 10000

    def retry_delay(self, elapsed_ms, failures, uniform=random.uniform, *, last_dispatch_ms=None):
        # Only for explicit rejection or a known pre-send failure. Never replay a lost receipt.
        if elapsed_ms < 0:
            return -elapsed_ms
        base = min(1200, self.retry_ms * 2 ** min(max(failures - 1, 0), 4))
        spacing = uniform(base * .8, base * 1.2)
        # The previous request was already in flight for part of this interval.
        # With multiple lanes use the latest dispatch, after all replies are known.
        if last_dispatch_ms is not None:
            spacing -= max(0, elapsed_ms - last_dispatch_ms)
        return min(max(0, self.window_ms - elapsed_ms), max(0, spacing))

    def can_send(self, elapsed_ms):
        return -self.lead_ms <= elapsed_ms < self.window_ms


LIVE_POLICY = WindowPolicy()
# Only the first lane of a fixed-field multi-lane task may start one second early.
# Keep the nominal opening time and the post-opening deadline unchanged.
FIXED_FIELD_POLICY = WindowPolicy(lead_ms=1000)


def lane_offset_ms(lane, lead_ms):
    """First request just ahead of open, second at open, then one retry interval apart."""
    if lane == 1:
        return -lead_ms
    return (lane - 2) * FIXED_FIELD_POLICY.retry_ms



# Seconds since submission finished, not intervals between checks.
ORDER_CHECK_SECONDS = (3, 15, 60, 180, 600)


@dataclass(frozen=True)
class BookingTiming:
    nominal_open: datetime
    send_lead_seconds: float = 0.0

    @property
    def submit_at(self) -> datetime:
        return self.nominal_open - timedelta(seconds=max(0.0, self.send_lead_seconds))

    def retry_wait(self, now: datetime, *, uniform: Callable = random.uniform) -> float:
        remaining = (self.nominal_open - now).total_seconds()
        if remaining > 0:
            if remaining > 3.0:
                return uniform(0.60, 0.80)
            if remaining > 2.0:
                return uniform(0.35, 0.45)
            if remaining > 1.0:
                return uniform(0.20, 0.28)
            if remaining > 0.5:
                return uniform(0.10, 0.15)
            return uniform(0.05, 0.07)
        elapsed = -remaining
        if elapsed < 0.5:
            return uniform(0.10, 0.15)
        if elapsed < 2.0:
            return uniform(0.20, 0.30)
        if elapsed < 4.0:
            return uniform(0.40, 0.60)
        return uniform(0.90, 1.30)

    def pay_timeout(self, now: datetime):
        # An early send may already reach a busy upstream. Keep the existing
        # generous receipt window there, and through nominal open + 10 seconds.
        delta = (now - self.nominal_open).total_seconds()
        early_boundary = min(-3.0, -max(0.0, self.send_lead_seconds))
        if early_boundary <= delta <= 10.0:
            return (1.0, 2.0), "congestion_connect_1_0_read_2_0"
        return (1.0, 1.0), "tail_1_0"


class BookingLaneSessions:
    """Own stable sessions for sequential rounds of independently running lanes.

    Rebuild only between rounds, after all lane threads have joined. A failed
    build never falls back to sharing the manager's mutable HTTP adapter.
    """

    def __init__(self, lanes: int, *, factory: Optional[Callable] = None):
        self._lanes = max(1, int(lanes))
        self._factory = factory or UserSession.from_state
        self._sessions = {}

    def rebuild(self, base_session: UserSession) -> None:
        self.close()
        if base_session is None:
            raise RuntimeError("authenticated booking session is unavailable")
        state = base_session.export_state()
        try:
            for lane in range(1, self._lanes + 1):
                session = self._factory(state)
                if session is base_session or any(session is old for old in self._sessions.values()):
                    raise RuntimeError("booking lane sessions must be independent")
                self._sessions[lane] = session
        except Exception:
            self.close()
            raise

    def get(self, lane: int) -> UserSession:
        try:
            return self._sessions[lane]
        except KeyError:
            raise RuntimeError("booking lane session is not ready") from None

    def close(self) -> None:
        sessions, self._sessions = self._sessions, {}
        for session in sessions.values():
            try:
                session.close()
            except Exception:
                # Continue releasing other owned sessions even if one adapter
                # reports a cleanup error.
                pass
