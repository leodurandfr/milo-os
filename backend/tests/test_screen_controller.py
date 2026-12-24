# backend/tests/test_screen_controller.py
"""
Tests for ScreenController's one privileged effect: driving the backlight.

The command is a shell write to a hidraw device (7" USB) or to a sysfs
backlight file (8" DSI). Both fail the same way — non-zero exit, message on
stderr — and neither was consulted, so a panel that took nothing reported the
same success as one that took everything.
"""
import asyncio
import json
import logging
import re
import types
from pathlib import Path
from time import monotonic
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import pytest

from backend.core.models.audio_wire import SessionView, SourceView
from backend.core.models.ws_events import ScreenSleepChanged
from backend.core.settings import SettingsService
from backend.core.state import SystemAudioState
from backend.config.constants import VALID_LANGUAGES
from backend.hardware.screen import (
    KIOSK_ACCEPT_LANGS, ScreenController, ease_in_cubic, ease_out_cubic, ramp_schedule,
)


def _make_proc(returncode=0, stderr=b""):
    proc = AsyncMock()
    proc.communicate = AsyncMock(return_value=(b"", stderr))
    proc.returncode = returncode
    proc.kill = Mock()
    return proc


def _session_on_the_state(controller, live):
    """Put a live session (or none) on the state machine's record, where the
    screen reads it."""
    session = SessionView(
        id="s-1", phase="playing", title="T", artist=None, album=None,
        artwork=None, senders=[], duration_ms=None, position=None,
    ) if live else None
    controller.state_machine.system_state = SystemAudioState(view=SourceView(session=session))


@pytest.fixture
def controller():
    """A controller for the 7" USB panel — the variant with a real command."""
    hardware = Mock()
    hardware.get_screen_type = Mock(return_value="waveshare_7_usb")

    settings = Mock()
    settings.defaults = SettingsService().defaults

    # `broadcast` is awaited: a plain Mock makes every sleep-state announcement
    # die in `@handle_errors` after the screen command already went out, so the
    # assertions hold while the broadcast half never runs.
    state_machine = Mock()
    state_machine.broadcast = AsyncMock()

    return ScreenController(
        state_machine=state_machine,
        settings_service=settings,
        hardware_service=hardware,
        systemd_manager=AsyncMock(),
    )


class TestScreenCommandResult:
    """What `_screen_cmd` answers, and what it is allowed to write."""

    async def test_a_successful_command_reports_the_screen_on(self, controller):
        proc = _make_proc()
        controller.screen_on = False

        with patch("asyncio.create_subprocess_shell", return_value=proc):
            assert await controller._screen_cmd(controller.screen_on_cmd) is True

        assert controller.screen_on is True

    async def test_a_refused_command_reports_failure_and_writes_nothing(self, controller, caplog):
        """The realistic trigger is a replaced panel whose udev rule was never
        replayed: the write is refused, and screen_on used to be set anyway —
        so the controller believed the panel was lit and the sleep logic ran
        against a screen that was never on."""
        proc = _make_proc(returncode=1, stderr=b"Permission denied")
        controller.screen_on = False

        with patch("asyncio.create_subprocess_shell", return_value=proc):
            assert await controller._screen_cmd(controller.screen_on_cmd) is False

        assert controller.screen_on is False
        assert "Permission denied" in caplog.text

    async def test_a_hung_command_reports_failure(self, controller):
        proc = _make_proc()
        proc.communicate = AsyncMock(side_effect=asyncio.TimeoutError())
        controller.screen_on = False

        with patch("asyncio.create_subprocess_shell", return_value=proc):
            assert await controller._screen_cmd(controller.screen_on_cmd) is False

        assert controller.screen_on is False
        proc.kill.assert_called_once()

    async def test_no_screen_is_not_a_failure(self, controller):
        """A unit with no panel must not report every brightness apply as broken."""
        controller.screen_type = "none"
        assert await controller._screen_cmd("anything") is True


class TestApplyScreenConfig:
    """The public entry point the brightness-apply route answers from."""

    async def test_it_reports_what_the_panel_did(self, controller):
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc(returncode=1)):
            assert await controller.apply_screen_config(8) is False

        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()):
            assert await controller.apply_screen_config(8) is True

    async def test_the_command_carries_the_requested_brightness(self, controller):
        """The route's answer would be worth nothing if the value never reached
        the command — 8 on the 7" panel is passed through as-is."""
        proc = _make_proc()
        with patch("asyncio.create_subprocess_shell", return_value=proc) as shell:
            await controller.apply_screen_config(8)

        assert "-b 8" in shell.call_args.args[0]


