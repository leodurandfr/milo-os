# backend/tests/test_volume_state.py
"""
Unit tests for VolumeStateStore - Single Source of Truth for volume state.
"""
import asyncio
import pytest
from unittest.mock import Mock, MagicMock, AsyncMock
from backend.core.volume.state import StoredLevel, VolumeStateStore
from backend.core.models.volume import VolumeConfig
from backend.config.constants import DEFAULT_VOLUME_DB
from backend.tests.volume_world import world


# ==============================================================================
# Unit tests for zone volume delta
# ==============================================================================


class TestZoneVolumeDelta:
    """A zone moves its members together: VolumeService._move over the store's levels.

    The store no longer computes moves: a move reads the levels, moves each one
    within the limits and writes them in one synchronous step in the service.
    """

    @pytest.fixture
    def service(self):
        from backend.core.volume import VolumeService

        settings = Mock()
        settings.get_setting = AsyncMock(return_value=None)
        svc = VolumeService(state_machine=Mock(broadcast=AsyncMock()), snapcast_service=Mock(),
                            settings_service=settings)
        svc._volume_config = VolumeConfig(limit_min_db=-80.0, limit_max_db=0.0)
        svc._state_store.set_volume_config(svc._volume_config)
        svc._state_store._schedule_persist = MagicMock()
        svc.broadcast_volume_state = AsyncMock()
        svc.sent = {}

        def _submit(mac_id, volume_db, force=False):
            svc.sent[mac_id] = svc._volume_config.clamp(volume_db)
            done = asyncio.get_running_loop().create_future()
            done.set_result(True)
            return done

        svc._equalizer_controller.submit_volume = _submit
        svc._routing_service = Mock(get_state=Mock(return_value={"multiroom_enabled": True}))  # zones move in multiroom
        return svc

    @staticmethod
    def _zone(service, clients):
        """Zone 'zone_1' holding `clients` ({mac: (level, available)})."""
        registry = world(service._state_store)
        registry.zone('zone_1', clients, name='Test Zone')
        registry.online |= {mac for mac, (_, available) in clients.items() if available}
        service._client_registry = registry
        service._state_store._clients = {
            mac: StoredLevel(volume_db=level, mute=False) for mac, (level, _) in clients.items()
        }

    @staticmethod
    def _level(service, mac):
        return service._state_store.get_client_volume(mac)

    async def test_zone_delta_preserves_relative_offsets(self, service):
        """
        Zone delta preserves relative offsets between clients.

        Given clients at different volumes, when zone delta applied,
        the difference between client volumes should be preserved.
        """
        self._zone(service, {'client-a': (-20.0, True), 'client-b': (-25.0, True)})

        await service.apply_zone_volume_delta('zone_1', 5.0)

        assert self._level(service, 'client-a') == -15.0
        assert self._level(service, 'client-b') == -20.0
        assert service.sent == {'client-a': -15.0, 'client-b': -20.0}

    async def test_zone_delta_covers_an_offline_member_too(self, service):
        """An OFFLINE member moves too: a delta is relative.

        Was the opposite rule until 2026-08-21. Excluding the absent member made
        it miss the adjustment permanently and come back at the wrong level for
        its room. It costs no hardware call: only the reachable one is sent.
        """
        self._zone(service, {'online-client': (-30.0, True), 'offline-client': (-30.0, False)})

        await service.apply_zone_volume_delta('zone_1', 3.0)

        assert self._level(service, 'online-client') == -27.0
        assert self._level(service, 'offline-client') == -27.0
        assert service.sent == {'online-client': -27.0}

    async def test_zone_delta_covers_a_zone_that_is_entirely_offline(self, service):
        """
        A zone whose members are all OFFLINE still records the delta.
        """
        self._zone(service, {'client-1': (-30.0, False), 'client-2': (-25.0, False)})

        await service.apply_zone_volume_delta('zone_1', 5.0)

        assert self._level(service, 'client-1') == -25.0
        assert self._level(service, 'client-2') == -20.0
        assert service.sent == {}

    async def test_a_room_going_down_stops_at_the_minimum_and_the_others_go_on(self, service):
        """The quietest room meets the floor and stays there; the others keep going.

        Consumer: a zone slider pulled to the bottom. Fails if a room is sent
        past the minimum, or if the zone stops going down with a room at the floor.
        """
        service._volume_config = VolumeConfig(limit_min_db=-80.0, limit_max_db=-21.0)
        self._zone(service, {'client-a': (-60.0, True), 'client-b': (-75.0, True)})

        await service.apply_zone_volume_delta('zone_1', -10.0)

        assert self._level(service, 'client-a') == -70.0
        assert self._level(service, 'client-b') == -80.0

    async def test_a_room_going_up_stops_at_the_maximum(self, service):
        """Going up, no room is asked louder than the operator's maximum.

        Consumer: a zone slider pushed to the top.
        """
        service._volume_config = VolumeConfig(limit_min_db=-80.0, limit_max_db=-21.0)
        self._zone(service, {'client-a': (-25.0, True), 'client-b': (-35.0, True)})

        await service.apply_zone_volume_delta('zone_1', 10.0)

        assert self._level(service, 'client-a') == -21.0
        assert self._level(service, 'client-b') == -25.0

    async def test_zone_delta_raises_for_unknown_zone(self, service):
        """
        A delta asked of an unknown zone raises ValueError (the route answers 404).
        """
        world(service._state_store).zones.clear()

        with pytest.raises(ValueError, match="Unknown zone"):
            await service.apply_zone_volume_delta('nonexistent_zone', 5.0)

    async def test_set_levels_writes_and_persists_volumes(self, service):
        """
        set_levels updates client volumes in state and schedules the write.
        """
        store = service._state_store
        store._clients = {
            'client-a': StoredLevel(volume_db=-30.0, mute=False),
            'client-b': StoredLevel(volume_db=-35.0, mute=False)
        }
        world(store).online |= {'client-a', 'client-b'}

        store.set_levels({'client-a': -25.0, 'client-b': -30.0})

        assert store._clients['client-a'].volume_db == -25.0
        assert store._clients['client-b'].volume_db == -30.0
        store._schedule_persist.assert_called_once()


