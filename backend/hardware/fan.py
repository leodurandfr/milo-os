# backend/hardware/fan.py
"""
Runtime PWM fan controller for the Raspberry Pi cooling fan.

`dtparam=cooling_fan=on` makes the firmware instantiate a `pwm-fan` driver that
is normally steered by the kernel thermal governor using the trip points baked
into config.txt — those are compiled at boot and can't be retuned without a
reboot.

This controller takes the fan over at runtime instead: it disables the thermal
governor (`thermal_zone0/mode=disabled`), puts pwm-fan into manual mode, and
drives `pwm1` itself from a temperature setpoint (or a fixed duty) stored in
settings.json. Retuning needs no reboot. On graceful shutdown it hands the fan
back to the kernel governor (`mode=enabled`) so the config.txt curve stays the
fallback while the backend is down; a backend that was killed cannot, and its
unit's ExecStopPost= does it. A fan the user disables is NOT handed back while
the backend runs: the controller keeps the governor off and holds 0 %, so the
SoC's own hard throttle (85 °C) is then the only protection. The kernel's
critical trip (110 °C) is not one: a disabled zone is no longer watched.

Write access to the root-owned sysfs nodes is granted to the milo user by a
udev rule (rootfs/etc/udev/rules.d/99-milo-fan.rules). Off-Pi (no
/sys/devices/platform/cooling_fan) the controller is a no-op (fail-open).
"""
import asyncio
import contextlib
import glob
import logging
import os
from typing import Optional, Type

import aiofiles

from backend.core.models.ws_events import FanConfigChanged, FanStatusChanged, FanStatusEvent

logger = logging.getLogger(__name__)

# Platform device created by dtparam=cooling_fan=on. Stable across boots
# (unlike the dynamic hwmonN index), so the hwmon dir is resolved underneath it.
COOLING_FAN_DEVICE = "/sys/devices/platform/cooling_fan"
THERMAL_ZONE = "/sys/class/thermal/thermal_zone0"

PWM_MAX = 255  # pwm-fan duty-cycle range is 0..255

LOOP_INTERVAL = 3.0       # seconds between temperature samples
# Only rewrite PWM when the computed target moves by more than this (in % points)
# from what was last written, to avoid jitter writes around a stable temperature.
PWM_HYSTERESIS_PCT = 2

# The control loop acts on an EMA-smoothed temperature, not the raw sample, so
# the proportional duty doesn't jitter with sensor noise (~±0.5 °C). α=0.4 at a
# 3 s tick ≈ a 6 s time constant: quick enough to track a real excursion, slow
# enough to stay acoustically calm. Telemetry still reports the raw temperature.
TEMP_EMA_ALPHA = 0.4

VALID_MODES = ("target", "manual")

# Target mode: a proportional controller — the duty is a direct, stateless map of
# temperature onto a band centred on the setpoint. At target − TARGET_OFF_BELOW_C
# the fan is fully off; at target + TARGET_FULL_ABOVE_C it is at 100 %; linear
# between. Because every temperature maps to exactly one duty there is a stable
# operating point at each temperature (no integrator, hence no windup), the
# response is symmetric (the duty falls as readily as it rises), and a small
# overshoot yields a small speed instead of ramping to 100 %.
TARGET_TEMP_MIN_C = 55      # below ~55 °C the controller would chase idle temps
TARGET_TEMP_MAX_C = 76      # keeps most of the proportional band under the safety
                            # override; above the override the top of the band is
                            # simply clamped to 100 %
TARGET_TEMP_DEFAULT_C = 65
TARGET_OFF_BELOW_C = 3       # target − 3 °C → fully off (bottom of the band)
TARGET_FULL_ABOVE_C = 9      # target + 9 °C → 100 % (top of the band)
SAFETY_OVERRIDE_TEMP_C = 82.0  # immediate 100% — 3 °C before the SoC throttle


def _read_int(path: str) -> Optional[int]:
    try:
        with open(path) as f:
            return int(f.read().strip())
    except (OSError, ValueError) as e:
        logger.warning("Failed to read %s: %s", path, e)
        return None


def _clamp_pct(value) -> int:
    try:
        return max(0, min(100, int(value)))
    except (TypeError, ValueError):
        return 0


def clamp_target_temp(value) -> int:
    """Clamp a target-mode setpoint to its valid range. Shared with the
    settings validator so the persisted shape and the runtime shape agree."""
    try:
        return max(TARGET_TEMP_MIN_C, min(TARGET_TEMP_MAX_C, int(value)))
    except (TypeError, ValueError):
        return TARGET_TEMP_DEFAULT_C