class TestSleepStateFollowsThePanel:
    """The four callers that used to broadcast a literal after a dropped verdict.

    `_screen_cmd` already reports its own refusal at error level, so the banner
    fires — what was wrong is what happened next: the UI was told the panel had
    entered a state it had just refused, and the kiosk then renders a sleeping
    screen over a lit one (or the reverse) until something else moves.
    """

    @pytest.fixture
    def broadcasts(self, controller):
        controller._broadcast_sleep_state = AsyncMock()
        return controller._broadcast_sleep_state

    async def test_a_refused_wake_is_not_announced_as_awake(self, controller, broadcasts):
        controller.screen_on = False
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc(returncode=1)):
            await controller.on_touch_detected()
        broadcasts.assert_not_called()

    async def test_a_successful_wake_is_announced(self, controller, broadcasts):
        controller.screen_on = False
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()):
            await controller.on_touch_detected()
        broadcasts.assert_awaited_once()
        assert broadcasts.await_args.args[0] is False

    async def test_a_refused_sleep_is_not_announced_as_asleep(self, controller, broadcasts):
        controller.screen_on = True
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc(returncode=1)):
            await controller.force_sleep()
        broadcasts.assert_not_called()

    async def test_a_successful_sleep_is_announced(self, controller, broadcasts):
        controller.screen_on = True
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()):
            await controller.force_sleep()
        broadcasts.assert_awaited_once()
        assert broadcasts.await_args.args[0] is True

    async def test_an_already_dark_panel_is_not_told_to_sleep_again(
        self, controller, broadcasts
    ):
        """`force_sleep` is the IR MENU long-press. Held twice it would spawn a
        second shell and announce a transition that did not happen."""
        controller.screen_on = False
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell:
            await controller.force_sleep()
        shell.assert_not_called()
        broadcasts.assert_not_called()

    async def test_a_touch_on_a_lit_panel_writes_nothing_and_restarts_the_countdown(
        self, controller, broadcasts
    ):
        """The kiosk pings on every touch, up to one every 2 s. Each write on a
        lit panel was a shell — and a python3 plus a USB HID report on the 7"
        panel — for the value already showing."""
        controller.screen_on = True
        controller.last_activity_time = monotonic() - 60
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell:
            await controller.on_touch_detected()
        shell.assert_not_called()
        broadcasts.assert_not_called()
        assert monotonic() - controller.last_activity_time < 5

    async def test_a_touch_after_a_refused_write_tries_again(self, controller, broadcasts):
        """`screen_on` is what the last *accepted* write left: after a refusal
        the panel may be dark under a True, so the next touch must still write."""
        controller.screen_on = True
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc(returncode=1)):
            await controller.apply_screen_config(5)
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell:
            await controller.on_touch_detected()
        shell.assert_called_once()
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell:
            await controller.on_touch_detected()
        shell.assert_not_called()

    async def test_the_inactivity_timeout_does_not_announce_a_refused_sleep(
        self, controller, broadcasts
    ):
        """One pass of the timeout loop, driven to the should_turn_off branch."""
        controller.screen_on = True
        controller.running = True
        controller.timeout_seconds = 1
        controller.boot_time = None
        controller.last_activity_time = monotonic() - 60
        controller.session_live = False

        async def stop_after_first_pass(_delay):
            controller.running = False

        with patch("asyncio.create_subprocess_shell", return_value=_make_proc(returncode=1)), \
                patch("asyncio.sleep", new=AsyncMock(side_effect=stop_after_first_pass)):
            await controller._monitor_timeout()

        broadcasts.assert_not_called()

    async def test_the_source_monitor_does_not_announce_a_refused_wake(
        self, controller, broadcasts
    ):
        """A session opening wakes the panel; a refused wake stays unannounced."""
        controller.screen_on = False
        controller.running = True
        controller.session_live = False
        _session_on_the_state(controller, live=True)

        async def stop_after_first_pass(_delay):
            controller.running = False

        with patch("asyncio.create_subprocess_shell", return_value=_make_proc(returncode=1)), \
                patch("asyncio.sleep", new=AsyncMock(side_effect=stop_after_first_pass)):
            await controller._monitor_source_state()

        broadcasts.assert_not_called()

    @pytest.mark.parametrize(
        ("was_on", "returncode", "announced"),
        [
            pytest.param(False, 0, [False], id="sleeping-panel-takes-it"),
            pytest.param(False, 1, [], id="sleeping-panel-refuses"),
            pytest.param(True, 0, [], id="lit-panel"),
        ],
    )
    async def test_applying_brightness_to_a_sleeping_panel_announces_the_wake(
        self, controller, was_on, returncode, announced
    ):
        """A brightness set from a phone lights a sleeping panel. Unannounced,
        the kiosk keeps its shield up over a lit screen and swallows the first
        touch."""
        controller.screen_on = was_on
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc(returncode)):
            await controller.apply_screen_config(8)

        events = [call.args[0] for call in controller.state_machine.broadcast.await_args_list]
        assert all(isinstance(event, ScreenSleepChanged) for event in events)
        assert [event.sleeping for event in events] == announced

    async def test_a_screenless_unit_never_announces_a_wake(self, controller):
        """With nothing to drive, `_screen_cmd` answers True and moves nothing:
        announcing that would tell the kiosk a panel woke that never slept."""
        controller.screen_type = "none"
        controller.screen_on = False
        with patch("asyncio.create_subprocess_shell") as shell:
            await controller.apply_screen_config(8)
        shell.assert_not_called()
        controller.state_machine.broadcast.assert_not_awaited()

    async def test_sleeping_reads_what_the_panel_last_took(self, controller):
        """`GET /api/settings/screen-sleep` answers from this — the snapshot a
        freshly loaded kiosk raises its wake shield from."""
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()):
            await controller._screen_cmd(controller.screen_off_cmd)
            assert controller.sleeping is True
            await controller._screen_cmd(controller.screen_on_cmd)
            assert controller.sleeping is False

        with patch("asyncio.create_subprocess_shell", return_value=_make_proc(returncode=1)):
            await controller._screen_cmd(controller.screen_off_cmd)
        assert controller.sleeping is False


class TestTheFadeCurve:
    """`ramp_schedule`, the writes a fade makes."""

    @pytest.mark.parametrize("start", [255, 25, 10, 1])
    def test_it_falls_strictly_to_dark_at_the_end(self, start):
        """A level written twice is a wasted shell (a USB HID report on the 7");
        a level going back up is a flicker; a fade that ends anywhere but 0 at
        its duration leaves the panel lit or the veil out of step."""
        schedule = ramp_schedule(start, 0, 2.5, ease_in_cubic)
        times = [at for at, _ in schedule]
        levels = [level for _, level in schedule]

        assert len(schedule) >= 1
        assert schedule[-1] == (2.5, 0)
        assert times == sorted(times) and len(set(times)) == len(times)
        assert all(a > b for a, b in zip([start] + levels, levels))

    @pytest.mark.parametrize(("start", "target"), [(0, 255), (0, 10), (40, 255), (0, 1)])
    def test_it_rises_strictly_to_the_level_at_the_end(self, start, target):
        """A wake ends on the configured level exactly, never past it."""
        schedule = ramp_schedule(start, target, 0.3, ease_out_cubic)
        levels = [level for _, level in schedule]

        assert schedule[-1] == (0.3, target)
        assert all(a < b for a, b in zip([start] + levels, levels))

    def test_the_light_comes_back_mostly_at_once(self):
        """A wake answers a touch: most of the light the eye sees is back in
        the first third, the rest settles."""
        schedule = ramp_schedule(0, 255, 0.3, ease_out_cubic)
        early = [level for at, level in schedule if at <= 0.1]
        assert early and (early[-1] / 255) ** (1 / 2.2) > 0.5

    def test_the_light_holds_then_accelerates_into_dark(self):
        """An exit eases in: most of the fall is in the second half. A fade
        that drops early reads as slow, a dim lingering at the end."""
        schedule = ramp_schedule(255, 0, 1.8, ease_in_cubic)
        halfway = next(level for at, level in schedule if at >= 0.9)
        assert 255 - halfway < halfway, "more than half the light went in the first half"

    def test_a_panel_with_few_levels_gets_fewer_steps(self):
        """The 7" panel has 11 levels, each write a process and a HID report."""
        assert len(ramp_schedule(10, 0, 2.5, ease_in_cubic)) <= 11
        assert len(ramp_schedule(255, 0, 2.5, ease_in_cubic)) > 11


