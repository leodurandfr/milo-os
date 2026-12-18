# backend/tests/test_ir_remote.py
"""
Unit tests for the IR remote controller scancode parser and config persistence.

Hardware interaction (evdev async_read_loop, kernel keymap reload) is covered
by Pi-only smoke tests in Phase 6; here we exercise the pure-Python decoder
and the controller's config lifecycle without touching real devices.
"""
import asyncio
import errno
import logging
from types import SimpleNamespace

import evdev
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from backend.core.models.audio_state import AudioSource
from backend.core.models.ws_events import IrRemoteStatusChanged
from backend.core.settings import SettingsService, SettingsWriteError
from backend.hardware.ir_remote import (
    GPIO_IR_DEVICE_NAME,
    MENU_CLICK_WINDOW,
    IrRemoteController,
    UnsupportedRemoteError,
    _find_gpio_ir_device,
    parse_apple_scancode,
)
from backend.hardware.keymap_writer import APPLE_MANUFACTURER


class TestParseAppleScancode:
    """Phase 1 confirmed layout: 0x87EE | device_id | command."""

    def test_decodes_phase_1_reference_remote(self):
        # Phase 1 capture: Center button on device_id 0x8D → 0x04
        scancode = (APPLE_MANUFACTURER << 16) | (0x8D << 8) | 0x04
        command, device_id = parse_apple_scancode(scancode)
        assert command == 0x04
        assert device_id == 0x8D

    def test_decodes_volume_up_with_parity(self):
        # KEY_VOLUMEUP parity-1 form
        scancode = (APPLE_MANUFACTURER << 16) | (0x8D << 8) | 0x0B
        command, device_id = parse_apple_scancode(scancode)
        assert command == 0x0B
        assert device_id == 0x8D

    def test_rejects_non_apple_scancode(self):
        # NEC-style scancode without the Apple manufacturer prefix
        scancode = (0x77E1 << 16) | (0x8D << 8) | 0x04
        with pytest.raises(UnsupportedRemoteError):
            parse_apple_scancode(scancode)

    def test_handles_device_id_zero(self):
        """Factory-fresh Apple Remotes report device_id = 0x00."""
        scancode = (APPLE_MANUFACTURER << 16) | (0x00 << 8) | 0x04
        command, device_id = parse_apple_scancode(scancode)
        assert command == 0x04
        assert device_id == 0x00


# What settings.json holds for the receiver when nothing was ever paired.
UNPAIRED = SettingsService().defaults["hardware"]["ir_remote"]


class TestControllerConfig:
    """Config load/persist lifecycle."""

    @pytest.fixture
    def controller(self):
        volume_service = MagicMock()
        state_machine = MagicMock()
        state_machine.broadcast = AsyncMock()
        settings_service = MagicMock()
        settings_service.get_setting = AsyncMock(return_value=None)
        settings_service.set_setting_strict = AsyncMock()
        screen_controller = MagicMock()
        screen_controller.force_sleep = AsyncMock()
        return IrRemoteController(
            volume_service, state_machine, settings_service, screen_controller
        )

    @pytest.mark.asyncio
    async def test_unconfigured_settings_yield_idle_state(self, controller):
        controller.settings_service.get_setting.return_value = UNPAIRED
        await controller._load_config_from_settings()
        assert controller.enabled is False
        assert controller.paired is False
        assert controller.device_id is None

    @pytest.mark.asyncio
    async def test_paired_settings_restore_device_id(self, controller):
        controller.settings_service.get_setting.return_value = {
            "enabled": True,
            "device_id": 0x8D,
            "paired_at": 1700000000.0,
        }
        await controller._load_config_from_settings()
        assert controller.enabled is True
        assert controller.paired is True
        assert controller.device_id == 0x8D
        assert controller.paired_at == 1700000000.0

    def test_get_status_shape(self, controller):
        status = controller.get_status()
        for key in (
            "available", "enabled", "paired", "device_id",
            "paired_at", "listening", "pairing_in_progress",
        ):
            assert key in status

    @pytest.mark.asyncio
    async def test_cancel_pairing_when_idle_returns_false(self, controller):
        cancelled = await controller.cancel_pairing()
        assert cancelled is False

    @pytest.mark.asyncio
    async def test_update_config_disabled_when_paired_stops_listener(self, controller):
        # Mark as paired so the controller would otherwise start listening
        controller.paired = True
        controller.enabled = True
        controller._stop_runtime_listener = AsyncMock()
        controller._start_runtime_listener = AsyncMock()

        await controller.update_config({"enabled": False})

        assert controller.enabled is False
        controller._stop_runtime_listener.assert_awaited()
        controller._start_runtime_listener.assert_not_called()
        controller.settings_service.set_setting_strict.assert_awaited()


def _menu_controller(dock_apps, active_source):
    """Build a controller wired with a dock-order + active-source fixture."""
    volume_service = MagicMock()
    state_machine = MagicMock()
    state_machine.broadcast = AsyncMock()
    state_machine.transition_to_source = AsyncMock()
    state_machine.system_state.active_source = active_source
    settings_service = MagicMock()
    settings_service.get_setting = AsyncMock(
        return_value={"enabled_apps": dock_apps}
    )
    settings_service.set_setting_strict = AsyncMock()
    screen_controller = MagicMock()
    screen_controller.force_sleep = AsyncMock()
    return IrRemoteController(
        volume_service, state_machine, settings_service, screen_controller
    )


class TestNextAudioSourceInDockOrder:
    """`_next_audio_source_in_dock_order()` cycle resolution."""

    @pytest.mark.asyncio
    async def test_returns_first_audio_app_when_source_is_none(self):
        controller = _menu_controller(
            ["spotify", "radio", "settings"], AudioSource.NONE
        )
        result = await controller._next_audio_source_in_dock_order()
        assert result == AudioSource.SPOTIFY

    @pytest.mark.asyncio
    async def test_skips_non_audio_dock_apps(self):
        controller = _menu_controller(
            ["equalizer", "spotify", "settings", "radio"], AudioSource.SPOTIFY
        )
        result = await controller._next_audio_source_in_dock_order()
        assert result == AudioSource.RADIO

    @pytest.mark.asyncio
    async def test_wraps_around_to_first(self):
        controller = _menu_controller(
            ["spotify", "radio", "podcast"], AudioSource.PODCAST
        )
        result = await controller._next_audio_source_in_dock_order()
        assert result == AudioSource.SPOTIFY

    @pytest.mark.asyncio
    async def test_falls_back_to_first_when_active_source_missing_from_dock(self):
        controller = _menu_controller(["radio", "podcast"], AudioSource.SPOTIFY)
        result = await controller._next_audio_source_in_dock_order()
        assert result == AudioSource.RADIO

    @pytest.mark.asyncio
    async def test_returns_none_when_dock_has_no_audio_apps(self):
        controller = _menu_controller(
            ["equalizer", "multiroom", "settings"], AudioSource.NONE
        )
        result = await controller._next_audio_source_in_dock_order()
        assert result is None


