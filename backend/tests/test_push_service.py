# backend/tests/test_push_service.py
"""When PushService pushes, to which tokens, and what it refuses to push.

The mock stands for APNs and for the token registry's storage; the service's
own decisions are never mocked. What these guard is the one failure mode that
cannot be observed from this side: Apple throttles an app that pushes too
often, and the degradation outlives the code change that caused it.
"""
import asyncio
import errno
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.core.models.volume import VolumeConfig
from backend.core.models.volume_state import ClientVolume, VolumeState
from backend.core.models.audio_wire import PositionAnchor
from backend.core.models.ws_events import (
    AudioStateChanged,
    SourcePosition,
    VolumeChanged,
)
from backend.core.push import token_registry as token_registry_module
from backend.core.push.apns_client import ApnsResult
from backend.core.push.payloads import build_attributes
from backend.core.push.models import ApnsEnvironment, PushToken, PushTokenKind
from backend.core.push.token_registry import PushTokenRegistry
from backend.core.state import AudioStateMachine
from backend.core.push.service import (
    END_ATTEMPTS,
    MIN_PUSH_INTERVAL_S,
    SESSION_IDLE_GRACE_S,
    START_REPORT_GRACE_S,
    UPDATE_ATTEMPTS,
    UPDATE_RETRY_S,
    PushService,
)


def session_of(title=None, phase="playing", **fields):
    """A live session as the state carries it."""
    return {"id": "s-1", "phase": phase, "title": title, "artist": None, "album": None,
            "artwork": None, "senders": [], "duration_ms": None, "position": None,
            **fields}


def resume_of(title, **fields):
    """A resume point as the state carries it."""
    return {"title": title, "artist": None, "album": None, "artwork": None,
            "duration_ms": None, "position_ms": None, **fields}


def state_of(source, session=None, resume=None, switching=False):
    """The audio state (GET /api/audio/state), the keys this service reads."""
    return {
        "source": source, "switching": switching,
        "service": "stopped" if source == "none" else "running",
        "service_error": None, "session": session, "controls": [],
        "resume": None if session else resume, "details": None,
    }


PLAYING = state_of("spotify", session_of(
    "T", artist="A", duration_ms=200000,
    position={"ms": 1000, "at": 1700000000.0, "rate": 1.0},
))
STOPPED = state_of("none")
# A gap INSIDE the playing source: still selected, no session, and nothing it
# would resume. What a source with no resume point looks like.
READY = state_of("spotify")
# A stop that left something behind: the mpv sources publish what a play press
# would bring back, so the card can hold the truth instead of a private copy
# of the last thing it was told.
RESUMABLE = state_of("radio", resume=resume_of(
    "FIP Jazz", album="FIP Jazz", artwork="/api/radio/images/7ff7.webp",
))
# What a source change leaves behind: ANOTHER source selected, no session
# under it, nothing to resume. The card sat on the previous source's track, paused.
SWITCHED = state_of("radio")
# A switch in flight.
SWITCHING = state_of("none", switching=True)


def playing_with(**fields):
    """PLAYING with its session's fields replaced."""
    return {**PLAYING, "session": {**PLAYING["session"], **fields}}


def a_state_event():
    """A `source/state` event, as the state machine builds it."""
    return AudioStateChanged(**AudioStateMachine().state().model_dump())


def past_the_grace(service):
    """Age the idle window so the next consideration is the one that ends it."""
    service._idle_since = time.time() - SESSION_IDLE_GRACE_S - 1


def tok(kind, value, session_id=None, device_id="phone-1"):
    return PushToken(token=value, kind=kind, environment=ApnsEnvironment.SANDBOX,
                     device_id=device_id, session_id=session_id, registered_at=1.0)


@pytest.fixture
def registry():
    held = {}
    reg = MagicMock()
    reg.held = held
    reg.tokens_for = lambda kind: [t for t in held.values() if t.kind == kind]
    reg.tokens_for_session = lambda sid: sorted(
        (t for t in held.values()
         if t.kind == PushTokenKind.SESSION and t.session_id == sid),
        key=lambda t: t.registered_at, reverse=True,
    )
    reg.token_for_session = lambda sid: next(iter(reg.tokens_for_session(sid)), None)
    reg.lost = set()
    reg.was_lost_to_reboot = lambda sid: sid in reg.lost
    reg.gone = set()
    reg.was_reported_gone = lambda sid: sid in reg.gone

    def _live_sessions(exclude):
        """Mirrors the real rule: a session belonging to a device that no longer
        holds a push-to-start token is an orphan, not a session. Oldest first."""
        live = {t.device_id for t in held.values()
                if t.kind == PushTokenKind.PUSH_TO_START}
        return sorted(
            (t for t in held.values()
             if t.kind == PushTokenKind.SESSION and t.device_id in live
             and t.session_id not in exclude),
            key=lambda t: t.registered_at,
        )

    reg.newest_session_token = lambda exclude=(): next(reversed(_live_sessions(exclude)), None)
    reg.newest_session_tokens = lambda exclude=(): list(
        {t.device_id: t for t in _live_sessions(exclude)}.values())
    # Tokens read from the file at boot: none unless a test says so.
    reg.from_disk = set()
    reg.registered_before_start = lambda token: token in reg.from_disk
    async def _unregister(token):
        return held.pop(token, None) is not None

    reg.unregister = _unregister
    reg.purge = AsyncMock(return_value=True)
    reg.mark_pushed = AsyncMock()
    return reg


@pytest.fixture
def apns():
    client = MagicMock()
    client.available = True
    client.clock_synchronized = AsyncMock(return_value=True)
    client.send = AsyncMock(return_value=ApnsResult(ok=True, status=200))
    return client


@pytest.fixture
def service(registry, apns):
    svc = PushService(token_registry=registry, apns_client=apns)
    machine = MagicMock()
    machine.get_current_state = MagicMock(return_value=dict(PLAYING))
    svc.set_state_machine(machine)
    svc.machine = machine
    return svc


def vol_state(any_volume_control=True, global_volume_db=-43.0):
    """A volume snapshot, varying only what a widget test is about.

    The limits are scaffolding: the widget signature does not read them, and
    `_devices` normalizes against `volume_config`, not against these.
    """
    return VolumeState(
        mode="multiroom",
        global_volume_db=global_volume_db,
        global_mute=False,
        limit_min_db=-78.0,
        limit_max_db=-8.0,
        any_volume_control=any_volume_control,
    )


@pytest.fixture
def with_volume(registry, apns):
    """A service that can answer the one question a widget asks of Milō.

    The bare `service` fixture deliberately has no volume service, which is
    what a host wired without one looks like; the widget signature is read
    from this side, so a test about it needs the seam present.
    """
    def build(**state):
        volume_service = MagicMock()
        volume_service.get_volume_state = AsyncMock(return_value=vol_state(**state))
        svc = PushService(token_registry=registry, apns_client=apns,
                          volume_service=volume_service)
        machine = MagicMock()
        machine.get_current_state = MagicMock(return_value=dict(PLAYING))
        svc.set_state_machine(machine)
        svc.machine = machine
        return svc
    return build


def sent_types(apns):
    return [c.args[2] for c in apns.send.await_args_list]


def sent_events(apns):
    return [c.args[1]["aps"].get("event") for c in apns.send.await_args_list
            if "event" in c.args[1]["aps"]]


def sent_sessions(apns):
    """The session id each push addressed, read from the attributes it carried.

    A renewal is only a retry if it names the session already held; a different
    id would be the rival session this whole area exists to avoid.
    """
    return [c.args[1]["aps"]["attributes"].get("id")
            for c in apns.send.await_args_list
            if "event" in c.args[1]["aps"]]


async def _settled(apns, deadline=3.0, settle=0.1, count=1):
    """Wait until `count` pushes have landed, then a little longer for one more.

    Polls rather than sleeping a fixed budget: the assertion that follows is
    always a COUNT, never a latency, so a slow machine makes this slower and
    never makes it wrong. A fixed sleep is the shape that goes red in CI and
    green here.
    """
    step = 0.01
    waited = 0.0
    while apns.send.await_count < count and waited < deadline:
        await asyncio.sleep(step)
        waited += step
    await asyncio.sleep(settle)   # room for one more push, if the code emits one


# How early asyncio may run a timer: its clock resolution, rounded far up.
CLOCK_SLACK_S = 0.001


class _ShiftedClock:
    """The `time` module, with clocks a test can move without waiting —
    asyncio keeps the real ones."""

    def __init__(self):
        self.shift = 0.0
        self.wall = 0.0

    def monotonic(self):
        return time.monotonic() + self.shift

    def time(self):
        return time.time() + self.wall

    def __getattr__(self, name):
        return getattr(time, name)


def _clocked(apns):
    """The monotonic time each push leaves at, as a list the sends fill in."""
    sent_at = []

    def send(*args, **kwargs):
        sent_at.append(time.monotonic())
        return ApnsResult(ok=True, status=200)

    apns.send.side_effect = send
    return sent_at


class TestTriggers:
    """Which events on the bus are worth a push."""

    def test_a_seek_marks_the_service_dirty(self, service):
        """A seek is the one move of the playhead iOS cannot compute.

        Between two pushes the lock screen extrapolates from the last anchor,
        so steady playback costs nothing. A seek made anywhere else — the
        Spotify app, Milō's screen — only reaches the wire as `source/position`,
        and without a push the lock screen went on from the old anchor until
        the next track (measured 2026-09-25). The event is cheap to honour:
        the backend sends it only on a discontinuity past 2 s, never per tick.
        """
        service.on_event(SourcePosition(
            source="spotify", session_id="s-1",
            position=PositionAnchor(ms=1000, at=1700000000.0, rate=1.0),
        ))

        assert service._dirty.is_set() is True

    @pytest.mark.parametrize("event", [
        VolumeChanged(display="bar", multiroom_enabled=True, state={}),
        a_state_event(),
    ])
    def test_a_state_change_marks_the_service_dirty(self, service, event):
        service.on_event(event)

        assert service._dirty.is_set() is True

    def test_on_event_never_raises_into_broadcast(self, service):
        """It runs inside AudioStateMachine.broadcast, ahead of nothing but
        after the WebSocket fan-out — an exception here would surface as a
        state change the UI received and the rest of the backend did not."""
        service.on_event(MagicMock(spec=[]))  # not a WsEvent at all