class TestTheFadeToSleep:
    """The panel dims to dark over a few seconds instead of cutting out, and
    anything that wakes it during the fade wins."""

    @staticmethod
    def _written(shell):
        return [call.args[0] for call in shell.call_args_list]

    def _announced(self, controller):
        return [
            (call.args[0].sleeping, call.args[0].fade_ms)
            for call in controller.state_machine.broadcast.await_args_list
        ]

    async def test_it_dims_step_by_step_and_announces_the_sleep_once(self, controller):
        """The kiosk fades its black veil over `fade_ms`: announced at the end,
        the veil would pop in over a panel already dark."""
        controller.screen_on = True
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell, \
                patch("asyncio.sleep", new=AsyncMock()):
            assert await controller._fade_to_sleep(2.5) is True

        written = self._written(shell)
        levels = [int(re.search(r"-b (\d+)", cmd).group(1)) for cmd in written]
        assert len(written) > 2
        assert written[-1] == controller.screen_off_cmd
        assert levels == sorted(levels, reverse=True)
        [(sleeping, fade_ms)] = self._announced(controller)
        assert sleeping is True and fade_ms == 2500
        assert controller.sleeping is True

    async def test_the_ui_reads_asleep_while_the_announced_fade_runs(self, controller):
        """A kiosk resyncing mid-fade reads `GET /screen-sleep`: it must raise
        the shield the delta already raised."""
        controller.screen_on = True
        seen = []

        async def look(_delay):
            seen.append(controller.sleeping)

        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()), \
                patch("asyncio.sleep", new=AsyncMock(side_effect=look)):
            await controller._fade_to_sleep(2.5)

        assert seen[0] is False, "nothing was announced before the first step"
        assert all(seen[1:])

    async def test_a_touch_during_the_fade_lights_the_panel_back(self, controller):
        """The touch's write must be the last one: a fade step landing after it
        would leave the panel dim (or dark) under an awake UI."""
        controller.screen_on = True
        steps = []

        async def touched_midway(_delay):
            steps.append(_delay)
            if len(steps) == 4:
                await controller.on_touch_detected()

        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell, \
                patch("asyncio.sleep", new=AsyncMock(side_effect=touched_midway)):
            assert await controller._fade_to_sleep(2.5) is False

        assert self._written(shell)[-1] == controller.screen_on_cmd
        assert [sleeping for sleeping, _ in self._announced(controller)] == [True, False]
        assert controller.sleeping is False

    async def test_a_touch_during_the_first_write_announces_no_sleep(self, controller):
        """The first step's write is the one that announces the sleep. A wake
        arriving while it runs writes after it, and finds nothing announced to
        take back — so the fade must not announce after the wake looked."""
        controller.screen_on = True
        real_sleep = asyncio.sleep
        touches = []

        async def first_write():
            if not touches:
                touches.append(asyncio.ensure_future(controller.on_touch_detected()))
                await real_sleep(0)
            return (b"", b"")

        proc = _make_proc()
        proc.communicate = AsyncMock(side_effect=first_write)
        with patch("asyncio.create_subprocess_shell", return_value=proc) as shell, \
                patch("asyncio.sleep", new=AsyncMock()):
            assert await controller._fade_to_sleep(2.5) is False
            await touches[0]

        assert self._written(shell)[-1] == controller.screen_on_cmd
        assert self._announced(controller) == []
        assert controller.sleeping is False

    async def test_a_step_the_panel_refuses_takes_the_sleep_back(self, controller):
        """The panel stops wherever it was, lit: the kiosk must drop its veil."""
        controller.screen_on = True
        procs = [_make_proc(), _make_proc(), _make_proc(returncode=1)]

        with patch("asyncio.create_subprocess_shell", side_effect=procs), \
                patch("asyncio.sleep", new=AsyncMock()):
            assert await controller._fade_to_sleep(2.5) is False

        assert [sleeping for sleeping, _ in self._announced(controller)] == [True, False]
        assert controller.sleeping is False

    async def test_a_wake_rises_to_the_level_and_announces_it_at_the_first_step(self, controller):
        """The veil fades out over `fade_ms` beside the light: announced at the
        end, the panel would light under a black veil."""
        controller.screen_on = False
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell, \
                patch("asyncio.sleep", new=AsyncMock()):
            await controller.on_touch_detected()

        written = self._written(shell)
        levels = [int(re.search(r"-b (\d+)", cmd).group(1)) for cmd in written]
        assert len(written) > 1
        assert written[-1] == controller.screen_on_cmd
        assert levels == sorted(levels)
        [(sleeping, fade_ms)] = self._announced(controller)
        assert sleeping is False and 0 < fade_ms < 300
        assert controller.sleeping is False

    async def test_a_second_wake_during_the_rise_does_not_leave_the_panel_dim(self, controller):
        """Play on the remote wakes the panel, and the session it opens wakes it
        again within the same 150 ms: the panel stopped at a middle level, and
        no touch raised it while the music kept it lit."""
        controller.screen_on = False
        shell = AsyncMock(return_value=_make_proc())
        steps = []

        async def woken_again(_delay):
            steps.append(_delay)
            if len(steps) == 2:
                await controller._wake()

        with patch("asyncio.create_subprocess_shell", new=shell), \
                patch("asyncio.sleep", new=AsyncMock(side_effect=woken_again)):
            await controller.on_touch_detected()

        assert self._written(shell)[-1] == controller.screen_on_cmd

    async def test_a_touch_during_the_sleep_fade_rises_from_where_it_was(self, controller):
        """Rising from 0 would flash the dimmed panel dark before lighting it."""
        controller.screen_on = True
        shell = AsyncMock(return_value=_make_proc())
        steps = []
        written_before_touch = []

        async def touched_late(_delay):
            steps.append(_delay)
            if len(steps) == 4:
                written_before_touch.append(len(shell.call_args_list))
                await controller.on_touch_detected()

        with patch("asyncio.create_subprocess_shell", new=shell), \
                patch("asyncio.sleep", new=AsyncMock(side_effect=touched_late)):
            await controller._fade_to_sleep(2.5)

        levels = [int(re.search(r"-b (\d+)", cmd).group(1)) for cmd in self._written(shell)]
        [cut] = written_before_touch
        showing = levels[cut - 1]
        assert showing < levels[0], "the touch came before the fade had dimmed anything"
        assert levels[-1] == levels[0]
        assert min(levels[cut:]) > showing

    async def test_the_remote_does_not_start_a_second_fade(self, controller):
        """MENU held during the inactivity fade: two fades would interleave
        their writes."""
        controller.screen_on = True
        controller._fading = True
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell:
            await controller.force_sleep()
        shell.assert_not_called()


