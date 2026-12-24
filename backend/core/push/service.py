# backend/core/push/service.py
"""Decides WHEN Milō pushes, and to which tokens.

Sits on the one emission point every state change already goes through —
`AudioStateMachine.broadcast` — so there is no second place to remember to
notify. `on_event` is synchronous and does nothing but mark the state dirty:
a slow or unreachable APNs must never delay the WebSocket broadcast the UI
depends on.

There is a second way in: `align_session_to_playback`, called by the device's
own report of the sessions it holds. It emits nothing on its own — it opens or
closes the session when the bus, which ticks on events rather than on the
absence of them, has left the two out of step. Read its docstring before adding
another entry point. The only other one decides nothing:
`session_token_registered` stirs the loop like a bus event, because what waits
on a session token has no event of its own to wait for.

**Throughput is the real hazard of pushing from an appliance.** APNs is not a
WebSocket. Apple throttles frequent pushes and an abused budget degrades
delivery for the whole app, durably — which is a state no code change here can
undo. Three rules keep it bounded:

  * Steady playback triggers nothing. Position is sent as the session's
    anchor (a value plus its instant) inside a push that was going to happen
    anyway, and iOS extrapolates; `source/position`, a trigger, is sent only
    for a seek. Streaming it would be several pushes a second.
  * The Now Playing push is capped at one per second, last-state-wins: two
    cycles are never closer than `MIN_PUSH_INTERVAL_S`, and whatever arrives
    before a cycle leaves rides on it. So a turn of the volume knob is one push
    at the first detent and one at the end of the window, carrying the level
    it stopped on. A `source/state` also waits a full window from its own
    arrival, which is what absorbs the intermediate states of a source change
    that settles within it: see `_loop`. A state already settled on another
    track of the same source ends that wait: see `_settles_on_a_new_track`.
  * The widget push is rarer still, and is NOT on that one-second cap. It
    fires only when what a widget actually displays changes, which is one
    thing — whether Milō can be driven at all, drawn as the logo's opacity.
    Apple budgets these separately and delivers them opportunistically, so
    pushing one per second would spend a day's budget in a minute. See
    `_signature`: the track and the level are not merely too frequent to be
    worth a push, they are drawn nowhere a push can reach.
"""
import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any, Collection, Dict, List, Optional, Set, Tuple

from backend.core.models.ws_events import (
    AudioStateChanged,
    SourcePosition,
    VolumeChanged,
    WsEvent,
)
from backend.core.push.models import PushToken, PushTokenKind
from backend.core.push.presence import POLL_S as PRESENCE_POLL_S, DevicePresence
from backend.core.push.payloads import (
    NowPlayingDevice,
    build_attributes,
    now_playing_payload,
    shown_track,
    widget_payload,
)
from backend.shared.background import BackgroundTaskSet

logger = logging.getLogger(__name__)

# A track as the card names it: its source, `currentTrack.id`, artist, album.
Track = Tuple[str, str, Optional[str], Optional[str]]

# One push per second at most. Chosen against the burst that actually happens
# here — a rotary turn emits a volume_changed per detent — not against a limit
# Apple publishes, because Apple publishes none.
MIN_PUSH_INTERVAL_S = 1.0

# The events worth a push. Everything else on the bus — favourites, settings —
# changes nothing a lock screen shows.
TRIGGERS: Tuple[type, ...] = (VolumeChanged, AudioStateChanged, SourcePosition)
# `source/state` is sent for every change of the state and only then — a source
# change included, whose end once reached this loop by no event at all
# (measured 2026-09-22: source left, the session still open a minute later,
# until a volume nudge woke the loop). `source/position` is the playhead's one
# move iOS cannot extrapolate — a seek — and the backend sends it only on a
# discontinuity past 2 s, never per tick; without it the lock screen ran on from
# the old anchor until the next track (measured 2026-09-25).

# How long a session Milō just started is trusted before the device has
# registered its token. Generous on purpose: the round trip is an HTTP call the
# extension makes on a process the system may terminate first, so it can take
# several wakes. Nothing is lost by waiting — updates to a session with no token
# go nowhere either way.
START_REPORT_GRACE_S = 60.0

# How many times a session with no token is re-announced at that pace, and how
# far apart the re-announcements get after that, doubling. With no phone at home
# none is ever answered: at one a minute for as long as anything played, 658
# high-priority pushes left for nothing in four sessions (2026-12-20 to 12-23).
# Never given up, because one that finally lands is the card of a phone whose
# registration kept missing; the phone coming home does not wait for it, it is
# noticed (`_device_moved`). Back to the first pace on anything a device says.
KNOCKS_AT_FIRST_PACE = 3
KNOCK_MAX_S = 300.0

# How long nothing may be playing before the session is closed.
#
# A gap is not an ending. A source change passes through "nothing is playing" on
# its way to the next source, and so does a station change: `Stopping radio` at
# 17:17:27, `Transition completed` at 17:17:28. Ending on the first idle cycle
# turned each of those into an `end` and a `start` two seconds apart — the card
# left the Lock Screen, and the session that replaced it was one no app had
# asked to be primary, so nothing came back until the app was relaunched.
#
# Minutes rather than seconds, because the gap is only as short as the person is
# quick. Switching to the music library and taking half a minute to choose an
# album is an ordinary thing to do, and twenty seconds made that ordinary thing
# cost the card — and the app relaunch needed to bring it back, since only a
# foreground app can claim the screen for a session.
#
# What it costs: after playback really stops, the card lingers, showing paused.
# That is what every other player does, and it is the side of the trade whose
# failure is merely untidy rather than a feature that stops working.
#
# Counted from the end of playback, and never restarted by choosing another
# source: it was, for a day, and chaining sources kept a card of greyed-out
# buttons up for as long as one kept choosing (owner, 2026-09-26).
#
# It does not apply to `none`: leaving the source ends the card at once (see
# `_leaves_milo`). A source change never passes through `none`, so the gaps
# this delay exists for are never cut short by it.
SESSION_IDLE_GRACE_S = 300.0

# An `end` Apple did not take is sent again, at most this often and this many
# times in all, before its tokens are let go anyway. The phone's card only
# leaves the Lock Screen on an `end` — the app never closes one — so dropping
# the tokens of a refused `end` left its card up until iOS reclaimed it.
# Bounded, because a token that keeps failing without being called dead would
# otherwise spend a push every half minute for ever.
END_RETRY_S = 30.0
END_ATTEMPTS = 5

# A card Apple refused one device of a session for a reason that may pass is
# sent to that device again, on a wake of its own, no sooner than this and at
# most this many times in a row. Left to the next bus event, it waited for one:
# a track change is one cycle, and a song that moves nothing else after it kept
# the refused device's Lock Screen on the previous track until the next one.
# Spaced, so a 429 is never answered by a push per cycle or per report of the
# app: the same card goes to that device again only once the spacing has passed,
# whoever calls in meanwhile. A card that changed goes at once. Bounded, for the
# same reason an `end` is: past the bound no wake is armed, and the device gets
# the card again on the next cycle that changes it, or that the bus starts once
# the spacing has passed. Counted per device, so one refused for good leaves
# another's retries alone. See `_send_changed`.
UPDATE_RETRY_S = 30.0
UPDATE_ATTEMPTS = 5

# How long an ended session is watched (`_Ending`): a token registered for it
# meanwhile — one that had not landed yet, another device's arriving late, the
# app re-registering on launch — gets the `end` too, and is never adopted.
# Registering a session token stirs this side (`session_token_registered`), so
# the `end` leaves as soon as the token lands. Bounded: a token that never
# comes is a card this side cannot reach, and the app reaches it itself when it
# next runs — it reports the session, which is adopted and ended then.
END_WATCH_S = 300.0

# How often a cycle held for the wall clock looks again (`_clock_held`). Until
# timesyncd's first synchronization every push would answer ClockNotSet — sent
# nowhere, so neither a device's refusal nor a reason to spend a retry: counted
# as one, an update was given up after its 5 spaced retries (150 s) while the
# clock took ~240 s to set at a boot (measured 2026-11-25), and an `end` let its
# tokens go without ever having been sent. Short, because the first cycle after
# the clock is set is the one that brings the Lock Screen up to date.
CLOCK_WAIT_S = 5.0

# How late a scheduled re-check wakes past the deadline it serves. Those
# deadlines are read on the wall clock (`time.time()`) while asyncio sleeps on
# the monotonic one, and timesyncd slews and steps the first against the second
# on a unit with no RTC. Waking a second late costs nothing; waking early finds
# the deadline unmet, with nothing armed to look again.
WAKE_MARGIN_S = 1.0


