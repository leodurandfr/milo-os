"""Radio, Podcast and Music Library on the session model, driven through mpv.

Each scenario is a failure measured on a unit or an owner decision, observed
only through the outside world: MpvSim for mpv (tests/mpv_sim.py — what mpv
0.40 was measured to announce), a real AudioStateMachine for the wire, fakes
for the catalogues and the podcast progress file. What mpv says is the truth:
a session plays when mpv says sound started, ends for the reason mpv's end
gives, and survives what the source's declared policies say it survives.
"""
import asyncio
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, Mock

import pytest

from backend.core import audio_source, state as state_module
from backend.core.models.audio_state import AudioSource
from backend.shared import mpv_audio_source
from backend.shared.mpv_audio_source import MpvAudioSource
from backend.sources.music_library import source as library_module
from backend.sources.music_library.source import MusicLibrarySource
from backend.sources.podcast.podcast_catalog import PodcastCatalog
from backend.sources.podcast.rss_parser import make_episode_id
from backend.sources.podcast.source import PodcastSource
from backend.sources.radio import source as radio_module
from backend.sources.radio.source import RadioSource
from backend.sources.radio.stream_access import StreamAccess
from backend.tests.golden.harness import (
    EPOCH, AsyncioProxy, TickGate, WireReader, instant_short_sleep, make_settings,
    make_state_machine, make_systemd, settle,
)
from backend.tests.golden.test_wire_music_library import (
    ALBUM, FakeNavidrome, FakeShares,
)
from backend.tests.golden.test_wire_podcast import (
    EPISODE_A, EPISODE_B, FakeCatalog, MemoryPodcastData,
)
from backend.tests.golden.test_wire_radio import FIP, NOVA, FakeShazam
from backend.tests.mpv_sim import MpvSim
from backend.tests.test_podcast_catalogue import _FakeResponse, _answers_with, _lookup, _raises

# The loading watchdog, shortened: the timers below 1 s run at once here
# (instant_short_sleep), so a stall that outlives it ends inside settle().
WATCHDOG_S = 0.5


class Rig(WireReader):
    """One source on a real state machine, mpv simulated, time in steps."""

    source_enum: AudioSource

    def __init__(self, monkeypatch, settings: Optional[Dict[str, Any]] = None):
        self.mpv = MpvSim()
        self.gate = TickGate()
        monkeypatch.setattr(mpv_audio_source, "MpvController", lambda **_: self.mpv)
        monkeypatch.setattr(mpv_audio_source, "asyncio", AsyncioProxy(self.gate.sleep))
        monkeypatch.setattr(audio_source, "asyncio", AsyncioProxy(instant_short_sleep))
        # Anchors stamped on a frozen wall clock: the playhead the wire gives
        # moves only when mpv's does, so a position reads exactly.
        monkeypatch.setattr(audio_source, "wall_time", lambda: EPOCH)
        monkeypatch.setattr(audio_source, "step_reference", lambda: 0.0)
        monkeypatch.setattr(MpvAudioSource, "STALL_TIMEOUT_S", WATCHDOG_S, raising=False)
        monkeypatch.setattr(state_module.AudioStateMachine, "ALSA_RELEASE_SETTLE_S", 0)
        self.machine, self.recorder = make_state_machine()
        self.settings = make_settings(settings)
        self.settings.load_settings = AsyncMock(return_value={"language": "english", "wifi": {"country": ""}})
        self.systemd = make_systemd()

    def register(self, source) -> None:
        self.source = source
        self.machine.register_source(self.source_enum, source)

    async def select(self) -> None:
        await self.machine.transition_to_source(self.source_enum)
        await settle()

    async def leave(self) -> None:
        await self.machine.transition_to_source(AudioSource.NONE)
        await settle()

    async def command(self, cmd: str, data: Optional[dict] = None) -> dict:
        result = await self.source.command(cmd, data)
        await settle()
        return result

    async def tick(self, times: int = 1) -> None:
        await self.gate.tick(times)

    async def reroute(self) -> None:
        async def apply_mode() -> None:
            return None
        await self.machine.reroute_active_source(apply_mode)
        await settle()

    def details(self) -> Dict[str, Any]:
        return self.state()["details"] or {}

    def loads(self) -> List[tuple]:
        return [c for c in self.mpv.sent if c[0] == "loadfile"]


# === Radio ===

class RadioRig(Rig):
    source_enum = AudioSource.RADIO

    def __init__(self, monkeypatch, settings=None):
        super().__init__(monkeypatch, settings)
        monkeypatch.setattr(radio_module, "ShazamRecognitionService", FakeShazam)
        source = RadioSource(
            {"mpv_socket": "/nonexistent/radio.sock"}, state_machine=self.machine,
            settings_service=self.settings, systemd_manager=self.systemd,
        )
        # The real store, wired to the source by its constructor, for the
        # scenarios that need it; every other one reads the fake below.
        self.real_station_data = source._station_data
        data = Mock()
        data.initialize = AsyncMock()
        data.is_favorite = Mock(side_effect=lambda sid: sid in ("fip", "nova"))
        data.favorite_ids = ["fip", "nova"]
        data.favorite_count = 2
        data.get_local_station = Mock(
            side_effect=lambda sid: {"fip": FIP, "nova": NOVA}.get(sid)
        )
        data.is_station_shazam_enabled = Mock(return_value=True)
        source._station_data = data
        api = Mock()
        api.get_station_by_id = AsyncMock(return_value=None)
        api.increment_station_clicks = AsyncMock()
        source._radio_api = api
        source._artwork = Mock()
        source._artwork.resolve = AsyncMock(return_value=None)
        # The stream's answer to the radio asking a host which server it is:
        # the Set-Cookie lines it hands out (none unless a scenario says so),
        # and every ask, as (url, agent); `host_ask_error` is what an ask
        # raises instead (the stream unreachable).
        self.set_cookie_lines: list = []
        self.host_asks: list = []
        self.host_ask_error: Optional[BaseException] = None

        async def fetch(url, agent):
            self.host_asks.append((url, agent))
            if self.host_ask_error is not None:
                raise self.host_ask_error
            return list(self.set_cookie_lines)

        source._stream_access = StreamAccess(fetch=fetch)
        self.register(source)

    async def tune(self, station: dict) -> dict:
        return await self.command("play_station", {"station_id": station["id"]})

    def station(self) -> Optional[str]:
        """The station on screen: tuned, or the one a play re-tunes."""
        return (self.details().get("station") or {}).get("id")