class TestMenuClickResolver:
    """`_register_menu_click()` + `_resolve_menu_clicks()` integration."""

    @pytest.mark.asyncio
    async def test_single_click_cycles_to_next_source(self):
        controller = _menu_controller(
            ["spotify", "radio", "podcast"], AudioSource.SPOTIFY
        )
        controller._register_menu_click()
        controller._menu_pressed = False  # simulate release
        await asyncio.sleep(MENU_CLICK_WINDOW + 0.1)
        controller.state_machine.transition_to_source.assert_awaited_once_with(
            AudioSource.RADIO
        )

    @pytest.mark.asyncio
    async def test_double_click_transitions_to_none(self):
        controller = _menu_controller(
            ["spotify", "radio"], AudioSource.SPOTIFY
        )
        controller._register_menu_click()
        controller._menu_pressed = False
        controller._register_menu_click()
        controller._menu_pressed = False
        await asyncio.sleep(MENU_CLICK_WINDOW + 0.1)
        controller.state_machine.transition_to_source.assert_awaited_once_with(
            AudioSource.NONE
        )

    @pytest.mark.asyncio
    async def test_three_clicks_still_transitions_to_none(self):
        controller = _menu_controller(
            ["spotify", "radio"], AudioSource.SPOTIFY
        )
        for _ in range(3):
            controller._register_menu_click()
            controller._menu_pressed = False
        await asyncio.sleep(MENU_CLICK_WINDOW + 0.1)
        controller.state_machine.transition_to_source.assert_awaited_once_with(
            AudioSource.NONE
        )

    @pytest.mark.asyncio
    async def test_single_click_from_none_activates_first_dock_source(self):
        controller = _menu_controller(
            ["bluetooth", "radio", "spotify"], AudioSource.NONE
        )
        controller._register_menu_click()
        controller._menu_pressed = False
        await asyncio.sleep(MENU_CLICK_WINDOW + 0.1)
        controller.state_machine.transition_to_source.assert_awaited_once_with(
            AudioSource.BLUETOOTH
        )

    @pytest.mark.asyncio
    async def test_single_click_noop_when_no_audio_apps_in_dock(self):
        controller = _menu_controller(["settings"], AudioSource.NONE)
        controller._register_menu_click()
        controller._menu_pressed = False
        await asyncio.sleep(MENU_CLICK_WINDOW + 0.1)
        controller.state_machine.transition_to_source.assert_not_called()

    @pytest.mark.asyncio
    async def test_cancel_menu_click_timer_drops_pending_resolution(self):
        controller = _menu_controller(["spotify"], AudioSource.NONE)
        controller._register_menu_click()
        controller._cancel_menu_click_timer()
        await asyncio.sleep(MENU_CLICK_WINDOW + 0.1)
        controller.state_machine.transition_to_source.assert_not_called()
        controller.screen_controller.force_sleep.assert_not_called()
        assert controller._menu_click_count == 0
        assert controller._menu_click_timer is None
        assert controller._menu_pressed is False


class TestMenuHold:
    """Hold detection: MENU still pressed at T+MENU_CLICK_WINDOW → screen sleep."""

    @pytest.mark.asyncio
    async def test_hold_fires_screen_sleep(self):
        controller = _menu_controller(
            ["spotify", "radio"], AudioSource.SPOTIFY
        )
        controller._register_menu_click()
        # Button stays pressed — simulate by NOT clearing _menu_pressed.
        await asyncio.sleep(MENU_CLICK_WINDOW + 0.1)
        controller.screen_controller.force_sleep.assert_awaited_once()
        controller.state_machine.transition_to_source.assert_awaited_once_with(
            AudioSource.NONE
        )

    @pytest.mark.asyncio
    async def test_a_hold_puts_the_screen_to_sleep_without_lighting_it(self):
        controller = _menu_controller(["spotify", "radio"], AudioSource.SPOTIFY)
        controller._register_menu_click()
        await asyncio.sleep(MENU_CLICK_WINDOW + 0.1)
        controller.screen_controller.force_sleep.assert_awaited_once()
        controller.screen_controller.on_local_control.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("taps", [1, 2])
    async def test_a_tap_lights_the_screen(self, taps):
        """A tap switches the source (or to none): the screen lights to show
        where the unit went, as for any other key."""
        controller = _menu_controller(["spotify", "radio"], AudioSource.SPOTIFY)
        for _ in range(taps):
            controller._register_menu_click()
            controller._menu_pressed = False
        await asyncio.sleep(MENU_CLICK_WINDOW + 0.1)
        controller.screen_controller.on_local_control.assert_called_once_with()
        controller.screen_controller.force_sleep.assert_not_called()

    @pytest.mark.asyncio
    async def test_release_before_window_fires_cycle_not_sleep(self):
        controller = _menu_controller(
            ["spotify", "radio"], AudioSource.SPOTIFY
        )
        controller._register_menu_click()
        # Release the button promptly (well within the click window).
        controller._menu_pressed = False
        await asyncio.sleep(MENU_CLICK_WINDOW + 0.1)
        controller.screen_controller.force_sleep.assert_not_called()
        controller.state_machine.transition_to_source.assert_awaited_once_with(
            AudioSource.RADIO
        )

    @pytest.mark.asyncio
    async def test_hold_overrides_accumulated_clicks(self):
        """Two quick taps then a hold of the third press → hold wins."""
        controller = _menu_controller(
            ["spotify", "radio"], AudioSource.SPOTIFY
        )
        # Tap, release, tap, release, tap and HOLD
        controller._register_menu_click()
        controller._menu_pressed = False
        controller._register_menu_click()
        controller._menu_pressed = False
        controller._register_menu_click()
        # Last press still held at resolution
        await asyncio.sleep(MENU_CLICK_WINDOW + 0.1)
        controller.screen_controller.force_sleep.assert_awaited_once()
        controller.state_machine.transition_to_source.assert_awaited_once_with(
            AudioSource.NONE
        )

    @pytest.mark.asyncio
    async def test_hold_resolver_clears_count_not_pressed_flag(self):
        """Resolver clears click bookkeeping but leaves `_menu_pressed` alone.

        The pressed flag is only cleared by the runtime loop when the
        physical value=0 (release) arrives. Clearing it inside the resolver
        would race with that release event.
        """
        controller = _menu_controller(["spotify"], AudioSource.NONE)
        controller._register_menu_click()
        await asyncio.sleep(MENU_CLICK_WINDOW + 0.1)
        controller.screen_controller.force_sleep.assert_awaited_once()
        assert controller._menu_click_count == 0
        assert controller._menu_click_timer is None
        assert controller._menu_pressed is True  # cleared by runtime loop, not here




# ============================================================================
# Runtime listener — device discovery, the EV_KEY filter, keycode dispatch
# ============================================================================

def _event(type_, code, value):
    """A minimal stand-in for evdev's InputEvent (only 3 fields are read)."""
    return SimpleNamespace(type=type_, code=code, value=value)


def _fake_input_device(events=(), name=GPIO_IR_DEVICE_NAME):
    """An evdev.InputDevice stand-in that replays `events` then ends the loop.

    Ending the read loop is how the tests get `_runtime_loop` to return: on
    hardware the generator never ends and the task is cancelled instead.
    """
    device = MagicMock()
    device.name = name

    async def _loop():
        for event in events:
            yield event

    device.async_read_loop = _loop
    return device


def _fed_input_device(feed, name=GPIO_IR_DEVICE_NAME):
    """An evdev.InputDevice stand-in the test feeds live through `feed`.

    Its read loop never ends, as the kernel device's does not, so what the
    test puts in arrives while earlier presses are still being acted on.
    """
    device = MagicMock()
    device.name = name

    async def _loop():
        while True:
            yield await feed.get()

    device.async_read_loop = _loop
    return device


