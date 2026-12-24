"""
How a level moves: a zone or the house moving together, each room stopping at
a limit on its own, the door every level leaves through, and the per-speaker
sender behind that door.

What breaks when these fail:
- a zone with one room at the floor cannot be turned down at all, or a zone
  slider released at the bottom jumps back up because its average landed short;
- two gestures in flight together lose one of them (ten +2 dB steps landed as
  one while the store was written only after the hardware answered);
- a satellite ends at an older level than the one Milō shows, because two
  commands overtook each other or a retry re-sent a stale one;
- a speaker plays a level outside the operator's limits.

The outside world is the router (local CamillaDSP or a satellite's HTTP API);
every assertion is on what reached it, or on what the store holds. No clock is
measured: speakers that must be slow are held on an event and released.
"""
import asyncio
import logging
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI

from backend.api.volume import create_volume_router
from backend.core.equalizer.client_proxy import CommandNotApplied, SatelliteUnreachable
from backend.core.models.volume import VolumeConfig
from backend.core.volume import EqualizerController, VolumeService, VolumeStateStore
from backend.tests.volume_world import Registry
from backend.core.volume.equalizer_controller import Delivery
from backend.core.volume.state import StoredLevel

LIMITS = VolumeConfig(limit_min_db=-78.0, limit_max_db=-8.0, startup_volume_db=-60.0,
                      restore_last_volume=False)
LOCAL = "local-mac"


@pytest.fixture(autouse=True)
def _last_volume_in_tmp(tmp_path, monkeypatch):
    """The store persists for real, into the test's own directory."""
    monkeypatch.setattr(VolumeStateStore, "STORAGE_PATH", tmp_path / "last_volume.json")


class Router:
    """The outside world behind the door: records what each speaker receives.

    Commands to a speaker in `hold` wait until `release` is set; `answer` (and
    `mute_answer` for the mute) maps a speaker to the router result it gets
    back, or to the exception it raises. A refusal is always an exception, the
    router's one shape: `SatelliteUnreachable` from the proxy on any answer but
    a 200, `CommandNotApplied` from the local DSP.
    """

    def __init__(self):
        self.received = []
        self.muted = []
        self.hold = set()
        self.release = asyncio.Event()
        self.answer = {}
        self.mute_answer = {}
        self.in_flight = {}
        self.peak_in_flight = 0

    @staticmethod
    def _reply(table, mac_id):
        reply = table.get(mac_id, {"status": "success"})
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def set_volume(self, mac_id, volume_db, force=False):
        self.in_flight[mac_id] = self.in_flight.get(mac_id, 0) + 1
        self.peak_in_flight = max(self.peak_in_flight, self.in_flight[mac_id])
        try:
            if mac_id in self.hold:
                await self.release.wait()
            self.received.append((mac_id, volume_db))
            return self._reply(self.answer, mac_id)
        finally:
            self.in_flight[mac_id] -= 1

    async def set_mute(self, mac_id, muted, force=False):
        self.muted.append((mac_id, muted))
        return self._reply(self.mute_answer, mac_id)

    def last(self, mac_id):
        values = [volume for mac, volume in self.received if mac == mac_id]
        return values[-1] if values else None


SAT_IP = "192.168.1.10"


def refused_by_local_dsp():
    """What the router raises when this unit's CamillaDSP refused."""
    return CommandNotApplied("The local CamillaDSP refused the volume")


def refused_by_satellite():
    """What the proxy raises when a satellite answers and refuses: its route
    answers 400 when its CamillaDSP did not take the command."""
    return SatelliteUnreachable(SAT_IP, "Client error: 400", status_code=400)


def satellite_out_of_reach():
    """What the proxy raises when nothing answered at all."""
    return SatelliteUnreachable(SAT_IP, f"Cannot reach client {SAT_IP}", status_code=503)


async def settle():
    """Let the per-speaker senders drain: they run as their own tasks."""
    for _ in range(20):
        await asyncio.sleep(0)


def make_service(levels, online, multiroom=True, router=None, local=LOCAL, **config):
    """A VolumeService over `levels` ({mac: dB}), `online` reachable, the door
    wired to `router`."""
    settings = Mock()
    settings.invalidate_cache = Mock()
    settings.get_setting = AsyncMock(return_value=None)
    settings.set_setting = AsyncMock()
    registry = Registry(online=online, known=levels)
    service = VolumeService(
        state_machine=Mock(broadcast=AsyncMock()),
        snapcast_service=Mock(),
        settings_service=settings,
        camilladsp_service=Mock(
            is_volume_control_available=Mock(return_value=True),
            wait_for_connection=AsyncMock(return_value=True),
        ),
    )
    service._volume_config = VolumeConfig(**{**vars(LIMITS), **config})
    service._state_store.set_volume_config(service._volume_config)
    service._routing_service = Mock(get_state=Mock(return_value={"multiroom_enabled": multiroom}))
    service._client_registry = registry
    service._state_store.set_registry(registry)
    service._equalizer_controller.set_registry(registry)
    service._equalizer_controller._router = router or Router()
    service._state_store._local_mac_id = local
    service._state_store._clients = {
        mac: StoredLevel(volume_db=level, mute=False)
        for mac, level in levels.items()
    }
    return service


def zone(service, members):
    service._client_registry.zone("z", members, name="Z")


def level(service, mac):
    return service._state_store.get_client_volume(mac)


# ============================================================================
# What the screens are sent
# ============================================================================

