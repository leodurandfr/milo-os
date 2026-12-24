# backend/hardware/screen.py
"""
Screen Controller - OPTIM Version with timeout_seconds = 0 for never
Multi-screen support: Waveshare 7" USB and Waveshare 8" DSI
"""
import asyncio
import logging
from pathlib import Path
from time import monotonic
from typing import Optional

from backend.core.models.ws_events import ScreenSleepChanged
from backend.shared.background import BackgroundTaskSet
from backend.shared.decorators import handle_errors
from backend.shared.persistence import write_bytes_atomically

KIOSK_UNIT = "milo-kiosk.service"
# How long a scale change waits for the next one before restarting the kiosk.
# Each click used to restart it on its own: the restarts queued behind one
# another past CONTROL_TIMEOUT, and a cage stopped 0.2 s after its start
# ignored SIGTERM until systemd's stop timeout (measured 2026-10-07).
KIOSK_RESTART_SETTLE_S = 1.0

# How long the panel takes to go dark: after the inactivity timeout, and after
# the IR remote's MENU long-press, which asked for it and is answered sooner —
# and how long it takes to light up again, which must feel immediate. The kiosk
# fades its black veil over the same time (`fade_ms` on the event).
SLEEP_FADE_S = 1.4
FORCE_SLEEP_FADE_S = 0.8
WAKE_FADE_S = 0.15
# One backlight write per step at most: a shell (plus milo-brightness-7 on the
# 7" panel, whose 11 levels give it fewer steps than this anyway).
FADE_STEP_S = 0.05
# How often a physical control retries a panel that refused its last write:
# each try is a shell, and a turn of the knob asks every millisecond. The kiosk
# pings on a touch at the same pace at most.
CONTROL_RETRY_S = 2.0
# The eye reads luminance roughly as its 1/2.2 power, so the duty cycle is the
# perceived brightness raised to 2.2 — without it a linear duty-cycle ramp
# looks like a slow dim that drops out at the end.
FADE_GAMMA = 2.2


def ease_in_cubic(t: float) -> float:
    """Holds, then accelerates: how the light leaves. A perceived-linear fade
    read as slow (owner, 2026-11-30); t ** 4 would be a quart."""
    return t ** 3


def ease_out_cubic(t: float) -> float:
    """Jumps, then settles: how the light comes back, answering the touch at once."""
    return 1 - (1 - t) ** 3


def ramp_schedule(
    from_level: int, to_level: int, duration_s: float, ease, step_s: float = FADE_STEP_S,
) -> list[tuple[float, int]]:
    """The backlight writes that take a panel from `from_level` to `to_level`.

    The perceived brightness (the level's 1/FADE_GAMMA power) moves along
    `ease`. Each entry is (seconds from the start, native level), the levels
    strictly moving towards `to_level`, the last one `to_level` at
    `duration_s`. A level the curve rounds to the one already written is
    skipped rather than written twice, so a panel with few levels (11 on the
    7") gets fewer, longer steps on the same curve.
    """
    steps = max(1, round(duration_s / step_s))
    p_from, p_to = from_level ** (1 / FADE_GAMMA), to_level ** (1 / FADE_GAMMA)
    rising = to_level > from_level
    schedule: list[tuple[float, int]] = []
    last = from_level
    for i in range(1, steps):
        t = i / steps
        level = round((p_from + (p_to - p_from) * ease(t)) ** FADE_GAMMA)
        if (last < level < to_level) if rising else (to_level < level < last):
            schedule.append((duration_s * t, level))
            last = level
    schedule.append((duration_s, to_level))
    return schedule