async def _drain_volume(controller):
    """Let VolumeAccumulator's processor task apply what it batched.

    It drains synchronously on its first pass, then sleeps BATCH_INTERVAL —
    two of those is enough for every delta these tests queue.
    """
    for _ in range(4):
        await asyncio.sleep(controller._volume.BATCH_INTERVAL)


def _runtime_controller(active_source=AudioSource.SPOTIFY, step_db=2.0):
    """A controller whose volume / playback effects are observable.

    The VolumeAccumulator and PlaybackDispatcher are the controller's real
    collaborators — only the outside world (volume service, source instance)
    is mocked, so an assertion here covers the whole chain from an EV_KEY
    code to the command the source receives.
    """
    volume_service = MagicMock()
    volume_service.volume_config.step_ir_remote_db = step_db
    volume_service.adjust_volume_db = AsyncMock()

    source_instance = MagicMock()
    source_instance.command = AsyncMock(return_value={"success": True})
    source_instance.is_playing = True

    state_machine = MagicMock()
    state_machine.broadcast = AsyncMock()
    state_machine.transition_to_source = AsyncMock()
    state_machine.system_state.active_source = active_source
    state_machine.get_source = MagicMock(return_value=source_instance)

    settings_service = MagicMock()
    settings_service.get_setting = AsyncMock(return_value=None)
    settings_service.set_setting_strict = AsyncMock()
    screen_controller = MagicMock()
    screen_controller.force_sleep = AsyncMock()

    controller = IrRemoteController(
        volume_service, state_machine, settings_service, screen_controller
    )
    controller.source_instance = source_instance
    return controller


class TestFindGpioIrDevice:
    """`_find_gpio_ir_device()` — which /dev/input node the listener opens.

    When this picks the wrong node (or None), every button is dead and the
    only symptom is one WARNING line at startup.
    """

    def test_returns_the_path_of_the_node_named_gpio_ir_recv(self):
        devices = {
            "/dev/input/event0": _fake_input_device(name="vc4-hdmi"),
            "/dev/input/event1": _fake_input_device(name=GPIO_IR_DEVICE_NAME),
        }
        with patch("evdev.list_devices", return_value=list(devices)), \
             patch("evdev.InputDevice", side_effect=lambda p: devices[p]):
            assert _find_gpio_ir_device() == "/dev/input/event1"

    def test_returns_none_when_no_node_carries_the_name(self):
        devices = {
            "/dev/input/event0": _fake_input_device(name="vc4-hdmi"),
            "/dev/input/event1": _fake_input_device(name="pwr_button"),
        }
        with patch("evdev.list_devices", return_value=list(devices)), \
             patch("evdev.InputDevice", side_effect=lambda p: devices[p]):
            assert _find_gpio_ir_device() is None
        # Every node opened during the scan is closed again — the listener
        # reopens the winner by path, so a leaked fd here is a leaked fd.
        for device in devices.values():
            device.close.assert_called_once()

    def test_a_node_that_cannot_be_opened_is_skipped_not_fatal(self):
        """A device removed mid-scan raises OSError; the scan must continue."""
        target = _fake_input_device(name=GPIO_IR_DEVICE_NAME)

        def _open(path):
            if path == "/dev/input/event0":
                raise OSError(19, "No such device")
            return target

        with patch("evdev.list_devices",
                   return_value=["/dev/input/event0", "/dev/input/event1"]), \
             patch("evdev.InputDevice", side_effect=_open):
            assert _find_gpio_ir_device() == "/dev/input/event1"


class TestRuntimeListenerLifecycle:
    """`_start_runtime_listener()` / `_stop_runtime_listener()`."""

    @pytest.mark.asyncio
    async def test_missing_kernel_device_leaves_the_listener_down(self):
        controller = _runtime_controller()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value=None):
            await controller._start_runtime_listener()
        assert controller._runtime_task is None

    @pytest.mark.asyncio
    async def test_a_second_start_does_not_open_a_second_reader(self):
        """Two readers on one evdev fd would double-fire every button."""
        controller = _runtime_controller()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=_fake_input_device()):
            await controller._start_runtime_listener()
            first = controller._runtime_task
            await controller._start_runtime_listener()
            assert controller._runtime_task is first
            await controller._stop_runtime_listener()

    @pytest.mark.asyncio
    async def test_restarting_after_the_reader_ended_leaves_one_transport_worker(self):
        """A reader that ends on its own (OSError) leaves its worker running;
        a second worker beside it would play every transport key twice."""
        controller = _runtime_controller()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=_fake_input_device()):
            await controller._start_runtime_listener()
            assert await _until(controller._runtime_task.done)
            first_worker = controller._transport_task

            await controller._start_runtime_listener()
            try:
                assert first_worker.done()
                assert controller._transport_task is not first_worker
            finally:
                await controller._stop_runtime_listener()

    @pytest.mark.asyncio
    async def test_stop_cancels_the_task_and_clears_it(self):
        controller = _runtime_controller()
        started = asyncio.Event()

        async def _never_ends():
            started.set()
            await asyncio.Event().wait()

        controller._runtime_task = asyncio.create_task(_never_ends())
        await started.wait()

        task = controller._runtime_task
        await controller._stop_runtime_listener()

        assert controller._runtime_task is None
        assert task.cancelled() or task.done()

    @pytest.mark.asyncio
    async def test_an_unopenable_device_is_logged_not_raised(self):
        """The listener runs as a bare task — an escaping OSError is silent."""
        controller = _runtime_controller()
        controller._device_path = "/dev/input/event1"
        with patch("evdev.InputDevice", side_effect=OSError(16, "Device busy")):
            await controller._runtime_loop(asyncio.Queue(maxsize=1))  # must not raise


