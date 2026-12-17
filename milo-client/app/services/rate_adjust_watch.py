# milo-client/app/services/rate_adjust_watch.py
"""Tell when CamillaDSP 4.x's rate adjust has locked itself into underruns.

The satellite's twin of backend/core/equalizer/rate_adjust_watch.py, which
explains the defect, the measurements and the limits. Everything below this
docstring is held equal to it by
backend/tests/architecture/test_rate_adjust_watch_twins.py. A satellite runs the
same CamillaDSP build and the same rate adjust settings
(milo-client/configs/camilladsp/config.yml), so it can lock the same way.

**Temporary: delete both files and their call sites in the commit that moves
`CAMILLADSP_VERSION` to 5.0.**
"""
from typing import Optional

# How far from 1.0 the rate adjust may sit before it counts as stuck: 1000 ppm.
DEVIATION_LIMIT = 0.001
# How long it must stay there. Healthy transients settle within a minute.
HOLD_S = 180.0
# The least time between two restarts. A restart that did not help is not
# repeated every three minutes.
COOLDOWN_S = 1800.0


class StuckRateAdjust:
    """Say when CamillaDSP's rate adjust has been stuck long enough to restart it.

    Pure: the caller hands in each reading with its own clock, so a test drives
    it without waiting.
    """

    def __init__(self) -> None:
        self._stuck_since: Optional[float] = None
        self._last_restart: Optional[float] = None

    def reset(self) -> None:
        """Forget the hold: the daemon went away, so the next reading starts a new one."""
        self._stuck_since = None

    def forget_restart(self) -> None:
        """Lift the cooldown: the restart did not complete, so the next one may run."""
        self._last_restart = None

    def observe(self, rate_adjust: float, running: bool, now: float) -> bool:
        """Take one reading. True means: restart the daemon now.

        Only a `Running` daemon counts. A daemon that has not adjusted yet reports
        0.0, which is not a reading either.
        """
        if not running or rate_adjust <= 0 or abs(rate_adjust - 1.0) <= DEVIATION_LIMIT:
            self._stuck_since = None
            return False
        if self._stuck_since is None:
            self._stuck_since = now
        if now - self._stuck_since < HOLD_S:
            return False
        if self._last_restart is not None and now - self._last_restart < COOLDOWN_S:
            return False
        self._last_restart = now
        self._stuck_since = None
        return True