class TestAPhysicalControl:
    """The knob and the two remotes light the screen as a touch does, from
    readers that cannot wait for the panel: the rotary reads its GPIO every
    millisecond, and every detent of a turn reaches the screen."""

    @pytest.fixture(autouse=True)
    def running(self, controller):
        controller.running = True

    @staticmethod
    def _written(shell):
        return [call.args[0] for call in shell.call_args_list]

    @staticmethod
    def _wakes_in_flight():
        return [
            task for task in asyncio.all_tasks()
            if task.get_name().endswith("wake_on_control") and not task.done()
        ]

    async def test_on_a_lit_panel_it_writes_nothing_and_restarts_the_countdown(self, controller):
        controller.screen_on = True
        controller.last_activity_time = monotonic() - 60
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell:
            controller.on_local_control()
            await asyncio.sleep(0)
        shell.assert_not_called()
        controller.state_machine.broadcast.assert_not_awaited()
        assert monotonic() - controller.last_activity_time < 5

    async def test_on_a_dark_panel_it_lights_it_without_making_the_caller_wait(self, controller):
        controller.screen_on = False
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell, \
                patch("asyncio.sleep", new=AsyncMock()):
            assert controller.on_local_control() is None
            shell.assert_not_called()
            await controller._control_wake
        assert self._written(shell)[-1] == controller.screen_on_cmd
        assert controller.sleeping is False

    async def test_a_turn_lights_the_panel_in_one_rise(self, controller):
        """Every detent of the turn arrives during the rise it started: the
        panel must still climb as for one touch, announced once, rather than
        jump to its level or flicker between several rises."""
        controller.screen_on = False
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell, \
                patch("asyncio.sleep", new=AsyncMock()):
            await controller.on_touch_detected()
        one_rise = self._written(shell)
        assert len(one_rise) > 1

        controller.screen_on = False
        controller._fade_level = 0
        controller.state_machine.broadcast.reset_mock()

        real_sleep = asyncio.sleep
        wakes = set()

        async def detent_at_every_step(_delay):
            # A turn of a few detents, one per step: unbounded, wakes that
            # restart one another would never end.
            if len(wakes) < 6:
                controller.on_local_control()
                wakes.add(controller._control_wake)
            # A step's sleep lets every other task run, a wake just spawned too.
            await real_sleep(0)

        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell, \
                patch("asyncio.sleep", new=AsyncMock(side_effect=detent_at_every_step)):
            controller.on_local_control()
            controller.on_local_control()
            wakes.add(controller._control_wake)
            while not all(wake.done() for wake in wakes):
                await asyncio.gather(*wakes)
        assert self._written(shell) == one_rise
        assert controller.state_machine.broadcast.await_count == 1

    async def test_during_the_fade_to_sleep_it_lights_the_panel_back(self, controller):
        controller.screen_on = True
        steps = []
        wakes = []
        real_sleep = asyncio.sleep

        async def turned_midway(_delay):
            steps.append(_delay)
            if len(steps) == 4:
                controller.on_local_control()
                wakes.append(controller._control_wake)
                # The fade sleeps between its steps: the wake runs meanwhile.
                await real_sleep(0)

        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell, \
                patch("asyncio.sleep", new=AsyncMock(side_effect=turned_midway)):
            assert await controller._fade_to_sleep(2.5) is False
            await wakes[0]

        assert self._written(shell)[-1] == controller.screen_on_cmd
        assert controller.sleeping is False

    async def test_a_burst_of_detents_on_a_dark_panel_starts_one_wake(self, controller):
        """The detents of a turn arrive a millisecond apart, before the first
        write lights the panel: one task, not one per detent."""
        controller.screen_on = False
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()), \
                patch("asyncio.sleep", new=AsyncMock()):
            for _ in range(20):
                controller.on_local_control()
            assert len(self._wakes_in_flight()) == 1
            await controller._control_wake

    async def test_a_panel_that_refuses_is_retried_at_the_kiosks_pace(self, controller):
        """Each wake on a refusing panel is one refused shell: at the knob's
        pace, a turn of a second ran some fifty of them."""
        clock = [1000.0]
        controller.screen_on = False
        with patch("backend.hardware.screen.monotonic", side_effect=lambda: clock[0]), \
                patch("asyncio.create_subprocess_shell",
                      return_value=_make_proc(returncode=1)) as shell, \
                patch("asyncio.sleep", new=AsyncMock()):
            for _ in range(50):
                controller.on_local_control()
                if controller._control_wake is not None:
                    await controller._control_wake
                clock[0] += 0.02
            assert shell.call_count == 1, "one second of turning, one try"

            clock[0] += 2.0
            controller.on_local_control()
            await controller._control_wake
            assert shell.call_count == 2, "past the pace, the panel is tried again"

    async def test_after_cleanup_nothing_is_woken(self, controller):
        """The knob and the remotes are torn down after the screen: a press
        then must not write the backlight as the backend exits."""
        controller.screen_on = False
        await controller.cleanup()
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell, \
                patch("asyncio.sleep", new=AsyncMock()):
            controller.on_local_control()
            spawned = self._wakes_in_flight()
            for task in spawned:
                await task
        assert spawned == []
        shell.assert_not_called()

    async def test_a_sleep_asked_during_the_rise_ends_it(self, controller):
        """A turn of the knob just before the IR remote's MENU long-press:
        the rise and the fade to sleep wrote the panel up and down in turn."""
        controller.screen_on = False
        real_sleep = asyncio.sleep
        sleeps = []

        async def menu_held_during_the_rise(_delay):
            # Once the rise's first step lit the panel: force_sleep leaves a
            # dark one alone.
            if controller.screen_on and not sleeps:
                sleeps.append(asyncio.ensure_future(controller.force_sleep()))
            await real_sleep(0)

        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell, \
                patch("asyncio.sleep", new=AsyncMock(side_effect=menu_held_during_the_rise)):
            controller.on_local_control()
            await controller._control_wake
            await sleeps[0]

        levels = [
            0 if cmd == controller.screen_off_cmd else int(re.search(r"-b (\d+)", cmd).group(1))
            for cmd in self._written(shell)
        ]
        # The fade to sleep opens at the full level and only goes down: a write
        # at or above the one before it is the rise, still writing.
        sleep = levels[levels.index(controller._map_brightness_value(controller.brightness_on)):]
        assert all(later < earlier for earlier, later in zip(sleep, sleep[1:])), (
            f"the rise wrote again once the fade to sleep had begun: {levels}"
        )
        assert levels[-1] == 0
        assert controller.sleeping is True


class TestInitializeReportsThePanel:
    """`initialize` used to answer True over a dropped `_screen_cmd`.

    It is the shape rule 3 of test_silent_failure.py forbids — a sealed method
    manufacturing a verdict over a sealed sibling's discarded one — and its
    EXEMPT_MANUFACTURED entry was deleted with this fix.
    """

    async def test_a_refused_boot_backlight_is_reported(self, controller):
        controller.settings_service.invalidate_cache = Mock()
        controller.settings_service.load_settings = AsyncMock(
            return_value={"screen": controller.settings_service.defaults["screen"], "language": "english"}
        )
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc(returncode=1)):
            assert await controller.initialize() is False

        assert controller.running is True, "monitoring must start whatever the panel did"
        await controller.cleanup()

    async def test_a_screenless_unit_still_initializes_cleanly(self, controller):
        """False must mean "a panel refused", never "this unit has no screen"."""
        controller.screen_type = "none"
        controller.settings_service.invalidate_cache = Mock()
        controller.settings_service.load_settings = AsyncMock(
            return_value={"screen": controller.settings_service.defaults["screen"], "language": "english"}
        )
        assert await controller.initialize() is True
        await controller.cleanup()