# The language the kiosk's Chromium hands pages, as the BCP 47 tag Chromium's
# `--accept-lang` takes (milo-kiosk.service passes MILO_ACCEPT_LANG to it): it
# sets `navigator.languages` whatever locale packs are installed. Not the UI
# locale (`LANGUAGE`): Chromium takes that one only where its .pak exists, and
# the image installs `chromium` without `chromium-l10n`, so every locale but
# en-US falls back to en-US — and so does the accept-languages it would derive.
# Only one page reads it: the rescue page (frontend/milo-down.html), when the
# backend that holds the setting never came up at all; the app itself speaks
# the setting. Keyed by the setting's values, each tag the one `bcp47For` gives
# the language on the frontend (frontend/src/constants/countries.js), held
# equal by tests/test_screen_controller.py.
KIOSK_ACCEPT_LANGS = {
    "french": "fr",
    "english": "en",
    "spanish": "es",
    "italian": "it",
    "german": "de",
    "portuguese": "pt-PT",
    "hindi": "hi",
    "chinese": "zh",
}


class ScreenController:
    """Screen controller with timeout_seconds = 0 to disable"""

    # Read by milo-kiosk.service (EnvironmentFile=), whose milo-kiosk-zoom turns
    # MILO_UI_SCALE into Chromium's default page zoom, and whose Chromium takes
    # the languages it hands pages from MILO_ACCEPT_LANG.
    KIOSK_ENV_PATH = "/var/lib/milo/kiosk.env"

    def __init__(self, state_machine, settings_service, hardware_service, systemd_manager):
        self.state_machine = state_machine
        self.settings_service = settings_service
        self.hardware_service = hardware_service
        self.systemd_manager = systemd_manager
        self.logger = logging.getLogger(__name__)
        self._bg = BackgroundTaskSet(self.logger, "screen")

        self.screen_type = hardware_service.get_screen_type()
        self.logger.info(f"Screen type detected: {self.screen_type}")

        # Placeholders until initialize() runs _load_config(); read from the one
        # declaration rather than restated, because the literals that used to sit
        # here said 10 s where SettingsService.defaults says 120.
        screen_defaults = settings_service.defaults['screen']
        self.timeout_seconds = screen_defaults['timeout_seconds']
        self.brightness_on = screen_defaults['brightness_on']
        self.ui_scale = screen_defaults['ui_scale']
        self.language = settings_service.defaults['language']
        # kiosk.env is written whole, from two routes under two section locks.
        self._kiosk_env_lock = asyncio.Lock()

        # Backlight sysfs path (DSI screen only)
        self.backlight_path = None
        if self.screen_type == "waveshare_8_dsi":
            self.backlight_path = self._detect_backlight_path()

        # Dynamic commands (generated based on screen type)
        self._update_screen_commands()

        self.last_activity_time = monotonic()
        self.boot_time = None  # Will be set during initialize()
        self.boot_grace_period = 30  # Will be calculated as max(30, timeout_seconds) during initialize()
        self.screen_on = True
        # A fade to sleep or to lit in flight, whether the UI was told the
        # panel sleeps yet, and the level the last fade step left. A wake bumps
        # the generation; a fade checks it before every write and ends at the
        # first one it finds moved. The lock keeps a fade step already writing
        # from landing after the wake's own write.
        self._fading = False
        self._fade_announced = False
        self._fade_level = 0
        self._fade_generation = 0
        self._backlight_lock = asyncio.Lock()
        # Set by the first refused backlight write of an outage, cleared by the
        # next accepted one: the inactivity loop retries once per timeout, and
        # every ERROR reaches the UI as a banner.
        self._refusal_reported = False
        self.running = False
        # The wake a physical control started, not done yet: the next detent
        # spawns no second one. And when it started, so a panel that refuses
        # writes is retried at the kiosk's pace, not at the knob's.
        self._control_wake: Optional[asyncio.Task] = None
        self._control_wake_at = float("-inf")
        # A session is live on the selected source: the screen stays awake.
        self.session_live = False
        # Set by a scale change made on the kiosk itself, taken once by the
        # kiosk that restart brings up: its incognito profile keeps nothing.
        self._reopen_screen_settings = False
        # Scale changes coalesce into one kiosk restart: the latest request
        # wins, one restart runs at a time, and a change from the kiosk among
        # the coalesced ones still reopens the settings.
        self._kiosk_restart_generation = 0
        self._kiosk_restart_lock = asyncio.Lock()
        self._kiosk_reopen_requested = False

    def _detect_backlight_path(self):
        """Detect the sysfs backlight brightness path for DSI screens."""
        paths = list(Path('/sys/class/backlight').glob('*/brightness'))
        if paths:
            self.logger.info(f"Backlight device found: {paths[0]}")
            return str(paths[0])
        self.logger.warning("No backlight device found in /sys/class/backlight/")
        return None

    def _map_brightness_value(self, ui_value: int) -> int:
        """
        Converts a UI value (1-10) to the screen's native range.

        Args:
            ui_value: User interface value (1-10)

        Returns:
            Native value for the screen (0-10 for 7" USB, 25-255 for 8" DSI)
        """
        if self.screen_type == "waveshare_7_usb":
            # 7" USB uses 0-10 directly
            return ui_value
        elif self.screen_type == "waveshare_8_dsi":
            # 8" DSI: map 1-10 to 25-255 (avoid 0 = completely off)
            # Formula: 25 + (ui_value - 1) * (255 - 25) / (10 - 1)
            return int(25 + (ui_value - 1) * (230 / 9))
        else:
            # Unknown type: return value as-is
            return ui_value

    def _level_cmd(self, native_level: int) -> str:
        """The command that sets the backlight to a native level; "" with nothing to drive."""
        if self.screen_type == "waveshare_7_usb":
            # Waveshare 7" USB: uses milo-brightness-7 binary (no sudo - udev rule grants hidraw access)
            return f"/usr/local/bin/milo-brightness-7 -b {native_level}"
        if self.screen_type == "waveshare_8_dsi" and self.backlight_path:
            # Waveshare 8" DSI: write directly to the resolved sysfs backlight path
            return f"/bin/sh -c 'echo {native_level} > {self.backlight_path}'"
        return ""

    def _update_screen_commands(self):
        """Updates commands with brightness from settings based on screen type"""
        if self.screen_type == "waveshare_8_dsi" and not self.backlight_path:
            self.logger.warning("DSI screen configured but no backlight device found")
        elif self.screen_type not in ("waveshare_7_usb", "waveshare_8_dsi"):
            # No screen or unknown type: empty commands
            self.logger.warning(f"Unknown screen type '{self.screen_type}', brightness control disabled")
        self.screen_on_cmd = self._level_cmd(self._map_brightness_value(self.brightness_on))
        self.screen_off_cmd = self._level_cmd(0)

    async def _load_config(self):
        """Loads complete config from settings - timeout_seconds = 0 for never"""
        try:
            # FORCE reload from file by invalidating cache first
            self.settings_service.invalidate_cache()

            # Load all settings directly from file
            all_settings = await self.settings_service.load_settings()
            screen_config = all_settings['screen']

            self.timeout_seconds = screen_config['timeout_seconds']
            self.brightness_on = screen_config['brightness_on']
            self.ui_scale = screen_config['ui_scale']
            self.language = all_settings['language']

            timeout_enabled = self.timeout_seconds != 0
            self.logger.debug(f"Screen config loaded: timeout={self.timeout_seconds}s ({'enabled' if timeout_enabled else 'DISABLED'}), brightness={self.brightness_on}")

            # Update commands with new brightness
            self._update_screen_commands()

        except Exception as e:
            self.logger.error(f"Error loading screen config: {e}")
            # `_validate_and_merge` guarantees the section, so getting here means a
            # broken settings.json — fall back to the declared defaults, never to a
            # second set of literals.
            screen_defaults = self.settings_service.defaults['screen']
            self.timeout_seconds = screen_defaults['timeout_seconds']
            self.brightness_on = screen_defaults['brightness_on']
            self.ui_scale = screen_defaults['ui_scale']
            self._update_screen_commands()

    @handle_errors(default=False)
    async def reload_timeout_config(self) -> bool:
        """Reloads timeout/brightness config"""
        self.logger.debug(f"Reloading screen config (old timeout: {self.timeout_seconds}s)")
        await self._load_config()
        self.logger.debug(f"Screen config reloaded (new timeout: {self.timeout_seconds}s)")
        self.last_activity_time = monotonic()
        return True

    async def apply_screen_config(self, brightness_on: int) -> bool:
        """Apply a new brightness instantly + reset inactivity timer.

        Single public entry point for routes that need to mutate screen state —
        replaces direct mutation of brightness_on / last_activity_time / screen_on
        and direct calls to _update_screen_commands / _screen_cmd.

        Returns whether the panel took it, so the route answers what the screen
        does rather than what was asked of it. screen_on is _screen_cmd's to
        write, and only on success.
        """
        self.brightness_on = brightness_on
        self._update_screen_commands()
        self._fade_generation += 1
        was_sleeping = self.sleeping
        async with self._backlight_lock:
            applied = await self._screen_cmd(self.screen_on_cmd)
        self.last_activity_time = monotonic()
        # The panel's state, not `applied`: with no backlight to drive the write
        # answers True and leaves screen_on where it was.
        if was_sleeping and self.screen_on:
            self._fade_announced = False
            await self._broadcast_sleep_state(False)
        return applied

    @property
    def sleeping(self) -> bool:
        """Whether the panel is dark, as its last accepted write left it — or
        fading to dark, once the UI was told so."""
        return not self.screen_on or self._fade_announced

    @handle_errors(default=False)
    async def initialize(self) -> bool:
        """Initialize the controller; answers whether the boot backlight write took.

        Monitoring starts either way — a panel that refused the first write is
        still worth watching. False therefore means "there is a panel and it
        refused", never "no screen": _screen_cmd answers True when there is
        nothing to drive.
        """
        await self._load_config()
        # Before the HTTP server answers, so before milo-readiness lets the kiosk
        # start. A failed write leaves the kiosk at its previous (or default)
        # scale and languages, which is no reason to leave the backlight undriven.
        try:
            await self.write_kiosk_env()
        except OSError as e:
            self.logger.error(f"Failed to write {self.KIOSK_ENV_PATH}, kiosk keeps its previous scale: {e}")

        # Calculate grace period: max between 30s and configured timeout
        # This ensures we always see at least 30s of boot, even if timeout is short
        self.boot_grace_period = max(30, self.timeout_seconds if self.timeout_seconds != 0 else 30)

        lit = await self._screen_cmd(self.screen_on_cmd)
        self.boot_time = monotonic()
        self.last_activity_time = monotonic()
        self.running = True

        self.logger.info(f"Screen controller initialized with {self.boot_grace_period}s boot grace period (timeout_seconds={self.timeout_seconds}s)")

        # Start monitoring
        self._bg.spawn(self._monitor_source_state(), label="monitor_source_state")
        self._bg.spawn(self._monitor_timeout(), label="monitor_timeout")
        # Touch-event monitoring intentionally not started here — touch wake is
        # handled in the frontend.

        return lit

    @handle_errors(default=False)
    async def _screen_cmd(self, cmd) -> bool:
        """Execute a screen command; True when the backlight really took it.

        The return code used to be ignored and screen_on written whatever
        happened, so a backlight write refused by the kernel (a replaced panel
        whose udev rule was never replayed) was completely silent — and the
        apply route reported a brightness the screen never showed.
        """
        # Nothing to drive is not a failure: no screen configured, no command.
        if not cmd or self.screen_type == "none":
            return True

        process = await asyncio.create_subprocess_shell(
            cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), 5.0)
        except asyncio.TimeoutError:
            process.kill()
            self._report_refusal(f"Timeout executing screen command: {cmd}")
            return False

        if process.returncode != 0:
            self._report_refusal(
                f"Screen command failed ({process.returncode}): {cmd} — {stderr.decode(errors='replace').strip()}"
            )
            return False

        self._refusal_reported = False

        # Determine if screen is on by comparing with screen_off_cmd
        # (if command is screen_off_cmd, screen is off, otherwise it's on)
        self.screen_on = (cmd != self.screen_off_cmd)
        return True

    def _report_refusal(self, message: str) -> None:
        """The first refusal of an outage at error level, the ones after it at debug."""
        level = logging.DEBUG if self._refusal_reported else logging.ERROR
        self._refusal_reported = True
        self.logger.log(level, message)

    @handle_errors(default=None)
    async def _broadcast_sleep_state(self, sleeping: bool, fade_s: float = 0.0):
        """Broadcast screen sleep state change to frontend via WebSocket"""
        await self.state_machine.broadcast(
            ScreenSleepChanged(sleeping=sleeping, fade_ms=round(fade_s * 1000))
        )

    async def _fade(self, schedule: list[tuple[float, int]], duration_s: float, *, to_sleep: bool) -> bool:
        """Write `schedule` to the backlight; True once its last step took.

        Announced (asleep, or awake) once the panel took the first step, with
        the time left, so the kiosk's black veil fades beside the backlight —
        and, going to sleep, its wake shield is up for a touch during the fade.
        A refused step ends the fade where it is; a sleep announced is then
        taken back, the panel being lit. A wake during a fade to sleep (touch,
        session, brightness apply) ends it at its next step: the wake's writes
        are the panel's last word, and the wake announces them.
        """
        generation = self._fade_generation
        announced = False
        # Each step is due at its time from the start, not a pause after the
        # previous one: a write takes 15-20 ms on the 8" panel, which stretched
        # a 2.5 s fade to 3.3 s, measured, and left the kiosk's veil behind.
        started = monotonic()
        for at, level in schedule:
            await asyncio.sleep(max(0.0, started + at - monotonic()))
            cmd = self.screen_off_cmd if level == 0 else self._level_cmd(level)
            async with self._backlight_lock:
                if generation != self._fade_generation:
                    return False
                took = await self._screen_cmd(cmd)
            # A wake that arrived while that write ran has not written yet,
            # and must not find a sleep announced after its own check.
            if generation != self._fade_generation:
                return False
            if not took:
                if to_sleep and announced:
                    self._fade_announced = False
                    await self._broadcast_sleep_state(False)
                return False
            self._fade_level = level
            if not announced:
                announced = True
                self._fade_announced = to_sleep
                await self._broadcast_sleep_state(to_sleep, duration_s - at)
        return True

    async def _fade_to_sleep(self, duration_s: float) -> bool:
        """Dim the panel to dark along an ease-in cubic; True once it is dark.

        A wake still rising ends at its next step: the two would otherwise
        write the panel up and down in turn (a turn of the knob just before
        the IR remote's MENU long-press).
        """
        self._fade_generation += 1
        self._fading = True
        try:
            start_level = self._map_brightness_value(self.brightness_on)
            # A first write at the level showing: it proves the panel takes
            # writes before the sleep is announced, and announces it at the
            # fade's true start — the eased curve's first change comes late
            # (~1 s on the 7"), and the veil would start behind the light.
            schedule = [(0.0, start_level), *ramp_schedule(start_level, 0, duration_s, ease_in_cubic)]
            return await self._fade(schedule, duration_s, to_sleep=True)
        finally:
            self._fading = False
            self._fade_announced = False

    async def _monitor_source_state(self):
        """Wakes the screen when a session opens, keeps it awake while one is
        live, and restarts the countdown when it ends."""
        while self.running:
            try:
                live = self.state_machine.system_state.view.session is not None

                if not self.session_live and live:
                    await self._wake()
                    self.last_activity_time = monotonic()
                elif self.session_live and not live:
                    self.last_activity_time = monotonic()

                self.session_live = live
                await asyncio.sleep(2)

            except Exception as e:
                self.logger.error(f"Source state monitoring error: {e}")
                await asyncio.sleep(5)

    async def _monitor_timeout(self):
        """Monitors timeout - timeout_seconds = 0 for never"""
        while self.running:
            try:
                # timeout_seconds = 0 means never (disabled)
                if self.timeout_seconds == 0:
                    await asyncio.sleep(5)
                    continue

                # No panel to drive (no screen, a DSI panel with no backlight
                # node): `_screen_cmd` answers True and moves nothing, so every
                # tick would announce a sleep that never happens.
                if not self.screen_off_cmd:
                    await asyncio.sleep(5)
                    continue

                # Grace period after boot: don't turn off screen during the first X seconds
                if self.boot_time is not None:
                    time_since_boot = monotonic() - self.boot_time
                    if time_since_boot < self.boot_grace_period:
                        # Still in grace period
                        remaining = self.boot_grace_period - time_since_boot
                        if int(time_since_boot) % 10 == 0:  # Log every 10s to avoid spam
                            self.logger.debug(f"Boot grace period active: {remaining:.0f}s remaining")
                        await asyncio.sleep(1)
                        continue

                # Keep timer at 0 while a session is live
                if self.session_live:
                    self.last_activity_time = monotonic()

                time_since_activity = monotonic() - self.last_activity_time

                should_turn_off = (
                    self.screen_on and
                    not self._fading and
                    time_since_activity >= self.timeout_seconds and
                    not self.session_live
                )

                if should_turn_off:
                    if await self._fade_to_sleep(SLEEP_FADE_S):
                        self.logger.info(f"Screen turned OFF after {time_since_activity:.1f}s (timeout: {self.timeout_seconds}s)")
                    else:
                        # A refused write left screen_on lit: without this it
                        # is retried on the next tick, once a second. A wake
                        # that ended the fade restarted the countdown anyway.
                        self.last_activity_time = monotonic()

                await asyncio.sleep(1)

            except Exception as e:
                self.logger.error(f"Timeout monitoring error: {e}")
                await asyncio.sleep(10)

    async def on_touch_detected(self):
        """Public interface for external touch: restart the countdown, and
        light the panel unless it is lit already."""
        self.last_activity_time = monotonic()
        await self._wake()

    def on_local_control(self) -> None:
        """A physical control of the unit was used — the rotary encoder, the IR
        remote, the Bluetooth remote: restart the countdown, and light the
        panel unless it is lit already, as a touch does. Only someone in the
        room can turn the knob or aim a remote; a phone's or a Mac's slider
        never comes this way, as a remote browser's touch wakes nothing.

        Synchronous, and never waits for the panel: the rotary reads its GPIO
        every millisecond and the remotes' readers must keep their device read,
        so the wake's fade runs as its own task. One at a time: every detent of
        a turn lands here, a millisecond apart, before the rise's first write
        has made the panel lit. Nothing once the controller is cleaned up: the
        remotes and the knob are torn down after it, and a wake spawned then
        would write the backlight as the backend exits.
        """
        if not self.running:
            return
        now = monotonic()
        self.last_activity_time = now
        if self.screen_on and not self._fading and not self._refusal_reported:
            return
        # A panel refusing writes is retried, lit or dark, at the pace of the
        # kiosk's touch pings: each wake would fail at its first write.
        if self._refusal_reported and now - self._control_wake_at < CONTROL_RETRY_S:
            return
        if self._control_wake is not None and not self._control_wake.done():
            return
        self._control_wake_at = now
        self._control_wake = self._bg.spawn(self._wake(), label="wake_on_control")

    async def _wake(self) -> None:
        """Light the panel, announcing it only when it was dark and took it.

        A panel that is lit and took its last write is left alone: the kiosk
        pings on every touch (one every 2 s at most), and each write is a shell
        — plus a python3 and a USB HID report on the 7\" panel — for the value
        already showing. Symmetric to force_sleep's guard. After a refused write
        it is retried, whatever screen_on says: that write may have been the
        one that should have lit it.
        """
        # A wake past its first step counts as lit, and is left to finish: cut
        # here, nothing would take it over and the panel would stay dim.
        if self.screen_on and not self._fading and not self._refusal_reported:
            return
        # Ends a fade in flight at its next step; what follows takes over from
        # its level.
        self._fade_generation += 1
        if not self.sleeping:
            # Lit, as far as the UI knows (a refused write, or a fade to sleep
            # not announced yet): straight back to the level, nothing to announce.
            async with self._backlight_lock:
                await self._screen_cmd(self.screen_on_cmd)
            return
        # Dark, or dimming under an announced sleep: rise from where it is, fast.
        # Only the panel's own verdict is announced: a first step refused
        # leaves the UI asleep over a dark panel, and the next touch retries.
        from_level = self._fade_level if self.screen_on else 0
        target = self._map_brightness_value(self.brightness_on)
        schedule = ramp_schedule(from_level, target, WAKE_FADE_S, ease_out_cubic)
        # The first step written at once rather than one step in: on a fade
        # this short that step is a third of the time the touch waits.
        lead = schedule[0][0]
        await self._fade(
            [(at - lead, level) for at, level in schedule],
            WAKE_FADE_S - lead, to_sleep=False,
        )

    async def force_sleep(self):
        """Public interface to put the screen to sleep now, in a short fade.

        Symmetric to `on_touch_detected()` — used by hardware controllers
        (e.g. IR remote MENU long-press) to short-circuit the inactivity
        timer and turn the screen off on demand. Returns once the panel is
        dark. No-op if already sleeping or fading, or with no panel to drive.
        """
        if not self.screen_on or self._fading or not self.screen_off_cmd:
            return
        await self._fade_to_sleep(FORCE_SLEEP_FADE_S)

    async def write_kiosk_env(self, ui_scale: Optional[float] = None, *, language: Optional[str] = None) -> bool:
        """Write the interface scale and the languages the kiosk's Chromium starts with.

        Each argument given replaces the value kept; the file holds both. Page
        zoom rather than a CSS transform: Chromium lays the page out in the
        smaller viewport, so viewport units, fixed positioning and rects all stay
        in one space. The languages need no restart: they matter only to a kiosk
        started while the backend does not answer, at the next boot.
        """
        async with self._kiosk_env_lock:
            if ui_scale is not None:
                self.ui_scale = ui_scale
            if language is not None:
                self.language = language
            content = (
                "# Milo Kiosk Environment\n"
                "# Auto-generated by Milo backend. Do not edit manually.\n"
                "\n"
                f"MILO_UI_SCALE={self.ui_scale}\n"
                f"MILO_ACCEPT_LANG={KIOSK_ACCEPT_LANGS[self.language]}\n"
            )
            await write_bytes_atomically(Path(self.KIOSK_ENV_PATH), content.encode())
        self.logger.info(f"Updated kiosk.env: UI_SCALE={self.ui_scale}, ACCEPT_LANG={KIOSK_ACCEPT_LANGS[self.language]}")
        return True

    async def restart_kiosk(self, reopen_screen_settings: bool = False) -> None:
        """Restart the kiosk so Chromium reads kiosk.env again.

        Only an enabled one: milo-apply-hardware disables it on a unit configured
        without a screen, and a restart would start it. Enabled, not active: a
        kiosk still coming back from the previous change is activating, and a
        second change skipped then would never reach the screen.
        `reopen_screen_settings` is set before the restart, since the new kiosk
        may ask before it returns.

        A burst of changes restarts it once, after KIOSK_RESTART_SETTLE_S of
        quiet; a change arriving during a restart waits for it, then restarts
        again so its value reaches Chromium.
        """
        self._kiosk_restart_generation += 1
        generation = self._kiosk_restart_generation
        self._kiosk_reopen_requested |= reopen_screen_settings
        await asyncio.sleep(KIOSK_RESTART_SETTLE_S)
        async with self._kiosk_restart_lock:
            if generation != self._kiosk_restart_generation:
                return  # a later change restarts it, with every value written since
            reopen, self._kiosk_reopen_requested = self._kiosk_reopen_requested, False
            if not await self.systemd_manager.is_enabled(KIOSK_UNIT):
                return
            # OR, not assign: the kiosk the previous restart brought up may
            # not have asked yet, and a remote change must not take its answer.
            self._reopen_screen_settings |= reopen
            if not await self.systemd_manager.restart(KIOSK_UNIT):
                self._reopen_screen_settings = False

    def take_reopen_screen_settings(self) -> bool:
        """Whether the kiosk should reopen the Screen settings — answered once."""
        reopen, self._reopen_screen_settings = self._reopen_screen_settings, False
        return reopen

    async def cleanup(self):
        """Cleans up resources"""
        self.running = False
        await self._bg.cancel_all()