# ==============================================================================
# Unit tests for zone average calculation
# ==============================================================================


class TestZoneAverageCalculation:
    """Tests for zone average volume calculation."""

    @pytest.fixture
    def mock_settings_service(self):
        """Mock of settings service."""
        service = Mock()
        service.get_setting = AsyncMock(return_value=None)
        return service

    @pytest.fixture
    def store(self, mock_settings_service):
        """Create a VolumeStateStore instance."""
        return VolumeStateStore()

    def test_zone_average_computed_from_online_clients_only(self, store):
        """
        Zone average computed from ONLINE clients only.
        """
        # Setup: zone with mixed ONLINE/OFFLINE clients
        world(store).zone('zone_1', ['online-1', 'online-2', 'offline-1'], name='Test Zone')
        store._clients = {
            'online-1': StoredLevel(volume_db=-20.0, mute=False),
            'online-2': StoredLevel(volume_db=-30.0, mute=False),
            'offline-1': StoredLevel(volume_db=-50.0, mute=False)
        }
        world(store).online |= {'online-1', 'online-2'}

        # Action
        average = store.compute_zone_average('zone_1')

        # Assert: average of only online clients (-20 + -30) / 2 = -25
        assert average == pytest.approx(-25.0, rel=1e-6)

    def test_zone_average_returns_default_when_no_online_clients(self, store):
        """
        Zone average returns DEFAULT_VOLUME_DB when no clients ONLINE.
        """
        # Setup: zone with all OFFLINE clients
        world(store).zone('zone_1', ['offline-1', 'offline-2'], name='Test Zone')
        store._clients = {
            'offline-1': StoredLevel(volume_db=-20.0, mute=False),
            'offline-2': StoredLevel(volume_db=-30.0, mute=False)
        }

        # Action
        average = store.compute_zone_average('zone_1')

        # Assert: returns default volume
        assert average == DEFAULT_VOLUME_DB

    def test_zone_average_returns_default_for_unknown_zone(self, store):
        """
        Zone average returns DEFAULT_VOLUME_DB for unknown zone.
        """
        world(store).zones.clear()

        # Action
        average = store.compute_zone_average('nonexistent')

        # Assert: returns default
        assert average == DEFAULT_VOLUME_DB

    def test_zone_average_single_online_client(self, store):
        """
        Zone average equals client volume when only one client online.
        """
        # Setup: single online client
        world(store).zone('zone_1', ['client-1'], name='Test Zone')
        store._clients = {
            'client-1': StoredLevel(volume_db=-35.0, mute=False)
        }
        world(store).online |= {'client-1'}

        # Action
        average = store.compute_zone_average('zone_1')

        # Assert: equals client's volume
        assert average == -35.0

    @pytest.mark.asyncio
    async def test_zone_average_updates_after_client_volume_change(self, store):
        """
        Zone average updates after client volume change.
        """
        # Setup: set limits to allow full range for testing
        store.set_volume_config(VolumeConfig(limit_min_db=-80.0, limit_max_db=0.0))

        # Setup: zone with clients
        world(store).zone('zone_1', ['client-1', 'client-2'], name='Test Zone')
        store._clients = {
            'client-1': StoredLevel(volume_db=-20.0, mute=False),
            'client-2': StoredLevel(volume_db=-30.0, mute=False)
        }
        world(store).online |= {'client-1', 'client-2'}

        # Verify initial average
        assert store.compute_zone_average('zone_1') == pytest.approx(-25.0, rel=1e-6)

        # Action: change client-1 volume
        await store.set_client_volume('client-1', -10.0)

        # Assert: average updated
        # New average: (-10 + -30) / 2 = -20
        assert store.compute_zone_average('zone_1') == pytest.approx(-20.0, rel=1e-6)

    def test_zone_average_includes_muted_clients(self, store):
        """
        Zone average includes muted clients (volume still counts).
        """
        # Setup: zone with muted client
        world(store).zone('zone_1', ['muted-client', 'normal-client'], name='Test Zone')
        store._clients = {
            'muted-client': StoredLevel(volume_db=-20.0, mute=True),
            'normal-client': StoredLevel(volume_db=-30.0, mute=False)
        }
        world(store).online |= {'muted-client', 'normal-client'}

        # Action
        average = store.compute_zone_average('zone_1')

        # Assert: muted client's volume is included
        assert average == pytest.approx(-25.0, rel=1e-6)