class TestRuntimeEventFilter:
    """`_runtime_loop()` — which EV_KEY events become actions.

    The kernel keymap already filters by remote; this filter decides key-down
    vs autorepeat vs key-up. Getting it wrong double-fires transport commands
    or strands the MENU hold gesture.
    """

    async def _drive(self, controller, events, until=None):
        """Replay `events` through the listener, then stop it.

        The transport keys run on the listener's worker, so `until` names
        what to wait for before stopping.
        """
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice",
                   return_value=_fake_input_device(events)):
            await controller._start_runtime_listener()
            reader = controller._runtime_task
            try:
                assert await _until(reader.done)
                if until is not None:
                    assert await _until(until)
            finally:
                await controller._stop_runtime_listener()

    @pytest.mark.asyncio
    async def test_a_key_down_on_play_pause_reaches_the_active_source(self):
        controller = _runtime_controller(active_source=AudioSource.SPOTIFY)
        command = controller.source_instance.command
        await self._drive(controller, [
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_PLAYPAUSE, 1),
        ], until=lambda: command.await_count == 1)
        command.assert_awaited_once_with("playpause", {})

    @pytest.mark.asyncio
    async def test_a_volume_key_and_its_autorepeat_each_light_the_screen(self):
        """The remote is aimed from inside the room: the screen lights as for a
        touch, and stays lit while VOL is held."""
        controller = _runtime_controller()
        await self._drive(controller, [
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_VOLUMEUP, 1),
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_VOLUMEUP, 2),
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_VOLUMEUP, 0),
        ])
        assert controller.screen_controller.on_local_control.call_count == 2

    @pytest.mark.asyncio
    async def test_a_menu_press_does_not_light_the_screen_before_it_resolves(self):
        """Held, MENU puts the screen to sleep: a wake on its press would light
        the panel first, and a wake still rising makes force_sleep a no-op."""
        controller = _runtime_controller()
        await self._drive(controller, [
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_HOMEPAGE, 1),
        ])
        controller.screen_controller.on_local_control.assert_not_called()
        controller._cancel_menu_click_timer()

    @pytest.mark.asyncio
    async def test_a_press_the_source_refuses_is_logged_as_the_ir_remotes(self, caplog):
        """The knob, the IR and the BT remote each hold a dispatcher; a refused
        press logged without its device leaves "which button did nothing?"
        unanswered."""
        controller = _runtime_controller(active_source=AudioSource.SPOTIFY)
        command = controller.source_instance.command
        command.return_value = {"success": False, "error": "No active session"}
        await self._drive(controller, [
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_PLAYPAUSE, 1),
        ], until=lambda: command.await_count == 1)

        warnings = [
            r.getMessage() for r in caplog.records
            if r.name == "backend.hardware.playback_dispatch" and r.levelname == "WARNING"
        ]
        assert len(warnings) == 1
        assert "ir_remote" in warnings[0] and "playpause" in warnings[0]

    @pytest.mark.asyncio
    async def test_autorepeat_on_play_pause_is_dropped(self):
        """value=2 is the kernel autorepeat: holding Center must not re-fire.

        NEXT follows the autorepeat as a marker: the worker plays keys in
        order through one slot, so an autorepeat let through runs before it,
        or fills the slot and drops it — either way the list below differs.
        """
        controller = _runtime_controller(active_source=AudioSource.SPOTIFY)
        command = controller.source_instance.command
        feed = asyncio.Queue()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=_fed_input_device(feed)):
            await controller._start_runtime_listener()
            try:
                feed.put_nowait(_event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_PLAYPAUSE, 1))
                assert await _until(lambda: command.await_count == 1)
                feed.put_nowait(_event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_PLAYPAUSE, 2))
                feed.put_nowait(_event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_NEXTSONG, 1))
                assert await _until(lambda: command.await_count >= 2)
            finally:
                await controller._stop_runtime_listener()

        assert [call.args for call in command.await_args_list] == [
            ("playpause", {}), ("next", {}),
        ]

    @pytest.mark.asyncio
    async def test_autorepeat_on_volume_accumulates(self):
        """Hold-to-repeat is the one gesture the volume keys DO accept."""
        controller = _runtime_controller(step_db=2.0)
        await self._drive(controller, [
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_VOLUMEUP, 1),
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_VOLUMEUP, 2),
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_VOLUMEUP, 2),
        ])
        await _drain_volume(controller)
        applied = sum(
            call.args[0]
            for call in controller.volume_service.adjust_volume_db.await_args_list
        )
        assert applied == pytest.approx(6.0)

    @pytest.mark.asyncio
    async def test_key_up_on_menu_clears_the_hold_flag(self):
        """The release event is the ONLY thing that clears `_menu_pressed`."""
        controller = _runtime_controller()
        await self._drive(controller, [
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_HOMEPAGE, 1),
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_HOMEPAGE, 0),
        ])
        assert controller._menu_pressed is False
        assert controller._menu_click_count == 1
        controller._cancel_menu_click_timer()

    @pytest.mark.asyncio
    async def test_key_up_on_another_button_leaves_the_hold_flag_alone(self):
        controller = _runtime_controller()
        await self._drive(controller, [
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_HOMEPAGE, 1),
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_NEXTSONG, 0),
        ])
        assert controller._menu_pressed is True
        controller._cancel_menu_click_timer()

    @pytest.mark.asyncio
    async def test_only_ev_key_events_may_become_actions(self):
        """The same fd carries EV_MSC scancodes and EV_SYN separators too.

        The two events below are synthetic: they carry an EV_KEY code and an
        EV_KEY value under a non-EV_KEY type, which real rc-core never emits.
        That is the point — a realistic EV_MSC/EV_SYN pair sails through even
        with the type guard deleted, so it pins nothing. These collide on
        purpose, so the guard is the only thing standing between them and a
        dispatch.
        """
        controller = _runtime_controller()
        await self._drive(controller, [
            _event(evdev.ecodes.EV_MSC, evdev.ecodes.KEY_PLAYPAUSE, 1),
            _event(evdev.ecodes.EV_SYN, evdev.ecodes.KEY_HOMEPAGE, 1),
        ])
        controller.source_instance.command.assert_not_awaited()
        assert controller._menu_click_count == 0

    @staticmethod
    def _with_a_command_that_hangs(controller):
        """`source.command()` answers only once its handler ends — a podcast
        resume, a START lease or a multiroom reroute can hold it for seconds.
        Returns the event that lets it answer."""
        released = asyncio.Event()

        async def _until_released(*_args):
            await released.wait()

        controller.source_instance.command = AsyncMock(side_effect=_until_released)
        return released

    @pytest.mark.asyncio
    async def test_volume_keys_apply_while_a_transport_command_is_pending(self):
        """A listener that waits for the source stops reading the fd: VOL+
        pressed during a load did nothing, then landed as one +10 dB jump."""
        controller = _runtime_controller(
            active_source=AudioSource.SPOTIFY, step_db=2.0
        )
        released = self._with_a_command_that_hangs(controller)
        feed = asyncio.Queue()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=_fed_input_device(feed)):
            await controller._start_runtime_listener()
            try:
                feed.put_nowait(_event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_PLAYPAUSE, 1))
                assert await _until(
                    lambda: controller.source_instance.command.await_count == 1
                )
                for _ in range(5):
                    feed.put_nowait(_event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_VOLUMEUP, 1))
                    await _drain_volume(controller)

                assert [
                    call.args
                    for call in controller.volume_service.adjust_volume_db.await_args_list
                ] == [(2.0,)] * 5
            finally:
                released.set()
                await controller._stop_runtime_listener()

    @pytest.mark.asyncio
    async def test_menu_hold_during_a_pending_command_reads_as_hold(self):
        """Read late, a press and its release land in the same loop turn, so
        the resolver saw MENU already up and cycled the source instead of
        putting the unit to sleep."""
        controller = _runtime_controller(active_source=AudioSource.SPOTIFY)
        released = self._with_a_command_that_hangs(controller)
        feed = asyncio.Queue()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=_fed_input_device(feed)), \
             patch("backend.hardware.ir_remote.MENU_CLICK_WINDOW", 0.01):
            await controller._start_runtime_listener()
            try:
                feed.put_nowait(_event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_PLAYPAUSE, 1))
                assert await _until(
                    lambda: controller.source_instance.command.await_count == 1
                )
                feed.put_nowait(_event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_HOMEPAGE, 1))
                assert await _until(
                    lambda: controller.screen_controller.force_sleep.await_count == 1
                )
                feed.put_nowait(_event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_HOMEPAGE, 0))
                assert await _until(
                    lambda: controller.state_machine.transition_to_source.await_count == 1
                )

                controller.screen_controller.force_sleep.assert_awaited_once()
                controller.state_machine.transition_to_source.assert_awaited_once_with(
                    AudioSource.NONE
                )
            finally:
                released.set()
                await controller._stop_runtime_listener()


