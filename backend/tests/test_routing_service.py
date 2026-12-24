# backend/tests/test_routing_service.py
"""
Unit tests for AudioRoutingService

`set_multiroom_enabled` is driven through its real `_apply_transition` and
`_post_transition_setup_best_effort`: the collaborators those two reach —
systemd, snapcast, the volume service, the state machine — are already mocked
by the fixtures, so a failure is injected at the collaborator that would fail
on a unit rather than by replacing the phase wholesale. Replacing the phase
also replaces the ordering these tests exist to pin, and it hid the
`multiroom_ready` broadcast from the whole suite.

`RoutingEnv.regenerate` stays patched in every one of them, without exception:
it writes /var/lib/milo/routing.env and sets os.environ["MILO_MODE"], and this
dev host IS the appliance. A test that let it run would flip the live unit's
audio routing.
"""
import asyncio
import contextlib

import pytest
from unittest.mock import Mock, AsyncMock, patch
from backend.core.equalizer.service import CamillaDSPService
from backend.core.multiroom import AudioRoutingService
from backend.core.multiroom.snapcast import SnapcastService
from backend.core.models.audio_state import AudioSource
from backend.core.settings import SettingsWriteError
from backend.core.state import AudioStateMachine
from backend.tests.conftest import events_of


class _CamillaStub:
    """Lightweight stub for CamillaDSPService used in routing tests.

    Mimics the effects_enabled property + set_effects_enabled cache writer
    surface that AudioRoutingService talks to.
    """

    def __init__(self, enabled: bool = False):
        self._effects_enabled = enabled
        self.bypass_effects = AsyncMock(return_value=True)
        self.restore_effects = AsyncMock(return_value=True)
        self.set_gain = AsyncMock(return_value=True)
        self.set_crossover_filter = AsyncMock(return_value=True)
        self.set_lowpass_filter = AsyncMock(return_value=True)

    @property
    def effects_enabled(self) -> bool:
        return self._effects_enabled

    def set_effects_enabled(self, value: bool) -> None:
        self._effects_enabled = bool(value)


def _wired_filters(graph: dict) -> set:
    """Every filter name the graph defines or runs in a Filter step."""
    steps = [s for s in graph["pipeline"] if s.get("type") == "Filter"]
    return set(graph["filters"]) | {n for s in steps for n in s.get("names", [])}


def _seed_multiroom(mock_settings_service, value: bool) -> None:
    """Set the persisted multiroom flag in the mock settings storage.

    AudioRoutingService.multiroom_enabled reads from
    ``settings_service.get_setting_sync('routing.multiroom_enabled')`` since
    Phase 3 (no in-memory cache). Tests that previously mutated
    ``routing_service._multiroom_enabled`` now seed the storage instead.
    """
    mock_settings_service._storage['routing.multiroom_enabled'] = value