class TestSessionLifecycle:
    """A session is 'Milō is playing something', and survives more than it ends."""

    async def test_a_start_goes_to_the_push_to_start_token(self, service, registry, apns):
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")

        await service._publish()

        assert sent_events(apns) == ["start"]
        assert apns.send.await_args_list[0].args[0].token == "pts"
        assert service._session_id is not None

    async def test_an_update_goes_to_the_session_token_not_the_starter(
        self, service, registry, apns
    ):
        """They are different tokens and APNs will not tell you when you mix
        them up: an update sent to the push-to-start token is accepted,
        delivered and ignored."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        session_id = service._session_id
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id=session_id)
        apns.send.reset_mock()

        await service._publish()

        assert sent_events(apns) == ["update"]
        assert apns.send.await_args_list[0].args[0].token == "sess"

    async def test_every_device_holding_the_session_gets_the_update_and_the_end(
        self, service, registry, apns
    ):
        """A `start` goes to every push-to-start token, so a phone and an iPad
        open the same session and each registers its own token for it.
        Addressing only one froze the other's card: measured 2026-09-25, the
        iPad registered last and the iPhone received nothing afterwards."""
        registry.held["pts-phone"] = tok(PushTokenKind.PUSH_TO_START, "pts-phone")
        registry.held["pts-ipad"] = tok(PushTokenKind.PUSH_TO_START, "pts-ipad",
                                        device_id="ipad-1")
        await service._publish()
        session_id = service._session_id
        registry.held["sess-phone"] = tok(PushTokenKind.SESSION, "sess-phone",
                                          session_id=session_id)
        registry.held["sess-ipad"] = tok(PushTokenKind.SESSION, "sess-ipad",
                                         session_id=session_id, device_id="ipad-1")
        apns.send.reset_mock()

        await service._publish()

        assert sent_events(apns) == ["update", "update"]
        assert {c.args[0].token for c in apns.send.await_args_list} == {
            "sess-phone", "sess-ipad"}

        service.machine.get_current_state.return_value = dict(STOPPED)
        apns.send.reset_mock()

        await service._publish()

        assert sent_events(apns) == ["end", "end"]
        assert "sess-phone" not in registry.held and "sess-ipad" not in registry.held

    async def _two_devices_on_one_session(self, service, registry, apns):
        """A phone and an iPad each holding the session `start` opened.

        Returns a switch that makes APNs refuse the iPad for a reason that may
        pass (a 429), as the simulated client answers per token.
        """
        registry.held["pts-phone"] = tok(PushTokenKind.PUSH_TO_START, "pts-phone")
        registry.held["pts-ipad"] = tok(PushTokenKind.PUSH_TO_START, "pts-ipad",
                                        device_id="ipad-1")
        await service._publish()
        session_id = service._session_id
        registry.held["sess-phone"] = tok(PushTokenKind.SESSION, "sess-phone",
                                          session_id=session_id)
        registry.held["sess-ipad"] = tok(PushTokenKind.SESSION, "sess-ipad",
                                         session_id=session_id, device_id="ipad-1")
        refusing = {"ipad": False}

        async def send(target, *args, **kwargs):
            if refusing["ipad"] and target.token == "sess-ipad":
                return ApnsResult(ok=False, status=429, reason="TooManyRequests")
            return ApnsResult(ok=True, status=200)

        apns.send.side_effect = send
        apns.send.reset_mock()
        return refusing

    @staticmethod
    def _addressed(apns):
        """The tokens each Now Playing push of the cycle went to, in order."""
        return [c.args[0].token for c in apns.send.await_args_list
                if c.args[2] == "nowplaying"]

    async def test_a_device_whose_update_was_refused_gets_it_again_once_spaced(
        self, service, registry, apns, monkeypatch
    ):
        """The card counts as delivered to each device that took it, never to
        all of them because one did. Recorded for every token once the phone
        took it, the iPad's refused update was never sent again: the next
        cycles were identical and skipped, and its Lock Screen kept the
        previous track until the card next changed. And the identical cycles
        the bus starts meanwhile (a satellite flapping in the multiroom, every
        2 s) must not each answer a 429 with a push: the iPad gets the card
        again once the spacing has passed, to it alone — the phone already
        shows it — and then nothing goes."""
        clock = _ShiftedClock()
        monkeypatch.setattr("backend.core.push.service.time", clock)
        refusing = await self._two_devices_on_one_session(service, registry, apns)

        refusing["ipad"] = True
        await service._publish()                       # phone takes it, iPad refused
        first = self._addressed(apns)
        apns.send.reset_mock()
        refusing["ipad"] = False
        for _ in range(10):
            await service._publish()                   # same card, inside the spacing
        held = self._addressed(apns)
        clock.shift += UPDATE_RETRY_S
        await service._publish()                       # the iPad's retry
        retry = self._addressed(apns)
        apns.send.reset_mock()
        await service._publish()                       # both hold it: nothing

        assert sorted(first) == ["sess-ipad", "sess-phone"]
        assert held == []
        assert retry == ["sess-ipad"]
        assert self._addressed(apns) == []

    async def test_a_card_that_changed_reaches_a_refused_device_at_once(
        self, service, registry, apns
    ):
        """The spacing holds back the card a device refused, never the next
        one: a track change goes to the iPad as soon as it is on the bus, or
        its Lock Screen would wait out the spacing on a song that has moved."""
        refusing = await self._two_devices_on_one_session(service, registry, apns)
        refusing["ipad"] = True
        await service._publish()
        apns.send.reset_mock()
        refusing["ipad"] = False

        service.machine.get_current_state.return_value = playing_with(title="Next")
        await service._publish()

        assert sorted(self._addressed(apns)) == ["sess-ipad", "sess-phone"]

    async def test_a_device_whose_paused_card_was_refused_is_not_sent_it_per_report(
        self, service, registry, apns, monkeypatch
    ):
        """The idle card is deduplicated the same way and for the same reason:
        a paused card the iPad refused was recorded as sent once the phone took
        it, and the iPad's Lock Screen went on claiming the music played. The
        report seam runs outside the loop's window, every couple of seconds the
        app is open, so each report re-sent the paused card to the iPad that
        had just answered 429: it waits out the spacing whoever calls in."""
        clock = _ShiftedClock()
        monkeypatch.setattr("backend.core.push.service.time", clock)
        refusing = await self._two_devices_on_one_session(service, registry, apns)
        service.machine.get_current_state.return_value = dict(READY)

        refusing["ipad"] = True
        await service._publish()                       # phone takes it, iPad refused
        first = self._addressed(apns)
        apns.send.reset_mock()
        for _ in range(10):
            await service.align_session_to_playback("phone-1")
        held = self._addressed(apns)
        refusing["ipad"] = False
        clock.shift += UPDATE_RETRY_S
        await service.align_session_to_playback("phone-1")
        retry = self._addressed(apns)
        apns.send.reset_mock()
        await service.align_session_to_playback("phone-1")

        assert sorted(first) == ["sess-ipad", "sess-phone"]
        assert held == []
        assert retry == ["sess-ipad"]
        assert self._addressed(apns) == []

    async def _one_refused_track_change(self, service, registry, apns, monkeypatch):
        """The loop running, one track change on the bus and nothing after it,
        the iPad refused for it."""
        monkeypatch.setattr("backend.core.push.service.MIN_PUSH_INTERVAL_S", 0.01)
        monkeypatch.setattr("backend.core.push.service.UPDATE_RETRY_S", 0.03)
        refusing = await self._two_devices_on_one_session(service, registry, apns)
        refusing["ipad"] = True
        await service.initialize()
        service.machine.get_current_state.return_value = playing_with(title="Next")
        service.on_event(VolumeChanged(display="bar", multiroom_enabled=True, state={}))
        await _settled(apns, count=2, settle=0)
        return refusing

    async def test_a_refused_device_is_sent_its_card_with_nothing_else_on_the_bus(
        self, service, registry, apns, monkeypatch
    ):
        """A track change is one cycle, and a song that moves nothing else after
        it starts no other. Left to the next bus event, the iPad refused for the
        track change kept the previous title and cover until the next track. A
        wake of its own brings the card to it, and to it alone."""
        refusing = await self._one_refused_track_change(service, registry, apns, monkeypatch)
        refusing["ipad"] = False
        await _settled(apns, count=3, settle=0.15)
        await service.cleanup()

        addressed = self._addressed(apns)
        assert sorted(addressed[:2]) == ["sess-ipad", "sess-phone"]
        assert addressed[2:] == ["sess-ipad"]

    async def test_a_device_that_keeps_refusing_is_not_retried_for_ever(
        self, service, registry, apns, monkeypatch
    ):
        """A token Apple keeps refusing without calling it dead would otherwise
        cost a push every retry interval for as long as the song lasts — the
        same reason an `end` is bounded. Past the bound it waits for the bus."""
        await self._one_refused_track_change(service, registry, apns, monkeypatch)
        await _settled(apns, count=2 + UPDATE_ATTEMPTS, settle=0.3)
        await service.cleanup()

        addressed = self._addressed(apns)
        assert addressed.count("sess-phone") == 1
        assert addressed.count("sess-ipad") == 1 + UPDATE_ATTEMPTS

    async def test_a_device_that_recovered_is_retried_again_on_its_next_refusal(
        self, service, registry, apns, monkeypatch
    ):
        """The bound counts refusals in a row, per device. Counted over the
        session, a device refused and recovered more than `UPDATE_ATTEMPTS`
        times over a long listen got no wake for its next refused track
        change, and its Lock Screen kept the previous song again."""
        refusing = await self._one_refused_track_change(service, registry, apns, monkeypatch)
        reached_by_its_wake = []
        for i in range(UPDATE_ATTEMPTS + 2):
            if i:                                      # the first change is already out
                refusing["ipad"] = True
                service.machine.get_current_state.return_value = playing_with(title=f"T{i}")
                service.on_event(VolumeChanged(display="bar", multiroom_enabled=True, state={}))
                await _settled(apns, count=apns.send.await_count + 2, settle=0)
            refusing["ipad"] = False
            sent = apns.send.await_count
            await _settled(apns, count=sent + 1, settle=0)
            reached_by_its_wake.append(self._addressed(apns)[sent:])
        await service.cleanup()

        assert reached_by_its_wake == [["sess-ipad"]] * (UPDATE_ATTEMPTS + 2)

    async def test_a_refusal_is_logged_with_the_reason_apple_gave(
        self, service, registry, apns, caplog
    ):
        """"Refused" alone reads the same for Apple's throttle, its outage and
        a push this side never sent: the line names what came back."""
        refusing = await self._two_devices_on_one_session(service, registry, apns)
        refusing["ipad"] = True

        with caplog.at_level("WARNING", logger="backend.core.push.service"):
            await service._publish()
        await service.cleanup()

        refusals = [r.getMessage() for r in caplog.records if "refused" in r.getMessage()]
        assert refusals and all("429 TooManyRequests" in m for m in refusals)

    async def test_a_dead_device_arms_no_retry(self, service, registry, apns, caplog):
        """A token Apple calls dead is purged, not refused: arming a wake for
        it spent a cycle on nothing and logged an update as retried that never
        would be."""
        await self._two_devices_on_one_session(service, registry, apns)

        async def send(target, *args, **kwargs):
            if target.token == "sess-ipad":
                return ApnsResult(ok=False, status=410, reason="Unregistered", dead=True)
            return ApnsResult(ok=True, status=200)

        apns.send.side_effect = send
        with caplog.at_level("WARNING"):
            await service._publish()

        registry.purge.assert_awaited_once()
        assert "update refused" not in caplog.text

    async def test_a_pause_does_not_end_the_session(self, service, registry, apns):
        """Ending on pause deletes the play button at the moment someone
        reaches for it. The phase rides inside the attributes instead."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        session_id = service._session_id
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id=session_id)
        service.machine.get_current_state.return_value = playing_with(phase="paused")
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id == session_id
        assert sent_events(apns) == ["update"]

    async def test_a_source_change_keeps_one_session(self, service, registry, apns):
        """The session is the listening session, not the source. Ending and
        restarting on every source change would flash the lock screen card."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        session_id = service._session_id
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id=session_id)
        service.machine.get_current_state.return_value = {**PLAYING, "source": "radio"}

        await service._publish()

        assert service._session_id == session_id

    async def test_leaving_the_source_ends_the_card_at_once(
        self, service, registry, apns
    ):
        """`none` ends the card with no grace and no paused snapshot first.

        For a day it showed Milō's own card for five minutes instead; nothing
        on it could be pressed, and a card left up after everything was
        stopped read as Milō still offering something to play (owner,
        2026-09-22, and again 2026-09-25).
        """
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.machine.get_current_state.return_value = dict(STOPPED)
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id is None
        assert sent_events(apns) == ["end"]
        assert apns.send.await_args_list[0].args[1]["aps"]["attributes"].keys() == {"id"}

    async def test_leaving_before_the_token_landed_ends_once_it_does(
        self, service, registry, apns
    ):
        """`none` seconds after a `start`: the session is forgotten at once and
        nothing is re-announced — a `start` on `none` draws a card — and its
        `end` waits for the token, sent as soon as registering it stirs the
        service."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        session_id = service._session_id
        service.machine.get_current_state.return_value = dict(STOPPED)
        service._session_started_at -= START_REPORT_GRACE_S + 1
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id is None
        assert sent_events(apns) == []
        assert session_id in service._endings

        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id=session_id)
        service._dirty.clear()
        service.session_token_registered()
        assert service._dirty.is_set()
        await service._publish()

        assert sent_events(apns) == ["end"]
        assert sent_sessions(apns) == [session_id]
        assert "sess" not in registry.held

    async def test_a_session_ended_before_its_token_is_knocked_on(
        self, service, registry, apns
    ):
        """The registration missed, and `none` came: nothing but a `start`
        wakes the extension into registering the token the `end` needs. Sent
        after a full spacing — the token may still be on its way — and not
        playing."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        session_id = service._session_id
        service.machine.get_current_state.return_value = dict(STOPPED)
        await service._publish()
        apns.send.reset_mock()

        await service._publish()
        assert sent_events(apns) == []                  # not before the spacing

        service._endings[session_id].knocked_at -= START_REPORT_GRACE_S + 1
        await service._publish()

        assert sent_events(apns) == ["start"]
        assert sent_sessions(apns) == [session_id]
        assert apns.send.await_args_list[0].args[1]["aps"]["attributes"]["isPlaying"] is False

        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id=session_id)
        apns.send.reset_mock()
        await service._publish()

        assert sent_events(apns) == ["end"]

    async def test_knocking_on_an_ended_session_never_says_playing(
        self, service, registry, apns
    ):
        """Music started again before the ended session's token landed: the
        knock carries the state of NOW, whose playback belongs to the next
        session. Saying playing raised a second card, playing, beside it."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        ended = service._session_id
        service.machine.get_current_state.return_value = dict(STOPPED)
        await service._publish()
        service.machine.get_current_state.return_value = dict(PLAYING)
        await service._publish()                        # the next session's start
        assert service._session_id not in (None, ended)
        apns.send.reset_mock()

        service._endings[ended].knocked_at -= START_REPORT_GRACE_S + 1
        await service._publish()

        knocks = [c.args[1]["aps"]["attributes"] for c in apns.send.await_args_list
                  if c.args[1]["aps"].get("event") == "start"
                  and c.args[1]["aps"]["attributes"]["id"] == ended]
        assert len(knocks) == 1
        assert knocks[0]["isPlaying"] is False

    async def test_a_token_that_never_lands_is_waited_for_a_while_only(
        self, service, registry, apns
    ):
        """A card this side cannot reach; the app reaches it when it next
        runs. Waiting for ever would keep an entry, and a guard on adoption,
        for nothing."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        session_id = service._session_id
        service.machine.get_current_state.return_value = dict(STOPPED)
        await service._publish()
        service._endings[session_id].until = 0.0

        await service._publish()

        assert service._endings == {}

    async def test_leaving_ends_a_session_this_side_had_not_adopted_yet(
        self, service, registry, apns
    ):
        """After a restart of this side, the phone's card is one nobody here
        tracks. The bus adopts it before deciding, as the report seam does."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id="APP-1")
        service.machine.get_current_state.return_value = dict(STOPPED)

        await service._publish()

        assert sent_events(apns) == ["end"]
        assert sent_sessions(apns) == ["APP-1"]

    async def test_leaving_a_quiet_source_ends_the_card_at_once(
        self, service, registry, apns
    ):
        """The grace a quiet source was riding out does not carry over to
        `none`: the source was left, not paused."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.machine.get_current_state.return_value = dict(READY)
        await service._publish()
        service.machine.get_current_state.return_value = dict(STOPPED)
        apns.send.reset_mock()

        await service._publish()

        assert sent_events(apns) == ["end"]
        assert service._session_id is None

    async def test_an_idle_cycle_that_changes_nothing_spends_no_push(
        self, service, registry, apns
    ):
        """Every idle cycle reaches `_publish_paused` now, and the app's report
        calls in every couple of seconds: only a different card is sent."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.machine.get_current_state.return_value = dict(READY)
        await service._publish()
        apns.send.reset_mock()

        await service._publish()
        await service.align_session_to_playback("phone-1")

        assert sent_events(apns) == []

    async def test_a_refused_start_does_not_claim_a_session(self, service, registry, apns):
        """Recording a session the phone never opened would send every later
        update to a token nobody registered, silently and forever."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        apns.send.return_value = ApnsResult(ok=False, status=400, reason="BadDeviceToken",
                                            dead=True)

        await service._publish()

        assert service._session_id is None


class TestSessionAdoption:
    """A session can be opened from either end, and only one of them is shown.

    Measured on the appliance 2026-09-19: fifteen session tokens registered
    over an afternoon, every one of them for a session the app had opened, and
    not one for an id this service had minted — so `token_for_session` answered
    None on every cycle, `_update_session` returned in silence, and the lock
    screen kept whatever it was showing when the app went to the background.
    """

    async def test_a_session_the_app_opened_is_adopted(self, service, registry, apns):
        """The app opens one while it runs. Milō has to push updates to THAT
        one — the id it would mint itself addresses nothing."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id="APP-1")

        await service._publish()

        assert service._session_id == "APP-1"
        assert sent_events(apns) == ["update"]
        assert apns.send.await_args_list[0].args[0].token == "sess"

    async def test_a_newer_registration_wins(self, service, registry, apns):
        """The app restarts and opens a second session; the first one's token
        stays in the registry until a push to it returns a 410. The freshest
        registration is the only statement about what exists now."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        registry.held["old"] = tok(PushTokenKind.SESSION, "old", session_id="APP-1")
        await service._publish()
        fresh = tok(PushTokenKind.SESSION, "new", session_id="APP-2")
        fresh.registered_at = 2.0
        registry.held["new"] = fresh

        await service._publish()

        assert service._session_id == "APP-2"

    async def test_a_leftover_token_does_not_steal_a_fresh_start(
        self, service, registry, apns
    ):
        """A start takes a second round trip to be reported back. Adopting in
        that window would hand every new session to the previous one's
        leftover token, which is the one case where this rule inverts."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        minted = service._session_id
        registry.held["stale"] = tok(PushTokenKind.SESSION, "stale", session_id="GONE")

        await service._publish()

        assert service._session_id == minted

    async def test_a_leftover_token_is_adopted_once_the_grace_expires(
        self, service, registry, apns
    ):
        """The other side of the same window: a start nobody ever reported is
        not a session, and holding it forever is how this got stuck."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        service._session_started_at -= START_REPORT_GRACE_S + 1
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id="OTHER")

        await service._publish()

        assert service._session_id == "OTHER"

    async def test_a_token_registered_after_a_fresh_start_is_adopted_at_once(
        self, service, registry, apns
    ):
        """The app opened its own session for the same playback start, and its
        token landed after Milō decided to start one. That is not a leftover —
        the grace is for those — but the session the phone actually shows.
        Measured 2026-10-30: `24ABE459` registered at 11:34:10.904, `b37c8445`
        started at 11:34:11.196 and held against it for a minute, then for
        five more once the radio stopped; no `update` ever left."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        app = tok(PushTokenKind.SESSION, "app", session_id="APP-1")
        app.registered_at = service._session_started_at + 0.3
        registry.held["app"] = app
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id == "APP-1"
        assert sent_events(apns) == ["update"]

    async def test_a_token_registered_while_the_start_is_in_flight_is_adopted(
        self, service, registry, apns
    ):
        """The 30/10 timing itself: the app's token landed while Milō's `start`
        was still being sent. The start is dated from the decision, so that
        token is newer than it and is followed; dated from Apple's answer, it
        passed for a leftover and the grace held it off."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")

        def send(*args, **kwargs):
            if "app" not in registry.held:
                app = tok(PushTokenKind.SESSION, "app", session_id="APP-1")
                app.registered_at = time.time()
                registry.held["app"] = app
                time.sleep(0.01)
            return ApnsResult(ok=True, status=200)

        apns.send.side_effect = send
        await service._publish()
        assert service._session_id != "APP-1"

        await service._publish()

        assert service._session_id == "APP-1"

    async def test_a_quiet_tokenless_session_yields_to_the_reported_one(
        self, service, registry, apns
    ):
        """The same race, with the music stopped before the grace ran out. The
        quiet path used to adopt only when it held nothing, so the tokenless
        start was re-announced every minute until the idle grace, and the
        app's session — the only one Milō could address — got nothing."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        service._session_started_at -= START_REPORT_GRACE_S + 1
        service.machine.get_current_state.return_value = dict(READY)
        registry.held["app"] = tok(PushTokenKind.SESSION, "app", session_id="APP-1")
        registry.held["app"].registered_at = time.time()
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id == "APP-1"
        assert "start" not in sent_events(apns)

    async def test_an_abandoned_start_is_watched_not_followed_back(
        self, service, registry, apns
    ):
        """The start Milō gave up for the app's session went to the iPad too.
        Its token landing late must bring that card its `end`, not swap the
        live session back to it."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        minted = service._session_id
        app = tok(PushTokenKind.SESSION, "app", session_id="APP-1")
        app.registered_at = service._session_started_at + 0.3
        registry.held["app"] = app
        await service._publish()
        late = tok(PushTokenKind.SESSION, "ipad", session_id=minted, device_id="ipad")
        late.registered_at = time.time() + 5
        registry.held["ipad"] = late
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id == "APP-1"
        assert minted in service._endings
        assert "end" in sent_events(apns)

    async def test_an_abandoned_start_is_never_knocked_on(
        self, service, registry, apns
    ):
        """A `start` for the abandoned session goes to every device, the phone
        that opened its own included, and raises the rival card again — how
        the 30/10 card took the screen."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        minted = service._session_id
        app = tok(PushTokenKind.SESSION, "app", session_id="APP-1")
        app.registered_at = service._session_started_at + 0.3
        registry.held["app"] = app
        await service._publish()
        service._endings[minted].knocked_at -= START_REPORT_GRACE_S + 1
        apns.send.reset_mock()

        await service._publish()
        await service._publish()

        assert minted not in sent_sessions(apns)

    async def test_a_session_that_had_a_token_is_swapped_not_ended(
        self, service, registry, apns
    ):
        """Only a start nothing ever answered is watched for its end. The phone
        replaced its own session here: the one it shows now is fed, and an
        `end` for the other is not this side's to send while music plays."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        registry.held["old"] = tok(PushTokenKind.SESSION, "old", session_id="APP-1")
        await service._publish()
        fresh = tok(PushTokenKind.SESSION, "new", session_id="APP-2")
        fresh.registered_at = 2.0
        registry.held["new"] = fresh
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id == "APP-2"
        assert "APP-1" not in service._endings
        assert "end" not in sent_events(apns)


class TestADeviceWithItsOwnSession:
    """Two devices can each show a session of their own: the app opens one, or
    registers again one it still holds, while the other device keeps Milō's.
    With one session followed for all, whichever it was left the other card on
    its last track, live-looking buttons included, and with no `end` (ten
    minutes on 2026-12-19)."""

    @staticmethod
    async def _an_ipad_joins(service, registry, apns):
        """The phone shows the session Milō started; then an iPad registers one
        of its own."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        registry.held["pts-ipad"] = tok(PushTokenKind.PUSH_TO_START, "pts-ipad",
                                        device_id="ipad-1")
        await service._publish()
        phones = service._session_id
        registry.held["phone"] = tok(PushTokenKind.SESSION, "phone", session_id=phones)
        registry.held["phone"].registered_at = time.time()
        await service._publish()
        registry.held["ipad"] = tok(PushTokenKind.SESSION, "ipad", session_id="PAD",
                                    device_id="ipad-1")
        registry.held["ipad"].registered_at = time.time() + 0.01
        apns.send.reset_mock()
        return phones

    @staticmethod
    def _sent(apns):
        """(token, session named, event) of each push."""
        return {
            (c.args[0].token, c.args[1]["aps"]["attributes"]["id"], c.args[1]["aps"]["event"])
            for c in apns.send.await_args_list
        }

    async def test_each_device_is_sent_the_track_under_its_own_session(
        self, service, registry, apns
    ):
        phones = await self._an_ipad_joins(service, registry, apns)
        service.machine.get_current_state.return_value = playing_with(title="Next")

        await service._publish()

        assert self._sent(apns) == {
            ("phone", phones, "update"), ("ipad", "PAD", "update")}

    async def test_leaving_the_source_ends_both(self, service, registry, apns):
        phones = await self._an_ipad_joins(service, registry, apns)
        await service._publish()
        service.machine.get_current_state.return_value = dict(STOPPED)
        apns.send.reset_mock()

        await service._publish()

        assert self._sent(apns) == {("phone", phones, "end"), ("ipad", "PAD", "end")}
        assert "phone" not in registry.held and "ipad" not in registry.held

    async def test_a_report_in_the_grace_leaves_both_an_end(self, service, registry, apns):
        """The iPad wakes after the music stopped: its report took the session
        over, and the phone's card was never closed."""
        phones = await self._an_ipad_joins(service, registry, apns)
        service.machine.get_current_state.return_value = dict(READY)
        await service.align_session_to_playback("ipad-1")
        assert service._session_id == phones
        assert self._sent(apns) == {
            ("phone", phones, "update"), ("ipad", "PAD", "update")}
        past_the_grace(service)
        apns.send.reset_mock()

        await service.align_session_to_playback("ipad-1")

        assert self._sent(apns) == {("phone", phones, "end"), ("ipad", "PAD", "end")}

    async def test_after_a_restart_each_is_re_announced_under_its_own(
        self, service, registry, apns
    ):
        """A `start` naming the other's session would raise a second card
        beside the one the device shows."""
        registry.from_disk = {"phone", "ipad"}
        for name, device, session_id in (("phone", "phone-1", "OURS"), ("ipad", "ipad-1", "PAD")):
            registry.held[f"pts-{name}"] = tok(
                PushTokenKind.PUSH_TO_START, f"pts-{name}", device_id=device)
            registry.held[name] = tok(
                PushTokenKind.SESSION, name, session_id=session_id, device_id=device)

        await service._publish()

        assert self._sent(apns) == {
            ("pts-phone", "OURS", "start"), ("pts-ipad", "PAD", "start")}
        assert all(c.args[1]["aps"]["attributes"]["isPlaying"]
                   for c in apns.send.await_args_list)