class TestHandleKeycode:
    """`_handle_keycode()` — the code → action map itself.

    Every arm is wrapped in a try/except that only logs, so a wrong attribute
    or a renamed command shows up as a dead button, never as a failure.
    """

    @pytest.mark.asyncio
    async def test_volume_up_accumulates_the_configured_step(self):
        controller = _runtime_controller(step_db=3.5)
        await controller._handle_keycode(evdev.ecodes.KEY_VOLUMEUP)
        await _drain_volume(controller)
        controller.volume_service.adjust_volume_db.assert_awaited_once_with(3.5, display="panel")

    @pytest.mark.asyncio
    async def test_volume_down_accumulates_the_negated_step(self):
        controller = _runtime_controller(step_db=3.5)
        await controller._handle_keycode(evdev.ecodes.KEY_VOLUMEDOWN)
        await _drain_volume(controller)
        controller.volume_service.adjust_volume_db.assert_awaited_once_with(-3.5, display="panel")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("code,direction", [
        ("KEY_NEXTSONG", "next"),
        ("KEY_PREVIOUSSONG", "prev"),
    ])
    async def test_track_buttons_reach_the_active_source(self, code, direction):
        controller = _runtime_controller(active_source=AudioSource.SPOTIFY)
        await controller._handle_keycode(getattr(evdev.ecodes, code))
        controller.source_instance.command.assert_awaited_once_with(direction, {})

    @pytest.mark.asyncio
    async def test_menu_registers_a_click_rather_than_acting_at_once(self):
        controller = _runtime_controller()
        await controller._handle_keycode(evdev.ecodes.KEY_HOMEPAGE)
        assert controller._menu_click_count == 1
        assert controller._menu_pressed is True
        controller.state_machine.transition_to_source.assert_not_called()
        controller._cancel_menu_click_timer()

    @pytest.mark.asyncio
    async def test_an_unmapped_keycode_does_nothing(self):
        controller = _runtime_controller()
        await controller._handle_keycode(evdev.ecodes.KEY_POWER)
        controller.source_instance.command.assert_not_awaited()
        controller.volume_service.adjust_volume_db.assert_not_awaited()
        assert controller._menu_click_count == 0


# ============================================================================
# Pairing — the wizard's whole contract, captured through the real evdev path
# ============================================================================

async def _until(predicate, tries=300):
    """Yield to the loop until `predicate()` holds (or give up).

    The first passes are bare yields, so anything already scheduled resolves
    without a wall-clock cost; the rest tick slowly enough to outlast a
    `call_later(MENU_CLICK_WINDOW)`.
    """
    for attempt in range(tries):
        if predicate():
            return True
        await asyncio.sleep(0 if attempt < 10 else 0.005)
    return False


def _pairing_device(events=(), hold=True):
    """An evdev.InputDevice stand-in for the pairing capture.

    `hold=True` keeps the read loop open after the last event, which is what
    the kernel device does — the capture ends because it found a scancode,
    was cancelled, or timed out, never because the loop ran out.
    """
    device = MagicMock()
    device.name = GPIO_IR_DEVICE_NAME

    async def _loop():
        for event in events:
            yield event
        if hold:
            await asyncio.Event().wait()

    device.async_read_loop = _loop
    return device


def _scan(scancode):
    return _event(evdev.ecodes.EV_MSC, evdev.ecodes.MSC_SCAN, scancode)


APPLE_SCANCODE_8D = (APPLE_MANUFACTURER << 16) | (0x8D << 8) | 0x04


class TestStartPairing:
    """`start_pairing()` — the five statuses the wizard switches on.

    IrRemoteSettings.vue branches on `error` / `success` / `timeout` /
    `unsupported` / `cancelled`; the route turns `error` into HTTP 500 and
    passes the rest through as 200. A status that changes shape strands the
    wizard on its spinner.
    """

    @pytest.mark.asyncio
    async def test_a_second_pairing_is_refused_while_one_is_running(self):
        controller = _runtime_controller()
        controller._pairing_in_progress = True
        with patch("backend.hardware.ir_remote._find_gpio_ir_device") as find:
            result = await controller.start_pairing()
        assert result["status"] == "error"
        # Refused before the device is even looked up — two readers on one fd
        # is the failure this guard exists to prevent.
        find.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_missing_receiver_is_an_error_not_a_timeout(self):
        """No gpio-ir overlay is a wiring fault; making the user wait 15 s for
        a `timeout` would blame the remote instead."""
        controller = _runtime_controller()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value=None):
            result = await controller.start_pairing()
        assert result["status"] == "error"
        assert controller._pairing_in_progress is False

    @pytest.mark.asyncio
    async def test_a_captured_scancode_pairs_enables_and_resumes_listening(self):
        controller = _runtime_controller()
        device = _pairing_device([_scan(APPLE_SCANCODE_8D)])
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=device), \
             patch("backend.hardware.ir_remote.keymap_writer.apply_keymap",
                   new=AsyncMock()) as apply_keymap:
            result = await controller.start_pairing(timeout_seconds=5)

            assert result == {"status": "success", "device_id": 0x8D}
            apply_keymap.assert_awaited_once_with(0x8D)
            assert controller.paired is True
            assert controller.device_id == 0x8D
            assert isinstance(controller.paired_at, float)
            # Auto-enable: the remote must work the moment the wizard closes,
            # without a second trip through the header toggle.
            assert controller.enabled is True
            controller.settings_service.set_setting_strict.assert_awaited_once_with(
                'hardware.ir_remote',
                {'enabled': True, 'device_id': 0x8D,
                 'paired_at': controller.paired_at},
            )
            assert controller._runtime_task is not None
            await controller._stop_runtime_listener()

    @pytest.mark.asyncio
    async def test_a_keymap_that_fails_to_load_leaves_the_controller_unpaired(self):
        """The keymap IS the pairing — the kernel filters by device_id, not
        Python. Recording a pairing the kernel never took would leave a remote
        that looks paired in the UI and does nothing."""
        controller = _runtime_controller()
        device = _pairing_device([_scan(APPLE_SCANCODE_8D)])
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=device), \
             patch("backend.hardware.ir_remote.keymap_writer.apply_keymap",
                   new=AsyncMock(side_effect=RuntimeError("exit 1: no such file"))):
            result = await controller.start_pairing(timeout_seconds=5)

        assert result["status"] == "error"
        assert "exit 1: no such file" in result["message"]
        assert controller.paired is False
        assert controller.device_id is None
        controller.settings_service.set_setting_strict.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_remote_that_is_not_an_apple_remote_is_reported_at_once(self):
        controller = _runtime_controller()
        foreign = (0x77E1 << 16) | (0x8D << 8) | 0x04
        device = _pairing_device([_scan(foreign)])
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=device), \
             patch("backend.hardware.ir_remote.keymap_writer.apply_keymap",
                   new=AsyncMock()) as apply_keymap:
            result = await controller.start_pairing(timeout_seconds=5)

        assert result["status"] == "unsupported"
        apply_keymap.assert_not_awaited()
        assert controller.paired is False

    @pytest.mark.asyncio
    async def test_a_silent_remote_times_out_and_clears_the_pairing_state(self):
        controller = _runtime_controller()
        device = _pairing_device()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=device):
            result = await controller.start_pairing(timeout_seconds=0.05)

        assert result["status"] == "timeout"
        assert controller.paired is False
        assert controller._pairing_in_progress is False
        assert controller._pairing_cancel_event is None
        # The capture holds `_mode_lock` while it reads; a timeout that leaks
        # it deadlocks every later pairing AND the runtime listener.
        assert not controller._mode_lock.locked()

    @pytest.mark.asyncio
    async def test_a_re_pairing_that_times_out_leaves_the_paired_remote_listening(self):
        """The capture pauses the listener of the remote already paired; a
        capture that found nothing must hand it back, or that remote is dead
        until the next reboot while the panel still shows it paired."""
        controller = _runtime_controller()
        controller.enabled, controller.paired, controller.device_id = True, True, 0x10
        device = _pairing_device()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=device):
            await controller._start_runtime_listener()
            result = await controller.start_pairing(timeout_seconds=0.05)

            assert result["status"] == "timeout"
            assert controller.get_status()["listening"] is True
            # Every screen's status chip reads the last broadcast, not the controller.
            last = controller.state_machine.broadcast.await_args.args[0]
            assert last.listening is True
            await controller._stop_runtime_listener()

    @pytest.mark.asyncio
    async def test_a_remote_disabled_during_a_capture_stays_silent_after_it(self):
        """The capture can last tens of seconds; a switch turned off meanwhile
        (another screen, the API) must not be undone by its end — that is a
        remote that works while settings.json says it is disabled."""
        controller = _runtime_controller()
        controller.enabled, controller.paired, controller.device_id = True, True, 0x10
        device = _pairing_device()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=device):
            await controller._start_runtime_listener()
            pairing = asyncio.create_task(controller.start_pairing(timeout_seconds=5))
            assert await _until(lambda: controller._pairing_in_progress)

            await controller.update_config({"enabled": False})
            await controller.cancel_pairing()
            result = await pairing

            assert result["status"] == "cancelled"
            assert controller.get_status()["listening"] is False
            last = controller.state_machine.broadcast.await_args.args[0]
            assert last.listening is False
            await controller._stop_runtime_listener()

    @pytest.mark.asyncio
    async def test_the_wizard_can_cancel_a_capture_in_flight(self):
        controller = _runtime_controller()
        device = _pairing_device()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=device):
            pairing = asyncio.create_task(controller.start_pairing(timeout_seconds=5))
            assert await _until(lambda: controller._pairing_in_progress)

            assert await controller.cancel_pairing() is True
            result = await pairing

        assert result["status"] == "cancelled"
        assert controller.paired is False
        assert controller._pairing_in_progress is False
        assert not controller._mode_lock.locked()

    @pytest.mark.asyncio
    async def test_the_status_is_broadcast_on_both_sides_of_the_capture(self):
        """The wizard's spinner is driven by the WS flag, not by the pending
        HTTP request — it must be raised before the wait and lowered after."""
        controller = _runtime_controller()
        device = _pairing_device()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=device):
            await controller.start_pairing(timeout_seconds=0.05)

        flags = [call.args[0].pairing_in_progress
                 for call in controller.state_machine.broadcast.await_args_list]
        assert flags == [True, False]


