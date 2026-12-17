"""When a stuck CamillaDSP 4.x rate adjust earns a restart (core/equalizer/rate_adjust_watch.py).

The readings below are the ones measured on the server on 2026-12-17: 0.995
through nine hours of underruns, 0.9977 through the reproduction, and 1.00051
at the most a healthy boot reached in its first minute. If these fail, either a
stuck daemon is left in its underruns for as long as it runs (a speaker lagging
the others), or a healthy one is restarted for nothing (a second of silence).
The satellite's twin runs the same code (test_rate_adjust_watch_twins.py).
"""
from backend.core.equalizer.rate_adjust_watch import COOLDOWN_S, HOLD_S, StuckRateAdjust

STUCK_OVERNIGHT = 0.995
STUCK_REPRODUCED = 0.9977
HEALTHY_BOOT_PEAK = 1.00051
STEP_S = 5.0  # the probe's period


def feed(watch, reading, start, seconds, running=True):
    """Probe readings every STEP_S from `start` for `seconds`; the times it tripped."""
    trips = []
    t = start
    while t <= start + seconds:
        if watch.observe(reading, running, t):
            trips.append(t)
        t += STEP_S
    return trips


def test_a_rate_adjust_held_at_the_overnight_value_trips_once_the_hold_is_over():
    trips = feed(StuckRateAdjust(), STUCK_OVERNIGHT, 0.0, HOLD_S + 2 * STEP_S)
    assert trips == [HOLD_S]


def test_the_reproduced_lock_trips_too():
    assert feed(StuckRateAdjust(), STUCK_REPRODUCED, 0.0, HOLD_S) == [HOLD_S]


def test_a_healthy_boot_transient_never_trips():
    assert feed(StuckRateAdjust(), HEALTHY_BOOT_PEAK, 0.0, 10 * HOLD_S) == []


def test_one_reading_back_near_one_starts_the_hold_over():
    """A controller that comes back by itself, even for one period, is not stuck."""
    watch = StuckRateAdjust()
    assert feed(watch, STUCK_OVERNIGHT, 0.0, HOLD_S - STEP_S) == []
    assert watch.observe(1.0, True, HOLD_S) is False
    assert feed(watch, STUCK_OVERNIGHT, HOLD_S + STEP_S, HOLD_S - STEP_S) == []


def test_only_a_running_daemon_counts():
    """A stalled or paused daemon keeps its last rate adjust, which says nothing."""
    assert feed(StuckRateAdjust(), STUCK_OVERNIGHT, 0.0, 10 * HOLD_S, running=False) == []


def test_the_zero_a_daemon_reports_before_its_first_adjustment_is_not_a_reading():
    assert feed(StuckRateAdjust(), 0.0, 0.0, 10 * HOLD_S) == []


def test_a_restart_that_did_not_help_is_not_repeated_before_the_cooldown():
    """Without the cooldown, a lock the restart cannot clear would silence the
    speaker every three minutes."""
    trips = feed(StuckRateAdjust(), STUCK_OVERNIGHT, 0.0, COOLDOWN_S + HOLD_S)
    assert len(trips) == 2
    assert trips[1] - trips[0] >= COOLDOWN_S