async def test_the_multiroom_state_every_screen_and_phone_reads():
    """The snapshot Milo-Mac (`MultiroomVolume`), the web UI and the push
    service decode: levels as stored, availability, the zone average over its
    reachable members, a zone muted when every reachable member is."""
    service = make_service({LOCAL: -40.0, "sat": -50.0, "away": -60.0}, online=[LOCAL, "sat"])
    zone(service, ["sat", "away"])
    await service._state_store.set_client_mute("sat", True)

    state = (await service.get_volume_state()).to_dict()

    assert state == {
        "mode": "multiroom", "global_volume_db": -45.0, "global_volume": 0.4714,
        "global_mute": False, "limit_min_db": -78.0, "limit_max_db": -8.0,
        "volume_control": True, "any_volume_control": True,
        "clients": {
            LOCAL: {"volume_db": -40.0, "volume": 0.5429, "mute": False, "available": True,
                    "volume_control": True},
            "sat": {"volume_db": -50.0, "volume": 0.4, "mute": True, "available": True,
                    "volume_control": True},
            "away": {"volume_db": -60.0, "volume": 0.2571, "mute": False, "available": False,
                     "volume_control": True},
        },
        "zones": {"z": {"id": "z", "name": "Z", "client_ids": ["sat", "away"],
                        "average_volume_db": -50.0, "all_muted": True}},
    }


async def test_the_direct_state_is_the_local_speaker_alone():
    """In direct mode the global level is the local speaker's own, whatever
    the satellites the store still holds are at — and it is the one speaker
    published available, though the registry holds it offline (no snapclient
    runs). Published unavailable, the lock screen, which draws a slider for the
    available speakers only, had nothing to draw. The registry still holding a
    satellite online from before the switch counts for nothing either: the
    zone's figures are the local speaker's alone."""
    service = make_service({LOCAL: -40.0, "sat": -50.0}, online=["sat"], multiroom=False)
    zone(service, [LOCAL, "sat"])

    state = (await service.get_volume_state()).to_dict()

    assert state == {
        "mode": "direct", "global_volume_db": -40.0, "global_volume": 0.5429,
        "global_mute": False, "limit_min_db": -78.0, "limit_max_db": -8.0,
        "volume_control": True, "any_volume_control": True,
        "clients": {
            LOCAL: {"volume_db": -40.0, "volume": 0.5429, "mute": False, "available": True,
                    "volume_control": True},
            "sat": {"volume_db": -50.0, "volume": 0.4, "mute": False, "available": False,
                    "volume_control": True},
        },
        "zones": {"z": {"id": "z", "name": "Z", "client_ids": [LOCAL, "sat"],
                        "average_volume_db": -40.0, "all_muted": False}},
    }


async def test_leaving_multiroom_unmutes_the_local_speaker_in_the_store_too():
    """The way to direct unmutes the local speaker, the only one left playing.
    Done on the hardware alone, the store kept the mute: every screen showed it
    muted while it played, and the next CamillaDSP reconnect or boot — both
    apply the stored mute — silenced it."""
    router = Router()
    service = make_service({LOCAL: -40.0, "sat": -50.0}, online=[LOCAL, "sat"],
                           multiroom=False, router=router)
    await service._state_store.set_client_mute(LOCAL, True)

    await service.update_volume_mode(False)

    assert service._state_store.get_client_mute(LOCAL) is False
    assert router.muted == [(LOCAL, False)]
    assert (await service.get_volume_state()).global_mute is False


# ============================================================================
# The registry changes what the screens are sent
# ============================================================================

async def _published_by_the_registry(change, started=True):
    """A VolumeService over the real ClientRegistryService, as dependencies.py
    wires it — with a second subscriber after it that yields, as the snapcast
    WS re-emit does, and a broadcast that yields too; `change(registry)` moves
    the registry. Answers the volume states broadcast afterwards."""
    from backend.core.models.ws_events import VolumeChanged
    from backend.core.multiroom.client_registry import ClientRegistryService

    settings = AsyncMock()
    settings.get_setting = AsyncMock(return_value=None)
    registry = ClientRegistryService(settings_service=settings)
    await registry.initialize()
    service = make_service({LOCAL: -40.0, "sat": -60.0}, online=[])
    service.attach_registry(registry)

    async def re_emit(event_type, data):
        await asyncio.sleep(0)

    registry.subscribe(re_emit)
    published = []

    async def broadcast(event):
        await asyncio.sleep(0)
        if isinstance(event, VolumeChanged):
            published.append(event.state)

    service.state_machine.broadcast = broadcast
    service._started = started
    for mac, ip in ((LOCAL, "127.0.0.1"), ("sat", "192.168.1.60")):
        await registry.register_client(mac, mac, ip)
        await registry.set_client_online(mac, True)
    await settle()
    published.clear()

    await change(registry)
    await settle()
    return published


async def test_a_client_that_drops_is_published_gone_from_the_average():
    """Nothing published a client going offline: every screen kept it
    available and kept an average it no longer counts in, until the next move."""
    states = await _published_by_the_registry(
        lambda registry: registry.set_client_online("sat", False))

    assert len(states) == 1
    assert states[0]["clients"]["sat"]["available"] is False
    assert states[0]["global_volume_db"] == -40.0


async def test_a_client_handed_to_its_amp_is_published():
    """`volume_control` feeds `any_volume_control`, which the Dock and the iOS
    widget read; changing it published nothing."""
    states = await _published_by_the_registry(
        lambda registry: registry.update_client("sat", volume_control=False))

    assert len(states) == 1
    assert states[0]["clients"]["sat"]["volume_control"] is False