class TestSourceTransitions:
    """Changing source on the appliance must not take the card off the screen."""

    TRANSITION = SWITCHING

    async def test_a_source_change_does_not_end_the_session(
        self, service, registry, apns
    ):
        """Between `Stopping radio` and `music_library started` the machine
        reads as nothing playing. Ending there emptied the lock screen on every
        source change, and it came back only when the app was relaunched."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        session_id = service._session_id
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id=session_id)
        service.machine.get_current_state.return_value = dict(self.TRANSITION)
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id == session_id
        assert sent_events(apns) == []

    async def test_a_gap_between_stations_is_not_an_ending(
        self, service, registry, apns
    ):
        """Changing station stops one stream before starting the next, and the
        machine reads idle in between. Ending there took the card off the Lock
        Screen on every station change, and what replaced it was a session the
        app had never asked to be primary."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        session_id = service._session_id
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id=session_id)
        service.machine.get_current_state.return_value = dict(READY)
        await service._publish()
        service.machine.get_current_state.return_value = dict(PLAYING)
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id == session_id
        assert sent_events(apns) == ["update"]

    async def test_a_gap_inside_the_source_keeps_its_track(
        self, service, registry, apns
    ):
        """Holding the session through the gap is what keeps the card on screen,
        but on its own it left the card claiming the source was still playing —
        nothing is published while the state reads idle.

        The held track is read off the published state, not off a private copy
        of the last attributes. That is the whole point of a source publishing
        what it would resume: the card shows the station a play press brings
        back, and the same fact stops being stored twice with two lifetimes.
        """
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.machine.get_current_state.return_value = dict(RESUMABLE)
        apns.send.reset_mock()

        await service._publish()

        assert sent_events(apns) == ["update"]
        attributes = apns.send.await_args_list[0].args[1]["aps"]["attributes"]
        assert attributes["isPlaying"] is False
        assert attributes["currentTrack"]["title"] == RESUMABLE["resume"]["title"]

    async def test_a_gap_under_a_source_that_says_nothing_shows_its_card(
        self, service, registry, apns
    ):
        """The other half. Only the four mpv sources publish an idle identity;
        a receiver whose sender goes, or Spotify once its Connect session is
        gone, publishes the inert pair alone. That rebuilt as a media card with
        every field null, so the previous track used to be held over instead.
        The source's own card replaces both: its name, over its dock icon."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.machine.get_current_state.return_value = dict(READY)
        apns.send.reset_mock()

        await service._publish()

        attributes = apns.send.await_args_list[0].args[1]["aps"]["attributes"]
        assert attributes["isPlaying"] is False
        assert attributes["currentTrack"]["title"] == "Spotify"
        assert attributes["currentTrack"]["artworkURL"] == "/now-playing/spotify.jpg"

    async def test_a_gap_under_ANOTHER_source_does_not_keep_the_track(
        self, service, registry, apns
    ):
        """Measured 2026-09-20: radio → spotify, and the Lock Screen kept the
        radio track, paused, under a source that had nothing to play, for the
        whole grace. A track belonging to a source nobody selected any more is
        a lie, not a gap."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.machine.get_current_state.return_value = dict(SWITCHED)
        apns.send.reset_mock()

        await service._publish()

        attributes = apns.send.await_args_list[0].args[1]["aps"]["attributes"]
        assert attributes["currentTrack"]["title"] == "Webradio"

    async def test_a_source_change_shows_the_new_source_on_the_card_it_keeps(
        self, service, registry, apns
    ):
        """The reported failure, and the half of it the grace cannot fix.
        Measured 2026-09-20: radio → spotify, and the Lock Screen kept the radio
        track, paused, offering the transport of a source with nothing to play,
        for the whole five minutes. A track playing nowhere is not this card's
        track — but ending instead costs the card until the app is relaunched,
        which is the worse half of the trade. The card names the new source."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        session_id = service._session_id
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=session_id)
        service.machine.get_current_state.return_value = dict(SWITCHED)
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id == session_id
        assert sent_events(apns) == ["update"]
        attributes = apns.send.await_args_list[0].args[1]["aps"]["attributes"]
        assert attributes["isPlaying"] is False
        assert attributes["currentTrack"]["title"] == "Webradio"

    async def test_choosing_a_source_opens_no_card(self, service, registry, apns):
        """A card opens on playback only. Opening on a mere choice of source was
        tried on 2026-09-25 and dropped the same day: every button on it was
        greyed out, so it had nothing to offer."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")

        for state in (READY, SWITCHED, RESUMABLE, STOPPED):
            service.machine.get_current_state.return_value = dict(state)
            await service._publish()
            await service.align_session_to_playback("phone-1")

        assert sent_events(apns) == []
        assert service._session_id is None

    async def test_a_session_gone_quiet_without_a_token_knocks_again(
        self, service, registry, apns
    ):
        """Only a woken extension registers the session token, and only a
        `start` wakes it without one. A session that goes quiet before its
        token has landed lives on the idle path, where a missed registration
        used to mean no `update` ever, and no `end` at the end of the grace."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        session_id = service._session_id
        service.machine.get_current_state.return_value = dict(READY)
        service._session_started_at -= START_REPORT_GRACE_S + 1
        apns.send.reset_mock()

        await service._publish()

        assert sent_events(apns) == ["start"]
        assert sent_sessions(apns) == [session_id]

    async def test_choosing_another_source_does_not_restart_the_grace(
        self, service, registry, apns
    ):
        """The new source's card shows for what is left of the grace, and no
        more. Restarting it on each choice kept a card of greyed-out buttons
        up for as long as one kept choosing (owner, 2026-09-26)."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.machine.get_current_state.return_value = dict(READY)
        await service._publish()
        idle_since = service._idle_since
        service.machine.get_current_state.return_value = dict(SWITCHED)
        apns.send.reset_mock()

        await service._publish()

        assert sent_events(apns) == ["update"]
        track = apns.send.await_args_list[0].args[1]["aps"]["attributes"]["currentTrack"]
        assert track["title"] == "Webradio"
        assert service._idle_since == idle_since

    async def test_a_quiet_session_of_a_rebooted_phone_is_let_go(
        self, service, registry, apns
    ):
        """The session died with the phone: re-announcing it from the quiet
        path would open a card on a phone with nothing playing."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        session_id = service._session_id
        registry.lost.add(session_id)
        service.machine.get_current_state.return_value = dict(READY)
        service._session_started_at -= START_REPORT_GRACE_S + 1
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id is None
        assert sent_events(apns) == []

    async def test_a_session_owed_its_end_is_not_adopted_back(
        self, service, registry, apns
    ):
        """The app re-registers its tokens on launch, after the ending, which
        the adoption rule alone cannot tell from a new session. Following it
        back re-opened the card that was being closed."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        session_id = service._session_id
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id=session_id)
        service.machine.get_current_state.return_value = dict(STOPPED)
        apns.send.return_value = ApnsResult(ok=False, status=500, reason="InternalServerError")
        await service._publish()
        assert session_id in service._endings
        registry.held["sess"].registered_at = time.time() + 1      # registered again
        service.machine.get_current_state.return_value = dict(READY)
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id is None
        assert sent_events(apns) == []

    async def test_a_start_with_no_token_yet_wakes_the_loop_when_a_knock_is_due(
        self, service, registry, apns, monkeypatch
    ):
        """While nothing plays nothing makes a cycle: the knock that would get
        the token registered never came. The wake is spent only if the token
        is still missing."""
        monkeypatch.setattr("backend.core.push.service.START_REPORT_GRACE_S", -0.95)
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        session_id = service._session_id

        service._dirty.clear()
        await service._wake_if_tokenless(session_id)
        assert service._dirty.is_set()

        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id=session_id)
        service._dirty.clear()
        await service._wake_if_tokenless(session_id)
        assert not service._dirty.is_set()

    async def test_the_paused_snapshot_never_says_playing(
        self, service, registry, apns
    ):
        """This push has one thing to say. A card rebuilt from what the new
        source would resume must still say paused: a playing card the music
        has left is one iOS extrapolates a position from."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.machine.get_current_state.return_value = {
            **SWITCHED, "resume": resume_of("X", position_ms=5000)
        }
        apns.send.reset_mock()

        await service._publish()

        attributes = apns.send.await_args_list[0].args[1]["aps"]["attributes"]
        assert attributes["isPlaying"] is False

    def test_a_finished_transition_wakes_the_loop(self, service):
        """Leaving the source must reach this loop without help.

        The end of a switch reaches the bus as one more `source/state`
        (switching false). When no event of the switch was a trigger, the card
        outlived the source it described until something unrelated — a volume
        nudge — happened to wake the loop. Measured on the appliance 2026-09-22.
        """
        service._dirty.clear()
        service.on_event(a_state_event())
        assert service._dirty.is_set()

    async def test_no_session_means_nothing_to_end(self, service, registry, apns):
        """`none` with no session open must do nothing at all.

        Ending on sight replaced a call that began `if self._session_id is
        None: return`, and dropping that guard was measured on the appliance
        2026-09-22: every publish while no source was selected ran the teardown
        over again — `Now Playing session None ended` in the journal, a
        `token_for_session(None)` lookup, and `_session_cleared_at` pushed
        forward each time, which is the window that stops a just-ended session
        from being adopted back.
        """
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        service.machine.get_current_state.return_value = dict(STOPPED)

        await service._publish()
        await service._publish()

        assert service._session_id is None
        assert sent_events(apns) == []
        assert service._session_cleared_at == 0.0

    async def test_a_source_that_goes_quiet_still_ends_after_the_grace(
        self, service, registry, apns
    ):
        """The other side of the delay, on the case that still HAS one.

        READY is a source still selected with nothing playing — the gap the
        grace exists for. It must be ridden out, then ended, or a session that
        outlived playback for good would keep Milō on a Lock Screen it no
        longer owns. `none` does not: it ends the card at once.
        """
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.machine.get_current_state.return_value = dict(READY)
        await service._publish()
        assert service._session_id is not None      # the grace is armed
        service._idle_since -= SESSION_IDLE_GRACE_S + 1
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id is None
        assert sent_events(apns) == ["end"]

    async def test_the_grace_ends_the_card_when_the_wall_clock_steps_back(
        self, service, registry, apns, monkeypatch
    ):
        """The re-check that ends an idle card is slept on the monotonic clock
        and judged on the wall clock, which timesyncd steps on a unit with no
        RTC. Woken exactly on time, a clock stepped back a few milliseconds
        found the grace unmet, sent the paused card again and armed nothing:
        the card stayed until something else stirred the bus."""
        monkeypatch.setattr("backend.core.push.service.SESSION_IDLE_GRACE_S", 0.2)
        monkeypatch.setattr("backend.core.push.service.WAKE_MARGIN_S", 0.1)
        monkeypatch.setattr("backend.core.push.service.MIN_PUSH_INTERVAL_S", 0.01)
        clock = _ShiftedClock()
        monkeypatch.setattr("backend.core.push.service.time", clock)
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.machine.get_current_state.return_value = dict(READY)
        await service.initialize()
        await service._publish()                   # arms the grace and its re-check
        clock.wall -= 0.05                         # timesyncd steps the clock back

        for _ in range(100):
            if service._session_id is None:
                break
            await asyncio.sleep(0.01)
        await service.cleanup()

        assert service._session_id is None
        assert "end" in sent_events(apns)

    async def test_an_ended_session_is_not_adopted_back(self, service, registry, apns):
        """`_end_session` clears the id, and the token it could be adopted from
        outlives it. Following it put every later update on a session this
        service had itself just killed, and `_start_session` was never reached
        again."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        ended = service._session_id
        service.machine.get_current_state.return_value = dict(READY)
        await service._publish()
        service._idle_since -= SESSION_IDLE_GRACE_S + 1
        await service._publish()
        service.machine.get_current_state.return_value = dict(PLAYING)
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id != ended
        assert sent_events(apns) == ["start"]

    async def _ended_past_the_grace(self, service, registry, apns):
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.machine.get_current_state.return_value = dict(READY)
        await service._publish()
        past_the_grace(service)
        return service._session_id

    async def test_a_refused_end_keeps_its_token_and_goes_again(
        self, service, registry, apns
    ):
        """The card only leaves the Lock Screen on an `end`, and the app no
        longer closes one. Dropping the token whatever Apple answered left a
        refused `end` with nobody to send it again."""
        session_id = await self._ended_past_the_grace(service, registry, apns)
        apns.send.return_value = ApnsResult(ok=False, status=500, reason="InternalServerError")
        apns.send.reset_mock()

        await service._publish()

        assert sent_events(apns) == ["end"]
        assert service._session_id is None
        assert "sess" in registry.held

        apns.send.return_value = ApnsResult(ok=True, status=200)
        service._endings[session_id].not_before = 0.0     # the wait is over
        apns.send.reset_mock()
        await service._publish()

        assert sent_events(apns) == ["end"]
        assert sent_sessions(apns) == [session_id]
        assert "sess" not in registry.held

    async def test_an_end_is_not_sent_again_before_its_wait(
        self, service, registry, apns
    ):
        """The app reports every couple of seconds. Retrying on each report
        spent the attempts in seconds and let the card go almost at once."""
        await self._ended_past_the_grace(service, registry, apns)
        apns.send.return_value = ApnsResult(ok=False, status=500, reason="InternalServerError")
        await service._publish()
        apns.send.reset_mock()

        await service._publish()
        await service.align_session_to_playback("phone-1")

        assert sent_events(apns) == []

    async def test_an_end_refused_every_time_is_let_go(self, service, registry, apns):
        """Bounded: a token failing without being called dead would otherwise
        spend a push every half minute for ever."""
        session_id = await self._ended_past_the_grace(service, registry, apns)
        apns.send.return_value = ApnsResult(ok=False, status=500, reason="InternalServerError")
        apns.send.reset_mock()

        await service._publish()
        for _ in range(END_ATTEMPTS - 1):
            service._endings[session_id].not_before = 0.0
            await service._publish()

        assert sent_events(apns) == ["end"] * END_ATTEMPTS
        assert "sess" not in registry.held

    async def test_a_dead_token_needs_no_second_end(self, service, registry, apns):
        """A token Apple calls dead has no card left to close."""
        await self._ended_past_the_grace(service, registry, apns)
        apns.send.return_value = ApnsResult(ok=False, status=410, reason="Unregistered",
                                            dead=True)
        apns.send.reset_mock()

        await service._publish()

        assert sent_events(apns) == ["end"]
        registry.purge.assert_awaited()

    async def test_a_late_token_from_another_device_gets_the_end_too(
        self, service, registry, apns
    ):
        """iPhone and iPad hold the same session; the iPad's registration comes
        late. Once the iPhone had its `end`, the session was forgotten, and the
        iPad's token for it was adopted as the live session: every update
        went to a card being closed, and the next session's froze."""
        session_id = await self._ended_past_the_grace(service, registry, apns)
        await service._publish()                        # the iPhone takes the end
        assert "sess" not in registry.held
        registry.held["pts-ipad"] = tok(PushTokenKind.PUSH_TO_START, "pts-ipad",
                                        device_id="ipad-1")
        late = tok(PushTokenKind.SESSION, "sess-ipad", session_id=session_id,
                   device_id="ipad-1")
        late.registered_at = time.time() + 1
        registry.held["sess-ipad"] = late
        apns.send.reset_mock()

        await service._publish()

        assert sent_events(apns) == ["end"]
        assert apns.send.await_args_list[0].args[0].token == "sess-ipad"
        assert service._session_id is None

    async def test_an_ended_session_registered_again_hides_no_real_one(
        self, service, registry, apns
    ):
        """Left out of the search rather than stopping it: a session the app
        opened just before re-registering the ended one is still found, and no
        rival is minted beside it."""
        await self._ended_past_the_grace(service, registry, apns)
        apns.send.return_value = ApnsResult(ok=False, status=500, reason="InternalServerError")
        await service._publish()                        # the end is refused
        live = tok(PushTokenKind.SESSION, "app-b", session_id="APP-B")
        live.registered_at = time.time() + 1
        registry.held["app-b"] = live
        registry.held["sess"].registered_at = time.time() + 2
        apns.send.return_value = ApnsResult(ok=True, status=200)
        service.machine.get_current_state.return_value = dict(PLAYING)
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id == "APP-B"
        assert "start" not in sent_events(apns)

    async def test_a_pending_end_does_not_hold_back_the_next_card(
        self, service, registry, apns
    ):
        """Held open for its `end`, the session carried on for the devices that
        refused it and not for those that took it. It is forgotten at once, so
        what comes next opens a card for everyone."""
        await self._ended_past_the_grace(service, registry, apns)
        apns.send.return_value = ApnsResult(ok=False, status=500, reason="InternalServerError")
        await service._publish()
        apns.send.return_value = ApnsResult(ok=True, status=200)
        service.machine.get_current_state.return_value = dict(PLAYING)
        apns.send.reset_mock()

        await service._publish()

        assert sent_events(apns) == ["start"]

    async def test_ending_drops_the_token_that_only_addressed_it(
        self, service, registry, apns
    ):
        """It is the one token whose death this side witnesses. Fifteen of them
        had piled up in the registry by the afternoon of 2026-09-19."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.machine.get_current_state.return_value = dict(READY)

        await service._publish()
        service._idle_since -= SESSION_IDLE_GRACE_S + 1
        await service._publish()

        assert "sess" not in registry.held


class TestDeviceReport:
    """`align_session_to_playback` — the seam the running app reports through.

    Both ends of the lifecycle have a case the bus cannot reach, and the app
    cannot repair either one: `RemoteMediaSession` is unavailable to extensions,
    so a suspended app holds no card and Milō is the only party that can open or
    close one. Measured 2026-09-20, with the app reporting
    `rien à montrer (spotify/ready), aucune session tenue` while the Lock Screen
    kept the previous track, paused, offering the transport of a source with
    nothing to play.
    """

    TRANSITION = SWITCHING

    async def _held(self, service, registry):
        """A session this service opened and the device has reported back."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        return service._session_id

    async def test_a_report_on_an_idle_source_holds_its_card_for_the_grace(
        self, service, registry, apns
    ):
        """The reported failure. The session goes on a source change, and only
        Milō can say what the card should show then. A report used to close it
        at once, because it named nothing; it names the new source now, and a
        report holding the card for the same grace as the bus is what keeps
        its lifetime from depending on whether the app happened to be open."""
        session_id = await self._held(service, registry)
        service.machine.get_current_state.return_value = dict(SWITCHED)
        apns.send.reset_mock()

        await service.align_session_to_playback("phone-1")

        assert service._session_id == session_id
        assert sent_events(apns) == ["update"]
        track = apns.send.await_args_list[0].args[1]["aps"]["attributes"]["currentTrack"]
        assert track["title"] == "Webradio"

    async def test_the_update_after_a_reported_start_waits_out_the_window(
        self, service, registry, apns, monkeypatch
    ):
        """A `start` sent from this seam counts against the one-per-window cap.
        The phone answers it by registering its session token, which stirs the
        loop; leaving at once put an `update` a fraction of a second behind the
        `start`, on every session the app opened. The window here is far longer
        than `_settled` waits: nothing after the `start` may be seen."""
        monkeypatch.setattr("backend.core.push.service.MIN_PUSH_INTERVAL_S", 30.0)
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service.initialize()

        await service.align_session_to_playback("phone-1")
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.session_token_registered()
        await _settled(apns, count=2, deadline=0.3)
        await service.cleanup()

        assert sent_events(apns) == ["start"]

    async def test_no_source_at_all_closes_the_card(self, service, registry, apns):
        """`source: none` is the source being left: the report ends the card
        at once, as the bus does."""
        await self._held(service, registry)
        service.machine.get_current_state.return_value = dict(STOPPED)
        apns.send.reset_mock()

        await service.align_session_to_playback("phone-1")

        assert sent_events(apns) == ["end"]
        assert service._session_id is None

    async def test_a_card_is_closed_once(self, service, registry, apns):
        """The app reports every couple of seconds. A second `end` addresses a
        session that no longer exists, and spends budget saying it."""
        await self._held(service, registry)
        service.machine.get_current_state.return_value = dict(STOPPED)
        apns.send.reset_mock()
        await service.align_session_to_playback("phone-1")
        assert sent_events(apns) == ["end"]
        apns.send.reset_mock()

        await service.align_session_to_playback("phone-1")

        assert sent_events(apns) == []

    async def test_a_report_on_a_stopped_source_does_not_close_what_resumes(
        self, service, registry, apns
    ):
        """The assertion that keeps the two paths from drifting apart again.

        A source that stopped with something to resume is idle, not finished.
        Closing it would put the phone back to the "nothing ever played" this
        state exists to tell apart — so the card is held, showing what a play
        press would bring back, and the grace governs the ending as it does on
        the bus.
        """
        await self._held(service, registry)
        service.machine.get_current_state.return_value = dict(RESUMABLE)
        apns.send.reset_mock()

        await service.align_session_to_playback("phone-1")

        assert service._session_id is not None
        assert sent_events(apns) == ["update"]
        track = apns.send.await_args_list[0].args[1]["aps"]["attributes"]["currentTrack"]
        assert track["title"] == RESUMABLE["resume"]["title"]

        # Held, not kept: the grace still ends it.
        past_the_grace(service)
        apns.send.reset_mock()
        await service.align_session_to_playback("phone-1")

        assert service._session_id is None
        assert sent_events(apns) == ["end"]

    async def test_nothing_closes_during_a_transition(self, service, registry, apns):
        """`switching` is the beat of a source change. Closing on it would
        drop the card and raise it again at every switch — and the session that
        came back was one no app had asked to be primary."""
        session_id = await self._held(service, registry)
        service.machine.get_current_state.return_value = dict(self.TRANSITION)
        apns.send.reset_mock()

        await service.align_session_to_playback("phone-1")

        assert service._session_id == session_id
        assert sent_events(apns) == []

    async def test_music_already_playing_opens_a_card(self, service, registry, apns):
        """A session is opened on a playback EVENT, and music that is already
        playing produces none: Control Center read "stopped" until the next
        track change. The report is the only other thing that arrives."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")

        await service.align_session_to_playback("phone-1")

        assert sent_events(apns) == ["start"]
        assert service._session_id is not None

    async def test_the_card_opens_on_the_track_that_is_playing(
        self, service, registry, apns
    ):
        """A `start` with no `currentTrack` opens the card empty, which is worse
        than not opening it: the app cannot fill it, and the next update only
        arrives when something changes."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")

        await service.align_session_to_playback("phone-1")

        attributes = apns.send.await_args_list[0].args[1]["aps"]["attributes"]
        assert attributes["currentTrack"]["title"] == "T"
        assert attributes["isPlaying"] is True

    async def test_a_card_is_opened_once(self, service, registry, apns):
        """Without the guard, a route the app calls every couple of seconds
        opens a session every couple of seconds."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service.align_session_to_playback("phone-1")
        apns.send.reset_mock()

        await service.align_session_to_playback("phone-1")

        assert sent_events(apns) == []

    async def test_nothing_opens_during_a_transition(self, service, registry, apns):
        """A source on its way up is not a source that is playing, and the card
        opened there would carry the metadata of neither side."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        service.machine.get_current_state.return_value = {**PLAYING, "switching": True}

        await service.align_session_to_playback("phone-1")

        assert sent_events(apns) == []
        assert service._session_id is None

    async def test_a_report_that_changes_nothing_spends_no_push(
        self, service, registry, apns
    ):
        """This seam reconciles; it does not emit. Updates are the coalescer's,
        which is where the one-per-second cap lives."""
        await self._held(service, registry)
        apns.send.reset_mock()

        await service.align_session_to_playback("phone-1")

        assert sent_events(apns) == []

    async def test_a_phone_that_cannot_be_started_starts_nothing(
        self, service, registry, apns
    ):
        """The `start` goes to the push-to-start token. A phone that holds none
        would otherwise open a card on somebody else's phone by reporting."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts",
                                   device_id="phone-2")

        await service.align_session_to_playback("phone-1")

        assert sent_events(apns) == []

    async def test_a_report_and_a_bus_cycle_do_not_mint_two_sessions(
        self, service, registry, apns
    ):
        """Two seams on one loop, both deciding on `_session_id` before awaiting
        APNs. Interleaved they each read None and open a session of their own,
        and the phone then holds two: the system shows one and this service
        feeds the other, which is the failure this whole area exists to avoid."""
        async def slow_send(*_args, **_kwargs):
            await asyncio.sleep(0.05)
            return ApnsResult(ok=True, status=200)

        apns.send.side_effect = slow_send
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")

        await asyncio.gather(
            service._publish(), service.align_session_to_playback("phone-1")
        )

        assert sent_events(apns) == ["start"]
        assert len(set(sent_sessions(apns))) == 1

    async def test_one_phone_does_not_close_another_phones_card(
        self, service, registry, apns
    ):
        """A device knows its own sessions and nobody else's — the same scoping
        `drop_sessions_absent_from` has, and for the same reason: the first
        report from one phone would otherwise clear the household."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts",
                                   device_id="phone-2")
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess",
                                    session_id="APP-2", device_id="phone-2")
        service.machine.get_current_state.return_value = dict(READY)

        await service.align_session_to_playback("phone-1")

        assert service._session_id == "APP-2"
        assert sent_events(apns) == []