class TestFigureBeforeAnyRoomIsAdmitted:
    """Enabling multiroom flips the mode before any room is admitted: the
    registry holds every client offline in direct mode, so the first multiroom
    state counts no room at all. Measured on the unit, that state published
    DEFAULT_VOLUME_DB (-45) for the house and for the local speaker's zone
    while the speaker sat at -72.5 — a +27.5 dB blip on every screen and on
    the AirPlay sender's slider, which hears every state."""

    LOCAL, DESK, SOFA = 'local', 'desk', 'sofa'

    @pytest.fixture
    def store(self):
        store = VolumeStateStore()
        registry = world(store)
        registry.known |= {self.LOCAL, self.DESK, self.SOFA}
        registry.local.add(self.LOCAL)
        registry.zone('living', [self.LOCAL, self.SOFA], name='Living room')
        registry.zone('office', [self.DESK], name='Office')
        store.ensure_local_client(self.LOCAL, -72.5)
        store._clients[self.DESK] = StoredLevel(volume_db=-78.0, mute=False)
        store._clients[self.SOFA] = StoredLevel(volume_db=-48.0, mute=False)
        return store

    async def test_the_house_reads_the_level_direct_mode_showed(self, store):
        direct = await store.get_complete_state(multiroom=False)
        gap = await store.get_complete_state(multiroom=True)
        assert direct.global_volume_db == -72.5
        assert gap.global_volume_db == direct.global_volume_db

    async def test_the_local_speakers_zone_reads_its_level(self, store):
        gap = await store.get_complete_state(multiroom=True)
        assert gap.zones['living'].average_volume_db == -72.5

    async def test_a_zone_without_the_local_speaker_has_nothing_to_fall_back_on(self, store):
        gap = await store.get_complete_state(multiroom=True)
        assert gap.zones['office'].average_volume_db == DEFAULT_VOLUME_DB

    async def test_the_figure_is_the_playing_rooms_once_one_is_admitted(self, store):
        """The fallback never outlives the gap: one room online and the
        figure is that room's level, the local speaker's notwithstanding."""
        world(store).online.add(self.SOFA)
        state = await store.get_complete_state(multiroom=True)
        assert state.global_volume_db == -48.0
        assert state.zones['living'].average_volume_db == -48.0

    async def test_a_speaker_muted_in_direct_stays_muted_in_the_gap(self, store):
        """The mute is counted over the rooms the level is: in the gap, the
        local speaker. Counted over no room, it read unmuted beside the local
        speaker's level, and the AirPlay sender was told so."""
        await store.set_client_mute(self.LOCAL, True)
        direct = await store.get_complete_state(multiroom=False)
        gap = await store.get_complete_state(multiroom=True)
        assert direct.global_mute is True
        assert gap.global_mute is True
        assert gap.zones['living'].all_muted is True