async def test_a_new_zone_is_published_with_its_figures():
    """A zone created had no average on any screen until a volume moved."""
    states = await _published_by_the_registry(
        lambda registry: registry.create_zone("z", "Salon", [LOCAL, "sat"]))

    assert states and states[-1]["zones"]["z"]["average_volume_db"] == -50.0


async def test_an_edit_the_volume_state_does_not_hold_publishes_nothing():
    """A trim or a delay is a client property the volume state does not carry:
    a slider dragged across it sent a full volume state per step to every
    screen, and woke the push coalescer each time, for nothing that moved."""
    async def edit(registry):
        await registry.set_client_gain("sat", 3.0)
        await registry.set_client_delay("sat", 40)

    assert await _published_by_the_registry(edit) == []


async def test_a_state_already_sent_is_not_sent_again():
    """The admission publishes the state its registry event already did."""
    service = make_service({LOCAL: -40.0}, online=[LOCAL])

    await service.broadcast_volume_state(display="none")
    await service.broadcast_volume_state(display="none")
    await service.broadcast_volume_state(display="bar")  # a shown change always goes out
    await service.broadcast_volume_state(display="panel")

    assert service.state_machine.broadcast.await_count == 3


async def test_a_state_listener_hears_each_state_that_goes_out_and_only_those():
    """AirPlay moves the sender's slider from it: a state not sent again is a
    level both sliders already show, and the listener reads the level the
    screens were sent, not one recomputed beside it."""
    service = make_service({LOCAL: -40.0}, online=[LOCAL])
    heard = []
    service.add_state_listener(lambda level, muted: heard.append((level, muted)))

    await service.broadcast_volume_state(display="none")
    await service.broadcast_volume_state(display="none")

    sent = service.state_machine.broadcast.await_args_list[0].args[0].state
    assert heard == [(sent["global_volume"], sent["global_mute"])]


async def test_two_broadcasts_of_one_state_in_flight_together_send_it_once():
    """The admission's broadcast and the one its registry event raises run
    together; each sends while the other's send is still in flight."""
    service = make_service({LOCAL: -40.0}, online=[LOCAL])

    async def broadcast(event):
        await asyncio.sleep(0)

    service.state_machine.broadcast = AsyncMock(side_effect=broadcast)

    await asyncio.gather(service.broadcast_volume_state(display="none"),
                         service.broadcast_volume_state(display="none"))

    assert service.state_machine.broadcast.await_count == 1


async def test_nothing_is_published_before_the_service_has_started():
    """The registry's boot sweep can come first; a state published then would
    carry defaults — `any_volume_control` among them, which the widget draws."""
    states = await _published_by_the_registry(
        lambda registry: registry.set_client_online("sat", False), started=False)

    assert states == []


# ============================================================================
# A zone's mute
# ============================================================================

async def test_a_zone_mute_is_one_request_stored_for_every_member_and_broadcast_once():
    """The web UI muted a zone with one PATCH per member, each broadcast, the
    offline members included. One call now: every member stores the mute (the
    away one takes it at its admission), only the reachable ones are sent it —
    one whose amp owns its level included, since a mute is not a level — and
    the screens hear of it once."""
    router = Router()
    service = make_service({LOCAL: -40.0, "amp": -40.0, "away": -40.0}, online=[LOCAL, "amp"],
                           router=router)
    service._client_registry.dac.add("amp")
    zone(service, [LOCAL, "amp", "away"])

    assert await service.set_zone_mute("z", True) == {}
    await settle()

    assert all(service._state_store.get_client_mute(mac) for mac in (LOCAL, "amp", "away"))
    assert sorted(router.muted) == [("amp", True), (LOCAL, True)]
    assert service.state_machine.broadcast.await_count == 1


async def test_a_zone_of_dac_speakers_reads_muted_once_muted():
    """A zone mute mutes a member whose amp owns its level, so `all_muted`
    counts it. Counted out, a zone of such speakers read unmuted for ever, and
    the zone toggle, which sends the opposite of what it reads, could only mute."""
    service = make_service({"amp1": -40.0, "amp2": -40.0}, online=["amp1", "amp2"])
    service._client_registry.dac |= {"amp1", "amp2"}
    zone(service, ["amp1", "amp2"])

    await service.set_zone_mute("z", True)

    assert (await service.get_volume_state()).zones["z"].all_muted is True


# ============================================================================
# No step is lost
# ============================================================================

async def test_ten_steps_in_flight_together_all_land():
    """Ten +2 dB presses in flight at once move the house by 20 dB.

    Measured before the fix, with the real VolumeService in memory: +2, because
    every press read the levels before any had written them — the store was
    written only once the hardware answered. The satellite here answers only
    after all ten are in. Fails if a move reads a level another has not written.
    """
    router = Router()
    router.hold.add("sat")
    service = make_service({LOCAL: -60.0, "sat": -60.0}, online=[LOCAL, "sat"], router=router)

    presses = asyncio.gather(*[service.adjust_volume_db(2.0) for _ in range(10)])
    await settle()
    router.release.set()
    results = await presses
    await settle()

    assert all(results)
    assert level(service, LOCAL) == -40.0
    assert level(service, "sat") == -40.0
    assert router.last("sat") == -40.0


# ============================================================================
# The per-speaker sender
# ============================================================================

@pytest.fixture
def controller():
    ctrl = EqualizerController(equalizer_router=Router(), clamp=LIMITS.clamp)
    ctrl._timeout = 0.05
    return ctrl