class TestRestart:
    """A restart of this side leaves session tokens it cannot vouch for.

    A session the phone still shows and one it dropped long ago leave the same
    token behind, and nothing here tells them apart. Measured 2026-09-20: after
    a restart the backend adopted a dead session, pushed every update of the
    next playback to it, and the card only came back when the app was opened.
    """

    def _restarted(self, registry, *tokens):
        registry.from_disk = set(tokens)

    async def test_the_first_push_to_a_session_adopted_across_a_restart_is_a_start(
        self, service, registry, apns
    ):
        """Under the same id: alive, the phone rebuilds it in place; gone, the
        `start` opens it again. Then updates, as for any session."""
        self._restarted(registry, "pts", "sess")
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id="OLD-1")

        await service._publish()

        assert service._session_id == "OLD-1"
        assert sent_events(apns) == ["start"]
        assert sent_sessions(apns) == ["OLD-1"]
        assert apns.send.await_args_list[0].args[0].token == "pts"

        apns.send.reset_mock()
        await service._publish()

        assert sent_events(apns) == ["update"]

    async def test_a_session_registered_since_the_restart_is_trusted(
        self, service, registry, apns
    ):
        """The app opened it, or the extension registered it, while this
        process ran: it is alive, and gets updates straight away."""
        self._restarted(registry, "pts")
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id="APP-2")

        await service._publish()

        assert service._session_id == "APP-2"
        assert sent_events(apns) == ["update"]

    async def test_a_quiet_adopted_session_is_not_re_announced(
        self, service, registry, apns
    ):
        """A `start` while nothing plays would open a card on a phone that
        shows none. The re-announcement waits for playback."""
        self._restarted(registry, "pts", "sess")
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id="OLD-1")
        service.machine.get_current_state.return_value = dict(READY)

        await service._publish()

        assert "start" not in sent_events(apns)

    async def test_a_re_announcement_that_did_not_go_out_is_tried_again(
        self, service, registry, apns
    ):
        """No push-to-start token yet — the app has not re-registered — or a
        refusal: settling it anyway fed updates to a session that may be dead,
        the very failure this re-announcement exists for."""
        self._restarted(registry, "sess")
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id="OLD-1")
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        apns.send.return_value = ApnsResult(ok=False, status=500, reason="InternalServerError")

        await service._publish()

        assert service._unconfirmed == "OLD-1"

        apns.send.return_value = ApnsResult(ok=True, status=200)
        apns.send.reset_mock()
        service._session_renewed_at -= START_REPORT_GRACE_S + 1
        await service._publish()

        assert sent_events(apns) == ["start"]
        assert service._unconfirmed is None

    async def test_a_refused_re_announcement_is_spaced_not_repeated_per_cycle(
        self, service, registry, apns
    ):
        """A refusal that may pass — a 429 above all — answered by a `start`
        on every cycle would spend the budget Apple is already rationing, and
        wake the extension each time. Once at once, then spaced."""
        self._restarted(registry, "pts", "sess")
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id="OLD-1")
        apns.send.return_value = ApnsResult(ok=False, status=429, reason="TooManyRequests")

        await service._publish()
        await service._publish()
        await service._publish()

        assert sent_events(apns) == ["start"]
        assert service._unconfirmed == "OLD-1"

    async def test_an_adopted_session_left_with_no_starter_is_still_fed(
        self, service, registry, apns
    ):
        """The re-announcement's push-to-start token turned out dead and was
        purged: no `start` can go anywhere any more, and waiting on one froze
        the card for as long as playback lasted. It is fed updates instead."""
        self._restarted(registry, "pts", "sess")
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id="OLD-1")
        apns.send.return_value = ApnsResult(ok=False, status=410, reason="Unregistered")

        await service._publish()
        del registry.held["pts"]     # what the purge does to the real registry
        apns.send.return_value = ApnsResult(ok=True, status=200)
        apns.send.reset_mock()
        await service._publish()

        assert sent_events(apns) == ["update"]
        assert sent_sessions(apns) == ["OLD-1"]

    async def test_a_quiet_side_does_not_swap_the_session_it_holds(
        self, service, registry, apns
    ):
        """Swapping while quiet dropped the held session without an `end`, and
        handed the new one what was left of the old one's grace."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        held = service._session_id
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id=held)
        service.machine.get_current_state.return_value = dict(READY)
        await service._publish()
        newer = tok(PushTokenKind.SESSION, "other", session_id="OTHER")
        newer.registered_at = time.time() + 1
        registry.held["other"] = newer

        await service._publish()

        assert service._session_id == held

    async def test_letting_a_rebooted_phones_session_go_forgets_its_grace(
        self, service, registry, apns
    ):
        """The let-go and the ending share one reset: a let-go that kept the
        idle clock ended the next session adopted on sight."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.lost.add(service._session_id)
        service.machine.get_current_state.return_value = dict(READY)
        service._session_started_at -= START_REPORT_GRACE_S + 1

        await service._publish()

        assert service._session_id is None
        assert service._idle_since == 0.0


