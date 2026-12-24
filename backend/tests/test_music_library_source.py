# backend/tests/test_music_library_source.py
"""MusicLibrarySource playback + queue, driven through the outside world.

Covers the play_context → gapless mpv queue path, transport commands
(pause/resume/next/prev/seek/play_index/set_shuffle/stop), the now-playing on
the wire (the session's title/artist/album/artwork, the details' queue/index/
shuffle, the resume point), the live
shuffle toggle, resume-on-return, the gapless advance and end of queue as mpv
announces them, the scrobble accounting Navidrome's play history is built from,
and the whole-catalog album walk the alphabetical grid is paged from.

Playback runs on `LibraryRig` (tests/test_mpv_sessions.py): a real
AudioStateMachine, mpv simulated as measured (tests/mpv_sim.py), a fake
Navidrome that records scrobbles, a fake storage layer. Assertions read what
reaches the outside: the published state, the error banners, what mpv was
sent, what Navidrome was told, and the command's answer.
"""
import asyncio
import contextlib
import sys
from unittest.mock import AsyncMock, Mock, patch

import pytest

from backend.core import audio_source
from backend.core.models.audio_state import AudioSource
from backend.shared.mpv_audio_source import MpvAudioSource
from backend.shared.persistence import save_versioned_json
from backend.sources.music_library import data as data_module
from backend.sources.music_library import libraries as libraries_module
from backend.sources.music_library import source as library_module
from backend.sources.music_library import storage as storage_module
from backend.sources.music_library.navidrome_client import NavidromeUnreachable
from backend.sources.music_library.source import MusicLibrarySource
from backend.tests.golden.harness import AsyncioProxy, settle
from backend.tests.golden.test_wire_music_library import FakeNavidrome
from backend.tests.test_mpv_sessions import LibraryRig
from backend.tests.test_music_library_hotplug import _Observer, _Pyudev

_real_sleep = asyncio.sleep


@pytest.fixture
def config():
    return {"mpv_socket": "/tmp/test-music-library-ipc.sock"}


@pytest.fixture
def source(config):
    """MusicLibrarySource with a mocked service manager and Navidrome client,
    for the catalog half, which never touches mpv.

    The StorageManager is constructed (cheap, fail-open — no udev touched) but
    never initialized, so no monitor thread starts.
    """
    src = MusicLibrarySource(config)

    src._service_manager = Mock()
    src._service_manager.start = AsyncMock(return_value=True)
    src._service_manager.stop = AsyncMock(return_value=True)
    src._service_manager.is_active = AsyncMock(return_value=True)

    src.get_navidrome_client = AsyncMock(
        return_value=Mock(
            stream_url=lambda song_id: f"http://nav/stream/{song_id}",
            scrobble=AsyncMock(return_value=True),
        )
    )
    return src


TRACKS = [
    {"id": "s1", "title": "One", "artist": "DP", "album": "Disc", "coverArt": "al1", "duration": 100},
    {"id": "s2", "title": "Two", "artist": "DP", "album": "Disc", "coverArt": "al1", "duration": 200},
    {"id": "s3", "title": "Three", "artist": "DP", "album": "Disc", "coverArt": "al1", "duration": 300},
]


def url(song_id):
    """The stream URL the (fake) Navidrome client hands mpv for a song."""
    return FakeNavidrome().stream_url(song_id)


def lengths(rig, tracks):
    """mpv reports each file's length once open — the same as its tags here."""
    for track in tracks:
        rig.mpv.durations[f"id={track['id']}&"] = float(track["duration"])


@pytest.fixture
def rig(monkeypatch):
    """The library on a real state machine, pause timeout at 120 s (never
    fires unless a test asks)."""
    rig = LibraryRig(monkeypatch)
    lengths(rig, TRACKS)
    return rig


@pytest.fixture
def idle_rig(monkeypatch):
    """The same, with a pause timeout short enough to end a paused session
    inside the step that paused it."""
    rig = LibraryRig(monkeypatch, settings={"audio.auto_stop_delay": 1})
    lengths(rig, TRACKS)
    return rig


async def play(rig, tracks=TRACKS, start_index=0, **extra):
    return await rig.command(
        "play_context", {"tracks": tracks, "start_index": start_index, **extra}
    )


def session(rig):
    """The live session on the wire, or None."""
    return rig.state()["session"]


def phase(rig):
    live = session(rig)
    return live["phase"] if live else None


def details(rig):
    """The library's own content on the wire: the queue, its index, shuffle
    and the current track's ids — the live queue, or the one a play press
    would reopen. None when there is neither."""
    return rig.state()["details"]


def anchor_ms(rig):
    """Where the last discontinuity put the playhead (the anchor's `ms`):
    exact, unlike the anchor aged on the wall clock."""
    return session(rig)["position"]["ms"]


def session_ends(rig):
    return [
        e["data"]["reason"] for e in rig.recorder.envelopes
        if e["category"] == "source" and e["type"] == "session_ended"
    ]


def sent_since(rig, mark):
    return rig.mpv.sent[mark:]


def loads_since(rig, mark):
    return [c for c in sent_since(rig, mark) if c[0] == "loadfile"]


class NoCredFile:
    """Navidrome's cred file is not there (provisioning not done, or rotated
    away): no client can be built."""

    @classmethod
    def from_cred_file(cls, *a, **k):
        return None


class TestCompliance:
    def test_default_socket(self):
        assert MusicLibrarySource()._mpv_socket == "/run/milo/music_library-ipc.sock"

    def test_commands_registered(self, source):
        for cmd in ("play_context", "play_index", "pause", "resume", "next", "prev", "seek", "stop"):
            assert cmd in source.COMMANDS


class TestPlayContext:

    async def test_builds_gapless_queue(self, rig):
        """One mpv playlist of per-id stream URLs, started at the picked entry.
        Breaks: the player (frontend, Milo-Mac) shows a queue mpv is not
        playing, or the gapless advance has no next entry to step to."""
        await rig.select()
        mark = len(rig.mpv.sent)

        result = await play(rig)

        assert result["success"] is True
        assert phase(rig) == "playing"
        assert details(rig)["queue"] == TRACKS
        assert details(rig)["queue_index"] == 0
        sent = sent_since(rig, mark)
        assert [c[1] for c in sent if c[0] == "loadfile"] == [url(t["id"]) for t in TRACKS]
        assert all(c[2] == "append" for c in sent if c[0] == "loadfile")
        assert sent[-1] == ("play_index", 0)

    async def test_start_index_respected(self, rig):
        """Tapping the third row of an album plays the third track. Breaks:
        the album always starts from its first track."""
        await rig.select()

        await play(rig, start_index=2)

        assert ("play_index", 2) in rig.mpv.sent[-2:]
        assert details(rig)["queue_index"] == 2
        assert details(rig)["track_id"] == "s3"
        assert session(rig)["duration_ms"] == 300_000

    async def test_shuffle_keeps_picked_track_first(self, rig):
        """Shuffle play from a row keeps that row's track first and shuffles the
        rest behind it. Breaks: the track the user tapped is not what plays."""
        await rig.select()

        # Deterministic shuffle: only the pick-to-front move shows.
        with patch("backend.sources.music_library.source.random.shuffle", lambda seq: None):
            await play(rig, start_index=1, shuffle=True)

        assert details(rig)["shuffle"] is True
        assert details(rig)["queue"][0] == TRACKS[1]
        assert details(rig)["queue_index"] == 0
        assert ("play_index", 0) in rig.mpv.sent[-2:]

    async def test_missing_id_rejected(self, rig):
        """A track with no id has no stream URL. Breaks: mpv is handed a queue
        with a hole in it (the frontend's play button then answers 200)."""
        await rig.select()
        mark = len(rig.mpv.sent)

        result = await rig.command("play_context", {"tracks": [{"title": "x"}]})

        assert result["success"] is False
        assert loads_since(rig, mark) == []

    async def test_requires_active_mpv(self, rig):
        """A play with the source not started answers a failure. Breaks: the
        route reports success over a library that plays nothing."""
        result = await play(rig)

        assert result["success"] is False
        assert rig.mpv.sent == []

    async def test_requires_catalog(self, rig, monkeypatch):
        """No Navidrome client (cred file missing) means no stream URL for any
        track. Breaks: a queue of dead URLs loaded, and a play answered OK."""
        monkeypatch.setattr(library_module, "NavidromeClient", NoCredFile)
        await rig.select()
        mark = len(rig.mpv.sent)

        result = await play(rig)

        assert result["success"] is False
        assert loads_since(rig, mark) == []

    async def test_load_failure_resets_to_ready(self, rig):
        """mpv refusing the queue ends the session it opened, with a banner.
        Breaks: the screen (and the lock screen via Milo-iOS) keeps an ACTIVE
        track with nothing loaded behind it."""
        await rig.select()
        rig.mpv.accept = False

        result = await play(rig)

        assert result["success"] is False
        assert session(rig) is None
        assert session_ends(rig) == ["load_failed"]
        assert rig.errors() == ["playback_failed"]


WINDOW = library_module.QUEUE_WINDOW
# A queue three windows long: the window around a middle track touches neither end.
LONG = [
    {"id": f"t{n}", "title": f"Track {n}", "artist": "DP", "album": "Long", "coverArt": "al2", "duration": 100}
    for n in range(3 * WINDOW)
]


def window_of_mpv(rig):
    """The stretch of mpv's playlist the published window says it shows."""
    data = details(rig)
    start = data["queue_offset"]
    return [e.url for e in rig.mpv.playlist][start:start + len(data["queue"])]