async def test_a_burst_reaches_a_speaker_as_two_commands_ending_on_its_last_value(controller):
    """While one command is in flight, the next ones wait and only the latest leaves.

    Consumer: the rotary and the dock, whose steps outrun a satellite's round
    trip. Fails if the speaker is sent every intermediate value, or not the last.
    """
    router = controller._router
    router.hold.add("sat")
    futures = [controller.submit_volume("sat", -50.0)]
    await settle()  # the first command is in flight
    futures += [controller.submit_volume("sat", value) for value in (-49.0, -48.0, -47.0, -46.0)]
    await settle()
    router.release.set()

    assert await asyncio.gather(*futures) == [Delivery.APPLIED] * 5
    assert router.received == [("sat", -50.0), ("sat", -46.0)]


async def test_commands_to_one_speaker_never_overlap_and_keep_their_order(controller):
    """A speaker never has two commands in flight, so none can overtake another.

    Two pooled connections could deliver an older level after a newer one, and
    the satellite would end where the store does not say. Fails if two commands
    to one speaker are ever in flight together, or if it ends anywhere but on
    the last value submitted.
    """
    router = controller._router
    router.hold.add("sat")
    submitted = []
    for burst in range(4):
        for step in range(3):
            submitted.append(-70.0 + burst * 3 + step)
            controller.submit_volume("sat", submitted[-1])
        await settle()
        router.release.set()
        await settle()
        router.release.clear()
    router.release.set()
    await settle()

    assert router.peak_in_flight == 1
    received = [volume for _, volume in router.received]
    assert received == sorted(received), "a later value arrived before an earlier one"
    assert received[-1] == submitted[-1]


async def test_a_retry_carries_the_value_that_is_current_when_it_leaves(controller, monkeypatch):
    """A command that timed out is retried with the latest value, never the stale one.

    The previous retry re-sent what the first attempt carried: after a slow
    spell, a satellite could be left at a level from before the last gesture.
    """
    monkeypatch.setattr(EqualizerController, "RETRY_DELAY", 0)
    router = controller._router
    router.hold.add("sat")
    first = controller.submit_volume("sat", -50.0)
    await settle()  # the first attempt is in flight, and will time out
    controller.submit_volume("sat", -40.0)
    router.hold.clear()

    await first

    assert router.received[0] == ("sat", -40.0)
    assert router.last("sat") == -40.0


async def test_a_sender_cancelled_before_it_starts_answers_and_frees_its_speaker(controller):
    """Shutdown can cancel a sender before its first step.

    Its cleanup never runs then, and the channel kept a dead task: the caller
    waited forever, and every later command to that speaker was never sent.
    """
    waiting = controller.submit_volume("sat", -50.0)
    await controller.cleanup()

    assert await waiting is Delivery.NOT_SENT
    assert await controller.submit_volume("sat", -40.0) is Delivery.APPLIED
    assert controller._router.last("sat") == -40.0


async def test_a_slow_satellite_holds_back_neither_the_local_speaker_nor_the_move():
    """A move waits for the local speaker only; the satellites converge on their own.

    The rotary's accumulator waits for each move before sending the next batch,
    so a move that waited for the slowest satellite slowed the local speaker
    down with it. The satellite here never answers during the move.
    """
    router = Router()
    router.hold.add("sat")
    service = make_service({LOCAL: -60.0, "sat": -60.0}, online=[LOCAL, "sat"], router=router)

    assert await service.adjust_volume_db(3.0) is True
    assert router.received == [(LOCAL, -57.0)]

    router.release.set()
    await settle()
    assert router.last("sat") == -57.0


async def test_a_speaker_that_refuses_keeps_the_level_asked_and_is_reported_once(caplog):
    """A refusal is logged once per spell, and the level asked for is kept.

    A satellite answers a refusal after caching the value, and applies it when
    its CamillaDSP comes back — so the level asked for is the one it will play.
    A turn of the knob against a refusing speaker must not log every step, and
    the one line is an error, so the banner fires.
    """
    router = Router()
    router.answer["sat"] = refused_by_satellite()
    service = make_service({LOCAL: -60.0, "sat": -60.0}, online=[LOCAL, "sat"], router=router)

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            await service.adjust_volume_db(1.0)
            await settle()

    assert level(service, "sat") == -57.0
    reported = [r for r in caplog.records if "not applied to sat" in r.getMessage()]
    assert [r.levelno for r in reported] == [logging.ERROR]
    assert not [r for r in caplog.records if "Failed to set volume for sat" in r.getMessage()]


async def test_a_new_session_with_a_speaker_reports_its_first_refusal_again(controller, caplog):
    """A spell of refusals ends at the next admission, not only at a success.

    A satellite that refused once, went away, and came back hours later with a
    new fault would otherwise refuse in silence for as long as the process ran.
    The admission's own refusal is not the news — its CamillaDSP may still be
    starting — so the next ordinary one is.
    """
    controller._router.answer["sat"] = refused_by_satellite()

    with caplog.at_level(logging.ERROR):
        await controller.submit_volume("sat", -50.0)
        await controller.submit_volume("sat", -49.0)
        await controller.submit_volume("sat", -48.0, force=True)  # its admission
        await controller.submit_volume("sat", -47.0)

    assert len([r for r in caplog.records if "not applied to sat" in r.getMessage()]) == 2