class TestAudioRoutingService:
    """Tests for the audio routing service"""

    @pytest.fixture
    def mock_systemd_manager(self):
        """Mock of SystemdServiceManager"""
        with patch('backend.core.multiroom.routing.SystemdServiceManager') as mock:
            manager = Mock()
            manager.is_active = AsyncMock(return_value=False)
            manager.unit_state = AsyncMock(return_value=("active", "success"))
            manager.start = AsyncMock(return_value=True)
            manager.stop = AsyncMock(return_value=True)
            manager.restart = AsyncMock(return_value=True)
            mock.return_value = manager
            yield manager

    @pytest.fixture
    def routing_service(self, mock_settings_service, mock_systemd_manager):
        """Fixture to create a routing service.

        Seeds the persistent multiroom flag to False so the multiroom_enabled
        property reads False by default. Tests that need a different starting
        state call ``_seed_multiroom(mock_settings_service, True)``.
        """
        service = AudioRoutingService(settings_service=mock_settings_service, systemd_manager=mock_systemd_manager)
        # Skip async detection in tests
        service._initial_detection_done = True
        # The real state machine: the reroute's source side is its
        # reroute_active_source(), and the state it composes reads the mode
        # back from this service. Its broadcasts are recorded rather than sent.
        state_machine = AudioStateMachine()
        state_machine.ALSA_RELEASE_SETTLE_S = 0
        state_machine.broadcast = AsyncMock()
        state_machine.routing_service = service
        service.state_machine = state_machine
        # Wire a camilladsp stub so equalizer_effects_enabled property works
        service.camilladsp_service = _CamillaStub()
        # Default initial state: multiroom OFF (property reads from storage)
        _seed_multiroom(mock_settings_service, False)
        return service

    def test_initialization(self, routing_service):
        """Service initialization test"""
        assert routing_service.snapcast_websocket_service is None
        assert routing_service.snapcast_service is None
        # state_machine is set in fixture for _transition() support

    def test_to_bool_conversion(self):
        """Test of _to_bool helper for safe boolean conversion"""
        # Test None -> False
        assert AudioRoutingService._to_bool(None) is False

        # Test bool values
        assert AudioRoutingService._to_bool(True) is True
        assert AudioRoutingService._to_bool(False) is False

        # Test string true values
        assert AudioRoutingService._to_bool("true") is True
        assert AudioRoutingService._to_bool("True") is True
        assert AudioRoutingService._to_bool("TRUE") is True
        assert AudioRoutingService._to_bool("1") is True
        assert AudioRoutingService._to_bool("yes") is True
        assert AudioRoutingService._to_bool("on") is True
        assert AudioRoutingService._to_bool("enabled") is True

        # Test string false values
        assert AudioRoutingService._to_bool("false") is False
        assert AudioRoutingService._to_bool("False") is False
        assert AudioRoutingService._to_bool("0") is False
        assert AudioRoutingService._to_bool("no") is False
        assert AudioRoutingService._to_bool("off") is False
        assert AudioRoutingService._to_bool("") is False

        # Test other types
        assert AudioRoutingService._to_bool(1) is True
        assert AudioRoutingService._to_bool(0) is False

    @pytest.mark.asyncio
    async def test_a_reroute_with_no_source_selected_only_moves_the_output(
        self, routing_service, mock_systemd_manager
    ):
        """Nothing to carry: snapcast still moves, and nothing is published on
        behalf of a source that is not there."""
        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate') as regen:
            await routing_service._apply_transition(True)

        assert mock_systemd_manager.start.call_count == 2
        regen.assert_called_once_with(True)
        assert not events_of(routing_service.state_machine.broadcast, "source", "state")

    def test_set_snapcast_websocket_service(self, routing_service):
        """Snapcast WebSocket service definition test"""
        mock_service = Mock()
        routing_service.set_snapcast_websocket_service(mock_service)

        assert routing_service.snapcast_websocket_service == mock_service

    def test_set_state_machine(self, routing_service):
        """State machine definition test"""
        mock_sm = Mock()
        routing_service.set_state_machine(mock_sm)

        assert routing_service.state_machine == mock_sm

    def test_multiroom_enabled_property_reads_from_settings(self, routing_service, mock_settings_service):
        """Property reads through to settings.get_setting_sync, never a copy of its own."""
        _seed_multiroom(mock_settings_service, False)
        assert routing_service.multiroom_enabled is False

        _seed_multiroom(mock_settings_service, True)
        assert routing_service.multiroom_enabled is True

    def test_multiroom_enabled_returns_false_without_settings_service(self):
        """Without a settings service the property degrades to False safely."""
        service = AudioRoutingService(settings_service=None)
        assert service.multiroom_enabled is False

    def test_get_state(self, routing_service, mock_settings_service):
        """State retrieval returns dict reading from settings + camilladsp."""
        _seed_multiroom(mock_settings_service, False)
        routing_service.camilladsp_service = _CamillaStub(enabled=False)

        state = routing_service.get_state()

        assert isinstance(state, dict)
        assert state['multiroom_enabled'] is False
        assert state['equalizer_effects_enabled'] is False

    @pytest.mark.asyncio
    async def test_initialize_with_settings(self, routing_service, mock_settings_service):
        """Initialization warms settings cache and lets the property read True."""
        routing_service._initial_detection_done = False
        _seed_multiroom(mock_settings_service, True)

        with patch.object(routing_service, 'regenerate_env_files'):
            with patch.object(routing_service, 'get_snapcast_status', new_callable=AsyncMock, return_value={"multiroom_available": False}):
                assert await routing_service.initialize() is True

        assert routing_service.multiroom_enabled is True
        assert routing_service._initial_detection_done is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("unit_state, started", [
        (("active", "success"), False),
        # In its ExecStartPre, or waiting out RestartSec after a crash: on its
        # way up. `is_active` read it as stopped and a start was logged.
        (("activating", "success"), False),
        (("activating", "signal"), False),
        # Going down, down, failed, or unreadable: a start is what brings it up,
        # and is a no-op on a unit that was up after all.
        (("deactivating", "success"), True),
        (("inactive", "success"), True),
        (("failed", "exit-code"), True),
        (None, True),
    ])
    async def test_camilladsp_is_started_only_when_it_is_not_on_its_way_up(
        self, routing_service, mock_systemd_manager, unit_state, started
    ):
        mock_systemd_manager.unit_state = AsyncMock(return_value=unit_state)

        with patch('backend.core.multiroom.routing.asyncio.sleep', new_callable=AsyncMock):
            await routing_service._initialize_camilladsp()

        mock_systemd_manager.unit_state.assert_awaited_once_with("milo-camilladsp.service")
        if started:
            mock_systemd_manager.start.assert_awaited_once_with("milo-camilladsp.service")
        else:
            mock_systemd_manager.start.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_initialize_without_settings_service(self):
        """Without a settings service, initialize() still runs and property reads False."""
        service = AudioRoutingService(settings_service=None)

        with patch.object(service, 'regenerate_env_files'):
            with patch.object(service, 'get_snapcast_status', new_callable=AsyncMock, return_value={"multiroom_available": False}):
                await service.initialize()

        assert service.multiroom_enabled is False
        assert service.equalizer_effects_enabled is False

    @pytest.mark.asyncio
    async def test_set_multiroom_enabled_already_enabled(self, routing_service, mock_settings_service):
        """Idempotent no-op when settings already match the target."""
        _seed_multiroom(mock_settings_service, True)

        result = await routing_service.set_multiroom_enabled(True)

        assert result is True
        # No write occurred since we were already in the target state
        mock_settings_service.set_setting_strict.assert_not_called()

    @pytest.mark.asyncio
    async def test_set_multiroom_enabled_idempotent_repeated_calls(self, routing_service, mock_settings_service):
        """A second call with the same target after a successful first call is a no-op."""
        _seed_multiroom(mock_settings_service, False)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'):
            first = await routing_service.set_multiroom_enabled(True)
            second = await routing_service.set_multiroom_enabled(True)

        assert first is True and second is True
        # set_setting_strict only invoked on the first (real) transition
        assert mock_settings_service.set_setting_strict.call_count == 1

    @pytest.mark.asyncio
    async def test_set_multiroom_enabled_success(
        self, routing_service, mock_settings_service, mock_systemd_manager
    ):
        """Successful multiroom activation: persists via set_setting_strict, broadcasts state."""
        _seed_multiroom(mock_settings_service, False)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate') as mock_regenerate:
            result = await routing_service.set_multiroom_enabled(True)

        assert result is True
        assert routing_service.multiroom_enabled is True
        # Strict (failure-loud) write API used since Phase 3
        mock_settings_service.set_setting_strict.assert_called_once_with('routing.multiroom_enabled', True)
        # The transition physically ran: both snapcast units started, in that
        # order, and routing.env was re-derived for the new mode.
        started = [call.args[0] for call in mock_systemd_manager.start.await_args_list]
        assert started == [routing_service.snapserver_service, routing_service.snapclient_service]
        mock_regenerate.assert_awaited_once_with(True)
        # Post-transition ran: multiroom_ready is what clears the UI spinner,
        # and the two failure tests below assert only its absence.
        assert len(events_of(routing_service.state_machine.broadcast,
                             "routing", "multiroom_ready")) == 1
        # `switching` spans the whole toggle: the first state of it says so,
        # and the first one saying it is over carries the new mode — what
        # Milo-Mac and the frontend wait for. The volume sync (multiroom_ready)
        # lands inside the span, never after its end.
        calls = [c.args[0] for c in routing_service.state_machine.broadcast.call_args_list]
        states = [(i, e) for i, e in enumerate(calls) if (e.CATEGORY, e.TYPE) == ("source", "state")]
        assert states[0][1].switching is True
        end_index, end = states[-1]
        assert (end.switching, end.multiroom_enabled) == (False, True)
        assert all(e.switching for _, e in states[:-1])
        ready_index = next(i for i, e in enumerate(calls)
                           if (e.CATEGORY, e.TYPE) == ("routing", "multiroom_ready"))
        assert ready_index < end_index

    @pytest.mark.asyncio
    async def test_set_multiroom_enabled_apply_failure_does_not_persist_settings(
        self, routing_service, mock_settings_service, mock_systemd_manager
    ):
        """A failed transition aborts before set_setting_strict — settings stays old.

        The failure is injected where it actually happens on a unit: snapserver
        refuses to start, so `_start_snapcast` returns False and the transition
        raises from inside. Faking the whole transition instead would also fake
        the ordering this test exists to pin.
        """
        _seed_multiroom(mock_settings_service, False)
        mock_systemd_manager.start = AsyncMock(return_value=False)
        volume_service = self._volume_service_stub()
        routing_service.set_volume_service(volume_service)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate') as mock_regenerate:
            result = await routing_service.set_multiroom_enabled(True)

        assert result is False
        # Property still reads False — settings untouched
        assert routing_service.multiroom_enabled is False
        mock_settings_service.set_setting_strict.assert_not_called()
        # routing.env is derived from the mode: it must not be rewritten either
        mock_regenerate.assert_not_awaited()
        # PHASE 3 (best-effort post-transition) must be skipped on failure
        volume_service.update_volume_mode.assert_not_called()
        assert not events_of(routing_service.state_machine.broadcast,
                             "routing", "multiroom_ready")
        # multiroom_error event broadcast
        error_events = events_of(routing_service.state_machine.broadcast,
                                 "routing", "multiroom_error")
        assert len(error_events) == 1

    @pytest.mark.asyncio
    async def test_set_multiroom_enabled_settings_strict_failure_returns_false(
        self, routing_service, mock_settings_service
    ):
        """set_setting_strict raising SettingsWriteError causes the transition to fail loudly.

        Critical: settings stays at the old value AND the failure is surfaced
        (result=False, multiroom_error broadcast). Before Phase 3 the lossy
        set_setting swallowed errors and returned True with split-brain state.
        """
        _seed_multiroom(mock_settings_service, False)
        mock_settings_service.set_setting_strict = AsyncMock(
            side_effect=SettingsWriteError("disk full")
        )
        volume_service = self._volume_service_stub()
        routing_service.set_volume_service(volume_service)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'):
            result = await routing_service.set_multiroom_enabled(True)

        assert result is False
        # Settings was never written successfully — property reads old
        assert routing_service.multiroom_enabled is False
        # Post-transition skipped
        volume_service.update_volume_mode.assert_not_called()
        assert not events_of(routing_service.state_machine.broadcast,
                             "routing", "multiroom_ready")
        # multiroom_error broadcast
        error_events = events_of(routing_service.state_machine.broadcast,
                                 "routing", "multiroom_error")
        assert len(error_events) == 1

    @pytest.mark.asyncio
    async def test_set_multiroom_enabled_followup_failure_is_best_effort(
        self, routing_service, mock_settings_service
    ):
        """A post-transition WS/volume hiccup when enabling is self-healing: it
        is logged but must NOT fail the transition — the mode is committed, so
        the call returns True and the state that ends the switch still carries
        the new mode (so the UI toggle reflects reality). No multiroom_error."""
        _seed_multiroom(mock_settings_service, False)

        # Wire a WS service that raises on start_connection (worst-case followup).
        ws_service = Mock()
        ws_service.start_connection = AsyncMock(side_effect=RuntimeError("ws boom"))
        ws_service.stop_connection = AsyncMock()
        ws_service.wait_for_ready = AsyncMock(return_value=True)
        routing_service.set_snapcast_websocket_service(ws_service)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'):
            result = await routing_service.set_multiroom_enabled(True)

        # Enable succeeds — the physical mode switched.
        assert result is True
        assert routing_service.multiroom_enabled is True
        mock_settings_service.set_setting_strict.assert_called_once_with('routing.multiroom_enabled', True)
        # The switch ends on a state carrying the new mode, so the UI toggle
        # is truthful.
        final = events_of(routing_service.state_machine.broadcast, "source", "state")[-1]
        assert (final.switching, final.multiroom_enabled) == (False, True)
        # A self-healing followup hiccup does not raise a user-facing error.
        error_events = events_of(routing_service.state_machine.broadcast,
                                 "routing", "multiroom_error")
        assert not error_events

    @pytest.mark.asyncio
    async def test_the_mode_is_persisted_before_the_control_socket_admits_a_room(
        self, routing_service, mock_settings_service
    ):
        """The control socket's connect sweep admits every room at once, and an
        admission reaches a satellite through `EqualizerClientProxyService`,
        which refuses every request while `multiroom_enabled` reads False.
        Persisted after the switch, each satellite missed its first admission on
        every enable: five "Hardware failed" warnings for hardware nobody had
        contacted, and 3 s more of silence than the local speaker."""
        _seed_multiroom(mock_settings_service, False)
        mode_when_opened = []
        ws_service = Mock()
        ws_service.start_connection = AsyncMock(
            side_effect=lambda: mode_when_opened.append(routing_service.multiroom_enabled)
        )
        ws_service.wait_for_ready = AsyncMock(return_value=True)
        ws_service.stop_connection = AsyncMock()
        routing_service.set_snapcast_websocket_service(ws_service)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'):
            assert await routing_service.set_multiroom_enabled(True) is True

        assert mode_when_opened == [True]

    @pytest.mark.asyncio
    async def test_a_toggle_that_fails_after_persisting_puts_the_mode_back(
        self, routing_service, mock_settings_service
    ):
        """routing.env could not be rewritten: the source is reacquired under
        the old MILO_MODE and the toggle reports failure. A setting left on the
        new mode would tell the proxy, the volume service and the next boot an
        output the switch never completed."""
        _seed_multiroom(mock_settings_service, False)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate',
                   side_effect=OSError("read-only file system")):
            result = await routing_service.set_multiroom_enabled(True)

        assert result is False
        assert routing_service.multiroom_enabled is False
        assert [c.args for c in mock_settings_service.set_setting_strict.await_args_list] == [
            ('routing.multiroom_enabled', True), ('routing.multiroom_enabled', False),
        ]
        assert len(events_of(routing_service.state_machine.broadcast,
                             "routing", "multiroom_error")) == 1

    @staticmethod
    def _volume_service_stub(volume_control: bool = True):
        """A VolumeService stand-in for the post-transition volume block."""
        vs = Mock()
        vs.volume_control = volume_control
        vs.update_volume_mode = AsyncMock(return_value=None)
        vs.push_volume_to_all_clients = AsyncMock(return_value=True)
        vs.sync_local_gain = AsyncMock(return_value=None)
        vs.registry_publications_held = contextlib.nullcontext
        return vs

    @pytest.mark.asyncio
    async def test_enabling_multiroom_pushes_no_volume(self, routing_service):
        """Turning multiroom on changes the mode and nothing else. The push that
        used to follow flattened every satellite onto the local level."""
        volume_service = self._volume_service_stub()
        routing_service.set_volume_service(volume_service)

        await routing_service._post_transition_setup_best_effort(True)

        volume_service.update_volume_mode.assert_awaited_once_with(True)
        volume_service.push_volume_to_all_clients.assert_not_called()

    @pytest.mark.asyncio
    async def test_both_directions_sync_the_local_level_trim(self, routing_service):
        """A mode switch is the only event that can empty the local trim without
        anything else noticing: it does NOT restart CamillaDSP (measured on the
        unit — the daemon's ActiveEnterTimestamp is unchanged across off/on), so
        no reconnect callback fires, and the admission sweep runs its full recipe
        only for a client the persisted registry has never seen — after the first
        boot, none. Leaving clears it, coming back re-applies the record, and one
        mode-aware call does both."""
        volume_service = self._volume_service_stub()
        routing_service.set_volume_service(volume_service)

        await routing_service._post_transition_setup_best_effort(False)
        await routing_service._post_transition_setup_best_effort(True)

        assert volume_service.sync_local_gain.await_count == 2

    @pytest.mark.asyncio
    async def test_a_trim_sync_that_fails_does_not_fail_the_transition(self, routing_service, caplog):
        """Everything in this phase is best-effort: the mode has already
        switched, and a refused trim is a balance to redo, not a transition to
        roll back."""
        volume_service = self._volume_service_stub()
        volume_service.sync_local_gain = AsyncMock(side_effect=RuntimeError("dsp gone"))
        routing_service.set_volume_service(volume_service)

        await routing_service._post_transition_setup_best_effort(False)

        assert "Could not sync the level trim" in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("setter, name", [
        ("set_crossover_filter", "crossover_highpass"),
        ("set_lowpass_filter", "crossover_lowpass"),
    ])
    async def test_leaving_multiroom_drops_the_local_subwoofer_split(
        self, routing_service, mock_settings_service, mock_camilla_client, camilla_daemon,
        tmp_path, monkeypatch, setter, name
    ):
        """In direct mode there is no subwoofer to hand the low band to, and the
        zone's split never comes off by itself: snapclient stops first, the local
        client goes offline, and the zone recalculation skips an offline member.
        A highpass left in is the only speaker playing with no bass, a lowpass one
        playing nothing but bass — and a restart of CamillaDSP in direct mode put
        either back from the cache."""
        monkeypatch.setattr(CamillaDSPService, "STORAGE_PATH", tmp_path / "equalizer.json")
        dsp = CamillaDSPService(settings_service=Mock(get_setting=AsyncMock(return_value=None)))
        dsp.state_machine = Mock(broadcast=AsyncMock())
        dsp._client = mock_camilla_client
        dsp._connected = True
        routing_service.camilladsp_service = dsp
        routing_service.set_volume_service(self._volume_service_stub())
        camilla_daemon.load({"filters": {}, "pipeline": []})
        await getattr(dsp, setter)(True, 100.0, 0.707)  # as CrossoverService sets it
        _seed_multiroom(mock_settings_service, True)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'):
            assert await routing_service.set_multiroom_enabled(False) is True

        assert name not in _wired_filters(camilla_daemon.active_config)
        camilla_daemon.load({"filters": {}, "pipeline": []})  # restarted on its file's graph
        await dsp._restore_after_reconnect()
        assert name not in _wired_filters(camilla_daemon.active_config)

    @pytest.mark.asyncio
    async def test_detect_initial_state_failure_keeps_flag_false(self, routing_service, mock_settings_service):
        """Init-retry test: a transient failure in _detect_initial_state must NOT
        flip _initial_detection_done to True, so subsequent calls retry."""
        routing_service._initial_detection_done = False
        # Make the very first settings read raise — covers a transient I/O fault
        mock_settings_service.get_setting = AsyncMock(side_effect=RuntimeError("settings boom"))

        await routing_service._detect_initial_state()

        # Flag MUST stay False so the next caller retries detection
        assert routing_service._initial_detection_done is False

    @pytest.mark.asyncio
    async def test_initialize_answers_false_when_detection_fails(self, routing_service, mock_settings_service):
        """`init_async` reads this answer to tell a degraded boot from a clean
        one; a detection that swallowed its error and answered None was logged
        "routing_service initialized successfully"."""
        routing_service._initial_detection_done = False
        mock_settings_service.get_setting = AsyncMock(side_effect=RuntimeError("settings boom"))

        assert await routing_service.initialize() is False
        assert routing_service._initial_detection_done is False

    @pytest.mark.asyncio
    async def test_a_detection_retried_by_the_toggle_waits_for_a_held_config_write(
        self, routing_service, mock_settings_service, mock_systemd_manager
    ):
        """The boot's detection failed, so the next toggle runs it again —
        while routes are served. Its reconcile reads the mode and restarts
        snapserver on a rewritten conf. Both wait for whoever holds the routing
        lock — here a server-config write, a disable just the same — so the
        detection's restart neither runs alongside the write's own restarts
        nor follows a disable that stopped the units. Once the write lets go,
        the toggle carries on from what the detection found."""
        _seed_multiroom(mock_settings_service, True)
        routing_service._initial_detection_done = False
        routing_service.snapcast_service = snapcast = self._snapcast(conf_changed=True)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'), \
                patch('backend.core.multiroom.routing.MacEnv.regenerate'), \
                patch('backend.core.multiroom.routing.SnapclientEnv.regenerate'):
            async with routing_service.snapcast_config_held():
                toggle = asyncio.create_task(routing_service.set_multiroom_enabled(False))
                for _ in range(20):
                    await asyncio.sleep(0)
                snapcast.reconcile_conf.assert_not_awaited()
                mock_systemd_manager.restart.assert_not_called()
            assert await toggle is True

        assert routing_service._initial_detection_done is True
        mock_systemd_manager.restart.assert_awaited_once_with("milo-snapserver-multiroom.service")
        assert routing_service.multiroom_enabled is False

    @pytest.mark.asyncio
    async def test_the_boot_detection_waits_for_a_held_config_write(
        self, routing_service, mock_settings_service, mock_systemd_manager
    ):
        """`initialize` is the detection's other caller, and the restart its
        reconcile issues reads the mode the same way: taken outside the routing
        lock, it would run alongside a server-config write's own restarts, or
        after a disable that stopped the units. It waits for whoever holds the
        lock, then answers what the detection found."""
        _seed_multiroom(mock_settings_service, True)
        routing_service._initial_detection_done = False
        routing_service.snapcast_service = snapcast = self._snapcast(conf_changed=True)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'), \
                patch('backend.core.multiroom.routing.MacEnv.regenerate'), \
                patch('backend.core.multiroom.routing.SnapclientEnv.regenerate'):
            async with routing_service.snapcast_config_held():
                boot = asyncio.create_task(routing_service.initialize())
                for _ in range(20):
                    await asyncio.sleep(0)
                snapcast.reconcile_conf.assert_not_awaited()
                mock_systemd_manager.restart.assert_not_called()
            assert await boot is True

        mock_systemd_manager.restart.assert_awaited_once_with("milo-snapserver-multiroom.service")

    @pytest.mark.asyncio
    async def test_set_equalizer_effects_enabled_already_enabled(self, routing_service):
        """set_equalizer_effects_enabled test when already in desired state (no-op)"""
        routing_service.camilladsp_service = _CamillaStub(enabled=True)

        result = await routing_service.set_equalizer_effects_enabled(True)

        assert result is True

    @pytest.mark.asyncio
    async def test_set_equalizer_effects_enabled_success(self, routing_service, mock_settings_service):
        """Successful Equalizer effects activation test"""
        routing_service.camilladsp_service = _CamillaStub(enabled=False)

        result = await routing_service.set_equalizer_effects_enabled(True)

        assert result is True
        assert routing_service.equalizer_effects_enabled is True
        mock_settings_service.set_setting.assert_called_with('routing.equalizer_effects_enabled', True)

    @pytest.mark.asyncio
    async def test_set_equalizer_effects_enabled_reverts_when_camilladsp_refuses(
        self, routing_service, mock_settings_service
    ):
        """A DSP that refuses the bypass leaves the toggle where it was, and says so.

        The rollback half of `_guarded_simple_toggle` — its only consumer is this
        toggle. Without it the UI switch and the daemon disagree in silence: the
        toggle reports success, CamillaDSP never bypassed, and nothing surfaces
        until someone listens. The assertion is on the restored state, not on the
        return: `set_fn(old_state)` is the step that heals the divergence.
        """
        camilla = _CamillaStub(enabled=True)
        camilla.bypass_effects = AsyncMock(return_value=False)
        routing_service.camilladsp_service = camilla

        result = await routing_service.set_equalizer_effects_enabled(False)

        assert result is False
        # The daemon was actually asked — a crash before the call would also
        # return False, and would revert just as well.
        camilla.bypass_effects.assert_awaited_once()
        # Reverted: the effects are back on, as they were before the refusal.
        assert routing_service.equalizer_effects_enabled is True
        # A refused transition persists nothing.
        mock_settings_service.set_setting.assert_not_called()

    async def test_regenerate_env_files_writes_routing_env_from_settings(
        self, routing_service, mock_settings_service
    ):
        """regenerate_env_files (Phase 4 helper) writes routing.env derived from settings.

        Replaces the old _update_systemd_environment helper, which only wrote
        routing.env. The new helper writes all three env files; this test
        focuses on the routing.env content to keep coverage of the same
        invariant (settings → MILO_MODE).
        """
        _seed_multiroom(mock_settings_service, True)

        from unittest.mock import mock_open as create_mock_open
        m = create_mock_open()

        with patch('builtins.open', m):
            with patch('os.replace'):
                with patch('os.fsync'):
                    await routing_service.regenerate_env_files()

                    assert m.called
                    handle = m()
                    calls = [str(call) for call in handle.write.call_args_list]
                    assert any('MILO_MODE=multiroom' in str(call) for call in calls)

    @pytest.mark.asyncio
    async def test_get_snapcast_status(self, routing_service, mock_systemd_manager):
        """Snapcast status retrieval test"""
        mock_systemd_manager.is_active = AsyncMock(side_effect=[True, True])

        status = await routing_service.get_snapcast_status()

        assert status["server_active"] is True
        assert status["client_active"] is True
        assert status["multiroom_available"] is True

    @pytest.mark.asyncio
    async def test_get_snapcast_status_partial(self, routing_service, mock_systemd_manager):
        """Snapcast status retrieval test with one service stopped"""
        mock_systemd_manager.is_active = AsyncMock(side_effect=[True, False])

        status = await routing_service.get_snapcast_status()

        assert status["server_active"] is True
        assert status["client_active"] is False
        assert status["multiroom_available"] is False

    @pytest.mark.asyncio
    async def test_apply_transition_to_multiroom(self, routing_service, mock_systemd_manager):
        """_apply_transition(enabled=True) starts both snapcast services."""
        mock_systemd_manager.start = AsyncMock(return_value=True)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'):
            await routing_service._apply_transition(True)

        assert mock_systemd_manager.start.call_count == 2  # server + client

    @pytest.mark.asyncio
    async def test_apply_transition_to_direct(self, routing_service, mock_systemd_manager):
        """_apply_transition(enabled=False) stops both snapcast services."""
        mock_systemd_manager.stop = AsyncMock(return_value=True)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'):
            await routing_service._apply_transition(False)

        assert mock_systemd_manager.stop.call_count == 2  # server + client

    @pytest.mark.asyncio
    async def test_apply_transition_raises_on_snapcast_failure(self, routing_service, mock_systemd_manager):
        """_apply_transition raises RuntimeError when snapcast services fail to start."""
        mock_systemd_manager.start = AsyncMock(return_value=False)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'):
            with pytest.raises(RuntimeError):
                await routing_service._apply_transition(True)

    @pytest.mark.asyncio
    async def test_apply_transition_raises_on_snapcast_stop_failure(self, routing_service, mock_systemd_manager):
        """_apply_transition raises RuntimeError when snapcast services fail to stop.

        Symmetric to the start-failure case. A silent stop would leave
        snapclient holding hw:Loopback,0,0 while routing.env flips to direct
        — the original 2026-05-13 incident class.
        """
        mock_systemd_manager.stop = AsyncMock(return_value=False)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate') as mock_regen:
            with pytest.raises(RuntimeError):
                await routing_service._apply_transition(False)

        # routing.env must NOT have been written — _stop_snapcast raised before step 4
        mock_regen.assert_not_called()

    @pytest.mark.asyncio
    async def test_apply_transition_regenerates_env_before_source_acquire(
        self, routing_service, mock_systemd_manager, mock_source
    ):
        """routing.env must be regenerated BEFORE the source re-acquires its ALSA
        device so the source unit picks up the new MILO_MODE when systemd starts it."""
        mock_systemd_manager.start = AsyncMock(return_value=True)
        routing_service.state_machine.register_source(AudioSource.SPOTIFY, mock_source)
        routing_service.state_machine.system_state.active_source = AudioSource.SPOTIFY

        # Track ordering: regenerate vs source re-acquire
        order: list[str] = []

        def _regen(_):
            order.append("regenerate")

        async def _acquire():
            order.append("source.acquire")
            return True

        mock_source.acquire_after_reroute = AsyncMock(side_effect=_acquire)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate', side_effect=_regen):
            await routing_service._apply_transition(True)

        assert order == ["regenerate", "source.acquire"]

    @pytest.mark.asyncio
    async def test_apply_transition_calls_release_not_stop(
        self, routing_service, mock_systemd_manager, mock_source
    ):
        """_apply_transition must release via release_for_reroute(), not stop(),
        so a source whose upstream link lives in a separate process from the ALSA
        writer (Bluetooth) keeps that link alive across a multiroom toggle."""
        mock_systemd_manager.start = AsyncMock(return_value=True)
        routing_service.state_machine.register_source(AudioSource.SPOTIFY, mock_source)
        routing_service.state_machine.system_state.active_source = AudioSource.SPOTIFY

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'):
            await routing_service._apply_transition(True)

        mock_source.release_for_reroute.assert_awaited_once()
        mock_source.acquire_after_reroute.assert_awaited_once()
        mock_source.stop.assert_not_called()
        mock_source.start.assert_not_called()

    def _switch_ended(self, routing_service):
        """The last state broadcast, which must end the switch."""
        return events_of(routing_service.state_machine.broadcast, "source", "state")[-1]

    @pytest.mark.asyncio
    async def test_a_failed_toggle_does_not_leave_the_card_starting(
        self, routing_service, mock_systemd_manager, mock_source
    ):
        """A failed reroute must not leave the card on "Starting" forever.

        The toggle raises `switching` first and only broadcasts
        multiroom_error afterwards, so nothing else republishes on this path —
        and the 12 h inactivity sweep skips a switching state, so it never
        clears it either.
        """
        mock_systemd_manager.start = AsyncMock(return_value=False)
        routing_service.state_machine.register_source(AudioSource.SPOTIFY, mock_source)
        routing_service.state_machine.system_state.active_source = AudioSource.SPOTIFY

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'):
            assert await routing_service.set_multiroom_enabled(True) is False

        states = events_of(routing_service.state_machine.broadcast, "source", "state")
        assert states[0].switching is True
        final = self._switch_ended(routing_service)
        assert (final.switching, final.service.value) == (False, "running")
        assert routing_service.state_machine.state().switching is False

    @pytest.mark.asyncio
    async def test_a_toggle_whose_reacquire_returns_false_still_ends_the_switch(
        self, routing_service, mock_systemd_manager, mock_source
    ):
        """A reacquire that returns False ends the switch with the source
        settled failed, so re-tapping it is the retry.

        The mode itself is committed, so the toggle succeeds — but the source
        did not come back: published `running`, the room stayed silent under a
        card offering no retry, and re-tapping the source was a no-op
        ("Already on source"). The half-started source is stopped.
        """
        mock_systemd_manager.start = AsyncMock(return_value=True)
        routing_service.state_machine.register_source(AudioSource.SPOTIFY, mock_source)
        routing_service.state_machine.system_state.active_source = AudioSource.SPOTIFY
        mock_source.acquire_after_reroute = AsyncMock(return_value=False)

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'):
            assert await routing_service.set_multiroom_enabled(True) is True

        final = self._switch_ended(routing_service)
        assert (final.switching, final.service.value) == (False, "failed")
        mock_source.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_toggle_whose_reacquire_raises_still_ends_the_switch(
        self, routing_service, mock_systemd_manager, mock_source
    ):
        """The raising reacquire owes the same end as the one above: it is
        caught where it happens, so the toggle goes on to its end, with the
        source settled failed and stopped."""
        mock_systemd_manager.start = AsyncMock(return_value=True)
        routing_service.state_machine.register_source(AudioSource.SPOTIFY, mock_source)
        routing_service.state_machine.system_state.active_source = AudioSource.SPOTIFY
        mock_source.acquire_after_reroute = AsyncMock(side_effect=RuntimeError("source boom"))

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'):
            assert await routing_service.set_multiroom_enabled(True) is True

        final = self._switch_ended(routing_service)
        assert (final.switching, final.service.value) == (False, "failed")
        mock_source.stop.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_apply_transition_source_acquire_failure_is_non_fatal(
        self, routing_service, mock_systemd_manager, mock_source
    ):
        """A failing source re-acquire no longer fails the transition (Phase 3)."""
        mock_systemd_manager.start = AsyncMock(return_value=True)
        routing_service.state_machine.register_source(AudioSource.SPOTIFY, mock_source)
        routing_service.state_machine.system_state.active_source = AudioSource.SPOTIFY
        mock_source.acquire_after_reroute = AsyncMock(side_effect=RuntimeError("source boom"))

        with patch('backend.core.multiroom.routing.RoutingEnv.regenerate'):
            # Should NOT raise — source failure is best-effort
            await routing_service._apply_transition(True)

    @pytest.mark.asyncio
    async def test_sync_snapcast_state_starts_when_enabled_and_down(self, routing_service, mock_settings_service, mock_systemd_manager):
        """Phase 2: settings says multiroom=true and snapcast is down → reconcile starts both."""
        _seed_multiroom(mock_settings_service, True)
        mock_systemd_manager.is_active = AsyncMock(return_value=False)
        mock_systemd_manager.start = AsyncMock(return_value=True)

        await routing_service._sync_snapcast_state()

        assert mock_systemd_manager.start.call_count == 2
        start_targets = [c.args[0] for c in mock_systemd_manager.start.call_args_list]
        assert "milo-snapserver-multiroom.service" in start_targets
        assert "milo-snapclient-multiroom.service" in start_targets

    @pytest.mark.asyncio
    async def test_sync_snapcast_state_stops_when_disabled_and_up(self, routing_service, mock_settings_service, mock_systemd_manager):
        """Phase 2: settings says multiroom=false but snapcast is up (tamper / leftover
        WantedBy symlink) → reconcile stops both services."""
        _seed_multiroom(mock_settings_service, False)
        mock_systemd_manager.is_active = AsyncMock(return_value=True)
        mock_systemd_manager.stop = AsyncMock(return_value=True)

        await routing_service._sync_snapcast_state()

        assert mock_systemd_manager.stop.call_count == 2
        stop_targets = [c.args[0] for c in mock_systemd_manager.stop.call_args_list]
        assert "milo-snapserver-multiroom.service" in stop_targets
        assert "milo-snapclient-multiroom.service" in stop_targets

    @pytest.mark.asyncio
    async def test_sync_snapcast_state_stops_partial_when_disabled(self, routing_service, mock_settings_service, mock_systemd_manager):
        """Phase 2: settings says multiroom=false and only one of {server, client} is up
        (split state) → reconcile still stops both. Previously this path was skipped
        because the reconcile gated on (server AND client) running."""
        _seed_multiroom(mock_settings_service, False)
        # server up, client down — was previously misread as "already coherent"
        mock_systemd_manager.is_active = AsyncMock(side_effect=[True, False])
        mock_systemd_manager.stop = AsyncMock(return_value=True)

        await routing_service._sync_snapcast_state()

        assert mock_systemd_manager.stop.call_count == 2

    @pytest.mark.asyncio
    async def test_direct_mode_reconcile_stops_snapcast_whatever_the_probe_reads(
        self, routing_service, mock_settings_service, mock_systemd_manager
    ):
        """`is_active` reads False for a probe that timed out under the boot's
        load and for a unit `activating` in a failure loop. Taken as "already
        coherent", a snapclient left up kept hw:Loopback,0,0 and the direct
        source stayed silent until the next boot: this reconcile runs once.
        A stop of a unit already down costs one confirmed probe."""
        _seed_multiroom(mock_settings_service, False)
        mock_systemd_manager.is_active = AsyncMock(return_value=False)
        mock_systemd_manager.start = AsyncMock(return_value=True)
        mock_systemd_manager.stop = AsyncMock(return_value=True)

        await routing_service._sync_snapcast_state()

        mock_systemd_manager.start.assert_not_called()
        assert [c.args[0] for c in mock_systemd_manager.stop.await_args_list] == [
            "milo-snapclient-multiroom.service", "milo-snapserver-multiroom.service",
        ]

    @staticmethod
    def _snapcast(conf_changed: bool):
        snapcast = Mock(spec=SnapcastService)
        snapcast.reconcile_conf = AsyncMock(return_value=conf_changed)
        snapcast.wait_until_available = AsyncMock(return_value=True)
        return snapcast

    @pytest.mark.asyncio
    async def test_sync_snapcast_state_rewrites_the_captures_before_starting_snapserver(
        self, routing_service, mock_settings_service, mock_systemd_manager
    ):
        """snapserver reads its captures once, when it starts: the conf a card
        was flashed with is rewritten first, so the start reads the new one.
        Seen stopped, it is still restarted: a probe that timed out reads as
        stopped, and a start leaves a running snapserver on the old map."""
        _seed_multiroom(mock_settings_service, True)
        routing_service.snapcast_service = snapcast = self._snapcast(conf_changed=True)
        order = Mock()
        order.attach_mock(snapcast.reconcile_conf, "reconcile")
        order.attach_mock(mock_systemd_manager.restart, "restart")
        order.attach_mock(mock_systemd_manager.start, "start")

        await routing_service._sync_snapcast_state()

        first, then = order.mock_calls[:2]
        assert first[0] == "reconcile"
        assert then[0] == "restart" and then.args == ("milo-snapserver-multiroom.service",)
        mock_systemd_manager.restart.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_running_snapserver_is_restarted_once_on_a_rewritten_conf(
        self, routing_service, mock_settings_service, mock_systemd_manager
    ):
        """A backend restart restarts snapserver too (`PartOf=`), before the conf
        is rewritten: left running, it would capture the old map until the next
        backend restart. One restart, and the readiness wait before anything uses it."""
        _seed_multiroom(mock_settings_service, True)
        mock_systemd_manager.is_active = AsyncMock(return_value=True)
        routing_service.snapcast_service = snapcast = self._snapcast(conf_changed=True)
        order = Mock()
        order.attach_mock(mock_systemd_manager.restart, "restart")
        order.attach_mock(snapcast.wait_until_available, "ready")

        await routing_service._sync_snapcast_state()

        mock_systemd_manager.restart.assert_awaited_once_with("milo-snapserver-multiroom.service")
        assert [c[0] for c in order.mock_calls] == ["restart", "ready"]
        mock_systemd_manager.start.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_unchanged_conf_restarts_nothing(
        self, routing_service, mock_settings_service, mock_systemd_manager
    ):
        """Every boot runs the reconcile; a restart on a no-op would cut every room each time."""
        _seed_multiroom(mock_settings_service, True)
        mock_settings_service._storage["multiroom.buffer_ms"] = 900
        mock_systemd_manager.is_active = AsyncMock(return_value=True)
        routing_service.snapcast_service = snapcast = self._snapcast(conf_changed=False)

        await routing_service._sync_snapcast_state()

        # What the owner tuned goes with it: the file may be a new system's.
        snapcast.reconcile_conf.assert_awaited_once_with(
            {"buffer_ms": 900, "codec": None, "chunk_ms": None}
        )
        mock_systemd_manager.restart.assert_not_called()
        mock_systemd_manager.start.assert_not_called()

    @pytest.mark.asyncio
    async def test_restarting_snapserver_probes_at_once_and_answers_its_readiness(
        self, routing_service, mock_settings_service, mock_systemd_manager
    ):
        """The one restart recipe, for the reconcile and the server-config
        route alike. `systemctl restart` returns once the new process started,
        so the probe right after can only reach it — the 3 s settle the other
        copy of this recipe slept was waiting for a socket that cannot linger.
        A daemon that never answers is reported, not claimed: the route turns
        False into a 502 over a fleet with no server."""
        _seed_multiroom(mock_settings_service, True)
        routing_service.snapcast_service = snapcast = self._snapcast(conf_changed=False)
        order = Mock()
        order.attach_mock(mock_systemd_manager.restart, "restart")
        order.attach_mock(snapcast.wait_until_available, "ready")

        with patch("asyncio.sleep", new=AsyncMock()) as sleep:
            assert await routing_service.restart_snapserver() is True
        sleep.assert_not_awaited()
        assert [c[0] for c in order.mock_calls] == ["restart", "ready"]
        assert order.mock_calls[0].args == ("milo-snapserver-multiroom.service",)

        snapcast.wait_until_available = AsyncMock(return_value=False)
        assert await routing_service.restart_snapserver() is False

    @pytest.mark.asyncio
    async def test_a_refused_restart_never_reaches_the_probe(
        self, routing_service, mock_settings_service, mock_systemd_manager
    ):
        """systemd refusing means the old daemon is still playing: probing would
        find it and report a restart that did not happen."""
        _seed_multiroom(mock_settings_service, True)
        routing_service.snapcast_service = snapcast = self._snapcast(conf_changed=False)
        mock_systemd_manager.restart = AsyncMock(return_value=False)

        assert await routing_service.restart_snapserver() is False
        snapcast.wait_until_available.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_restart_of_a_snapcast_unit_in_direct_mode(
        self, routing_service, mock_settings_service, mock_systemd_manager
    ):
        """A restart STARTS a stopped unit: in direct mode snapclient would take
        hw:Loopback,0,0 from the direct-mode source, which plays silence until
        a reboot. The owner refuses it itself, whatever its caller checked."""
        _seed_multiroom(mock_settings_service, False)
        routing_service.snapcast_service = self._snapcast(conf_changed=False)

        assert await routing_service.restart_snapserver() is False
        assert await routing_service.restart_snapclient() is False
        mock_systemd_manager.restart.assert_not_called()

    @pytest.mark.asyncio
    async def test_direct_mode_rewrites_the_conf_without_starting_snapserver(
        self, routing_service, mock_settings_service, mock_systemd_manager
    ):
        """The conf is rewritten in direct mode too, for the day multiroom is
        enabled; a restart there would start the stopped unit."""
        _seed_multiroom(mock_settings_service, False)
        routing_service.snapcast_service = snapcast = self._snapcast(conf_changed=True)

        await routing_service._sync_snapcast_state()

        snapcast.reconcile_conf.assert_awaited_once()
        mock_systemd_manager.start.assert_not_called()
        mock_systemd_manager.restart.assert_not_called()
