"""What the volume state publishes while multiroom is toggled.

A toggle moves the registry and the mode at different moments: leaving, the
local snapclient stops and goes offline while the mode is still multiroom, and
the state published on that event counted the satellites alone — measured on
the unit, -66.2 -> -63.0 -> -72.5 dB, a level no room was at. Every screen, the
Milo-Mac and Milo-iOS sliders and the AirPlay sender's slider read that state.
AudioRoutingService holds the registry's publications for the toggle
(`registry_publications_held`); these tests drive the registry the way
snapserver does and read what went out.
"""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from backend.core.multiroom.models import RegistryEventType
from backend.core.volume import VolumeService
from backend.tests.volume_world import Registry

LOCAL, DESK, SOFA = "local", "desk", "sofa"
LEVELS = {LOCAL: -72.5, DESK: -78.0, SOFA: -48.0}


async def _settle() -> None:
    """Let the spawned publication tasks run."""
    for _ in range(10):
        await asyncio.sleep(0)


class World:
    """The registry, the routing mode and what went out on the wire."""

    def __init__(self):
        self.registry = Registry(online=LEVELS, known=LEVELS, local=[LOCAL])
        self.multiroom = True
        self.state_machine = Mock(broadcast=AsyncMock())

    @property
    def published(self) -> list:
        return [call.args[0] for call in self.state_machine.broadcast.call_args_list]

    async def goes_offline(self, *macs: str) -> None:
        """A snapclient leaves: the registry flips it and tells its subscribers."""
        for mac in macs:
            self.registry.online.discard(mac)
            for callback in list(self.registry.subscribers):
                await callback(RegistryEventType.CLIENT_UPDATED, {"mac_id": mac})
        await _settle()


@pytest.fixture
async def world():
    world = World()
    volume = {"limit_min_db": -78.0, "limit_max_db": -2.0, "step_rotary_db": 1.0,
              "step_bt_remote_db": 2.0, "step_ir_remote_db": 2.0,
              "startup_volume_db": -56.0, "restore_last_volume": True}
    settings = Mock(get_setting=AsyncMock(side_effect=lambda key: volume if key == "volume" else None))
    service = VolumeService(state_machine=world.state_machine, snapcast_service=Mock(),
                            settings_service=settings)
    service.set_routing_service(Mock(get_state=lambda: {"multiroom_enabled": world.multiroom}))
    service.attach_registry(world.registry)
    assert await service.initialize()
    for mac, level in LEVELS.items():
        # Announced as snapserver does: the store learns the local speaker by
        # its 127.0.0.1, then each room holds the level it was left at.
        client = {"ip": "127.0.0.1" if mac == LOCAL else "192.168.1.10"}
        for callback in list(world.registry.subscribers):
            await callback(RegistryEventType.CLIENT_CONNECTED, {"mac_id": mac, "client": client})
        await service.state_store.register_client(mac, level)
    # The startup broadcast goes out 0.5 s after initialize (direct boot):
    # past it, whatever is published is the test's.
    await asyncio.sleep(0.6)
    await service.broadcast_volume_state(display="none")
    world.service = service
    world.state_machine.broadcast.reset_mock()
    yield world
    await service.cleanup()


async def test_leaving_multiroom_publishes_no_state_halfway(world):
    async with world.service.registry_publications_held():
        await world.goes_offline(LOCAL)            # snapclient stops first
        assert world.published == []
        world.multiroom = False                    # then the mode is direct
        await world.goes_offline(DESK, SOFA)
        assert world.published == []

    (state,) = world.published
    assert state.multiroom_enabled is False
    assert state.state["global_volume_db"] == LEVELS[LOCAL]


async def test_the_toggles_own_publication_is_not_sent_twice(world):
    """`update_volume_mode` publishes inside the hold; what was held is the
    same state by the end, and goes out once."""
    async with world.service.registry_publications_held():
        world.multiroom = False
        await world.goes_offline(LOCAL, DESK, SOFA)
        await world.service.update_volume_mode(False)

    assert len(world.published) == 1


async def test_a_toggle_that_held_nothing_publishes_nothing(world):
    async with world.service.registry_publications_held():
        pass
    assert world.published == []


async def test_outside_a_toggle_a_room_leaving_is_published_at_once(world):
    """The hold is the toggle's only: a satellite unplugged leaves every
    screen on the average without it, as it always did."""
    await world.goes_offline(SOFA)
    (state,) = world.published
    assert state.state["global_volume_db"] == pytest.approx((LEVELS[LOCAL] + LEVELS[DESK]) / 2)