class TestCaptureFilter:
    """`_capture_one_scancode()` — which events on the fd are a pairing press."""

    @pytest.mark.asyncio
    async def test_only_msc_scan_events_carry_a_scancode(self):
        """The fd interleaves EV_KEY and EV_SYN with the scancode events; the
        first non-scan event decoded as one would pair a garbage device_id.

        The third event is synthetic — an EV_KEY carrying MSC_SCAN's code and
        a valid Apple scancode as its value, which no real device emits. The
        two guards overlap on every realistic event (an EV_KEY code is never
        MSC_SCAN), so only a collision tells them apart: without the type
        guard this pairs 0x42, the wrong remote.
        """
        controller = _runtime_controller()
        device = _pairing_device([
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.KEY_PLAYPAUSE, 1),
            _event(evdev.ecodes.EV_MSC, evdev.ecodes.MSC_RAW, 0xDEADBEEF),
            _event(evdev.ecodes.EV_KEY, evdev.ecodes.MSC_SCAN,
                   (APPLE_MANUFACTURER << 16) | (0x42 << 8) | 0x04),
            _scan(APPLE_SCANCODE_8D),
        ])
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=device), \
             patch("backend.hardware.ir_remote.keymap_writer.apply_keymap",
                   new=AsyncMock()):
            result = await controller.start_pairing(timeout_seconds=5)
            assert result == {"status": "success", "device_id": 0x8D}
            await controller._stop_runtime_listener()

    @pytest.mark.asyncio
    async def test_a_device_that_cannot_be_opened_is_an_error(self):
        controller = _runtime_controller()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", side_effect=OSError(16, "Device busy")):
            result = await controller.start_pairing(timeout_seconds=5)
        assert result["status"] == "error"
        assert "Device busy" in result["message"]


class TestUpdateConfigEnable:
    """The header master switch — `PATCH /api/ir-remote/config`."""

    @pytest.mark.asyncio
    async def test_enabling_a_paired_remote_starts_the_listener(self):
        controller = _runtime_controller()
        controller.paired = True
        controller.enabled = False
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=_fake_input_device()):
            await controller.update_config({"enabled": True})
            assert controller.enabled is True
            assert controller._runtime_task is not None
            await controller._stop_runtime_listener()
        controller.settings_service.set_setting_strict.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_enabling_an_unpaired_remote_starts_nothing(self):
        controller = _runtime_controller()
        controller.paired = False
        with patch("backend.hardware.ir_remote._find_gpio_ir_device") as find:
            await controller.update_config({"enabled": True})
        assert controller.enabled is True
        assert controller._runtime_task is None
        find.assert_not_called()


class TestUnpair:
    """`unpair()` — the one path that talks to the kernel on the way out."""

    def _paired(self):
        controller = _runtime_controller()
        controller.enabled = True
        controller.paired = True
        controller.device_id = 0x8D
        controller.paired_at = 1700000000.0
        return controller

    @pytest.mark.asyncio
    async def test_forgetting_a_remote_clears_the_pairing_and_persists_it(self):
        controller = self._paired()
        with patch("backend.hardware.ir_remote.keymap_writer.clear_kernel_keymap",
                   new=AsyncMock()) as clear:
            await controller.unpair()

        clear.assert_awaited_once()
        assert controller.paired is False
        assert controller.device_id is None
        assert controller.paired_at is None
        controller.settings_service.set_setting_strict.assert_awaited_once_with(
            'hardware.ir_remote',
            {'enabled': True, 'device_id': None, 'paired_at': None},
        )
        controller.state_machine.broadcast.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_unpairing_does_not_touch_the_master_switch(self):
        """`enabled` is the header toggle, orthogonal to pairing: clearing it
        here would drop the user into the "feature disabled" panel instead of
        the pairing wizard."""
        controller = self._paired()
        with patch("backend.hardware.ir_remote.keymap_writer.clear_kernel_keymap",
                   new=AsyncMock()):
            await controller.unpair()
        assert controller.enabled is True

    @pytest.mark.asyncio
    async def test_a_kernel_that_refuses_the_clear_still_unpairs(self):
        """The helper can fail (no sudoers grant, no /etc/rc_keymaps); the
        settings and the UI state still have to move, or the user is stuck
        with a remote they cannot forget."""
        controller = self._paired()
        with patch("backend.hardware.ir_remote.keymap_writer.clear_kernel_keymap",
                   new=AsyncMock(side_effect=RuntimeError("exit 1"))):
            await controller.unpair()

        assert controller.paired is False
        controller.settings_service.set_setting_strict.assert_awaited_once()