class TestQueueWindow:
    """The state carries the queue around the track playing, never the whole
    of it: the queue has no ceiling, and the view is rebuilt, validated and
    compared on every playhead tick and sent to every screen on every state."""

    @pytest.fixture
    def long_rig(self, rig):
        lengths(rig, LONG)
        return rig

    async def test_a_long_queue_is_published_as_the_window_around_the_track(self, long_rig):
        """Breaks: every second of playback validates the whole queue again (8 ms
        a tick for 2,000 liked songs, measured on a Pi) and every state sends
        it whole to every screen."""
        await long_rig.select()

        await play(long_rig, LONG, start_index=len(LONG) // 2)

        data = details(long_rig)
        assert len(data["queue"]) == 2 * WINDOW + 1
        assert data["queue_index"] == WINDOW
        assert data["queue_length"] == len(long_rig.mpv.playlist)
        assert [url(t["id"]) for t in data["queue"]] == window_of_mpv(long_rig)
        assert long_rig.mpv.playlist[data["queue_offset"] + data["queue_index"]] is long_rig.mpv.current
        assert data["queue"][data["queue_index"]]["id"] == data["track_id"]

    @pytest.mark.parametrize("start", [0, 3 * WINDOW - 1])
    async def test_the_window_stops_at_either_end_of_the_queue(self, long_rig, start):
        """Breaks: the first or the last track of a long queue is cut from the
        window, or the window runs past the queue into nothing."""
        await long_rig.select()

        await play(long_rig, LONG, start_index=start)

        data = details(long_rig)
        assert len(data["queue"]) == WINDOW + 1
        assert [url(t["id"]) for t in data["queue"]] == window_of_mpv(long_rig)
        assert long_rig.mpv.playlist[data["queue_offset"] + data["queue_index"]] is long_rig.mpv.current

    async def test_a_window_entry_is_played_by_its_index_in_the_whole_queue(self, long_rig):
        """`play_index` takes the whole queue's index, `queue_offset` + the
        entry's place in the window, and the window then moves with the track.
        Breaks: a row of the queue view, or a swipe back, plays the track 32
        places away from the one tapped."""
        await long_rig.select()
        await play(long_rig, LONG, start_index=len(LONG) // 2)
        before = details(long_rig)
        picked = before["queue"][before["queue_index"] + 5]

        await long_rig.command("play_index", {"index": before["queue_offset"] + before["queue_index"] + 5})

        after = details(long_rig)
        assert after["track_id"] == picked["id"]
        assert f"id={picked['id']}&" in long_rig.mpv.current.url
        assert after["queue_offset"] == before["queue_offset"] + 5
        assert after["queue"][after["queue_index"]] == picked

    async def test_the_saved_queue_is_published_as_a_window_too(self, idle_rig):
        """What a play press would reopen reads like the live queue. Breaks:
        the idle timeout sends the whole queue back to every screen."""
        lengths(idle_rig, LONG)
        await idle_rig.select()
        await play(idle_rig, LONG, start_index=len(LONG) // 2)
        await idle_rig.tick()
        live = details(idle_rig)

        await idle_rig.command("pause")          # the idle timeout ends the session

        assert session(idle_rig) is None
        assert len(details(idle_rig)["queue"]) == 2 * WINDOW + 1
        assert details(idle_rig) == live


# Past the window on either side of the first track: a queue of a hundred,
# played from the start, publishes its first WINDOW + 1 tracks only.
HUNDRED = [
    {"id": f"h{n}", "title": f"Track {n}", "artist": "DP", "album": "Hundred", "coverArt": "al3", "duration": 100}
    for n in range(100)
]


class TestWholeQueueRoute:
    """``GET /api/music-library/queue`` — the whole queue, under the window the
    state carries, in the indices the queue edits take. What breaks: the
    queue view lists 32 tracks on either side of the one playing and nothing
    past them, so a track beyond can be neither seen, played, removed nor
    moved — with nothing on screen saying the list stops there."""

    @staticmethod
    @contextlib.asynccontextmanager
    async def serve(rig):
        """The library's routes over the rig's source, in the test's loop."""
        import httpx
        from fastapi import FastAPI

        from backend.sources.music_library.routes import router, setup_music_library_routes

        lengths(rig, HUNDRED)
        app = FastAPI()
        setup_music_library_routes(lambda: rig.source)
        app.include_router(router, prefix="/api")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://milo") as client:
            yield client

    @pytest.fixture
    async def http(self, rig):
        async with self.serve(rig) as client:
            yield client

    @staticmethod
    async def read(http):
        response = await http.get("/api/music-library/queue")
        assert response.status_code == 200
        return response.json()

    @staticmethod
    def playing_index(rig):
        return next(i for i, e in enumerate(rig.mpv.playlist) if e is rig.mpv.current)

    async def test_the_whole_queue_is_read_past_the_window(self, rig, http):
        await rig.select()
        await play(rig, HUNDRED)

        whole = await self.read(http)

        assert len(details(rig)["queue"]) == WINDOW + 1 < len(HUNDRED)
        assert [t["id"] for t in whole["queue"]] == mpv_ids(rig) == [t["id"] for t in HUNDRED]
        assert whole["queue_index"] == 0
        assert whole["queue"][whole["queue_index"]]["id"] == details(rig)["track_id"]

    async def test_its_indices_are_the_ones_the_queue_edits_take(self, rig, http):
        """A track past the window is removed, moved and played by the index
        the route gave it, and each answer after the edit is mpv's queue.
        Breaks: a row past the 33rd edits another track than the one picked,
        or is refused because its id is not at that index."""
        await rig.select()
        await play(rig, HUNDRED)

        whole = await self.read(http)
        gone = whole["queue"][80]["id"]
        removed = await rig.command("remove_from_queue", {"index": 80, "track_id": gone})
        assert removed["success"] is True
        assert gone not in mpv_ids(rig)

        whole = await self.read(http)
        assert [t["id"] for t in whole["queue"]] == mpv_ids(rig)
        lifted = whole["queue"][90]["id"]
        moved = await rig.command("move_in_queue", {"from_index": 90, "to_index": 50, "track_id": lifted})
        assert moved["success"] is True
        assert mpv_ids(rig)[50] == lifted

        whole = await self.read(http)
        assert [t["id"] for t in whole["queue"]] == mpv_ids(rig)
        picked = whole["queue"][70]["id"]
        played = await rig.command("play_index", {"index": 70})
        assert played["success"] is True
        assert details(rig)["track_id"] == picked

        whole = await self.read(http)
        assert [t["id"] for t in whole["queue"]] == mpv_ids(rig)
        assert whole["queue_index"] == self.playing_index(rig) == 70
        assert whole["queue_index"] == details(rig)["queue_offset"] + details(rig)["queue_index"]

    async def test_the_saved_queue_is_read_whole_too(self, monkeypatch):
        """What a play press would reopen reads like the live queue. Breaks:
        the queue view of a stopped queue lists the window alone."""
        rig = LibraryRig(monkeypatch, settings={"audio.auto_stop_delay": 1})
        async with self.serve(rig) as http:
            await rig.select()
            await play(rig, HUNDRED, start_index=60)
            await rig.tick()
            await rig.command("pause")          # the idle timeout ends the session
            assert session(rig) is None

            whole = await self.read(http)

            assert [t["id"] for t in whole["queue"]] == [t["id"] for t in HUNDRED]
            assert whole["queue_index"] == 60

    async def test_no_queue_reads_as_an_empty_one(self, rig, http):
        await rig.select()

        assert await self.read(http) == {"queue": [], "queue_index": None}


class TestAPausedQueueReplacedByAnother:
    """Pausing arms the auto-stop timer; starting another context must disarm
    it before anything is awaited.

    What breaks when this fails: a timer that expires while the new playlist is
    loading stops mpv under it — the play then reports success and publishes a
    track that is not playing, and the resume point the auto-stop saves is the
    queue that was never heard.
    """

    async def test_the_new_playlist_is_not_stopped_while_it_loads(self, monkeypatch):
        """The pause timer's clock is held until the new playlist is loading,
        then let run out: an expiry landing mid-load is the case."""
        rig = LibraryRig(monkeypatch)            # pause timeout 120 s
        lengths(rig, TRACKS)
        delay_over = asyncio.Event()

        async def pause_timer_clock(delay, *a, **k):
            if delay > 1.0:
                await delay_over.wait()
            else:
                await _real_sleep(0)

        monkeypatch.setattr(audio_source, "asyncio", AsyncioProxy(pause_timer_clock))
        await rig.select()
        await play(rig)
        await rig.command("pause")               # the pause timer is armed
        assert phase(rig) == "paused"

        loading, loaded = asyncio.Event(), asyncio.Event()
        real_loadfile = rig.mpv.loadfile

        async def slow_loadfile(stream, **kwargs):
            if not loading.is_set():
                loading.set()
                await loaded.wait()
            return await real_loadfile(stream, **kwargs)

        rig.mpv.loadfile = slow_loadfile
        second = asyncio.create_task(
            rig.source.command("play_context", {"tracks": TRACKS, "start_index": 2})
        )
        await loading.wait()
        delay_over.set()                         # the pause's delay runs out now
        await settle()
        loaded.set()

        assert (await second)["success"] is True
        await settle()
        last_start = max(i for i, c in enumerate(rig.mpv.sent) if c[0] == "play_index")
        assert ("stop",) not in rig.mpv.sent[last_start:]
        assert details(rig)["track_id"] == "s3"
        assert phase(rig) == "playing"


class TestTransport:

    async def _play(self, rig, start_index=0):
        await rig.select()
        await play(rig, start_index=start_index)
        await rig.tick()

    async def test_pause(self, rig):
        """Breaks: the pause button (UI, rotary, IR) leaves the music running,
        or the player drops to READY instead of showing the paused track."""
        await self._play(rig)

        result = await rig.command("pause")

        assert result["success"] is True
        assert rig.mpv.paused is True
        assert phase(rig) == "paused"
        assert "resume" in rig.state()["controls"]

    async def test_resume(self, rig):
        """Breaks: play after pause stays silent, or the button stays on play."""
        await self._play(rig)
        await rig.command("pause")

        result = await rig.command("resume")

        assert result["success"] is True
        assert rig.mpv.paused is False
        assert phase(rig) == "playing"

    async def test_seek(self, rig):
        """The progress bar's drag, in ms on the wire, seconds to mpv. Breaks:
        a seek lands 1000× off, or the bar snaps back to where it was."""
        await self._play(rig)

        result = await rig.command("seek", {"position_ms": 42000})

        assert result["success"] is True
        assert ("seek", 42) in rig.mpv.sent
        assert anchor_ms(rig) == 42_000

    async def test_next(self, rig):
        """Breaks: the next button leaves the track playing, or the player
        shows the next track over mpv still playing the current one."""
        await self._play(rig)

        result = await rig.command("next")

        assert result["success"] is True
        assert ("play_index", 1) in rig.mpv.sent[-2:]
        assert details(rig)["queue_index"] == 1
        assert details(rig)["track_id"] == "s2"

    async def test_next_at_end_is_noop(self, rig):
        """Breaks: next on the last track errors in the UI, or restarts it."""
        await self._play(rig, start_index=2)
        mark = len(rig.mpv.sent)

        result = await rig.command("next")

        assert result["success"] is True
        assert sent_since(rig, mark) == []
        assert details(rig)["track_id"] == "s3"
        # The last track offers no next: the button is disabled, not a no-op.
        assert "next" not in rig.state()["controls"]

    async def test_prev_restarts_current_when_past_threshold(self, rig):
        """Past 3 s, prev restarts the track (Spotify feel). Breaks: prev
        mid-track jumps back an entire track."""
        await self._play(rig, start_index=1)
        rig.mpv.playhead(5)
        mark = len(rig.mpv.sent)

        result = await rig.command("prev")

        assert result["success"] is True
        assert ("seek", 0) in sent_since(rig, mark)
        assert not [c for c in sent_since(rig, mark) if c[0] == "play_index"]
        assert details(rig)["track_id"] == "s2"
        assert anchor_ms(rig) == 0

    async def test_prev_steps_back_when_early(self, rig):
        """Within 3 s, prev steps to the previous entry. Breaks: a double press
        of prev never reaches the previous track."""
        await self._play(rig, start_index=1)
        rig.mpv.playhead(1)

        result = await rig.command("prev")

        assert result["success"] is True
        assert ("play_index", 0) in rig.mpv.sent[-2:]
        assert details(rig)["track_id"] == "s1"

    async def test_play_index(self, rig):
        """The queue view's row tap. Breaks: tapping a row plays another."""
        await self._play(rig)

        result = await rig.command("play_index", {"index": 2})

        assert result["success"] is True
        assert ("play_index", 2) in rig.mpv.sent[-2:]
        assert details(rig)["track_id"] == "s3"

    async def test_play_index_out_of_range(self, rig):
        """Breaks: a stale queue view's tap reaches mpv with an index it lacks."""
        await self._play(rig)
        mark = len(rig.mpv.sent)

        result = await rig.command("play_index", {"index": 9})

        assert result["success"] is False
        assert sent_since(rig, mark) == []

    async def test_stop_clears_queue(self, rig):
        """Breaks: Stop leaves the player's queue on screen or mpv playing."""
        await self._play(rig)

        result = await rig.command("stop")

        assert result["success"] is True
        assert ("stop",) in rig.mpv.sent
        assert rig.mpv.current is None
        state = rig.state()
        assert state["session"] is None
        assert state["details"] is None
        assert state["resume"] is None


class TestMetadata:

    async def test_nothing_played_publishes_nothing_to_play(self, rig):
        """An opened library with nothing to resume runs with no session, no
        resume point, no queue and no command to offer. Breaks: a stale track
        (or a transport button) on the shared player and on Milo-Mac."""
        await rig.select()

        state = rig.state()
        assert state["service"] == "running"
        assert state["session"] is None
        assert state["resume"] is None
        assert state["details"] is None
        assert state["controls"] == []

    async def test_now_playing_projection(self, rig):
        """The now-playing record the shared AudioPlayer, Milo-Mac and Milo-iOS
        read. Breaks: wrong art/title, a bar in seconds instead of ms, or a
        queue view that does not match what plays."""
        await rig.select()
        with patch("backend.sources.music_library.source.random.shuffle", lambda seq: None):
            await play(rig, start_index=1, shuffle=True)
        await rig.command("seek", {"position_ms": 60_000})

        live, data = session(rig), details(rig)

        assert live["title"] == "Two"
        assert live["artist"] == "DP"
        assert live["album"] == "Disc"
        assert live["artwork"] == "/api/music-library/cover/al1"
        # position/duration in ms (shared wire convention)
        assert anchor_ms(rig) == 60_000
        assert live["duration_ms"] == 200_000
        assert data["queue"] == [TRACKS[1], TRACKS[0], TRACKS[2]]
        assert data["queue_index"] == 0
        assert data["shuffle"] is True
        # A queue played from the browser repeats nothing until asked.
        assert data["repeat"] == "off"
        assert data["track_id"] == "s2"

    async def test_the_artwork_stays_put_while_the_next_cover_is_the_same_picture(self, rig):
        """An iPod album: each track names its own copy of the album's cover
        (mf-<track id>), byte for byte the same. Breaks: the artwork changes
        URL at every "next", and the kiosk, Milo-Mac's Now Playing and the
        iPhone's lock screen reload the same image."""
        tracks = [dict(t, coverArt=f"mf-{t['id']}") for t in TRACKS]
        await rig.select()
        navidrome = await rig.source.get_navidrome_client()
        navidrome.covers.update({"mf-s1": b"album", "mf-s2": b"album", "mf-s3": b"another"})
        await play(rig, tracks=tracks)
        # The current track's cover and its neighbours' are learnt in the
        # background, ahead of the press.
        await settle()
        assert session(rig)["artwork"] == "/api/music-library/cover/mf-s1"

        await rig.command("next")
        assert session(rig)["title"] == "Two"
        assert session(rig)["artwork"] == "/api/music-library/cover/mf-s1"

        await settle()
        await rig.command("next")
        assert session(rig)["title"] == "Three"
        assert session(rig)["artwork"] == "/api/music-library/cover/mf-s3"

    async def test_a_cover_not_learnt_yet_is_published_as_its_own(self, rig):
        """No bytes to compare (a library whose files carry no art, Navidrome
        restarting): each track's own cover id goes out, as before. Breaks: a
        cover held over a track whose picture nothing proved the same."""
        tracks = [dict(t, coverArt=f"mf-{t['id']}") for t in TRACKS]
        await rig.select()
        await play(rig, tracks=tracks)
        await settle()

        await rig.command("next")

        assert session(rig)["artwork"] == "/api/music-library/cover/mf-s2"

    def test_cover_url_falls_back_to_the_album_cover(self, source):
        assert source._cover_url({"albumId": "ab9"}) == "/api/music-library/cover/al-ab9"
        assert source._cover_url({}) is None


class TestMpvMovesTheQueue:
    """What mpv announces — start-file, end-file by entry id — is what moves
    the queue. Nothing polls it."""

    async def test_gapless_auto_advance(self, rig):
        """mpv steps to the next entry by itself. Breaks: the player keeps the
        finished track's title over the next one, for the rest of the queue."""
        await rig.select()
        await play(rig)
        await rig.tick()
        plays = len([c for c in rig.mpv.sent if c[0] == "play_index"])

        await rig.mpv.ends("eof")
        await settle()

        assert details(rig)["track_id"] == "s2"
        assert details(rig)["queue_index"] == 1
        assert session(rig)["duration_ms"] == 200_000
        assert phase(rig) == "playing"
        assert len([c for c in rig.mpv.sent if c[0] == "play_index"]) == plays

    async def test_queue_finished_when_the_last_entry_ends(self, rig):
        """Breaks: a played-out album stays on its last track, or ends with
        an error banner; the `eof` end is what the frontend's queue view reads
        to close."""
        await rig.select()
        await play(rig, start_index=2)
        await rig.tick()

        await rig.mpv.ends("eof")
        await settle()

        assert session(rig) is None
        assert session_ends(rig) == ["eof"]
        assert rig.errors() == []

    async def test_a_track_that_cannot_be_read_is_skipped(self, rig):
        """One unreadable file mid-queue: mpv skips it and the queue plays on.
        Breaks: one bad file ends the album, or the player shows the bad
        track's title over the next one."""
        rig.mpv.broken["id=s2&"] = "loading failed"
        await rig.select()
        await play(rig)
        await rig.tick()

        await rig.mpv.ends("eof")
        await settle()

        assert phase(rig) == "playing"
        assert details(rig)["track_id"] == "s3"
        assert rig.errors() == []

    async def test_buffering_until_mpv_opens_the_file(self, rig, monkeypatch):
        """A track that has not started is buffering, not playing. Breaks: the
        progress bar runs ahead of silence while the NAS spins up."""
        monkeypatch.setattr(MpvAudioSource, "STALL_TIMEOUT_S", 60.0)
        rig.mpv.auto_open = False
        await rig.select()
        await play(rig)
        assert phase(rig) == "loading"

        await rig.mpv.opens()
        await settle()

        assert phase(rig) == "playing"


class TestSetShuffle:
    """Live shuffle toggle: reorders only the upcoming tracks (current keeps
    playing), rebuilding mpv's entries after the current one in place."""

    async def test_toggle_on_rebuilds_tail_keeps_head(self, rig):
        """Breaks: toggling shuffle restarts or cuts the track playing, or the
        queue view disagrees with the order mpv will play."""
        await rig.select()
        await play(rig)
        await rig.tick()
        playing = rig.mpv.current
        mark = len(rig.mpv.sent)

        # No-op shuffle so the mechanics show without randomness.
        with patch("backend.sources.music_library.source.random.shuffle", lambda seq: None):
            result = await rig.command("set_shuffle", {"shuffle": True})

        assert result["success"] is True
        assert details(rig)["shuffle"] is True
        assert [t["id"] for t in details(rig)["queue"]] == ["s1", "s2", "s3"]
        assert rig.mpv.current is playing
        assert not [c for c in sent_since(rig, mark) if c[0] in ("stop", "play_index")]
        assert [e.url for e in rig.mpv.playlist] == [url("s1"), url("s2"), url("s3")]

    async def test_toggle_off_restores_original_order(self, rig):
        """Breaks: shuffle off keeps the shuffled order, and the next track
        mpv plays is not the one the queue view shows next."""
        await rig.select()
        with patch("backend.sources.music_library.source.random.shuffle", lambda seq: seq.reverse()):
            await play(rig, shuffle=True)
        assert [t["id"] for t in details(rig)["queue"]] == ["s1", "s3", "s2"]
        await rig.tick()

        result = await rig.command("set_shuffle", {"shuffle": False})

        assert result["success"] is True
        assert details(rig)["shuffle"] is False
        assert [t["id"] for t in details(rig)["queue"]] == ["s1", "s2", "s3"]
        assert [e.url for e in rig.mpv.playlist] == [url("s1"), url("s2"), url("s3")]

        await rig.mpv.ends("eof")               # the gapless advance after it
        await settle()
        assert details(rig)["track_id"] == "s2"

    async def test_toggle_off_keeps_a_track_the_queue_lists_twice(self, rig):
        """A repeated track id must survive shuffle OFF, minus the played copies.

        The pristine order was consumed by set membership, so a queue holding the
        same id twice — an album with a reprise, a hand-built playlist — lost
        *both* copies as soon as the first had played: the track silently
        disappeared from the rest of the session.
        """
        reprise = dict(TRACKS[0], title="One (reprise)")
        pristine = [TRACKS[0], TRACKS[1], reprise, TRACKS[2]]
        await rig.select()
        # Shuffled: the first copy of s1 plays, everything else is upcoming.
        with patch("backend.sources.music_library.source.random.shuffle", lambda seq: seq.reverse()):
            await play(rig, tracks=pristine, shuffle=True)
        assert [t["title"] for t in details(rig)["queue"]] == ["One", "Three", "One (reprise)", "Two"]
        await rig.tick()

        result = await rig.command("set_shuffle", {"shuffle": False})

        assert result["success"] is True
        # One copy of s1 played, so exactly one is dropped — the second returns
        # to its pristine place between s2 and s3.
        assert [t["id"] for t in details(rig)["queue"]] == ["s1", "s2", "s1", "s3"]
        assert details(rig)["queue"][2]["title"] == "One (reprise)"
        assert [e.url for e in rig.mpv.playlist] == [
            url("s1"), url("s2"), url("s1"), url("s3"),
        ]

    async def test_noop_when_already_in_target_state(self, rig):
        """Breaks: a repeated toggle rebuilds mpv's playlist for nothing."""
        await rig.select()
        await play(rig)
        mark = len(rig.mpv.sent)

        result = await rig.command("set_shuffle", {"shuffle": False})

        assert result["success"] is True
        assert sent_since(rig, mark) == []
        assert details(rig)["shuffle"] is False

    async def test_requires_active_queue(self, rig):
        """Breaks: a toggle with nothing playing answers success and moves
        nothing, and the UI's shuffle button lies."""
        await rig.select()
        mark = len(rig.mpv.sent)

        result = await rig.command("set_shuffle", {"shuffle": True})

        assert result["success"] is False
        assert sent_since(rig, mark) == []


async def navidrome(rig):
    return await rig.source.get_navidrome_client()


def submissions(client):
    """The calls that actually count a play (``submission=True``)."""
    return [song for song, submission in client.scrobbles if submission]


def now_playings(client):
    return [song for song, submission in client.scrobbles if not submission]


async def pass_starts(rig):
    """The first tick of a pass, where its listening is measured from."""
    await rig.tick()


async def listen(rig, seconds):
    """`seconds` of sound: one tick a second, the playhead moving with it."""
    for _ in range(seconds):
        rig.mpv.playhead((rig.mpv.position or 0) + 1)
        await rig.tick()


class TestScrobble:
    """The listening history. Navidrome counts a play ONLY on
    ``scrobble(submission=true)`` — OpenSubsonic forbids it from counting a
    `stream` fetch — so this is what fills play_date/play_count and therefore
    what makes the library's ``type=recent`` and ``type=frequent`` lists
    non-empty. Every failure here is that history silently staying empty, or a
    play counted twice.
    """

    @staticmethod
    def _track(song_id, duration):
        return {"id": song_id, "title": song_id, "artist": "DP",
                "album": "Disc", "duration": duration}

    async def _play(self, rig, tracks, start_index=0):
        lengths(rig, tracks)
        await rig.select()
        await play(rig, tracks=tracks, start_index=start_index)
        await pass_starts(rig)
        return await navidrome(rig)

    async def test_the_play_counts_only_once_past_half_the_track(self, rig):
        """Half the track is the Last.fm threshold Navidrome applies. Submitting
        early inflates the history; submitting on every later tick multiplies the
        play count of whatever the user left running."""
        client = await self._play(rig, [self._track("s1", 200)])

        await listen(rig, 99)
        assert submissions(client) == []

        await listen(rig, 1)
        assert submissions(client) == ["s1"]

        # Still one after the rest of the track: the flag is not re-armed.
        await listen(rig, 100)
        assert submissions(client) == ["s1"]

    async def test_a_long_track_counts_at_four_minutes_not_at_half(self, rig):
        """The threshold is the *earlier* of the two, which is the only thing
        that makes a 40-minute live set ever count."""
        client = await self._play(rig, [self._track("s1", 2400)])

        await listen(rig, 239)
        assert submissions(client) == []

        await listen(rig, 1)
        assert submissions(client) == ["s1"]

    async def test_a_track_under_thirty_seconds_never_counts(self, rig):
        """Interludes and jingles are excluded by the same rule — an album full
        of them would otherwise dominate ``type=frequent``."""
        client = await self._play(rig, [self._track("skit", 20)])

        await listen(rig, 20)

        assert submissions(client) == []

    async def test_seeking_forward_is_not_listening(self, rig):
        """The threshold is measured in seconds actually played. Read off the
        playhead instead, a single drag to the end of the track would count a
        play of a track nobody heard."""
        client = await self._play(rig, [self._track("s1", 60)])
        await listen(rig, 5)

        await rig.command("seek", {"position_ms": 55_000})
        assert anchor_ms(rig) == 55_000           # the playhead did jump
        await listen(rig, 1)

        assert submissions(client) == []         # the listening did not

        await listen(rig, 24)
        assert submissions(client) == ["s1"]

    async def test_the_same_track_twice_in_a_queue_counts_twice(self, rig):
        """The flag belongs to a pass, not to a song id: an album with a reprise
        or a hand-built playlist can hold the same id twice, and the second
        listen is a second play."""
        track = self._track("s1", 60)
        client = await self._play(rig, [track, dict(track)])

        await listen(rig, 35)
        assert submissions(client) == ["s1"]

        await rig.mpv.ends("eof")                # gapless: the second entry starts
        await settle()
        await pass_starts(rig)
        await listen(rig, 35)

        assert submissions(client) == ["s1", "s1"]

    async def test_a_track_switch_re_arms_the_threshold(self, rig):
        """`next` mid-track must not carry the accumulated seconds over, nor
        leave the flag set so the new track never counts."""
        client = await self._play(rig, [self._track("s1", 200), self._track("s2", 200)])
        await listen(rig, 99)

        await rig.command("next")
        await pass_starts(rig)
        await listen(rig, 1)

        # 99 + 1 would have crossed the threshold had the counter carried over.
        assert submissions(client) == []

        await listen(rig, 99)
        assert submissions(client) == ["s2"]

    async def test_replaying_a_track_after_a_stop_counts_again(self, rig):
        """Breaks: the second listen of a track after an explicit Stop is lost
        from the play count."""
        client = await self._play(rig, [self._track("s1", 60)])
        await listen(rig, 30)
        assert submissions(client) == ["s1"]

        await rig.command("stop")
        await play(rig, tracks=[self._track("s1", 60)])
        await pass_starts(rig)
        await listen(rig, 30)

        assert submissions(client) == ["s1", "s1"]

    async def test_the_start_of_a_track_is_announced_without_counting_it(self, rig):
        """`submission=false` is what shows the track as now playing in
        Navidrome; it must never be the call that counts the play — and it is
        sent once per start, not per event mpv sends about it."""
        client = await self._play(rig, [self._track("s1", 200), self._track("s2", 200)])
        assert now_playings(client) == ["s1"]

        await rig.command("next")

        assert now_playings(client) == ["s1", "s2"]
        assert submissions(client) == []

    async def test_a_stalled_stream_is_not_listening(self, rig):
        """A frozen playhead with mpv still reporting `pause` False is what a
        dead share or a cache-starved stream looks like. Crediting the ticks
        would count a play of silence."""
        client = await self._play(rig, [self._track("s1", 60)])
        rig.mpv.playhead(3.0)

        await rig.tick(200)

        assert submissions(client) == []

    async def test_restarting_the_track_with_prev_is_a_second_play(self, rig):
        """Prev past the restart threshold replays the track in place instead of
        stepping back. Left out, the whole replay counts for nothing — and a
        Prev pressed mid-track would carry its listened seconds into the new
        pass."""
        client = await self._play(rig, [self._track("s1", 60)])
        await listen(rig, 30)
        assert submissions(client) == ["s1"]

        await rig.command("prev")
        await pass_starts(rig)
        await listen(rig, 30)

        assert submissions(client) == ["s1", "s1"]
        assert now_playings(client) == ["s1", "s1"]

    async def test_a_refusing_navidrome_never_reaches_the_music(self, rig):
        """Listening history is bookkeeping: a sidecar that is down, slow or
        refusing costs a log line, not a gap in playback."""
        client = await self._play(rig, [self._track("s1", 60)])
        client.scrobble = AsyncMock(side_effect=RuntimeError("navidrome down"))

        await listen(rig, 40)

        assert phase(rig) == "playing"
        assert details(rig)["track_id"] == "s1"
        assert rig.errors() == []


async def repeat(rig, mode):
    result = await rig.command("set_repeat", {"mode": mode})
    assert result["success"] is True
    return result


class TestRepeat:
    """Spotify's repeat on the library's queue: off, the whole queue
    (`context`), the track. mpv does the looping itself, and what it announces
    after a track — the first entry starting, the track going back to its
    start, or going idle — is what the queue does next. Every failure here is
    a queue that stops when asked to go round, plays on with nothing on screen,
    or a repeat button that reads one mode while mpv plays another."""

    async def test_off_the_queue_stops_after_its_last_track_whatever_mpv_was_left_with(self, rig):
        """mpv keeps its loop options across a `stop`, so a queue played with
        repeat off must say so. Breaks: an album ends, and mpv starts it over
        under a player that has already closed."""
        await rig.select()
        rig.mpv.props["loop-playlist"] = "inf"     # a previous queue's, still in mpv
        await play(rig, start_index=2)
        await rig.tick()

        await rig.mpv.ends("eof")
        await settle()

        assert session(rig) is None
        assert session_ends(rig) == ["eof"]
        assert rig.mpv.current is None

    async def test_context_starts_the_queue_over(self, rig):
        """Breaks: a repeated album stops after its last track, or the player
        keeps the last track's title over the first one playing again."""
        await rig.select()
        await play(rig, start_index=2)
        await rig.tick()
        await repeat(rig, "context")
        mark = len(rig.mpv.sent)

        await rig.mpv.ends("eof")
        await settle()

        assert phase(rig) == "playing"
        assert details(rig)["repeat"] == "context"
        assert details(rig)["track_id"] == "s1"
        assert details(rig)["queue_index"] == 0
        assert session_ends(rig) == []
        # mpv went round by itself, gaplessly: nothing was asked of it.
        assert sent_since(rig, mark) == []

    async def test_off_again_lets_the_queue_end(self, rig):
        """Breaks: repeat cannot be turned off — the album goes round for good."""
        await rig.select()
        await play(rig, start_index=2)
        await rig.tick()
        await repeat(rig, "context")
        await repeat(rig, "off")

        await rig.mpv.ends("eof")
        await settle()

        assert session(rig) is None
        assert session_ends(rig) == ["eof"]

    async def test_track_starts_the_track_over_and_counts_each_pass(self, rig):
        """The track goes back to its start instead of the queue moving on, the
        bar with it, and each pass is a play of its own in Navidrome's history.
        Breaks: repeat-one plays the next track, the bar sits at the end, or
        an evening on one song counts one play."""
        track = TestScrobble._track("s1", 60)
        tracks = [track, TestScrobble._track("s2", 60)]
        client = await TestScrobble()._play(rig, tracks)
        await repeat(rig, "track")
        await listen(rig, 35)
        assert submissions(client) == ["s1"]

        await rig.mpv.ends("eof")
        await settle()

        assert details(rig)["track_id"] == "s1"
        assert details(rig)["queue_index"] == 0
        assert anchor_ms(rig) == 0
        assert now_playings(client) == ["s1", "s1"]
        await listen(rig, 35)
        assert submissions(client) == ["s1", "s1"]
        assert session_ends(rig) == []

    async def test_leaving_track_lets_the_track_end(self, rig):
        """Breaks: repeat-one cannot be left, or leaving it counts a pass."""
        await rig.select()
        await play(rig)
        await rig.tick()
        await repeat(rig, "track")
        client = await navidrome(rig)
        announced = len(now_playings(client))

        await repeat(rig, "context")
        await rig.mpv.ends("eof")
        await settle()

        assert details(rig)["track_id"] == "s2"
        assert len(now_playings(client)) == announced + 1

    async def test_next_on_the_last_track_goes_back_to_the_first(self, rig):
        """As Spotify does with repeat on. Breaks: the next button stays dead
        on the last track of a repeating queue."""
        await rig.select()
        await play(rig, start_index=2)
        await rig.tick()
        await repeat(rig, "context")
        assert "next" in rig.state()["controls"]

        result = await rig.command("next")

        assert result["success"] is True
        assert ("play_index", 0) in rig.mpv.sent[-2:]
        assert details(rig)["track_id"] == "s1"
        assert phase(rig) == "playing"

    async def test_the_mode_comes_back_with_the_queue(self, rig):
        """Kept like shuffle: a detour to the radio brings the album back as
        it was being listened to. Breaks: the album returns unrepeated, or the
        button reads `track` while mpv moves on."""
        await rig.select()
        await play(rig)
        await rig.tick()
        await repeat(rig, "track")
        await rig.leave()
        rig.mpv.props.clear()                      # the unit starts a new mpv on return

        await rig.select()
        assert details(rig)["repeat"] == "track"
        await rig.command("resume")
        await rig.mpv.ends("eof")
        await settle()

        assert details(rig)["track_id"] == "s1"
        assert session_ends(rig) == ["source_switch"]

    async def test_a_new_queue_starts_with_repeat_off(self, rig):
        """Off is the default, as shuffle's is: picking another album repeats
        nothing, whatever the one it replaces did — on the button and in mpv.
        Breaks: an album chosen to be heard once goes round for good."""
        await rig.select()
        await play(rig)
        await repeat(rig, "context")

        await play(rig, start_index=2)
        assert details(rig)["repeat"] == "off"
        await rig.tick()
        await rig.mpv.ends("eof")
        await settle()

        assert session(rig) is None
        assert session_ends(rig)[-1] == "eof"

    async def test_the_queue_ends_once_the_last_sound_has_played(self, rig):
        """Breaks: the player closes on the last track while its last second
        is still playing, or never closes at all."""
        rig.mpv.drain = True
        await rig.select()
        await play(rig, start_index=2)
        await rig.tick()

        await rig.mpv.ends("eof")
        await settle()
        assert phase(rig) == "playing"

        await rig.mpv.drained()
        await settle()
        assert session(rig) is None
        assert session_ends(rig) == ["eof"]

    async def test_a_jump_while_the_last_track_plays_out_keeps_the_queue(self, rig):
        """A row picked (or prev) while the last sound plays out: mpv, idle by
        the time the jump reaches it, announces idle before the new start.
        Breaks: that idle ends the session, and the track picked plays with
        no session to show or pause it."""
        rig.mpv.drain = True
        await rig.select()
        await play(rig, start_index=2)
        await rig.tick()
        await rig.mpv.ends("eof")
        await settle()

        result = await rig.command("play_index", {"index": 0})

        assert result["success"] is True
        assert session_ends(rig) == []
        assert phase(rig) == "playing"
        assert details(rig)["track_id"] == "s1"
        assert rig.mpv.current is not None

    async def test_a_late_loop_count_from_quick_presses_is_not_a_pass(self, rig):
        """track → off → context → track in quick succession: the 0 that
        leaving `track` announced is read once `track` is back. Breaks: the
        bar jumps to 0 mid-track and the pass being listened to loses its
        play."""
        client = await TestScrobble()._play(rig, [TestScrobble._track("s1", 60)])
        await repeat(rig, "track")
        await listen(rig, 20)
        announced, anchored = len(now_playings(client)), anchor_ms(rig)
        assert anchored > 0

        await asyncio.gather(*(
            rig.source.command("set_repeat", {"mode": mode})
            for mode in ("off", "context", "track")
        ))
        await settle()

        assert details(rig)["repeat"] == "track"
        assert anchor_ms(rig) == anchored
        assert len(now_playings(client)) == announced

    async def test_the_queue_follows_mpv_when_it_went_round(self, rig):
        """What mpv does after the last track decides, not the mode: one
        changed as the track ended reaches mpv after it chose. Breaks: mpv
        plays the album again under a player that closed it."""
        await rig.select()
        await play(rig, start_index=2)
        await rig.tick()
        rig.mpv.props["loop-playlist"] = "inf"     # mpv went round before the off landed

        await rig.mpv.ends("eof")
        await settle()

        assert phase(rig) == "playing"
        assert details(rig)["track_id"] == "s1"

    async def test_the_queue_ends_when_mpv_did_not_go_round(self, rig):
        """The other side of the same race. Breaks: a session left playing
        over a silent mpv, with nothing to end it."""
        await rig.select()
        await play(rig, start_index=2)
        await rig.tick()
        await repeat(rig, "context")
        rig.mpv.props["loop-playlist"] = "no"      # mpv ended before the context landed

        await rig.mpv.ends("eof")
        await settle()

        assert session(rig) is None
        assert session_ends(rig) == ["eof"]

    async def test_a_repeating_queue_where_nothing_plays_ends(self, rig):
        """Navidrome going down mid-album fails every track after; a repeating
        queue must not go round it for good. Breaks: a silent session nobody
        can see the end of, and no banner."""
        await rig.select()
        await play(rig)
        await rig.tick()
        await repeat(rig, "context")
        rig.mpv.broken["stream?id="] = "loading failed"

        await rig.mpv.ends("eof")
        await settle()

        assert session(rig) is None
        assert session_ends(rig)[-1] == "stream_lost"
        assert rig.errors() != []


class TestMergedAlbumCache:
    """The whole-catalog walk behind the alphabetical grid. It is cached for a
    TTL, so what lands in the cache has to be the catalog — a walk cut short by a
    failed page would otherwise BE the catalog until it expires, and the albums
    past the break read as deleted."""

    @staticmethod
    def _client(pages):
        """A Navidrome client answering the paged walk with ``pages`` in order."""
        return Mock(get_album_list=AsyncMock(side_effect=list(pages)))

    @pytest.mark.asyncio
    async def test_a_failed_page_is_served_but_never_cached(self, source):
        source.get_navidrome_client = AsyncMock(
            return_value=self._client([[{"id": "a1"}, {"id": "a2"}], None])
        )

        with patch("backend.sources.music_library.source.ALBUM_PAGE", 2):
            albums = await source.get_merged_albums([2])

        # This call still answers with what it got — a partial grid beats none.
        assert [a["id"] for a in albums] == ["a1", "a2"]
        assert source._album_cache == {}

    @pytest.mark.asyncio
    async def test_a_filter_is_never_built_from_a_walk_cut_short(self, source):
        """What the grid tolerates the descent filter cannot: every track past
        the break would be dropped as unmounted, and an album would open empty
        with nothing to say why."""
        source._shares = Mock(storages=AsyncMock(return_value=[
            {"kind": "share", "id": "nas-1", "library_id": 2, "mounted": True},
        ]))
        source.get_navidrome_client = AsyncMock(
            return_value=self._client([[{"id": "a1"}, {"id": "a2"}], None])
        )

        with patch("backend.sources.music_library.source.ALBUM_PAGE", 2):
            with pytest.raises(NavidromeUnreachable):
                await source.mounted_album_ids()

        assert source._album_cache == {}

    @pytest.mark.asyncio
    async def test_a_walk_that_reached_the_end_is_cached(self, source):
        client = self._client([[{"id": "a1"}, {"id": "a2"}], [{"id": "a3"}]])
        source.get_navidrome_client = AsyncMock(return_value=client)

        with patch("backend.sources.music_library.source.ALBUM_PAGE", 2):
            albums = await source.get_merged_albums([2])
            again = await source.get_merged_albums([2])

        assert [a["id"] for a in albums] == ["a1", "a2", "a3"]
        assert again == albums
        # The short second page ended the walk; the second call asked nothing.
        assert client.get_album_list.await_count == 2


class TestResume:
    """Resume-on-return: a queue left by a source switch or the idle timeout
    comes back on the next activation, paused at its track and second; an
    explicit Stop, a queue played out and a storage that left forget it."""

    async def test_a_return_reopens_the_queue_paused_at_its_second(self, rig):
        """Breaks: coming back to the library after a detour to the radio loses
        the album, or starts it playing in a room nobody asked, or from 0:00.
        The second rides on the load itself (a seek before the file is
        open is refused)."""
        await rig.select()
        await play(rig, start_index=1)
        rig.mpv.playhead(60)
        await rig.tick()
        await rig.leave()
        mark = len(rig.mpv.sent)

        await rig.select()

        assert phase(rig) == "paused"
        assert details(rig)["track_id"] == "s2"
        assert details(rig)["queue_index"] == 1
        assert anchor_ms(rig) == 60_000
        sent = sent_since(rig, mark)
        assert ("set_property", "pause", True) in sent
        assert [c[3] for c in sent if c[0] == "loadfile"] == [None, 60, None]
        assert sent[-1] == ("play_index", 1)
        assert not [c for c in sent if c[0] == "seek"]

    async def test_a_return_keeps_the_shuffled_order(self, rig):
        """A shuffled queue comes back in the order it was playing, flagged
        shuffled. Breaks: the return plays a different upcoming order than the
        queue view showed, or the shuffle button reads off."""
        await rig.select()
        with patch("backend.sources.music_library.source.random.shuffle", lambda seq: seq.reverse()):
            await play(rig, shuffle=True)
        await rig.command("next")
        await rig.tick()
        await rig.leave()

        await rig.select()

        data = details(rig)
        assert [t["id"] for t in data["queue"]] == ["s1", "s3", "s2"]
        assert data["queue_index"] == 1
        assert data["track_id"] == "s3"
        assert data["shuffle"] is True
        assert [e.url for e in rig.mpv.playlist] == [url("s1"), url("s3"), url("s2")]

    async def test_the_idle_timeout_publishes_what_a_play_press_would_reopen(self, idle_rig):
        """No session, and the saved queue on the wire as the resume point and
        the queue it would reopen, with the commands that reopen it. Breaks: a
        consumer outside this checkout (Milo-Mac, Milo-iOS) cannot tell a paused
        detour from a library that never played, and the frontend has to keep
        its own sticky copy."""
        await idle_rig.select()
        await play(idle_rig, start_index=2)
        idle_rig.mpv.playhead(30)
        await idle_rig.tick()

        await idle_rig.command("pause")          # the idle timeout ends the session

        state = idle_rig.state()
        assert state["session"] is None
        assert session_ends(idle_rig) == ["idle_timeout"]
        assert state["resume"]["title"] == "Three"
        assert state["resume"]["position_ms"] == 30_000
        assert state["details"]["track_id"] == "s3"
        assert state["details"]["queue_index"] == 2
        assert "resume" in state["controls"]

    async def test_idle_timeout_then_source_switch_keeps_the_queue(self, idle_rig):
        """Pause long enough for the idle timeout, then switch to another source:
        coming back opens nothing by itself, since the screen has put that
        player away, and `resume` still reopens the queue where it was. Breaks:
        the player comes back unasked, or the switch, finding no session,
        erases the queue the timeout saved."""
        await idle_rig.select()
        await play(idle_rig, start_index=2)
        idle_rig.mpv.playhead(30)
        await idle_rig.tick()
        await idle_rig.command("pause")
        await idle_rig.leave()
        mark = len(idle_rig.mpv.sent)

        await idle_rig.select()

        assert loads_since(idle_rig, mark) == []
        assert session(idle_rig) is None
        assert details(idle_rig)["track_id"] == "s3"
        assert idle_rig.state()["resume"]["position_ms"] == 30_000
        assert idle_rig.state()["resume"]["idle"] is True

        await idle_rig.command("resume")

        assert [c[3] for c in loads_since(idle_rig, mark)] == [None, None, 30]
        assert session(idle_rig) is not None

    async def test_an_explicit_stop_leaves_nothing_to_resume(self, rig):
        """Stopping on purpose is not a detour. Breaks: the payload cannot tell
        the two apart, and the next open reopens a queue the user stopped."""
        await rig.select()
        await play(rig, start_index=2)
        await rig.tick()

        await rig.command("stop")
        assert rig.state()["resume"] is None
        assert details(rig) is None

        await rig.leave()
        mark = len(rig.mpv.sent)
        await rig.select()

        assert loads_since(rig, mark) == []
        assert session(rig) is None
        assert details(rig) is None

    async def test_a_played_out_queue_leaves_nothing_to_resume(self, rig):
        """Breaks: reopening the library puts the last track of an album that
        finished long ago back on the player."""
        await rig.select()
        await play(rig, start_index=2)
        await rig.tick()
        await rig.mpv.ends("eof")
        await settle()

        await rig.leave()
        mark = len(rig.mpv.sent)
        await rig.select()

        assert loads_since(rig, mark) == []
        assert session(rig) is None
        assert details(rig) is None

    async def test_a_new_context_retires_the_saved_queue(self, idle_rig):
        """A fresh play supersedes the saved queue before it loads. Breaks: a
        new play mpv refuses leaves the screen offering the queue the user
        just replaced."""
        await idle_rig.select()
        await play(idle_rig, start_index=2)
        await idle_rig.tick()
        await idle_rig.command("pause")          # idle timeout: the resume view
        assert details(idle_rig)["track_id"] == "s3"
        idle_rig.mpv.accept = False

        result = await play(idle_rig, tracks=[TRACKS[0]])

        assert result["success"] is False
        assert session(idle_rig) is None
        assert details(idle_rig) is None or details(idle_rig)["track_id"] != "s3"

    async def test_a_resumed_queue_still_knows_which_key_it_came_from(self, rig):
        """Capture → restore → the storage-gone end must still fire. Breaks: a
        queue reopened after a detour is attributed to no storage space, and
        pulling its key leaves mpv skipping silently through unreachable
        tracks instead of ending the session."""
        await rig.select()
        await play(rig, library_id=3)
        await rig.tick()
        await rig.leave()
        await rig.select()
        assert session(rig) is not None

        await rig.key_pulled()

        assert session(rig) is None
        assert session_ends(rig)[-1] == "storage_gone"
        assert details(rig) is None

    async def test_the_page_a_queue_came_from_outlives_a_detour(self, rig):
        """The context a queue was played from is on the wire while it plays,
        once it waits as the resume point, and after it is reopened. Breaks:
        the album page's play button, which shows pause only while its own
        queue plays, reads a queue back from a source switch as someone
        else's, and a press restarts the album instead of resuming it."""
        await rig.select()
        await play(rig, context_id="album:al1")
        await rig.tick()
        assert details(rig)["context_id"] == "album:al1"

        await rig.leave()
        await rig.select()

        assert details(rig)["context_id"] == "album:al1"
        await play(rig)
        assert details(rig)["context_id"] is None

    async def test_a_storage_gone_end_leaves_nothing_to_resume(self, rig):
        """The storage-gone end must not save the queue it just condemned.
        Breaks: replugging the key and reopening the library restores a
        now-playing whose load then fails, titles scrolling over silence."""
        await rig.select()
        await play(rig, library_id=3)
        await rig.tick()
        await rig.key_pulled()
        assert details(rig) is None

        for entry in rig.shares.entries:          # the key comes back
            entry["mounted"] = True
        await rig.shares.on_storages_changed()
        await rig.leave()
        mark = len(rig.mpv.sent)
        await rig.select()

        assert loads_since(rig, mark) == []
        assert details(rig) is None

    async def test_resume_with_nothing_playing_and_nothing_saved_refuses(self, rig):
        """With no queue and no saved one there is no end state that makes
        "Resumed" true, and a client cannot detect a success that did nothing.

        The obvious way to reach it is an explicit Stop, which forgets the
        saved queue on purpose, followed by the rotary — playback_dispatch
        sends `resume` and knows no other name.
        """
        await rig.select()
        await play(rig)
        await rig.command("stop")
        mark = len(rig.mpv.sent)

        result = await rig.command("resume")

        assert result["success"] is False
        assert sent_since(rig, mark) == []


class TestRescanOnOpen:
    """Opening the library asks Navidrome to re-index.

    It is the only moment Milō can infer that freshness matters: music copied
    straight onto a NAS raises no event this appliance can observe — inotify
    crosses neither a network mount nor a mount itself — so without this the
    catalog moves only on the 6-hourly backstop scan, which is deliberately
    slow so a sleeping NAS is not woken 24 times a day.
    """

    async def test_opening_the_library_requests_a_rescan(self, rig):
        """Breaks: music copied onto the NAS stays invisible until the
        scheduled pass."""
        await rig.select()

        assert rig.shares.scan_requests == 1

    async def test_a_wedged_catalog_cannot_delay_the_source(self, rig):
        """The scan is spawned, not awaited. A Navidrome that never answers must
        cost the user nothing — the source is up for playback either way, and the
        request is the layer below's problem (it defers on a busy scanner)."""
        released = asyncio.Event()

        async def never_answers():
            await released.wait()

        rig.shares.request_scan = never_answers

        await rig.select()

        assert rig.state()["service"] == "running"
        assert (await play(rig))["success"] is True
        released.set()
        await settle()

    @pytest.mark.asyncio
    async def test_a_failed_start_asks_for_nothing(self, source):
        """No mpv, no library on screen — nothing to refresh for."""
        source._start_service_and_wait = AsyncMock(return_value=False)
        source.shares.request_scan = AsyncMock()

        assert await source._do_start() is False
        source.shares.request_scan.assert_not_awaited()


class TestMpvRefusesTheTransportCommand:
    """mpv answers False whenever its IPC socket is down, and says so only at
    debug level.

    If these fail, a transport command the daemon never took is answered with
    `success` and the source publishes a change that did not happen: the UI
    draws a play button over a track that is still playing, or moves its
    now-playing to a track mpv never switched to.
    """

    async def _playing(self, rig, paused=False):
        """A queue playing track 2 (paused through the pause command when
        asked), then an mpv that refuses every command."""
        await rig.select()
        await play(rig, start_index=1)
        await rig.tick()
        if paused:
            await rig.command("pause")
        rig.mpv.accept = False
        return len(rig.recorder.envelopes)

    async def test_pause_refused_keeps_the_track_playing(self, rig):
        published = await self._playing(rig)

        result = await rig.command("pause")

        assert result["success"] is False
        assert phase(rig) == "playing"
        assert len(rig.recorder.envelopes) == published

    async def test_resume_refused_keeps_the_track_paused(self, rig):
        published = await self._playing(rig, paused=True)

        result = await rig.command("resume")

        assert result["success"] is False
        assert phase(rig) == "paused"
        assert len(rig.recorder.envelopes) == published

    async def test_seek_refused_keeps_the_position(self, rig):
        published = await self._playing(rig)
        before = anchor_ms(rig)

        result = await rig.command("seek", {"position_ms": 42000})

        assert result["success"] is False
        assert anchor_ms(rig) == before
        assert len(rig.recorder.envelopes) == published

    async def test_track_switch_refused_keeps_the_queue_index(self, rig):
        """next/play_index/prev-to-previous all land in the same switch."""
        published = await self._playing(rig)

        result = await rig.command("next")

        assert result["success"] is False
        assert details(rig)["queue_index"] == 1
        assert phase(rig) == "playing"
        assert len(rig.recorder.envelopes) == published

    async def test_prev_restart_refused_keeps_the_playhead(self, rig):
        """Past the threshold, prev restarts the current track in place."""
        await rig.select()
        await play(rig, start_index=1)
        rig.mpv.playhead(5)
        await rig.command("seek", {"position_ms": 5000})
        rig.mpv.accept = False
        published = len(rig.recorder.envelopes)

        result = await rig.command("prev")

        assert result["success"] is False
        assert anchor_ms(rig) == 5000
        assert details(rig)["queue_index"] == 1
        assert len(rig.recorder.envelopes) == published


# === A reorder mpv refuses partway ===

async def test_a_reorder_refused_halfway_still_ends_the_queue(rig):
    """mpv refusing one removal of a reorder left the session listing entries
    mpv no longer held: the queue never ended, ACTIVE over an idle mpv."""
    await rig.select()
    await play(rig)
    await rig.tick()
    real = rig.mpv.remove_entry
    calls = []

    async def refuse_second(index):
        calls.append(index)
        if len(calls) == 2:
            return False                     # mpv refuses this one
        return await real(index)

    rig.mpv.remove_entry = refuse_second
    result = await rig.command("set_shuffle", {"shuffle": True})
    assert result["success"] is False

    await rig.mpv.ends("eof")               # s1 ends, mpv moves on
    await settle()
    await rig.mpv.ends("eof")               # the last entry mpv still holds
    await settle()

    assert rig.mpv.current is None           # mpv is idle: nothing plays
    assert session(rig) is None


async def test_a_reorder_whose_append_is_refused_keeps_the_now_playing_true(rig):
    """mpv refusing one append of a reorder: the session must not name a track
    other than the one mpv plays next (the now-playing on screen and the lock
    screen)."""
    await rig.select()
    await play(rig)
    await rig.tick()
    real = rig.mpv.loadfile
    calls = []

    async def refuse_second(stream, **kw):
        calls.append(stream)
        if len(calls) == 2:
            return None
        return await real(stream, **kw)

    rig.mpv.loadfile = refuse_second
    result = await rig.command("set_shuffle", {"shuffle": True})
    assert result["success"] is False

    await rig.mpv.ends("eof")               # s1 ends, mpv starts what it holds next
    await settle()

    playing_url = rig.mpv.current.url
    assert f"id={details(rig)['track_id']}&" in playing_url


async def finish(rig):
    """mpv plays out what it holds, one entry after the other."""
    for _ in range(len(rig.mpv.playlist)):
        if rig.mpv.current is None:
            return
        await rig.mpv.ends("eof")
        await settle()


def assert_follows_mpv(rig):
    """The track on screen is the one mpv plays, and the queue is mpv's."""
    assert rig.mpv.current is not None, "the reorder left mpv idle"
    assert f"id={details(rig)['track_id']}&" in rig.mpv.current.url
    assert details(rig)["queue_length"] == len(rig.mpv.playlist)
    assert [url(t["id"]) for t in details(rig)["queue"]] == window_of_mpv(rig)


async def test_shuffle_racing_a_gapless_advance_keeps_the_queue_playing(rig):
    """mpv moving on to the next track while a reorder takes the upcoming
    entries out: the reorder removed the track mpv had just started, mpv went
    idle, and the session stayed PLAYING over silence — on screen, in the
    widget and on the lock screen — until someone pressed next."""
    await rig.select()
    await play(rig)
    await rig.tick()
    real = rig.mpv.remove_entry
    calls = []

    async def advance_first(index):
        calls.append(index)
        if len(calls) == 1:
            await rig.mpv.ends("eof")       # s1 ends as the reorder starts: mpv plays s2
        return await real(index)

    rig.mpv.remove_entry = advance_first
    await rig.command("set_shuffle", {"shuffle": True})

    assert_follows_mpv(rig)
    await finish(rig)
    assert rig.mpv.current is None
    assert session(rig) is None


async def test_shuffle_taking_out_the_track_mpv_just_reached_starts_the_next_one(rig):
    """mpv reaching the next track between the reorder's check and that
    track's removal: the removal stops mpv, and an append starts nothing."""
    await rig.select()
    await play(rig)
    await rig.tick()
    real = rig.mpv.get_property

    async def advance_after_answering(name, timeout=None):
        value = await real(name, timeout)
        if name == "playlist-playing-pos":
            await rig.mpv.ends("eof")       # s1 ends right after mpv answered: s2 plays
        return value

    rig.mpv.get_property = advance_after_answering
    result = await rig.command("set_shuffle", {"shuffle": True})

    assert result["success"] is True
    assert_follows_mpv(rig)
    await finish(rig)
    assert session(rig) is None


async def test_a_stop_during_a_reorder_keeps_the_whole_queue_to_resume(rig):
    """A source switch cutting a reorder halfway: the session was shortened
    entry by entry as mpv's went, so the resume point kept only the tracks not
    yet taken out, and the rest of the album was gone when the library came
    back."""
    tracks = [dict(TRACKS[0], id=f"t{n}", title=f"Track {n}") for n in range(6)]
    await rig.select()
    await play(rig, tracks=tracks)
    await rig.tick()
    real = rig.mpv.remove_entry
    calls, leaving, never = [], [], asyncio.Event()

    async def switch_away_on_third(index):
        calls.append(index)
        if len(calls) == 3:
            leaving.append(asyncio.create_task(rig.machine.transition_to_source(AudioSource.NONE)))
            await never.wait()
        return await real(index)

    rig.mpv.remove_entry = switch_away_on_third
    toggle = asyncio.create_task(rig.source.command("set_shuffle", {"shuffle": True}))
    await settle()
    await leaving[0]
    await toggle
    await rig.select()

    data = details(rig)
    assert [t["id"] for t in data["queue"]] == [t["id"] for t in tracks]
    assert data["shuffle"] is False


async def test_a_reorder_whose_reply_was_lost_still_ends_the_queue(rig):
    """A removal mpv carried out whose answer came back too late (the frame was
    written; the reply missed its deadline) was read as a refusal: the session
    kept an entry mpv no longer held, and the queue never ended — PLAYING over
    an idle mpv."""
    await rig.select()
    await play(rig)
    await rig.tick()
    real = rig.mpv.remove_entry
    calls = []

    async def lose_second_reply(index):
        calls.append(index)
        done = await real(index)
        return False if len(calls) == 2 else done

    rig.mpv.remove_entry = lose_second_reply
    await rig.command("set_shuffle", {"shuffle": True})

    await finish(rig)
    assert rig.mpv.current is None
    assert session(rig) is None


async def test_a_reorder_whose_append_reply_was_lost_keeps_the_now_playing_true(rig):
    """An append mpv carried out whose answer came back too late: the session
    ended its queue one entry short of mpv's, and from the entry it never
    listed on, the track on screen was not the one playing."""
    await rig.select()
    await play(rig)
    await rig.tick()
    real = rig.mpv.loadfile
    calls = []

    async def lose_second_reply(stream, **kw):
        calls.append(stream)
        entry = await real(stream, **kw)
        return None if len(calls) == 2 else entry

    rig.mpv.loadfile = lose_second_reply
    await rig.command("set_shuffle", {"shuffle": True})

    for _ in range(2):                       # s1 ends, then the first of the tail
        await rig.mpv.ends("eof")
        await settle()

    assert f"id={details(rig)['track_id']}&" in rig.mpv.current.url


async def test_a_reorder_mpv_cannot_read_back_ends_the_session(rig):
    """A playlist that does not answer after a reorder: publishing the queue
    the commands assumed is how the session came to list entries mpv did not
    hold. It ends as a lost stream instead, the whole queue kept to resume."""
    await rig.select()
    await play(rig)
    await rig.tick()
    async def playlist_unanswered():
        return None

    rig.mpv.get_playlist = playlist_unanswered
    result = await rig.command("set_shuffle", {"shuffle": True})

    assert result["success"] is False
    assert session(rig) is None
    assert rig.errors() == ["stream_disconnected"]
    assert [t["id"] for t in details(rig)["queue"]] == ["s1", "s2", "s3"]


# === Editing the live queue ===

EXTRA = [
    {"id": "s4", "title": "Four", "artist": "DP", "album": "Live", "coverArt": "al2", "duration": 400},
    {"id": "s5", "title": "Five", "artist": "DP", "album": "Live", "coverArt": "al2", "duration": 500},
]


def mpv_ids(rig):
    """The songs mpv holds, in its playlist order."""
    return [e.url.split("id=")[1].split("&")[0] for e in rig.mpv.playlist]


def queue_ids(rig):
    return [t["id"] for t in details(rig)["queue"]]


async def add(rig, tracks, position, **extra):
    return await rig.command("add_to_queue", {"tracks": tracks, "position": position, **extra})


def ends_heard(rig):
    """Every end-file mpv announces from now on."""
    events = []
    rig.mpv.subscribe(lambda event, link: events.append(event) if event["event"] == "end-file" else None)
    return events


class TestQueueEdits:
    """The live queue edited while it plays: tracks added next or at the end,
    taken out, cleared, moved. mpv's playlist is the queue: every edit is
    checked against what mpv will play, not against what the source sent."""

    async def test_adding_at_the_end_leaves_the_track_playing_alone(self, rig):
        """Breaks: adding an album cuts or restarts the track playing, or the
        tracks land out of order, or anywhere but after the last one."""
        lengths(rig, EXTRA)
        await rig.select()
        await play(rig)
        rig.mpv.playhead(42)
        await rig.tick()
        playing = rig.mpv.current
        mark = len(rig.mpv.sent)

        result = await add(rig, EXTRA, "end")

        assert result["success"] is True
        assert mpv_ids(rig) == ["s1", "s2", "s3", "s4", "s5"]
        assert_follows_mpv(rig)
        assert rig.mpv.current is playing
        assert details(rig)["queue_index"] == 0
        assert anchor_ms(rig) == 42_000
        assert not [c for c in sent_since(rig, mark) if c[0] in ("stop", "play_index")]

    async def test_play_next_puts_the_block_right_after_the_track_playing(self, rig):
        """Several tracks played next keep their order, and the latest "play
        next" plays first. Breaks: the album added plays backwards, or after
        the rest of the queue, or the gapless advance skips it."""
        lengths(rig, EXTRA)
        await rig.select()
        await play(rig)
        await rig.tick()

        result = await add(rig, EXTRA, "next")
        await add(rig, [TRACKS[2]], "next")

        assert result["success"] is True
        assert mpv_ids(rig) == ["s1", "s3", "s4", "s5", "s2", "s3"]
        assert_follows_mpv(rig)
        await rig.mpv.ends("eof")
        await settle()
        assert details(rig)["queue_index"] == 1
        assert_follows_mpv(rig)

    async def test_play_next_stays_next_when_shuffle_goes_off(self, rig):
        """Shuffle off brings back the original order of what is to come,
        with the tracks played next still ahead of it. Breaks: the tracks the
        listener asked for next vanish, or go back behind the album."""
        lengths(rig, EXTRA)
        await rig.select()
        with patch("backend.sources.music_library.source.random.shuffle", lambda seq: seq.reverse()):
            await play(rig, shuffle=True)
        await rig.tick()

        await add(rig, EXTRA, "next")
        assert mpv_ids(rig) == ["s1", "s4", "s5", "s3", "s2"]
        result = await rig.command("set_shuffle", {"shuffle": False})

        assert result["success"] is True
        assert mpv_ids(rig) == ["s1", "s4", "s5", "s2", "s3"]
        assert_follows_mpv(rig)

    async def test_a_played_track_played_next_stays_next_when_shuffle_goes_off(self, rig):
        """The copy played next of a track already heard sits ahead of the
        original order's own copy, which the head then counts as the played
        one. Breaks: the track asked for next goes back behind the rest."""
        await rig.select()
        with patch("backend.sources.music_library.source.random.shuffle", lambda seq: seq.reverse()):
            await play(rig, shuffle=True)
        await rig.tick()
        await rig.mpv.ends("eof")
        await settle()
        assert details(rig)["track_id"] == "s3"

        await add(rig, [TRACKS[2]], "next")
        result = await rig.command("set_shuffle", {"shuffle": False})

        assert result["success"] is True
        assert mpv_ids(rig) == ["s1", "s3", "s3", "s2"]
        assert_follows_mpv(rig)

    async def test_adding_as_the_last_track_plays_out_keeps_the_music_going(self, rig):
        """mpv playing out its last sound answers the add only once idle, and
        an append starts nothing. Breaks: the session stays PLAYING over a
        silent mpv — on screen, in the widget, on the lock screen — with the
        added tracks never heard."""
        lengths(rig, EXTRA)
        rig.mpv.drain = True
        await rig.select()
        await play(rig, start_index=2)
        await rig.tick()
        real = rig.mpv.loadfile
        calls = []

        async def last_track_ends_first(stream, **kw):
            calls.append(stream)
            if len(calls) == 1:
                await rig.mpv.ends("eof")    # s3 ends as the add reaches mpv
            return await real(stream, **kw)

        rig.mpv.loadfile = last_track_ends_first
        result = await add(rig, EXTRA, "end")

        assert result["success"] is True
        assert_follows_mpv(rig)
        assert details(rig)["track_id"] == "s4"
        rig.mpv.drain = False
        await finish(rig)
        assert session(rig) is None
        assert session_ends(rig) == ["eof"]

    async def test_playing_next_as_the_last_track_plays_out_keeps_the_block_in_order(self, rig):
        """A played-out mpv puts an `insert-next` at the end, so a block sent
        in reverse lands reversed. Breaks: the album asked for next starts on
        its last track and plays backwards."""
        lengths(rig, EXTRA)
        rig.mpv.drain = True
        await rig.select()
        await play(rig, start_index=2)
        await rig.tick()
        real = rig.mpv.loadfile
        calls = []

        async def last_track_ends_first(stream, **kw):
            calls.append(stream)
            if len(calls) == 1:
                await rig.mpv.ends("eof")    # s3 ends as the add reaches mpv
            return await real(stream, **kw)

        rig.mpv.loadfile = last_track_ends_first
        result = await add(rig, EXTRA, "next")

        assert result["success"] is True
        assert mpv_ids(rig) == ["s1", "s2", "s3", "s4", "s5"]
        assert_follows_mpv(rig)
        assert details(rig)["track_id"] == "s4"

    async def test_tracks_added_from_another_storage_end_the_queue_when_it_leaves(self, rig):
        """Breaks: unplugging the key the added tracks came from leaves mpv
        skipping them in silence, and a return reopens them."""
        rig.shares.entries.append(dict(rig.shares.entries[0], id="NAS", name="NAS", library_id=4))
        lengths(rig, EXTRA)
        await rig.select()
        await play(rig, library_id=3)
        await rig.tick()
        await add(rig, EXTRA, "end", library_id=4)

        rig.shares.entries[1]["mounted"] = False
        await rig.shares.on_storages_changed()
        await settle()

        assert session(rig) is None
        assert session_ends(rig) == ["storage_gone"]
        assert details(rig) is None

    async def test_removing_a_track_to_come_takes_it_out_for_good(self, rig):
        """Out of mpv, out of the queue, and out of the original order shuffle
        off brings back. Breaks: the track still plays, or comes back at the
        next shuffle off."""
        await rig.select()
        with patch("backend.sources.music_library.source.random.shuffle", lambda seq: seq.reverse()):
            await play(rig, shuffle=True)
        await rig.tick()

        result = await rig.command("remove_from_queue", {"index": 1, "track_id": "s3"})

        assert result["success"] is True
        assert mpv_ids(rig) == ["s1", "s2"]
        assert_follows_mpv(rig)
        await rig.command("set_shuffle", {"shuffle": False})
        assert mpv_ids(rig) == ["s1", "s2"]
        assert_follows_mpv(rig)

    async def test_removing_a_played_track_leaves_the_one_playing_where_it_is(self, rig):
        """The index steps back with the queue, nothing else moves. Breaks:
        the bar jumps to 0 mid-track, or Navidrome is told the track started
        again."""
        await rig.select()
        await play(rig)
        await rig.command("next")
        rig.mpv.playhead(42)
        await rig.tick()
        client = await navidrome(rig)
        announced = list(client.scrobbles)
        playing = rig.mpv.current

        result = await rig.command("remove_from_queue", {"index": 0, "track_id": "s1"})

        assert result["success"] is True
        assert mpv_ids(rig) == ["s2", "s3"]
        assert details(rig)["queue_index"] == 0
        assert_follows_mpv(rig)
        assert rig.mpv.current is playing
        assert anchor_ms(rig) == 42_000
        assert client.scrobbles == announced
        await rig.mpv.ends("eof")
        await settle()
        assert details(rig)["track_id"] == "s3"

    async def test_removing_the_track_playing_or_a_moved_one_is_refused(self, rig):
        """Breaks: a stale screen takes out a track the listener never picked,
        or the − on the current row cuts the music."""
        await rig.select()
        await play(rig)
        await rig.tick()
        mark = len(rig.mpv.sent)

        current = await rig.command("remove_from_queue", {"index": 0, "track_id": "s1"})
        moved = await rig.command("remove_from_queue", {"index": 1, "track_id": "s3"})

        assert current["success"] is False
        assert moved["success"] is False
        assert not [c for c in sent_since(rig, mark) if c[0] == "remove_entry"]
        assert mpv_ids(rig) == ["s1", "s2", "s3"]
        assert queue_ids(rig) == ["s1", "s2", "s3"]

    async def test_a_return_reopens_the_queue_with_what_was_added(self, rig):
        """The resume point holds the edited queue, original order included.
        Breaks: a detour to the radio loses the tracks added, or shuffle off
        after the return drops them."""
        lengths(rig, EXTRA)
        await rig.select()
        with patch("backend.sources.music_library.source.random.shuffle", lambda seq: seq.reverse()):
            await play(rig, shuffle=True)
        await rig.tick()
        await add(rig, EXTRA, "end")
        await rig.leave()

        await rig.select()

        assert queue_ids(rig) == ["s1", "s3", "s2", "s4", "s5"]
        assert mpv_ids(rig) == ["s1", "s3", "s2", "s4", "s5"]
        await rig.command("set_shuffle", {"shuffle": False})
        assert mpv_ids(rig) == ["s1", "s2", "s3", "s4", "s5"]
        assert_follows_mpv(rig)

    async def test_the_edits_are_offered_as_the_queue_allows_them(self, idle_rig):
        """Breaks: the queue screen offers a − on a queue of one, a handle with
        nothing to move it among — or any edit with nothing playing, which
        every one of them refuses."""
        rig = idle_rig
        edits = ("add_to_queue", "remove_from_queue", "move_in_queue")

        def offered():
            return [c for c in rig.state()["controls"] if c in edits]

        await rig.select()
        await play(rig)
        await rig.tick()
        assert offered() == list(edits)
        await rig.command("next")
        assert offered() == ["add_to_queue", "remove_from_queue"]
        await rig.command("next")
        assert offered() == ["add_to_queue", "remove_from_queue"]
        await play(rig, tracks=[TRACKS[0]])
        assert offered() == ["add_to_queue"]

        await rig.command("pause")                # the idle timeout ends the session
        assert session(rig) is None
        assert details(rig)["track_id"] == "s1"
        assert offered() == []

    async def test_a_move_lands_exactly_where_asked_without_a_cut(self, rig):
        """Down, then up. Breaks: the track lands one place off, or the music
        stops while the queue is reordered. (mpv's own count for a move down
        is the controller's, pinned in test_mpv_controller.py.)"""
        tracks = TRACKS + EXTRA
        lengths(rig, EXTRA)
        await rig.select()
        await play(rig, tracks=tracks)
        rig.mpv.playhead(42)
        await rig.tick()
        playing = rig.mpv.current
        ended = ends_heard(rig)

        down = await rig.command("move_in_queue", {"from_index": 1, "to_index": 3, "track_id": "s2"})
        assert down["success"] is True
        assert mpv_ids(rig) == ["s1", "s3", "s4", "s2", "s5"]
        up = await rig.command("move_in_queue", {"from_index": 4, "to_index": 1, "track_id": "s5"})

        assert up["success"] is True
        assert mpv_ids(rig) == ["s1", "s5", "s3", "s4", "s2"]
        assert_follows_mpv(rig)
        assert rig.mpv.current is playing
        assert ended == []
        assert anchor_ms(rig) == 42_000

    async def test_a_move_outside_the_tracks_to_come_is_refused(self, rig):
        """Breaks: a played track or the one playing is dragged into what is to
        come, a track is moved before the one playing, or a stale screen moves
        the wrong track."""
        tracks = TRACKS + EXTRA
        lengths(rig, EXTRA)
        await rig.select()
        await play(rig, tracks=tracks)
        await rig.command("next")
        await rig.tick()
        mark = len(rig.mpv.sent)

        refused = [
            await rig.command("move_in_queue", {"from_index": 0, "to_index": 3, "track_id": "s1"}),
            await rig.command("move_in_queue", {"from_index": 1, "to_index": 3, "track_id": "s2"}),
            await rig.command("move_in_queue", {"from_index": 3, "to_index": 1, "track_id": "s4"}),
            await rig.command("move_in_queue", {"from_index": 3, "to_index": 0, "track_id": "s4"}),
            await rig.command("move_in_queue", {"from_index": 3, "to_index": 4, "track_id": "s2"}),
        ]

        assert [r["success"] for r in refused] == [False] * 5
        assert not [c for c in sent_since(rig, mark) if c[0] == "move_entry"]
        assert mpv_ids(rig) == ["s1", "s2", "s3", "s4", "s5"]
        assert queue_ids(rig) == ["s1", "s2", "s3", "s4", "s5"]

    async def test_a_move_as_mpv_moves_on_follows_mpv(self, rig):
        """mpv starting the next track just as it is moved further down: mpv
        plays on from where it put it. Breaks: the screen names a track other
        than the one playing, or shows the length of the finished one."""
        tracks = TRACKS + EXTRA
        lengths(rig, EXTRA)
        await rig.select()
        await play(rig, tracks=tracks)
        await rig.tick()
        real = rig.mpv.move_entry

        async def advance_first(index, to):
            await rig.mpv.ends("eof")        # s1 ends as the move reaches mpv: s2 plays
            return await real(index, to)

        rig.mpv.move_entry = advance_first
        result = await rig.command("move_in_queue", {"from_index": 1, "to_index": 3, "track_id": "s2"})

        assert result["success"] is True
        assert mpv_ids(rig) == ["s1", "s3", "s4", "s2", "s5"]
        assert details(rig)["track_id"] == "s2"
        assert details(rig)["queue_index"] == 3
        assert session(rig)["duration_ms"] == 200_000
        assert_follows_mpv(rig)


class _NoAdminCred:
    """Navidrome's admin cred file is not there either: the library reconcile
    stays off whatever Navidrome this host runs."""

    @classmethod
    def from_cred_file(cls, *a, **k):
        return None


class _MountRefused:
    """What `sudo -n milo-mount` answers for a share whose NAS is offline."""

    returncode = 1

    async def communicate(self, input=None):
        return b"", b"mount error(113): could not connect"

    def kill(self):
        pass


def _tasks_named(label):
    return [
        t for t in asyncio.all_tasks()
        if t.get_name() == f"music_library.shares.{label}" and not t.done()
    ]


@pytest.fixture
async def library_origins(monkeypatch, tmp_path):
    """The outside world of a real share service and storage manager: udev with
    nothing plugged in, an empty mount root, no Navidrome cred file, one configured share whose NAS
    is offline (milo-mount refuses it), the shares file on tmp_path. Returns a
    builder of a MusicLibrarySource whose dock read is `dock_apps`."""
    monkeypatch.setitem(sys.modules, "pyudev", _Pyudev())
    monkeypatch.setattr(_Observer, "instances", [])
    monkeypatch.setattr(library_module, "NavidromeClient", NoCredFile)
    monkeypatch.setattr(libraries_module, "NavidromeAdminClient", _NoAdminCred)

    async def _milo_mount(*argv, **kwargs):
        return _MountRefused()

    monkeypatch.setattr(storage_module.asyncio, "create_subprocess_exec", _milo_mount)
    (tmp_path / "media").mkdir()
    monkeypatch.setattr(storage_module, "MUSIC_LIBRARY_MOUNT_ROOT", tmp_path / "media")
    shares_file = tmp_path / "music_library.json"
    monkeypatch.setattr(data_module, "MUSIC_LIBRARY_DATA_FILE", shares_file)
    await save_versioned_json(shares_file, {
        "shares": [{
            "id": "nas", "name": "NAS", "type": "smb", "host": "192.0.2.1",
            "path": "music",
        }],
        "known_usb": {},
        "playlist_storages": {},
    }, data_module.MusicLibraryDataService.SCHEMA_VERSION)

    def build(dock_apps):
        settings = Mock(get_setting=AsyncMock(side_effect=dock_apps))
        systemd = Mock(start=AsyncMock(return_value=True), stop=AsyncMock(return_value=True))
        return MusicLibrarySource({}, None, settings, systemd)

    return build


async def _tear_down(src):
    await src.shares.cleanup()
    await src.shutdown()


async def test_a_selection_during_boot_init_does_not_start_the_watchers_twice(
    library_origins,
):
    """The IR remote's MENU listens while the boot still initializes, and a
    selection reaching Music Library runs initialize() a second time
    (`_start_source` does while `is_initialized` is false), under the
    transition timeout. Two inits started a second udev observer nothing ever
    stopped — every hotplug event handled twice for the backend's life — and a
    second scan watcher and liveness probe, which halves the probe's
    hysteresis. The boot init must also outlive the timeout that gives up on
    the second caller."""
    booting = asyncio.Event()
    reads = []

    async def _dock_apps(key):
        # The boot's read is the one held; a later caller's would answer.
        reads.append(key)
        if len(reads) == 1:
            await booting.wait()
        return []

    src = library_origins(_dock_apps)
    boot = asyncio.create_task(src.initialize())
    await settle()
    # The start_timeout giving up on the selection's init (shortened).
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(0.5):
            await src.initialize()
    booting.set()
    try:
        assert await asyncio.wait_for(boot, timeout=5) is True
        await settle()

        assert src.is_initialized
        assert [o.started for o in _Observer.instances] == [True]
        assert len(_tasks_named("scan-watcher")) == 1
        assert len(_tasks_named("share-liveness")) == 1
        assert len(_tasks_named("share-remount")) == 1
    finally:
        await _tear_down(src)


async def test_an_init_that_failed_at_boot_is_run_again_by_the_next_selection(
    library_origins,
):
    """The boot logs a failed init and carries on, and selecting the source is
    what runs it again: sharing the failed run would leave Music Library
    unselectable until the backend restarts."""
    reads = []

    async def _dock_apps(key):
        reads.append(key)
        if len(reads) == 1:
            raise OSError("settings unreadable")
        return []

    src = library_origins(_dock_apps)
    with pytest.raises(OSError):
        await src.initialize()
    try:
        assert await src.initialize() is True
        assert src.is_initialized
    finally:
        await _tear_down(src)