async def test_a_satellite_refusal_is_logged_once_at_error(controller, caplog):
    """A satellite that answers and refuses is reported like the local DSP: once, at error.

    The proxy raises on its 400, and the sender used to take that for an
    unreachable host: a warning on every step of the knob and never a banner,
    for a speaker that is online and silently not following the house or its
    zone. Volume and mute are two spells of their own.
    """
    router = controller._router
    router.answer["sat"] = refused_by_satellite()
    router.mute_answer["sat"] = refused_by_satellite()

    with caplog.at_level(logging.WARNING):
        for step in range(3):
            assert await controller.submit_volume("sat", -50.0 + step) is Delivery.REFUSED
            assert await controller.submit_mute("sat", step % 2 == 0) is Delivery.REFUSED

    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 2
    assert errors[0].startswith("Volume not applied to sat")
    assert errors[1].startswith("Mute not applied to sat")
    assert not [r for r in caplog.records if r.getMessage().startswith("Failed to set")]


@pytest.mark.parametrize("what", ["volume", "mute"])
@pytest.mark.parametrize("raised, force", [
    (refused_by_satellite, True),
    (satellite_out_of_reach, False),
], ids=["admission-refused", "out-of-reach"])
async def test_an_admission_refusal_stays_a_warning(controller, caplog, what, raised, force):
    """An admission's refusal, or a satellite out of reach, is a warning and no banner.

    The admission sends while the satellite's CamillaDSP may still be starting,
    and every call answers 400 until it is up — the server retries, and the
    triage reads this exact line as that recovery (known entry
    `satellite-reconnect-400`). A satellite nothing answered for is not
    refusing anything. A banner for either would fire at every reconnection.
    """
    router = controller._router
    error = raised()
    (router.answer if what == "volume" else router.mute_answer)["sat"] = error
    submit = controller.submit_volume if what == "volume" else controller.submit_mute

    with caplog.at_level(logging.WARNING):
        assert not await submit("sat", -50.0 if what == "volume" else True, force=force)

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [f"Failed to set {what} for sat: {error.detail}"]
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("what", ["volume", "mute"])
async def test_a_refusing_satellite_readmitted_every_sweep_is_reported_once(
    controller, caplog, what
):
    """An admission refused again and again is one warning, until a command lands.

    A satellite whose CamillaDSP stays down is listed by snapserver and refused
    at every reconcile sweep, every 30 s: a line per forced send was a line per
    pass for as long as the outage lasted. A command applied ends the spell, so
    the next outage is news again.
    """
    router = controller._router
    table = router.answer if what == "volume" else router.mute_answer
    submit = controller.submit_volume if what == "volume" else controller.submit_mute
    value = -50.0 if what == "volume" else True

    def reported():
        return [r for r in caplog.records
                if r.levelno >= logging.WARNING and r.getMessage().startswith("Failed to set")]

    with caplog.at_level(logging.WARNING):
        table["sat"] = refused_by_satellite()
        for _ in range(4):
            assert await submit("sat", value, force=True) is Delivery.REFUSED
        assert len(reported()) == 1

        del table["sat"]
        assert await submit("sat", value, force=True) is Delivery.APPLIED

        table["sat"] = refused_by_satellite()
        assert await submit("sat", value, force=True) is Delivery.REFUSED
        assert await submit("sat", value, force=True) is Delivery.REFUSED

    assert len(reported()) == 2


async def test_a_move_the_local_speaker_refused_is_still_shown():
    """The levels were written and the satellites sent theirs; every screen must see it.

    The broadcast used to follow success only, so a local refusal left the web
    UI, Milo-Mac and Milo-iOS on the old levels of rooms that had moved.
    """
    router = Router()
    router.answer[LOCAL] = refused_by_local_dsp()
    service = make_service({LOCAL: -60.0, "sat": -60.0}, online=[LOCAL, "sat"], router=router)

    assert await service.set_volume_db(-50.0) is False

    service.state_machine.broadcast.assert_awaited()
    event = service.state_machine.broadcast.await_args_list[-1].args[0]
    assert event.state["clients"]["sat"]["volume_db"] == -50.0


@pytest.mark.parametrize("move", [
    lambda service: service.apply_zone_volume_delta("z", -6.0),
    lambda service: service.set_zone_volume("z", -66.0),
], ids=["delta", "level"])
@pytest.mark.parametrize("refused", [True, False], ids=["refused", "taken"])
async def test_a_zone_move_the_local_speaker_refused_reports_failure(move, refused):
    """A zone move says whether the local speaker took it, and is shown either way.

    Consumer: `PATCH /api/volume/zone/{id}` (Milo-Mac's zone slider, the web
    one). The zone move dropped the verdict `_move` returns, so the route
    answered success for a level the local speaker refused, where `/adjust` and
    `/client/mac` answer an error for the same refusal. The levels are written
    and the satellites sent theirs all the same, so the state still goes out.
    """
    router = Router()
    if refused:
        router.answer[LOCAL] = refused_by_local_dsp()
    service = make_service({LOCAL: -60.0, "sat": -60.0}, online=[LOCAL, "sat"], router=router)
    zone(service, [LOCAL, "sat"])

    ok, _, _ = await move(service)

    assert ok is not refused
    assert level(service, "sat") == -66.0
    event = service.state_machine.broadcast.await_args_list[-1].args[0]
    assert event.state["clients"]["sat"]["volume_db"] == -66.0