class FanController:
    """Runtime PWM fan controller driven by a temperature setpoint."""

    def __init__(self, state_machine, settings_service):
        self.state_machine = state_machine
        self.settings_service = settings_service

        self.available: bool = False
        self._hwmon_dir: Optional[str] = None

        # Persisted config (loaded from settings on init, updated via reload_config)
        self.enabled: bool = True           # False = fan stopped (user-disabled)
        self.mode: str = "target"           # target | manual (applies when enabled)
        self.manual_percent: int = 50
        self.target_temp_c: int = TARGET_TEMP_DEFAULT_C

        # Live telemetry (refreshed by the monitor loop / read_status)
        self._temp_c: float = 0.0           # raw sample — what telemetry reports
        self._temp_ema: Optional[float] = None  # smoothed — what the control law reads
        self._rpm: int = 0
        self._pwm_percent: int = 0

        self._monitor_task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

    # ========================================================================
    # LIFECYCLE
    # ========================================================================

    async def initialize(self) -> bool:
        """Detect the fan, load config, take over if custom control is enabled.

        Always returns True — fan control is opt-in; a missing device (dev box)
        or an unreadable node must never crash the backend.
        """
        if not os.path.isdir(COOLING_FAN_DEVICE):
            logger.info("cooling_fan device absent — fan controller disabled (dev/non-Pi)")
            return True
        hwmons = glob.glob(f"{COOLING_FAN_DEVICE}/hwmon/hwmon*")
        if not hwmons:
            logger.warning("cooling_fan present but no hwmon node — fan controller disabled")
            return True

        self._hwmon_dir = hwmons[0]
        # The sysfs nodes are root-owned; the udev rule (99-milo-fan.rules) grants
        # the milo user write access. We need BOTH the PWM duty AND the governor
        # toggle: without the latter the kernel governor keeps fighting our writes.
        # If either isn't writable, stay available=False so the UI hides the page,
        # the kernel governor stays in charge, and we never spam permission errors.
        if not os.access(self._pwm_path, os.W_OK) or not os.access(f"{THERMAL_ZONE}/mode", os.W_OK):
            logger.warning(
                "cooling_fan present but sysfs not writable — fan control disabled "
                "(is 99-milo-fan.rules installed?)",
            )
            return True

        self.available = True

        await self._load_config_from_settings()
        await self._apply_mode()
        if self.enabled:
            self._start_monitor()

        logger.info(
            "Fan controller ready (hwmon=%s, enabled=%s, mode=%s)",
            self._hwmon_dir, self.enabled, self.mode,
        )
        return True

    async def cleanup(self) -> None:
        """Hand the fan back to the kernel governor and stop background work."""
        await self._stop_monitor()
        if self.available:
            await self._release_to_governor()
        logger.info("Fan controller cleaned up (governor restored)")

    # ========================================================================
    # CONFIGURATION
    # ========================================================================

    async def _load_config_from_settings(self) -> None:
        """Adopt the persisted config. A pure projection, on purpose.

        Every key is guaranteed present and already coerced by
        ``SettingsService._validate_and_merge`` (a section ``defaults``
        declares is emitted unconditionally, with its bounds applied). Doing
        the clamping again here would be a second declaration of the same
        bounds, free to disagree with the first — which is exactly what the
        settings pass removed from ``GET /api/settings/bulk``.
        """
        cfg = await self.settings_service.get_setting("fan")
        self.enabled = cfg["enabled"]
        self.mode = cfg["mode"]
        self.manual_percent = cfg["manual_percent"]
        self.target_temp_c = cfg["target_temp_c"]

    async def reload_config(self, cfg: dict) -> None:
        """Apply a validated config (called by the PUT route after persisting).

        The monitor loop is stopped *first*, before any field is touched. The
        tick does not take ``self._lock`` — it is taken here and in
        ``_load_config_from_settings`` and nowhere else — so holding it
        serialises nothing against the loop: a tick already past its own await
        would re-assert the mode's duty over the 0 % ``_apply_mode`` had
        just written, leaving the fan spinning while the config says disabled.
        Stopping first is what makes that unreachable; the lock is irrelevant
        to it. ``_apply_mode`` is idempotent and ``_start_monitor`` is a no-op
        on a live task, so a reload that keeps the fan enabled pays only one
        loop interval of restart.
        """
        async with self._lock:
            await self._stop_monitor()

            self.enabled = bool(cfg.get("enabled", self.enabled))
            mode = cfg.get("mode", self.mode)
            self.mode = mode if mode in VALID_MODES else "target"
            self.manual_percent = _clamp_pct(cfg.get("manual_percent", self.manual_percent))
            self.target_temp_c = clamp_target_temp(cfg.get("target_temp_c", self.target_temp_c))

            await self._apply_mode()
            if self.enabled:
                self._start_monitor()
        await self._broadcast_status(FanConfigChanged)

    async def test_speed(self, percent: int) -> None:
        """Drive the fan to a given speed momentarily (manual preview / test).

        Does not change mode or persist. The monitor loop re-asserts the mode's
        target (setpoint or manual duty) on its next tick (~LOOP_INTERVAL). No-op
        when the fan is user-disabled — otherwise a test would spin a "stopped"
        fan with no loop running to bring it back to 0.
        """
        if not self.available or not self.enabled:
            return
        await self._take_control()
        await self._set_pwm_percent(percent)
        await self._broadcast_status(FanStatusChanged)

    def get_status(self) -> dict:
        """Return the last-known config + telemetry (no I/O — cached values)."""
        return {
            "source": "settings",
            "available": self.available,
            "enabled": self.enabled,
            "mode": self.mode,
            "manual_percent": self.manual_percent,
            "target_temp_c": self.target_temp_c,
            "temp_c": self._temp_c,
            "rpm": self._rpm,
            "pwm_percent": self._pwm_percent,
        }

    async def read_status(self) -> dict:
        """Read the sensors once, then return the fresh status (for GET /status).

        Raw telemetry only: the control law's smoothed temperature belongs to
        the monitor loop, so a page polling this route leaves its time
        constant alone.
        """
        if self.available:
            await self._read_sensors()
        return self.get_status()

    async def _broadcast_status(self, event_cls: Type[FanStatusEvent]) -> None:
        await self.state_machine.broadcast(event_cls(**self.get_status()))

    # ========================================================================
    # HARDWARE CONTROL
    # ========================================================================

    @property
    def _pwm_path(self) -> str:
        return f"{self._hwmon_dir}/pwm1"

    @property
    def _pwm_enable_path(self) -> str:
        return f"{self._hwmon_dir}/pwm1_enable"

    @property
    def _rpm_path(self) -> str:
        return f"{self._hwmon_dir}/fan1_input"

    async def _apply_mode(self) -> None:
        """Reconcile hardware ownership with the current enabled/mode state."""
        if not self.available:
            return
        if not self.enabled:
            # Disabled = fan stopped (explicit user choice). Keep the governor
            # off and hold 0%; the SoC hard-throttle (85 °C) is the safety net.
            await self._take_control()
            await self._set_pwm_percent(0)
            logger.warning("Fan disabled (0%) — relying on SoC thermal throttle")
            return

        await self._take_control()
        if self.mode == "manual":
            await self._set_pwm_percent(self.manual_percent)
        # Both modes are then re-asserted continuously by the monitor loop;
        # target mode needs a temperature sample first, so nothing to apply here.

    async def _take_control(self) -> None:
        """Stop the kernel governor and switch pwm-fan to manual so our writes stick.

        Both writes are the precondition for everything after them: with the
        governor still driving pwm1, every duty cycle we write is overwritten and
        the configured mode silently does not apply. _write_sysfs only warns, so
        the failure that makes the whole controller decorative was the quietest
        thing in the file.
        """
        if not await self._write_sysfs(f"{THERMAL_ZONE}/mode", "disabled"):
            logger.error("Kernel thermal governor still active — the fan mode will not apply")
        if not await self._write_sysfs(self._pwm_enable_path, "1"):
            logger.error("pwm-fan not switched to manual — the fan mode will not apply")
        # The governor is off, so pwm1 now holds the duty it last set (or ours,
        # after a backend that died without its teardown): adopt it as the
        # loop's anchor, or a 0 % target would look already applied.
        pwm = await asyncio.to_thread(_read_int, self._pwm_path)
        if pwm is not None:
            self._pwm_percent = round(pwm * 100 / PWM_MAX)

    async def _release_to_governor(self) -> None:
        """Re-enable the kernel governor so the config.txt curve resumes.

        Re-enabling `thermal_zone0/mode` is the decisive action — the governor
        then drives pwm1 via the cooling device's cur_state (the observed boot
        state had pwm1_enable=1 with the governor active), so we leave
        pwm1_enable untouched rather than guess a driver-specific 'auto' value.
        """
        if not await self._write_sysfs(f"{THERMAL_ZONE}/mode", "enabled"):
            logger.error("Kernel thermal governor not restored — the fan is left on our last duty")

    async def _set_pwm_percent(self, percent: int) -> None:
        percent = _clamp_pct(percent)
        pwm = round(percent / 100 * PWM_MAX)
        if await self._write_sysfs(self._pwm_path, pwm):
            self._pwm_percent = percent

    def _target_mode_percent(self, temp_c: float) -> int:
        """Proportional map of temperature onto a band centred on the setpoint.

        0 % at target − TARGET_OFF_BELOW_C, 100 % at target + TARGET_FULL_ABOVE_C,
        linear between. Stateless: every temperature maps to exactly one duty, so
        there is a stable operating point at each temperature and no integrator to
        wind up. A small overshoot yields a small speed, and the duty falls as
        readily as it rises — below the band the fan is off, not coasting down.
        The safety override forces 100 % before the SoC throttle.
        """
        if temp_c >= SAFETY_OVERRIDE_TEMP_C:
            return 100
        off_below = self.target_temp_c - TARGET_OFF_BELOW_C
        full_above = self.target_temp_c + TARGET_FULL_ABOVE_C
        if temp_c <= off_below:
            return 0
        if temp_c >= full_above:
            return 100
        return round((temp_c - off_below) / (full_above - off_below) * 100)

    async def _read_sensors(self) -> Optional[float]:
        """Refresh the raw temperature and RPM; return the temperature just
        read, or None when the sensor did not answer (the last one stands)."""
        # Both sysfs reads in a single executor hop.
        raw_temp, rpm = await asyncio.to_thread(
            lambda: (_read_int(f"{THERMAL_ZONE}/temp"), _read_int(self._rpm_path))
        )
        if rpm is not None:
            self._rpm = rpm
        if raw_temp is None:
            return None
        self._temp_c = round(raw_temp / 1000.0, 1)
        return self._temp_c

    async def _sample(self) -> None:
        """One control-loop sample: the sensors, then the EMA. Only the monitor
        loop calls it, so the EMA advances once per tick."""
        temp_c = await self._read_sensors()
        if temp_c is None:
            return
        if self._temp_ema is None:
            self._temp_ema = temp_c
        else:
            self._temp_ema = round(
                TEMP_EMA_ALPHA * temp_c + (1 - TEMP_EMA_ALPHA) * self._temp_ema, 2
            )

    async def _write_sysfs(self, path: str, value) -> bool:
        try:
            async with aiofiles.open(path, "w") as f:
                await f.write(str(value))
            return True
        except OSError as e:
            logger.warning("Failed to write %s to %s: %s", value, path, e)
            return False

    # ========================================================================
    # MONITOR LOOP
    # ========================================================================

    def _start_monitor(self) -> None:
        if self._monitor_task and not self._monitor_task.done():
            return
        self._monitor_task = asyncio.create_task(self._monitor_loop())
        logger.info("Fan monitor loop started")

    async def _stop_monitor(self) -> None:
        task = self._monitor_task
        self._monitor_task = None
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _monitor_loop(self) -> None:
        """Sample temperature/RPM, re-assert the target PWM, broadcast on duty change.

        No periodic heartbeat: the fan settings page resyncs over HTTP when it
        opens (and polls telemetry while open), so an unchanged duty needs no WS
        traffic (and lets the kiosk renderer sleep).
        """
        last_pwm = None
        while True:
            try:
                await self._sample()

                # Re-assert the mode's target every tick (the setpoint's band in
                # target, fixed duty in manual) so a transient excursion — a test preview
                # whose follow-up PUT never landed, a mode-flip race — self-heals
                # within LOOP_INTERVAL instead of persisting until restart.
                # Both modes yield an absolute target duty, so they share one
                # write path. Target reads the EMA-smoothed temperature
                # (a stable proportional map that would otherwise chase jitter);
                # manual ignores temperature entirely.
                # A disabled fan is held at 0 % by _apply_mode and has no target
                # to re-assert. reload_config stops this loop before it disables
                # anything, so reaching here disabled means a tick that was
                # already awaiting when it did — which must not write a duty
                # over that 0 %.
                if self.enabled:
                    control_temp = self._temp_ema if self._temp_ema is not None else self._temp_c
                    if self.mode == "target":
                        target = self._target_mode_percent(control_temp)
                    else:
                        target = self.manual_percent
                    # Compare against the ACTUAL duty (self._pwm_percent, read back at
                    # takeover, then the last one written),
                    # not a loop-local var — otherwise a manual/disabled excursion
                    # leaves the loop's memory stale and hysteresis suppresses the
                    # corrective write when switching back to target. Hysteresis absorbs
                    # sub-2 % jitter around a stable target; the rails (0 % / 100 %)
                    # are always written so a clean stop and the safety-override 100 %
                    # are never swallowed.
                    crossed_rail = target in (0, 100) and target != self._pwm_percent
                    if abs(target - self._pwm_percent) >= PWM_HYSTERESIS_PCT or crossed_rail:
                        await self._set_pwm_percent(target)

                # Gate the broadcast on the actuator duty ALONE, not raw
                # temp/rpm: those jitter every tick and would defeat the gate,
                # turning this into a 3 s WS firehose to every client. Live
                # temp/rpm is served to the (rarely-open) fan settings page by
                # its own HTTP poll; no client renders telemetry off this event.
                if self._pwm_percent != last_pwm:
                    await self._broadcast_status(FanStatusChanged)
                    last_pwm = self._pwm_percent
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("Fan monitor loop error: %s", e)
            await asyncio.sleep(LOOP_INTERVAL)