class TestAWriteThatDidNotLand:
    """`settings.json` refused the write (a full card, a read-only remount).

    The controller is real and so is the SettingsService; only the disk under
    it fails. The panel keeps its previous state when the request is refused
    (`Object.assign(prev)`), so a broadcast or a mutated controller would show
    a switch or a pairing the next boot does not find.
    """

    @pytest.fixture
    def disk(self, tmp_path):
        from backend.core.settings import SettingsService

        settings = SettingsService()
        settings.settings_file = str(tmp_path / "settings.json")
        return settings

    def _controller(self, settings):
        controller = _runtime_controller()
        controller.settings_service = settings
        return controller

    @staticmethod
    def _full_disk():
        return patch(
            "backend.core.settings.save_versioned_json",
            side_effect=OSError(errno.ENOSPC, "No space left on device"),
        )

    @pytest.mark.asyncio
    async def test_a_failed_settings_write_fails_the_config_update(self, disk):
        controller = self._controller(disk)
        await controller._load_config_from_settings()

        with self._full_disk(), pytest.raises(SettingsWriteError):
            await controller.update_config({"enabled": True})

        controller.state_machine.broadcast.assert_not_awaited()
        assert controller.get_status()["enabled"] is False
        reloaded = self._controller(disk)
        await reloaded._load_config_from_settings()
        assert reloaded.enabled is False

    @pytest.mark.asyncio
    async def test_a_failed_settings_write_fails_the_pairing_and_restores_the_kernel(
        self, disk
    ):
        """The new keymap loads before the write, and /etc/rc_keymaps is
        reloaded at boot: left in place, the next boot answers remote 0x8D
        while settings.json and the panel name 0x10, and until then the
        listener the capture paused stays down. Both are put back."""
        await disk.set_setting_strict(
            "hardware.ir_remote",
            {"enabled": True, "device_id": 0x10, "paired_at": 1700000000.0},
        )
        controller = self._controller(disk)
        await controller._load_config_from_settings()
        # Every open of the receiver: the capture finds the scancode, the
        # runtime reader ignores it (EV_MSC) and keeps reading.
        device = _pairing_device([_scan(APPLE_SCANCODE_8D)])

        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=device), \
             patch("backend.hardware.ir_remote.keymap_writer.apply_keymap",
                   new=AsyncMock()) as apply_keymap:
            await controller._start_runtime_listener()
            with self._full_disk(), pytest.raises(SettingsWriteError):
                await controller.start_pairing(timeout_seconds=5)

            assert [c.args[0] for c in apply_keymap.await_args_list] == [0x8D, 0x10]
            assert controller.get_status()["listening"] is True
            await controller._stop_runtime_listener()

        assert controller.device_id == 0x10
        assert controller.paired_at == 1700000000.0
        reloaded = self._controller(disk)
        await reloaded._load_config_from_settings()
        assert reloaded.device_id == 0x10

    @pytest.mark.asyncio
    async def test_a_first_pairing_refused_by_settings_clears_the_kernel_keymap(self, disk):
        """Nothing was paired: the keymap that loaded must not survive as one
        the kernel recognizes behind an unpaired panel."""
        controller = self._controller(disk)
        await controller._load_config_from_settings()
        device = _pairing_device([_scan(APPLE_SCANCODE_8D)])

        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=device), \
             patch("backend.hardware.ir_remote.keymap_writer.apply_keymap",
                   new=AsyncMock()), \
             patch("backend.hardware.ir_remote.keymap_writer.clear_kernel_keymap",
                   new=AsyncMock()) as clear, \
             self._full_disk(), pytest.raises(SettingsWriteError):
            await controller.start_pairing(timeout_seconds=5)

        clear.assert_awaited_once_with()
        assert controller.paired is False
        assert controller._runtime_task is None

    @pytest.mark.asyncio
    async def test_a_failed_settings_write_keeps_the_pairing_it_was_to_forget(self, disk):
        """The kernel keymap is cleared after the write, so a refused unpair
        leaves the remote working exactly as the next boot will find it."""
        await disk.set_setting_strict(
            "hardware.ir_remote",
            {"enabled": True, "device_id": 0x8D, "paired_at": 1700000000.0},
        )
        controller = self._controller(disk)
        await controller._load_config_from_settings()

        with patch("backend.hardware.ir_remote.keymap_writer.clear_kernel_keymap",
                   new=AsyncMock()) as clear, \
             self._full_disk(), pytest.raises(SettingsWriteError):
            await controller.unpair()

        clear.assert_not_awaited()
        assert controller.paired is True
        controller.state_machine.broadcast.assert_not_awaited()


class TestLifecycle:
    """`initialize()` / `cleanup()` — the boot and teardown ends.

    Neither is executed by anything else in the suite: `cleanup` was red for
    one reason only, an AST guardrail reading its source for `_bg.cancel_all()`.
    """

    @pytest.mark.asyncio
    async def test_a_paired_and_enabled_remote_starts_listening_at_boot(self):
        controller = _runtime_controller()
        controller.settings_service.get_setting.return_value = {
            "enabled": True, "device_id": 0x8D, "paired_at": 1700000000.0,
        }
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=_fake_input_device()):
            assert await controller.initialize() is True
            assert controller._runtime_task is not None
            await controller._stop_runtime_listener()

    @pytest.mark.asyncio
    async def test_an_unpaired_remote_boots_idle(self):
        controller = _runtime_controller()
        controller.settings_service.get_setting.return_value = {**UNPAIRED, "enabled": True}
        with patch("backend.hardware.ir_remote._find_gpio_ir_device") as find:
            assert await controller.initialize() is True
        assert controller._runtime_task is None
        find.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_host_without_evdev_boots_without_reading_settings(self):
        """IR is opt-in hardware: on a dev host the import fails and this must
        fail open, before it touches anything else."""
        controller = _runtime_controller()
        with patch("backend.hardware.ir_remote.EVDEV_AVAILABLE", False):
            assert await controller.initialize() is True
        controller.settings_service.get_setting.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_teardown_drops_a_resolution_already_in_flight(self):
        """A MENU hold resolves in two steps — screen sleep, then the source
        transition. Tearing down between them must not transition on the way
        out: the backend is stopping, and the transition stops systemd units.
        """
        async def _never_returns():
            await asyncio.Event().wait()

        controller = _runtime_controller()
        controller.screen_controller.force_sleep = AsyncMock(
            side_effect=_never_returns
        )
        controller._register_menu_click()  # held: `_menu_pressed` stays True
        assert await _until(
            lambda: controller.screen_controller.force_sleep.await_count == 1
        )

        await controller.cleanup()

        controller.state_machine.transition_to_source.assert_not_called()
        assert controller._menu_click_timer is None
        assert controller._menu_click_count == 0
        assert controller._menu_pressed is False

    @pytest.mark.asyncio
    async def test_teardown_stops_the_runtime_listener(self):
        controller = _runtime_controller()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice",
                   return_value=_pairing_device()):
            await controller._start_runtime_listener()
            task = controller._runtime_task
            worker = controller._transport_task
            assert task is not None
            assert worker is not None

            await controller.cleanup()

        assert controller._runtime_task is None
        assert task.done()
        assert controller._transport_task is None
        assert worker.done()