async def test_a_move_landing_during_the_boot_push_is_not_overwritten():
    """The boot push stores before it sends, like every move.

    It used to write the store after the hardware answered, with the level it
    had read before: a rotary step landing in between was erased from the store
    while the speaker kept playing it.
    """
    router = Router()
    router.hold.add("sat")
    service = make_service({LOCAL: -60.0, "sat": -60.0}, online=[LOCAL, "sat"], router=router,
                           restore_last_volume=True)
    service._equalizer_controller.set_equalizer_mute = AsyncMock(return_value=True)
    service._equalizer_controller.set_equalizer_gain = AsyncMock(return_value=True)

    push = asyncio.ensure_future(service.push_volume_to_all_clients())
    await settle()
    await service.adjust_volume_db(2.0)
    router.release.set()
    await push
    await settle()

    assert level(service, "sat") == -58.0
    assert router.last("sat") == -58.0


@pytest.mark.parametrize("apply", ["reapply_current_volume", "_apply_startup_volume"])
async def test_a_mute_pressed_while_the_local_daemon_is_restored_holds(apply):
    """CamillaDSP came back and its level is on the way: the owner mutes the room.

    The mute read before that round trip was sent after it, so the room played
    while the store, the kiosk and the apps all showed it muted.
    """
    router = Router()
    router.hold.add(LOCAL)
    service = make_service({LOCAL: -40.0}, online=[LOCAL], router=router, restore_last_volume=True)
    sent = []
    service._equalizer_controller.set_equalizer_mute = AsyncMock(
        side_effect=lambda _mac, muted, **_: sent.append(muted) or True)
    service._equalizer_controller.set_equalizer_gain = AsyncMock(return_value=True)

    restoring = asyncio.ensure_future(getattr(service, apply)())
    await settle()
    assert not sent, "the level must still be on its way when the mute is pressed"
    await service.set_client_mute(LOCAL, True)
    router.release.set()
    await restoring

    assert len(sent) >= 2 and sent[-1] is True


async def test_the_boot_push_keeps_a_level_chosen_since_the_startup():
    """With "restore the last volume" off, the store holds the startup level from
    its load. A room lowered before the push leaves was sent back up to it."""
    router = Router()
    service = make_service({LOCAL: -60.0, "sat": -60.0}, online=[LOCAL, "sat"], router=router,
                           restore_last_volume=False, startup_volume_db=-30.0)

    await _boot_push(service)
    await settle()

    assert router.last("sat") == -60.0
    assert level(service, "sat") == -60.0


# ============================================================================
# A group moves together; each room stops at a limit on its own
# ============================================================================

@pytest.mark.parametrize("level_db, delta, expected", [
    (-40.0, 10.0, -30.0),    # inside the range: the delta passes whole
    (-12.0, 10.0, -8.0),     # up: stops at the maximum
    (-70.0, -10.0, -78.0),   # down: stops at the minimum
    (-78.0, -5.0, -78.0),    # already at the floor: stays
], ids=["inside", "up", "down", "at-floor"])
def test_move_level(level_db, delta, expected):
    """One room's share of a group move: the delta, stopped at the limits."""
    assert LIMITS.move_level(level_db, delta) == expected


@pytest.mark.parametrize("levels, target", [
    ([-40.0, -50.0], -55.0),          # no room meets a limit: the plain difference
    ([-40.0, -50.0, -60.0], -70.0),   # the quietest stops at -78 on the way
    ([-40.0, -78.0], -78.0),          # one room at the floor, the zone to the floor
    ([-10.0, -30.0, -50.0], -8.0),    # every room meets the ceiling
], ids=["free", "one-stops", "to-the-floor", "to-the-ceiling"])
def test_delta_to_average_lands_the_average_on_the_target(levels, target):
    """The delta an absolute move takes lands the average exactly where it was asked.

    `target - average` lands short as soon as a room stops at a limit, and the
    zone slider released there jumps back to where the average really went.
    """
    delta = LIMITS.delta_to_average(levels, target)
    moved = [LIMITS.move_level(level, delta) for level in levels]
    assert sum(moved) / len(moved) == pytest.approx(target)


async def test_a_zone_with_a_room_at_the_floor_still_goes_down():
    """A zone whose quietest room already sits at the minimum still turns down.

    Consumer: the zone slider on the multiroom screen. When the whole zone
    stopped at its first room's limit, one room at the floor froze the zone:
    the slider could not go below where the loudest room was.
    """
    router = Router()
    service = make_service({"a": -40.0, "b": -78.0}, online=["a", "b"], router=router, local=None)
    zone(service, ["a", "b"])

    await service.apply_zone_volume_delta("z", -10.0)
    await settle()
    assert [level(service, m) for m in "ab"] == [-50.0, -78.0]

    await service.set_zone_volume("z", -78.0)
    await settle()
    assert [level(service, m) for m in "ab"] == [-78.0, -78.0]
    assert [router.last(m) for m in "ab"] == [-78.0, -78.0]


async def test_a_zone_level_is_reached_although_a_room_stops_on_the_way():
    """A zone asked for a level lands on it, the rooms that stopped included.

    The slider sends a level and shows the average the server answers: an
    average landing short of what was asked makes the thumb jump back.
    """
    service = make_service({"a": -40.0, "b": -50.0, "c": -60.0}, online=["a", "b", "c"],
                           local=None)
    zone(service, ["a", "b", "c"])

    _, average, applied = await service.set_zone_volume("z", -70.0)

    assert [level(service, m) for m in "abc"] == [-61.0, -71.0, -78.0]
    assert average == pytest.approx(-70.0)
    assert applied == pytest.approx(-21.0)


async def test_the_house_going_up_stops_each_room_at_the_maximum():
    """Going up, a room meeting the ceiling stops there and the others go on."""
    service = make_service({LOCAL: -12.0, "sat": -40.0}, online=[LOCAL, "sat"])

    await service.adjust_volume_db(10.0)

    assert level(service, LOCAL) == -8.0
    assert level(service, "sat") == -30.0


