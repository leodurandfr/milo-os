# backend/sources/spotify/source.py
"""
Spotify Connect via go-librespot.

The session belongs to go-librespot, not to Milō. It opens two ways: a phone
picks the speaker, or Milō plays a context (`play_context`) on the account the
daemon is signed in as. Either way the daemon plays, pauses and ends it, and
the source follows it through `reconcile()`. One thing decides where the
session stands: go-librespot's own GET /status, read once after every burst of
/events. An event is when to look, never what to believe — two writers (the
event and /status) is how the screen said "playing" while the auto-stop counted down a pause. With no session
here, GET /connect/devices is read after it (another device's playback, below);
a burst of `cluster` events alone reads only that, and nothing at all while a
session plays here. The play order
around the track is GET /player/queue, a third read: it is read again when the
daemon's `queue` event says it moved (raised whenever that answer changes), on
a connection, after a read that failed, and whenever the order it holds does
not surround the track /status names — it is never shown around another track.

The account. With `persist_credentials`, the first cast's account is stored in
go-librespot's state.json and signs the daemon back in, with no phone, at every
start and after every session end. Measured on 0.10.3 (2026-10-03):

- The first cast writes state.json atomically, before `active` and before
  /status names the account.
- After a session end (`inactive`, `stopped`), /status answers 204 for about
  0.25 s, then `playback_ready` and a 200 naming the account and no track. At a
  start, the sign-in takes about 0.35 s and says nothing on /events.
- One sign-in after an iPhone's session ended hung for minutes, unreproduced in
  8 tries: stored credentials that have not signed in within SIGNIN_TIMEOUT get
  the daemon restarted once. A /status that still answers 204 after it is a
  refusal, and the account goes; one that does not answer at all learned
  nothing, so the account stays and /status is read again every
  SIGNIN_REREAD_S until it answers.
- With nobody signed in, /player/* answers 204. Signed in, shuffle and repeat
  are taken, but a `play` with no session starts from a fresh state, shuffle
  off (2026-10-04); within a session, shuffle carries over to the next play.

Measured on go-librespot 0.10.0 (2026-09-24, an iPhone), which the phase
follows:

- /status answers 204 when nobody is signed in, 200 otherwise (a 200 with no
  track is a signed-in daemon with no session); between `will_play` and
  `metadata` it reports `buffering` and no track yet.
- A transfer loads the track paused at the phone's position and plays 1.6 s
  later; a skip is 70 ms of loading; a track's end is `not_playing` and a
  paused /status for 250-350 ms before the next one (autoplay never lets a
  context end).
- POST /player/stop ends the session (`inactive`) and the phone lets go: the
  idle timeout's REQUEST_END. A phone picking another output says the same.
- A killed daemon says nothing; its session ends when its process does (the
  base's pidfd watch).

A daemon whose connections went dead. A link change leaves go-librespot's
connections bound to an address the unit no longer has: nothing answers on
them, and nothing resets them until the address comes back. Its services
(spclient: track metadata, connect-state, the library) go through one Go
http.Client, which keeps its HTTP/2 connections and never checks them (no
ReadIdleTimeout; a request that times out leaves its connection in the pool).
The accesspoint, which carries the audio keys, sends no ping of its own: it
answers Spotify's, and checks every 120 s whether its pong-ack deadline (the
last ack, or 120 s past a reconnection) is over 120 s behind — so it gives up
120 to 240 s after the last ack. The dealer pings every 30 s and gives up past
40 s without a pong, within 60 s of the loss (0.10.5's code). Measured
2026-11-05 on 0.10.5: the server's eth0 was cut mid-play while wlan0 kept the
internet; every spclient request kept timing out ("context deadline
exceeded", 13 in 5 min), the next track failed to load, and the session sat
LOADING for good. Measured 2026-11-07, the same cut (a build whose
accesspoint is 0.10.5's): three loads in a row failed on their audio key
("failed retrieving audio key: context deadline exceeded"), a banner per
load, and the session sat LOADING 130 s, until the first load after the
accesspoint gave up (~150 s after the cut); a new one authenticated over
wlan0 70 ms after the old one closed. A load (a track's, or a context's
before it) that times out on a connection the daemon held is therefore
answered by a restart of that run, unless the link is down —
where a new process would not do better, and the session is only asked to
end. The session ends STREAM_LOST and the banner says so until music plays
again.

Another device. go-librespot keeps the account's Connect cluster as Spotify
sends it, and GET /connect/devices lists it: `active_device_id`, the `devices`
(the one `is_self`, each with its name and type) and `now_playing`, the
active device's playback. A `cluster` event carries the same answer at every
change of the cluster — a device joining, a volume moved anywhere, the re-send
of Milō's own pushes — and is, here too, when to look, never what to believe.
Read in go-librespot's code (master 9085364, #428), not measured yet:
the first cluster of a session comes with no event, in the answer to the
daemon's first push, before its `playback_ready`; the route answers 404 until
then and 204 with no session (as a go-librespot without it answers: the two
cannot be told apart). `now_playing` is built whoever is active, so it
outlives the device that played it (with nobody active, the last state,
playing and pinned at its end) and names Milō's own playback as well: only an
active device that is not this one and is listed is shown. It carries no
cover, and its `artist_name` is whatever the sending app put in the track's
metadata, which the official apps leave out (measured 2026-10-05): the artist
and the cover are named by Milō from Spotify's metadata service
(metadata/4/track), once per track and daemon run. Measured 2026-10-05 (an
iPhone and a Mac on the owner's account): an inactive daemon hears every play,
pause, skip, seek and track end there within ~50 ms; the device name is the
app's ("iPhone"); a phone gone to the background or offline leaves the cluster
9-14 s after its last word. `take_over` asks for a transfer to this device
(POST /connect/transfer): the session arrives through `reconcile` like any
phone's transfer, at the same position. go-librespot asks Spotify to
"restore" the playback as it stood, never to resume it, so a paused one lands
paused, and Milō resumes it once, when /status names the track — never on
`active`, which a resume does not survive (go-librespot answers it 200 and
drops it while no stream is loaded). A phone taking the session back is
announced by a `cluster` naming it active, in its own frame: go-librespot then
stops the player, hands the session back and signs in again before it says
`inactive`, and /connect/devices answers 204, then 404, until its first push
is answered. The cluster announced while the session played here is what the
bar shows across that window (HANDOVER_HOLD).

The Jam. go-librespot plays a Spotify Jam but says nothing of it; who is in it
is followed from Spotify itself (jam.py), for the signed-in account, and
published while that Jam plays here. Milō neither starts nor ends one: the
host does, from the Spotify app.

Commands go through POST /player/<cmd>, the take-over through POST
/connect/transfer. routes.py is the browser's: the
library (library.py), its shaping (catalog.py) and the kept profiles
(profiles.py).
"""
import asyncio
from backend.core.models.settings_config import AudioNormalizationConfig, SpotifySettingsConfig
from backend.core.models.ws_events import (
    AudioNormalizationChanged, SourceErrorReason, SpotifyProfilesChanged, SpotifySettingsChanged,
)
import contextlib
import json
import os
import re
import time
import yaml
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple, Union

import aiofiles
import aiohttp
from pydantic import BaseModel

from backend.core import audio_source
from backend.core.audio_source import POSITION_TOLERANCE_MS, BaseAudioSource, Result
from backend.core.models.audio_state import NetworkRequirement
from backend.core.models.audio_wire import (
    PositionAnchor, ResumeView, SpotifyDetails, SpotifyJam, SpotifyJamMember, SpotifyRemote,
)
from backend.core.models.session import (
    Anchor, CommandScope, DaemonSnapshot, EndReason, IdlePolicy, Phase, ResumePolicy, ReroutePolicy,
    Session,
)
from backend.core.models.commands import SetRepeatParams, SetShuffleParams, SkipParams, skip_target
from backend.sources.spotify.catalog import artists_of, history_entry, queue_entry, track_names
from backend.sources.spotify.history import SpotifyHistory
from backend.sources.spotify.jam import JamSession, SpotifyJamFeed
from backend.sources.spotify.library import SpotifyLibrary, SpotifyLibraryError, SpotifyUnavailable
from backend.sources.spotify.models import (
    NextParams, PlayContextParams, PrevParams, SeekParams,
)
from backend.sources.spotify.profiles import SpotifyProfiles
from backend.sources.spotify.websocket import LibrespotWebSocket
from backend.shared.decorators import handle_errors
from backend.shared.persistence import write_bytes_atomically
from backend.shared.journalctl import follow_unit


@dataclass(frozen=True)
class LibrespotStatus:
    """What GET /status said: whose session it is, and where it stands."""
    account: Optional[str]
    track: Optional[Dict[str, Any]]
    paused: bool
    buffering: bool
    context_uri: Optional[str] = None
    context_name: Optional[str] = None
    shuffle: bool = False
    repeat: str = "off"
    device_id: Optional[str] = None
    # The Spotify app's slider, in go-librespot's steps (0..volume_steps).
    volume: Optional[int] = None
    volume_steps: Optional[int] = None


@dataclass(frozen=True)
class MiloVolume:
    """Milō's volume moved (VolumeService's listener): the level to put the
    Spotify app's slider at."""
    level: float


@dataclass(frozen=True)
class AppVolumeSetting:
    """The settings page stored whether the app's slider is one level with
    Milō's volume."""
    allowed: bool


class RemoteNames(NamedTuple):
    """A track playing elsewhere, as Spotify's metadata service names it."""
    title: Optional[str]
    artist: Optional[str]
    album: Optional[str]
    artwork: Optional[str]


NO_NAMES = RemoteNames(None, None, None, None)


@dataclass
class RemotePlayback:
    """What the account plays on the active device when it is another one."""
    device_name: str
    device_type: str
    track_uri: Optional[str]
    title: str
    artist: Optional[str]
    album: Optional[str]
    artwork: Optional[str]
    duration_ms: Optional[int]
    paused: bool
    anchor: Anchor


@dataclass(frozen=True)
class ConnectDevices:
    """What GET /connect/devices said: this device's id, the active one's (""
    with nobody active), the active device's entry ({name, type}; None when
    the list does not hold it) and the cluster's playback (None when it names
    no track)."""
    self_id: Optional[str]
    active_id: str
    active_device: Optional[Dict[str, str]]
    now_playing: Optional[Dict[str, Any]]


def connect_devices(data: Dict[str, Any]) -> ConnectDevices:
    devices = [d for d in data.get("devices") or () if isinstance(d, dict)]
    active = data.get("active_device_id") or ""
    entry = next((d for d in devices if active and d.get("id") == active), None)
    playing = data.get("now_playing")
    return ConnectDevices(
        self_id=next((d.get("id") for d in devices if d.get("is_self")), None),
        active_id=active,
        active_device={"name": entry.get("name") or "", "type": entry.get("type") or ""} if entry else None,
        now_playing=playing if isinstance(playing, dict) else None,
    )


def remote_of(devices: ConnectDevices) -> Optional[Tuple[Dict[str, str], Dict[str, Any]]]:
    """Another device's playback, when there is one: (its entry, its
    now_playing). The active device must be another one, and listed, and its
    playback must name a track; anything else names nothing — nobody active
    over the last state, Milō's own playback, an active id the list lacks."""
    if not devices.active_id or devices.active_id == devices.self_id or devices.active_device is None:
        return None
    playing = devices.now_playing
    if not playing or not (playing.get("track_name") or playing.get("track_uri")):
        return None
    return devices.active_device, playing


# The uris Spotify's metadata service names: a track's (an episode, a local
# file are shown as the cluster names them).
_NAMEABLE_URI = re.compile(r"^spotify:track:[0-9A-Za-z]+$")


def _joined_at(member: Dict[str, Any]) -> int:
    """When a Jam member joined (ms, a string in Spotify's answer); 0 when
    the answer does not say."""
    try:
        return int(member.get("joined_timestamp") or 0)
    except (TypeError, ValueError):
        return 0


def repeat_mode(repeat_context: bool, repeat_track: bool) -> str:
    """The player's one repeat mode from go-librespot's two flags. Repeating
    the track leaves `repeat_context` on (measured), so the track flag wins."""
    if repeat_track:
        return "track"
    return "context" if repeat_context else "off"


def repeat_posts(mode: str) -> List[tuple]:
    """The two /player posts that put go-librespot in `mode`, in order: the
    flag being turned off goes first, so no intermediate state repeats what
    neither the old nor the new mode does."""
    if mode == "track":
        return [("repeat_context", {"repeat_context": True}), ("repeat_track", {"repeat_track": True})]
    return [
        ("repeat_track", {"repeat_track": False}),
        ("repeat_context", {"repeat_context": mode == "context"}),
    ]


@dataclass(frozen=True)
class PlayOrder:
    """What GET /player/queue said: the entries ({uri, uid, provider, track})
    before the current one oldest first, the ones after it nearest first, the
    uri of the current one, and its track — during a load, the track loading,
    which /status does not name yet (null until its metadata is cached).

    A track Spotify relinks to a market alternative is named by the uri its
    context lists here, in /status and in a listing alike (go-librespot 0.10.7,
    measured 2026-11-19 on "Like This" in Liked Songs), so one uri compares."""
    current: Optional[str] = None
    prev_tracks: Tuple[Dict[str, Any], ...] = ()
    next_tracks: Tuple[Dict[str, Any], ...] = ()
    track: Optional[Dict[str, Any]] = None

    def surrounds(self, uri: Optional[str]) -> bool:
        return uri is not None and uri == self.current

    def context_neighbors(self) -> Tuple[Optional[str], Optional[str]]:
        """The nearest track before and after the current one that its
        context lists — the ones `skip_to_uri` finds in it again once the
        daemon has exited. The user's queue does not outlive the daemon, and
        an autoplay track belongs to no context."""
        def nearest(entries) -> Optional[str]:
            return next(
                (item.get("uri") for item in entries if item.get("provider") == "context" and item.get("uri")),
                None,
            )
        return nearest(reversed(self.prev_tracks)), nearest(self.next_tracks)


def play_order(data: Dict[str, Any]) -> PlayOrder:
    current = data.get("track") if isinstance(data.get("track"), dict) else {}
    track = current.get("track") if isinstance(current.get("track"), dict) else {}

    def entries(key: str) -> Tuple[Dict[str, Any], ...]:
        return tuple(item for item in data.get(key) or () if isinstance(item, dict))

    return PlayOrder(
        current=current.get("uri") or track.get("uri") or None,
        prev_tracks=entries("prev_tracks"),
        next_tracks=entries("next_tracks"),
        track=track or None,
    )


class _Unreadable:
    """go-librespot could not be read: nothing was learned."""


UNREADABLE = _Unreadable()


class _NoCluster:
    """GET /connect/devices answered 204 (no session) or 404 (no cluster yet,
    or a go-librespot without the route: the same answer)."""


NO_CLUSTER = _NoCluster()

# The login5 statuses go-librespot retries: an outage or a rate limit.
LOGIN5_UNAVAILABLE = re.compile(r"login5 returned HTTP (5\d\d|429)\b")