class TestReportedGone:
    """A session the phone says it no longer holds — a reinstall, iOS
    reclaiming the card — while Milō plays. Measured 2026-11-25 at 15:06:27:
    "reports 0 live session(s); dropped 1 stale session token(s)", then no
    `start`; the app, open in short bursts, only opened its own card at
    15:06:37, after six seconds of playback seen."""

    async def _held(self, service, registry):
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        held = service._session_id
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id=held)
        return held

    async def test_the_report_that_retires_it_starts_a_new_one(
        self, service, registry, apns
    ):
        """On the same report, while the app is still open to claim the screen
        for it: not on a cycle steady playback does not make."""
        held = await self._held(service, registry)
        apns.send.reset_mock()
        del registry.held["sess"]           # what `drop_sessions_absent_from` does
        registry.gone.add(held)

        await service.align_session_to_playback("phone-1")

        assert sent_events(apns) == ["start"]
        assert service._session_id not in (None, held)

    async def test_a_session_another_device_still_holds_is_kept(
        self, service, registry, apns
    ):
        """The iPad on the same session still shows it."""
        held = await self._held(service, registry)
        registry.held["sess-ipad"] = tok(
            PushTokenKind.SESSION, "sess-ipad", session_id=held, device_id="ipad-1")
        apns.send.reset_mock()
        del registry.held["sess"]
        registry.gone.add(held)

        await service.align_session_to_playback("phone-1")

        assert service._session_id == held
        assert "start" not in sent_events(apns)

    async def test_a_token_not_arrived_yet_is_not_a_session_gone(
        self, service, registry, apns
    ):
        """An empty report right after a `start`, before its token lands, took
        nothing away: letting go then is the rival session of 2026-09-19."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        started = service._session_id
        apns.send.reset_mock()

        await service.align_session_to_playback("phone-1")

        assert service._session_id == started
        assert "start" not in sent_events(apns)


class TestDevicePresence:
    """A phone leaving the LAN with its extension asleep kept a full card, its
    buttons reaching nothing, until the next track (2026-11-25, 15:19 and
    15:54). Milō wakes it by sending its card again."""

    async def test_a_device_that_left_is_sent_its_card_again_alone(
        self, service, registry, apns
    ):
        await TestSessionLifecycle._two_devices_on_one_session(
            TestSessionLifecycle(), service, registry, apns)
        await service._publish()
        apns.send.reset_mock()

        service._device_moved("phone-1", here=False)
        await service._publish()

        assert TestSessionLifecycle._addressed(apns) == ["sess-phone"]
        assert sent_events(apns) == ["update"]

    async def test_without_a_move_nothing_is_sent_again(self, service, registry, apns):
        await TestSessionLifecycle._two_devices_on_one_session(
            TestSessionLifecycle(), service, registry, apns)
        await service._publish()
        apns.send.reset_mock()

        await service._publish()

        assert TestSessionLifecycle._addressed(apns) == []

    async def test_a_phone_coming_home_is_sent_a_card_alone_and_at_once(
        self, service, registry, apns
    ):
        """Away, its extension could not register a token for the `start` it
        was sent; home again, nothing told Milō, and the card waited for the
        app to be opened. The iPad, which has its card, is not woken for it."""
        await TestSessionLifecycle._two_devices_on_one_session(
            TestSessionLifecycle(), service, registry, apns)
        del registry.held["sess-phone"]
        await service._publish()
        apns.send.reset_mock()

        service._device_moved("phone-1", here=False)
        await service._publish()
        assert "start" not in sent_events(apns)

        service._device_moved("phone-1", here=True)
        await service._publish()
        await service._publish()

        starts = [c for c in apns.send.await_args_list if c.args[1]["aps"]["event"] == "start"]
        assert [c.args[0].token for c in starts] == ["pts-phone"]
        assert starts[0].args[1]["aps"]["attributes"]["id"] == service._session_id

    async def test_a_phone_without_a_card_is_watched_while_a_session_is_held(
        self, service, registry, monkeypatch
    ):
        """Only the devices showing the card were: the one coming home was the
        one never looked at."""
        checked = []

        async def check(devices):
            checked.append(set(devices))

        monkeypatch.setattr("backend.core.push.service.PRESENCE_POLL_S", 0.01)
        service._presence.check = check
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        watch = asyncio.create_task(service._watch_presence())
        try:
            await asyncio.sleep(0.05)
            assert checked == []
            await service._publish()
            for _ in range(300):
                if checked:
                    break
                await asyncio.sleep(0.01)
        finally:
            watch.cancel()
        assert checked[0] == {"phone-1"}


class TestDeviceReboot:
    """A restart destroys every session on the phone and tells nobody."""

    async def test_a_session_the_phone_lost_to_a_reboot_is_let_go(
        self, service, registry, apns
    ):
        """Holding it meant updating a session that no longer existed, forever,
        while APNs answered 200 to every push. Measured 2026-09-19: phone
        restarted with music playing, not one `start` sent afterwards."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        lost = service._session_id
        del registry.held["sess"]
        registry.lost.add(lost)
        apns.send.reset_mock()

        await service._publish()          # notices, lets go
        await service._publish()          # starts a real one

        assert service._session_id not in (None, lost)
        assert sent_events(apns) == ["start"]

    async def test_a_token_that_is_merely_late_keeps_its_session(
        self, service, registry, apns
    ):
        """The other silence, and it wants the opposite. The registration comes
        from an app extension whose only route to Milō is an mDNS lookup that
        fails now and then — `token 8a3983dc rotation → unavailable`, 18:13:49.
        Giving up on it opened a rival session two seconds later that the phone
        showed and nobody fed, and the commands went to the one with nothing
        behind it."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        started = service._session_id
        service._session_started_at -= START_REPORT_GRACE_S + 1
        apns.send.reset_mock()

        await service._publish()

        assert service._session_id == started

    async def test_the_wait_knocks_again_instead_of_lasting_forever(
        self, service, registry, apns
    ):
        """Waiting in silence could never end: the extension is woken by
        `update`, Milō sends none without a token, and only the woken extension
        can supply one. Measured 2026-09-19 — `token de session : Milō
        injoignable` at 18:53:00, then 98 seconds of nothing, until the app was
        brought to the foreground by hand at 18:54:38.

        `start` is the one message that reaches the phone without a session
        token, so it is what breaks the deadlock. Carrying the SAME id keeps it
        a retry rather than a second session."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        started = service._session_id
        service._session_started_at -= START_REPORT_GRACE_S + 1
        apns.send.reset_mock()

        await service._publish()

        assert sent_events(apns) == ["start"]
        assert service._session_id == started
        assert sent_sessions(apns) == [started]

    async def test_the_knocking_is_spaced_out(self, service, registry, apns):
        """Each renewal wakes an app extension and spends APNs budget, and the
        token it fishes for needs a moment to come back. Sending one per cycle
        would be a push per second for as long as the token stayed away."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        service._session_started_at -= START_REPORT_GRACE_S + 1
        apns.send.reset_mock()

        await service._publish()      # knocks
        await service._publish()      # too soon to knock again
        await service._publish()

        assert sent_events(apns) == ["start"]

    async def _an_evening_away(self, service, clock, hours):
        """The `start`s of `hours` of playback, a cycle a minute."""
        for _ in range(int(hours * 60)):
            clock.wall += START_REPORT_GRACE_S + 1
            await service._publish()

    async def test_an_evening_with_no_phone_at_home_is_a_few_starts_an_hour(
        self, service, registry, apns, monkeypatch
    ):
        """One a minute for as long as anything played: 658 high-priority
        pushes for nothing in four evenings, on a budget whose abuse degrades
        delivery for good. Yet never given up: a card may still come of one."""
        clock = _ShiftedClock()
        monkeypatch.setattr("backend.core.push.service.time", clock)
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")

        await self._an_evening_away(service, clock, hours=0.1)
        first_minutes = len(sent_events(apns))
        await self._an_evening_away(service, clock, hours=7.9)

        assert set(sent_events(apns)) == {"start"}
        assert first_minutes >= 4
        assert 8 * 10 <= len(sent_events(apns)) <= 8 * 13

    async def test_a_device_that_calls_brings_the_first_pace_back(
        self, service, registry, apns, monkeypatch
    ):
        clock = _ShiftedClock()
        monkeypatch.setattr("backend.core.push.service.time", clock)
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await self._an_evening_away(service, clock, hours=1)
        clock.wall += START_REPORT_GRACE_S + 1
        apns.send.reset_mock()

        service.note_device_address("phone-1", "192.168.1.179")
        await service._publish()

        assert sent_events(apns) == ["start"]

    async def test_the_wake_spaces_out_with_the_knocks(
        self, service, registry, apns, monkeypatch
    ):
        """With nothing on the bus the wakes alone make the cycles; left at the
        first pace, they stirred the loop each minute."""
        for name, value in (("START_REPORT_GRACE_S", 0.02), ("KNOCK_MAX_S", 0.32),
                            ("WAKE_MARGIN_S", 0.0), ("MIN_PUSH_INTERVAL_S", 0.0)):
            monkeypatch.setattr(f"backend.core.push.service.{name}", value)
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service.initialize()
        try:
            service.on_event(a_state_event())
            await asyncio.sleep(1.2)
        finally:
            await service.cleanup()

        assert 4 <= len(sent_events(apns)) <= 12

    async def test_a_session_nobody_reports_is_let_go(
        self, service, registry, apns
    ):
        """The ghost: the session died without the phone restarting, so its
        token outlived it. APNs answers 200, the phone discards the payload, and
        no `start` is ever sent because a token exists. Measured 2026-09-19 —
        `Could not find the specified now playing client` on the phone while
        this side logged `session 2eb3b71b adopted (was None)`.

        Once the app reports what it really holds, the stale token goes, and the
        renewal path above is what brings the card back."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        await service._publish()
        started = service._session_id
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=started)
        apns.send.reset_mock()

        # The device says it holds no session at all — the report that retires
        # a ghost. Silence would say nothing; this says something.
        del registry.held["sess"]
        service._session_started_at -= START_REPORT_GRACE_S + 1

        await service._publish()

        assert sent_events(apns) == ["start"]