@pytest.fixture
def radio(monkeypatch):
    return RadioRig(monkeypatch)


async def test_radio_stream_that_stalls_ends_and_keeps_the_station(radio):
    """A stream that stops delivering (mpv: paused-for-cache, then nothing
    for minutes) used to keep its session on silence forever. Past the loading
    watchdog the session ends as a lost stream: a banner, no session, and the station
    kept so a press re-tunes it."""
    await radio.select()
    await radio.tune(FIP)
    await radio.tick()
    assert radio.playing()

    await radio.mpv.stalls()
    await radio.tick()
    await settle()

    state = radio.state()
    assert state["session"] is None
    assert radio.station() == "fip"
    assert "stream_disconnected" in radio.errors()


async def test_radio_stall_publishes_no_playhead(radio, real_watchdog):
    """A live stream has no position: the playhead the mpv sources re-read
    when sound stops is the source's own hook, which Radio leaves empty. Read
    from mpv's time-pos instead, a stall would anchor a progress bar on a live
    station (the player draws one wherever the state carries a position)."""
    await radio.select()
    await radio.tune(FIP)
    radio.mpv.playhead(42)
    await radio.tick()
    assert radio.playing()

    await radio.mpv.stalls()
    await settle()

    assert radio.buffering()
    assert radio.session()["position"] is None


async def test_radio_stream_that_ends_after_its_sound_is_a_lost_stream(radio):
    """A live stream has no normal end: mpv's `eof` after the first sound is the
    server going away (measured on the unit: a killed server ends in `eof`).
    Read as a finished content, the station was forgotten with no banner."""
    await radio.select()
    await radio.tune(FIP)
    await radio.mpv.ends("eof")
    await settle()

    assert not radio.active()
    assert radio.errors() == ["stream_disconnected"]
    assert radio.station() == "fip"


async def test_radio_dead_url_is_reported_when_mpv_says_so(radio):
    """A station whose URL does not open is reported from mpv's own end
    (end-file reason=error, 1-1.3 s measured), not after five polls."""
    radio.mpv.broken["fip.mp3"] = "loading failed"
    await radio.select()
    await radio.tune(FIP)

    assert not radio.active()
    assert radio.errors() == ["stream_load_failed"]
    assert radio.station() == "fip"


class PlaylistServer:
    """A station's web server, on loopback: one playlist file at `/<name>`,
    sent in several writes (a body read with `read(n)` stops at the first one),
    and every request it answered."""

    def __init__(self, body: str, status: int = 200):
        self.body, self.status = body, status
        self.requests: List[str] = []

    async def __aenter__(self) -> "PlaylistServer":
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        async def serve(request):
            self.requests.append(f"{request.method} {request.path}")
            if self.status != 200:
                return web.Response(status=self.status)
            response = web.StreamResponse(headers={"Content-Type": "audio/x-scpls"})
            await response.prepare(request)
            data = self.body.encode()
            for i in range(0, len(data), 16):
                await response.write(data[i:i + 16])
                await asyncio.sleep(0)
            await response.write_eof()
            return response

        app = web.Application()
        app.router.add_get("/{name}", serve)
        self._server = TestServer(app)
        await self._server.start_server()
        return self

    async def __aexit__(self, *exc) -> None:
        await self._server.close()

    def station(self, name: str) -> dict:
        return {"id": "soma", "name": "SomaFM Groove Salad",
                "url": str(self._server.make_url(f"/{name}"))}


SOMA_STREAM = "http://ice.somafm.example/groovesalad-128-mp3"
SOMA_PLS = (
    "[playlist]\r\nnumberofentries=2\r\n"
    f"File1={SOMA_STREAM}\r\nTitle1=SomaFM: Groove Salad\r\nLength1=-1\r\n"
    "File2=http://ice2.somafm.example/groovesalad-128-mp3\r\nVersion=2\r\n"
)


def _local(radio, station: dict) -> None:
    """`station` is one the user added (POST /api/radio/custom keeps its URL as typed)."""
    known = {"fip": FIP, "nova": NOVA, station["id"]: station}
    radio.source._station_data.get_local_station.side_effect = known.get


@pytest.fixture
def real_watchdog(monkeypatch):
    """The unit's watchdog: the rig's 0.5 s one fires at once, while a real
    fetch over loopback is still in flight."""
    monkeypatch.setattr(MpvAudioSource, "STALL_TIMEOUT_S", 30.0, raising=False)


async def test_radio_station_behind_a_playlist_plays(radio, real_watchdog):
    """A custom station added by its `.pls` link was handed to mpv as is: with
    the unit's `reconnect_at_eof=1`, ffmpeg fetched the playlist again at every
    EOF (54 795 GETs in 40 s, measured) and the load ended LOAD_FAILED. The
    playlist is read once, and mpv plays the stream it lists."""
    radio.mpv.playlists["soma.pls"] = SOMA_STREAM
    async with PlaylistServer(SOMA_PLS) as server:
        station = server.station("soma.pls")
        _local(radio, station)
        await radio.select()
        await radio.tune(station)
        await radio.tick()

        assert radio.playing()
        assert radio.errors() == []
        assert radio.loads()[-1][1] == SOMA_STREAM
        assert server.requests == ["GET /soma.pls"]