def login_failure(line: str) -> Optional[str]:
    """Why Spotify refused a login, read off go-librespot's error chain.

    The chain carries the accesspoint's `ErrorCode` name and login5's
    `LoginError` name verbatim. A login5 error page (measured 2026-09-29: a
    503 "no healthy upstream") is Spotify down, not a refusal: go-librespot
    names its status (`login5 returned HTTP 503: …`) and retries 5xx and 429;
    another 4xx fails at once and says nothing about why. login5's transport
    error wraps the unit's own network failure (`failed requesting login5:
    Post "…": dial tcp …: connect: network is unreachable`), so that cause is
    read before the envelope. Wording is go-librespot 0.10.3's — re-read it
    on every bump.
    """
    if "PremiumAccountRequired" in line:
        return SourceErrorReason.PREMIUM_REQUIRED
    if any(m in line for m in (
        "BadCredentials", "CouldNotValidateCredentials", "login5: INVALID_CREDENTIALS",
    )):
        return SourceErrorReason.CREDENTIALS_REFUSED
    # Milō's own network down: it outranks the login5 envelope that wraps it
    if any(m in line for m in (
        "network is unreachable", "network is down", "no route to host", "no such host",
    )):
        return SourceErrorReason.SERVICE_UNREACHABLE
    if LOGIN5_UNAVAILABLE.search(line) or any(m in line for m in (
        "failed requesting login5:", "failed reading login5 response",
        "login5: TRY_AGAIN_LATER", "TryAnotherAP",
    )):
        return SourceErrorReason.PROVIDER_UNAVAILABLE
    if any(m in line for m in ("dial tcp", "i/o timeout")):
        return SourceErrorReason.SERVICE_UNREACHABLE  # Milō's own network, not a refusal
    return None


def timed_out_unanswered(line: str) -> bool:
    """Whether a go-librespot error chain is a request nobody answered in
    time on a connection the daemon held: a spclient request (the context's
    deadline, or http.Client's own timeout), or an audio key waited for on
    the accesspoint (15 s).

    What a connection held from before a link change says: it does not fail,
    it goes unanswered, for minutes (module docstring). A key request written
    just before the accesspoint replaced its connection on its own times out
    the same way on a live accesspoint, and is answered by a restart too:
    never measured, and its load fails either way. A slow CDN chunk is not
    read as one: go-librespot retries its download (three times, 1 s apart),
    and it was never measured dead; nor is a key wait its caller cancelled (a
    newer load). Read after login_failure, which claims the chains that name
    a cause (a connection that could not open, `dial tcp …`; a login5 outage
    that ran out of retries). Wording is go-librespot 0.10.5's (spclient.go
    wraps every transport error as "spclient request failed: %w"; player.go
    wraps the key's as "failed retrieving audio key: %w" over
    KeyProvider.Request's bare context error, which a build that retries the
    key first wraps once more; Go 1.25's net/http) — re-read it on every bump.
    """
    _, key, key_error = line.partition("failed retrieving audio key: ")
    if key and "context deadline exceeded" in key_error:
        return True
    return "spclient request failed" in line and (
        "context deadline exceeded" in line or "Client.Timeout exceeded" in line
    )


# The loads that stop at the context, before any track: a play command, a
# cast or a transfer whose context could not be resolved. go-librespot 0.10.5
# logs each twice, the loader's "failed <job>" and the caller's line; the
# track loads after them say "failed loading current track" instead.
CONTEXT_LOAD_FAILURES = (
    'msg="failed resolve ', 'msg="failed transfer ', "failed loading context",
)


# Refusals of the account itself: the accesspoint retries them, and each retry
# is not an outage of the accesspoint.
ACCOUNT_REFUSALS = (SourceErrorReason.PREMIUM_REQUIRED, SourceErrorReason.CREDENTIALS_REFUSED)
LOGIN_FAILURES = ACCOUNT_REFUSALS + (
    SourceErrorReason.PROVIDER_UNAVAILABLE, SourceErrorReason.CONNECTION_REFUSED,
)


@dataclass(eq=False)
class SpotifySession(Session):
    """One Connect session: the track on screen (its playhead is the
    session's anchor) and the context it plays from."""
    track: Dict[str, Any] = field(default_factory=dict)
    # The entry playing, by the uri /status, the play order and its context's
    # listing all name it by.
    uri: Optional[str] = None
    context_uri: Optional[str] = None
    context_name: Optional[str] = None
    album_uri: Optional[str] = None
    artists: List[Dict[str, Optional[str]]] = field(default_factory=list)
    # The play order around the track (queue_entry), and the track's place in it.
    queue: List[Dict[str, Any]] = field(default_factory=list)
    queue_index: Optional[int] = None
    # The context's tracks on either side of it (context_neighbors), once a
    # play order that surrounds the track was read.
    order_read: bool = False
    prev_uri: Optional[str] = None
    next_uri: Optional[str] = None


@dataclass(frozen=True)
class SpotifyResume:
    """What a session leaves behind (the resume point's content): enough to
    draw the track and to play it again, from its context, on the account
    that played it. Not the play order: go-librespot rebuilds it from the
    context, and the user's own queue does not survive the daemon's exit —
    only the context's tracks on either side, which `prev`/`next` play, and
    the shuffle and repeat it played in, put back once it plays again."""
    account: Optional[str]
    track: Dict[str, Any]
    uri: Optional[str]
    context_uri: Optional[str]
    context_name: Optional[str]
    album_uri: Optional[str]
    artists: List[Dict[str, Optional[str]]]
    order_read: bool = False
    prev_uri: Optional[str] = None
    next_uri: Optional[str] = None
    shuffle: bool = False
    repeat: str = "off"

    def wraps(self) -> bool:
        """Whether `next` goes back to the context's first track: go-librespot
        lists nothing past a context's last one, repeat or not."""
        return (
            self.order_read and self.next_uri is None
            and self.repeat == "context" and self.context_uri is not None
        )


@dataclass
class PendingModes:
    """A play from the resume point owes the session it starts the point's
    shuffle and repeat as they stand once its track has loaded (a toggle
    pressed while it loads sets the point: no session is open yet) —
    until `until` (wall time), and each only until the session's own toggle
    sets it."""
    played: str
    until: float
    shuffle_owed: bool = True
    repeat_owed: bool = True


