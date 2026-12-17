# backend/core/equalizer/rate_adjust_watch.py
"""Tell when CamillaDSP 4.x's rate adjust has locked itself into underruns.

**Temporary: delete this module, its satellite twin
(milo-client/app/services/rate_adjust_watch.py) and their two call sites in the
commit that moves `CAMILLADSP_VERSION` to 5.0.** CamillaDSP 5.0 fixes the
defect at its source.

The defect, in 4.1.3's `src/utils/rate_controller.rs`: the PI controller that
steers the Loopback's rate integrates its error even while its output is held
at the ±0.5 % clamp. Nothing resets that integral, not even an underrun. And
after each underrun the ALSA backend restarts playback above `target_level`.
Once a long enough over-full spell has wound the integral up, each refill reads
as "too full" again, so the controller keeps draining the buffer into the next
underrun for as long as the process runs. On the server, measured 2026-12-17:
nine hours of an underrun every ~18.5 s, with `GetRateAdjust` at 0.995. The
DAC's own clock was at 48000.0 Hz throughout, so this was no real drift. The
speaker lagged the satellites audibly. A `Reload` does not clear it; only a
restart of the daemon does.

Reproduced on demand that day: forcing the Loopback's `PCM Rate Shift` to
99000 for 60 s and releasing it left the controller between 0.995 and 0.998,
with 8 underruns in the next 4 minutes and no return. 5.0.0-beta.3, run the
same way, came back to the target with no underrun.

So a controller held more than `DEVIATION_LIMIT` from 1.0 for `HOLD_S` is
stuck, and a restart is the fix. The limit is 1000 ppm. A crystal is off by
tens of ppm (the HiFiBerry measured -0.6 ppm against NTP time). The largest
healthy reading measured was 510 ppm, during the first minute after a boot.
Every stuck reading measured was 2300 ppm or more.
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