@pytest.mark.parametrize("status, body", [
    (404, ""),
    (200, "[playlist]\nnumberofentries=0\nVersion=2\n"),
], ids=["not-found", "no-stream-listed"])
async def test_radio_playlist_that_cannot_be_fetched_fails_the_load(radio, real_watchdog, status, body):
    """A playlist that gives no stream is a load that failed, with its banner —
    never the playlist URL handed to mpv anyway, which loops on it."""
    radio.mpv.playlists["soma.pls"] = SOMA_STREAM
    async with PlaylistServer(body, status) as server:
        station = server.station("soma.pls")
        _local(radio, station)
        await radio.select()
        await radio.tune(station)

        assert not radio.active()
        assert radio.errors() == ["stream_load_failed"]
        assert radio.loads() == []


async def test_radio_playlist_stream_that_ends_is_a_lost_stream(radio):
    """A playlist mpv expands itself (no extension to tell, a server that
    answers Range) ends its entry `reason=redirect` and starts the one it
    inserted. Only the first entry was the session's: the stream's sound
    counted, its end did not, and the session stayed PLAYING on a silent mpv."""
    station = {"id": "listen", "name": "Listen", "url": "http://stream.example/listen"}
    _local(radio, station)
    radio.mpv.playlists["/listen"] = "http://stream.example/live-128.mp3"
    radio.mpv.loops_on_playlists = False
    await radio.select()
    await radio.tune(station)
    await radio.tick()
    assert radio.playing()

    await radio.mpv.ends("eof")
    await settle()

    assert not radio.active()
    assert radio.errors() == ["stream_disconnected"]


async def test_radio_knob_during_buffering_stops_then_retunes_the_shown_station(radio, monkeypatch):
    """While a station buffers, the knob re-tuned whatever was stopped
    last — not the station on screen. A press on a loading station stops it;
    the next press brings back that same station."""
    from backend.hardware.playback_dispatch import PlaybackDispatcher

    monkeypatch.setattr(MpvAudioSource, "STALL_TIMEOUT_S", 60.0, raising=False)
    radio.mpv.auto_open = False
    await radio.select()
    await radio.tune(NOVA)
    await radio.mpv.opens()
    await radio.command("stop")
    await radio.tune(FIP)                   # buffering, no sound yet
    dispatcher = PlaybackDispatcher(radio.machine, device="rotary")

    await dispatcher.dispatch_play_pause()
    await settle()
    assert [load[1] for load in radio.loads()] == [NOVA["url"], FIP["url"]]
    assert not radio.active()

    await dispatcher.dispatch_play_pause()
    await settle()
    assert radio.loads()[-1][1] == FIP["url"]


async def test_a_knob_press_the_radio_refuses_leaves_a_warning(radio, caplog):
    """`command()` answers a refusal as a value and logs it at DEBUG only, so
    a knob, IR or BT-remote press radio turned down (nothing on screen to
    re-tune) left no trace at all: the button did nothing, with nothing to
    diagnose it by in the journal or errors.log."""
    from backend.hardware.playback_dispatch import PlaybackDispatcher

    await radio.select()
    refusal = await radio.command("resume_playback")
    assert refusal["success"] is False
    caplog.clear()

    await PlaybackDispatcher(radio.machine, device="rotary").dispatch_play_pause()

    warnings = [
        r.getMessage() for r in caplog.records
        if r.name == "backend.hardware.playback_dispatch" and r.levelname == "WARNING"
    ]
    assert len(warnings) == 1
    assert "radio" in warnings[0] and refusal["error"] in warnings[0]
    assert "rotary" in warnings[0]
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


async def test_radio_shazam_stops_with_the_session(radio):
    """After mpv died, Shazam kept recording the station every 20 s."""
    await radio.select()
    await radio.tune(NOVA)                  # no in-band titles
    await radio.tick(1 + 4 * 8)             # past the in-band grace
    await settle()
    shazam = radio.source._shazam
    assert shazam.is_running

    await radio.mpv.dies()
    await radio.tick()
    await settle()

    assert not shazam.is_running
    assert not radio.active()


async def test_radio_reroute_mid_play_plays_the_station_again(radio):
    """Decision 2026-09-23: a multiroom toggle mid-play resumes playing."""
    await radio.select()
    await radio.tune(FIP)
    await radio.tick()

    await radio.reroute()

    assert radio.loads()[-1][1] == FIP["url"]
    state = radio.state()
    assert state["session"] is not None
    assert state["session"]["phase"] == "playing"


async def test_a_source_a_multiroom_toggle_failed_to_bring_back_does_not_play_when_selected(radio):
    """A toggle mid-play whose restart fails leaves the source failed. Selected
    again within the resume window, it played by itself: the point still said
    a toggle had interrupted it. Selecting a source never plays."""
    await radio.select()
    await radio.tune(FIP)
    await radio.tick()
    starts = radio.systemd.start
    radio.systemd.start = AsyncMock(return_value=False)
    await radio.reroute()
    assert radio.state()["service"] == "failed"
    radio.systemd.start = starts
    await radio.leave()
    loaded = len(radio.loads())

    await radio.select()

    assert radio.station() == "fip"
    assert not radio.playing()
    assert len(radio.loads()) == loaded