class TestReloadingTheConfigAtRuntime:
    """`reload_timeout_config` — the whole body was at 0 %.

    It is the `reload_callback` of both `PUT /api/settings/screen-timeout` and
    `PUT /api/settings/screen-brightness`, and `_handle_setting_update` reads
    its verdict. Without it the two sliders in Réglages write settings.json and
    the running controller keeps the values it booted on until milo-backend
    restarts — the change appears to have been accepted and does nothing.
    """

    def _stored(self, controller, **overrides):
        section = {**controller.settings_service.defaults["screen"], **overrides}
        controller.settings_service.invalidate_cache = Mock()
        controller.settings_service.load_settings = AsyncMock(
            return_value={"screen": section, "language": "english"}
        )
        return section

    async def test_the_new_timeout_and_brightness_are_adopted(self, controller):
        self._stored(controller, timeout_seconds=45, brightness_on=9)

        assert await controller.reload_timeout_config() is True

        assert controller.timeout_seconds == 45
        assert controller.brightness_on == 9

    async def test_the_backlight_command_is_rebuilt_with_the_new_brightness(
        self, controller
    ):
        """The command string is precomputed. Adopting the number without
        regenerating it leaves every later wake writing the old duty."""
        self._stored(controller, brightness_on=9)

        await controller.reload_timeout_config()

        assert "-b 9" in controller.screen_on_cmd

    async def test_the_inactivity_timer_restarts_from_the_reload(self, controller):
        """A shortened timeout must not put the screen to sleep for time that
        elapsed under the old one — the user just touched Réglages."""
        controller.last_activity_time = monotonic() - 600
        self._stored(controller, timeout_seconds=30)

        await controller.reload_timeout_config()

        assert monotonic() - controller.last_activity_time < 1

    async def test_the_file_is_re_read_rather_than_the_cache(self, controller):
        """The route persists through SettingsService and then calls back; a
        cached read here answers with the value from before the write."""
        self._stored(controller, timeout_seconds=45)

        await controller.reload_timeout_config()

        controller.settings_service.invalidate_cache.assert_called_once_with()

    async def test_a_settings_file_that_will_not_load_falls_back_to_the_defaults(
        self, controller, caplog
    ):
        """`_validate_and_merge` guarantees the section, so reaching the except
        arm means settings.json is broken. Keeping whatever half-applied values
        were in flight is worse than the declared defaults — and those are read
        from the one declaration, never restated here."""
        controller.settings_service.invalidate_cache = Mock()
        controller.settings_service.load_settings = AsyncMock(
            side_effect=ValueError("settings.json is not JSON")
        )
        controller.timeout_seconds = 7
        controller.brightness_on = 1

        assert await controller.reload_timeout_config() is True

        defaults = controller.settings_service.defaults["screen"]
        assert controller.timeout_seconds == defaults["timeout_seconds"]
        assert controller.brightness_on == defaults["brightness_on"]
        assert f"-b {defaults['brightness_on']}" in controller.screen_on_cmd
        assert "Error loading screen config" in caplog.text


class TestTheBootGracePeriod:
    """The grace window, entirely at 0 %.

    The kiosk takes a while to paint after boot, and the inactivity clock
    starts at zero. Without the window a unit configured with a short timeout
    blanks its screen during startup and the owner sees a dark panel on a
    machine that just booted.
    """

    async def _one_pass(self, controller):
        async def stop(_delay):
            controller.running = False

        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()) as shell, \
                patch("asyncio.sleep", new=AsyncMock(side_effect=stop)):
            await controller._monitor_timeout()
        return shell

    async def test_the_screen_is_not_blanked_during_the_window(self, controller):
        controller.screen_on = True
        controller.running = True
        controller.timeout_seconds = 1
        controller.boot_grace_period = 30
        controller.boot_time = monotonic()          # just booted
        controller.last_activity_time = monotonic() - 600
        controller.session_live = False

        shell = await self._one_pass(controller)

        shell.assert_not_called()

    async def test_the_screen_blanks_once_the_window_has_passed(self, controller):
        controller.screen_on = True
        controller.running = True
        controller.timeout_seconds = 1
        controller.boot_grace_period = 30
        controller.boot_time = monotonic() - 600    # long past the window
        controller.last_activity_time = monotonic() - 600
        controller.session_live = False

        shell = await self._one_pass(controller)

        assert shell.call_args.args[0] == controller.screen_off_cmd

    async def test_the_window_is_at_least_thirty_seconds_and_never_shorter_than_the_timeout(
        self, controller
    ):
        """`initialize` derives it; a window shorter than the timeout would let
        the screen blank inside its own grace period."""
        for configured, expected in ((0, 30), (10, 30), (300, 300)):
            controller.settings_service.invalidate_cache = Mock()
            controller.settings_service.load_settings = AsyncMock(return_value={
                "screen": {**controller.settings_service.defaults["screen"],
                           "timeout_seconds": configured},
                "language": "english",
            })
            with patch("asyncio.create_subprocess_shell", return_value=_make_proc()):
                await controller.initialize()
            assert controller.boot_grace_period == expected
            await controller.cleanup()


class TestTheInactivityTimeoutItself:
    async def _one_pass(self, controller, returncode=0):
        async def stop(_delay):
            controller.running = False

        with patch("asyncio.create_subprocess_shell",
                   return_value=_make_proc(returncode=returncode)) as shell, \
                patch("asyncio.sleep", new=AsyncMock(side_effect=stop)):
            await controller._monitor_timeout()
        return shell

    def _idle_for_ages(self, controller, **overrides):
        controller.screen_on = True
        controller.running = True
        controller.timeout_seconds = 1
        controller.boot_time = None
        controller.last_activity_time = monotonic() - 600
        controller.session_live = False
        for key, value in overrides.items():
            setattr(controller, key, value)

    async def test_a_timeout_of_zero_means_never(self, controller):
        """0 is what the "screen always on" switch writes. Reading it as "blank
        immediately" would turn that switch into its own opposite."""
        self._idle_for_ages(controller, timeout_seconds=0)

        shell = await self._one_pass(controller)

        shell.assert_not_called()

    async def test_a_playing_source_holds_the_timer_open(self, controller):
        """The now-playing screen must stay lit while music plays, however long
        nobody touches the panel."""
        self._idle_for_ages(controller, session_live=True)

        shell = await self._one_pass(controller)

        shell.assert_not_called()
        assert monotonic() - controller.last_activity_time < 1

    async def test_a_successful_sleep_is_announced_to_the_ui(self, controller):
        controller._broadcast_sleep_state = AsyncMock()
        self._idle_for_ages(controller)

        await self._one_pass(controller)

        controller._broadcast_sleep_state.assert_awaited_once()
        assert controller._broadcast_sleep_state.await_args.args[0] is True

    async def test_an_already_dark_screen_is_not_blanked_again(self, controller):
        """Rewriting the off command every second would spawn a shell per tick
        for the life of the unit."""
        self._idle_for_ages(controller, screen_on=False)

        shell = await self._one_pass(controller)

        shell.assert_not_called()

    async def test_one_failing_pass_does_not_end_the_watch(self, controller, caplog):
        """With the task gone the screen never sleeps again, and nothing else
        would say so. The clock is the outermost thing this loop reads, so it
        is what the failure is injected through."""
        controller.running = True
        controller.timeout_seconds = 1
        controller.boot_time = None
        controller.screen_on = False
        controller.session_live = False
        passes = []

        async def stop(_delay):
            passes.append(_delay)
            if len(passes) >= 2:
                controller.running = False

        clock = Mock(side_effect=[RuntimeError("clock went backwards")] + [1000.0] * 10)
        with patch("backend.hardware.screen.monotonic", clock), \
                patch("asyncio.sleep", new=AsyncMock(side_effect=stop)):
            await controller._monitor_timeout()

        assert len(passes) == 2, "the loop kept going after the failing pass"
        assert passes[0] == 10, "a failing pass backs off before retrying"
        assert "Timeout monitoring error" in caplog.text