class TestTheRuntimeLoopEndsQuietly:
    """The three exits of `_runtime_loop` that were at 0 %.

    It runs as a bare task nobody watches, so how it ends is the whole story:
    an escaping exception is a silent crash, and — because nothing restarts
    this loop — a receiver that stops reading leaves every button dead until
    the setting is toggled or the unit reboots. That is a *constat*, not a
    change: the gpio_ir_recv node is created by the overlay at boot and does
    not come and go. What is pinned here is that the exit is reported, closes
    the device, and does not take the process with it.
    """

    def _controller_reading(self, error):
        controller = _runtime_controller()
        controller._device_path = "/dev/input/event1"
        device = MagicMock()
        device.name = GPIO_IR_DEVICE_NAME

        async def _loop():
            raise error
            yield  # pragma: no cover - makes this an async generator

        device.async_read_loop = _loop
        return controller, device

    @pytest.mark.asyncio
    async def test_a_receiver_that_stops_reading_is_reported_at_warning(self, caplog):
        """OSError is the device going away — expected enough not to be an
        ERROR, loud enough that `journalctl -u milo-backend` can explain a
        remote that stopped working."""
        controller, device = self._controller_reading(OSError(19, "No such device"))

        with caplog.at_level(logging.WARNING), \
                patch("evdev.InputDevice", return_value=device):
            await controller._runtime_loop(asyncio.Queue(maxsize=1))

        assert "IR device read failed" in caplog.text
        device.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_any_other_fault_is_reported_at_error(self, caplog):
        controller, device = self._controller_reading(RuntimeError("evdev bug"))

        with caplog.at_level(logging.ERROR), \
                patch("evdev.InputDevice", return_value=device):
            await controller._runtime_loop(asyncio.Queue(maxsize=1))

        assert "IR runtime loop error" in caplog.text
        device.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_a_cancelled_loop_stays_cancelled_and_closes_the_device(self):
        """Teardown cancels this task. Swallowing the cancellation would hold
        the evdev fd open, and the pairing wizard needs it under `_mode_lock`."""
        controller, device = self._controller_reading(asyncio.CancelledError())

        with patch("evdev.InputDevice", return_value=device), \
                pytest.raises(asyncio.CancelledError):
            await controller._runtime_loop(asyncio.Queue(maxsize=1))

        device.close.assert_called_once()


class TestADeadListenerIsAnnounced:
    """A reader that is not running must say so on the wire.

    `listening` is derived from the reader task, so it turns False the moment
    the task ends — but nothing else moves, and the settings panel kept a
    green "Paired" over a remote whose every button was dead. What is pinned
    is the last status the panel was sent, built by `get_status()`.
    """

    def _paired(self):
        controller = _runtime_controller()
        controller.enabled = True
        controller.paired = True
        controller.device_id = 0x8D
        return controller

    def _last_status(self, controller):
        event = controller.state_machine.broadcast.await_args.args[0]
        assert isinstance(event, IrRemoteStatusChanged)
        return event

    @staticmethod
    def _failing_device(error):
        device = MagicMock()
        device.name = GPIO_IR_DEVICE_NAME

        async def _loop():
            raise error
            yield  # pragma: no cover - makes this an async generator

        device.async_read_loop = _loop
        return device

    @pytest.mark.asyncio
    @pytest.mark.parametrize("read_error", [
        pytest.param(OSError(19, "No such device"), id="read-oserror"),
        pytest.param(RuntimeError("evdev bug"), id="read-fault"),
        pytest.param(None, id="open-fails"),
    ])
    async def test_a_runtime_loop_that_dies_announces_it_is_not_listening(
        self, read_error
    ):
        controller = self._paired()
        if read_error is None:
            input_device = patch(
                "evdev.InputDevice", side_effect=OSError(16, "Device busy")
            )
        else:
            input_device = patch(
                "evdev.InputDevice", return_value=self._failing_device(read_error)
            )
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), input_device:
            await controller._start_runtime_listener()
            reader = controller._runtime_task
            worker = controller._transport_task
            assert await _until(reader.done)
            assert await _until(
                lambda: controller.state_machine.broadcast.await_count >= 1
            )
            await controller._bg.cancel_all()

        status = self._last_status(controller)
        assert status.listening is False
        assert status.enabled is True
        assert status.paired is True
        # The worker would otherwise sit on a queue nothing feeds any more.
        assert await _until(worker.done)

    @pytest.mark.asyncio
    async def test_a_receiver_missing_at_boot_announces_it_is_not_listening(self):
        controller = _runtime_controller()
        controller.settings_service.get_setting.return_value = {
            "enabled": True, "device_id": 0x8D, "paired_at": 1700000000.0,
        }
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value=None):
            await controller.initialize()
            assert await _until(
                lambda: controller.state_machine.broadcast.await_count >= 1
            )
            await controller._bg.cancel_all()

        status = self._last_status(controller)
        assert status.listening is False
        assert status.paired is True

    @pytest.mark.asyncio
    async def test_a_deliberate_stop_broadcasts_nothing_extra(self):
        """Stopping is the caller's own state change, which it broadcasts
        itself; a second "listener down" would race the one it sends."""
        controller = self._paired()
        with patch("backend.hardware.ir_remote._find_gpio_ir_device",
                   return_value="/dev/input/event1"), \
             patch("evdev.InputDevice", return_value=_pairing_device()):
            await controller._start_runtime_listener()
            reader = controller._runtime_task
            await controller._stop_runtime_listener()
            assert reader.done()
            # Every pass a spawned broadcast would need to land.
            for _ in range(10):
                await asyncio.sleep(0)

        controller.state_machine.broadcast.assert_not_awaited()


class TestAKeycodeHandlerThatRaises:
    @pytest.mark.asyncio
    async def test_a_failing_action_does_not_end_the_read_loop(self, caplog):
        """`_handle_keycode` is called straight from the read loop; letting an
        exception out ends the loop and kills every button, not just the one
        pressed."""
        controller = _runtime_controller()
        controller.volume_service.volume_config = None  # attribute access raises

        with caplog.at_level(logging.ERROR):
            await controller._handle_keycode(evdev.ecodes.KEY_VOLUMEUP)

        assert "Error handling IR keycode" in caplog.text


class TestAMenuResolutionThatRaises:
    @pytest.mark.asyncio
    async def test_a_failing_source_transition_is_logged_not_raised(self, caplog):
        """The resolver runs from a timer into the BackgroundTaskSet; an
        exception there surfaces as a task-set error rather than as the dead
        MENU button it actually is."""
        controller = _runtime_controller()
        controller.state_machine.transition_to_source = AsyncMock(
            side_effect=RuntimeError("state machine gone")
        )
        controller._menu_click_count = 2
        controller._menu_pressed = False

        with caplog.at_level(logging.ERROR):
            await controller._resolve_menu_clicks()

        assert "Error resolving MENU clicks" in caplog.text


class TestPairingOnAHostWithoutEvdev:
    @pytest.mark.asyncio
    async def test_the_wizard_is_told_rather_than_left_waiting(self, monkeypatch):
        """Off-Pi there is no receiver at all. Falling through would park the
        wizard on its capture timeout instead of saying why."""
        import backend.hardware.ir_remote as ir_module

        monkeypatch.setattr(ir_module, "EVDEV_AVAILABLE", False)
        controller = _runtime_controller()

        assert await controller.start_pairing() == {
            "status": "error", "message": "evdev not available",
        }
        assert controller._pairing_in_progress is False