async def test_the_house_going_down_reaches_the_minimum():
    """Going down, the knob keeps turning the house down until every room is at the floor."""
    service = make_service({LOCAL: -70.0, "sat": -76.0}, online=[LOCAL, "sat"])

    await service.adjust_volume_db(-10.0)

    assert level(service, LOCAL) == -78.0
    assert level(service, "sat") == -78.0


async def test_a_house_with_no_speaker_reachable_still_records_a_step():
    """With every speaker away, a relative step is still stored, within the limits.

    A delta needs no average; nothing reaches any speaker.
    """
    router = Router()
    service = make_service({"a": -40.0, "b": -70.0}, online=[], router=router, local=None)

    await service.adjust_volume_db(-10.0)
    await settle()

    assert level(service, "a") == -50.0
    assert level(service, "b") == -78.0
    assert router.received == []


async def test_a_room_that_is_away_moves_with_the_house_and_is_stored_only():
    """An absent room moves by the same delta, stops at the limits, and is sent nothing."""
    router = Router()
    service = make_service({LOCAL: -12.0, "sat": -30.0, "away": -10.0}, online=[LOCAL, "sat"],
                           router=router)

    await service.adjust_volume_db(10.0)
    await settle()

    assert level(service, LOCAL) == -8.0
    assert level(service, "sat") == -20.0
    assert level(service, "away") == -8.0
    assert router.last("away") is None


# ============================================================================
# The door: whatever reaches a speaker is inside the limits
# ============================================================================

async def _startup(service):
    await service._apply_startup_volume()


async def _boot_push(service):
    service._equalizer_controller.set_equalizer_mute = AsyncMock(return_value=True)
    service._equalizer_controller.set_equalizer_gain = AsyncMock(return_value=True)
    await service.push_volume_to_all_clients()


async def _admission(service):
    await service.equalizer_controller.set_equalizer_volume(
        LOCAL, service.volume_config.startup_volume_db, force=True
    )


async def _boot_push_of_a_new_speaker(service):
    """The push reads the setting only for a client the store does not hold."""
    service._state_store._clients.clear()
    await _boot_push(service)


@pytest.mark.parametrize("path", [_startup, _boot_push_of_a_new_speaker, _admission],
                         ids=["startup", "boot-push", "admission"])
async def test_a_startup_level_below_the_floor_is_played_at_the_floor(path):
    """startup_volume_db is checked against the limits when it is saved, not after.

    Raise the minimum above it, and every path that applies it — the local boot,
    the boot push, a client's admission — would send a level under the floor.
    The door clamps it, for every caller at once. Fails if any path sends it raw.
    """
    router = Router()
    service = make_service({LOCAL: -60.0}, online=[LOCAL], router=router, startup_volume_db=-90.0)

    await path(service)
    await settle()

    assert router.last(LOCAL) == -78.0


async def test_a_level_saved_under_older_limits_is_brought_into_them_at_load():
    """last_volume.json may hold a level the limits no longer allow (changed while
    the unit was off): the store brings it to the nearest limit as it loads it."""
    store = VolumeStateStore()
    store.set_volume_config(VolumeConfig(limit_min_db=-90.0, limit_max_db=-8.0))
    store._clients["room"] = StoredLevel(volume_db=-90.0)
    await store._persist_state_async()

    # Restoring, or the load would forget the level instead of clamping it.
    restored = VolumeStateStore()
    restored.set_volume_config(replace(LIMITS, restore_last_volume=True))
    await restored.initialize()

    assert restored.get_client_volume("room") == -78.0


# ============================================================================
# The routes a refusal answers through
# ============================================================================

SAT_MAC = "dc:a6:32:00:00:0b"


@pytest.mark.parametrize("path, body", [
    ("/api/volume/client/mac/dc:a6:32:00:00:0b", {"volume_db": -40.0}),
    ("/api/volume/client/mac/dc:a6:32:00:00:0b/mute", {"mute": True}),
    ("/api/volume/zone/z/mute", {"mute": True}),
], ids=["client volume", "client mute", "zone mute"])
async def test_a_refusal_answered_through_a_route_is_one_error_line(caplog, path, body):
    """Each PATCH a speaker refused is one ERROR record: not two, and not none.

    Each ERROR is a backend-error banner on every open screen and a line in
    errors.log. The route used to say the refusal again in its own words
    after EqualizerController had, so one refused mute raised two banners for
    one fact. And the controller's own line is once per spell — a spell that
    nothing ends when a satellite's CamillaDSP stops, comes back and stops
    again under a snapclient that stays connected, since the server sends
    nothing in between and readmits nobody: the second outage's refused
    request was a 502 with no line anywhere. So a route's request says its own
    refusal (`report=True`), once, and the route adds nothing.
    """
    router = Router()
    service = make_service({LOCAL: -60.0, SAT_MAC: -60.0}, online=[LOCAL, SAT_MAC], router=router)
    zone(service, [LOCAL, SAT_MAC])
    app = FastAPI()
    app.include_router(create_volume_router(service, service._client_registry))

    def errors():
        return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]

    with caplog.at_level(logging.WARNING):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://milo") as http:
            for outage in (1, 2):
                # Its CamillaDSP stops; between the two, it came back on its
                # own and the server sent it nothing.
                router.answer[SAT_MAC] = refused_by_satellite()
                router.mute_answer[SAT_MAC] = refused_by_satellite()
                response = await http.patch(path, json=body)
                await settle()

                assert response.status_code == 502, response.text
                assert "recorded but not applied" in response.json()["detail"]
                assert len(errors()) == outage, errors()
                assert SAT_MAC in errors()[-1]
                router.answer.pop(SAT_MAC)
                router.mute_answer.pop(SAT_MAC)