class TestRadioMetadata:
    """Radio fills the common floor like every other source.

    It did not: the four floor fields stayed empty and the track travelled
    beside them in `track_title`/`station_name`, so this layer re-derived what
    to show — and so did Milo-iOS, in its own copy. The derivation now lives in
    the source (see test_radio_source.py::TestTheCommonFloor), which is what
    lets this layer read `title`/`artist` straight and what fixed podcast, a
    source neither copy of the cascade covered.
    """

    RADIO = state_of("radio", session_of(
        "Snibor", artist="Gil Evans", album="FIP Jazz",
        artwork="/api/radio/images/7ff7.webp",
    ))

    async def test_a_station_change_reaches_the_card_and_not_the_widget(
        self, service, registry, apns
    ):
        """Through a floor radio left empty every station looked identical here,
        so a station change reached the lock screen as the previous track.

        The widget is the other half, and it is the half that was wrong in this
        file: a station is drawn nowhere in `MiloWidgetEntry`, so the push this
        test used to assert paid for no pixel. Both tokens are held, and only
        the card's is written to.
        """
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        registry.held["widget"] = tok(PushTokenKind.WIDGET, "widget")
        service.machine.get_current_state.return_value = dict(self.RADIO)
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        apns.send.reset_mock()
        service.machine.get_current_state.return_value = {
            **self.RADIO, "session": {**self.RADIO["session"], "title": "Blues For Pablo"},
        }

        await service._publish()

        assert [c.args[0].token for c in apns.send.await_args_list] == ["sess"]
        card = apns.send.await_args_list[0].args[1]["aps"]["attributes"]["currentTrack"]
        assert card["title"] == "Blues For Pablo"

    async def test_a_stopped_station_still_draws_a_card(self, service, registry, apns):
        """What the whole change is for, at this layer: a source that stopped
        with something to resume reaches the lock screen as itself, paused —
        not as a session with four null fields, which on the phone is no track
        at all."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        service.machine.get_current_state.return_value = dict(self.RADIO)
        await service._publish()
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        service.machine.get_current_state.return_value = dict(RESUMABLE)
        apns.send.reset_mock()

        await service._publish()

        track = apns.send.await_args_list[0].args[1]["aps"]["attributes"]["currentTrack"]
        assert track["title"] == RESUMABLE["resume"]["title"]
        assert track["artworkURL"] == RESUMABLE["resume"]["artwork"]


class TestWidgetCadence:
    """What the widget actually draws, and what a push on anything else costs.

    Measured against the published app on 2026-09-22: `MiloWidgetEntry` carries
    a `MiloWidgetData` (level, reachable, driveable, muted) and a `showVolume`
    flag. The view draws the +/- buttons, and above them either the logo — at
    full opacity iff `isConnected && canControlVolume` — or the level, and the
    level only while `showVolume` is set. Nothing else is reachable from an
    entry, so nothing else can justify a push out of a budget Apple grants per
    day.
    """

    async def test_a_level_change_pushes_no_widget(self, with_volume, registry, apns):
        """The level is drawn for 3 s after a press on the widget's own buttons
        and at no other time — `showVolume` comes from a 5 s window whose only
        writers are those two intents. So a push sent because a knob turned in
        the room re-renders the logo: it cannot show the new level, whatever it
        costs. And the press that does show it reloads the timeline itself.
        """
        service = with_volume(global_volume_db=-43.0)
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")
        await service._publish()          # first cycle: the signature is new
        service._volume_service.get_volume_state = AsyncMock(
            return_value=vol_state(global_volume_db=-12.0))
        apns.send.reset_mock()

        await service._publish()

        assert sent_types(apns) == []

    async def test_a_track_change_pushes_no_widget(self, with_volume, registry, apns):
        """A widget draws no track. It carried a source name once and Milo-iOS
        deleted it as dead on 2026-09-20 (`MiloWidgetData.sourceName`), and this
        side went on spending a push per track for a field with no reader.
        """
        service = with_volume()
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")
        await service._publish()
        service.machine.get_current_state.return_value = playing_with(title="Another")
        apns.send.reset_mock()

        await service._publish()

        assert sent_types(apns) == []

    async def test_a_source_going_ready_pushes_no_widget(self, with_volume, registry, apns):
        """The other half of the same saving: an ACTIVE/READY flip is a play
        state, and no entry field carries one. Pinned apart from the track
        because the two arrived in the signature for different reasons.
        """
        service = with_volume()
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")
        await service._publish()
        service.machine.get_current_state.return_value = dict(READY)
        apns.send.reset_mock()

        await service._publish()

        assert sent_types(apns) == []

    async def test_losing_the_last_driveable_speaker_pushes_the_widget(
        self, with_volume, registry, apns
    ):
        """The one push that buys a pixel: `any_volume_control` is the half of
        the widget's `isReady` this side can observe, and it dims the logo. A
        mode switch, the local DAC flag and the set of available clients with
        volume control all move it — and all already broadcast VolumeChanged,
        so the coalescer wakes for it without a new trigger.
        """
        service = with_volume(any_volume_control=True)
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")
        await service._publish()
        service._volume_service.get_volume_state = AsyncMock(
            return_value=vol_state(any_volume_control=False))
        apns.send.reset_mock()

        await service._publish()

        assert sent_types(apns) == ["widgets"]

    async def test_a_widget_push_apple_refused_is_retried(
        self, with_volume, registry, apns
    ):
        """The signature is recorded only once Apple has taken the push.

        It used to be stamped before the send, which was survivable while the
        signature moved on every track change — the next track retried it by
        accident. It now moves only on a rare flip, so a stamp-then-fail would
        lose that push for good and leave the logo wrong until WidgetKit's own
        refresh.
        """
        service = with_volume()
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")
        apns.send.return_value = ApnsResult(ok=False, status=0, reason="Unreachable")

        await service._publish()
        assert sent_types(apns) == ["widgets"]        # attempted, refused

        apns.send.return_value = ApnsResult(ok=True, status=200)
        apns.send.reset_mock()
        await service._publish()                       # same state, still unsent

        assert sent_types(apns) == ["widgets"]

    async def test_a_delivered_widget_push_is_not_sent_twice(
        self, with_volume, registry, apns
    ):
        """The other side of the retry: taking delivery into the condition must
        not turn the signature into a no-op that re-pushes every cycle."""
        service = with_volume()
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")

        await service._publish()
        apns.send.reset_mock()
        await service._publish()

        assert sent_types(apns) == []

    async def test_a_dead_token_does_not_leave_the_signature_unrecorded(
        self, with_volume, registry, apns
    ):
        """A 410 is not a transient failure, and the retry must not spin on it.
        `_send_all` purges the token, so the next cycle has no target left —
        which is the branch that records the signature and ends it."""
        service = with_volume()
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")
        apns.send.return_value = ApnsResult(ok=False, status=410, reason="Unregistered",
                                            dead=True, invalidated_at=123.0)

        await service._publish()
        del registry.held["w"]                         # what purge did, in this mock
        apns.send.reset_mock()
        await service._publish()

        assert sent_types(apns) == []
        assert service._widget_signature is not None

    async def test_the_first_publish_after_a_restart_pushes_the_widget(
        self, with_volume, registry, apns
    ):
        """This is what relights a logo the widget left dimmed, and it is why
        no boot hook was added for it. Milō cannot push while it is down, so
        "it is back" can only be said on the way up — and `_widget_signature`
        starting None says it, for free, on the first cycle. Remove that and
        a unit that was unreachable stays dimmed until the widget's own retry,
        which WidgetKit is free to defer.
        """
        service = with_volume()
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")

        assert service._widget_signature is None
        await service._publish()

        assert sent_types(apns) == ["widgets"]

    async def test_the_widget_push_carries_no_state(self, service, registry, apns):
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")

        await service._publish()

        assert apns.send.await_args_list[0].args[1] == {"aps": {"content-changed": True}}


class TestCoalescing:
    """One push per window, carrying the state the window ended on."""

    async def test_a_burst_collapses_into_one_push_carrying_the_last_state(
        self, service, registry, apns, monkeypatch
    ):
        """A rotary turn emits one volume_changed per detent. Without the
        window that is one push per detent, which is exactly the abuse that
        degrades delivery for the whole app — and the one that survives is the
        state the burst ended on, not the one that opened it.

        `on_event` is synchronous, so the 20 calls below cannot be preempted by
        the loop: the collapse is decided by the code, not by how fast this
        machine ran the test.
        """
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        monkeypatch.setattr("backend.core.push.service.MIN_PUSH_INTERVAL_S", 0.02)
        await service._publish()                       # open the session
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        apns.send.reset_mock()
        await service.initialize()

        for i in range(20):
            service.machine.get_current_state.return_value = playing_with(title=f"T{i}")
            service.on_event(VolumeChanged(display="bar", multiroom_enabled=True, state={}))

        await _settled(apns)
        await service.cleanup()

        updates = [c.args[1] for c in apns.send.await_args_list
                   if c.args[2] == "nowplaying"]
        assert len(updates) == 1
        assert updates[0]["aps"]["attributes"]["currentTrack"]["title"] == "T19"

    async def test_a_seek_reaches_the_lock_screen_with_its_new_anchor(
        self, service, registry, apns, monkeypatch
    ):
        """The seek's push carries the playhead it moved to, stamped when it
        moved: that is the anchor iOS extrapolates from next."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        monkeypatch.setattr("backend.core.push.service.MIN_PUSH_INTERVAL_S", 0.02)
        await service._publish()                       # open the session
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        apns.send.reset_mock()
        await service.initialize()

        moved = {"ms": 90000, "at": 1700000030.0, "rate": 1.0}
        service.machine.get_current_state.return_value = playing_with(position=moved)
        service.on_event(SourcePosition(
            source="spotify", session_id="s-1", position=PositionAnchor(**moved),
        ))

        await _settled(apns)
        await service.cleanup()

        updates = [c.args[1]["aps"]["attributes"] for c in apns.send.await_args_list
                   if c.args[2] == "nowplaying"]
        assert [(u["elapsedTime"], u["timestamp"]) for u in updates] == [
            (90.0, "2023-11-14T22:13:50.000Z"),
        ]

    async def _session_open(self, service, registry, apns, monkeypatch, window):
        """A session opened a window ago, the loop running. Returns the clock."""
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        monkeypatch.setattr("backend.core.push.service.MIN_PUSH_INTERVAL_S", window)
        clock = _ShiftedClock()
        monkeypatch.setattr("backend.core.push.service.time", clock)
        await service._publish()                       # open the session
        clock.shift += window                          # a window ago
        registry.held["sess"] = tok(
            PushTokenKind.SESSION, "sess", session_id=service._session_id)
        apns.send.reset_mock()
        await service.initialize()
        return clock

    def _seek(self, service, ms):
        moved = {"ms": ms, "at": 1700000030.0, "rate": 1.0}
        service.machine.get_current_state.return_value = playing_with(position=moved)
        service.on_event(SourcePosition(
            source="podcast", session_id="s-1", position=PositionAnchor(**moved),
        ))

    def _nudge(self, service, title):
        """A `volume_changed`, over a state whose title names the push it is in."""
        service.machine.get_current_state.return_value = playing_with(title=title)
        service.on_event(VolumeChanged(display="bar", multiroom_enabled=True, state={}))

    def _restate(self, service, title):
        """A `source/state`, over a state whose title names the push it is in."""
        service.machine.get_current_state.return_value = playing_with(title=title)
        service.on_event(a_state_event())

    @staticmethod
    def _titles(apns):
        return [c.args[1]["aps"]["attributes"]["currentTrack"]["title"]
                for c in apns.send.await_args_list if c.args[2] == "nowplaying"]

    async def test_a_seek_after_a_quiet_spell_does_not_wait_out_the_window(
        self, service, registry, apns, monkeypatch
    ):
        """Sleeping the window first put the lock screen's new anchor ~1.2 s
        behind a −15/+30 press (measured from Milo-iOS), with nothing to
        coalesce it with. The window here is far longer than `_settled`
        waits: only a push sent at once is seen."""
        await self._session_open(service, registry, apns, monkeypatch, window=30.0)

        self._seek(service, 90000)
        await _settled(apns)
        await service.cleanup()

        updates = [c.args[1]["aps"]["attributes"] for c in apns.send.await_args_list
                   if c.args[2] == "nowplaying"]
        assert [u["elapsedTime"] for u in updates] == [90.0]

    async def test_a_seek_right_after_a_push_still_waits_for_the_window(
        self, service, registry, apns, monkeypatch
    ):
        """The one-per-window ceiling holds for seeks too: a burst of presses
        reaches Apple as one push now and one at the end of the window, never
        one per press."""
        await self._session_open(service, registry, apns, monkeypatch, window=30.0)

        self._seek(service, 90000)
        await _settled(apns)
        self._seek(service, 120000)
        self._seek(service, 150000)
        await asyncio.sleep(0.2)
        await service.cleanup()

        assert len(sent_types(apns)) == 1

    async def test_a_level_change_after_a_quiet_spell_does_not_wait_out_the_window(
        self, service, registry, apns, monkeypatch
    ):
        """A level changed on Milō — the knob, the web UI, Milo-Mac — moves a
        locked phone's bar when its `update` lands, and sleeping the window
        first held it ~1.1 s behind (measured 2026-09-26). The window here is
        far longer than `_settled` waits: only pushes sent at once are seen —
        the first one ever, and one sent a full window after the last."""
        clock = await self._session_open(service, registry, apns, monkeypatch, window=30.0)

        self._nudge(service, "first")
        await _settled(apns)
        clock.shift += 30.0                        # a full window of quiet since
        self._nudge(service, "second")
        await _settled(apns, count=2)
        await service.cleanup()

        assert self._titles(apns) == ["first", "second"]

    async def test_a_knob_turn_is_one_push_now_and_one_at_the_end_of_the_window(
        self, service, registry, apns, monkeypatch
    ):
        """A rotary turn is a burst of `volume_changed`, one per detent, each
        from its own broadcast — so the loop wakes during the burst and the
        rest of it lands while it sleeps. The first detent leaves at once, the
        rest ride on one push carrying the level the turn stopped on, and
        nothing follows it: clearing the flag before the sleep sent that state
        a second time, a window later."""
        window = 0.3
        await self._session_open(service, registry, apns, monkeypatch, window=window)
        sent_at = _clocked(apns)

        self._nudge(service, "detent 0")
        await _settled(apns)
        for i in range(1, 6):
            self._nudge(service, f"detent {i}")
            await asyncio.sleep(0)                 # its own broadcast: the loop may run
        await _settled(apns, count=2, settle=2 * window)
        await service.cleanup()

        assert self._titles(apns) == ["detent 0", "detent 5"]
        assert sent_at[1] - sent_at[0] >= window - CLOCK_SLACK_S

    async def test_pushes_are_never_closer_than_the_window(
        self, service, registry, apns, monkeypatch
    ):
        """Apple's budget is the ceiling this module exists to keep, and
        leaving early must not be a way around it: whatever the mix of events
        and however it is spread, two pushes are a window apart."""
        window = 0.15
        await self._session_open(service, registry, apns, monkeypatch, window=window)
        sent_at = _clocked(apns)

        events = [
            lambda i: self._nudge(service, f"T{i}"),
            lambda i: self._seek(service, i * 10000),
            lambda i: self._restate(service, f"T{i}"),
        ]
        for i, pause in enumerate((0, 0.05, 0, 0.2, 0.01, 0.12, 0, 0.3, 0.02, 0.16)):
            events[i % len(events)](i)
            await asyncio.sleep(pause)
        await asyncio.sleep(2 * window)
        await service.cleanup()

        assert len(sent_at) >= 3
        assert min(b - a for a, b in zip(sent_at, sent_at[1:])) >= window - CLOCK_SLACK_S

    @pytest.mark.parametrize("arrivals", [
        pytest.param(["state"], id="alone"),
        pytest.param(["level", "state"], id="with-a-level-change"),
        pytest.param(["seek", "state"], id="with-a-seek"),
    ])
    async def test_a_state_change_waits_out_the_window(
        self, service, registry, apns, monkeypatch, arrivals
    ):
        """A source or station change passes through "nothing is playing" for
        a second or two, and the wait is what keeps that off the lock screen.
        A level change or a seek arriving with it does not make it leave early.
        The window is far longer than `_settled` waits: nothing may be seen."""
        await self._session_open(service, registry, apns, monkeypatch, window=30.0)

        for kind in arrivals:
            {"state": lambda: self._restate(service, "next"),
             "level": lambda: self._nudge(service, "next"),
             "seek": lambda: self._seek(service, 90000)}[kind]()
        await _settled(apns, deadline=0.3)
        await service.cleanup()

        assert sent_types(apns) == []

    async def test_a_state_change_arriving_while_a_level_change_waits_still_waits_its_window(
        self, service, registry, apns, monkeypatch
    ):
        """The window counts from the state change itself, not from whatever
        woke the loop first. Riding on the level change's shorter wait, a
        source change's "nothing is playing" beat reached Apple 0.19 s after
        it arrived instead of a window later. A lower bound the loop keeps by
        construction: a slow machine only makes the push later."""
        window = 0.5
        await self._session_open(service, registry, apns, monkeypatch, window=window)
        sent_at = _clocked(apns)

        self._nudge(service, "level 1")
        await _settled(apns)
        self._nudge(service, "level 2")            # waits what is left of the window
        await asyncio.sleep(0.1)
        arrived_at = time.monotonic()              # before the deadline is stamped
        self._restate(service, "between sources")
        await _settled(apns, count=2, settle=1.5 * window)
        await service.cleanup()

        after = [t for t in sent_at if t > arrived_at]
        assert after, "the state change was never pushed"
        assert after[0] - arrived_at >= window - CLOCK_SLACK_S

    async def test_a_stream_of_state_changes_cannot_hold_the_push_back(
        self, service, registry, apns, monkeypatch
    ):
        """Only the first state change of a cycle sets its deadline. Were each
        one to push it back, a source publishing faster than the window would
        keep the lock screen on its first state for as long as it published."""
        window = 0.2
        await self._session_open(service, registry, apns, monkeypatch, window=window)

        for i in range(16):                        # 0.8 s: four windows
            self._restate(service, f"T{i}")
            await asyncio.sleep(window / 4)
        pushed_during_the_stream = len(sent_types(apns))
        await service.cleanup()

        assert pushed_during_the_stream >= 2

    async def test_state_changes_spread_over_the_window_produce_one_push(
        self, service, registry, apns, monkeypatch
    ):
        """The window itself, which the synchronous burst cannot show.

        `test_a_burst_collapses_into_one_push_carrying_the_last_state` fires its
        burst through synchronous `on_event` calls, so the loop never gets to
        run between them and a single push proves nothing about coalescing — it
        happens even with no window at all (verified by mutation). A real burst
        arrives from separate `broadcast()` awaits, so the loop CAN wake between
        events; here the events are spread over actual yields, well inside one
        window. Without the sleep in `_loop`, every one of them reaches Apple;
        with the flag cleared before the sleep, the push at the end of the
        window is followed by a second one of the same state.
        """
        window = 0.4
        await self._session_open(service, registry, apns, monkeypatch, window=window)

        for i in range(10):
            self._restate(service, f"T{i}")
            await asyncio.sleep(0.01)      # 0.1s of burst inside a 0.4s window

        await _settled(apns, settle=1.5 * window)
        await service.cleanup()

        assert self._titles(apns) == ["T9"]

    def _announce(self, service, source, session):
        """A `source/state` that carries `session` under `source`, over a state
        that says the same: what a source publishes, and what the cycle reads."""
        state = state_of(source, session)
        service.machine.get_current_state.return_value = state
        wire = AudioStateMachine().state().model_dump()
        wire.update(source=source, session=session, switching=False)
        service.on_event(AudioStateChanged(**wire))

    @staticmethod
    def _skip_beat():
        """What go-librespot reports first on a skip: buffering, no track yet."""
        return session_of(None, phase="loading")

    async def test_a_new_track_of_the_same_source_does_not_wait_out_the_window(
        self, service, registry, apns, monkeypatch
    ):
        """A next/previous press: the skip's buffering beat sets the deadline,
        and the state that names the next track, playing, lifts it. Waiting
        the window out held the new title and cover a full second behind the
        press (Milo-iOS on Spotify, 2026-11-08). The window here is far longer
        than `_settled` waits: only a push sent at once is seen."""
        await self._session_open(service, registry, apns, monkeypatch, window=30.0)

        self._announce(service, "spotify", self._skip_beat())
        await asyncio.sleep(0.05)                  # the loop is asleep on the deadline
        self._announce(service, "spotify", session_of("U", artist="B"))
        await _settled(apns)
        await service.cleanup()

        assert self._titles(apns) == ["U"]

    async def test_a_skip_while_paused_does_not_wait_either(
        self, service, registry, apns, monkeypatch
    ):
        """A track held paused is as settled as one playing."""
        await self._session_open(service, registry, apns, monkeypatch, window=30.0)

        self._announce(service, "spotify", session_of("U", artist="B", phase="paused"))
        await _settled(apns)
        await service.cleanup()

        assert self._titles(apns) == ["U"]

    @pytest.mark.parametrize("source, session", [
        pytest.param("radio", session_of("U", artist="B"), id="another-source"),
        pytest.param("spotify", session_of("T", artist="A", phase="paused"), id="the-same-track"),
        pytest.param("spotify", session_of(None), id="no-track"),
    ])
    async def test_what_is_not_a_settled_new_track_still_waits_out_the_window(
        self, service, registry, apns, monkeypatch, source, session
    ):
        """A track still loading, a source change, a phase change of the
        card's own track, a session with nothing named: each is a beat the
        window absorbs. Nothing may be seen before it ends."""
        await self._session_open(service, registry, apns, monkeypatch, window=30.0)

        self._announce(service, source, session)
        await _settled(apns, deadline=0.3)
        await service.cleanup()

        assert sent_types(apns) == []

    async def test_a_skip_still_loading_leaves_at_once_shown_playing(
        self, service, registry, apns, monkeypatch
    ):
        """go-librespot names the next track, cover included, ~5 ms after the
        press and loads it for 0.1 to 1.6 s (2026-11-08). The card plays, so
        the push leaves on the loading state, and shows it playing: flipping
        the glyph to play for the length of the load is the glitch."""
        await self._session_open(service, registry, apns, monkeypatch, window=30.0)

        self._announce(service, "spotify", session_of("T", artist="A", phase="loading"))
        self._announce(service, "spotify", session_of("U", artist="B", phase="loading"))
        await _settled(apns)
        await service.cleanup()

        attributes = [c.args[1]["aps"]["attributes"] for c in apns.send.await_args_list
                      if c.args[2] == "nowplaying"]
        assert [(a["currentTrack"]["title"], a["isPlaying"]) for a in attributes] == [("U", True)]

    async def test_a_skip_from_a_paused_card_waits_for_the_source_to_settle(
        self, service, registry, apns, monkeypatch
    ):
        """Shown paused, the card has nothing to keep playing through: loading
        reads as paused, and the window absorbs it as before."""
        await self._session_open(service, registry, apns, monkeypatch, window=30.0)
        service._card_playing = False

        self._announce(service, "spotify", session_of("U", artist="B", phase="loading"))
        await _settled(apns, deadline=0.3)
        await service.cleanup()

        assert sent_types(apns) == []

    def test_a_rebuffer_keeps_its_loading_phase(self, service):
        """Only a skip is shown playing through its load. The card's own
        track loading again is a stall, and shown playing iOS would
        extrapolate a playhead that does not move."""
        service._card_track = ("spotify", "spotify:T", "A", None)
        service._card_playing = True

        shown = service._through_a_skip(state_of("spotify", session_of("T", artist="A", phase="loading")))

        assert shown["session"]["phase"] == "loading"

    def test_a_skip_stays_shown_playing_until_it_plays(self, service):
        """A load longer than the window spans two cycles: the second reads
        the next track as the card's own, and must not flip the glyph then."""
        service._card_track = ("spotify", "spotify:T", "A", None)
        service._card_playing = True
        loading = state_of("spotify", session_of("U", artist="B", phase="loading"))

        first = service._through_a_skip(loading)
        service._card_track = service._track_on(first)
        second = service._through_a_skip(loading)
        settled = service._through_a_skip(state_of("spotify", session_of("U", artist="B")))
        rebuffer = service._through_a_skip(loading)

        assert [first["session"]["phase"], second["session"]["phase"]] == ["playing", "playing"]
        assert settled["session"]["phase"] == "playing"
        assert rebuffer["session"]["phase"] == "loading"

    async def test_an_update_that_changes_nothing_on_the_card_is_not_sent(
        self, service, registry, apns, monkeypatch
    ):
        """Sofa dropping and rejoining the multiroom every two seconds emitted a
        `volume_changed` each time, level unchanged: one identical update per
        event (2026-11-08). A device that registers gets its first one all the
        same, and only it: the other device's card has not moved."""
        window = 0.02
        await self._session_open(service, registry, apns, monkeypatch, window=window)

        for _ in range(3):
            self._nudge(service, "T")
            await _settled(apns, settle=3 * window)
        registry.held["ipad"] = tok(
            PushTokenKind.SESSION, "ipad", session_id=service._session_id, device_id="ipad")
        self._nudge(service, "T")
        await _settled(apns, count=2, settle=3 * window)
        await service.cleanup()

        assert [c.args[0].token for c in apns.send.await_args_list
                if c.args[2] == "nowplaying"] == ["sess", "ipad"]

    async def test_the_card_back_from_a_pause_is_pushed_again(
        self, service, registry, apns, monkeypatch
    ):
        """A paused card sent since the last update is what the phone shows:
        the same playing card, back, is a change. Compared with the last update
        instead, a stream that dropped and came back on the same song left the
        Lock Screen paused while the music played."""
        window = 0.02
        await self._session_open(service, registry, apns, monkeypatch, window=window)

        self._nudge(service, "T")
        await _settled(apns, settle=3 * window)
        service.machine.get_current_state.return_value = dict(READY)
        service.on_event(VolumeChanged(display="bar", multiroom_enabled=True, state={}))
        await _settled(apns, count=2, settle=3 * window)
        self._nudge(service, "T")
        await _settled(apns, count=3, settle=3 * window)
        await service.cleanup()

        playing = [c.args[1]["aps"]["attributes"]["isPlaying"] for c in apns.send.await_args_list
                   if c.args[2] == "nowplaying"]
        assert playing == [True, False, True]

    async def test_a_cycle_that_sends_nothing_does_not_restart_the_window(
        self, service, registry, apns, monkeypatch
    ):
        """A satellite flapping in the multiroom wakes a cycle that changes
        nothing on the card. Restarting the window there held a next press
        landing after it back for what was left of the window."""
        window = 0.5
        await self._session_open(service, registry, apns, monkeypatch, window=window)

        self._nudge(service, "T")
        await _settled(apns)
        await asyncio.sleep(window + 0.1)
        self._nudge(service, "T")                  # nothing moved: no push
        await asyncio.sleep(0.05)
        self._announce(service, "spotify", session_of("U", artist="B"))
        await _settled(apns, count=2, deadline=0.3)
        await service.cleanup()

        assert self._titles(apns) == ["T", "U"]

    async def test_a_refused_push_does_not_move_the_card(
        self, service, registry, apns, monkeypatch
    ):
        """The card is what Apple took, not what a cycle read: a skip refused
        on its way leaves the card on the track the phone still shows, so the
        retry is still a new track and leaves at once."""
        await self._session_open(service, registry, apns, monkeypatch, window=30.0)
        apns.send.side_effect = lambda *a, **kw: ApnsResult(ok=False, status=429)

        self._announce(service, "spotify", session_of("U", artist="B"))
        await _settled(apns)
        await service.cleanup()

        assert sent_types(apns) == ["nowplaying"]
        assert service._card_track == ("spotify", "spotify:T", "A", None)

    @pytest.mark.parametrize("state", [
        pytest.param(PLAYING, id="titled"),
        pytest.param({**state_of("cd", session_of(None)), "details": {"kind": "cd", "current_track": 4}},
                     id="untitled-cd-track"),
    ])
    def test_a_state_and_the_card_it_became_name_the_same_track(self, service, state):
        """Read on the state before a push and on the push Apple took after
        it, the track must compare equal, or every cycle would look like a
        skip. An untitled CD track is named by its number, as on the card."""
        track = service._track_on(state)

        assert track is not None
        assert track == service._track_of(build_attributes("sess", state, []))

    async def test_a_new_track_right_after_a_push_still_waits_for_the_cap(
        self, service, registry, apns, monkeypatch
    ):
        """Lifting the state's wait does not lift the one-push-per-window cap:
        two presses in quick succession are two pushes a window apart, and the
        second carries the track the presses ended on."""
        window = 0.5
        await self._session_open(service, registry, apns, monkeypatch, window=window)
        sent_at = _clocked(apns)

        self._announce(service, "spotify", session_of("U", artist="B"))
        await _settled(apns)
        self._announce(service, "spotify", self._skip_beat())
        self._announce(service, "spotify", session_of("V", artist="C"))
        await _settled(apns, count=2, settle=1.5 * window)
        await service.cleanup()

        assert self._titles(apns) == ["U", "V"]
        assert sent_at[1] - sent_at[0] >= window - CLOCK_SLACK_S

    async def test_the_loop_survives_a_failing_cycle(self, service, registry, apns, monkeypatch):
        """A background loop that dies on one bad cycle stops pushing for the
        life of the process, with one line in a journal nobody reads."""
        monkeypatch.setattr("backend.core.push.service.MIN_PUSH_INTERVAL_S", 0.02)
        service.machine.get_current_state.side_effect = RuntimeError("boom")
        await service.initialize()

        service.on_event(VolumeChanged(display="bar", multiroom_enabled=True, state={}))
        await asyncio.sleep(0.15)

        service.machine.get_current_state.side_effect = None
        service.machine.get_current_state.return_value = dict(PLAYING)
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")
        service.on_event(VolumeChanged(display="bar", multiroom_enabled=True, state={}))
        await _settled(apns)
        await service.cleanup()

        assert sent_types(apns) == ["widgets"]