class TestTheSourceStateWatch:
    async def _one_pass(self, controller, returncode=0):
        async def stop(_delay):
            controller.running = False

        with patch("asyncio.create_subprocess_shell",
                   return_value=_make_proc(returncode=returncode)) as shell, \
                patch("asyncio.sleep", new=AsyncMock(side_effect=stop)):
            await controller._monitor_source_state()
        return shell

    async def test_a_session_opening_wakes_a_sleeping_panel(self, controller):
        """Starting playback from the phone must light the kiosk; this is the
        only path that does it without a touch."""
        controller._broadcast_sleep_state = AsyncMock()
        controller.screen_on = False
        controller.running = True
        controller.session_live = False
        _session_on_the_state(controller, live=True)

        shell = await self._one_pass(controller)

        assert shell.call_args.args[0] == controller.screen_on_cmd
        controller._broadcast_sleep_state.assert_awaited_once()
        assert controller._broadcast_sleep_state.await_args.args[0] is False

    async def test_a_panel_that_was_already_lit_is_not_announced_as_waking(
        self, controller
    ):
        controller._broadcast_sleep_state = AsyncMock()
        controller.screen_on = True
        controller.running = True
        controller.session_live = False
        _session_on_the_state(controller, live=True)

        await self._one_pass(controller)

        controller._broadcast_sleep_state.assert_not_called()

    async def test_playback_stopping_restarts_the_inactivity_clock(self, controller):
        """Otherwise the screen blanks the instant the last track ends, having
        counted the whole album as inactivity."""
        controller.running = True
        controller.screen_on = True
        controller.session_live = True
        controller.last_activity_time = monotonic() - 600
        _session_on_the_state(controller, live=False)

        shell = await self._one_pass(controller)

        assert monotonic() - controller.last_activity_time < 1
        shell.assert_not_called()

    async def test_one_failing_pass_does_not_end_the_watch(self, controller):
        controller.running = True
        passes = []

        async def stop(_delay):
            passes.append(1)
            if len(passes) >= 2:
                controller.running = False

        type(controller.state_machine).system_state = PropertyMock(
            side_effect=[RuntimeError("state machine gone"), SystemAudioState()]
        )
        with patch("asyncio.sleep", new=AsyncMock(side_effect=stop)):
            await controller._monitor_source_state()

        assert len(passes) == 2


class TestOneSleepPerIdlePeriod:
    """The inactivity loop decides again every second, from `screen_on` alone.

    `screen_on` moves only when the panel takes a write, so a sleep that moved
    nothing was replayed on every tick: on a unit with no panel to drive, one
    `screen_sleep_changed` a second, each raising the wake shield over every
    browser; on a panel that refuses the write, one shell, one ERROR and one
    banner a second. The single-pass tests above cannot see either.
    """

    START = 10_000.0

    def _controller(self, screen_type, monkeypatch, tmp_path):
        hardware = Mock()
        hardware.get_screen_type = Mock(return_value=screen_type)
        settings = Mock()
        settings.defaults = SettingsService().defaults
        state_machine = Mock()
        state_machine.broadcast = AsyncMock()
        # The DSI branch globs the real sysfs, and this host has a backlight.
        (tmp_path / "no-backlight").mkdir()
        monkeypatch.setattr("backend.hardware.screen.Path", lambda _root: tmp_path / "no-backlight")
        controller = ScreenController(state_machine, settings, hardware, AsyncMock())
        controller.screen_on = True
        controller.running = True
        controller.boot_time = None
        controller.session_live = False
        controller.last_activity_time = self.START - 600
        return controller

    async def _run(self, controller, passes, proc):
        """Run the loop for `passes` ticks on a clock that advances by each sleep."""
        clock = [self.START]
        ticks = []

        async def tick(delay):
            clock[0] += delay
            ticks.append(delay)
            if len(ticks) >= passes:
                controller.running = False

        with patch("backend.hardware.screen.monotonic", lambda: clock[0]), \
                patch("asyncio.create_subprocess_shell", return_value=proc) as shell, \
                patch("asyncio.sleep", new=AsyncMock(side_effect=tick)):
            await controller._monitor_timeout()
        return shell

    @staticmethod
    def _errors(caplog):
        return [
            record for record in caplog.records
            if record.name == "backend.hardware.screen" and record.levelno >= logging.ERROR
        ]

    @pytest.mark.parametrize("screen_type", ["none", "waveshare_8_dsi"])
    async def test_a_screenless_unit_never_announces_sleep(
        self, screen_type, monkeypatch, tmp_path
    ):
        """"No screen" is the setup default: a remote browser is then the only
        interface, and a shield raised every second makes it unusable."""
        controller = self._controller(screen_type, monkeypatch, tmp_path)
        controller.timeout_seconds = 1

        shell = await self._run(controller, 3, _make_proc())

        shell.assert_not_called()
        controller.state_machine.broadcast.assert_not_awaited()

    async def test_force_sleep_on_a_screenless_unit_announces_nothing(
        self, monkeypatch, tmp_path
    ):
        """The IR MENU long-press must not tell the browsers a panel went dark."""
        controller = self._controller("none", monkeypatch, tmp_path)

        await controller.force_sleep()

        controller.state_machine.broadcast.assert_not_awaited()

    async def test_a_refused_sleep_is_not_retried_every_second(
        self, monkeypatch, tmp_path, caplog
    ):
        controller = self._controller("waveshare_7_usb", monkeypatch, tmp_path)
        controller.timeout_seconds = 60

        shell = await self._run(controller, 5, _make_proc(returncode=1, stderr=b"Permission denied"))

        assert shell.call_count == 1, "the refused write was retried on the next ticks"
        assert len(self._errors(caplog)) == 1
        controller.state_machine.broadcast.assert_not_awaited()

    async def test_one_outage_logs_one_error_until_the_panel_takes_a_write(
        self, monkeypatch, tmp_path, caplog
    ):
        """Each ERROR is a banner on every screen: a panel that keeps refusing is
        reported once, and a refusal after it recovered is a new outage."""
        controller = self._controller("waveshare_7_usb", monkeypatch, tmp_path)
        controller.timeout_seconds = 3

        shell = await self._run(controller, 5, _make_proc(returncode=1))

        assert shell.call_count == 2, "a refused sleep is retried one timeout later"
        assert len(self._errors(caplog)) == 1

        with patch("asyncio.create_subprocess_shell", return_value=_make_proc()):
            assert await controller.apply_screen_config(5) is True
        with patch("asyncio.create_subprocess_shell", return_value=_make_proc(returncode=1)):
            await controller.force_sleep()

        assert len(self._errors(caplog)) == 2