async def test_radio_mpv_stopped_by_systemd_ends_without_a_banner(radio):
    """A backend restart stops the source's mpv unit first (BindsTo +
    After=), while the backend still runs. Read as a crash, it logged an
    ERROR and raised a "stream disconnected" banner the kiosk kept after the
    restart; it is a stop someone asked for (measured 5 times on 2026-09-25)."""
    radio.systemd.unit_state = AsyncMock(return_value=("deactivating", "success"))
    await radio.select()
    await radio.tune(FIP)
    await radio.tick()

    await radio.mpv.dies()
    await settle()

    assert radio.session_ends() == ["user_stop"]
    assert radio.errors() == []


async def test_radio_mpv_that_crashes_is_still_a_death_with_a_banner(radio):
    """The other half of a stop on purpose: an mpv killed under a session (systemd brings it
    back: `activating`, Result `signal`) is still a death, reported once."""
    radio.systemd.unit_state = AsyncMock(return_value=("activating", "signal"))
    await radio.select()
    await radio.tune(FIP)
    await radio.tick()

    await radio.mpv.dies()
    await settle()

    assert radio.session_ends() == ["daemon_died"]
    assert radio.errors() == ["stream_disconnected"]


async def test_radio_play_before_the_source_is_selected_is_refused_not_failed(radio, caplog):
    """Right after a backend restart no source is started, and a play that
    reached radio then (a dev script, a client racing the restart) ended
    LOAD_FAILED: an ERROR in errors.log and a
    "stream did not load" banner on every screen, for a stream never tried."""
    result = await radio.tune(FIP)

    assert result["success"] is False
    assert radio.loads() == []
    assert radio.session_ends() == []
    assert radio.errors() == []
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


async def test_radio_left_keeps_its_station_when_a_late_play_is_refused(radio):
    """The same refusal once radio was left, for a play and for the resume
    that re-tunes (a RESUME command, so not refused by its scope): neither
    reaches a stopped mpv, and the station left is still the one a return
    re-tunes."""
    await radio.select()
    await radio.tune(FIP)
    await radio.tick()
    await radio.leave()
    loads = len(radio.loads())

    assert (await radio.tune(NOVA))["success"] is False
    assert (await radio.command("resume_playback"))["success"] is False

    await radio.select()
    assert len(radio.loads()) == loads
    assert radio.errors() == []
    assert radio.station() == "fip"


# === Podcast ===

class PodcastRig(Rig):
    source_enum = AudioSource.PODCAST

    def __init__(self, monkeypatch, settings=None):
        super().__init__(monkeypatch, settings)
        source = PodcastSource(
            {"mpv_socket": "/nonexistent/podcast.sock"}, state_machine=self.machine,
            settings_service=self.settings, systemd_manager=self.systemd,
        )
        self.data = MemoryPodcastData()
        source._podcast_data = self.data
        source._podcast_api = FakeCatalog()
        self.register(source)

    async def play(self, episode: dict) -> dict:
        return await self.command("play_episode", {"episode_uuid": episode["uuid"]})

    def episode(self) -> Optional[str]:
        """The episode on screen: live, or the one kept to resume."""
        return (self.details().get("episode") or {}).get("uuid")


@pytest.fixture
def podcast(monkeypatch):
    return PodcastRig(monkeypatch)


async def test_podcast_switching_away_keeps_the_episode_to_resume(podcast):
    """A source switch handed nothing to the resume slot — coming back
    showed the episode before, or nothing. The episode left comes back, at the
    second it was left."""
    await podcast.select()
    await podcast.play(EPISODE_A)
    podcast.mpv.playhead(300)
    await podcast.tick()

    await podcast.leave()
    await podcast.select()

    state = podcast.state()
    assert state["session"] is None
    assert podcast.episode() == EPISODE_A["uuid"]
    assert state["resume"]["position_ms"] == 300_000


async def test_podcast_play_before_the_source_is_selected_is_refused_not_failed(podcast):
    """The radio rule holds for every mpv source: an episode played while
    podcast is not started opens nothing and raises no banner."""
    result = await podcast.play(EPISODE_A)

    assert result["success"] is False
    assert podcast.loads() == []
    assert podcast.errors() == []


async def test_podcast_resume_after_leaving_is_refused_not_failed(podcast):
    """`resume` reopens the episode left behind: a load like a play, reached
    by a RESUME command."""
    await podcast.select()
    await podcast.play(EPISODE_A)
    await podcast.tick()
    await podcast.leave()
    loads = len(podcast.loads())

    assert (await podcast.command("resume"))["success"] is False
    assert len(podcast.loads()) == loads
    assert podcast.errors() == []


async def test_podcast_dead_url_is_not_marked_listened(podcast):
    """An episode whose URL does not open was marked "listened" and left
    the in-progress list, with no message."""
    podcast.mpv.broken["daily-0921"] = "loading failed"
    await podcast.select()
    await podcast.play(EPISODE_A)
    await podcast.tick(2)

    assert podcast.data.completed == []
    assert podcast.errors() == ["stream_load_failed"]
    assert not podcast.active()
    assert podcast.episode() == EPISODE_A["uuid"]


async def test_podcast_outgoing_episode_is_not_marked_listened(podcast, monkeypatch):
    """A playhead read already in flight when another episode starts saw
    mpv idle between the two loads and marked the outgoing one "listened"."""
    await podcast.select()
    await podcast.play(EPISODE_A)
    podcast.mpv.playhead(120)

    read_held, progress_held = asyncio.Event(), asyncio.Event()
    real_read, real_progress = podcast.mpv.get_property, podcast.data.get_playback_progress

    async def held_read(name, timeout=None):
        if not read_held.is_set():
            await read_held.wait()
        return await real_read(name, timeout)

    async def held_progress(uuid):
        await progress_held.wait()
        return await real_progress(uuid)

    podcast.mpv.get_property = held_read
    podcast.data.get_playback_progress = held_progress
    podcast.gate._event.set()                # one monitor pass starts, and waits on mpv
    await settle()
    switching = asyncio.create_task(podcast.source.command(
        "play_episode", {"episode_uuid": EPISODE_B["uuid"]}
    ))
    await settle()                           # the switch stopped mpv, waits on the disk
    read_held.set()
    await settle()
    progress_held.set()
    await switching
    await settle()

    assert EPISODE_A["uuid"] not in podcast.data.completed