class TestAnUnwritableRegistryFile:
    """What Apple took stays taken when `push_tokens.json` cannot be written.

    The real registry over `tmp_path`, its writes refused once the tokens are
    in — a full SD card, a rootfs remounted read-only. The stamp and the purge
    are bookkeeping; an exception out of them lost a `start` Apple had
    delivered, so every cycle opened one more rival session on the Lock
    Screen, and re-sent an `end` that kept any new `start` out for
    `END_WATCH_S`.
    """

    @pytest.fixture
    def real_registry(self, tmp_path):
        reg = PushTokenRegistry()
        reg.tokens_file = tmp_path / "push_tokens.json"
        return reg

    @pytest.fixture
    def on_disk(self, real_registry, apns):
        svc = PushService(token_registry=real_registry, apns_client=apns)
        machine = MagicMock()
        machine.get_current_state = MagicMock(return_value=dict(PLAYING))
        svc.set_state_machine(machine)
        svc.machine = machine
        return svc

    @staticmethod
    def refuse_writes(monkeypatch):
        def full(*_args, **_kwargs):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(token_registry_module, "save_versioned_json", full)

    async def test_a_start_apple_took_is_kept_when_the_stamp_cannot_be_written(
        self, on_disk, real_registry, apns, monkeypatch
    ):
        await real_registry.register(
            "pts", PushTokenKind.PUSH_TO_START, ApnsEnvironment.SANDBOX, "phone-1")
        self.refuse_writes(monkeypatch)

        for _ in range(3):
            await on_disk._publish()

        assert sent_events(apns) == ["start"]
        assert on_disk._session_id == sent_sessions(apns)[0]

    async def test_an_end_apple_took_is_not_resent_when_the_stamp_cannot_be_written(
        self, on_disk, real_registry, apns, monkeypatch
    ):
        await real_registry.register(
            "pts", PushTokenKind.PUSH_TO_START, ApnsEnvironment.SANDBOX, "phone-1")
        await on_disk._publish()
        ended = on_disk._session_id
        await real_registry.register(
            "sess", PushTokenKind.SESSION, ApnsEnvironment.SANDBOX, "phone-1",
            session_id=ended)
        self.refuse_writes(monkeypatch)
        on_disk.machine.get_current_state.return_value = dict(STOPPED)
        past_the_grace(on_disk)
        apns.send.reset_mock()

        await on_disk._publish()
        on_disk.machine.get_current_state.return_value = dict(PLAYING)
        for _ in range(3):
            await on_disk._publish()

        assert sent_events(apns) == ["end", "start"]
        assert sent_sessions(apns)[0] == ended
        assert on_disk._session_id == sent_sessions(apns)[1] != ended