class TestPanelsWithNoBacklightToDrive:
    """The DSI branch when `/sys/class/backlight` holds nothing.

    `_detect_backlight_path` globs the real sysfs on this host, so it is
    redirected at a tmp tree — and both arms must leave the controller inert
    rather than emitting a shell command with an empty path in it.
    """

    def _dsi(self, monkeypatch, backlight_root):
        hardware = Mock()
        hardware.get_screen_type = Mock(return_value="waveshare_8_dsi")
        settings = Mock()
        settings.defaults = SettingsService().defaults
        asked = []

        def redirected(root):
            asked.append(root)
            return backlight_root

        monkeypatch.setattr("backend.hardware.screen.Path", redirected)
        controller = ScreenController(Mock(), settings, hardware, AsyncMock())
        assert asked == ["/sys/class/backlight"], (
            "the DSI backlight is enumerated from the kernel class directory; "
            f"this asked for {asked}"
        )
        return controller

    async def test_a_dsi_panel_with_no_backlight_device_drives_nothing(
        self, tmp_path, monkeypatch, caplog
    ):
        """`/bin/sh -c 'echo 5 > None'` would create a file called None in the
        working directory and report success."""
        (tmp_path / "empty").mkdir()
        controller = self._dsi(monkeypatch, tmp_path / "empty")

        assert controller.backlight_path is None
        assert controller.screen_on_cmd == ""
        assert controller.screen_off_cmd == ""
        assert "No backlight device found" in caplog.text
        assert await controller._screen_cmd(controller.screen_on_cmd) is True

    async def test_a_dsi_panel_writes_the_resolved_node(self, tmp_path, monkeypatch):
        node = tmp_path / "10-0045" / "brightness"
        node.parent.mkdir(parents=True)
        node.write_text("0")
        controller = self._dsi(monkeypatch, tmp_path)

        assert controller.backlight_path == str(node)
        assert str(node) in controller.screen_on_cmd
        assert controller.screen_off_cmd.endswith(f"echo 0 > {node}'")


_REPO = Path(__file__).parents[2]


def _load_kiosk_zoom():
    """The ExecStartPre script, which has no .py suffix to import by. Executed
    from source rather than imported, so no __pycache__ lands in rootfs/."""
    path = _REPO / "rootfs" / "usr" / "local" / "bin" / "milo-kiosk-zoom"
    module = types.ModuleType("milo_kiosk_zoom")
    exec(compile(path.read_text(), str(path), "exec"), module.__dict__)
    return module


def _stored_level(profile_root):
    prefs = json.loads((profile_root / "Default" / "Preferences").read_text())
    return prefs["partition"]["default_zoom_level"]["x"]