async def test_podcast_load_that_raises_is_one_failure_not_a_stuck_spinner(podcast, monkeypatch):
    """The session is open and published before its load runs: an exception
    from the load left it LOADING until the watchdog, and reported the one
    failure twice (playback_failed, then stream_load_failed 30 s later)."""
    monkeypatch.setattr(MpvAudioSource, "STALL_TIMEOUT_S", 60.0, raising=False)
    await podcast.select()

    async def broken_load(*a, **k):
        raise RuntimeError("socket write failed")
    podcast.mpv.loadfile = broken_load

    result = await podcast.play(EPISODE_A)

    assert result["success"] is False
    assert not podcast.active()
    assert podcast.errors() == ["stream_load_failed"]


@pytest.mark.parametrize("outage", ["feed_503", "timeout"])
async def test_podcast_play_during_a_feed_outage_reports_the_catalog(podcast, outage, caplog):
    """The catalog's outage sentinel is a non-empty dict, so it passed the
    "not found" check and answered "No audio URL": no banner, and a timeout
    left only an INFO line. The play path reads it as the outage it is: one
    service_unreachable, nothing loaded."""
    catalog = PodcastCatalog()
    if outage == "feed_503":
        _answers_with(catalog, _lookup(), _FakeResponse(503, body=b""))
    else:
        _raises(catalog, asyncio.TimeoutError())
    podcast.source._podcast_api = catalog
    await podcast.select()

    result = await podcast.command(
        "play_episode", {"episode_uuid": make_episode_id("152249110", "a")}
    )

    assert result["success"] is False
    assert podcast.loads() == []
    assert podcast.errors() == ["service_unreachable"]
    assert any(r.name == "source.podcast" and r.levelname == "ERROR" for r in caplog.records)


async def test_podcast_play_starts_at_the_position_it_carries(podcast, monkeypatch):
    """The resume seek went out before mpv had opened the file, was
    refused, and the request answered 400 over an episode playing from 0:00.
    The load carries the position instead: one command, no seek."""
    monkeypatch.setattr(MpvAudioSource, "STALL_TIMEOUT_S", 60.0, raising=False)
    podcast.mpv.auto_open = False
    await podcast.select()

    answer = await podcast.command(
        "play_episode", {"episode_uuid": EPISODE_A["uuid"], "position": 120}
    )
    await podcast.mpv.opens()
    await settle()

    assert answer["success"] is True
    assert podcast.loads()[-1][3] == 120
    assert not [c for c in podcast.mpv.sent if c[0] == "seek"]
    assert podcast.playing()


async def test_podcast_play_from_zero_is_not_a_resume(podcast):
    """A position of 0 read as "no position", so asking for the start of
    an episode listened to up to 5:00 played it from 5:00."""
    podcast.data.progress[EPISODE_A["uuid"]] = {"position": 300, "duration": 3600}
    await podcast.select()

    await podcast.command("play_episode", {"episode_uuid": EPISODE_A["uuid"], "position": 0})

    assert not podcast.loads()[-1][3]
    assert podcast.state()["session"]["position"]["ms"] == 0


async def test_podcast_play_without_a_position_resumes_where_it_was(podcast):
    """The other half of a position of 0: no position is the resume, from the progress file."""
    podcast.data.progress[EPISODE_A["uuid"]] = {"position": 300, "duration": 3600}
    await podcast.select()

    await podcast.command("play_episode", {"episode_uuid": EPISODE_A["uuid"]})

    assert podcast.loads()[-1][3] == 300


async def test_podcast_play_of_a_listened_episode_starts_from_the_beginning(podcast):
    """An episode played to its end keeps its last second in the progress file;
    Play on its "already listened" card loaded it there, so it ended at once."""
    podcast.data.progress[EPISODE_A["uuid"]] = {"position": 1797, "duration": 1800, "completed": True}
    await podcast.select()

    await podcast.command("play_episode", {"episode_uuid": EPISODE_A["uuid"]})

    assert not podcast.loads()[-1][3]
    assert podcast.state()["session"]["position"]["ms"] == 0
    await podcast.tick()
    assert podcast.data.progress[EPISODE_A["uuid"]]["completed"] is False


async def test_podcast_a_replay_rerouted_before_its_first_second_is_still_reopened(podcast):
    """A multiroom toggle replays the episode from its resume point: a reopen
    still pending then was dropped, and the whole replay stayed "listened"."""
    podcast.data.progress[EPISODE_A["uuid"]] = {"position": 1797, "duration": 1800, "completed": True}
    await podcast.select()
    await podcast.command("play_episode", {"episode_uuid": EPISODE_A["uuid"]})

    await podcast.reroute()
    await podcast.tick()

    assert podcast.data.progress[EPISODE_A["uuid"]]["completed"] is False