class SpotifySource(BaseAudioSource):
    """
    Spotify audio source using go-librespot.

    Family C (active player): controlled from Milō's UI and browsed there.
    Commands flow through the generic `/api/audio/control/spotify` endpoint;
    routes.py serves the browser. Extends BaseAudioSource.
    """

    NETWORK_REQUIREMENT = NetworkRequirement.INTERNET

    IDLE_POLICY = IdlePolicy.REQUEST_END
    # go-librespot reopens its output in place (POST /player/output): a
    # multiroom toggle moves the writer and keeps the session.
    REROUTE = ReroutePolicy.KEEP_SESSION
    # Leaving Spotify stops go-librespot, which keeps nothing across its exit:
    # what played is kept here, and `resume` plays it again (_resume_from_point).
    # Every end Milō or the daemon's process causes keeps it the same way — a
    # long pause (REQUEST_END), a restart for a setting or a profile (USER_STOP;
    # another account's point is kept but not offered, see _resumable), a
    # reroute that had to stop the daemon.
    RESUME_POLICY = ResumePolicy(
        capture_on=frozenset({
            EndReason.SOURCE_SWITCH, EndReason.IDLE_TIMEOUT, EndReason.USER_STOP,
            EndReason.REROUTE, EndReason.DAEMON_DIED, EndReason.STREAM_LOST,
            EndReason.LOAD_FAILED,
        }),
        # The sender let go: a phone took the session back or picked another
        # output, and what plays is there now (the bar shows it as another
        # device's). EOF and STORAGE_GONE cannot happen (autoplay never lets a
        # context end).
        forget_on=frozenset({EndReason.SENDER_LEFT, EndReason.EOF, EndReason.STORAGE_GONE}),
    )
    SESSION_DAEMON = True

    # The six go-librespot config keys Milō owns: crossfade_duration and
    # normalisation_disabled (from settings), external_volume, credentials,
    # metadata and search (constant, MANAGED_CONSTANT_CONFIG below).
    # Every other key in config.yml (device_name, zeroconf_backend, server) is
    # written once by provisioning/go-librespot.sh and never touched here.
    #
    # Deliberately NOT owned: flac_enabled. go-librespot 0.8.0 fixed the FLAC
    # decoder (it normalised samples by 2^bps instead of 2^(bps-1), so lossless
    # played 6 dB too quiet), but the released binaries still refuse to boot
    # with the flag on — "fatal: FLAC playback requires a PlapPlay
    # implementation" (measured on the unit, 2026-08-03). It is a fatal
    # misconfiguration, not an inert flag: enabling it costs Spotify entirely.
    CROSSFADE_SETTINGS_KEY = "spotify.crossfade_duration"
    # Whether go-librespot evens out the loudness from one track to the next
    # (Spotify's track gain), the Spotify switch of Settings › Audio playback's
    # normalization. Written as config.yml's `normalisation_disabled`, its
    # negation: go-librespot 0.10.7 declares it false by default and passes
    # `NormalisationEnabled: !NormalisationDisabled` to its player once, at
    # the daemon's start — so, like the crossfade, it takes a restart.
    # Album gain and pregain are left at upstream's defaults, never written.
    NORMALIZATION_SETTINGS_KEY = "audio.normalization.spotify"
    NORMALIZATION_CONFIG_KEY = "normalisation_disabled"
    # Whether the Spotify app's slider and Milō's volume are one level, as an
    # AirPlay sender's are: the slider moves Milō's volume, and Milō's volume —
    # whoever moved it — moves the slider. go-librespot never scales the
    # samples either way (external_volume, below): CamillaDSP stays the only
    # attenuation (invariant 7). Off, the slider moves nothing. Read at each
    # start and on each settings write, so it applies without a restart.
    APP_VOLUME_SETTINGS_KEY = "spotify.allow_app_volume"
    # go-librespot's own default; /status says the daemon's.
    DEFAULT_VOLUME_STEPS = 100
    # How long after Milō put the slider somewhere a move the daemon reports
    # waits before it is followed: it is read again once the window has
    # passed. Milō's own push written back is not held but dropped at once:
    # go-librespot reports once, 100 ms after the last change, the position
    # it stands at then — after a knob turn, the last push (`_volume_sent`).
    VOLUME_ECHO_S = 1.0
    # Two levels this close are the same position on either slider.
    VOLUME_EPSILON = 0.005
    # persist_credentials: the first cast's account is kept in state.json and
    # signs the daemon back in at every start and after every session end, so
    # Milō can browse and play with no phone. metadata: the cache behind
    # /context/tracks; max_tracks bounds a listing, sized on the owner's 1159
    # Liked Songs (measured 2026-10-03: 3000 cost 17 MB of RSS, `length`
    # never shows what was cut off).
    # external_volume: the samples stay at unity, whatever the app's slider.
    # search: the browser's catalog search, /search/{tracks,...} and
    # /search/suggestions over Spotify's pathfinder; a daemon built without it
    # ignores the key and answers those paths 404.
    MANAGED_CONSTANT_CONFIG = {
        "external_volume": True,
        "credentials": {"type": "zeroconf", "zeroconf": {"persist_credentials": True}},
        "metadata": {"enabled": True, "max_tracks": 1500},
        "search": {"enabled": True},
    }
    # go-librespot's own state, beside config.yml: the stored credentials.
    STATE_FILE = "state.json"
    # How long stored credentials may take to sign the daemon in before it is
    # restarted, once. Measured: 0.35 s at start, 0.4 s after a session end;
    # one sign-in after an iPhone's session ended hung for minutes, unreproduced.
    SIGNIN_TIMEOUT = 10.0
    # How often /status is read again once the sign-in watch gave up on a
    # daemon that never answered: a stored sign-in says nothing on /events.
    SIGNIN_REREAD_S = 30.0

    # Neutral sink the output is parked on while a multiroom reroute reconciles
    # snapcast. ALSA's `null` discards samples as fast as they are written, so
    # playback MUST be paused before switching to it: measured on the unit
    # (2026-08-03), an unpaused switch ran a track from 1'10" to its end and
    # into the next one in about two seconds.
    RELEASE_DEVICE = "null"

    # How long to wait before re-reading /status after a failed read. Short
    # enough that a transient blip doesn't leave a visibly stale screen, long
    # enough to clear a daemon restart's unreachable window.
    STATUS_RETRY_DELAY = 2.0

    # How long the bar keeps what plays elsewhere while nothing names it, by
    # what started the hold. The values were measured 2026-10-05 (go-librespot
    # 0.10.3 with the remote fork) and are carried over until they are
    # measured again on #428's API:
    # - a take-over asked here: the daemon goes active at once, the cluster
    #   names it, and the session opens ~0.25 s later at its first track;
    # - a session arriving, its track not loaded yet (~0.2 s of buffering);
    # - a phone taking the session over: 204 for ~0.3 s while the daemon signs
    #   in again, the `cluster` event that announced the phone the one record
    #   of it meanwhile.
    # Past it the wire follows /connect/devices again.
    TAKE_OVER_HOLD = 10.0
    ARRIVAL_HOLD = 5.0
    HANDOVER_HOLD = 3.0
    # How long Spotify is given to name a track playing elsewhere (the
    # internet session's own bound); past it, it is shown without its artist
    # and cover. What it answered is kept for the daemon run, this many tracks.
    TRACK_NAMING_TIMEOUT = 5.0
    TRACK_NAMING_RETRY = 30.0
    REMOTE_NAMES_KEPT = 64

    # POST /connect/transfer answers once Spotify has, and go-librespot gives
    # it 15 s: waited past that, the give-up is always the daemon's, and a
    # transfer Milō stopped waiting for never lands unexpected.
    TRANSFER_TIMEOUT = 16.0

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
        state_machine=None,
        settings_service=None,
        systemd_manager=None
    ):
        super().__init__(
            source_id="spotify",
            service_name="milo-spotify.service",
            state_machine=state_machine,
            systemd_manager=systemd_manager,
            settings_service=settings_service,
            config=config
        )

        self._config_path = os.path.expanduser(self._config.get("config_path", ""))

        # API endpoints (loaded from config file)
        self._api_url: Optional[str] = None
        self._ws_url: Optional[str] = None

        self._http: Optional[aiohttp.ClientSession] = None
        self._ws_client: Optional[LibrespotWebSocket] = None
        # The daemon did not answer at start: a banner stands until /events connects.
        self._unanswered = False

        # Multiroom reroute: whether the release went through /player/output
        # (session kept) or fell back to a full stop, and what to restore.
        self._soft_reroute = False
        self._reroute_was_playing = False

        # Log monitor for error detection
        self._log_monitor_task: Optional[asyncio.Task] = None
        # Moves at each stop of the monitor: a line posted by the monitor of an
        # earlier generation is handled after the stop that ended it.
        self._log_generation = 0
        self._connection_error_count = 0
        self._last_error_time = 0.0
        # The banner standing, and the last refused login: the Spotify app
        # retries a refused Connect every ~3 s for a minute, one banner for all.
        self._standing_reason: Optional[str] = None
        self._last_login_failure: Optional[tuple] = None

        # The account the daemon is signed in as (or about to be), and the
        # player state that outlives a session: what details publish.
        self._account: Optional[str] = None
        # The account whose credentials state.json holds. With
        # persist_credentials the signed-in account is always the stored one
        # (a cast writes the file before /status names it, measured), so it is
        # read from the file once per start and followed from /status after.
        self._persisted: Optional[str] = None
        # The daemon runs (InvocationIDs) whose stored credentials are no
        # longer state.json's: a refusal one of them logged names nobody now.
        # Kept across a source stop, since journald hands a line on late.
        self._replaced_runs: Set[str] = set()
        # The daemon runs already restarted because a track load went
        # unanswered: a late line from one of them restarts nothing.
        self._recovered_runs: Set[str] = set()
        # The crossfade and the normalization config.yml carries (None:
        # unknown), and the ones the running daemon read at its start (None:
        # no daemon this source started). They differ while a value saved
        # without "restart to apply" waits for the next start.
        self._config_crossfade: Optional[int] = None
        self._crossfade_applied: Optional[int] = None
        self._config_normalization: Optional[bool] = None
        self._normalization_applied: Optional[bool] = None
        self._signing_in = False
        self._signin_restarted = False
        self._shuffle = False
        self._repeat = "off"
        self._modes_to_restore: Optional[PendingModes] = None
        # When `_arriving` last turned on (wall time).
        self._arriving_since = 0.0
        self._remote: Optional[RemotePlayback] = None
        # Until when the remote is kept while nothing names it (0: no hold
        # since the last release) — see TAKE_OVER_HOLD.
        self._remote_held_until = 0.0
        # The last /status said a session is arriving: buffering, no track.
        self._arriving = False
        # The one retry after a failed /connect/devices read is spent.
        self._devices_retried = False
        # What Spotify named of the tracks played elsewhere ((artist, artwork),
        # a failure as (None, None)) and the lookups in flight. Both belong to
        # the run: a stop cancels the lookups and voids their answers.
        self._remote_names: "OrderedDict[str, RemoteNames]" = OrderedDict()
        self._naming: Set[str] = set()
        # Tracks Spotify could not name for a reason that may pass (a 429, an
        # outage, a sign-in, a timeout): asked again from this time on.
        self._naming_retry_at: Dict[str, float] = {}
        # The last `cluster` heard while the session here plays, with that
        # session: the `inactive` it causes comes in a later frame.
        self._announced_here: Optional[Tuple[Session, Dict[str, Any]]] = None
        # Until when a session landing here is the one take_over asked for
        # (0: none asked): it is resumed once if it lands paused.
        self._take_over_until = 0.0
        # The play order around the track, as GET /player/queue last listed it;
        # stale once the daemon said it moved or a read of it failed, until it
        # is read again. A daemon without the route (stock 0.10.3) is not asked.
        self._order = PlayOrder()
        self._order_stale = True
        self._order_route = True
        self._order_retried = False     # the one retry after a failed read is spent
        # A track this player started, for the history: go-librespot's
        # `metadata` comes once per track it loads and carries it, and the
        # `playing` after it (a resume when it loaded paused, as a transfer
        # does) is its start. The entry is made from those two events alone —
        # /status may already name the next track — and waits here for a
        # /status read to confirm the account to list it under (a first cast,
        # or a guest's, names it there). Every start waits: two skips in one
        # burst are two plays.
        self._loaded_track: Optional[Dict[str, Any]] = None
        self._pending_starts: List[Dict[str, Any]] = []

        # The browser's two services. Profiles only where a path is given
        # (dependencies.py): a source built without one keeps no account.
        self._library = SpotifyLibrary()
        profiles_path = self._config.get("profiles_path")
        self._profiles = SpotifyProfiles(Path(profiles_path)) if profiles_path else None
        # Accounts whose credentials were already kept in this daemon run.
        self._harvested: set = set()
        history_path = self._config.get("history_path")
        self._history = SpotifyHistory(Path(history_path)) if history_path else None

        # The Jam, followed only where dependencies.py asks (it reaches
        # Spotify on the internet): the feed of the signed-in account, what
        # its last word puts on the wire, and go-librespot's own device id,
        # which a Jam playing here names as its host.
        self._follows_jam = bool(self._config.get("follow_jam"))
        self._jam_feed: Optional[SpotifyJamFeed] = None
        self._jam_account: Optional[str] = None
        self._jam: Optional[SpotifyJam] = None
        self._device_id: Optional[str] = None

        # The Spotify app's slider, while it is one level with Milō's volume
        # (APP_VOLUME_SETTINGS_KEY).
        self._volume_service = None
        self._app_volume = False
        self._reset_volume_mirror()

    def _reset_volume_mirror(self) -> None:
        """What this run of the daemon said of the slider: its steps, the
        position /status last reported, and the one Milō last put it at (when)."""
        self._volume_steps = self.DEFAULT_VOLUME_STEPS
        self._volume_seen: Optional[int] = None
        self._volume_sent: Optional[int] = None
        self._volume_sent_at = 0.0
        # The level the house landed on when it followed the phone.
        self._volume_landed: Optional[float] = None

    def set_volume_service(self, volume_service) -> None:
        """The volume the Spotify app's slider and Milō's share (dependencies.py)."""
        self._volume_service = volume_service
        volume_service.add_state_listener(self.on_volume_changed)

    def on_volume_changed(self, level: float, muted: bool) -> None:
        """VolumeService's listener: runs outside the actor, so it posts. A
        mute is not shown: the slider has none, and putting it at 0 would make
        the next move of it on the phone start from silence."""
        if self._app_volume and self._http is not None:
            self._post_feed(MiloVolume(level))

    @property
    def library(self) -> SpotifyLibrary:
        return self._library

    @property
    def profiles(self) -> Optional[SpotifyProfiles]:
        return self._profiles

    @property
    def history(self) -> Optional[SpotifyHistory]:
        return self._history

    @property
    def account(self) -> Optional[str]:
        """The account go-librespot is signed in as, or about to be."""
        return self._account

    @property
    def crossfade_applied_duration(self) -> Optional[int]:
        """The crossfade (ms) the running daemon read at its start, or None
        when this source has not started one. The settings page offers
        "restart to apply" while the stored crossfade differs from it.

        A start Milō did not ask for — systemd's Restart= after a crash — reads
        config.yml too and is not seen here: the value then lags the daemon's,
        and the page offers a restart that changes nothing, never the reverse.
        """
        return self._crossfade_applied

    @property
    def normalization_applied(self) -> Optional[bool]:
        """Whether the running daemon evens out the loudness, as it read it at
        its start, or None when this source has not started one. Settings ›
        Audio playback offers "restart to apply" while the stored switch
        differs from it — with the same lag as `crossfade_applied_duration`
        after a start Milō did not ask for."""
        return self._normalization_applied

    async def initialize(self) -> bool:
        """Load the profiles and the history. An unreadable file of either is
        set aside and starts empty, and never keeps the source from starting."""
        if self._profiles is not None:
            await self._profiles.initialize()
        if self._history is not None:
            await self._history.initialize()
        return await super().initialize()

    async def _do_start(self) -> bool:
        """Start go-librespot service and WebSocket."""
        try:
            # 1. Load config (sets _api_url / _ws_url)
            if not await self._load_config():
                return False

            # 1b. Push Milō-owned keys into config.yml BEFORE the daemon reads
            # it — go-librespot parses its config once, at process start.
            await self._apply_managed_config()
            self._app_volume = await self._get_allow_app_volume()

            # 1c. Stored credentials sign the daemon in on its own, with no
            # event to say so: the account is known from them until /status
            # confirms it.
            self._persisted = self._account = await self._stored_account()
            if self._account is not None:
                self._begin_signin()

            # 2. Start the service (readiness is polled below, not slept on)
            if not await self._start_service():
                return False

            # 3. HTTP session. Bounded per-request timeout so an unresponsive
            # daemon can't block /player/stop or the startup poll. aiohttp applies
            # it to the /events upgrade request only, never to the socket after
            # it, so the long-lived stream is unaffected.
            self._http = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=3.0)
            )
            self._library.open(self._api_url)

            # 4. Wait until the daemon's API is reachable before connecting.
            # Not fatal — the WS loop reconnects on its own — but the source is
            # about to report itself started over a daemon that never answered,
            # and a phone then finds no Milō: said in the journal and on screen
            # (`source.*` loggers never reach the banner), until /events
            # connects. _wait_for_playback_ready only warns.
            if not await self._wait_for_playback_ready():
                self._logger.error(
                    "go-librespot never answered; starting anyway — playback may not work"
                )
                self.broadcast_error(SourceErrorReason.SERVICE_UNREACHABLE)
                self._unanswered = True

            # 5. /events: every (re)connection and every event is posted.
            await self._start_websocket()

            # 6. Start log monitor for error detection
            self._start_log_monitor()

            self._publish()
            return True

        except Exception as e:
            self._logger.error(f"Start failed: {e}")
            await self._cleanup()
            return False

    async def _do_stop(self) -> bool:
        """End the session, stop Spotify gracefully, then stop the service.

        POST /player/stop first to disconnect the Connect session and release
        the ALSA Loopback in-process, so the next source can grab it without
        waiting; then cleanup and `systemctl stop`. go-librespot exits gracefully
        on SIGTERM (0.8.0: 3.8ms on a live playing session, measured on the Pi
        2026-08-03), with TimeoutStopSec=5 as a backstop.

        A /player/stop failure must NOT block the service stop — log + continue.

        The library closes first: /player/stop ends go-librespot's session, which
        cancels the browser reads still in flight and answers each with a 500, a
        refusal logged at warning. Closed first, the reads are cut on Milō's side
        and end as SpotifyStopped, at info (measured 2026-11-30 16:47:54: four
        `GET /library/artists answered 500` and one `POST /token` for a home
        loading 0.4 s after Spotify was selected). /player/stop goes through
        `self._http`, not the library's session.
        """
        await self.end_session(EndReason.SOURCE_SWITCH)
        await self._library.close()
        result = await self._send_api_command("stop")
        if not result.get("success"):
            self._logger.warning(
                f"/player/stop failed before service stop: {result.get('error')}"
            )

        await self._cleanup()
        return await self._stop_service()

    async def _start_service(self, service_name: str = None) -> bool:
        """Every start of go-librespot reads config.yml: the crossfade and the
        normalization it carries are the ones playing from now on."""
        started = await super()._start_service(service_name)
        if started:
            await self._applied_are(self._config_crossfade, self._config_normalization)
        return started

    async def _restart_service(self, service_name: str = None) -> bool:
        restarted = await super()._restart_service(service_name)
        if restarted:
            await self._applied_are(self._config_crossfade, self._config_normalization)
        return restarted

    async def _stop_service(self, service_name: str = None) -> bool:
        stopped = await super()._stop_service(service_name)
        if stopped:
            await self._applied_are(None, None)
        return stopped

    async def _applied_are(self, crossfade: Optional[int], normalization: Optional[bool]) -> None:
        """Record the crossfade and the normalization the daemon plays with,
        and tell the settings pages when one moved: nothing else says a start
        made a saved value audible."""
        crossfade_moved = crossfade != self._crossfade_applied
        normalization_moved = normalization != self._normalization_applied
        self._crossfade_applied = crossfade
        self._normalization_applied = normalization
        if not self.state_machine:
            return
        if crossfade_moved:
            await self.state_machine.broadcast(SpotifySettingsChanged(config=SpotifySettingsConfig(
                crossfade_duration=await self._get_crossfade_duration(),
                allow_app_volume=await self._get_allow_app_volume(),
                crossfade_applied_duration=crossfade,
            )))
        if normalization_moved and self._settings_service:
            stored = await self._settings_service.get_setting("audio.normalization")
            if isinstance(stored, dict):
                await self.state_machine.broadcast(AudioNormalizationChanged(
                    config=AudioNormalizationConfig(**stored, spotify_applied=normalization),
                ))

    async def _request_end(self, session: Session) -> bool:
        """REQUEST_END: POST /player/stop. The `inactive` that follows (3 ms,
        measured) ends the session through reconcile()."""
        result = await self._send_api_command("stop")
        if not result.get("success"):
            self._logger.warning(f"Asking go-librespot to end the session failed: {result.get('error')}")
        return bool(result.get("success"))

    # === Multiroom reroute ===

    async def _do_release(self) -> bool:
        """Free the ALSA device for a MILO_MODE change, keeping the session.

        go-librespot 0.8.0 reopens its output in place via POST /player/output,
        preserving the Connect session, track, position and volume — so a
        multiroom toggle no longer has to bounce the daemon and send the phone
        looking for the speaker again.

        Pause first, and wait for the daemon to confirm it: RELEASE_DEVICE does
        not rate-limit, so an unpaused switch races through the rest of the
        track. Any step that does not answer falls back to a full stop: a
        source still holding the loopback would block snapclient, which is the
        one outcome worse than a dropped session.

        The pause's own `paused` event waits in the mailbox the reroute holds,
        and is read against /status after the reacquire's resume (it used
        to publish "paused" over the reroute and arm the auto-stop).
        """
        self._soft_reroute = False
        self._reroute_was_playing = False

        if not self._http or not self._api_url:
            return await self._release_by_stopping()

        # Ground truth before pausing rather than the session's phase: a stale
        # phase (a WS that dropped mid-playback) would skip the pause and hand
        # a live stream to a sink that does not rate-limit.
        status = await self._read_status()
        if status is UNREADABLE:
            self._logger.warning("Reroute: daemon unreachable, falling back to a full stop")
            return await self._release_by_stopping()

        self._reroute_was_playing = status is not None and not status.paused

        if self._reroute_was_playing and not await self._pause_and_confirm():
            self._logger.warning("Reroute: pause unconfirmed, falling back to a full stop")
            return await self._release_by_stopping()

        result = await self._send_api_command("output", {"device": self.RELEASE_DEVICE})
        if not result.get("success"):
            self._logger.warning(
                f"Reroute: releasing the output failed ({result.get('error')}), "
                "falling back to a full stop"
            )
            return await self._release_by_stopping()

        self._soft_reroute = True
        self._logger.info("Reroute: output parked, Connect session kept")
        return True

    async def _release_by_stopping(self) -> bool:
        await self.end_session(EndReason.REROUTE)
        return await self._run_stop()

    async def _do_acquire(self) -> bool:
        """Reopen the output on the device the new MILO_MODE selects.

        The device name is explicit rather than the `milo_spotify` alias: that
        alias resolves MILO_MODE from the daemon's own environment, frozen when
        it started, so with no restart it would still name the old mode — which
        is also why a reopen that fails restarts the daemon: a start is a
        no-op on a unit already running, and the daemon would go on writing to
        `null`, every later session silent.

        The reroute left the source in STARTING and nothing else clears it
        without the usual start(), hence the unconditional publish.
        """
        if not self._soft_reroute:
            return await super()._do_acquire()

        self._soft_reroute = False
        device = self._output_device_for_mode()

        result = await self._send_api_command("output", {"device": device})
        if not result.get("success"):
            self._logger.warning(
                f"Reroute: reopening on {device} failed ({result.get('error')}), "
                "restarting go-librespot"
            )
            await self.end_session(EndReason.REROUTE)
            await self._do_stop()
            return await self._run_start()

        resumed = False
        if self._reroute_was_playing:
            answer = await self._send_api_command("resume")
            resumed = bool(answer.get("success"))
            if not resumed:
                self._logger.warning(f"Reroute: resume failed: {answer.get('error')}")

        # After a resume the session keeps the phase it had: /status lags the
        # command (why the release confirms its pause), and read now it could
        # still say paused. The `playing` it answers with is read in turn.
        if not resumed:
            status = await self._read_status()
            if status is not UNREADABLE:
                await self._apply_status(status)
        self._publish()
        self._logger.info(f"Reroute: output reopened on {device}")
        return True

    @staticmethod
    def _output_device_for_mode() -> str:
        """ALSA device for the current routing mode.

        RoutingEnv.regenerate() sets MILO_MODE in this process before the
        re-acquire step runs, so the backend's own environment is the live
        value. Default mirrors asound.conf's own fallback.
        """
        return f"milo_spotify_{os.environ.get('MILO_MODE', 'direct')}"

    async def _pause_and_confirm(self, timeout: float = 2.0, interval: float = 0.05) -> bool:
        """Pause playback and wait until go-librespot reports it paused.

        The command returns before the player has actually stopped pulling
        samples; only /status says when it has.
        """
        if not (await self._send_api_command("pause")).get("success"):
            return False

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = await self._read_status()
            if status is UNREADABLE:
                return False
            if status is None or status.paused:
                return True
            await asyncio.sleep(interval)

        return False


    COMMANDS = {
        "pause": None,
        "resume": None,
        # Toggle: the hardware click dispatcher has no reliable is_playing
        # snapshot at press time, so go-librespot resolves the edge.
        "playpause": None,
        "seek": SeekParams,
        "skip": SkipParams,
        "next": NextParams,
        "prev": PrevParams,
        "play_context": PlayContextParams,
        "set_shuffle": SetShuffleParams,
        "set_repeat": SetRepeatParams,
        # Bring here what the account plays on another device.
        "take_over": None,
    }
    COMMAND_SCOPES = {
        **{name: CommandScope.SESSION for name in COMMANDS},
        # With no session, both play the resume point again, the steps play
        # its neighbors, and a seek or a mode changes it.
        "resume": CommandScope.RESUME,
        "playpause": CommandScope.RESUME,
        "seek": CommandScope.RESUME,
        "next": CommandScope.RESUME,
        "prev": CommandScope.RESUME,
        "set_shuffle": CommandScope.RESUME,
        "set_repeat": CommandScope.RESUME,
        "play_context": CommandScope.CONTENT,
        "take_over": CommandScope.CONTENT,
    }

    async def _handle_command(self, cmd: str, params: Optional[BaseModel]) -> Dict[str, Any]:
        """Handle Spotify-specific commands."""
        if self._session is None and cmd in ("seek", "next", "prev", "set_shuffle", "set_repeat"):
            return await self._step_from_point(cmd, params)

        if cmd == "seek":
            refusal = self._past_the_end(int(params.position_ms), self._session.track)
            return refusal or await self._seek_to(int(params.position_ms))

        if cmd == "skip":
            return await self._handle_skip(params)

        if cmd in ("resume", "playpause") and self._session is None:
            return await self._resume_from_point()

        if cmd in ["pause", "resume", "playpause"]:
            return await self._send_api_command(cmd)

        if cmd == "next":
            return await self._send_api_command(cmd, {"uri": params.uri} if params.uri else {})

        if cmd == "prev":
            return await self._send_api_command(cmd, {} if params.allow_seeking else {"allow_seeking": False})

        if cmd == "play_context":
            return await self._play_context(params)

        if cmd == "take_over":
            return await self._take_over()

        if cmd == "set_shuffle":
            if self._modes_to_restore is not None:
                self._modes_to_restore.shuffle_owed = False
            return await self._send_api_command("shuffle_context", {"shuffle_context": params.shuffle})

        if cmd == "set_repeat":
            if self._modes_to_restore is not None:
                self._modes_to_restore.repeat_owed = False
            for command, payload in repeat_posts(params.mode):
                result = await self._send_api_command(command, payload)
                if not result.get("success"):
                    return result
            return result

        return self.error_response(f"Unhandled command: {cmd}")

    # Why POST /connect/transfer did not bring the session here, by its answer.
    TRANSFER_REFUSALS = {
        204: "Spotify is not signed in",
        404: "Spotify does not list this device",
        502: "Spotify refused the transfer",
    }

    async def _take_over(self) -> Dict[str, Any]:
        """Ask Spotify to move what plays on the other device here. The bar
        keeps it up meanwhile (TAKE_OVER_HOLD); the session is the daemon's
        when it lands, and resumed once if it lands paused (_resume_taken_over)."""
        if self._remote is None:
            return self.error_response("Nothing plays on another device")
        if self._device_id is None:
            return self.error_response("Spotify has not named this device yet")
        if audio_source.wall_time() < self._take_over_until or self._arriving:
            # The session is on its way here already. go-librespot does not
            # refuse a transfer to the device that is active: Spotify would
            # send this session back to it, and it would load again.
            return self.success_response()
        self._hold_remote(self.TAKE_OVER_HOLD)
        status, error = await self._post_api(
            "/connect/transfer", {"device_id": self._device_id}, timeout=self.TRANSFER_TIMEOUT,
        )
        if status != 200:
            self._release_remote_hold()
            self._logger.warning(f"Spotify take-over not sent: POST /connect/transfer answered {status or error or 'nothing'}")
            return self.error_response(self.TRANSFER_REFUSALS.get(status, "Spotify did not answer the transfer"))
        self._take_over_until = audio_source.wall_time() + self.TAKE_OVER_HOLD
        return self.success_response()

    async def _play_context(self, params: PlayContextParams) -> Dict[str, Any]:
        """Play a context on the account the daemon is signed in as.

        go-librespot keeps shuffle from the last context, so shuffle off is set
        before the play: a context opens in its own order, and the player's
        `set_shuffle` shuffles it once it plays. (A play on a signed-in daemon
        with no session starts from a fresh state, shuffle off — measured
        2026-10-04 — so turning it on before the play would not hold.)"""
        if self._account is None:
            return self.error_response("Spotify is not signed in")
        payload = {"uri": params.uri}
        if params.skip_to_uri:
            payload["skip_to_uri"] = params.skip_to_uri
        result = await self._send_api_command("shuffle_context", {"shuffle_context": False})
        if not result.get("success"):
            return result
        return await self._send_api_command("play", payload)

    async def _resume_from_point(self) -> Dict[str, Any]:
        """Play again what the last session left: its context from its track,
        at its position. go-librespot (0.10.3+) loads a play that has a
        position paused and seeks before it plays, so nothing sounds from
        0:00. The session that follows is the daemon's, as after play_context.

        A track its context does not list (autoplay, past the end of an album)
        is not found by `skip_to_uri`: go-librespot 0.10.6 then starts the
        context from its first track, at that position (read in its code, not
        measured).

        Shuffle and repeat come back after the play, not with it: a play with
        no session starts from a fresh state (measured 2026-10-04), and
        go-librespot answers the play before the context's tracks are loaded,
        so a mode sent at once would land on a context that is not there yet
        (_restore_modes)."""
        resume = self._resumable()
        if resume is None:
            return self.error_response("Nothing to resume")
        point = self._resume_point
        return await self._play_from_point(resume, point.identity, point.position_ms)

    # How long a session on its way here holds off a play over the resume
    # point: a transfer lands in ~0.25 s, a play 1-2 s after a daemon restart
    # (measured 2026-11-05). Past it, the load is stuck, and a press sends the
    # play again.
    PLAY_ARRIVAL_HOLD = 10.0

    # How long a play from the resume point waits for its session before its
    # modes are owed to nobody: a load waits on Spotify up to a minute while
    # spclient hangs (measured 2026-11-05).
    MODES_RESTORE_HOLD = 60.0

    async def _play_from_point(self, resume: SpotifyResume, uri: Optional[str], position_ms: int) -> Dict[str, Any]:
        """Play the point's context from `uri` (None: from its first track).
        Not while a session is on its way here — a cast, or the play a press
        on the point already sent: that session wins, as in _take_over."""
        if self._arriving and audio_source.wall_time() - self._arriving_since < self.PLAY_ARRIVAL_HOLD:
            return self.success_response()
        played = resume.context_uri or uri
        payload: Dict[str, Any] = {"uri": played, "position": position_ms}
        if resume.context_uri and uri:
            payload["skip_to_uri"] = uri
        self._modes_to_restore = None
        result = await self._send_api_command("play", payload)
        if result.get("success"):
            self._modes_to_restore = PendingModes(played, audio_source.wall_time() + self.MODES_RESTORE_HOLD)
        return result

    async def _restore_modes(self) -> None:
        """The shuffle and repeat of a resume point, sent once the session its
        play started has loaded its track — the moment a press on the player's
        own toggle would reach it. Only to that play's context, and only in
        time: a phone that cast something else meanwhile keeps its own modes."""
        session = self._session
        pending = self._modes_to_restore
        if pending is None or not isinstance(session, SpotifySession):
            return
        if session.phase is Phase.LOADING:
            return
        self._modes_to_restore = None
        resume = self._resume_point.content if self._resume_point else None
        if (
            not isinstance(resume, SpotifyResume)
            or audio_source.wall_time() >= pending.until
            or (session.context_uri or session.uri) != pending.played
        ):
            return
        # A play with no session starts with both off (measured 2026-10-04).
        posts = [("shuffle_context", {"shuffle_context": True})] if pending.shuffle_owed and resume.shuffle else []
        if pending.repeat_owed and resume.repeat != "off":
            posts += repeat_posts(resume.repeat)
        for command, payload in posts:
            result = await self._send_api_command(command, payload)
            if not result.get("success"):
                self._logger.warning(f"Spotify resumed without its {command}: {result.get('error')}")
                break
        if posts:
            # The read this status burst published carries the modes from
            # before the posts: without a read, the toggles would show them
            # off until go-librespot's own mode event.
            status = await self._read_status()
            if isinstance(status, LibrespotStatus):
                self._shuffle, self._repeat = status.shuffle, status.repeat

    # A track played past this is rewound by `prev` rather than left, as
    # Spotify (and go-librespot's own prev) does.
    PREV_REWINDS_PAST_MS = 3000

    async def _step_from_point(self, cmd: str, params: BaseModel) -> Dict[str, Any]:
        """The transport over the resume point, with no session. A seek or a
        mode changes it and plays nothing — `resume` plays it from there, as
        an episode's. The steps play: there is no player to move a track in until a play
        starts one, and the context's neighbors are all that is kept of the
        play order (SpotifyResume). `next` past the context's last track goes
        back to its first under repeat. `prev` rewinds a track left past its
        first three seconds, and with no track before it — unless asked never
        to rewind (`allow_seeking` false)."""
        resume = self._resumable()
        if resume is None:
            return self.error_response("Nothing to resume")
        point = self._resume_point
        # A change of the point is published by the net after the message
        # (_republish_if_moved).
        if cmd == "seek":
            position = int(params.position_ms)
            refusal = self._past_the_end(position, resume.track)
            if refusal is None:
                self._set_resume_point(replace(point, position_ms=position))
            return refusal or self.success_response()
        if cmd in ("set_shuffle", "set_repeat"):
            modes = {"shuffle": params.shuffle} if cmd == "set_shuffle" else {"repeat": params.mode}
            self._set_resume_point(replace(point, content=replace(resume, **modes)))
            return self.success_response()
        if cmd == "next":
            if params.uri and params.uri != resume.next_uri:
                # Only the context's own next track is kept: the user's queue
                # did not outlive the daemon, and skip_to_uri finds nothing else.
                return self.error_response("Only the track after the one left can be played next")
            if resume.next_uri is None and not resume.wraps():
                return self.error_response("No track after the one left")
            return await self._play_from_point(resume, resume.next_uri, 0)
        if not params.allow_seeking:
            if resume.prev_uri is None:
                return self.error_response("No track before the one left")
            return await self._play_from_point(resume, resume.prev_uri, 0)
        if point.position_ms > self.PREV_REWINDS_PAST_MS or resume.prev_uri is None:
            return await self._play_from_point(resume, point.identity, 0)
        return await self._play_from_point(resume, resume.prev_uri, 0)

    def _past_the_end(self, position_ms: int, track: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The refusal of a seek past `track`'s end, None within it."""
        duration = track.get("duration_ms") or 0
        if duration > 0 and position_ms > duration:
            return self.error_response(f"position_ms ({position_ms}) exceeds duration ({duration}ms)")
        return None

    async def _seek_to(self, position_ms: int) -> Dict[str, Any]:
        """Seek, and move the anchor as soon as go-librespot took it: its own
        `seek` event is read back through /status after, within tolerance."""
        result = await self._send_api_command("seek", {"position": position_ms})
        if result.get("success"):
            self._anchor_position(position_ms)
        return result

    async def _handle_skip(self, params: SkipParams) -> Dict[str, Any]:
        """A seek by `params.seconds` from where go-librespot says the playhead
        is now (GET /status), or from this source's anchor when that read
        fails or names another track. One skip is handled at a time, so the
        next one reads where this one landed."""
        session = self._session
        position = self._position_now(session)
        status = await self._read_status()
        if (
            isinstance(status, LibrespotStatus)
            and status.track
            and status.track.get("uri") == session.uri
        ):
            position = status.track.get("position") or 0
        target = skip_target(position, params.seconds, session.track.get("duration_ms"))
        return await self._seek_to(target)

    # === Config Loading ===

    @handle_errors(default=False)
    async def _load_config(self) -> bool:
        """Load configuration from go-librespot config file."""
        if not self._config_path or not os.path.exists(self._config_path):
            self._logger.error(f"Config file not found: {self._config_path}")
            return False

        with open(self._config_path, 'r') as f:
            config = yaml.safe_load(f)

        server = config.get('server', {})
        addr = server.get('address', 'localhost')
        port = server.get('port', 3678)

        self._api_url = f"http://{addr}:{port}"
        self._ws_url = f"ws://{addr}:{port}/events"

        self._logger.info(f"Config loaded: API={self._api_url}")
        return True

    async def _apply_managed_config(self) -> None:
        """Write the Milō-owned keys into go-librespot's config.yml.

        go-librespot parses its config once, at process start, so this runs from
        _do_start() before the unit is launched: whatever the settings page
        stored in the meantime is live on the next start, and there is no reload
        path to maintain. Only the six keys Milō owns are touched (crossfade and
        normalisation_disabled from settings, external_volume, credentials,
        metadata and search constant); a start that would change nothing leaves
        the file alone, so the daemon never reads a file rewritten for nothing.

        Rewriting drops the baked comments from the deployed copy — their
        rationale lives in provisioning/go-librespot.sh, which is where it is read.

        Fails open: a config that cannot be patched still starts the daemon on
        whatever is on disk, rather than blocking Spotify entirely.
        """
        if not self._config_path or not os.path.exists(self._config_path):
            return

        managed = {
            "crossfade_duration": await self._get_crossfade_duration(),
            self.NORMALIZATION_CONFIG_KEY: not await self._get_normalization(),
            **self.MANAGED_CONSTANT_CONFIG,
        }

        try:
            async with aiofiles.open(self._config_path, 'r', encoding='utf-8') as f:
                config = yaml.safe_load(await f.read()) or {}
            self._config_crossfade = config.get("crossfade_duration")
            # No key is go-librespot's default: normalization on.
            self._config_normalization = not config.get(self.NORMALIZATION_CONFIG_KEY, False)

            if all(config.get(key) == value for key, value in managed.items()):
                return

            config.update(managed)
            await self._write_config(config)
            self._config_crossfade = managed["crossfade_duration"]
            self._config_normalization = not managed[self.NORMALIZATION_CONFIG_KEY]
            self._logger.info(f"go-librespot config updated: {managed}")

        except Exception as e:
            self._logger.error(f"Failed to apply managed go-librespot config: {e}")

    async def _get_crossfade_duration(self) -> int:
        """Stored crossfade duration in ms; 0 (disabled) when unreadable.

        Never guess upwards on a missing setting — a fallback that enabled an
        audible effect nobody asked for would be indistinguishable from a bug.
        """
        if not self._settings_service:
            return 0

        value = await self._settings_service.get_setting(self.CROSSFADE_SETTINGS_KEY)
        return int(value) if value is not None else 0

    async def _get_normalization(self) -> bool:
        """Whether the stored switch has go-librespot even out the loudness;
        True when unreadable — go-librespot's own default, what it does with
        no key at all, so an unreadable setting changes nothing it did."""
        if not self._settings_service:
            return True

        value = await self._settings_service.get_setting(self.NORMALIZATION_SETTINGS_KEY)
        return bool(value) if value is not None else True

    async def _get_allow_app_volume(self) -> bool:
        """Whether the Spotify app's slider is one level with Milō's volume;
        False (the slider moves nothing) when unreadable."""
        if not self._settings_service:
            return False

        return bool(await self._settings_service.get_setting(self.APP_VOLUME_SETTINGS_KEY))

    async def _write_config(self, config: Dict[str, Any]) -> None:
        """Replace config.yml atomically, through shared/persistence.py's
        primitive: the daemon must never be able to read a half-written config.
        No schema_version — this file belongs to go-librespot, not to Milō's
        versioned-persistence protocol.
        """
        await write_bytes_atomically(
            Path(self._config_path),
            yaml.safe_dump(config, allow_unicode=True, sort_keys=False).encode("utf-8"),
        )

    async def on_spotify_settings_changed(self, apply_now: bool) -> bool:
        """Re-apply the managed config after a settings change (settings route).

        The write is posted to the source, its only writer, so it never races
        _do_start's or a second save's. A STOP or a reroute's RELEASE can drop
        it; the value stays in the settings and _do_start writes it before the
        next launch, so the value always reaches config.yml by the next daemon
        start whatever happens here. `apply_now` additionally restarts the unit
        — what the settings pages' "restart to apply" button asks for, and the
        only way to change the crossfade or the normalization on a running
        daemon (the Spotify settings route and the normalization route both
        come here; neither restarts without it). The app volume needs
        none: it is Milō's to follow, and a running daemon follows it at once.

        A stopped daemon is left stopped: `systemctl restart` on an inactive
        unit STARTS it, which would raise a Spotify Connect speaker named after
        this house while another source plays, with no state-machine transition
        behind it — the source object never ran _do_start, so nothing monitors
        what that daemon then does. SpotifySettings.vue already only offers the
        button while spotify is the active source; this is the same rule where
        it belongs, since a route may not rely on a v-if.
        """
        await self._submit(Result(self._apply_managed_config))
        self._post_feed(AppVolumeSetting(await self._get_allow_app_volume()))

        if not apply_now:
            return True

        return await self._submit(Result(self._restart_for_settings))

    # === The Spotify app's slider ===

    async def _follow_app_volume(self, status: LibrespotStatus) -> bool:
        """The slider moved on the phone: Milō's volume follows. Only a move
        is followed, never a position: the first one a run of the daemon
        reports is where Milō put it (go-librespot 0.10.5 starts a session from
        the last volume it was given), and a read for another reason reports
        the same one again. True once the house was asked to move: a local
        speaker that refuses still has its level written, the satellites still
        get theirs and the state is broadcast, so the house stands at the
        phone's level either way."""
        if status.volume is None:
            return False
        self._volume_steps = status.volume_steps or self._volume_steps
        seen, self._volume_seen = self._volume_seen, status.volume
        volume = self._volume_service
        if not self._app_volume or volume is None or seen is None or status.volume == seen:
            return False
        if status.volume == self._volume_sent:
            return False
        echo_ends = self._volume_sent_at + self.VOLUME_ECHO_S
        if audio_source.wall_time() < echo_ends:
            # Perhaps the phone, perhaps a read that raced Milō's last push:
            # looked at again once the window has passed. go-librespot says nothing more
            # of a slider that stopped moving, so the read is Milō's to make.
            self._volume_seen = seen
            if not self._timer_armed("status"):
                self._arm_timer("status", echo_ends - audio_source.wall_time())
            return False
        # Milō's level moves to the slider's, and is not sent back to it —
        # neither the step the phone chose nor the level the house landed on,
        # which differs from it by a rounding or a room held at its limit.
        self._volume_sent = status.volume
        level = status.volume / self._volume_steps
        await volume.set_volume_db(volume.volume_config.denormalize(level), display="bar")
        state = await volume.get_volume_state()
        self._volume_landed = volume.volume_config.normalize(state.global_volume_db)
        return True

    async def _sync_app_volume(self) -> None:
        """Put the slider at Milō's level, whatever it was last put at."""
        volume = self._volume_service
        if not self._app_volume or volume is None:
            return
        state = await volume.get_volume_state()
        self._volume_sent = self._volume_landed = None
        await self._push_app_volume(volume.volume_config.normalize(state.global_volume_db))

    async def _push_app_volume(self, level: float) -> None:
        """Milō's volume moved: the slider follows. A position the slider was
        already put at is not sent again — including the one the phone's own
        move just put Milō at. go-librespot takes it with no session too, and
        the next session starts from it."""
        if not self._app_volume:
            return
        if self._volume_landed is not None and abs(level - self._volume_landed) < self.VOLUME_EPSILON:
            return
        self._volume_landed = None
        steps = round(max(0.0, min(1.0, level)) * self._volume_steps)
        if steps == self._volume_sent:
            return
        self._volume_sent, self._volume_sent_at = steps, audio_source.wall_time()
        result = await self._send_api_command("volume", {"volume": steps})
        if not result.get("success"):
            self._volume_sent = None
            self._logger.warning(f"Spotify app slider not moved to {steps}: {result.get('error')}")

    async def _restart_for_settings(self) -> bool:
        """The restart itself, in the mailbox: it ends the session it restarts
        under (the user's own request, not a death)."""
        running = await self.probe_service_active()
        if running is None:
            self._logger.error("Spotify settings not applied: go-librespot's state cannot be read")
            return False
        if not running:
            self._logger.info("Spotify settings stored; go-librespot is stopped, they apply at its next start")
            return True

        if await self.end_session(EndReason.USER_STOP) is not None:
            self._publish()
        return await self._restart_service()

    # === Profiles ===

    async def switch_profile(self, username: str) -> Dict[str, Any]:
        """Sign the daemon in as a kept profile (the browser's profile screen).
        An error carries `unknown` when no such profile is kept."""
        return self._profile_answer(await self._submit(Result(lambda: self._switch_profile(username))))

    async def forget_profile(self, username: str) -> Dict[str, Any]:
        """Drop a kept profile; the daemon stops being signed in as it."""
        return self._profile_answer(await self._submit(Result(lambda: self._forget_profile(username))))

    def _profile_answer(self, answer: Any) -> Dict[str, Any]:
        # A Result cut or dropped by a STOP, or one that raised, answers False.
        if isinstance(answer, dict):
            return answer
        return self.error_response("Profile change interrupted")

    async def _switch_profile(self, username: str) -> Dict[str, Any]:
        credentials = self._profiles.credentials(username) if self._profiles else None
        if credentials is None:
            return self.error_response("Unknown Spotify profile", unknown=True)
        if username == self._account and not self._signing_in:
            return self.success_response()
        self._logger.info("Switching Spotify profile")
        if not await self._sign_in_as(username, credentials):
            return self.error_response("Spotify profile not signed in")
        return self.success_response()

    async def _forget_profile(self, username: str) -> Dict[str, Any]:
        if self._profiles is None:
            return self.error_response("Unknown Spotify profile", unknown=True)
        # Before the store's lock: a keep waiting on it then finds it unwanted.
        self._harvested.discard(username)
        if not await self._profiles.forget(username):
            return self.error_response("Unknown Spotify profile", unknown=True)
        self._forget_history(username)
        self._logger.info(f"Spotify profile forgotten ({len(self._profiles)} stored)")
        await self._profiles_changed()
        if username in (self._persisted, await self._stored_account()):
            # Left in state.json, the daemon would sign back in as it, and the
            # next /status would keep it again.
            if not await self._sign_in_successor():
                return self.error_response("Spotify profile forgotten, but still signed in")
        return self.success_response()

    def _forget_history(self, account: str) -> None:
        """What a forgotten profile played goes with it: kept again, it starts
        afresh."""
        if self._history is not None and self._history.forget(account):
            self._bg.spawn(self._history.save(), label="spotify history")

    async def _daemon_invocation(self) -> Optional[str]:
        """The daemon run in place (systemd's InvocationID), or None when there
        is none or systemd cannot say."""
        if self._service_manager is None:
            return None
        try:
            return await self._service_manager.invocation_id(self.service_name)
        except Exception as e:
            self._logger.warning(f"Could not read the invocation of {self.service_name}: {e}")
            return None

    async def _sign_in_successor(self) -> bool:
        """The signed-in profile is gone: the one signed in last on Milō takes
        its place, and nobody only when no profile is left — the browser then
        gives way to the card."""
        username = self._profiles.successor() if self._profiles is not None else None
        if username is None:
            return await self._sign_in_as("", None)
        self._logger.info("Signing in the Spotify profile signed in last")
        return await self._sign_in_as(username, self._profiles.credentials(username))

    async def _sign_in_as(self, username: str, credentials: Optional[str]) -> bool:
        """Hand go-librespot one account's credentials (an empty username:
        nobody, it waits for a phone). The daemon rewrites state.json itself,
        so the file is written between its stop and its start; a stopped
        daemon only gets the file, and reads it at its next start.

        False when the daemon keeps the account it had: a unit that cannot be
        read or stopped (the file would be written under a live daemon), or a
        file that cannot be written (the daemon is started again on it). A
        STOP that cuts this leaves the daemon stopped, as STOP wants it."""
        running = await self.probe_service_active()
        if running is None:
            self._logger.error("Spotify profile not changed: go-librespot's state cannot be read")
            return False
        # Read before the stop: systemd empties it once the unit is inactive.
        invocation = await self._daemon_invocation()
        if running:
            if await self.end_session(EndReason.USER_STOP) is not None:
                self._publish()
            # A stop answered False can still have gone through (a timed-out
            # call): only a unit seen up keeps the file unwritten.
            if not await self._stop_service() and await self.probe_service_active() is not False:
                self._logger.error("Spotify profile not changed: go-librespot did not stop")
                return False
        try:
            await self._write_state_credentials(username, credentials)
        except OSError as e:
            self._logger.error(f"Spotify profile not changed: state.json not written ({e})")
            if running and not await self._start_service():
                self._logger.error("go-librespot not started again after the failed profile change")
            return False
        if invocation is not None:
            self._replaced_runs.add(invocation)
        # What the daemon signs in as from now on — also when it is between two
        # runs of its own (an exit on refused credentials, then Restart=), and
        # the account it signs in as next is kept again (a forgotten one too).
        self._persisted = self._account = username or None
        self._harvested.clear()
        # The Jam followed was the account just left; the next account's feed
        # opens once the daemon names it (_apply_status), not while it is down.
        await self._stop_jam_feed()
        if self._account is None or not running:
            self._settle_signin()
        else:
            self._begin_signin()
        self._publish_changes()
        if running and not await self._start_service():
            self._logger.error("go-librespot not started after the Spotify profile change")
            return False
        return True

    async def _drop_refused(self, reason: str, line: str, invocation: Optional[str]) -> None:
        """Spotify refused the stored account (a changed password, Premium
        gone): left in state.json, the daemon would exit on it at every start.
        The profile is forgotten — a new cast from the account brings it back —
        and the next one signs in."""
        # The line names the run, not the account. A run Milō has since handed
        # other credentials (read before its stop, in _sign_in_as) or already
        # moved on from refused someone state.json no longer holds: journald
        # hands lines on seconds late, and a run can log the refusal twice.
        if invocation in self._replaced_runs:
            self._logger.debug("Refusal from a daemon run already moved on, ignored")
            return
        if invocation is not None:
            self._replaced_runs.add(invocation)
        self._report_login_failure(reason, line)
        # Otherwise state.json still holds what that run started with — also
        # when the sign-in watch had already given up on it.
        account = await self._stored_account() or self._persisted
        if account is None:
            return
        self._harvested.discard(account)
        if self._profiles is not None and await self._profiles.forget(account):
            self._forget_history(account)
            self._logger.info(f"Refused Spotify profile forgotten ({len(self._profiles)} stored)")
            await self._profiles_changed()
        await self._sign_in_successor()

    # === /events ===

    async def _start_websocket(self) -> None:
        """Start WebSocket connection."""
        if not self._http or not self._ws_url:
            return

        self._ws_client = LibrespotWebSocket(
            ws_url=self._ws_url,
            session=self._http,
            on_event=self._on_librespot_event,
            on_connect=self._on_events_connected,
        )
        await self._ws_client.start()

    async def _on_librespot_event(self, event: Dict[str, Any]) -> None:
        """The /events callback: it runs on the client's task, so it posts.

        go-librespot wraps what an event says in `data`:
        {"type": "playing", "data": {"context_uri": …, "uri": …, "resume": false, …}}
        """
        self._post_feed(event)

    async def _on_events_connected(self) -> None:
        """Every (re)connection of /events: go-librespot emits events only on
        change, so an idle daemon after a restart would say nothing on its own."""
        self._post_feed({"type": "connected"})

    async def _handle_feed(self, events) -> None:
        """A burst of /events: one /status read, one reconcile, one publish.

        `inactive` needs no read — it is the daemon saying the session is over,
        and /status could fail right after it. Anything else sends Milō to look.
        """
        if self._http is None:
            return
        # Milō's own volume moves arrive on the same mailbox: a knob turn is
        # dozens of states, and the slider goes to the last — unless the house
        # followed the phone in this burst: every move here was posted before
        # that follow, which set the house after them, and pushing one would
        # put the slider back under the finger.
        mine = (MiloVolume, AppVolumeSetting)
        milo = [e for e in events if isinstance(e, mine)]
        events = [e for e in events if not isinstance(e, mine)]
        sync = False
        for e in milo:
            if isinstance(e, AppVolumeSetting):
                sync = sync or (e.allowed and not self._app_volume)
                self._app_volume = e.allowed
        followed = await self._handle_daemon_events(events) if events else False
        # A daemon that answers again (a start, a restart) is put at Milō's
        # level: the volume may have moved while it was down.
        if any(e.get("type") == "connected" for e in events):
            sync = True
        moves = [e for e in milo if isinstance(e, MiloVolume)]
        if sync:
            await self._sync_app_volume()
        elif moves and not followed:
            await self._push_app_volume(moves[-1].level)

    async def _handle_daemon_events(self, events) -> bool:
        """True when the house followed a move of the phone's slider."""
        gone = False
        # The cluster the last `cluster` of this burst carried: what the daemon
        # saw before it went to sign in again, the one record of a phone taking
        # the session over while /connect/devices cannot answer. One heard while
        # a session plays here is kept for the end of that session alone.
        announced = None
        for event in events:
            kind = event.get("type")
            if kind == "inactive":
                gone = True
            elif kind in ("active", "connected"):
                gone = False
            if kind in ("queue", "connected"):
                # Said once: a failed /status read below must not lose it.
                self._order_stale = True
            if kind == "cluster":
                announced = event.get("data")
            if kind == "metadata":
                self._loaded_track = event.get("data") or {}
            elif kind == "playing" and self._loaded_track is not None:
                entry = history_entry(self._loaded_track, event.get("data") or {}, int(audio_source.wall_time() * 1000))
                if entry["uri"]:
                    self._pending_starts.append(entry)
                self._loaded_track = None
            if kind == "connected" and self._unanswered:
                # The daemon that did not answer at start does now.
                self.broadcast_error_cleared()
        if announced is not None and self._session is not None:
            self._announced_here = (self._session, announced)
        if all(event.get("type") == "cluster" for event in events):
            # The cluster moves at every volume change and every re-send of
            # Milō's own pushes, and says nothing a session here shows: alone,
            # it only sends Milō to look elsewhere, when nothing plays here.
            if self._session is None:
                await self._follow_elsewhere(True, announced)
                self._publish_changes()
            return False
        status = None if gone else await self._read_status()
        if status is UNREADABLE:
            self._logger.warning("go-librespot status unavailable — keeping the session as it stands")
            if not self._timer_armed("status"):
                self._arm_timer("status", self.STATUS_RETRY_DELAY)
            return False
        followed = await self._apply_status(status, announced)
        self._publish_changes()
        return followed

    async def _on_timer(self, name: str, token: object) -> None:
        """`status`: the one re-read after a failed one — go-librespot emits an
        event only on change, so it will not re-announce what could not be
        read. `signin`: stored credentials that have not signed the daemon in.
        `signin_reread`: /status read again after the sign-in watch gave up on
        a daemon that never answered, until it answers — the stored sign-in
        says nothing on /events. It dies with the session too, which only a
        dead daemon ends here, and Restart= then reopens /events, which reads
        /status."""
        if self._http is None:
            return
        if name == "signin":
            await self._signin_overdue()
            return
        if name == "signin_reread":
            status = await self._read_status()
            if status is UNREADABLE:
                self._logger.debug("go-librespot status still unavailable — reading it again later")
                self._arm_timer("signin_reread", self.SIGNIN_REREAD_S)
                return
            await self._apply_status(status)
            self._publish_changes()
            return
        if name == "remote_hold":
            # Nothing came in its place: show what plays elsewhere now. The
            # daemon may say nothing more, so a failed read is retried.
            if not await self.refresh_metadata():
                self._logger.warning("go-librespot status unavailable as the remote hold ends — reading it again")
                if not self._timer_armed("status"):
                    self._arm_timer("status", self.STATUS_RETRY_DELAY)
            return
        if name != "status":
            return
        status = await self._read_status()
        if status is UNREADABLE:
            self._logger.warning(
                "go-librespot status still unavailable after retry — "
                "leaving the session as it stands"
            )
            return
        await self._apply_status(status)
        self._publish_changes()

    async def _apply_status(self, status: Optional[LibrespotStatus], announced: Optional[Dict[str, Any]] = None) -> bool:
        """Make the session and the account match what /status said (None: a
        204, or the `inactive` that needs no read), then what plays elsewhere
        (`announced`: the cluster the burst's last `cluster` carried). The
        session first: ending it disarms the timers, and the sign-in watch
        armed below must outlive that end. True when the house followed the
        phone's slider."""
        followed = False
        if status is None:
            # The order belonged to the session that ended.
            self._order, self._order_stale = PlayOrder(), True
            self._arriving = False
            await self.reconcile(None)
        else:
            self._device_id = status.device_id or self._device_id
            arriving = bool(status.buffering and not (status.track and status.track.get("name")))
            if arriving and not self._arriving:
                self._arriving_since = audio_source.wall_time()
            self._arriving = arriving
            await self._apply_session(status)
            await self._resume_taken_over()
            followed = await self._follow_app_volume(status)
        await self._follow_account(status)
        if status is not None:
            # After the account's read, which carries the modes from before.
            await self._restore_modes()
        await self._follow_elsewhere(status is not None, announced)
        self._list_started_tracks()
        await self._follow_jam()
        return followed

    async def _resume_taken_over(self) -> None:
        """The session take_over asked for, at its first state with a track:
        go-librespot asked Spotify to restore it as it stood, so one paused
        there lands paused here, and is resumed once. Now, because /status
        names the track only once it has loaded, and a resume then plays from
        where it paused. One that lands playing is left as it is, and so is a
        cast nobody asked for here."""
        session = self._session
        if not self._take_over_until or not isinstance(session, SpotifySession):
            return
        if session.phase is Phase.LOADING:
            return
        asked, self._take_over_until = self._take_over_until, 0.0
        if audio_source.wall_time() >= asked or session.phase is not Phase.PAUSED:
            return
        self._logger.info("Spotify session taken over paused — resuming")
        result = await self._send_api_command("resume")
        if not result.get("success"):
            self._logger.warning(f"Spotify session taken over paused, and its resume was refused: {result.get('error')}")

    def _list_started_tracks(self) -> None:
        """List the tracks that started in the history, under the account this
        /status read named. The list is updated here; the file is written off
        the mailbox, and a write cut short is caught up by the next."""
        if not self._pending_starts or not self._account:
            return
        starts, self._pending_starts = self._pending_starts, []
        if self._history is not None:
            for entry in starts:
                self._history.add(self._account, entry)
            self._bg.spawn(self._history.save(), label="spotify history")

    async def _apply_session(self, status: LibrespotStatus) -> None:
        """Make the session match a /status that names one.

        A session opens at its first displayable track: go-librespot
        reports a session before it knows the track, and a phone that picked
        the speaker without playing has nothing to draw.
        """
        titled = bool(status.track and status.track.get("name"))
        if not titled:
            session = self._session
            if session is None:
                return
            if None not in (session.sender, status.account) and session.sender != status.account:
                # Another account took the speaker and names no track yet: the
                # session on screen is over, the new one opens at its track.
                await self.reconcile(None)
                return
        session = await self.reconcile(DaemonSnapshot(status.account, self._phase_of(status)))
        if not isinstance(session, SpotifySession):
            return
        session.context_uri = status.context_uri or None
        session.context_name = status.context_name or None
        track = status.track or await self._loading_track(session, status)
        if track:
            content = self.transform_track_metadata(track)
            position = content.pop("position") or 0
            uri = track.get("uri")
            new_track = uri != session.uri
            session.track, session.uri = content, uri
            if uri and content["title"]:
                # A phone taking this session back plays it on: the bar names
                # it at once, as played here, rather than wait on Spotify.
                self._remember_names(uri, RemoteNames(
                    title=content["title"], artist=content["artist"], album=content["album"], artwork=content["artwork"],
                ))
            session.album_uri = track.get("album_uri") or None
            session.artists = artists_of(track)
            # Only with a track: a load nothing names keeps the order around
            # the track still on screen. An order that does not surround this
            # track is no order for it, and with nothing around it there is no
            # order to swipe through.
            if self._order_stale or not self._order.surrounds(uri):
                await self._read_order()
            order = self._order
            session.order_read = order.surrounds(uri)
            session.prev_uri, session.next_uri = order.context_neighbors() if session.order_read else (None, None)
            if session.order_read and (order.prev_tracks or order.next_tracks):
                session.queue = [
                    *(queue_entry(item.get("uri"), item.get("track")) for item in order.prev_tracks),
                    queue_entry(uri, track),
                    *(queue_entry(item.get("uri"), item.get("track")) for item in order.next_tracks),
                ]
                session.queue_index = len(order.prev_tracks)
            else:
                session.queue, session.queue_index = [], None
            if new_track:
                self._anchor_position(position)
            else:
                # A read of the same track: only a jump (a seek) moves the anchor.
                self._observe_position(position)

    async def _loading_track(self, session: SpotifySession, status: LibrespotStatus) -> Optional[Dict[str, Any]]:
        """The track a load points at, which /status names only once it has
        streamed (1-2 s after a daemon restart, a minute while spclient hung,
        measured): GET /player/queue's current entry, described at the load's
        start and standing still there (go-librespot #421) — 0 for a skip,
        the transferred position for a transfer — which is where a new track
        is anchored. The order is read again only when a `queue` said it
        moved. None when nothing names a new one (a stock go-librespot,
        metadata not cached, a read that failed): the track on screen stands,
        nothing cleared."""
        if not status.buffering:
            return None
        if self._order_stale:
            await self._read_order()
        if self._order_stale:
            return None
        track = self._order.track
        if not (track and track.get("name")) or track.get("uri") == session.uri:
            return None
        return track

    async def _follow_elsewhere(self, answered: bool, announced: Optional[Dict[str, Any]]) -> None:
        """Read what plays on another device and follow it, with no session
        here. `answered`: /status answered 200 — a 204 is no session, and
        /connect/devices would answer the same."""
        devices: Union[ConnectDevices, _NoCluster, _Unreadable] = NO_CLUSTER
        if self._session is None and answered:
            devices = await self._read_devices()
        self._follow_remote(devices, announced)

    def _follow_remote(
        self, devices: Union[ConnectDevices, _NoCluster, _Unreadable], announced: Optional[Dict[str, Any]],
    ) -> None:
        """Follow what plays on another device, after the session and the
        account (ending a session disarms the source's timers, the hold's too).

        One rule keeps the bar up across a handover: the last remote stands
        while nothing names one, until a session opens here or the hold
        started by what began the handover runs out (TAKE_OVER_HOLD). What
        /connect/devices names is taken at once, held or not, once Spotify
        has named its track (artist and cover, _name_remote): until then the
        remote shown stands as it was, and none is shown if none was. A read
        that failed changes nothing.
        """
        kept, self._announced_here = self._announced_here, None
        if self._session is not None:
            if kept is not None and kept[0] is self._session:
                self._announced_here = kept
            self._remote = None
            self._release_remote_hold()
            return
        if announced is None and kept is not None:
            announced = kept[1]
        if devices is UNREADABLE:
            # The daemon may say nothing more: read again, once.
            if not self._devices_retried and not self._timer_armed("status"):
                self._devices_retried = True
                self._arm_timer("status", self.STATUS_RETRY_DELAY)
            return
        named = remote_of(devices) if isinstance(devices, ConnectDevices) else None
        handover = False
        if named is None and devices is NO_CLUSTER and isinstance(announced, dict):
            # A phone taking the session over: the daemon announced it, then
            # went to sign in again, so /connect/devices cannot name it yet.
            named = remote_of(connect_devices(announced))
            handover = named is not None
        if named is not None:
            device, playing = named
            names = self._names_of(playing.get("track_uri"))
            if names is None and handover:
                # Shown at once, by what the cluster names: the daemon is
                # signing in again and has no token to ask Spotify with. The
                # read that names the phone next asks.
                names = NO_NAMES
            elif names is None and audio_source.wall_time() < self._naming_retry_at.get(playing["track_uri"], 0.0):
                names = NO_NAMES
            elif names is None:
                self._name_remote(playing["track_uri"])
                return
            if playing.get("track_name") or names.title:
                if handover:
                    self._hold_remote(self.HANDOVER_HOLD)
                else:
                    self._release_remote_hold()
                self._adopt_remote(device, playing, names)
                return
        # A session arriving here (a phone that picked Milō): /status says so,
        # or a cluster naming this device active ahead of the daemon's events.
        arriving = self._arriving or (
            isinstance(devices, ConnectDevices) and bool(devices.active_id) and devices.active_id == devices.self_id
        )
        if arriving and self._remote is not None and not self._remote_held_until:
            # What played elsewhere is what is coming.
            self._hold_remote(self.ARRIVAL_HOLD)
        now = audio_source.wall_time()
        if now < self._remote_held_until:
            if not self._timer_armed("remote_hold"):
                self._arm_timer("remote_hold", self._remote_held_until - now)
            return
        self._remote = None
        if not arriving:
            # A hold that ran out during one arrival is not restarted by it.
            self._remote_held_until = 0.0

    def _adopt_remote(
        self, device: Dict[str, str], playing: Dict[str, Any], names: RemoteNames,
    ) -> None:
        """Take a named remote. A read of the same playback keeps the anchor
        unless the playhead jumped, so a state request re-publishes nothing.
        A buffering device counts as playing (go-librespot's `playing`
        ignores it): the next cluster re-anchors it."""
        uri = playing.get("track_uri") or None
        duration = playing.get("duration") or None
        position = int(playing.get("position") or 0)
        paused = not playing.get("playing")
        now = audio_source.wall_time()
        anchor = Anchor(ms=position, at=now, moving=not paused)
        previous = self._remote
        if (
            previous is not None
            and previous.track_uri == uri
            and previous.paused == paused
            and abs(previous.anchor.now(now, duration) - position) <= POSITION_TOLERANCE_MS
        ):
            anchor = previous.anchor
        self._remote = RemotePlayback(
            device_name=device["name"],
            device_type=device["type"],
            track_uri=uri,
            # The iPhone's and the Mac's clusters name only the uri (measured
            # 2026-11-09): what Spotify answered for it names the rest.
            title=playing.get("track_name") or names.title or "",
            artist=names.artist or playing.get("artist_name") or None,
            album=playing.get("album_name") or names.album,
            artwork=names.artwork,
            duration_ms=duration,
            paused=paused,
            anchor=anchor,
        )

    def _names_of(self, uri: Optional[str]) -> Optional[RemoteNames]:
        """(title, artist, album, artwork) of a track playing elsewhere, or None while
        Spotify has not answered for it. A uri its metadata service does not
        name (an episode, a local file) has neither, and is asked nothing."""
        if uri in self._remote_names:
            self._remote_names.move_to_end(uri)
            return self._remote_names[uri]
        if not uri or not _NAMEABLE_URI.match(uri):
            return NO_NAMES
        return None

    def _remember_names(self, uri: str, names: RemoteNames) -> None:
        self._remote_names[uri] = names
        self._remote_names.move_to_end(uri)
        while len(self._remote_names) > self.REMOTE_NAMES_KEPT:
            self._remote_names.popitem(last=False)

    def _name_remote(self, uri: str) -> None:
        """Ask Spotify for the title, the artist and the cover of a track playing
        elsewhere, once per track whatever the cluster says meanwhile, off the
        mailbox; the answer comes back through it."""
        if uri in self._naming:
            return
        self._naming.add(uri)
        self._bg.spawn(self._look_up_remote(uri), label="spotify remote track")

    async def _look_up_remote(self, uri: str) -> None:
        """One lookup, bounded, always answered. A refusal (400, 404) is kept
        like an answer and never asked again in the run; any other failure is
        asked again TRACK_NAMING_RETRY later, at the next read that names it."""
        names: Optional[RemoteNames] = None
        try:
            answer = await asyncio.wait_for(self._library.track_metadata(uri), self.TRACK_NAMING_TIMEOUT)
            names = RemoteNames(**track_names(answer))
        except (SpotifyLibraryError, SpotifyUnavailable, asyncio.TimeoutError) as e:
            if isinstance(e, SpotifyLibraryError) and e.status in (400, 404):
                names = NO_NAMES
            if uri not in self._naming_retry_at:
                self._logger.warning(
                    f"Spotify did not name {uri}, playing elsewhere ({str(e) or type(e).__name__}): "
                    "shown only as the cluster names it"
                )
        except Exception:
            # Still answered, so the bar is not left waiting on it; the error
            # itself is the task set's to log.
            self._post_result(lambda: self._apply_remote_names(uri, names))
            raise
        self._post_result(lambda: self._apply_remote_names(uri, names))

    async def _apply_remote_names(self, uri: str, names: Optional[RemoteNames]) -> None:
        """Keep what Spotify answered (None: nothing yet, ask again later), and
        read again what plays elsewhere: one more local read per track, which
        also brings a fresh playhead."""
        self._naming.discard(uri)
        if names is None:
            self._naming_retry_at[uri] = audio_source.wall_time() + self.TRACK_NAMING_RETRY
        else:
            self._naming_retry_at.pop(uri, None)
            self._remember_names(uri, names)
        if self._http is None:
            return
        await self._follow_elsewhere(True, None)
        self._publish_changes()

    def _hold_remote(self, seconds: float) -> None:
        now = audio_source.wall_time()
        self._remote_held_until = max(self._remote_held_until, now + seconds)
        self._arm_timer("remote_hold", self._remote_held_until - now)

    def _release_remote_hold(self) -> None:
        self._remote_held_until = 0.0
        self._disarm_timer("remote_hold")

    def _remote_view(self) -> Optional[SpotifyRemote]:
        remote = self._remote
        if remote is None or self._session is not None:
            return None
        return SpotifyRemote(
            device_name=remote.device_name,
            device_type=remote.device_type,
            title=remote.title,
            artist=remote.artist or None,
            album=remote.album or None,
            artwork=remote.artwork or None,
            track_uri=remote.track_uri,
            duration_ms=remote.duration_ms,
            paused=remote.paused,
            position=PositionAnchor(ms=remote.anchor.ms, at=remote.anchor.at, rate=1.0),
        )

    # === The Jam (jam.py) ===

    async def _follow_jam(self) -> None:
        """One feed, for the account signed in now. It lives as long as that
        account does: the 204s between a session end and the sign-in that
        follows keep the account, so they do not cost a reconnection. A new
        account's feed opens once the daemon has signed it in: its token
        cannot be had before."""
        internet = self._library.internet
        account = self._account if self._follows_jam and internet is not None else None
        if account == self._jam_account:
            return
        await self._stop_jam_feed()
        if account is None or self._signing_in:
            return
        self._jam_account = account
        self._jam_feed = SpotifyJamFeed(
            internet, self._library.token, self._library.jam_session, on_session=self._on_jam_session,
        )
        self._jam_feed.start()

    async def _stop_jam_feed(self) -> None:
        feed, self._jam_feed = self._jam_feed, None
        self._jam_account, self._jam = None, None
        if feed is not None:
            await feed.stop()

    def _on_jam_session(self, feed: SpotifyJamFeed, session: JamSession) -> None:
        self._post_result(lambda: self._apply_jam(feed, session))

    async def _apply_jam(self, feed: SpotifyJamFeed, session: JamSession) -> None:
        # A feed replaced since it spoke tells of another account.
        if feed is self._jam_feed:
            self._jam = self._jam_of(session)
            self._publish_changes()

    def _jam_of(self, jam: JamSession) -> Optional[SpotifyJam]:
        """What the wire says of a session the feed told: the Jam the
        signed-in account hosts here, its host first and then the others in
        the order they joined; None when it has none, when it has ended (a
        dormant session is not `active`), or when it plays on another device.
        The feed opens once /status named the device, so its id is known."""
        if (
            jam is None or jam.get("active") is not True
            or self._device_id is None or jam.get("hostActiveDeviceId") != self._device_id
        ):
            return None
        owner = jam.get("session_owner_id")
        listed = jam.get("session_members")
        members = [m for m in listed if isinstance(m, dict)] if isinstance(listed, list) else []
        members.sort(key=lambda m: (m.get("id") != owner, _joined_at(m)))
        # Spotify's answer, taken as it comes: what is not a name is none.
        return SpotifyJam(members=[
            SpotifyJamMember(name=name if isinstance(name := m.get("display_name"), str) and name else None)
            for m in members
        ])

    # === The account ===

    async def _follow_account(self, status: Optional[LibrespotStatus]) -> None:
        """A /status that answers names the account. A 204 is nobody — unless
        state.json holds credentials: the daemon is then between a session end
        and its sign-in (0.25 s of 204, measured), and the account is the one
        it will sign back in as."""
        if status is not None:
            self._account = self._persisted = status.account
            self._shuffle, self._repeat = status.shuffle, status.repeat
            self._settle_signin()
            self._keep_profile(status.account)
            return
        self._shuffle, self._repeat = False, "off"
        self._account = self._persisted
        if self._account is None:
            self._settle_signin()
        elif not self._signing_in:
            self._begin_signin()

    def _begin_signin(self) -> None:
        self._signing_in = True
        self._disarm_timer("signin_reread")
        self._arm_timer("signin", self.SIGNIN_TIMEOUT)

    def _settle_signin(self) -> None:
        self._signing_in = False
        self._signin_restarted = False
        self._disarm_timer("signin")
        self._disarm_timer("signin_reread")

    async def _signin_overdue(self) -> None:
        """Stored credentials that have not signed the daemon in: restart it
        once — a sign-in hung for minutes once, and a restart signs in within
        a second (measured). Then a 204 gives up, nobody signed in; a /status
        that does not answer learned nothing, so the stored account
        stays and /status is read again until it answers."""
        status = await self._read_status()
        if isinstance(status, LibrespotStatus):
            await self._apply_status(status)
            self._publish_changes()
            return
        if status is UNREADABLE and self._signin_restarted:
            self._logger.warning(
                "go-librespot status still unavailable after a restart — "
                "keeping the stored account and reading it again"
            )
            # `_signin_restarted` stays set: a 204 read later gives up
            # without a second restart.
            self._signing_in = False
            self._disarm_timer("signin")
            self._arm_timer("signin_reread", self.SIGNIN_REREAD_S)
            self._publish_changes()
            return
        if not self._signin_restarted:
            self._signin_restarted = True
            self._logger.warning(
                f"go-librespot did not sign in within {self.SIGNIN_TIMEOUT:.0f} s — restarting it"
            )
            self._arm_timer("signin", self.SIGNIN_TIMEOUT)
            self._harvested.clear()
            await self._restart_service()
            return
        self._logger.warning("go-librespot still not signed in after a restart — waiting for a phone")
        self._account = self._persisted = None
        self._settle_signin()
        await self._follow_jam()
        self._publish_changes()

    def _keep_profile(self, account: Optional[str]) -> None:
        """Keep the signed-in account's credentials and when it signed in,
        once per daemon run. Off the mailbox: it writes only the profiles, and
        reads `_harvested` under their lock, which a forget takes after
        clearing it."""
        if self._profiles is None or not account or account in self._harvested:
            return
        self._harvested.add(account)
        self._bg.spawn(self._harvest(account), label="spotify profile")

    async def _harvest(self, account: str) -> None:
        signed_in_at = audio_source.wall_time()
        credentials = await self._read_state_credentials()
        if credentials.get("username") != account or not credentials.get("data"):
            # Measured: the file is written before /status names the account.
            self._logger.warning("Signed-in account not found in go-librespot's state — profile not kept")
            return
        # Forgotten meanwhile: kept again, it would come back.
        if await self._profiles.harvest(
            account, credentials["data"], signed_in_at, wanted=lambda: account in self._harvested,
        ):
            self._logger.info(f"Spotify profile kept ({len(self._profiles)} stored)")
            await self._profiles_changed()
        # Read again at every sign-in (once per daemon run): a picture or a
        # name changed in the Spotify app reaches the profile screen. A failed
        # read keeps what was kept.
        identity = await self._library.fetch_profile(account)
        if identity is not None and await self._profiles.set_identity(account, identity):
            await self._profiles_changed()

    async def _profiles_changed(self) -> None:
        """The browser's copy of the profiles: nothing else tells it one came,
        changed or went."""
        if self.state_machine:
            await self.state_machine.broadcast(
                SpotifyProfilesChanged(profiles=self._profiles.list())
            )

    async def _read_state_credentials(self) -> Dict[str, Any]:
        """state.json's `credentials`, or {} when it cannot be read."""
        if not self._config_path:
            return {}
        path = Path(self._config_path).parent / self.STATE_FILE
        try:
            async with aiofiles.open(path, "r", encoding="utf-8") as f:
                return json.loads(await f.read()).get("credentials") or {}
        except (OSError, ValueError, AttributeError):
            return {}

    async def _write_state_credentials(self, username: str, data: Optional[str]) -> None:
        """Put `username`'s credentials in state.json (empty: nobody), keeping
        everything else go-librespot keeps there. Only while the daemon is
        stopped: it rewrites the file itself."""
        path = Path(self._config_path).parent / self.STATE_FILE
        try:
            async with aiofiles.open(path, "r", encoding="utf-8") as f:
                state = json.loads(await f.read())
        except FileNotFoundError:
            state = {}
        except (OSError, ValueError) as e:
            # go-librespot regenerates what is lost (a new device id, the
            # volume back to its default): phones see a new Milō once.
            self._logger.warning(f"go-librespot state.json unreadable ({type(e).__name__}), rewritten with credentials only")
            state = {}
        state["credentials"] = {"username": username, "data": data}
        await write_bytes_atomically(path, json.dumps(state).encode("utf-8"), private=True)

    async def _stored_account(self) -> Optional[str]:
        """The account whose credentials go-librespot keeps in state.json, or
        None. go-librespot replaces the file atomically (measured), so a read
        never meets half a file; a missing or unreadable one is nobody."""
        credentials = await self._read_state_credentials()
        if credentials.get("username") and credentials.get("data"):
            return credentials["username"]
        return None

    @staticmethod
    def _phase_of(status: LibrespotStatus) -> Phase:
        if status.buffering:
            return Phase.LOADING
        if status.paused or not status.track:
            return Phase.PAUSED
        return Phase.PLAYING

    def _daemon_session(self, snapshot: DaemonSnapshot) -> Session:
        return SpotifySession(phase=snapshot.phase, sender=snapshot.sender)

    # === Metadata ===

    @staticmethod
    def transform_track_metadata(track: dict) -> dict:
        """Transform a go-librespot track dict into Milo's metadata format.

        Single source of truth for the go-librespot → Milo field mapping.
        The playhead is `position`, which the caller takes out for the anchor.
        """
        return {
            "title": track.get("name"),
            "artist": ", ".join(track.get("artist_names", [])) or None,
            "album": track.get("album_name"),
            "artwork": track.get("album_cover_url"),
            "duration_ms": track.get("duration") or None,
            "position": track.get("position", 0),
        }

    # === REST API ===

    async def _wait_for_playback_ready(self, timeout: float = 10.0, interval: float = 0.25) -> bool:
        """Poll GET / until go-librespot's API is reachable, capped at `timeout`.

        Replaces the previous fixed sleep(0.5) in startup so the WS connect and
        first /status only run once the daemon is actually listening. We gate on
        API reachability (HTTP 200), not the `playback_ready` flag: at start
        the daemon is either signing in with stored credentials or, with none,
        waiting for a phone, so the flag is false either way — reachability is
        the signal the startup path actually needs. Falls back to proceeding
        after the cap so a slow/unreachable daemon can't wedge startup (the WS
        loop reconnects).
        """
        if not self._http or not self._api_url:
            return False

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with contextlib.suppress(
                aiohttp.ClientConnectorError,
                aiohttp.ClientOSError,
                asyncio.TimeoutError,
            ):
                async with self._http.get(f"{self._api_url}/") as resp:
                    if resp.status == 200:
                        ready = (await resp.json()).get("playback_ready")
                        self._logger.info(
                            f"go-librespot API ready (playback_ready={ready})"
                        )
                        return True
            await asyncio.sleep(interval)

        self._logger.warning(
            f"go-librespot API not reachable within {timeout}s; proceeding anyway"
        )
        return False

    async def _read(self, path: str, what: str) -> Union[Tuple[int, Any], _Unreadable]:
        """GET one of go-librespot's routes: its HTTP status and its JSON body
        (None unless 200), or UNREADABLE — the one failure rule: a read
        that failed learned nothing, and nothing is changed on it."""
        if not self._http or not self._api_url:
            return UNREADABLE
        try:
            async with self._http.get(f"{self._api_url}{path}") as resp:
                if resp.status != 200:
                    return resp.status, None
                return 200, await resp.json()
        except (aiohttp.ClientConnectorError, aiohttp.ClientOSError, asyncio.TimeoutError):
            self._logger.debug(f"{what} read skipped: go-librespot not reachable")
            return UNREADABLE
        except Exception as e:
            self._logger.error(f"{what} read failed: {e}")
            return UNREADABLE

    async def _read_status(self) -> Union[LibrespotStatus, None, _Unreadable]:
        """GET /status: a session, None (204: no phone holds the speaker), or
        UNREADABLE."""
        answer = await self._read("/status", "Status")
        if answer is UNREADABLE:
            return UNREADABLE
        code, data = answer
        if code == 204:
            return None
        if not isinstance(data, dict):
            return UNREADABLE

        return LibrespotStatus(
            account=data.get("username"),
            track=data.get("track"),
            paused=bool(data.get("paused", True)),
            buffering=bool(data.get("buffering", False)),
            context_uri=data.get("context_uri") or None,
            context_name=data.get("context_name") or None,
            shuffle=bool(data.get("shuffle_context", False)),
            repeat=repeat_mode(bool(data.get("repeat_context")), bool(data.get("repeat_track"))),
            device_id=data.get("device_id") or None,
            volume=data.get("volume"),
            volume_steps=data.get("volume_steps") or None,
        )

    async def _read_devices(self) -> Union[ConnectDevices, _NoCluster, _Unreadable]:
        """GET /connect/devices: the account's Connect cluster, NO_CLUSTER, or
        UNREADABLE (a transport failure, or an answer such as 503: no session
        loop took the request in time)."""
        answer = await self._read("/connect/devices", "Connect devices")
        if answer is UNREADABLE:
            return UNREADABLE
        code, data = answer
        if code in (204, 404):
            self._devices_retried = False
            return NO_CLUSTER
        if code == 200 and isinstance(data, dict):
            self._devices_retried = False
            return connect_devices(data)
        self._logger.warning(f"go-librespot connect devices read answered {code} — keeping what plays elsewhere as shown")
        return UNREADABLE

    async def _read_order(self) -> None:
        """GET /player/queue: the play order around the track. A 204 (no
        session) lists nothing, and a 404 (stock 0.10.3) says the daemon has no
        order to give for the rest of its run. A read that fails keeps the
        order stale: the status retry reads it again once, then the daemon's
        next event does."""
        if not self._order_route:
            return
        answer = await self._read("/player/queue", "Queue")
        code, data = (None, None) if answer is UNREADABLE else answer
        if code == 404:
            self._order_route = False
            self._order, self._order_stale = PlayOrder(), False
        elif code == 204:
            self._order, self._order_stale = PlayOrder(), False
        elif code == 200 and isinstance(data, dict):
            self._order, self._order_stale = play_order(data), False
        else:
            if code is not None:
                self._logger.warning(f"go-librespot queue read answered {code} — keeping the last order")
            self._order_stale = True
            if not self._order_retried and not self._timer_armed("status"):
                self._order_retried = True
                self._arm_timer("status", self.STATUS_RETRY_DELAY)
            return
        self._order_retried = False

    async def refresh_metadata(self) -> bool:
        """A state request (GET /api/audio/state): read /status — and, with no
        session here, /connect/devices —, follow them, and hand the state
        machine the current record, playhead included."""
        status = await self._read_status()
        if status is UNREADABLE:
            return False
        await self._apply_status(status)
        self._publish_changes()
        return True

    async def _send_api_command(
        self,
        command: str,
        payload: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Send command to go-librespot API. `timeout` overrides the session's
        3 s for a call go-librespot answers only once Spotify has."""
        status, error = await self._post_api(f"/player/{command}", payload, timeout)
        if status == 200:
            return self.success_response()
        return self.error_response(error or "Command failed")

    async def _post_api(
        self, path: str, payload: Optional[Dict[str, Any]] = None, timeout: Optional[float] = None,
    ) -> Tuple[Optional[int], Optional[str]]:
        """POST one of go-librespot's routes: its HTTP status, or None and why
        it could not be sent."""
        if not self._http or not self._api_url:
            return None, "Session not active"

        extra = {"timeout": aiohttp.ClientTimeout(total=timeout)} if timeout else {}
        try:
            async with self._http.post(f"{self._api_url}{path}", json=payload or {}, **extra) as resp:
                return resp.status, None
        except Exception as e:
            return None, str(e)

    # === Log Monitor ===

    def _start_log_monitor(self) -> None:
        """Start monitoring journalctl logs for go-librespot errors."""
        if self._log_monitor_task:
            return
        self._log_monitor_task = asyncio.create_task(self._monitor_logs())

    def _stop_log_monitor(self) -> None:
        """Stop log monitoring."""
        self._log_generation += 1
        if self._log_monitor_task:
            self._log_monitor_task.cancel()
            self._log_monitor_task = None

    async def _monitor_logs(self) -> None:
        """Monitor journalctl for go-librespot errors."""
        generation = self._log_generation
        try:
            async for entry in follow_unit(
                "milo-spotify",
                consequence="go-librespot error reporting is down until the source is restarted",
                output="json",
                logger=self._logger,
            ):
                # Per background-loop doctrine: a line that will not parse must
                # not kill the whole monitor. What it says is the actor's to
                # handle (an exception there is logged by the mailbox, and
                # costs that line only).
                try:
                    fields = json.loads(entry)
                    message = fields.get("MESSAGE")
                    if isinstance(message, list):  # journald's spelling of a line that is not UTF-8
                        message = bytes(message).decode(errors="ignore")
                    if not isinstance(message, str):
                        continue
                    invocation = fields.get("_SYSTEMD_INVOCATION_ID")
                    self._post_result(
                        lambda line=message, run=invocation: self._handle_journal_line(
                            line, run, generation
                        )
                    )
                except Exception as e:
                    self._logger.error(f"Unreadable journal entry: {e}")

        except asyncio.CancelledError:
            pass
        except Exception as e:
            self._logger.error(f"Log monitor error: {e}")

    async def _handle_journal_line(self, line: str, invocation: Optional[str], generation: int) -> None:
        """A line the monitor of `generation` posted. One read while a STOP was
        in hand runs after it: what it says about the daemon left with the
        source, and a banner it put up would stand after `_cleanup` cleared
        them, with no monitor left to clear it. A refused account still costs
        its profile, whenever the line comes."""
        if generation == self._log_generation:
            await self._handle_log_line(line, invocation)
        elif (reason := self._account_refusal(line)) is not None:
            await self._drop_refused(reason, line, invocation)

    @staticmethod
    def _account_refusal(line: str) -> Optional[str]:
        """The refusal of the stored account a line reports, if it reports one."""
        if "with stored credentials" in line and login_failure(line) in ACCOUNT_REFUSALS:
            return login_failure(line)
        return None

    async def _handle_log_line(self, line: str, invocation: Optional[str]) -> None:
        """Parse and handle a log line from go-librespot, written by the daemon
        run `invocation` (its `_SYSTEMD_INVOCATION_ID`)."""
        # The accesspoint is back. A refused login is not answered by it: a
        # Connect attempt authenticates the AP, then fails login5 10 ms later.
        # A stream that dropped is not answered by a sign-in either: the
        # session is gone, and the banner stands until music plays again.
        if "authenticated AP" in line:
            self._connection_error_count = 0
            if self._standing_reason not in (*LOGIN_FAILURES, SourceErrorReason.STREAM_DISCONNECTED):
                self.broadcast_error_cleared()
            return

        if "authenticated Login5" in line:
            if self._standing_reason != SourceErrorReason.STREAM_DISCONNECTED:
                self.broadcast_error_cleared()
            self._connection_error_count = 0
            self._last_login_failure = None
            return

        # Success: a sender accepted, or a track or an episode loaded
        if any(m in line for m in ("accepted zeroconf", "loaded track", "loaded episode")):
            self.broadcast_error_cleared()
            self._connection_error_count = 0
            self._last_login_failure = None
            return

        # login5 failing transiently: go-librespot retries for as long as the
        # login waits — at a Connect, until Spotify answers — so no session
        # line follows the outage. Each retry is its report.
        if "login5 request failed, retrying" in line:
            self._report_login_failure(
                login_failure(line) or SourceErrorReason.PROVIDER_UNAVAILABLE, line
            )
            return

        # The stored account refused, at a start or a sign-in after a session end
        if (reason := self._account_refusal(line)) is not None:
            await self._drop_refused(reason, line, invocation)
            return

        # A Connect attempt from the Spotify app was refused
        if "failed creating new session" in line:
            self._report_login_failure(
                login_failure(line) or SourceErrorReason.CONNECTION_REFUSED, line
            )
            return

        # Critical error: track loading failed — a login5 outage mid-session lands here
        if "failed loading current track" in line:
            reason = login_failure(line)
            if reason:
                self._report_login_failure(reason, line)
                return
            # Nobody answered it: the daemon's connections went dead
            if timed_out_unanswered(line):
                await self._recover_unanswered(line, invocation)
                return
            self._logger.error(self._extract_log_message(line))
            self.broadcast_error(SourceErrorReason.TRACK_LOAD_FAILED)
            return

        # A context that could not be resolved reached spclient before any
        # track did: the same dead connections, with no track line to say so
        if any(m in line for m in CONTEXT_LOAD_FAILURES):
            if login_failure(line) is None and timed_out_unanswered(line):
                await self._recover_unanswered(line, invocation)
            return

        # Connection failures — accesspoint unreachable (running) or apresolve
        # down (boot: the daemon exits on it). Broadcast after 3 consecutive
        # failures within 60s: long enough to cover the ~5-15s systemd restart
        # cadence, short enough to stay tied to a real outage.
        if "failed connecting to accesspoint" in line or "failed getting endpoints from resolver" in line:
            if login_failure(line) in ACCOUNT_REFUSALS:
                return  # the session line that follows names the refusal
            now = time.time()
            if now - self._last_error_time < 60:
                self._connection_error_count += 1
            else:
                self._connection_error_count = 1
            self._last_error_time = now

            if self._connection_error_count >= 3:
                self._logger.error(self._extract_log_message(line))
                self.broadcast_error(SourceErrorReason.SERVICE_UNREACHABLE)
                self._connection_error_count = 0

        # Ignore normal WebSocket closures (StatusNormalClosure)
        # These are expected when stopping the service

    async def _recover_unanswered(self, line: str, invocation: Optional[str]) -> None:
        """A load of the run `invocation` (a track, or the context before it)
        went unanswered: nothing plays, and go-librespot does not try it
        again. The connections it held are what died (module docstring):
        spclient's pool it never drops, the accesspoint it drops minutes
        later; a new process opens new ones at once.

        Not while music plays: go-librespot drops the stream before the load
        that fails, so a PLAYING session means a later load went through and
        the line came late. Not on a link the state machine reports down
        either: a new process would time out the same way, so the session is
        asked to end (POST /player/stop, local) and the daemon stays; the
        banner stands until someone casts or plays again. Once per run, and
        only for the run in place: journald hands a line on seconds late, and
        the dead run's second failure must not restart the run that replaced
        it. A new run gets its own restart — each one answers a load someone
        asked for, never a loop of its own.
        """
        if invocation is not None and invocation in self._recovered_runs:
            self._logger.debug("Unanswered load from a daemon run already restarted, ignored")
            return
        current = await self._daemon_invocation()
        if invocation is not None and current is not None and invocation != current:
            self._logger.debug("Unanswered load from an earlier daemon run, ignored")
            return
        session = self._session
        # Not recorded as recovered: a dead pool later in this run still
        # gets its restart.
        if session is not None and session.phase is Phase.PLAYING:
            self._logger.debug("Unanswered load, but music plays again: the line came late, ignored")
            return

        self._logger.error(self._extract_log_message(line))
        self.broadcast_error(SourceErrorReason.STREAM_DISCONNECTED)
        blocked = self.state_machine.availability_of(self.source) if self.state_machine else None
        if blocked is not None:
            self._logger.warning(
                f"Spotify did not answer and the link is down ({blocked}): "
                "ending the session, go-librespot left running"
            )
            if session is not None:
                # Ended locally only, the next /status (still `buffering`)
                # would open it again: the daemon is asked, and its
                # `inactive` ends it for this reason.
                session.end_requested = EndReason.STREAM_LOST
                if not await self._request_end(session):
                    if await self.end_session(EndReason.STREAM_LOST) is not None:
                        self._publish()
            return

        run = invocation or current
        if run is not None:
            self._recovered_runs.add(run)
        self._logger.warning("go-librespot's connections to Spotify stopped answering — restarting it")
        if await self.end_session(EndReason.STREAM_LOST) is not None:
            self._publish()
        await self._restart_service()

    # Covers both retry cadences: the app's ~3 s, and login5's backoff, capped
    # at 60 s with ±50 % jitter.
    LOGIN_RETRY_WINDOW_S = 120.0

    def _report_login_failure(self, reason: str, line: str) -> None:
        """Every retry re-sends the banner; only the first is logged at error.

        Re-sent because the banner is not part of the state: a page loaded
        after the first refusal never received it (measured — the retries were
        held back and the reloaded page showed nothing). Logged at warning
        after the first, because an error line reaches the screen as a second,
        raw backend banner.
        """
        now = time.monotonic()
        previous, self._last_login_failure = self._last_login_failure, (reason, now)
        message = self._extract_log_message(line)
        if previous and previous[0] == reason and now - previous[1] < self.LOGIN_RETRY_WINDOW_S:
            self._logger.warning(message)
        else:
            self._logger.error(message)
        self.broadcast_error(reason)

    def _extract_log_message(self, line: str) -> str:
        """
        Extract the msg and error fields from a go-librespot log line.

        Log format: level=warning msg="..." error="..."
        Both are logrus quoted fields, whose inner quotes are escaped (a Go URL
        error quotes its URL): read up to the closing quote and unescape, so
        the message is the daemon's, whole.
        """
        def field(name: str) -> str:
            match = re.search(name + r'="((?:[^"\\]|\\.)*)"', line)
            return re.sub(r'\\(["\\])', r"\1", match.group(1)) if match else ""

        msg = field("msg")
        error = field("error")  # may not exist

        if error:
            return f'{msg}: {error}'
        return msg if msg else "Unknown error"

    # === Helpers ===

    async def _cleanup(self) -> None:
        """Clean up resources."""
        self._disarm_timer("status")
        self._settle_signin()
        self._account = self._persisted = None
        # What played elsewhere belongs to this daemon run, and so does what
        # Spotify named of it: the next one reads and asks again before the bar
        # shows anything.
        self._remote = None
        self._remote_names.clear()
        self._naming.clear()
        self._naming_retry_at.clear()
        self._announced_here = None
        self._take_over_until = 0.0
        self._modes_to_restore = None
        self._arriving = self._devices_retried = False
        self._order, self._order_stale, self._order_route = PlayOrder(), True, True
        self._order_retried = False
        self._loaded_track, self._pending_starts = None, []
        self._release_remote_hold()
        self._shuffle, self._repeat = False, "off"
        self._reset_volume_mirror()
        self._harvested.clear()
        await self._stop_jam_feed()
        await self._library.close()
        self._stop_log_monitor()

        if self._ws_client:
            await self._ws_client.stop()
            self._ws_client = None

        if self._http:
            await self._http.close()
            self._http = None

        # What /events posted and nobody handled belongs to this daemon run.
        self._discard_feed()
        # The daemon that did not answer, refused a login or failed a track is
        # gone with it: so is what it put up.
        if self._unanswered or self._standing_reason in (
            *LOGIN_FAILURES, SourceErrorReason.SERVICE_UNREACHABLE,
            SourceErrorReason.TRACK_LOAD_FAILED, SourceErrorReason.STREAM_DISCONNECTED,
        ):
            self.broadcast_error_cleared()
        self._last_login_failure = None

    def broadcast_error(self, reason: str) -> None:
        # The banner standing is no longer the unanswered start's: /events
        # connecting later must not withdraw this one.
        self._unanswered = False
        self._standing_reason = reason
        super().broadcast_error(reason)

    def broadcast_error_cleared(self) -> None:
        self._unanswered = False
        self._standing_reason = None
        super().broadcast_error_cleared()

    # === The view ===

    def _session_fields(self, session: SpotifySession) -> Dict[str, Any]:
        # The account is an identity, not a name to show: `senders` stays empty.
        return dict(session.track)

    def _resume_content(self, session: SpotifySession):
        identity = session.uri
        if identity is None:
            # Nothing `play` could name: no point to offer.
            return None
        resume = SpotifyResume(
            # The session's sender is the account /status names.
            account=session.sender,
            track=dict(session.track),
            uri=identity,
            context_uri=session.context_uri,
            context_name=session.context_name,
            album_uri=session.album_uri,
            artists=list(session.artists),
            order_read=session.order_read,
            prev_uri=session.prev_uri,
            next_uri=session.next_uri,
            # Still the session's: the daemon's modes are reset only after the
            # end that captures this.
            shuffle=self._shuffle,
            repeat=self._repeat,
        )
        return identity, self._position_now(session) or 0, resume

    def _resumable(self) -> Optional[SpotifyResume]:
        """The resume point, while it can be played again: on the account it
        was played on, signed in now (another one's playlist may not open on
        this one; with nobody signed in, go-librespot answers a play 204), and
        not while another device of the account plays — what plays there is
        newer, and the bar offers it instead (`take_over`)."""
        point = self._resume_point
        if point is None or self._remote is not None:
            return None
        resume = point.content
        if (
            not isinstance(resume, SpotifyResume)
            or self._account is None or resume.account != self._account
        ):
            return None
        return resume

    def _resume_view(self) -> Optional[ResumeView]:
        resume = self._resumable()
        if resume is None:
            return None
        track = resume.track
        return ResumeView(
            title=track.get("title"), artist=track.get("artist"), album=track.get("album"),
            artwork=track.get("artwork"), duration_ms=track.get("duration_ms"),
            position_ms=self._resume_point.position_ms,
        )

    def _details(self) -> SpotifyDetails:
        session = self._session if isinstance(self._session, SpotifySession) else None
        # With no session, what the resume point names: the browser opens its
        # album and artists, and marks its row, as it does a playing track's.
        shown = session or self._resumable()
        return SpotifyDetails(
            account=self._account,
            signing_in=self._signing_in,
            context_uri=shown.context_uri if shown else None,
            context_name=shown.context_name if shown else None,
            track_uri=shown.uri if shown else None,
            album_uri=shown.album_uri if shown else None,
            artists=shown.artists if shown else [],
            queue=session.queue if session else [],
            queue_index=session.queue_index if session else None,
            shuffle=shown.shuffle if isinstance(shown, SpotifyResume) else self._shuffle,
            repeat=shown.repeat if isinstance(shown, SpotifyResume) else self._repeat,
            remote=self._remote_view(),
            jam=self._jam,
        )

    def _controls(self) -> List[str]:
        session = self._session
        if session is None:
            if self._remote is not None:
                return ["take_over"]
            resume = self._resumable()
            if resume is None:
                return []
            # The row the player had: the modes are kept with the point
            # and put back once it plays (_restore_modes).
            steps = ["prev", "next"] if resume.next_uri or resume.wraps() else ["prev"]
            return ["resume", "seek", *steps, "set_shuffle", "set_repeat"]
        if session.phase is Phase.LOADING:
            return ["pause", "next", "prev", "set_shuffle", "set_repeat"]
        if session.phase is Phase.PAUSED:
            return ["resume", "seek", "skip", "next", "prev", "set_shuffle", "set_repeat"]
        return ["pause", "seek", "skip", "next", "prev", "set_shuffle", "set_repeat"]