VOLUME_ROUTES = [
    ("/api/volume/client/mac/dc:a6:32:00:00:0b", {"volume_db": -40.0}, "Volume"),
    ("/api/volume/client/mac/dc:a6:32:00:00:0b/mute", {"mute": True}, "Mute"),
    ("/api/volume/zone/z/mute", {"mute": True}, "Mute"),
]


class _SilentRouter(Router):
    """A satellite whose packets are dropped: no refusal, no reset, no answer."""

    async def set_volume(self, mac_id, volume_db, force=False):
        if mac_id == SAT_MAC:
            await asyncio.sleep(3600)
        return await super().set_volume(mac_id, volume_db, force=force)

    async def set_mute(self, mac_id, muted, force=False):
        if mac_id == SAT_MAC:
            await asyncio.sleep(3600)
        return await super().set_mute(mac_id, muted, force=force)


@pytest.mark.parametrize("silent", [False, True], ids=["503 from the proxy", "no answer in time"])
@pytest.mark.parametrize("path, body, what", VOLUME_ROUTES,
                         ids=["client volume", "client mute", "zone mute"])
async def test_a_speaker_nothing_reached_is_answered_503_not_refused(
    caplog, monkeypatch, path, body, what, silent
):
    """A satellite registered online that nothing reached answers 503, and says so.

    Its milo-client restarting (an app update's trial), or its Wi-Fi gone for a
    second, while its snapclient holds on: the request never arrived, so the
    speaker cached nothing, and no admission runs to resend the level — it
    keeps the old one until the next change. Answered 502 "refused it, and
    applies it when its DSP is back", the screen promised a level the room
    would never play, while PUT …/mono on the same speaker at the same moment
    answered 503. And it is a warning, never the banner: a speaker unplugged
    is no fault of the appliance (api_error_handler's rule for the EQ) — also
    when its packets are dropped and the door's own wait ends first, which
    logged an ERROR under the same 503.
    """
    router = _SilentRouter() if silent else Router()
    service = make_service({LOCAL: -60.0, SAT_MAC: -60.0}, online=[LOCAL, SAT_MAC], router=router)
    service._equalizer_controller._timeout = 0.01
    monkeypatch.setattr(EqualizerController, "RETRY_DELAY", 0)
    zone(service, [LOCAL, SAT_MAC])
    if not silent:
        router.answer[SAT_MAC] = satellite_out_of_reach()
        router.mute_answer[SAT_MAC] = satellite_out_of_reach()
    app = FastAPI()
    app.include_router(create_volume_router(service, service._client_registry))

    with caplog.at_level(logging.WARNING):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://milo") as http:
            response = await http.patch(path, json=body)

    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert f"client {SAT_MAC} could not be reached" in detail, detail
    assert "refused" not in detail, detail
    # What it keeps is what was asked of it: a mute is no level.
    assert ("its level" in detail) == (what == "Volume"), detail
    assert not [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("path, body, what", VOLUME_ROUTES,
                         ids=["client volume", "client mute", "zone mute"])
async def test_a_speaker_that_refused_is_answered_502_recorded(path, body, what):
    """The other side of the line: a satellite that answered 400 holds the value
    for its DSP's return, and the 502 says exactly that, naming it."""
    router = Router()
    service = make_service({LOCAL: -60.0, SAT_MAC: -60.0}, online=[LOCAL, SAT_MAC], router=router)
    zone(service, [LOCAL, SAT_MAC])
    router.answer[SAT_MAC] = refused_by_satellite()
    router.mute_answer[SAT_MAC] = refused_by_satellite()
    app = FastAPI()
    app.include_router(create_volume_router(service, service._client_registry))

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://milo") as http:
        response = await http.patch(path, json=body)

    assert response.status_code == 502, response.text
    detail = response.json()["detail"]
    assert detail.startswith(f"{what} recorded but not applied"), detail
    assert f"client {SAT_MAC} refused it, and applies it when its DSP is back" in detail, detail
    assert "could not be reached" not in detail, detail


async def test_this_unit_that_does_not_answer_is_refused_not_unreached(caplog, monkeypatch):
    """This unit's CamillaDSP that does not answer in time is a refusal: 502,
    one ERROR line. It has no admission, so "could not be reached; it keeps
    its level until … its next admission" would promise it a push that never
    comes — it is re-applied from the store when its DSP is back."""

    class _SilentLocal(Router):
        async def set_volume(self, mac_id, volume_db, force=False):
            await asyncio.sleep(3600)

    this_unit = "dc:a6:32:00:00:01"
    service = make_service({this_unit: -60.0}, online=[this_unit], router=_SilentLocal(),
                           local=this_unit)
    service._client_registry.local.add(this_unit)
    service._equalizer_controller._timeout = 0.01
    monkeypatch.setattr(EqualizerController, "RETRY_DELAY", 0)
    app = FastAPI()
    app.include_router(create_volume_router(service, service._client_registry))

    with caplog.at_level(logging.WARNING):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://milo") as http:
            response = await http.patch("/api/volume/client/mac/dc:a6:32:00:00:01", json={"volume_db": -40.0})

    assert response.status_code == 502, response.text
    assert "could not be reached" not in response.json()["detail"]
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and this_unit in errors[0], errors