async def test_podcast_a_refused_replay_keeps_the_episode_listened(podcast):
    """The replay reopens the episode only once mpv took the file: a URL that
    does not open must not strip its "already listened" badge."""
    podcast.data.progress[EPISODE_A["uuid"]] = {"position": 1797, "duration": 1800, "completed": True}
    podcast.mpv.broken["daily-0921"] = "loading failed"
    await podcast.select()

    await podcast.command("play_episode", {"episode_uuid": EPISODE_A["uuid"]})
    await podcast.tick(2)

    assert podcast.errors() == ["stream_load_failed"]
    assert podcast.data.progress[EPISODE_A["uuid"]]["completed"] is True


async def test_podcast_reroute_mid_play_resumes_at_the_same_second(podcast):
    """Decision 2026-09-23: a multiroom toggle mid-play comes back playing, on
    the same episode, at the same second."""
    await podcast.select()
    await podcast.play(EPISODE_A)
    podcast.mpv.playhead(640)
    await podcast.tick()

    await podcast.reroute()

    last = podcast.loads()[-1]
    assert last[1] == EPISODE_A["audio_url"] and last[3] == 640
    state = podcast.state()
    assert state["session"] is not None
    assert state["session"]["phase"] == "playing"


async def test_podcast_stalled_stream_ends_and_keeps_the_episode(podcast):
    """A stream that stops mid-episode ends as a lost stream past the loading
    watchdog: a banner, the episode kept at its second, and not "listened"."""
    await podcast.select()
    await podcast.play(EPISODE_A)
    podcast.mpv.playhead(900)
    await podcast.tick()

    await podcast.mpv.stalls()
    await podcast.tick()
    await settle()

    state = podcast.state()
    assert state["session"] is None
    assert podcast.episode() == EPISODE_A["uuid"]
    assert state["resume"]["position_ms"] == 900_000
    assert "stream_disconnected" in podcast.errors()
    assert podcast.data.completed == []


# === Music Library ===

class LibraryRig(Rig):
    source_enum = AudioSource.MUSIC_LIBRARY

    def __init__(self, monkeypatch, settings=None):
        super().__init__(monkeypatch, settings)
        monkeypatch.setattr(library_module, "asyncio", AsyncioProxy(instant_short_sleep))
        monkeypatch.setattr(library_module, "NavidromeClient", FakeNavidrome)
        monkeypatch.setattr(library_module, "NetworkShareService", FakeShares)
        source = MusicLibrarySource(
            {"mpv_socket": "/nonexistent/music_library.sock"}, state_machine=self.machine,
            settings_service=self.settings, systemd_manager=self.systemd,
        )
        self.shares = source.shares
        self.register(source)

    async def play_album(self, start_index=0, library_id=None) -> dict:
        data = {"tracks": ALBUM, "start_index": start_index}
        if library_id is not None:
            data["library_id"] = library_id
        return await self.command("play_context", data)

    async def key_pulled(self) -> None:
        for entry in self.shares.entries:
            entry["mounted"] = False
        await self.shares.on_storages_changed()
        await settle()

    def track(self) -> Optional[str]:
        """The track on screen: the live queue's, or the resume view's."""
        return self.details().get("track_id")


@pytest.fixture
def library(monkeypatch):
    return LibraryRig(monkeypatch)


async def test_library_storage_gone_ends_the_session_not_the_source(library):
    """A storage space leaving mid-play stopped the whole source, which
    stayed selected and dead: nothing played again, from any storage, until
    it was re-selected. Only the session ends; the library plays on."""
    await library.select()
    await library.play_album(library_id=3)
    await library.tick()

    await library.key_pulled()
    assert not library.active()

    result = await library.play_album()      # another storage, unscoped
    assert result["success"] is True
    assert library.active()


async def test_library_resume_from_a_storage_gone_since_is_forgotten(library):
    """A queue snapshotted before its storage left was restored on the
    next open, onto tracks that no longer exist."""
    await library.select()
    await library.play_album(library_id=3)
    library.mpv.playhead(42)
    await library.tick()
    await library.leave()

    await library.key_pulled()
    await library.select()

    state = library.state()
    assert state["session"] is None
    assert library.track() is None


async def test_library_storage_gone_during_a_source_switch_is_not_missed(library):
    """The key is pulled while a command holds the source, then the source is
    switched: the stop threw the news away with the session's mail. The queue
    of the missing key came back on return, and nothing said it was gone."""
    await library.select()
    await library.play_album(library_id=3)
    await library.tick()
    answered = asyncio.Event()

    async def slow_pause():
        await answered.wait()
        return True

    library.mpv.pause = slow_pause
    pausing = asyncio.ensure_future(library.source.command("pause", None))
    await settle()
    for entry in library.shares.entries:
        entry["mounted"] = False
    pulling = asyncio.ensure_future(library.shares.on_storages_changed())
    await settle()
    assert not pausing.done(), "the news must be waiting behind the command"
    await library.leave()
    answered.set()
    await asyncio.gather(pausing, pulling, return_exceptions=True)

    await library.select()

    assert library.track() is None
    assert library.state()["availability"]["music_library"] == "no_storage"


async def test_library_queue_that_cannot_load_is_reported(library):
    """With Navidrome down every track fails to open, mpv skips them all,
    and the library announced a finished queue with no message."""
    library.mpv.broken["rest/stream"] = "loading failed"
    await library.select()
    await library.play_album()
    await library.tick()

    assert not library.active()
    assert "eof" not in library.session_ends()
    assert library.errors() == ["playback_failed"]


async def test_library_queue_that_cannot_load_resumes_the_track_chosen(library):
    """mpv skips a track it cannot open, and the queue followed it, so
    the resume point offered after the failure named the last track mpv
    tried (tr-3), never heard, instead of the one the listener chose."""
    library.mpv.broken["rest/stream"] = "loading failed"
    await library.select()
    await library.play_album(start_index=1)
    await library.tick()

    assert not library.active()
    assert library.track() == "tr-2"