class TestKioskScale:
    """The interface scale reaches Chromium through kiosk.env and a restart."""

    async def test_the_written_variable_is_the_one_the_kiosk_zoom_reads(
        self, controller, tmp_path, monkeypatch
    ):
        """Writer, unit and script name the variable and the script separately;
        if they drift, the kiosk starts at 100% whatever the setting says."""
        env = tmp_path / "kiosk.env"
        monkeypatch.setattr(ScreenController, "KIOSK_ENV_PATH", str(env))
        await controller.write_kiosk_env(1.25)

        written = dict(
            line.split("=", 1) for line in env.read_text().splitlines()
            if line and not line.startswith("#")
        )
        unit = (_REPO / "system" / "milo-kiosk.service").read_text()
        assert "ExecStartPre=/usr/local/bin/milo-kiosk-zoom" in unit
        zoom = _load_kiosk_zoom()
        monkeypatch.setattr(zoom, "PREFERENCES", str(tmp_path / "Default" / "Preferences"))
        for name, value in written.items():
            monkeypatch.setenv(name, value)

        zoom.main()

        assert 1.2 ** _stored_level(tmp_path) == pytest.approx(1.25)

    async def test_the_language_reaches_the_languages_chromium_hands_pages(
        self, controller, tmp_path, monkeypatch
    ):
        """A kiosk started while the backend never comes up shows the rescue
        page, whose only clue to the household's language is
        `navigator.languages`, which `--accept-lang` sets: the variable written
        for the setting must be the one the unit hands that switch, or the page
        opens in the unit's default, English."""
        env = tmp_path / "kiosk.env"
        monkeypatch.setattr(ScreenController, "KIOSK_ENV_PATH", str(env))
        await controller.write_kiosk_env(1.25)
        await controller.write_kiosk_env(language="french")

        written = dict(
            line.split("=", 1) for line in env.read_text().splitlines()
            if line and not line.startswith("#")
        )
        assert written["MILO_UI_SCALE"] == "1.25"
        (name,) = set(written) - {"MILO_UI_SCALE"}
        assert written[name] == KIOSK_ACCEPT_LANGS["french"]

        unit = (_REPO / "system" / "milo-kiosk.service").read_text()
        exec_start = re.search(r"^ExecStart=(.*?)(?<!\\)\n", unit, re.M | re.S)
        assert exec_start and "/usr/bin/chromium" in exec_start.group(1), "ExecStart not found"
        switches = re.findall(r"--accept-lang=(\S+)", exec_start.group(1))
        assert switches == [f"${{{name}}}"], switches
        # The unit's default stands for a kiosk.env not written yet: the setting's default.
        default = re.search(rf"^Environment={name}=(\S+)$", unit, re.M)
        assert default, f"milo-kiosk.service declares no default for {name}"
        assert default.group(1) == KIOSK_ACCEPT_LANGS[controller.settings_service.defaults["language"]]

    def test_every_language_hands_the_tag_the_rescue_page_reads(self):
        """The rescue page matches `navigator.languages` against the tag
        `bcp47For` gives each language. A language with no tag here raises at
        the write and leaves kiosk.env stale; a tag that differs from the
        frontend's can open the page in English."""
        countries = (_REPO / "frontend" / "src" / "constants" / "countries.js").read_text()
        table = re.search(r"const LANGUAGE_TO_BCP47 = \{(.*?)\};", countries, re.S)
        assert table, "LANGUAGE_TO_BCP47 not found in countries.js: the extraction is broken"
        frontend = dict(re.findall(r"^\s*(\w+): '([\w-]+)'", table.group(1), re.M))
        assert len(frontend) >= 8, frontend

        assert set(KIOSK_ACCEPT_LANGS) == set(VALID_LANGUAGES)
        assert KIOSK_ACCEPT_LANGS == frontend

    def test_the_kiosk_zoom_keeps_the_rest_of_the_profile(self, tmp_path, monkeypatch):
        """The profile survives restarts and Chromium keeps its own state in the
        same file; replacing it would wipe that state on every scale change."""
        prefs = tmp_path / "Default" / "Preferences"
        prefs.parent.mkdir()
        prefs.write_text(json.dumps({"browser": {"window": 1}, "partition": {"per_host_zoom_levels": {}}}))
        zoom = _load_kiosk_zoom()
        monkeypatch.setattr(zoom, "PREFERENCES", str(prefs))
        monkeypatch.setenv("MILO_UI_SCALE", "1.1")

        zoom.main()

        stored = json.loads(prefs.read_text())
        assert stored["browser"] == {"window": 1}
        assert stored["partition"]["per_host_zoom_levels"] == {}
        assert 1.2 ** _stored_level(tmp_path) == pytest.approx(1.1)

    @pytest.fixture(autouse=True)
    def _no_settle(self, monkeypatch):
        monkeypatch.setattr("backend.hardware.screen.KIOSK_RESTART_SETTLE_S", 0)

    async def test_an_enabled_kiosk_is_restarted_even_while_still_restarting(self, controller):
        """A second change made while the first restart is under way must still
        restart it — probing `active` then answered no and dropped the change."""
        controller.systemd_manager.is_enabled = AsyncMock(return_value=True)
        controller.systemd_manager.probe_active = AsyncMock(return_value=False)

        await controller.restart_kiosk()

        controller.systemd_manager.restart.assert_awaited_once_with("milo-kiosk.service")

    async def test_a_disabled_kiosk_is_not_started(self, controller):
        """A unit set up with no screen has the kiosk disabled; a restart would
        start it."""
        controller.systemd_manager.is_enabled = AsyncMock(return_value=False)

        await controller.restart_kiosk()

        controller.systemd_manager.restart.assert_not_awaited()

    async def test_the_kiosk_brought_up_takes_the_screen_settings_once(self, controller):
        controller.systemd_manager.is_enabled = AsyncMock(return_value=True)
        controller.systemd_manager.restart = AsyncMock(return_value=True)

        await controller.restart_kiosk(reopen_screen_settings=True)

        assert controller.take_reopen_screen_settings() is True
        assert controller.take_reopen_screen_settings() is False

    async def test_a_restart_that_failed_leaves_nothing_to_reopen(self, controller):
        """The old kiosk is still up; reopening the settings on its next boot,
        hours later, would answer a change nobody remembers."""
        controller.systemd_manager.is_enabled = AsyncMock(return_value=True)
        controller.systemd_manager.restart = AsyncMock(return_value=False)

        await controller.restart_kiosk(reopen_screen_settings=True)

        assert controller.take_reopen_screen_settings() is False

    async def test_a_burst_of_scale_changes_restarts_the_kiosk_once(self, controller):
        """Each click restarting on its own queued the restarts past the 12.5 s
        control timeout ("Erreur système"), and stopped a cage still starting,
        which then held the screen black until systemd's 90 s SIGKILL."""
        controller.systemd_manager.is_enabled = AsyncMock(return_value=True)
        controller.systemd_manager.restart = AsyncMock(return_value=True)

        await asyncio.gather(*(controller.restart_kiosk() for _ in range(5)))

        controller.systemd_manager.restart.assert_awaited_once_with("milo-kiosk.service")

    async def test_a_kiosk_change_among_a_burst_still_reopens_the_settings(self, controller):
        """The last click may come from a remote browser; the kiosk that asked
        earlier in the burst must still come back on its Screen settings."""
        controller.systemd_manager.is_enabled = AsyncMock(return_value=True)
        controller.systemd_manager.restart = AsyncMock(return_value=True)

        await asyncio.gather(
            controller.restart_kiosk(reopen_screen_settings=True),
            controller.restart_kiosk(reopen_screen_settings=False),
        )

        assert controller.take_reopen_screen_settings() is True

    async def test_a_change_during_a_restart_restarts_again_after_it(self, controller):
        """The restart under way read the previous kiosk.env; the new value
        needs one more, and never two restarts of the unit at once."""
        controller.systemd_manager.is_enabled = AsyncMock(return_value=True)
        in_flight = 0
        overlapped = False
        first_started = asyncio.Event()
        release_first = asyncio.Event()

        async def restart(unit):
            nonlocal in_flight, overlapped
            in_flight += 1
            overlapped |= in_flight > 1
            if not first_started.is_set():
                first_started.set()
                await release_first.wait()
            in_flight -= 1
            return True

        controller.systemd_manager.restart = AsyncMock(side_effect=restart)

        first = asyncio.create_task(controller.restart_kiosk())
        await first_started.wait()
        second = asyncio.create_task(controller.restart_kiosk())
        await asyncio.sleep(0)
        release_first.set()
        await asyncio.gather(first, second)

        assert controller.systemd_manager.restart.await_count == 2
        assert not overlapped

    async def test_a_remote_change_after_a_kiosk_one_keeps_its_reopen(self, controller):
        """The kiosk the first restart brought up has not asked yet; the
        restart a remote browser's change triggers must not take its answer."""
        controller.systemd_manager.is_enabled = AsyncMock(return_value=True)
        controller.systemd_manager.restart = AsyncMock(return_value=True)

        await controller.restart_kiosk(reopen_screen_settings=True)
        await controller.restart_kiosk(reopen_screen_settings=False)

        assert controller.take_reopen_screen_settings() is True

    def test_a_profile_that_cannot_be_written_still_lets_the_kiosk_start(
        self, tmp_path, monkeypatch
    ):
        """ExecStartPre failing fails the unit: no Chromium, a blank panel."""
        blocker = tmp_path / "not-a-dir"
        blocker.write_text("")
        zoom = _load_kiosk_zoom()
        monkeypatch.setattr(zoom, "PREFERENCES", str(blocker / "Default" / "Preferences"))
        monkeypatch.setenv("MILO_UI_SCALE", "1.2")

        assert zoom.main() == 0