@dataclass
class _Ending:
    """An ended session, watched until `until` for the tokens its `end` must
    reach. See `PushService._send_end`."""

    until: float
    # Nothing was ever registered for it: its card is up, and only a `start`
    # can wake the extension into registering the token the `end` needs.
    knock: bool
    # `end`s Apple refused in a row, and the earliest the next may go.
    refused: int = 0
    not_before: float = 0.0
    knocked_at: float = 0.0


@dataclass
class _Refused:
    """A session token Apple refused its last card for, for a reason that may
    pass. See `PushService._send_changed`."""

    # The card refused, and the earliest the same card may go to it again.
    card: Any
    not_before: float
    # Refusals in a row, whatever card each was for.
    count: int = 1
    # A wake to send it again is pending.
    armed: bool = False


class PushService:
    """Coalesces state changes into APNs pushes and owns the session lifecycle."""

    def __init__(self, token_registry, apns_client, volume_service=None,
                 client_registry_service=None):
        self.logger = logger
        self._registry = token_registry
        self._apns = apns_client
        self._volume_service = volume_service
        self._client_registry = client_registry_service
        self._state_machine = None

        self._dirty = asyncio.Event()
        # What the next cycle's window counts from — the last Now Playing push,
        # from either seam; a cycle that sends nothing restarts nothing — and
        # when the `source/state` waiting for the next cycle has been settled
        # for a window (None while none waits). See `_loop`.
        self._quiet_since = float("-inf")
        self._settle_until: Optional[float] = None
        # Set when a state lifts the wait early, so the loop does not sleep out
        # a deadline that no longer holds. See `_settles_on_a_new_track`.
        self._hurry = asyncio.Event()
        # The track the card shows, and whether it shows it playing: read off
        # the last Now Playing push Apple took (`_deliver`), never off a cycle
        # that sent nothing or was refused. See `_settles_on_a_new_track`.
        self._card_track: Optional[Track] = None
        self._card_playing = False
        # The track a skip is loading, shown playing until it plays. See
        # `_through_a_skip`.
        self._skip_loading: Optional[Track] = None
        # The last playing `update` Apple took, per session token — so per
        # device: a cycle that changes nothing on a device's card spends no push
        # on it, and a device Apple refused is sent it again (`_send_changed`).
        # Any other Now Playing push a device took replaces what its card
        # shows, and clears its entry. See `_update_session` and `_shown`.
        self._playing_card: Dict[str, tuple] = {}
        # The session tokens whose last card Apple refused, and when each may
        # be sent it again. See `_send_changed`.
        self._update_refused: Dict[str, _Refused] = {}
        # Serializes the two seams. The coalescer used to be the only thing that
        # touched the session, and a loop is single file; the device's report is
        # a second caller on the same loop, and both decide on `_session_id`
        # BEFORE awaiting APNs. Interleaved, each would read None and mint a
        # session of its own — the phone holding two, the system showing one and
        # this service feeding the other, which is the failure the whole area
        # exists to avoid.
        self._session_lock = asyncio.Lock()
        self._bg = BackgroundTaskSet(logger, "push")
        # A wake is pending for a cycle held until the clock is set.
        self._clock_wake_armed = False
        self._session_id: Optional[str] = None
        self._session_started_at: float = 0.0
        self._session_renewed_at: float = 0.0
        # Re-announcements since the session began or a device last called.
        # See `_knock_spacing`.
        self._knocks = 0
        # Devices back on the LAN with no card, and the earliest (monotonic)
        # each may be sent one. See `_welcome_back`.
        self._returned: Dict[str, float] = {}
        self._session_cleared_at: float = 0.0
        self._idle_since: float = 0.0
        # The card last taken while nothing plays, per session token, so an
        # idle cycle that changes nothing spends no push — see `_publish_paused`.
        self._idle_card: Dict[str, Dict[str, Any]] = {}
        # Ended sessions still watched for their `end`. See `_send_end`.
        self._endings: Dict[str, _Ending] = {}
        # Whether a token was ever seen for the session held — one ended
        # without is knocked on (`_Ending.knock`).
        self._session_had_token = False
        # The session adopted from a token read at boot — alive on the phone or
        # long gone, this side cannot tell — whose first push while playing
        # must be a `start`. See `_adopt_reported_session`.
        self._unconfirmed: Optional[str] = None
        self._widget_signature: Optional[tuple] = None
        # Whether the devices are still on the LAN, or back on it, which only
        # this side can notice while their extension sleeps. See
        # `presence.py` and `_device_moved`.
        self._presence = DevicePresence(on_change=self._device_moved)

    def set_state_machine(self, state_machine) -> None:
        """Wired in dependencies.py STEP 2 — the machine calls back into on_event."""
        self._state_machine = state_machine

    async def initialize(self) -> None:
        """Start the coalescing loop. Cheap even with no key: it idles on an event."""
        self._bg.spawn(self._loop(), label="coalescer")
        self._bg.spawn(self._watch_presence(), label="presence")

    async def cleanup(self) -> None:
        await self._bg.cancel_all()

    # =========================================================================
    # THE BUS SEAM
    # =========================================================================

    def on_event(self, event: WsEvent) -> None:
        """Mark the state dirty. Synchronous, and never raises into broadcast().

        Called from `AudioStateMachine.broadcast` beside the WebSocket fan-out.
        It must stay free of I/O: the UI's latency is measured from here, and a
        push that blocked it would trade the thing that works for the thing
        that is best-effort.
        """
        if isinstance(event, TRIGGERS):
            if isinstance(event, AudioStateChanged):
                if self._settles_on_a_new_track(event):
                    # Nothing transitional left to absorb: leave as soon as
                    # the one-per-window cap allows.
                    self._settle_until = None
                    self._hurry.set()
                elif self._settle_until is None:
                    # Only the first state change of a cycle sets the
                    # deadline, so a stream of them cannot hold the push back
                    # for ever.
                    self._settle_until = time.monotonic() + MIN_PUSH_INTERVAL_S
            self._dirty.set()

    def _settles_on_a_new_track(self, event: AudioStateChanged) -> bool:
        """Does this state show another track of the card's source, settled?

        The window a `source/state` waits exists for the beats of a change:
        a source change, a station change, a track loading. None is left once
        the source plays (or holds paused) a track other than the card's.
        Waiting it out anyway held the lock screen a full second behind every
        next/previous press: ~2 s from the press to the new title and cover,
        1.0 s of it this wait (Milo-iOS on Spotify, 2026-11-08).

        Loading counts too while the card plays: go-librespot names the next
        track, cover included, ~5 ms after the press, and then loads it for 0.1
        to 1.6 s (measured 2026-11-08). The card shows it playing meanwhile, as
        `_through_a_skip` decides. A card shown paused waits for the source to
        settle, since loading would read as paused there too.

        Read on the state itself, never on the first event of the change: a
        skip's first state still names the previous track, loading, and that
        beat is what sets the deadline. A source change is not lifted early:
        another source is not another track, and its beats are the ones the
        window was made for.
        """
        card = self._card_track
        state = event.model_dump(mode="json")
        track = self._track_on(state)
        if card is None or track is None or track == card or track[0] != card[0]:
            return False
        phase = (state.get("session") or {}).get("phase")
        return phase in ("playing", "paused") or (phase == "loading" and self._card_playing)

    def _through_a_skip(self, state: Dict[str, Any]) -> Dict[str, Any]:
        """The state to show: a skip's loading shown as playing, else as is.

        A loading session is not playing (`build_attributes`): shown playing,
        iOS would extrapolate a playhead that does not move. A skip is the
        exception. The card played the track before, it plays the next one a
        moment later, and flipping the glyph to play and back for that moment
        is the glitch. What it costs is the length of the load, at most, on
        the playhead, which the push that follows it re-anchors.

        Only a skip: another track of the card's source, loading, while the
        card plays. A session that opens loading, or a track that rebuffers,
        keeps its loading phase.
        """
        session = state.get("session") or {}
        track = self._track_on(state)
        if session.get("phase") != "loading" or track is None:
            self._skip_loading = None
            return state
        card = self._card_track
        if track != self._skip_loading:
            new = card is not None and track != card and track[0] == card[0]
            self._skip_loading = track if new and self._card_playing else None
        if self._skip_loading is None:
            return state
        return {**state, "session": {**session, "phase": "playing"}}

    @staticmethod
    def _track_on(state: Dict[str, Any]) -> Optional[Track]:
        """The track a state's session names, as the card spells it, or None.

        Spelled as `build_attributes` spells `currentTrack.id` — an untitled CD
        track by its number — so a state and the card it became compare equal.
        """
        if state.get("switching") or not state.get("session"):
            return None
        shown = shown_track(state)
        if shown is not state.get("session") and shown is not None and shown.get("title"):
            return None    # the card would show the resume point, not this session
        shown = shown or {}
        title, number = shown.get("title"), shown.get("track_number")
        if not title and number is None:
            return None
        source = str(state.get("source") or "none")
        ident = f"{source}:#{number}" if number is not None else f"{source}:{title}"
        return (source, ident, shown.get("artist"), shown.get("album"))

    @staticmethod
    def _track_of(attributes: Dict[str, Any]) -> Optional[Track]:
        """The track a pushed card names, spelled as `_track_on` spells it."""
        track = attributes.get("currentTrack") or {}
        ident = track.get("id")
        if not ident or (not track.get("title") and track.get("trackNumber") is None):
            return None
        return (ident.split(":", 1)[0], ident, track.get("artist"), track.get("album"))

    def session_token_registered(self) -> None:
        """A device registered a session token: act on it now.

        Called by `POST /api/push/tokens`. What waits on a token — the `end` of
        a watched session (`_send_end`), the first `update` of one that had
        none — would otherwise wait for something
        unrelated to stir the bus, and while nothing plays, nothing does.
        Synchronous and free of I/O, like `on_event`.
        """
        self._dirty.set()

    # =========================================================================
    # THE DEVICE'S REPORT SEAM
    # =========================================================================

    async def align_session_to_playback(self, device_id: str) -> None:
        """Open or close the card, on the report the device just filed.

        Called from `POST /api/push/sessions`, after the registry has retired
        the session tokens the device no longer names. The bus seam above is an
        emitter; this one is a reconciler, and it exists because the two ends of
        the session lifecycle each have a case the bus cannot reach:

        * **No `start`.** A session is opened on a playback EVENT. Music that is
          already playing when no session exists produces no event, so nothing
          opens one — Control Center reads "stopped" until the next track
          change.
        * **No `end` in time.** Measured 2026-09-20: change source, and the
          state goes to `ready` with no metadata while the card keeps the
          previous track, paused, offering the transport of a source that has
          nothing to play. `_consider_ending` does end it, but only after
          `SESSION_IDLE_GRACE_S`, because from the bus a gap and an ending look
          identical — see its docstring for what acting on the first idle cycle
          cost.

        A report ends a card exactly when the bus would, never sooner: at once
        on `none` (`_leaves_milo`), after the grace on a quiet source, whose
        card names what it would resume or the source itself
        (`payloads.source_card`). Whichever seam sees the idle state first
        starts the clock. Closing here while the bus held the card would make it
        last five minutes or two seconds depending on whether the app happened
        to be open — the inconsistency the app had with the push until
        2026-09-25.

        Sends at most one push per report, and at most one per session in each
        direction: `_session_id` is the guard, set by the `start` and cleared by
        the `end`. That is what keeps a route the app calls every couple of
        seconds off the APNs budget the module docstring is about.

        Nothing during `switching` — that is the beat of a source change,
        and closing on it would drop the card and raise it again at every
        switch.

        """
        if not self._apns.available or self._state_machine is None:
            return
        if await self._clock_held():
            return

        state = self._state_machine.get_current_state()
        if state.get("switching"):
            return

        async with self._session_lock:
            self._adopt_unless_quiet(state)
            self._let_go_if_reported_gone()

            if self._has_active_source(state):
                if self._session_id is None and self._device_can_be_started(device_id):
                    await self._start_session(state)
                return

            if device_id not in self._session_devices():
                return
            await self._consider_ending(state)

    def _let_go_if_reported_gone(self) -> None:
        """Let go of the session held when the devices reported it gone and no
        token is left for it anywhere.

        The report has just retired its token (`drop_sessions_absent_from`).
        Held on, the session waited for the knock (`_knock`): a cycle, which
        steady playback does not make, then a re-announcement spaced by
        `START_REPORT_GRACE_S`. Meanwhile the app, seeing no card, waited six
        seconds of playback before opening its own. Measured 2026-11-25 at
        15:06:27, after a reinstall: "reports 0 live session(s); dropped 1
        stale session token(s)", no `start`, and the card only came at
        15:06:37 from the app, opened three times by then.
        Let go here, the `start` goes out on this same report, while the app
        is still open to claim the screen for it.

        Kept while any device still holds a token for it: an iPad on the same
        session still shows it. And only for a token a report took away, never
        for one that has not arrived yet: that is the rival session of
        2026-09-19 (`_update_session`).
        """
        held = self._session_id
        if held is None or self._registry.tokens_for_session(held):
            return
        if not self._registry.was_reported_gone(held):
            return
        logger.info(
            f"Now Playing session {held} reported gone by the device that held it — let go"
        )
        self._forget_session()

    def _device_can_be_started(self, device_id: str) -> bool:
        """Does the reporting device hold a token a `start` can be sent to?

        Scoped to the reporter rather than read off the registry as a whole: a
        phone that cannot receive a `start` must not be what makes Milō send one
        to another phone, which would open a session the reporter then adopts
        nothing of.
        """
        return any(
            token.device_id == device_id
            for token in self._registry.tokens_for(PushTokenKind.PUSH_TO_START)
        )

    # =========================================================================
    # PRESENCE
    # =========================================================================

    def note_device_address(self, device_id: str, host: Optional[str]) -> None:
        """A device's request came from `host`. Called by the push routes.

        A device that calls is awake and reaches Milō, so a re-announcement can
        be answered again: they go back to their first pace.
        """
        self._presence.note(device_id, host)
        if self._knocks:
            self._hasten_knocks()

    async def _watch_presence(self) -> None:
        """Probe the devices for as long as a session is held: those showing
        its card, and those that could and do not, to see them come home."""
        while True:
            try:
                devices = self._session_devices()
                if self._session_id is not None:
                    devices |= {
                        t.device_id for t in self._registry.tokens_for(PushTokenKind.PUSH_TO_START)
                    }
                if devices:
                    await self._presence.check(devices)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Presence check failed")
            await asyncio.sleep(PRESENCE_POLL_S)

    def _device_moved(self, device_id: str, here: bool) -> None:
        """A device left the LAN, or came back: send it its card.

        **Holding one, it is sent it again**, to wake its extension. The push
        carries nothing new. What matters is that the extension runs:
        woken, it finds its Wi-Fi gone, or Milō out of reach, and empties the
        card, which iOS then takes off the Lock Screen at once (measured
        2026-11-25 at 15:19:20.444); back on the LAN, it fills it again. Asleep,
        it did neither until the next track. A departure misread (the phone
        still there) costs one push, and the extension, finding Milō, changes
        nothing.

        Done by forgetting what the device was last sent, so the next cycle
        sends it the card through the usual path, to it alone, spacing and
        refusals included.

        **Holding none, it is sent one when it comes back** (`_welcome_back`):
        the `start` it was sent while away found its extension out of Milō's
        reach, so no token came of it.
        """
        moved = f"Device {device_id} {'back on' if here else 'left'} the LAN"
        if self._session_id is None:
            return
        held = [t for t in self._cards() if t.device_id == device_id]
        if held:
            logger.info(f"{moved} — sending its card again to wake it")
            for token in held:
                self._playing_card.pop(token.token, None)
                self._idle_card.pop(token.token, None)
        elif here:
            logger.info(f"{moved}, without a card — sending it one")
            self._returned[device_id] = float("-inf")
        else:
            self._returned.pop(device_id, None)
            return
        self._dirty.set()

    async def _welcome_back(self, state: Dict[str, Any]) -> None:
        """Open the card on the devices that came home without one.

        A `start` to that device alone, under the id of the session held, so
        the others are not woken for it. Refused, it goes again with a later
        cycle, spaced like a refused card.
        """
        carded = self._session_devices()
        now = time.monotonic()
        for device_id, not_before in list(self._returned.items()):
            if device_id in carded:
                del self._returned[device_id]
            elif now >= not_before:
                if await self._announce(self._session_id, state, only={device_id}):
                    del self._returned[device_id]
                    # It counts as this minute's re-announcement.
                    self._session_renewed_at = time.time()
                    self._knocks = 0
                else:
                    self._returned[device_id] = now + UPDATE_RETRY_S

    def _session_devices(self) -> Set[str]:
        """The devices the live session's `end` would be addressed to.

        A session with no token registered for it belongs to nobody this side
        can name, and an `end` for it would reach no one — so it is not this
        device's to close. A phone knows its own sessions and nobody else's,
        exactly as `drop_sessions_absent_from` is scoped.
        """
        return {t.device_id for t in self._cards()}

    def _cards(self) -> List[PushToken]:
        """The session token to address on each device: the newest it
        registered, whichever session it names. Empty while the session held
        has none.

        `_session_id` is the session this side opens, re-announces and dates
        things by; it is not the only one shown. Two devices can each hold
        their own — the app opens one, or registers again one it still holds —
        and feeding the held one alone left the other device's card on its last
        track, buttons included, with no `end` when the music stopped (ten
        minutes on 2026-12-19, an iPad waking beside the phone). Whichever one
        rule picks, one of the two is starved.

        Per device only the newest counts, for the reason `_adopt_reported_
        session` gives; and nothing registered before the last ending does,
        which is the same guard.
        """
        if self._session_id is None:
            return []
        cards: Dict[str, PushToken] = {}
        for token in self._registry.tokens_for_session(self._session_id):
            cards.setdefault(token.device_id, token)
        if not cards:
            return []
        for token in self._registry.newest_session_tokens(exclude=self._endings.keys()):
            held = cards.get(token.device_id)
            if token.registered_at >= self._session_cleared_at and (
                held is None or token.registered_at > held.registered_at
            ):
                cards[token.device_id] = token
        return list(cards.values())

    # =========================================================================
    # THE LOOP
    # =========================================================================

    async def _loop(self) -> None:
        while True:
            try:
                await self._dirty.wait()
                # A cycle leaves a window after the last one ended — at once
                # after a quiet spell — and, when a `source/state` waits, a
                # window after that state arrived: a source or station change
                # passes through "nothing is playing" for a second or two, and
                # that wait absorbs it. The deadline is read again after every
                # sleep, so a state change arriving while a level change or a
                # seek waits holds the push back instead of riding on the
                # shorter wait. A seek that moves the phase too (a CD's, which
                # reloads the disc) arrives as a `source/state`, and waits.
                #
                # Sleeping a full window before every push held the lock screen
                # ~1.2 s behind a −15/+30 press (measured from Milo-iOS,
                # 2026-09-25) and ~1.1 s behind a level change made on Milō:
                # the knob, the web UI, Milo-Mac (2026-09-26). It changes
                # nothing after the phone's own volume buttons: iOS redraws the
                # lock screen's bar 1 s after its own command and ignores
                # whatever lands meanwhile (measured 2026-09-27).
                while (wait := self._leaves_at() - time.monotonic()) > 0:
                    # Woken early when a state lifts the deadline, then the
                    # wait is read again: the cap still holds.
                    self._hurry.clear()
                    try:
                        await asyncio.wait_for(self._hurry.wait(), wait)
                    except asyncio.TimeoutError:
                        pass
                # Cleared after the sleep, not before it: what arrived during
                # the sleep rides on this push, which is what makes it
                # last-state-wins. Cleared before, it woke a second cycle a
                # window later that pushed the same state again.
                self._dirty.clear()
                self._settle_until = None
                # The window restarts when a push has left (`_deliver`), not
                # when a cycle ends: one that sent nothing — an update that
                # changed nothing on the card, a satellite flapping in the
                # multiroom — held the next press back for nothing.
                await self._publish()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Push cycle failed: {e}", exc_info=True)

    async def _clock_held(self) -> bool:
        """Is every push held until the wall clock is set? Then a wake is armed.

        Asked by both seams before anything else, so a cycle held here tries
        nothing, counts nothing and decides nothing — no `start`, no `end`, no
        refusal recorded against a device that was sent nothing. The cycle is
        simply run again once the clock may be set (`CLOCK_WAIT_S`), and the
        first one after it starts from the state as it is then.
        """
        if await self._apns.clock_synchronized():
            return False
        if not self._clock_wake_armed:
            self._clock_wake_armed = True
            self._bg.spawn(self._wake_for_the_clock(), label="clock-wait")
        return True

    async def _wake_for_the_clock(self) -> None:
        """Stir the coalescer once `CLOCK_WAIT_S` has passed. See `_clock_held`."""
        try:
            await asyncio.sleep(CLOCK_WAIT_S)
        finally:
            self._clock_wake_armed = False
        self._dirty.set()

    def _leaves_at(self) -> float:
        """When the next cycle may leave. See `_loop`."""
        at = self._quiet_since + MIN_PUSH_INTERVAL_S
        return at if self._settle_until is None else max(at, self._settle_until)

    async def _publish(self) -> None:
        if not self._apns.available or self._state_machine is None:
            return
        if await self._clock_held():
            return

        state = self._through_a_skip(self._state_machine.get_current_state())
        await self._publish_now_playing(state)
        await self._publish_widget()

    # =========================================================================
    # NOW PLAYING
    # =========================================================================

    async def _publish_now_playing(self, state: Dict[str, Any]) -> None:
        """Start, update or end the session, depending on what is playing.

        A session survives a pause — ending it would remove the play button at
        the moment someone reaches for it — and survives a source change: the
        session is "Milō is playing something", not "Milō is playing Spotify",
        so its id stays stable while the track and the source underneath move.

        It does NOT survive the source being left: `none` ends it at once
        (`_leaves_milo`).

        It opens on playback only. Opening on a mere choice of source was tried
        on 2026-09-25 and dropped the same day: the card had nothing on it to
        press. A card that outlives playback is another matter — it keeps the
        session through the gap, and what comes after needs no new `start`.
        """
        async with self._session_lock:
            await self._retry_endings(state)
            self._adopt_unless_quiet(state)
            if not self._has_active_source(state):
                await self._consider_ending(state)
                return

            self._idle_since = 0.0
            if self._session_id is not None and self._registry.tokens_for_session(self._session_id):
                self._session_had_token = True

            if self._session_id is None:
                await self._start_session(state)
            else:
                await self._welcome_back(state)
                await self._update_session(state)

    async def _consider_ending(self, state: Dict[str, Any]) -> None:
        """End only once nothing has been playing for a while.

        A gap is not an ending. Changing source, and changing station within
        radio, both pass through a moment where no source is active — the one
        thing the paragraph above promises a session survives. Acting on the
        first idle cycle broke that promise twice over: the card left the Lock
        Screen, and the `start` that followed two seconds later opened a session
        the app had never asked to be primary, which the system therefore did
        not show. Nothing came back until the app was relaunched.

        `switching` says so precisely but says it too briefly: a state change
        waits a window before its push, and by then the transition is usually
        over. It is kept because when it IS visible it is certain, and the
        delay covers the rest. A cycle that did not come from a state change —
        a re-check, a token landing — can still meet it, and returns: the state
        change that ends the switch stirs the loop again.

        The re-check has to be scheduled. This loop only runs on a bus event,
        and the event that mattered — the source going quiet — has already
        happened; without waking ourselves, a session would linger until
        something unrelated happened to stir the bus.

        On a quiet source nothing shortens the grace, not even a report from the
        running app (see `align_session_to_playback`), and nothing lengthens
        it: it counts from
        the first idle cycle after playback. Choosing another source shows that
        source's card for what is left of it, and no more (see
        `SESSION_IDLE_GRACE_S`).

        `none` ends the card at once (`_leaves_milo`), whether or not its token
        has landed: an `end` with nowhere to go yet is watched for one
        (`_send_end`).
        """
        if self._session_id is None:
            return
        if state.get("switching"):
            return
        if self._leaves_milo(state):
            await self._end_session(state)
            return

        now = time.time()
        if self._idle_since == 0.0:
            self._idle_since = now
            # What the phone shows now is playback's card, not an idle one.
            self._idle_card.clear()
            self._bg.spawn(self._wake_after(SESSION_IDLE_GRACE_S), label="idle-recheck")
        elif now - self._idle_since >= SESSION_IDLE_GRACE_S:
            await self._end_session(state)
            return

        await self._publish_paused(state)

    @staticmethod
    def _leaves_milo(state: Dict[str, Any]) -> bool:
        """Was the source left — `none` selected?

        Asked by `_consider_ending`, which serves both seams and has already
        stood aside during a switch. It ends the card at once, without the
        grace. For a day (2026-09-25) `none` showed Milō's own card for five
        minutes; the owner dropped it the same evening. Nothing on it could be pressed —
        `none` offers no command — and a card left on the Lock Screen after
        everything was stopped read as Milō still offering something to play,
        which is what he had asked to be rid of on 2026-09-22.

        Safe because a change of source never passes through `none`:
        `transition_to_source` assigns the target in the same locked block that
        raises `switching` (measured 2026-09-22, radio -> spotify: `starting`
        then `ready`, `none` in no sample). The gaps the grace exists for —
        a station change, a sender reconnecting — all happen under a selected
        source. Were that ever to change, leaving a source and changing source
        would become indistinguishable here and the card would blink on every
        switch.
        """
        return str(state.get("source") or "none") == "none"

    async def _publish_paused(self, state: Dict[str, Any]) -> None:
        """Say the music stopped, without saying the session did.

        Keeping the session through the gap is what stops the card from
        disappearing — but on its own it left the card claiming the previous
        source was still playing, because nothing is published while the state
        reads idle. The idle card is sent with `isPlaying` false, so it holds
        its place and tells the truth while the next source starts.

        **The card is always rebuilt from the state.** A source that stopped
        with something to resume shows what a play press would bring back; any
        other idle state shows its source's own card — name, dock icon, and
        who is sending (`payloads.source_card`).
        This used to guess from a copy of the last card for the sources with no
        resume point, because their idle state rebuilt as a media card with
        every field null; holding the previous track across an AirPlay sender
        reconnecting beat blanking. They have a card of their own now, and the
        copy had already been measured wrong once (radio → spotify, 2026-09-20:
        the radio track held, paused, under a source with nothing to play).

        **Re-sent only when it changes.** Every idle cycle lands here — a
        source chosen inside the grace has to reach the phone as its own
        card — and the app's report calls in every couple of seconds, so
        the card is compared, per device, with the last one Apple took for it,
        timestamp aside, and an idle cycle that changes nothing spends no push
        (`_send_changed`).

        Ending instead of showing would be the wrong trade and it has been
        measured: a session opened afterwards by a push has never been in the
        foreground, so it cannot ask to be system primary, and nothing comes
        back until the app is relaunched. See `_consider_ending`.

        **No token yet: knock again** (`_knock`), as `_update_session` does and
        for its reason — only a woken extension can register one, and only a
        `start` wakes it without a token — unless the phone rebooted and the
        session died with it. A session that goes quiet before its
        token has landed lives on this path, so without the knock a missed
        registration left it with no `update` and, at the end of the grace,
        no `end` to reach it.
        """
        if self._session_id is None:
            return
        cards = self._cards()
        if not cards:
            await self._knock(state)
            return
        self._session_had_token = True
        await self._send_cards(cards, state, self._idle_card, paused=True)

    async def _wake_after(self, delay: float) -> None:
        """Stir the coalescer once, `WAKE_MARGIN_S` past `delay`. See
        `_consider_ending`."""
        await asyncio.sleep(delay + WAKE_MARGIN_S)
        self._dirty.set()

    def _adopt_unless_quiet(self, state: Dict[str, Any]) -> None:
        """`_adopt_reported_session`, for both seams, unless nothing plays and
        the session held has a token.

        Quiet with none held: after a restart, adopting is the only way `none`
        or the grace reaches the card still up. Quiet over one held with a
        token there is nothing to gain: the newer session is fed and ended
        beside it (`_cards`), and swapping would hand it what is left of a
        grace that is not its own.

        Over a TOKENLESS one, yes. No `end` could reach it anyway, and holding
        it is what stranded the phone on 2026-10-30: the app and this side each
        opened a session for the same playback start (11:34:10-11), the radio
        stopped seven seconds later, and this path never looked again — five
        minutes of re-announcing a session iOS never issued a token for, while
        the app's session, token registered, got not one `update`. A level
        changed on Milo-Mac never reached the lock screen, and the next press
        there started from a stale bar.
        """
        if (
            self._has_active_source(state)
            or self._session_id is None
            or not self._registry.tokens_for_session(self._session_id)
        ):
            self._adopt_reported_session()

    def _adopt_reported_session(self) -> None:
        """Follow the session the device holds, whoever opened it.

        A session has two possible origins — a push to the push-to-start token,
        or `RemoteMediaSession.start` in the app while it runs — and only one of
        them can be the session the system shows. Minting an id here and never
        looking again made this side certain of a session the phone had already
        replaced: `token_for_session` answered None on every cycle and
        `_update_session` returned in silence, for as long as playback lasted.
        Measured 2026-09-19 — fifteen session tokens registered, not one of them
        for an id this file had minted, and not one `update` push ever sent.

        The rule is the freshest registration wins, because that is the most
        recent thing the device has said about which session exists. Three
        guards keep it from following a ghost:

        * nothing registered before the last ending is followed. `_end_session`
          clears the id, and the token it could be adopted from outlives it by
          a moment — so the very next cycle re-adopted the session this service
          had itself just closed. Measured 2026-09-19: "session 96D8F08F
          ended" at 17:04:06, "session 96D8F08F adopted (was None)" at
          17:04:08, and never a `start` again;
        * a session whose token is registered more recently than the newest is
          kept — ours is the live one and the other is a leftover;
        * a session we have just started is kept for `START_REPORT_GRACE_S`
          even though nothing is registered for it yet. Its token takes a
          second round trip to come back, and without this window every start
          would be overwritten by the previous session's leftover token before
          the device had a chance to answer. A leftover is registered BEFORE
          the start, so the window does not hold against a token registered
          after it: that is a session the phone opened meanwhile — the app
          opening its own for the same playback start (2026-10-30,
          `24ABE459` registered at 11:34:10.904, `b37c8445` started at
          11:34:11.196 and kept for a minute against it).

        And a session this side ended is never followed back while it is
        watched (`_endings`) — even registered again after the ending, which
        the app does on every launch, or registered late by another device;
        the first guard cannot tell either from a new session. It is left out
        of the search, so a real session registered just before it is still
        found. Following it re-opened, with an `update` or a re-announced
        `start`, the card that was being closed.

        **A token read from the file at boot is not trusted to name a live
        session** (`registered_before_start`). After a restart, a session the phone still
        shows and one it dropped long ago — a reinstall, iOS reclaiming the
        card — leave the same token in the registry, and nothing here can tell
        them apart. Adopting is what keeps a live card through a restart
        (measured), so it stays; but such a session is marked unconfirmed, and
        its first push while playing is a `start` under the same id rather than
        an `update` (`_update_session`). Alive, the phone rebuilds it in place
        — what a re-announcement already does; gone, the `start` opens it
        again. Updates used to go to a dead session for as long as playback
        lasted, and the card only came back when the app was opened (measured
        2026-09-20).
        """
        newest = self._registry.newest_session_token(exclude=self._endings.keys())
        if newest is None or newest.session_id == self._session_id:
            return

        if newest.registered_at < self._session_cleared_at:
            return

        if self._session_id is not None:
            ours = self._registry.token_for_session(self._session_id)
            if ours is not None and ours.registered_at >= newest.registered_at:
                return
            if (
                ours is None
                and newest.registered_at < self._session_started_at
                and time.time() - self._session_started_at < START_REPORT_GRACE_S
            ):
                return

        self._watch_abandoned_start()
        unconfirmed = self._registry.registered_before_start(newest.token)
        logger.info(
            f"Now Playing session {newest.session_id} adopted "
            f"(was {self._session_id})"
            + (" — read at boot, to re-announce" if unconfirmed else "")
        )
        self._session_id = newest.session_id
        self._session_started_at = newest.registered_at
        self._session_renewed_at = 0.0
        self._knocks = 0
        self._session_had_token = True
        self._unconfirmed = newest.session_id if unconfirmed else None

    def _watch_abandoned_start(self) -> None:
        """Watch the session being swapped away from, when this side started it
        and nothing was ever registered for it.

        It has a card up somewhere — the `start` went to every push-to-start
        token, the iPad's included — and a token may still land for it. Left
        unwatched, that late token became the newest registration and the
        playing path swapped back to it, starving the session the phone shows
        (the split of 2026-10-30, by the other door), and its card never got
        an `end`. Watched, it is excluded from adoption and gets the `end` as
        soon as a token lands.

        Never knocked on: a `start` for it goes to every device, and on the
        phone that opened its own session it would raise the rival card again
        — which is how the 30/10 card took the screen.
        """
        old = self._session_id
        if old is None or self._session_had_token or old == self._unconfirmed:
            return
        now = time.time()
        self._endings[old] = _Ending(until=now + END_WATCH_S, knock=False)
        self._bg.spawn(self._wake_after(END_WATCH_S), label="end-watch")
        logger.info(f"Now Playing session {old} abandoned for the reported one, watched for its end")

    async def _start_session(self, state: Dict[str, Any]) -> None:
        """Wake a session on the phone through the push-to-start token.

        The id is minted here because the backend is what knows a session began;
        the app learns it from this payload and reports back the session token
        that `update` and `end` then use.
        """
        # Stamped when decided, not when Apple answered: a token registered
        # while the `start` was in flight is the phone's own session, not a
        # leftover (`_adopt_reported_session`). Measured 2026-10-30, the app's
        # landed 0.3 s before this send returned. At entry, with no `await`
        # since the caller's adoption pass: whatever registered before this
        # instant, that pass saw — the registry stamps a token at the moment
        # it becomes visible (`register`), not when its request arrived.
        decided_at = time.time()
        targets = self._registry.tokens_for(PushTokenKind.PUSH_TO_START)
        if not targets:
            return

        session_id = str(uuid.uuid4())
        payload = now_playing_payload(
            "start", session_id, await self._build_attributes(session_id, state)
        )
        if await self._send_all(targets, payload, "nowplaying"):
            self._session_id = session_id
            self._session_started_at = decided_at
            self._session_renewed_at = 0.0
            self._knocks = 0
            self._session_had_token = False
            self._unconfirmed = None
            self._bg.spawn(self._wake_if_tokenless(session_id), label="token-wait")
            logger.info(f"Now Playing session {session_id} started")

    async def _update_session(self, state: Dict[str, Any]) -> None:
        if self._session_id == self._unconfirmed and self._registry.tokens_for(
            PushTokenKind.PUSH_TO_START
        ):
            # Adopted from a token read at boot: a `start` under the same id,
            # which rebuilds it if alive and reopens it if gone. See
            # `_adopt_reported_session`. Only settled once Apple took it; a
            # refusal is tried again rather than feed a session that may be
            # dead — at once the first time, then spaced like any
            # re-announcement, or a 429 was answered by a `start` per cycle.
            # With no push-to-start token left (purged since the adoption)
            # there is nothing to re-announce to, and it is fed updates below
            # rather than frozen for as long as playback lasts.
            if await self._renew_start(state, now_due=self._session_renewed_at == 0.0):
                self._unconfirmed = None
            return
        cards = self._cards()
        if not cards:
            # No token yet. Keep the session, and knock again — unless the
            # phone that held it rebooted, and the session died with it.
            #
            # Dropping it is wrong — that was tried, and it turned a late
            # registration into a second, rival session: `8a3983dc` abandoned at
            # 18:15:23 on 2026-09-19, `95a95ca2` started two seconds later, the
            # phone holding both, the system showing one and this service
            # feeding the other.
            #
            # But waiting in silence is wrong too, and for a reason that only
            # showed up once the whole path finally ran. **The wait can never
            # end on its own.** The extension is woken by `update` pushes; Milō
            # sends none without a token; only the woken extension can supply
            # one. Measured 2026-09-19:
            #
            #     18:52:58  extension  SESSION CONSTRUITE a0297239-…
            #     18:53:00  extension  token de session : Milō injoignable
            #        …      98 seconds, no push of any kind
            #     18:54:38  app        POST /api/push/tokens   ← app came forward
            #
            # The extension's own attempt is one mDNS lookup inside a three
            # second budget, and it misses often enough to matter. The fallback
            # — the extension leaves the token in the shared container and the
            # app posts it — only runs while the app is in the foreground, which
            # on a locked phone is never. Between the two, the card stayed dark
            # for as long as nobody opened the app.
            #
            # `start` is the one message that reaches the phone without a
            # session token, so it is what breaks the deadlock: re-sent to the
            # push-to-start token, it wakes the extension again, and each wake is
            # a fresh chance for the registration to land. Carrying the SAME
            # session id is what makes it a retry rather than a second session —
            # the phone rebuilds that session, and this service keeps addressing
            # the one it already knows.
            await self._knock(state)
            return
        await self._send_cards(cards, state, self._playing_card)

    async def _send_cards(self, cards: List[PushToken], state: Dict[str, Any],
                          taken: Dict[str, Any], *, paused: bool = False) -> None:
        """Send each device the card of the session it shows (`_cards`), if it
        moved. `paused` for the quiet path (`_publish_paused`).

        Nothing on the card moved: no push. A satellite dropping and
        rejoining the multiroom every two seconds (Sofa, 2026-11-08, 17:18 to
        17:22) emits a `volume_changed` each time with the level unchanged,
        and each one was an update identical to the last: ~30 pushes a
        minute of the budget the module docstring is about, and a next press
        landing after one waited out the window. The timestamp counts only
        with an anchor on a playing card; without one it is the moment of
        building. Compared per device (`_send_changed`): one that just
        registered gets its first one, and one Apple refused gets it again once
        spaced.

        What was kept for tokens no longer addressed is dropped here, so a
        session's tokens do not pile up after it ends.
        """
        addressed = {t.token for t in cards}
        for kept in (taken, self._update_refused):
            for token in [k for k in kept if k not in addressed]:
                del kept[token]
        anchored = not paused and bool((state.get("session") or {}).get("position"))
        for session_id in dict.fromkeys(t.session_id for t in cards):
            attributes = await self._build_attributes(session_id, state)
            if paused:
                # Forced, never read off the state. The quiet path has one
                # thing to say and a source that is not active can still carry
                # `is_playing` — Bluetooth's AVRCP feed publishes a transport
                # whether or not BlueALSA calls the source active — which would
                # put a card the music has left back into playing, with a
                # position iOS extrapolates.
                attributes["isPlaying"] = False
            card = {k: v for k, v in attributes.items() if anchored or k != "timestamp"}
            await self._send_changed(
                [t for t in cards if t.session_id == session_id], card, taken,
                now_playing_payload("update", session_id, attributes),
            )

    async def _send_changed(self, targets, card, taken: Dict[str, Any],
                            payload: Dict[str, Any]) -> None:
        """Send `payload` to the devices whose card is not `card` yet.

        `taken` holds, per session token, the last card of its kind Apple took
        for that token. **A card is recorded as shown only for the devices
        Apple took it for.** It was recorded for every target as soon as one
        of them took it: a phone and an iPad on one session, the iPad refused
        for a reason that may pass (a 429, a 5xx, its environment's host
        unreachable), and every identical cycle after it was skipped — the
        iPad's Lock Screen kept the previous track and cover until the card
        next changed, often for the rest of the song. A refused device is now
        one whose entry did not move, so it is sent the card again, to it
        alone — and a wake is armed for it (`UPDATE_RETRY_S`), since nothing
        on the bus may come before the next track. A token Apple calls dead is
        purged by `_deliver` and leaves the targets.

        **The same card waits out the spacing.** This is reached outside the
        loop's window too — the app's report every couple of seconds lands in
        `_publish_paused` — and the bus can start a cycle per event with an
        identical card (a satellite flapping in the multiroom): sent again on
        each, a device answering 429 got a push per report. So a refused
        device is sent the card it refused no sooner than `UPDATE_RETRY_S`
        after the refusal, whoever calls in; a card that changed goes at once.
        """
        now = time.monotonic()
        due = []
        for target in targets:
            if taken.get(target.token) == card:
                continue
            refused = self._update_refused.get(target.token)
            if refused is not None and refused.card == card and now < refused.not_before:
                continue
            due.append(target)
        if not due:
            return
        delivered, dead, reasons = await self._deliver(due, payload, "nowplaying")
        for token in delivered:
            taken[token] = card
        for token in (*delivered, *dead):
            self._update_refused.pop(token, None)
        for target in due:
            if target.token in delivered or target.token in dead:
                continue
            refused = self._update_refused.get(target.token)
            if refused is None:
                refused = self._update_refused[target.token] = _Refused(
                    card=card, not_before=now + UPDATE_RETRY_S
                )
            else:
                refused.card, refused.not_before = card, now + UPDATE_RETRY_S
                refused.count += 1
            if refused.count > UPDATE_ATTEMPTS:
                if refused.count == UPDATE_ATTEMPTS + 1:
                    logger.warning(
                        f"Now Playing session {target.session_id}: update never "
                        f"taken by device {target.device_id} after "
                        f"{UPDATE_ATTEMPTS} retries ({reasons[target.token]}) "
                        "— left to the next cycle"
                    )
                continue
            if refused.armed:
                continue
            refused.armed = True
            self._bg.spawn(self._retry_update_when_due(refused), label="update-retry")
            logger.warning(
                f"Now Playing session {target.session_id}: update refused for "
                f"device {target.device_id} ({reasons[target.token]}), retrying "
                f"in {UPDATE_RETRY_S:.0f}s (attempt {refused.count}/{UPDATE_ATTEMPTS})"
            )

    async def _retry_update_when_due(self, refused: _Refused) -> None:
        """Stir the coalescer once the refused card may go again. Read again
        after every sleep: a refusal meanwhile moves the time. See
        `_send_changed`."""
        try:
            while (wait := refused.not_before - time.monotonic()) > 0:
                await asyncio.sleep(wait)
        finally:
            refused.armed = False
        self._dirty.set()

    async def _knock(self, state: Dict[str, Any]) -> None:
        """No token yet for the session held: let it go if the phone that held
        it rebooted — the session died with it — else re-announce it.

        Shared by the playing path (`_update_session`, whose comment says why
        both) and the quiet one (`_publish_paused`). Never reached on `none`,
        which ends the session instead.
        """
        if self._registry.was_lost_to_reboot(self._session_id):
            logger.info(
                f"Now Playing session {self._session_id} died with the phone "
                "that held it — let go"
            )
            self._forget_session()
            return
        await self._renew_start(state)

    async def _wake_if_tokenless(self, session_id: str) -> None:
        """Stir the coalescer once a re-announcement is due, if still needed.

        The knock only happens on a cycle, and while nothing plays nothing
        makes one: without this, a session whose token never landed was never
        re-announced, and the grace ended it with no token to send the `end`
        to. Nothing is stirred once the token has landed — that is
        `session_token_registered`'s — so a start that goes well costs no
        extra cycle. An ended session being knocked on counts too
        (`_send_end`).
        """
        held = session_id == self._session_id
        await asyncio.sleep(
            (self._knock_spacing() if held else START_REPORT_GRACE_S) + WAKE_MARGIN_S
        )
        waiting = session_id == self._session_id or (
            session_id in self._endings and self._endings[session_id].knock
        )
        if waiting and not self._registry.tokens_for_session(session_id):
            self._dirty.set()

    def _knock_spacing(self) -> float:
        """How long after the last `start` the session held may be sent
        another. See `KNOCKS_AT_FIRST_PACE`."""
        doublings = max(0, self._knocks - KNOCKS_AT_FIRST_PACE + 1)
        return min(START_REPORT_GRACE_S * 2 ** doublings, KNOCK_MAX_S)

    def _hasten_knocks(self) -> None:
        """Take the re-announcements back to their first pace, with a wake of
        their own: the one pending may be minutes away."""
        self._knocks = 0
        if self._session_id is not None and not self._cards():
            self._bg.spawn(self._wake_if_tokenless(self._session_id), label="token-wait")

    async def _renew_start(self, state: Dict[str, Any], now_due: bool = False) -> bool:
        """Re-send `start` for the session we hold, to shake a token loose —
        or, `now_due`, to re-announce a session adopted across a restart.
        True when Apple took it.

        Spaced rather than sent every cycle: each one wakes an app extension and
        spends APNs budget, and the token it is fishing for needs a moment to
        come back. `START_REPORT_GRACE_S`, the first pace, is the same window
        `_adopt_reported_session` gives a fresh start before letting a leftover
        overrule it, so a renewal cannot be mistaken for a session the device
        chose; unanswered, they space out (`_knock_spacing`). A session
        adopted across a restart is re-announced at once: it has had all the
        time it needed.
        """
        now = time.time()
        waited_since = max(self._session_renewed_at, self._session_started_at)
        if not now_due and now - waited_since < self._knock_spacing():
            return False
        self._session_renewed_at = now
        self._knocks += 1
        # Each device under the session it shows: another's would raise a
        # second card beside its own.
        shown = {t.device_id: t.session_id for t in self._cards()}
        taken = False
        for session_id in dict.fromkeys((self._session_id, *shown.values())):
            others = {d for d, other in shown.items() if other != session_id}
            only = None if session_id == self._session_id else set(shown) - others
            if await self._announce(session_id, state, only=only, but=others):
                taken = True
        if not taken:
            return False
        logger.info(
            f"Now Playing session {self._session_id} re-announced — "
            + ("adopted across a restart" if self._session_id == self._unconfirmed
               else "still no token for it")
        )
        return True

    async def _announce(self, session_id: str, state: Dict[str, Any], *,
                        only: Optional[Set[str]] = None,
                        but: Collection[str] = ()) -> bool:
        """Send `start` under an id the phone may already hold, to every device
        that takes one, or `only` some, `but` some. True when Apple took it.

        The phone rebuilds a session it holds and opens one it does not, and
        either way the extension wakes and registers the session's token. Not
        playing when nothing is, whatever the state carries: Bluetooth's AVRCP
        feed can publish a transport while the source is not active (see
        `_publish_paused`), and a `start` saying playing puts a position iOS
        extrapolates on a card the music has left. Nor for an ended session
        knocked on (`_send_end`): what plays
        now is the next session's, and saying so raised a second card,
        playing, beside the real one.
        """
        targets = [
            t for t in self._registry.tokens_for(PushTokenKind.PUSH_TO_START)
            if (only is None or t.device_id in only) and t.device_id not in but
        ]
        if not targets:
            return False
        attributes = await self._build_attributes(session_id, state)
        if session_id in self._endings or not self._has_active_source(state):
            attributes["isPlaying"] = False
        if not await self._send_all(
            targets, now_playing_payload("start", session_id, attributes), "nowplaying"
        ):
            return False
        self._bg.spawn(self._wake_if_tokenless(session_id), label="token-wait")
        return True

    def _forget_session(self) -> None:
        """Let go of the session held, with everything kept about it.

        One place, so an ending and a let-go cannot drift apart: a let-go that
        kept `_idle_since` ended the next adopted session on sight, its grace
        already spent.
        """
        self._session_id = None
        self._unconfirmed = None
        self._session_had_token = False
        self._session_started_at = 0.0
        self._session_renewed_at = 0.0
        self._knocks = 0
        self._returned.clear()
        self._session_cleared_at = time.time()
        self._idle_since = 0.0
        self._idle_card.clear()
        self._playing_card.clear()
        self._update_refused.clear()

    async def _end_session(self, state: Dict[str, Any]) -> None:
        """Close the session, and drop the token that could only address it.

        A session token dies with its session — it is the one kind of token
        whose death this side witnesses rather than learns from a 410. Leaving
        it behind is what let fifteen of them pile up in the registry, and what
        made `_adopt_reported_session` able to follow a session that no longer
        existed.

        The session is forgotten at once, whatever Apple answers and whether or
        not its token has landed: the next playback opens a new one for every
        device. Delivering its `end` is `_send_end`'s business, apart from it.

        A device showing another session than the one held (`_cards`) gets the
        `end` of its own.
        """
        session_id, knock = self._session_id, not self._session_had_token
        others = {t.session_id for t in self._cards()} - {session_id}
        self._forget_session()
        if session_id:
            now = time.time()
            # A knock waits a full spacing first: the `start` that opened the
            # card went out moments ago, and its token may still be on its way.
            self._endings[session_id] = _Ending(
                until=now + END_WATCH_S, knock=knock, knocked_at=now if knock else 0.0
            )
            self._bg.spawn(self._wake_after(END_WATCH_S), label="end-watch")
            if knock:
                self._bg.spawn(self._wake_if_tokenless(session_id), label="token-wait")
            for other in others:
                self._endings[other] = _Ending(until=now + END_WATCH_S, knock=False)
            for ended in (session_id, *others):
                await self._send_end(ended, state)
        logger.info(f"Now Playing session {', '.join(filter(None, (session_id, *others)))} ended")

    async def _send_end(self, session_id: str, state: Dict[str, Any]) -> None:
        """Deliver an ended session's `end` to every token it has, for as long
        as it is watched (`END_WATCH_S`).

        **A token is only dropped once its device has the `end`**, or Apple has
        called it dead. They used to be dropped whatever Apple answered, and a
        refused `end` left the card on the Lock Screen with nobody left to
        close it: the app no longer ends sessions. A refused token stays
        registered and is sent the `end` again no sooner than `END_RETRY_S` —
        whatever else calls in meanwhile, the app's report every couple of
        seconds included — and let go after `END_ATTEMPTS`.

        **Watched, not just retried.** A token registered for it later — one
        that had not landed, another device's arriving late, the app
        re-registering on launch — gets the `end` too. Registering stirs this
        side (`session_token_registered`), so it goes at once.

        **Knocked on, when nothing was ever registered for it** — `none` chosen
        seconds after a `start` whose registration missed. Its card is up, and
        nothing wakes the extension into registering the token the `end` needs
        but a `start`: sent here, spaced by `START_REPORT_GRACE_S`, not
        playing. The token it gets registered brings the `end` straight after.

        Kept apart from `_session_id` on purpose: a session held open for its
        `end` would carry on for the devices that refused it and not for the
        ones that took it. `_adopt_reported_session` never follows a watched
        session back.
        """
        ending = self._endings.get(session_id)
        if ending is None:
            return
        now = time.time()
        targets = self._registry.tokens_for_session(session_id)
        if now >= ending.until:
            del self._endings[session_id]
            for target in targets:
                await self._registry.unregister(target.token)
            if targets or ending.knock:
                logger.warning(
                    f"Now Playing session {session_id}: no end reached "
                    f"{len(targets) or 'its'} device(s) — let go"
                )
            return
        if not targets:
            if ending.knock and now - ending.knocked_at >= START_REPORT_GRACE_S:
                ending.knocked_at = now
                await self._announce(session_id, state)
            return
        if now < ending.not_before:
            return
        ending.knock = False

        delivered, dead, reasons = await self._deliver(
            targets, now_playing_payload("end", session_id), "nowplaying"
        )
        for token in delivered:
            await self._registry.unregister(token)
        waiting = [t for t in targets if t.token not in delivered and t.token not in dead]
        if not waiting:
            ending.refused = 0
            return
        why = ", ".join(sorted({reasons[t.token] for t in waiting}))

        ending.refused += 1
        if ending.refused < END_ATTEMPTS:
            ending.not_before = now + END_RETRY_S
            self._bg.spawn(self._wake_after(END_RETRY_S), label="end-retry")
            logger.warning(
                f"Now Playing session {session_id}: end refused for "
                f"{len(waiting)} device(s) ({why}), retrying in {END_RETRY_S:.0f}s "
                f"(attempt {ending.refused}/{END_ATTEMPTS})"
            )
            return
        for target in waiting:
            await self._registry.unregister(target.token)
        ending.refused = 0
        logger.warning(
            f"Now Playing session {session_id}: end never taken by "
            f"{len(waiting)} device(s) after {END_ATTEMPTS} attempts ({why}) — let go"
        )

    async def _retry_endings(self, state: Dict[str, Any]) -> None:
        """Deliver what the watched sessions still owe. See `_send_end`."""
        for session_id in list(self._endings):
            await self._send_end(session_id, state)

    async def _build_attributes(self, session_id: str, state: Dict[str, Any]) -> Dict[str, Any]:
        """Project the published state into the attributes the card draws."""
        return build_attributes(
            session_id=session_id,
            state=state,
            devices=await self._devices(),
        )

    async def _devices(self) -> List[NowPlayingDevice]:
        """One slider per room the phone can actually move, and no others.

        The level is normalized here rather than on the phone: only this side
        knows `volume_limits`, and they move.

        `available` and `volume_control` are the SAME two filters
        `global_volume_db` averages over, and they are applied for that reason.
        A speaker that is off, or a client driving an external amp, has a level
        Milō does not count; drawing it anyway gave the lock screen a handle
        that moves nothing and, worse, a different set from the one Milō calls
        the house volume — and the phone reconstructs a master gesture by
        averaging the sliders it was given, so the two averages named different
        numbers. It also put the app at odds with itself: awake, it builds this
        list from `/api/volume/state` and filters on exactly these two flags,
        so a sleeping phone was shown speakers a waking one dropped.
        """
        if not self._volume_service:
            return []

        volume_state = await self._volume_service.get_volume_state()
        config = self._volume_service.volume_config
        names = (
            {mac: c.name for mac, c in self._client_registry.get_all_clients().items()}
            if self._client_registry else {}
        )
        return [
            NowPlayingDevice(
                id=mac,
                name=names.get(mac, mac),
                volume=config.normalize(client.volume_db),
            )
            for mac, client in sorted(volume_state.clients.items())
            if client.available and client.volume_control
        ]

    # =========================================================================
    # WIDGET
    # =========================================================================

    async def _publish_widget(self) -> None:
        """Push only when what a widget draws has actually changed.

        A widget draws one thing that depends on Milō: the logo, dimmed while
        Milō is not both reachable and driveable. It draws neither the source,
        the track nor the play state — `MiloWidgetEntry` carries a
        `MiloWidgetData` and a `showVolume` flag, and nothing else reaches the
        view. `MiloWidgetData.sourceName`/`.availableSources` were deleted
        upstream as dead on 2026-09-20, and this side kept spending a push per
        track and per ACTIVE/READY flip for them.

        Nor does it draw the level, and that has to be stated precisely because
        it reads as a budget question and is not one. `showVolume` is true only
        inside a 5 s window, and the only writers of that window are the
        widget's own +/- buttons. A push arriving because a knob turned in the
        room re-renders the logo, not the digits — so pushing the level buys no
        pixel at any budget. The press that WOULD show digits reloads the
        timeline itself and re-reads the level from Milō before drawing it.
        """
        signature = await self._signature()
        if signature == self._widget_signature:
            return

        targets = self._registry.tokens_for(PushTokenKind.WIDGET)
        if not targets:
            self._widget_signature = signature
            return

        # Recorded only once Apple has taken it. This used to be stamped before
        # the send and the result dropped, which was survivable while the
        # signature moved on every track change — the next track retried it by
        # accident. It no longer moves on anything but a rare flip, so a push
        # lost to a transient failure would be lost for good, and the thing it
        # was carrying is a logo left in the wrong state until WidgetKit's own
        # refresh. The retry costs nothing extra in the normal case: it is the
        # same coalesced cycle, and `_send_all` already purges a token Apple
        # calls dead rather than retrying it forever.
        if await self._send_all(targets, widget_payload(), "widgets", priority=5):
            self._widget_signature = signature

    async def _signature(self) -> tuple:
        """Is the logo lit — the whole of what a widget draws from this state.

        `any_volume_control` is the half of the widget's own
        `isReady = isConnected && canControlVolume` that this side can observe.
        Note the short-circuit it is read through: while the local client holds
        volume control the value is pinned True whatever the satellites do, so
        on a unit that is not a DAC this signature is constant and the only
        widget push left is the one the paragraph below describes. It moves on
        a DAC-configured unit, where it is also the only thing that can dim the
        logo for a reason Milō knows.

        What wakes the coalescer for it is `VolumeChanged`, and every flip of it
        is one: VolumeService publishes the volume state again on each registry
        event that changes it — a client connecting or dropping, `volume_control`
        changed by `PATCH /api/multiroom/clients/{mac}`. The drop and the
        `volume_control` change published nothing until 2026-09-28, and left
        both the logo and the Dock, which reads `any_volume_control` too, stale.
        The fix belonged in those paths, not in a wider `TRIGGERS`, which would
        wake this loop for events that change nothing a widget draws.

        The other half cannot be pushed while it is false: a unit that is not
        reachable is not sending anything either. Coming back needs no hook and
        deliberately does not get one — `_widget_signature` starts None, so the
        first publish after a restart pushes whatever it finds and the logo
        relights without waiting out the widget's 5-minute unreachable retry. A
        boot push would be delivered opportunistically, which is a weaker
        guarantee than the retry it would be racing.

        Read through the volume service, because the broadcast state does not
        carry it. Wired without one, the signature is constant and nothing is
        pushed past the first cycle — the same fail-open this service already
        applies to a missing signing key.
        """
        if self._volume_service is None:
            return ()
        volume_state = await self._volume_service.get_volume_state()
        return (volume_state.any_volume_control,)

    # =========================================================================
    # DELIVERY
    # =========================================================================

    async def _send_all(self, targets, payload: Dict[str, Any], push_type: str,
                        priority: int = 10) -> bool:
        """Send to each target, purge the ones APNs called dead. True if any landed."""
        delivered, _, _ = await self._deliver(targets, payload, push_type, priority)
        return bool(delivered)

    async def _deliver(self, targets, payload: Dict[str, Any], push_type: str,
                       priority: int = 10) -> Tuple[List[str], List[str], Dict[str, str]]:
        """`_send_all`, saying which tokens Apple took, which it called dead,
        and why it refused each of the rest.

        The rest — refused for a reason that may pass — is what `_send_end`
        and `_send_changed` send again, naming the reason in their logs.
        """
        results = await asyncio.gather(*(
            self._apns.send(t, payload, push_type, priority=priority) for t in targets
        ))
        if push_type == "nowplaying":
            # The device's report sends outside the loop: its `start` is what
            # makes the phone register the token that stirs the next cycle,
            # which would otherwise leave a fraction of a second behind it.
            self._quiet_since = time.monotonic()

        delivered, dead, refused = [], [], {}
        for target, result in zip(targets, results):
            if result.ok:
                delivered.append(target.token)
            elif result.dead:
                dead.append(target.token)
                await self._registry.purge(
                    target.token, invalidated_at=result.invalidated_at
                )
            else:
                refused[target.token] = (
                    f"{result.status} {result.reason}".strip() if result.status
                    else result.reason or "no answer"
                )

        if push_type == "nowplaying" and delivered:
            self._shown(payload, delivered)

        # Stamped only for the ones Apple accepted. `last_push_at` is the only
        # way an operator reading push_tokens.json can tell a token that is
        # idle from one that is broken, and stamping a refused send would make
        # it say the opposite of what happened.
        if delivered:
            await self._registry.mark_pushed(delivered)
        return delivered, dead, refused

    def _shown(self, payload: Dict[str, Any], delivered: List[str]) -> None:
        """Apple took this Now Playing push: it is what the card shows now.

        Read here and only here, so a cycle that was refused, knocked or sent
        nothing never makes this side believe the phone moved on. And it clears
        the update dedupe of the devices that took it: a paused card or a
        `start` sent since is what an identical update must now be compared
        with, not the last update. An `update` clears only the tokens it
        reached — a device that refused a paused card still shows the playing
        one. A `start` (addressed to the push-to-start tokens, which name no
        session token) rebuilds the card and an `end` closes it, so either
        clears every device's.
        """
        aps = payload.get("aps") or {}
        if aps.get("event") == "update":
            for token in delivered:
                self._playing_card.pop(token, None)
        else:
            self._playing_card.clear()
        if aps.get("event") == "end":
            self._card_track, self._card_playing = None, False
            return
        attributes = aps.get("attributes") or {}
        self._card_track = self._track_of(attributes)
        self._card_playing = bool(attributes.get("isPlaying"))

    @staticmethod
    def _has_active_source(state: Dict[str, Any]) -> bool:
        """Something is playing when the selected source holds a session."""
        source = state.get("source")
        return bool(source) and str(source) != "none" and state.get("session") is not None