async def test_library_resume_after_failures_is_the_first_track_not_heard(library):
    """Failed tracks mid-queue: tr-1 played out, then Navidrome went away and tr-2 and
    tr-3 failed. What was listened to ends at tr-1; the point to come back to
    is tr-2, the first track the listener never heard."""
    library.mpv.broken["tr-2"] = "loading failed"
    library.mpv.broken["tr-3"] = "loading failed"
    await library.select()
    await library.play_album()
    await library.tick()
    assert library.track() == "tr-1"

    await library.mpv.ends("eof")
    await settle()

    assert not library.active()
    assert library.track() == "tr-2"


async def test_library_failed_track_then_one_heard_resumes_the_one_heard(library):
    """The failures are forgotten once a later track is heard: tr-1 failed,
    tr-2 plays, the listener leaves — tr-2 is what comes back."""
    library.mpv.broken["tr-1"] = "loading failed"
    await library.select()
    await library.play_album()
    await library.tick()
    assert library.track() == "tr-2"

    await library.leave()
    await library.select()

    assert library.track() == "tr-2"


async def test_library_queue_reopened_after_leaving_is_refused_not_failed(library):
    """`play_index` and `resume` reopen the queue left behind — loads
    reached by RESUME commands — and are refused like a play while the
    library is not started."""
    await library.select()
    await library.play_album()
    await library.tick()
    await library.leave()
    loads = len(library.loads())

    assert (await library.command("play_index", {"index": 2}))["success"] is False
    assert (await library.command("resume"))["success"] is False
    assert (await library.play_album())["success"] is False
    assert len(library.loads()) == loads
    assert library.errors() == []


async def test_library_play_index_from_the_resume_view_plays(monkeypatch):
    """The resume view is drawn like a paused queue, but tapping one of
    its tracks answered "No active queue". A resume-scope command restores
    the queue, then acts."""
    library = LibraryRig(monkeypatch, settings={"audio.auto_stop_delay": 1})
    await library.select()
    await library.play_album()
    library.mpv.playhead(30)
    await library.tick()
    await library.command("pause")            # the idle timeout ends the session
    await settle()
    assert not library.active()
    assert library.track() == "tr-1"          # the resume view

    result = await library.command("play_index", {"index": 2})

    assert result["success"] is True
    assert library.track() == "tr-3"
    state = library.state()
    assert state["session"] is not None
    assert state["session"]["phase"] == "playing"


async def test_library_reroute_mid_play_resumes_playing_the_same_track(library):
    """Decision 2026-09-23: a multiroom toggle mid-play comes back playing, at
    the same track and second — it used to come back paused."""
    await library.select()
    await library.play_album(start_index=1)
    library.mpv.playhead(75)
    await library.tick()

    await library.reroute()

    state = library.state()
    assert state["session"] is not None
    assert library.track() == "tr-2"
    assert state["session"]["phase"] == "playing"
    started = [c for c in library.mpv.sent if c[0] == "loadfile" and c[3]]
    assert started and started[-1][3] == 75


# === What mpv last announced is not what it is doing now ===

async def test_library_paused_queue_stays_paused_across_a_reroute(library):
    """A multiroom toggle restarts mpv behind a held mailbox: the new mpv
    starts unpaused while the last announced pause still says paused. Trusting
    it, the restore skipped the pause and the queue the user had paused played
    out loud in every room."""
    await library.select()
    await library.play_album()
    library.mpv.playhead(20)
    await library.tick()
    await library.command("pause")

    async def unit_restarts(name):
        # systemd stops the unit: the mpv that comes back starts unpaused, and
        # has announced nothing yet.
        library.mpv.paused = False
        return True
    library.systemd.stop.side_effect = unit_restarts

    await library.reroute()

    assert library.mpv.paused is True
    state = library.state()
    assert state["session"] is not None
    assert state["session"]["phase"] == "paused"


async def test_podcast_pause_then_play_another_episode_plays(podcast):
    """A pause whose event is still in the mailbox when the next episode's
    play runs: the play trusted the stale "not paused" and loaded the new
    episode into a paused mpv — silent, while the user had pressed play."""
    await podcast.select()
    await podcast.play(EPISODE_A)
    await podcast.tick()

    await asyncio.gather(
        podcast.source.command("pause", None),
        podcast.source.command("play_episode", {"episode_uuid": EPISODE_B["uuid"]}),
    )
    await settle()

    assert podcast.mpv.paused is False
    assert podcast.episode() == EPISODE_B["uuid"]
    assert podcast.playing()


async def test_podcast_resumed_after_idle_end_that_fails_is_a_failed_load(monkeypatch):
    """After an idle end mpv stays paused. A resume opened its session from
    that stale pause (PAUSED, idle timer armed), then went PAUSED → PLAYING →
    LOADING on paper, which counts as heard: a load that then failed was
    reported as a lost stream instead of a stream that would not open."""
    podcast = PodcastRig(monkeypatch, settings={"audio.auto_stop_delay": 1})
    monkeypatch.setattr(MpvAudioSource, "STALL_TIMEOUT_S", 60.0)
    await podcast.select()
    await podcast.play(EPISODE_A)
    podcast.mpv.playhead(300)
    await podcast.tick()
    await podcast.command("pause")
    await settle()
    assert not podcast.active()

    podcast.mpv.auto_open = False
    await podcast.command("resume")
    assert podcast.buffering()
    await podcast.mpv.fails()
    await settle()

    assert podcast.errors()[-1] == "stream_load_failed"