class TestPurge:
    """A dead token is dropped; a live one is never collateral."""

    async def test_a_dead_token_is_purged(self, service, registry, apns):
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")
        apns.send.return_value = ApnsResult(ok=False, status=410, reason="Unregistered",
                                            dead=True, invalidated_at=123.0)

        await service._publish()

        registry.purge.assert_awaited_once_with("w", invalidated_at=123.0)

    async def test_a_delivered_push_is_stamped_on_the_token(self, service, registry, apns):
        """`last_push_at` is the registry's only observable: there is no read
        route, so an operator diagnosing "the widget never updates" has nothing
        but this file. It sat at null through three real 200s from the unit on
        2026-09-19 because nothing called mark_pushed — the field existed and
        answered no question."""
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")

        await service._publish()

        registry.mark_pushed.assert_awaited_once_with(["w"])

    async def test_a_refused_push_is_not_stamped(self, service, registry, apns):
        """Stamping a send Apple refused would make the file say the opposite
        of what happened — the token would read as recently used at the exact
        moment it stopped working."""
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")
        apns.send.return_value = ApnsResult(ok=False, status=0, reason="Unreachable")

        await service._publish()

        registry.mark_pushed.assert_not_awaited()

    async def test_a_transient_failure_purges_nothing(self, service, registry, apns):
        """Apple unreachable is not a verdict about the token."""
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")
        apns.send.return_value = ApnsResult(ok=False, status=0, reason="Unreachable")

        await service._publish()

        registry.purge.assert_not_awaited()

    async def test_nothing_is_sent_without_a_signing_key(self, service, registry, apns):
        """Fail open: a unit with no key runs every other feature normally."""
        registry.held["w"] = tok(PushTokenKind.WIDGET, "w")
        apns.available = False

        await service._publish()

        apns.send.assert_not_awaited()


def test_the_interval_is_a_real_ceiling():
    """Guards the constant against being tuned to zero — at which point the
    coalescer is a no-op and every burst reaches Apple whole."""
    assert MIN_PUSH_INTERVAL_S >= 1.0


class TestTheDeviceList:
    """Which speakers the lock screen is given a slider for.

    Never exercised until now: the `service` fixture above wires no volume
    service, so every test in this file takes `_devices`' early return and the
    whole body — the filter AND the normalization — ran nowhere.

    What breaks when these fail is invisible from this side. The phone builds a
    master gesture by averaging the sliders it was handed, so a list wider than
    the one Milō averages into `global_volume_db` makes the two sides name
    different numbers for "the house volume" — and it makes the app disagree
    with itself, since awake it builds the same list from /api/volume/state and
    filters on exactly these two flags.
    """

    LIMITS = VolumeConfig(limit_min_db=-78.0, limit_max_db=-8.0)

    @pytest.fixture
    def volumes(self):
        def state(**clients):
            return VolumeState(
                mode="multiroom",
                global_volume_db=-43.0,
                global_mute=False,
                limit_min_db=self.LIMITS.limit_min_db,
                limit_max_db=self.LIMITS.limit_max_db,
                clients=clients,
            )
        return state

    @pytest.fixture
    def wired(self, registry, apns, volumes):
        """The fixture the rest of this file deliberately does without."""
        def build(**clients):
            volume_service = MagicMock()
            volume_service.get_volume_state = AsyncMock(return_value=volumes(**clients))
            volume_service.volume_config = self.LIMITS
            client_registry = MagicMock()
            client_registry.get_all_clients = MagicMock(return_value={
                mac: SimpleNamespace(name=mac.capitalize()) for mac in clients
            })
            return PushService(
                token_registry=registry, apns_client=apns,
                volume_service=volume_service, client_registry_service=client_registry,
            )
        return build

    async def test_a_speaker_that_is_playing_gets_its_level_on_the_sliders_scale(
        self, wired
    ):
        """-43 dB is the middle of -78..-8, and the phone is told 0.5 — never
        the decibel, and never a fraction of a range this unit does not use."""
        service = wired(kitchen=ClientVolume(
            volume_db=-43.0, mute=False,
        ))

        devices = await service._devices()

        assert [(d.id, d.name, d.volume) for d in devices] == [("kitchen", "Kitchen", 0.5)]

    async def test_an_unavailable_speaker_is_not_offered_a_slider(self, wired):
        """It is out of `global_volume_db`'s average, so a handle for it moves
        the phone's idea of the house volume and not Milō's."""
        service = wired(
            kitchen=ClientVolume(volume_db=-43.0, mute=False),
            garden=ClientVolume(volume_db=-20.0, mute=False, available=False),
        )

        assert [d.id for d in await service._devices()] == ["kitchen"]

    async def test_a_dac_client_is_not_offered_a_slider(self, wired):
        """Same argument, other flag: an external amp owns its own level, so
        Milō neither counts it nor can move it."""
        service = wired(
            kitchen=ClientVolume(volume_db=-43.0, mute=False),
            study=ClientVolume(volume_db=-30.0, mute=False, volume_control=False),
        )

        assert [d.id for d in await service._devices()] == ["kitchen"]


class TestAWallClockNotSetYet:
    """A Pi has no battery clock: until timesyncd's first synchronization,
    measured at ~240 s after a boot, the real ApnsClient answers every send
    ClockNotSet and sends nothing. That is not a device refusing a card.
    Counted as one, the update was given up after its retries (150 s) while
    the clock was still unset, and the Lock Screen kept the previous track
    until the next one; an `end` let its tokens go without ever being sent,
    and the card stayed up. The mock below is Apple behind that client."""

    @staticmethod
    def _behind_an_unset_clock(service, registry, apns, monkeypatch):
        """The client as it answers before the clock is set, the service's
        waits scaled down so the unset spell outlasts every retry budget.
        Returns the clock switch and what reached Apple, in order, with each
        unregistration among them."""
        monkeypatch.setattr("backend.core.push.service.MIN_PUSH_INTERVAL_S", 0.01)
        monkeypatch.setattr("backend.core.push.service.UPDATE_RETRY_S", 0.02)
        monkeypatch.setattr("backend.core.push.service.END_RETRY_S", 0.02)
        monkeypatch.setattr("backend.core.push.service.WAKE_MARGIN_S", 0.001)
        monkeypatch.setattr("backend.core.push.service.CLOCK_WAIT_S", 0.01)
        clock = {"set": False}
        world = {"held": [], "events": []}

        async def synchronized():
            return clock["set"]

        async def send(target, payload, push_type, **kwargs):
            if not clock["set"]:
                world["held"].append(target.token)
                return ApnsResult(ok=False, status=0, reason="ClockNotSet")
            world["events"].append(("sent", target.token, payload["aps"].get("event")))
            return ApnsResult(ok=True, status=200)

        apns.clock_synchronized = AsyncMock(side_effect=synchronized)
        apns.send.side_effect = send
        unregister = registry.unregister

        async def unregistering(token):
            world["events"].append(("unregistered", token))
            return await unregister(token)

        registry.unregister = unregistering
        return clock, world

    @staticmethod
    async def _until(condition, deadline=3.0):
        """Poll for `condition`; a slow machine makes this slower, never wrong."""
        waited = 0.0
        while not condition() and waited < deadline:
            await asyncio.sleep(0.01)
            waited += 0.01

    async def test_an_update_waits_for_the_clock_and_then_goes(
        self, service, registry, apns, monkeypatch, caplog
    ):
        """The app opened its session while the clock was unset: nothing is
        tried, nothing is counted, and the update goes on the first cycle the
        clock allows — with nothing else on the bus."""
        clock, world = self._behind_an_unset_clock(service, registry, apns, monkeypatch)
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id="APP-2")

        with caplog.at_level("INFO", logger="backend.core.push.service"):
            await service.initialize()
            service.on_event(a_state_event())
            await service.align_session_to_playback("phone-1")
            await asyncio.sleep(0.3)          # ~15 retry spacings, unset throughout
            clock["set"] = True
            await self._until(lambda: world["events"])
            await service.cleanup()

        assert world["held"] == [], "a push was tried before the clock was set"
        assert ("sent", "sess", "update") in world["events"]
        assert not [r for r in caplog.records
                    if "refused" in r.getMessage() or "never taken" in r.getMessage()]

    async def test_an_end_waits_for_the_clock_and_is_sent_before_its_token_goes(
        self, service, registry, apns, monkeypatch
    ):
        """The source is left while the clock is unset: the `end` goes once
        the clock is set, and its token is let go only after Apple took it."""
        clock, world = self._behind_an_unset_clock(service, registry, apns, monkeypatch)
        registry.held["pts"] = tok(PushTokenKind.PUSH_TO_START, "pts")
        registry.held["sess"] = tok(PushTokenKind.SESSION, "sess", session_id="APP-2")

        await service.initialize()
        service.on_event(a_state_event())
        await asyncio.sleep(0.05)
        service.machine.get_current_state.return_value = dict(STOPPED)
        service.on_event(a_state_event())
        await asyncio.sleep(0.3)              # past END_ATTEMPTS spacings, unset throughout
        clock["set"] = True
        await self._until(lambda: ("unregistered", "sess") in world["events"])
        await service.cleanup()

        assert world["held"] == [], "a push was tried before the clock was set"
        assert ("sent", "sess", "end") in world["events"]
        assert world["events"].index(("sent", "sess", "end")) < world["events"].index(
            ("unregistered", "sess")
        )