async def test_radio_restart_left_by_the_previous_station_is_not_the_new_ones_sound(radio, monkeypatch):
    """playback-restart names no entry. One left over from the previous
    station, handled after the new session opened, marked the new station as
    heard: its load failing was then reported as a lost stream."""
    monkeypatch.setattr(MpvAudioSource, "STALL_TIMEOUT_S", 60.0)
    radio.mpv.auto_open = False
    await radio.select()
    await radio.tune(NOVA)
    await radio.mpv.opens()
    real_loadfile = radio.mpv.loadfile

    async def loadfile_after_a_stray_restart(url, **kwargs):
        radio.mpv._emit({"event": "playback-restart"})      # the old entry's
        return await real_loadfile(url, **kwargs)
    radio.mpv.loadfile = loadfile_after_a_stray_restart

    await radio.tune(FIP)
    await settle()
    assert radio.buffering()
    await radio.mpv.fails()
    await settle()

    assert radio.errors()[-1] == "stream_load_failed"


async def test_library_new_queue_mpv_refuses_leaves_nothing_playing(library):
    """The new queue's load refused before it reached mpv's playlist: the old
    session was already ended, so the old queue played on in mpv with no
    session to pause, next or stop it."""
    await library.select()
    await library.play_album()
    await library.tick()
    real_set = library.mpv.set_property

    async def refuse_pause(name, value):
        if name == "pause":
            return False
        return await real_set(name, value)
    library.mpv.set_property = refuse_pause

    result = await library.play_album(start_index=1)

    assert result["success"] is False
    assert library.mpv.current is None
    assert not library.active()


async def test_library_track_heard_then_cut_is_the_point_to_come_back_to(library):
    """Review of the resume after failed tracks: tr-1 failed, tr-2 played three minutes and then its
    stream broke, tr-3 failed. The run of failures began again at tr-2 — the
    point to come back to is tr-2 where it broke, not tr-1 from the start."""
    library.mpv.broken["tr-1"] = "loading failed"
    library.mpv.broken["tr-3"] = "loading failed"
    await library.select()
    await library.play_album()
    await library.tick()
    assert library.track() == "tr-2"
    library.mpv.playhead(180.0)
    await library.tick()

    await library.mpv.fails()
    await settle()

    assert not library.active()
    assert library.track() == "tr-2"
    assert library.state()["resume"]["position_ms"] == 180000


# === No command to an unstarted source fails as a stream ===

# One valid set of params per command of each mpv source. The table must name
# every command a source declares (asserted below), so a new command is driven
# here before it can ship.
UNSTARTED_COMMANDS = {
    "radio": {
        "play_station": {"station_id": "nova"}, "stop": None,
        "resume_playback": None, "prev": None, "next": None,
    },
    "podcast": {
        "play_episode": {"episode_uuid": EPISODE_B["uuid"]}, "pause": None, "resume": None,
        "seek": {"position_ms": 1000}, "skip": {"seconds": 30},
    },
    "music_library": {
        "play_context": {"tracks": ALBUM}, "play_index": {"index": 1}, "pause": None,
        "resume": None, "next": None, "prev": None, "seek": {"position_ms": 1000},
        "skip": {"seconds": 30}, "set_shuffle": {"shuffle": True},
        "set_repeat": {"mode": "context"}, "stop": None,
        "add_to_queue": {"tracks": ALBUM, "position": "next"},
        "remove_from_queue": {"index": 1, "track_id": ALBUM[1]["id"]},
        "move_in_queue": {"from_index": 1, "to_index": 2, "track_id": ALBUM[1]["id"]},
    },
    "cd": {
        "play_track": {"track_number": 2}, "pause": None, "resume": None, "next": None,
        "prev": None, "seek": {"position_ms": 1000}, "skip": {"seconds": 30},
        "set_shuffle": {"shuffle": True}, "set_repeat": {"mode": "context"},
        "eject": None,
    },
}


async def _left_with_something_to_resume(source_id: str, monkeypatch):
    """A source that played, then was left: not started, with a resume point —
    the state every reopening command (CONTENT or RESUME) reaches."""
    if source_id == "cd":
        from backend.tests.cd_world import CdWorld
        rig = CdWorld(monkeypatch)
        rig.drive, rig.media = True, "audio"
        await rig.boot()
        await rig.select()
        await rig.command("play_track", {"track_number": 1})
        await rig.advance(1.1)
        await rig.leave()
        return rig
    rig = {"radio": RadioRig, "podcast": PodcastRig, "music_library": LibraryRig}[source_id](monkeypatch)
    await rig.select()
    if source_id == "radio":
        await rig.tune(FIP)
    elif source_id == "podcast":
        await rig.play(EPISODE_A)
    else:
        await rig.play_album()
    await rig.tick()
    await rig.leave()
    return rig


@pytest.mark.parametrize("source_id", UNSTARTED_COMMANDS)
async def test_no_command_to_an_unstarted_source_fails_as_a_stream(source_id, monkeypatch, caplog):
    """A command a source cannot serve while it is not started is refused or a
    no-op — never a failed stream, whose ERROR and "stream did not load"
    banner reach every screen. The refusal travels as an exception from the
    opener, so a handler's broad `except Exception` that does not let it
    through turns it back into that banner: driving every command here is what
    catches one."""
    rig = await _left_with_something_to_resume(source_id, monkeypatch)
    try:
        assert set(UNSTARTED_COMMANDS[source_id]) == set(rig.source.COMMANDS), (
            f"{source_id}: UNSTARTED_COMMANDS must drive every declared command"
        )
        errors_before = list(rig.errors())
        caplog.clear()
        for cmd, params in UNSTARTED_COMMANDS[source_id].items():
            await rig.command(cmd, params)

        assert rig.errors() == errors_before
        logged = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert not logged, f"{source_id}: {logged}"
    finally:
        await rig.source.shutdown()
