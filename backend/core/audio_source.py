# backend/core/audio_source.py
"""BaseAudioSource - base class for all audio sources."""
from typing import Awaitable, Callable, Dict, Any, List, Optional, Tuple, Type
from abc import ABC, abstractmethod
from collections import deque
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from enum import Enum
import asyncio
import logging
import time

from pydantic import BaseModel, ValidationError

from backend.core.models.audio_state import AudioSource, NetworkRequirement
from backend.core.models.audio_wire import (
    PositionAnchor, ResumeView, SessionView, SourceView,
)
from backend.core.models.session import (
    Anchor, CommandScope, DaemonSnapshot, EndReason, IdlePolicy, IllegalTransition,
    Phase, ReroutePolicy, ResumePoint, ResumePolicy, Session, check_end, event_towards,
)
from backend.core.models.ws_events import (
    SourceError,
    SourceErrorCleared,
    SourceErrorReason,
    SourceSessionEnded,
)
from backend.shared.background import BackgroundTaskSet
from backend.shared.pidfd import ProcessWatch
from backend.shared import timing

logger = logging.getLogger(__name__)


def _format_validation_error(cmd: str, error: ValidationError) -> str:
    """Flatten a Pydantic ValidationError into a single human-readable line.

    Drops the pydantic doc URL / input echo / model name that str(error) carries,
    keeping only the offending field(s) and reason — used as the command's error
    message (surfaced by run_source_command as the HTTP 400 detail, and logged).
    """
    details = "; ".join(
        f"{'.'.join(map(str, err['loc'])) or '(root)'}: {err['msg']}"
        for err in error.errors()
    )
    return f"Invalid parameters for '{cmd}': {details}"


# === The actor's mail ===
#
# Everything that touches a source's state is a message, handled one at a time
# by the source's own task. A check made before an await is then still true
# after it — the property four separate races lacked.
# Feeds (what a player or a daemon announces) and results (work done elsewhere)
# join the same mailbox: a callback never touches the source, it posts.

class LifecycleStep(str, Enum):
    START = "start"
    STOP = "stop"
    RELEASE = "release"   # multiroom reroute: let go of the ALSA device
    ACQUIRE = "acquire"   # multiroom reroute: take it back under the new mode


@dataclass(eq=False)
class Command:
    name: str
    params: Optional[BaseModel]


@dataclass(eq=False)
class Lifecycle:
    step: LifecycleStep


@dataclass(eq=False)
class Timer:
    """A named timer's expiry ("idle" is the pause timer). `token` is the arming
    it came from: a timer disarmed or re-armed since makes the message stale,
    and it is dropped."""
    token: object
    name: str = "idle"


@dataclass(eq=False)
class Query:
    """A metadata re-read for a state request. Posted only to an idle source."""


@dataclass(eq=False)
class Feed:
    """What the source's player or daemon announced since the last Feed.

    One message for a burst: the callback appends to the source's pending list
    and posts a Feed only when none is queued, so the handful of events one
    player change produces is handled — and published — once.
    """


@dataclass(eq=False)
class Result:
    """Work done outside the actor, applied inside it. `token` is the session
    it was for: when that session is no longer current the result is stale
    and dropped. None: not tied to a session. A DeviceToken: the source's
    hardware, which checks the token's currency itself."""
    apply: Callable[[], Awaitable[Any]]
    token: object = None


class DeviceToken:
    """The token of work on the source's hardware — a drive announcing a disc,
    a disc read, a timer watching the drive — rather than on a session. Also
    taken by an update of what the session and the resume point both hold
    (radio's station records), which the end of one must not void for the other.

    The device axis outlives sessions: a disc stays in the drive across a
    source switch. So a STOP neither voids nor cuts a Timer or a Result that
    carries one; a disc read cut halfway would leave the drive "reading" with
    nothing left to finish it. What is still current is the source's to say
    (a new token per disc), and `end_session` leaves these timers armed.
    """


def _session_bound(message) -> bool:
    """Whether `message` is about the session a STOP or a RELEASE ends."""
    return not isinstance(getattr(message, "token", None), DeviceToken)


# Which running message a lifecycle message cuts short. Stop beats ordered:
# a load still waiting on the network, or a start the transition gave up on,
# does not get to finish over a source that was told to stop.
_PREEMPTS = {
    LifecycleStep.STOP: (Command, Timer, Query, Feed, Result, LifecycleStep.ACQUIRE,
                         LifecycleStep.RELEASE),
    LifecycleStep.RELEASE: (Command, Timer, Query, Feed, Result),
}

# Messages a STOP answers as interrupted instead of running them: they target
# the session it ends (a DeviceToken's do not, and are neither voided nor cut).
_VOIDED_BY_STOP = (Command, Timer, Query, Feed, Result)

# The idle policies under which a long pause ends the session — Milō ends it
# (AUTO_STOP) or asks the daemon to (REQUEST_END) — so the ones the global
# auto-stop delay applies to (BaseAudioSource.AUTO_STOP_SUPPORTED).
IDLE_ENDS_A_PAUSE = frozenset({IdlePolicy.AUTO_STOP, IdlePolicy.REQUEST_END})

# The timer that puts a resume point away (`ResumePoint.idle`).
RESUME_IDLE_TIMER = "resume_idle"


class SourceNotStarted(Exception):
    """A command reached a source that is not started.

    The command runner raises it for a CONTENT command before its handler runs
    (every family: a Spotify play with go-librespot stopped answered "not
    signed in", the account being cleared at each stop); an mpv source raises
    it from the opener for a load reached by any command (a resume reopens
    content too). Either way the command is refused, never failed as a stream.
    """


class _MailboxClosed(Exception):
    """A hold still waiting for the mailbox when the source was shut down."""


@dataclass(eq=False)
class _Lease:
    """The mailbox held for a message its caller runs in its own task (START).

    The actor grants it in turn and then waits for its release, so nothing else
    runs meanwhile; the caller runs the handler without the task hop a posted
    message costs. That hop is what START cannot afford: the state machine
    clears `transitioning` in the same stretch that START returns in, and a
    single yielded turn in between lets every publish the start spawned run
    first — and be dropped — where they have always landed just after
    transition_complete. The transition's own timeout cuts a leased START, as
    it always has; the stop that follows is a posted STOP and is never cut.
    """
    message: object
    granted: asyncio.Future
    released: asyncio.Event

# The message being handled, its source, and the one task running it. A post
# made from that task (the auto-stop's stop + start) runs inline: queueing it
# behind the handler that awaits it would be a deadlock. The task is part of the
# key because a context is copied into every task created meanwhile — a feed or a
# monitor started by the handler — and those must queue like anyone else.
_handling: ContextVar[Optional[Tuple["BaseAudioSource", object, asyncio.Task]]] = ContextVar(
    "source_actor_handling", default=None
)

# How long a daemon asked to end its session (REQUEST_END) has to do it before
# the restart is tried. Measured: go-librespot's `inactive` follows its
# /player/stop by 3 ms (shairport-sync 5.5.1's DropSession, by as little).
END_REQUEST_TIMEOUT_S = 10.0

# How far a playhead reading may stray from where the anchor puts it before it
# is a discontinuity worth a `source/position` — the
# tolerance AirPlay, Spotify, Tidal and Qobuz each kept before the anchor was
# one implementation.
POSITION_TOLERANCE_MS = 2000

# Right after a discontinuity of the playhead (a start, a track, a seek, a pause,
# a resume), where the anchor was put is a guess the player has not confirmed
# yet: a reading further than SETTLE_TOLERANCE_MS from it moves it, for
# SETTLE_WINDOW_S; then POSITION_TOLERANCE_MS alone applies again. Measured
# 2026-11-05: Tidal's progress started ~1 s behind its PLAYING and stayed there,
# and a Mac's Music rewinds 0.3-0.6 s at every pause, which added up cycle after
# cycle — every one of those readings within POSITION_TOLERANCE_MS. The window
# is read when a reading arrives, never on a timer; a reading it believes moves
# the anchor but does not open it again, so it closes whatever the player says.
SETTLE_WINDOW_S = 5.0
SETTLE_TOLERANCE_MS = 250


def wall_time() -> float:
    """The clock position anchors are stamped with (UTC seconds): what a
    client's own clock is compared against. Module-level so a test world can
    put it on its virtual clock."""
    return time.time()


def monotonic() -> float:
    """The clock systemd stamps a process's start on (CLOCK_MONOTONIC,
    seconds): what a session's opening is compared against. Module-level so a
    test world can put it on its virtual clock."""
    return time.monotonic()


def step_reference() -> float:
    """The clock a step of `wall_time` is read against (CLOCK_MONOTONIC,
    seconds): NTP steps the wall clock, never this one. Apart from `monotonic`
    so a test world keeps it on the same virtual clock as `wall_time`."""
    return time.monotonic()


class BaseAudioSource(ABC):
    """
    Base implementation for audio sources.

    Provides common functionality:
    - Systemd service management
    - WebSocket broadcasting via state machine
    - Standard response formatting
    - Lifecycle management (initialize, start, stop)

    Subclasses must implement:
    - _do_start(): Source-specific startup logic

    Optional overrides:
    - _do_stop(): Source-specific shutdown logic (default: _cleanup(), then
      the unit's stop)
    - _handle_command(): Source-specific commands
    - _do_release() / _do_acquire(): what a multiroom MILO_MODE change does,
      as REROUTE declares it. END_SESSION and RESTART_AND_RESTORE are the
      base's: the session ends as a reroute and the source lets go of the
      device as a stop does (`_release_device()`), then the whole start takes
      it back. KEEP_SESSION is the source's own (Spotify, Bluetooth): only it
      knows which process is the writer, so it overrides both.

    The actor: start(), stop(), release_for_reroute(), acquire_after_reroute(),
    command(), the pause timer's expiry and refresh_when_idle() are messages to
    one mailbox, handled one at a time by one task (created on the first post,
    ended by shutdown()). A caller that stops waiting — the transition's 15 s
    budget — never cuts the handler. STOP and RELEASE cut the handler in
    flight instead of queueing behind it (see _PREEMPTS).

    Example:
        class RadioSource(BaseAudioSource):
            async def _do_start(self) -> bool:
                # Start mpv, connect to stream, etc.
                return True

            async def _do_stop(self) -> bool:
                # Stop mpv, cleanup
                return True

            COMMANDS = {"tune": TuneParams, "stop": None}

            async def _handle_command(self, cmd, params) -> Dict:
                if cmd == "tune":
                    return self.success_response(f"Tuned to {params.station}")
                ...
    """

    # Per-command parameter contract: command name -> Pydantic model (or None for
    # no-param commands). command() validates raw input against this before dispatch,
    # so _handle_command() receives a validated model. Override per source; an empty
    # map (the default) makes command() reject every command as unknown.
    COMMANDS: Dict[str, Optional[Type[BaseModel]]] = {}

    # What this source needs from the network to work at all. The state machine
    # crosses it with NetworkManager's connectivity level into the source's
    # `availability` entry, so a link problem is reported only for the sources
    # it actually breaks. NONE is the safe default: it reports nothing.
    NETWORK_REQUIREMENT: NetworkRequirement = NetworkRequirement.NONE

    # The session model. Every source declares
    # these four and opens/ends its sessions through open_session() and
    # end_session().
    IDLE_POLICY: Optional[IdlePolicy] = None
    # What a multiroom toggle does to the live session; read by _do_release().
    REROUTE: Optional[ReroutePolicy] = None
    RESUME_POLICY: Optional[ResumePolicy] = None
    SESSION_DAEMON: bool = False
    # Whether the player's readings right after a discontinuity move the anchor
    # past SETTLE_TOLERANCE_MS (SETTLE_WINDOW_S): a daemon's report of a
    # playhead Milō started counting on its word that it plays.
    SETTLES_PLAYHEAD: bool = True
    # command name -> CommandScope, for every command in COMMANDS. A SESSION
    # command with no session is refused here, once, for every source.
    COMMAND_SCOPES: Dict[str, CommandScope] = {}

    # Whether the global auto-stop delay (audio.auto_stop_delay) applies to
    # this source at all. Never declared: it follows from IDLE_POLICY, set on
    # every subclass by __init_subclass__. It was declared once, beside the
    # policy and an `auto_stop_enabled = True` in five constructors, and the
    # three disagreed: AirPlay, Tidal and Qobuz said False here and switched
    # the flag on anyway. Settings > Audio playback names the sources it is
    # True for (frontend/src/constants/playbackSettingsSources.json).
    AUTO_STOP_SUPPORTED: bool = False

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if "AUTO_STOP_SUPPORTED" in vars(cls):
            raise TypeError(
                f"{cls.__name__} declares AUTO_STOP_SUPPORTED: it follows from "
                f"IDLE_POLICY, declare that instead"
            )
        cls.AUTO_STOP_SUPPORTED = cls.IDLE_POLICY in IDLE_ENDS_A_PAUSE

    def __init__(
        self,
        source_id: str,
        service_name: str,
        state_machine=None,
        systemd_manager=None,
        settings_service=None,
        config=None
    ):
        """
        Initialize the audio source.

        Args:
            source_id: Unique identifier (e.g., "radio", "spotify")
            service_name: Systemd service name (e.g., "milo-radio")
            state_machine: Optional state machine for state synchronization
            systemd_manager: Optional SystemdServiceManager (injected via DI)
            settings_service: Optional SettingsService for persisting configuration
            config: Optional source-specific configuration dict
        """
        self.source_id = source_id
        self.service_name = service_name
        self.state_machine = state_machine

        self._error_active = False
        self._initialized = False

        self._service_manager = systemd_manager
        self._settings_service = settings_service
        self._config = config or {}
        self._logger = logging.getLogger(f"source.{source_id}")
        self._bg = BackgroundTaskSet(self._logger, f"source.{source_id}")

        # The pause timer: on wherever the idle policy ends a long pause,
        # until the global delay says 0 (_load_auto_stop_config, at each
        # start). What it does on expiry is _on_auto_stop().
        self.auto_stop_enabled: bool = self.AUTO_STOP_SUPPORTED
        self.auto_stop_delay: float = 10.0
        # Named timers: name -> (task, token). "idle" is the pause timer.
        self._timers: Dict[str, Tuple[asyncio.Task, object]] = {}

        # The session model (see IDLE_POLICY above).
        self._session: Optional[Session] = None
        # A START or an ACQUIRE that came up, and no STOP or RELEASE since:
        # what a CONTENT command needs (SourceNotStarted).
        self._started = False
        self._resume_point: Optional[ResumePoint] = None
        self._session_bg: Optional[BackgroundTaskSet] = None
        # The daemon process a SESSION_DAEMON source's session belongs to.
        self._daemon_watch: Optional[ProcessWatch] = None
        self._feed_pending: List[Any] = []
        self._feed_posted = False

        # The actor (see the class docstring).
        self._actor_urgent: deque = deque()
        self._actor_inbox: deque = deque()
        self._actor_mail: Optional[asyncio.Event] = None
        self._actor_task: Optional[asyncio.Task] = None
        self._actor_current: Optional[object] = None
        self._actor_handler: Optional[asyncio.Task] = None
        self._actor_closed = False
        # The view at the last publish, for the net after a message; None
        # until the source first published.
        self._published: Optional[SourceView] = None
        # A session opened LOADING, timed until its first PLAYING
        # (_follow_until_playing): (its id, the timer), or None.
        self._until_playing: Optional[Tuple[str, timing.Timer]] = None

    @property
    def view(self) -> SourceView:
        """What this source contributes to the state now (see `_view()`)."""
        return self._view()

    @property
    def is_playing(self) -> bool:
        """Whether a press on play/pause should stop what runs.

        A session that is loading counts: the press means "stop that" (the
        knob used to resume an older station over one still buffering).
        """
        return self._session is not None and self._session.phase in (Phase.PLAYING, Phase.LOADING)

    @property
    def source(self) -> AudioSource:
        """AudioSource enum for this source."""
        return AudioSource(self.source_id)

    @property
    def is_initialized(self) -> bool:
        """Whether initialize() has already run (set by initialize() itself)."""
        return self._initialized

    # === Public entry points: each one is a message to the actor ===

    async def start(self) -> bool:
        """Start the source (START, leased — see _Lease). True when it came up."""
        return await self._run_leased(Lifecycle(LifecycleStep.START))

    async def stop(self) -> bool:
        """Stop the source (STOP), cutting short whatever it was doing."""
        return await self._submit(Lifecycle(LifecycleStep.STOP))

    async def release_for_reroute(self) -> bool:
        """Release the ALSA output device for a MILO_MODE (direct↔multiroom)
        change while keeping any upstream sender connection alive (RELEASE).

        Run by AudioStateMachine.reroute_active_source() instead of stop() so a
        multiroom toggle does not tear down the sender link. What it does is
        `_do_release()`.
        """
        return await self._submit(Lifecycle(LifecycleStep.RELEASE))

    async def acquire_after_reroute(self) -> bool:
        """Re-acquire the ALSA output device after routing.env was regenerated
        with the new MILO_MODE (ACQUIRE). Mirror of release_for_reroute()."""
        return await self._submit(Lifecycle(LifecycleStep.ACQUIRE))

    async def command(self, cmd: str, data: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Validate and execute a source-specific command.

        Single validation boundary for every producer (generic control route,
        run_source_command, hardware playback dispatch): the command name is
        checked against COMMANDS, then its params are validated against the
        registered Pydantic model — here, outside the actor — before the
        command is posted and _handle_command() runs on typed input.

        Always returns a response dict (never raises) so run_source_command maps
        bad input to HTTP 400, not 500.

        Args:
            cmd: Command name
            data: Raw command parameters (may be None from the public route)

        Returns:
            Response dict with success, message/error, and custom data
        """
        self._logger.debug(f"Command: {cmd} with data: {data}")

        payload = data or {}
        if cmd not in self.COMMANDS:
            return self.error_response(f"Unknown command: {cmd}")

        model = self.COMMANDS[cmd]
        try:
            params = model.model_validate(payload) if model else None
        except ValidationError as e:
            self._logger.warning(f"Invalid params for '{cmd}': {e}")
            return self.error_response(_format_validation_error(cmd, e))

        return await self._submit(Command(cmd, params))

    async def refresh_when_idle(self) -> bool:
        """Re-read metadata for a state request, unless the source is busy.

        GET /api/audio/state and the WS handshake come through here. A read
        never waits behind a handler — Milo-iOS gives up after 3 s, a podcast
        resume can hold its handler for ten — and never runs inside one either,
        so it cannot overwrite what a command in flight is changing. Busy, the
        caller keeps the view already published, which is what that handler
        will replace when it is done.

        Returns:
            True if the source re-read its player (see refresh_metadata()).
        """
        if self._actor_closed or self._actor_current is not None or self._actor_urgent or self._actor_inbox:
            return False
        return await self._submit(Query())

    def follow_clock_step(self) -> None:
        """The kernel reported a step of the wall clock
        (AudioStateMachine.clock_stepped). The message re-dates the session's
        anchor before it runs (`_follow_clock_step`, at the top of every
        message), then re-reads the player exactly as a state request does —
        which also re-reads Spotify's other device, whose anchor is no
        session's — and the net after it publishes what moved. Without it, a
        source that hears nothing between its daemon's events kept its
        pre-step anchor until the sender's next one. Posted, never inline: it
        runs after any handler in flight, and a closed mailbox answers it."""
        self._post_result(self.refresh_metadata)

    async def shutdown(self) -> None:
        """End the mailbox for good: backend teardown (main.py). Pending callers
        get the answer an interrupted message gets; later posts are refused."""
        self._actor_closed = True
        task, self._actor_task = self._actor_task, None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for queue in (self._actor_urgent, self._actor_inbox):
            while queue:
                message, future = queue.popleft()
                if isinstance(message, _Lease):
                    if not message.granted.done():
                        message.granted.set_exception(_MailboxClosed())
                    continue
                if not future.done():
                    future.set_result(self._interrupted_result(message, "shutdown"))
        for name in list(self._timers):
            self._disarm_timer(name)
        self._close_daemon_watch()
        if self._session_bg is not None:
            await self._session_bg.cancel_all()
        await self._bg.cancel_all()

    # === The actor ===

    def _is_handling_here(self) -> bool:
        """Whether this task is the one running the source's current message."""
        current = _handling.get()
        return (
            current is not None
            and current[0] is self
            and current[1] is self._actor_current
            and current[2] is asyncio.current_task()
        )

    async def _submit(self, message) -> Any:
        """Post `message` and wait for its result.

        The wait is shielded: a caller that gives up (a timeout, a client that
        hung up) stops waiting, and the handler goes on to the end.
        """
        if self._is_handling_here():
            return await self._dispatch(message)
        return await asyncio.shield(self._post(message))

    def _post(self, message) -> asyncio.Future:
        """Queue `message` without waiting (the pause timer's expiry)."""
        future = asyncio.get_running_loop().create_future()
        if self._actor_closed:
            future.set_result(self._interrupted_result(message, "shutdown"))
            return future
        if self._actor_mail is None:
            self._actor_mail = asyncio.Event()
        if self._actor_task is None or self._actor_task.done():
            if self._actor_task is not None:
                self._logger.error("The mailbox task had ended; starting a new one")
            self._actor_task = asyncio.create_task(
                self._run_actor(), name=f"source.{self.source_id}.actor"
            )
        step = message.step if isinstance(message, Lifecycle) else None
        if step is LifecycleStep.STOP:
            # What was queued before the stop targets the session it ends: it is
            # answered as interrupted rather than run against a stopped source.
            kept = deque()
            while self._actor_inbox:
                queued, queued_future = self._actor_inbox.popleft()
                if isinstance(queued, _VOIDED_BY_STOP) and _session_bound(queued):
                    if isinstance(queued, Feed):
                        self._feed_posted = False
                    if not queued_future.done():
                        queued_future.set_result(self._interrupted_result(queued, "stop"))
                else:
                    kept.append((queued, queued_future))
            self._actor_inbox = kept
        if step in _PREEMPTS:
            self._actor_urgent.append((message, future))
            if self._actor_current is not None and self._actor_handler is not None:
                running = self._actor_current
                key = running.step if isinstance(running, Lifecycle) else type(running)
                # A lease has no handler task to cut (see _Lease).
                if key in _PREEMPTS[step] and _session_bound(running):
                    self._logger.info(
                        "%s cuts short %s", step.value, self._describe(running)
                    )
                    self._actor_handler.cancel()
        else:
            self._actor_inbox.append((message, future))
        self._actor_mail.set()
        return future

    @asynccontextmanager
    async def hold_mailbox(self):
        """Hold this source's mailbox for the length of the block.

        Nothing queued runs meanwhile; this task's own posts run inline. What
        the multiroom reroute holds across RELEASE, the output switch and
        ACQUIRE, so a command or a stop arriving in between waits for the whole
        of it — a resume does not land on an output parked on `null`, and a stop
        is not undone by the reacquire. A hold cannot be preempted: there is no
        handler task to cut, and a stop posted meanwhile runs right after it.
        """
        if self._is_handling_here():
            yield
            return
        if self._actor_closed:
            raise _MailboxClosed()
        lease = _Lease(None, asyncio.get_running_loop().create_future(), asyncio.Event())
        self._post(lease)
        try:
            await lease.granted
        except BaseException:
            lease.released.set()
            raise
        token = _handling.set((self, lease, asyncio.current_task()))
        try:
            yield
        finally:
            _handling.reset(token)
            lease.released.set()

    async def _run_leased(self, message) -> Any:
        """Run `message` in this task while holding the mailbox (see _Lease)."""
        try:
            async with self.hold_mailbox():
                return await self._dispatch(message)
        except _MailboxClosed:
            return self._interrupted_result(message, "shutdown")

    async def _run_actor(self) -> None:
        while True:
            if not self._actor_urgent and not self._actor_inbox:
                self._actor_mail.clear()
                await self._actor_mail.wait()
                continue
            message, future = (self._actor_urgent or self._actor_inbox).popleft()
            if isinstance(message, _Lease):
                self._actor_current = message
                try:
                    if not message.granted.done():
                        message.granted.set_result(None)
                        await message.released.wait()
                finally:
                    self._actor_current = None
                if not future.done():
                    future.set_result(None)
                continue
            self._actor_current = message
            self._actor_handler = asyncio.create_task(
                self._handle_in_context(message),
                name=f"source.{self.source_id}.handler",
            )
            try:
                await asyncio.wait({self._actor_handler})
            except asyncio.CancelledError:
                self._actor_handler.cancel()
                if not future.done():
                    future.set_result(self._interrupted_result(message, "shutdown"))
                raise
            finally:
                handler, self._actor_handler, self._actor_current = self._actor_handler, None, None
            if handler.cancelled():
                if isinstance(message, Feed):
                    # Cut before its first step, it never lowered the flag:
                    # its events still wait in _feed_pending, and the next
                    # announcement must post a Feed again.
                    self._feed_posted = False
                result = self._interrupted_result(message, "preempted")
            elif handler.exception() is not None:
                exc = handler.exception()
                self._logger.error(
                    f"{self._describe(message)} raised: {exc}", exc_info=exc
                )
                result = self._interrupted_result(message, str(exc))
            else:
                result = handler.result()
                if isinstance(message, (Command, Timer, Query, Feed, Result)):
                    # Per message, like any loop body: a projection that raises
                    # costs this republish, never the mailbox.
                    try:
                        self._republish_if_moved()
                    except Exception as e:
                        self._logger.error(f"Republishing after {self._describe(message)} failed: {e}")
            if not future.done():
                future.set_result(result)

    async def _handle_in_context(self, message) -> Any:
        _handling.set((self, message, asyncio.current_task()))
        return await self._dispatch(message)

    async def _dispatch(self, message) -> Any:
        self._follow_clock_step()
        if isinstance(message, Command):
            return await self._run_command(message.name, message.params)
        if isinstance(message, Lifecycle):
            # RELEASE and ACQUIRE are a multiroom reroute of the source that
            # stays selected, whose resume point carries the session across it:
            # only START and STOP can be a selection changing.
            if message.step is LifecycleStep.START:
                await self._expire_resume_point()
                self._started = bool(await self._run_start())
                return self._started
            if message.step is LifecycleStep.STOP:
                self._started = False
                stopped = await self._run_stop()
                if not self._is_selected():
                    self._mark_resume_point_left()
                return stopped
            if message.step is LifecycleStep.RELEASE:
                self._started = False
                return await self._run_release()
            self._started = bool(await self._do_acquire())
            return self._started
        if isinstance(message, Timer):
            return await self._run_timer(message.token, message.name)
        if isinstance(message, Query):
            return await self.refresh_metadata()
        if isinstance(message, Feed):
            self._feed_posted = False
            events, self._feed_pending = self._feed_pending, []
            try:
                return await self._handle_feed(events)
            except asyncio.CancelledError:
                # Cut short by a stop: what was not handled yet stays in order
                # for the next Feed (the facts it carries outlive the session).
                self._feed_pending[:0] = events
                raise
        if isinstance(message, Result):
            if _session_bound(message) and message.token is not None and message.token is not self._session:
                self._logger.debug("Dropping a result for a session that has ended")
                return None
            return await message.apply()
        raise TypeError(f"not a source message: {message!r}")

    def _interrupted_result(self, message, why: str) -> Any:
        """What a caller gets back for a message that did not run to its end."""
        if isinstance(message, _Lease):
            return None
        if isinstance(message, Command):
            return self.error_response(f"'{message.name}' interrupted ({why})")
        if isinstance(message, Timer):
            return None
        return False

    @staticmethod
    def _describe(message) -> str:
        if isinstance(message, Command):
            return f"command '{message.name}'"
        if isinstance(message, Lifecycle):
            return message.step.value
        return type(message).__name__.lower()

    # === Handlers ===

    async def _run_start(self) -> bool:
        self._logger.info(f"Starting {self.source_id}")
        try:
            await self._load_auto_stop_config()
            success = await self._do_start()
        except Exception as e:
            self._logger.error(f"Error starting {self.source_id}: {e}")
            return False
        if success:
            self._logger.info(f"{self.source_id} started successfully")
        return success

    async def _run_stop(self) -> bool:
        self._logger.info(f"Stopping {self.source_id}")
        self._cancel_pause_timer()
        # Drain any stale in-flight broadcasts from the previous state.
        # Done before _do_stop so the broadcasts it emits (its last publish,
        # the session's end) run to completion after stop() returns.
        await self._bg.cancel_all()

        try:
            success = await self._do_stop()

            if success:
                self._logger.info(f"{self.source_id} stopped successfully")
            else:
                self._logger.warning(f"Failed to stop {self.source_id}")

            return success

        except Exception as e:
            self._logger.error(f"Error stopping {self.source_id}: {e}")
            return False

    async def _run_release(self) -> bool:
        # Raised, a release would cut the reroute that runs it inline (under
        # hold_mailbox) before its ACQUIRE: the output switch is the reroute's
        # to make whatever this answers, and a source left released is silent.
        try:
            return await self._do_release()
        except Exception as e:
            self._logger.error(f"Error releasing {self.source_id} for a reroute: {e}")
            return False

    async def _do_release(self) -> bool:
        """What RELEASE does, as REROUTE declares it.

        END_SESSION and RESTART_AND_RESTORE: the session ends as a reroute
        (`_end_with_position(EndReason.REROUTE)`) — the two differ only in
        what RESUME_POLICY keeps of it, the point the ACQUIRE's start restores
        or nothing — then the source lets go of the device
        (`_release_device()`). A source whose teardown differs overrides that
        hook, never this method, so the declaration is what runs.

        KEEP_SESSION: the session survives and only the writer moves, which
        the base cannot do — the source overrides this (Spotify parks its
        output, Bluetooth stops bluealsa-aplay alone).
        """
        if self.REROUTE is ReroutePolicy.KEEP_SESSION:
            raise NotImplementedError(
                f"{type(self).__name__} declares REROUTE = KEEP_SESSION: "
                f"it keeps its session across a reroute and must implement _do_release()"
            )
        if self.REROUTE not in (ReroutePolicy.END_SESSION, ReroutePolicy.RESTART_AND_RESTORE):
            raise NotImplementedError(f"{type(self).__name__} declares no REROUTE policy")
        await self._end_with_position(EndReason.REROUTE)
        return await self._release_device()

    async def _end_with_position(self, reason: EndReason) -> None:
        """End the live session, if any, where its playhead stands. Default:
        `end_session(reason)`. A source whose player knows the playhead better
        than the anchor (CD, Music Library, Podcast) reads it first."""
        await self.end_session(reason)

    async def _release_device(self) -> bool:
        """What a release lets go of once the session has ended. Default: what
        a stop does (`_do_stop()`, whose own end then finds no session) —
        right when the connection and the ALSA writer are the same process."""
        return await self._do_stop()

    async def _do_acquire(self) -> bool:
        """What ACQUIRE does. Default: the whole start."""
        return await self._run_start()

    async def _run_command(self, cmd: str, params: Optional[BaseModel]) -> Dict[str, Any]:
        scope = self.COMMAND_SCOPES.get(cmd)
        if scope is CommandScope.SESSION and self._session is None:
            return self.error_response(f"Nothing is playing: '{cmd}' needs a live session")
        try:
            if scope is CommandScope.CONTENT and not self._started:
                raise SourceNotStarted(self.source_id)
            return await self._handle_command(cmd, params)
        except SourceNotStarted:
            self._logger.warning(f"Refused '{cmd}': {self.source_id} is not started")
            return self.error_response(f"{self.source_id} is not started: select it before '{cmd}'")
        except Exception as e:
            self._logger.error(f"Error handling command {cmd}: {e}")
            return self.error_response(str(e))

    async def _run_timer(self, token: object, name: str) -> None:
        armed = self._timers.get(name)
        if armed is None or armed[1] is not token:
            self._logger.debug(f"Dropping a '{name}' timer expiry that was disarmed since")
            return None
        del self._timers[name]
        if name == "idle" and self.IDLE_POLICY is IdlePolicy.REQUEST_END:
            await self._request_idle_end()
            return None
        if name == "end_request":
            session = self._session
            if session is token and session.end_requested is not None:
                self._logger.error(
                    f"{self.service_name} took the request but the session did not end — restarting it"
                )
                await self._restart_to_end(session)
            return None
        if name == "idle":
            self._logger.info(f"Auto-stopping after {self.auto_stop_delay}s pause")
            try:
                await self._on_auto_stop()
            except Exception as e:
                self._logger.error(f"Auto-stop failed: {e}")
            return None
        if name == RESUME_IDLE_TIMER:
            self._put_resume_point_away()
            return None
        await self._on_timer(name, token)
        return None

    async def _on_timer(self, name: str, token: object) -> None:
        """A named timer other than the pause timer expired (its token is
        still current). Overridden by the sources that arm one."""

    async def _handle_feed(self, events: List[Any]) -> None:
        """What the source's player or daemon announced, in order. Overridden
        by the sources that listen to one."""

    def _post_feed(self, event: Any) -> None:
        """Queue one announcement from a player or a daemon.

        For callbacks that run outside the actor (a reader task, a D-Bus
        signal): they never touch the source, they post. Synchronous, so a
        callback can call it directly.
        """
        self._feed_pending.append(event)
        if not self._feed_posted:
            self._feed_posted = True
            self._post(Feed())

    def _discard_feed(self) -> None:
        """Forget announcements not handled yet. For a feed whose events belong
        to one run of its reader (AirPlay's pipe): the next run starts from
        nothing, where mpv's facts outlive a session. A Feed still queued
        finds nothing left and does nothing; the next announcement posts its own."""
        self._feed_pending.clear()
        self._feed_posted = False

    def _post_result(self, apply: Callable[[], Awaitable[Any]], token: object = None) -> None:
        """Apply `apply` in the actor, unless `token` (a session) ended since."""
        self._post(Result(apply, token))

    # === Publication ===
    #
    # A source publishes one thing, its view: the live session (with its
    # position anchor), the resume point, its own content and the commands it
    # takes now. `_publish()` is the one site that sends it; the state machine
    # adds the selection, the service and the availability, and decides what
    # goes out — a `source/state` when anything but the playhead moved, a
    # `source/position` when only the playhead did.

    def _view(self) -> SourceView:
        """The view for the source's current fields — pure, nothing sent."""
        session = self._session
        if session is None:
            return SourceView(
                resume=self._clean_resume(self._resume_view()),
                details=self._details(), controls=tuple(self._controls()),
            )
        fields = self._session_fields(session)
        anchor = session.anchor
        return SourceView(
            session=SessionView(
                id=session.id,
                phase=session.phase,
                title=fields.get("title") or None,
                artist=fields.get("artist") or None,
                album=fields.get("album") or None,
                artwork=fields.get("artwork") or None,
                senders=list(fields.get("senders") or []),
                duration_ms=fields.get("duration_ms"),
                position=(
                    # Every source plays at 1x; `rate` stays on the wire for
                    # the apps' decoder (MiloAudioState.swift reads it).
                    PositionAnchor(ms=anchor.ms, at=anchor.at, rate=1.0)
                    if anchor is not None else None
                ),
            ),
            details=self._details(),
            controls=tuple(self._controls()),
        )

    def _clean_resume(self, resume: Optional[ResumeView]) -> Optional[ResumeView]:
        """An empty string is never published: it is null. `idle` is the
        resume point's; a view with none behind it (a loaded disc) is not."""
        if resume is None:
            return None
        point = self._resume_point
        return resume.model_copy(update={
            "idle": point is not None and point.idle,
            **{key: getattr(resume, key) or None for key in ("title", "artist", "album", "artwork")},
        })

    def _session_fields(self, session: Session) -> Dict[str, Any]:
        """The session's content as the wire shows it: title, artist, album,
        artwork, senders, duration_ms. Overridden by every source."""
        return {}

    def _resume_view(self) -> Optional[ResumeView]:
        """What "play" would bring back while no session runs (the four
        sources with a RESUME_POLICY)."""
        return None

    def _details(self):
        """The source's own content (one of the Details models), or None."""
        return None

    def _controls(self) -> List[str]:
        """The commands this source takes now and that would do something.
        The state machine empties the list while the
        source cannot take any (switching, service not running)."""
        return []

    def availability(self) -> Optional[str]:
        """Why this source cannot work now, on its own account (a missing disc,
        no account) — connectivity is the state machine's to cross in. Read for
        every registered source, selected or not; a source whose answer moves
        calls `_availability_changed()`."""
        return None

    def _availability_changed(self) -> None:
        """Tell the state machine this source's availability may have moved."""
        if self.state_machine:
            self._bg.spawn(self.state_machine.publish_state(), label="availability")

    def _publish(self) -> None:
        """The source's one publish site: its view, to the state machine."""
        self._rebase_anchor()
        self._follow_until_playing()
        view = self._view()
        self._published = view
        if self.state_machine:
            self._bg.spawn(
                self.state_machine.update_source_view(self.source, view),
                label="publish",
            )

    def _publish_changes(self) -> bool:
        """Publish the view if it differs from the last one published. True
        when it did."""
        self._rebase_anchor()
        if self._view() == self._published:
            return False
        self._publish()
        return True

    def _republish_if_moved(self) -> None:
        """The net after a message: a handler that changed the source and
        published nothing (mpv refusing a load, a seek that moved only
        the anchor) is published anyway. Compared, not repeated: a handler
        that did publish costs no second envelope."""
        if self._published is not None:
            self._publish_changes()

    # === The position axis ===

    def _position_now(self, session: Session) -> Optional[int]:
        """Where the anchor puts the playhead now, or None without one."""
        anchor = session.anchor
        if anchor is None:
            return None
        now = wall_time()
        return anchor.now(now - self._clock_step(anchor, now), self._session_fields(session).get("duration_ms"))

    @staticmethod
    def _clock_step(anchor: Anchor, now: float) -> float:
        """How far the wall clock has stepped since `anchor` was taken, in
        seconds, or 0 within POSITION_TOLERANCE_MS: the step is the wall clock
        moving against the monotonic one (NTP steps the first, never the
        second)."""
        if anchor.scale is None:
            return 0.0
        step = (now - step_reference()) - anchor.scale
        return step if abs(step) * 1000 > POSITION_TOLERANCE_MS else 0.0

    def _anchor_position(self, ms: int) -> None:
        """A discontinuity: the playhead is at `ms` now (a seek, a new track).
        Published by the next publish or the net after the message — on the
        state if something else moved, else as a `source/position`. The
        player's next readings may still move it (SETTLE_WINDOW_S)."""
        self._set_anchor(ms, self._settle_window())

    def _settle_window(self) -> Optional[float]:
        """When the window opened by a discontinuity now closes (None: never
        opened, the source does not settle its playhead)."""
        return step_reference() + SETTLE_WINDOW_S if self.SETTLES_PLAYHEAD else None

    def _set_anchor(self, ms: int, settles_until: Optional[float]) -> None:
        """Put the live session's playhead at `ms` now, bounded to its track."""
        session = self._session
        if session is None:
            return
        duration = self._session_fields(session).get("duration_ms")
        ms = max(0, int(ms))
        if duration is not None:
            ms = min(ms, duration)
        now = wall_time()
        session.anchor = Anchor(
            ms=ms, at=now, moving=session.phase is Phase.PLAYING,
            scale=now - step_reference(), settles_until=settles_until,
        )

    def _follow_clock_step(self) -> None:
        """Re-date a moving anchor across a step of the wall clock: a unit with
        no RTC battery boots on the time it last stopped at, and timesyncd
        steps it once the internet answers. Aged across the step, the anchor
        put the playhead past the end of the track. The step is measured
        against the scale the anchor itself was taken on, so an anchor set
        after the step — by a handler that was awaiting when it landed — is
        not shifted a second time; a still anchor reads the same on either
        scale. Run before each message and before each publish, so the wire's
        `at` is on the current scale."""
        session = self._session
        anchor = session.anchor if session is not None else None
        if anchor is None or not anchor.moving:
            return
        step = self._clock_step(anchor, wall_time())
        if step:
            self._logger.info(f"Wall clock stepped {step:+.0f} s: playhead re-dated")
            self._set_anchor(self._position_now(session), anchor.settles_until)

    def _observe_position(self, ms: Optional[int]) -> None:
        """A playhead reading (mpv's time-pos, a daemon's report). One more
        than POSITION_TOLERANCE_MS from the anchor moves it; so does any read
        taken as the phase changes (a pause reports where it stopped), which
        the state carrying the phase change publishes anyway. Right after a
        discontinuity, one more than SETTLE_TOLERANCE_MS from it moves it too,
        and leaves the window where it was."""
        session = self._session
        if session is None or ms is None:
            return
        anchor = session.anchor
        if anchor is None or anchor.moving is not (session.phase is Phase.PLAYING):
            self._anchor_position(ms)
            return
        drift = abs(self._position_now(session) - int(ms))
        if drift > POSITION_TOLERANCE_MS:
            self._anchor_position(ms)
        elif (
            drift > SETTLE_TOLERANCE_MS
            and anchor.settles_until is not None
            and step_reference() < anchor.settles_until
        ):
            self._set_anchor(ms, anchor.settles_until)

    def _clear_position(self) -> None:
        """The session has no playhead any more."""
        session = self._session
        if session is not None:
            session.anchor = None

    def _rebase_anchor(self) -> None:
        """Keep the anchor true across a phase change: it moves only while the
        session plays, so leaving or entering PLAYING re-stamps it where the
        playhead stands. Not a discontinuity on the wire: it rides the state
        that carries the phase change. It is one for the player, though — a
        resume starts counting before the sound does, a sender may rewind as
        it pauses — so its next readings may move it (SETTLE_WINDOW_S)."""
        self._follow_clock_step()
        session = self._session
        anchor = session.anchor if session is not None else None
        if anchor is None:
            return
        moving = session.phase is Phase.PLAYING
        if anchor.moving is moving:
            return
        now = wall_time()
        session.anchor = Anchor(
            ms=self._position_now(session), at=now, moving=moving,
            scale=now - step_reference(), settles_until=self._settle_window(),
        )

    def _follow_until_playing(self) -> None:
        """Stop the until-playing timer at the first publish that carries
        its session PLAYING, and drop it at one that carries anything else
        but LOADING — another session, none, PAUSED (the CD preloads a disc
        paused, and plays when the owner presses play, a minute later), or
        CONNECTED: only the wait for sound the owner asked for is timed.
        At the publish, not the phase event: that is when every screen learns."""
        pending = self._until_playing
        if pending is None:
            return
        session_id, timer = pending
        session = self._session
        if session is not None and session.id == session_id and session.phase is Phase.LOADING:
            return
        self._until_playing = None
        if session is not None and session.id == session_id and session.phase is Phase.PLAYING:
            timer.stop()
        else:
            timer.cancel()

    # === Sessions ===
    #
    # One place opens a session and one place ends it, always for a named
    # reason. Ending it drops everything it owned — its timers, its tasks — and
    # the source's RESUME_POLICY decides, from that reason alone, whether what
    # it was playing is kept as the resume point or forgotten.

    def open_session(self, session: Session) -> Session:
        """Make `session` the live one. The caller has ended the previous one."""
        if self._session is not None:
            raise IllegalTransition("a session is already open")
        session.opened_mono = monotonic()
        self._session = session
        self._disarm_timer(RESUME_IDLE_TIMER)
        # From the load the source asked of its player to the first sound: a
        # session opened in any other phase (a daemon's, a paused restore)
        # was not waiting for one. One operation per source, each with the
        # threshold measured for it (THRESHOLDS_MS).
        if session.phase is Phase.LOADING:
            self._until_playing = (
                session.id, timing.start(f"source.until_playing.{self.source_id}")
            )
        self._session_bg = BackgroundTaskSet(self._logger, f"source.{self.source_id}.session")
        return session

    async def end_session(self, reason: EndReason) -> Optional[Session]:
        """End the live session for `reason`; None when there was none.

        Announces the end (`source/session_ended`) and publishes nothing else:
        the caller knows what the screen shows next (a new session, the resume
        point) and publishes it after, so the end always comes first.
        """
        session = self._session
        if session is None:
            return None
        try:
            check_end(session.phase, reason)
        except IllegalTransition as e:
            # Logged, never raised: a session left open because its end was
            # not in the table is worse than one ended for a reason nobody
            # anticipated.
            self._logger.error(f"{e} — ending it anyway")
        self._session = None
        self._close_daemon_watch()
        for name in [
            n for n, (_, token) in self._timers.items()
            if not isinstance(token, DeviceToken)
        ]:
            self._disarm_timer(name)
        tasks, self._session_bg = self._session_bg, None
        if tasks is not None:
            await tasks.cancel_all()
        policy = self.RESUME_POLICY
        if policy is not None and reason in policy.capture_on:
            self._set_resume_point(self._capture_resume(session, reason))
        elif policy is not None and reason in policy.forget_on:
            self._set_resume_point(None)
        self._logger.info(f"Session ended ({reason.value})")
        if self.state_machine:
            # Out with the next publish, ahead of the state it leads to.
            self.state_machine.session_ended(SourceSessionEnded(
                source=self.source.value, session_id=session.id, reason=reason,
            ))
        await self._session_ended(session, reason)
        return session

    def _capture_resume(self, session: Session, reason: EndReason) -> Optional[ResumePoint]:
        """The resume point `session` leaves when it ends for `reason`."""
        content = self._resume_content(session)
        if content is None:
            return None
        identity, position_ms, payload = content
        return ResumePoint(
            identity=identity, position_ms=position_ms,
            reason=reason, content=payload, phase=session.phase,
            # The auto-stop delay has run already.
            idle=reason is EndReason.IDLE_TIMEOUT,
        )

    def _resume_content(self, session: Session) -> Optional[Tuple[str, int, Any]]:
        """(identity, position_ms, content) of what `session` was playing."""
        return None

    async def _session_ended(self, session: Session, reason: EndReason) -> None:
        """Hook: what a source releases when a session ends (Radio: Shazam)."""

    def _set_resume_point(self, point: Optional[ResumePoint]) -> None:
        """Replace the resume point. While the source stays selected it has no
        expiry: what was listened stays until a session replaces it or an end
        in `forget_on` drops it. Once the source is left, it outlives the
        departure only for `audio.resume_window` (_expire_resume_point).

        Offered on screen, it goes idle after the auto-stop delay, as a pause
        ends: counted from the last time it was set, so a stopped episode being
        moved is not put away under the finger."""
        self._resume_point = point
        self._disarm_timer(RESUME_IDLE_TIMER)
        if (
            point is not None and not point.idle and point.left_at is None
            and self._session is None and self._is_selected()
            and self.AUTO_STOP_SUPPORTED and self.auto_stop_enabled
        ):
            self._arm_timer(RESUME_IDLE_TIMER, self.auto_stop_delay)

    def _put_resume_point_away(self) -> None:
        """The resume point has waited the auto-stop delay."""
        point = self._resume_point
        if point is None or self._session is not None:
            return
        self._set_resume_point(replace(point, idle=True))
        self._publish()

    RESUME_WINDOW_SETTINGS_KEY = "audio.resume_window"

    def _is_selected(self) -> bool:
        """Whether this source is the one selected. A switch selects the next
        source before it stops this one, so a STOP that finds it still selected
        is not a departure: the stop that settles a start which failed (its
        Retry starts it again), a backend shutting down."""
        return (
            self.state_machine is not None
            and self.state_machine.system_state.active_source.value == self.source_id
        )

    def _mark_resume_point_left(self) -> None:
        """The source was left with what it would resume. Stamped once —
        a second STOP with no START between them (a teardown retried) is the
        same departure, and must not move its start. A source that leaves
        something other than what it ended on extends it (CD: 0:00).

        A point a multiroom toggle left, whose restart then failed, becomes
        that of an ordinary departure: a start plays a REROUTE point again,
        and selecting a source back never plays by itself."""
        point = self._resume_point
        if point is not None and point.left_at is None:
            reason = EndReason.SOURCE_SWITCH if point.reason is EndReason.REROUTE else point.reason
            self._set_resume_point(replace(point, left_at=monotonic(), reason=reason))

    async def _expire_resume_point(self) -> None:
        """START: what was left behind is shown again only when the source is
        selected back within `audio.resume_window` seconds of leaving it — 0
        keeps nothing past a departure, null keeps it for good. Before
        `_do_start`, so a source that restores its point at start
        (`restore_on_start`) never restores an expired one. An unreadable
        setting keeps the point: forgetting what someone listened to on a read
        failure is the worse error."""
        point = self._resume_point
        if point is None or point.left_at is None:
            return
        window = await self._resume_window()
        away = monotonic() - point.left_at
        if window is not None and (window == 0 or away > window):
            self._logger.info(
                f"Forgetting the resume point: left {away:.0f}s ago, "
                f"past the {window:.0f}s resume window"
            )
            self._set_resume_point(None)
            return
        self._set_resume_point(replace(point, left_at=None))

    async def _resume_window(self) -> Optional[float]:
        """`audio.resume_window` in seconds, or None for no limit — stored as
        null, or a setting that cannot be read."""
        if not self._settings_service:
            return None
        try:
            window = await self._settings_service.get_setting(self.RESUME_WINDOW_SETTINGS_KEY)
        except Exception as e:
            self._logger.error(f"Reading the resume window failed, keeping the resume point: {e}")
            return None
        return None if window is None else float(window)

    # === Sessions a daemon holds ===
    #
    # Where a daemon holds the session (a sender on shairport-sync), Milō does
    # not decide when it opens or ends: it follows what the daemon reports.
    # reconcile() is the one way it does, and it is idempotent — the same
    # report twice changes nothing. The session's daemon process is watched,
    # so a daemon that dies without a goodbye ends it too; and the idle policy
    # asks the daemon for the end (REQUEST_END) instead of doing it behind it.

    async def reconcile(
        self, snapshot: Optional[DaemonSnapshot], *, gone: EndReason = EndReason.SENDER_LEFT,
    ) -> Optional[Session]:
        """Make the live session match what the daemon reports, and return it.

        None: the daemon holds no session — the live one ends for `gone`, or
        for the reason Milō asked it to end for. A snapshot from another
        sender ends the live session (that sender left) and opens the new
        one. Otherwise the phase moves where the daemon says, through the
        table. Publishes nothing: the caller does, once, after its burst.
        """
        session = self._session
        if snapshot is None:
            if session is not None:
                await self.end_session(session.end_requested or gone)
            return None
        if (
            session is not None and None not in (session.sender, snapshot.sender)
            and session.sender != snapshot.sender
        ):
            await self.end_session(session.end_requested or EndReason.SENDER_LEFT)
            session = None
        if session is None:
            session = self.open_session(self._daemon_session(snapshot))
            self._daemon_phase_changed(session, None)
            await self._watch_daemon(session)
            return self._session
        if session.sender is None:
            session.sender = snapshot.sender
        if self.SESSION_DAEMON and self._daemon_watch is None:
            # A pid that could not be read when the session opened (systemctl
            # slow on a busy card) is asked again.
            await self._watch_daemon(session, late=True)
            if self._session is not session:
                return self._session
        before = session.phase
        if snapshot.phase is not before:
            try:
                session.advance(event_towards(before, snapshot.phase))
            except IllegalTransition as e:
                self._logger.error(f"{e} (the daemon reported {snapshot.phase.value})")
                return session
            self._daemon_phase_changed(session, before)
        return session

    def _daemon_session(self, snapshot: DaemonSnapshot) -> Session:
        """The session a daemon's report opens. Sources add their content."""
        return Session(phase=snapshot.phase, sender=snapshot.sender)

    def _daemon_phase_changed(self, session: Session, before: Optional[Phase]) -> None:
        """The idle timeout follows the phase (`_idle_follows_phase`), and
        leaving PAUSED withdraws a request to end that has not been answered
        yet."""
        self._idle_follows_phase(session, before)
        if before is Phase.PAUSED and session.phase is not Phase.PAUSED:
            self._disarm_timer("end_request")
            # Only the idle end is withdrawn: an end asked for otherwise (a
            # user's disconnect) stands whatever the phase does meanwhile.
            if session.end_requested is EndReason.IDLE_TIMEOUT:
                session.end_requested = None

    async def _watch_daemon(self, session: Session, *, late: bool = False) -> None:
        """Bind `session` to the daemon process holding it (SESSION_DAEMON).

        Read when the session opens, never kept across sessions: a pid kept
        from the previous one is how a sender reconnecting to a restarted
        daemon came to be watched against the dead one. A daemon that
        cannot be named is not watched — nothing is claimed about it. No
        process at all (MainPID 0: the daemon announced the session and died
        before it was read) is the end of the session, like a watched exit.

        `late`: the pid could not be read when the session opened. The one
        read now is bound only if its process was already running then — one
        started since replaced the daemon that held the session, and knows
        nothing of it. Its start unreadable, nothing is claimed either way.
        """
        if not self.SESSION_DAEMON:
            return
        pid = await self._service_main_pid()
        if pid is None or self._session is not session:
            return
        replaced = False
        if pid and late:
            started = await self._service_main_start_mono()
            if started is None or self._session is not session:
                return
            replaced = (
                session.opened_mono is not None and started / 1_000_000 > session.opened_mono
            )
        if not pid or replaced:
            self._post_result(lambda: self._daemon_gone(session), token=session)
            return
        self._close_daemon_watch()
        self._daemon_watch = ProcessWatch(
            pid, lambda: self._post_result(lambda: self._daemon_gone(session, pid), token=session)
        )

    def _close_daemon_watch(self) -> None:
        watch, self._daemon_watch = self._daemon_watch, None
        if watch is not None:
            watch.close()

    async def _daemon_gone(self, session: Session, gone_pid: Optional[int] = None) -> None:
        """The daemon holding `session` exited. Unasked, that is DAEMON_DIED,
        reported once; a restart Milō ordered to end the session is the end
        it asked for, and so is a stop or a restart systemd was asked for — a
        backend restart stops the source units first (BindsTo + After=), while
        the backend still runs; an update restarts the daemon it replaced.
        `gone_pid` is the process that exited, when it is known."""
        reason = session.end_requested
        if reason is None:
            if await self._unit_stopped_on_purpose(gone_pid):
                self._logger.info(f"{self.service_name} was stopped or restarted under the session — ending it")
                reason = EndReason.USER_STOP
            else:
                reason = EndReason.DAEMON_DIED
        if reason is EndReason.DAEMON_DIED:
            self._logger.error(
                f"{self.service_name} exited under the session — ending it; "
                "the sender has to reconnect"
            )
        await self.end_session(reason)
        self._publish()
        if reason is EndReason.DAEMON_DIED:
            self.broadcast_error(SourceErrorReason.STREAM_DISCONNECTED)

    async def _unit_stopped_on_purpose(self, gone_pid: Optional[int] = None) -> bool:
        """Whether the unit went down because someone asked — a stop, or a
        restart when `gone_pid`, the process that exited, is known — as
        opposed to failing.

        Measured 2026-09-24, read when the pidfd fired: a stop leaves the unit
        `inactive` with Result `success`, a crash `activating` (auto-restart)
        with `signal`; systemd also stops a unit that failed (an OOM stop),
        `deactivating` with a Result that is not `success`.

        A restart that was asked for (`systemctl restart`, an update) is over
        before the question arrives: 9 ms after the pidfd fired the unit was
        `active`, Result `success`, under a new MainPID (measured 2026-11-08).
        Restart= after a crash reads the same once its delay has run, but
        systemd counts that restart in NRestarts, and a stop or a restart that
        was asked for flushes the count (measured 2026-11-08, systemd 257; a
        `start` inside RestartSec does not). So a successor
        running with a count of 0 was started by a request. Read before systemd
        has reaped the exit, MainPID is still `gone_pid`: not a successor.

        False when systemd cannot be asked: the watch alone then says what it
        has always said.
        """
        state = await self._unit_state()
        if not state:
            return False
        active, result = state
        if result != "success":
            return False
        if active in ("inactive", "deactivating"):
            return True
        if gone_pid is None or active not in ("active", "activating"):
            return False
        successor = await self._unit_successor()
        if successor is None:
            return False
        main_pid, n_restarts = successor
        return main_pid not in (0, gone_pid) and n_restarts == 0

    async def _unit_state(self, unit: Optional[str] = None) -> Optional[Tuple[str, str]]:
        """(ActiveState, Result) of `unit` (the source's own by default), or
        None when systemd cannot be asked."""
        unit = unit or self.service_name
        if self._service_manager is None or not unit:
            return None
        try:
            return await self._service_manager.unit_state(unit)
        except Exception as e:
            self._logger.warning(f"Could not read the state of {unit}: {e}")
            return None

    async def _unit_successor(self) -> Optional[Tuple[int, int]]:
        """(MainPID, NRestarts) of the source's unit, or None when systemd
        cannot be asked."""
        if self._service_manager is None or not self.service_name:
            return None
        try:
            return await self._service_manager.main_pid_and_restarts(self.service_name)
        except Exception as e:
            self._logger.warning(f"Could not read the main process of {self.service_name}: {e}")
            return None

    async def _request_idle_end(self) -> None:
        """REQUEST_END: the pause outlived the delay — ask the daemon to end
        the session; the end comes back through reconcile().

        A daemon that does not take the request is restarted, the one lever
        left on a process that no longer answers; its exit is then the end
        Milō asked for. When even that fails the session stays: the daemon
        still holds it.
        """
        session = self._session
        if session is None or session.phase is not Phase.PAUSED:
            return
        session.end_requested = EndReason.IDLE_TIMEOUT
        self._logger.info(
            f"Paused for {self.auto_stop_delay:.0f}s — asking {self.service_name} to end the session"
        )
        try:
            taken = await self._request_end(session)
        except Exception as e:
            self._logger.error(f"Asking {self.service_name} to end the session failed: {e}")
            taken = False
        if taken:
            self._arm_timer("end_request", END_REQUEST_TIMEOUT_S, session)
            return
        self._logger.error(f"{self.service_name} did not take the request — restarting it")
        await self._restart_to_end(session)

    async def _restart_to_end(self, session: Session) -> None:
        """Restart the daemon holding `session`: the one lever left on a
        daemon that does not end it when asked. A watched daemon reports its
        exit (the end Milō asked for); an unwatched one cannot, and the
        restart has ended the session all the same."""
        if not await self._restart_service():
            self._logger.error(f"{self.service_name} could not be restarted — the session stays")
            return
        if self._daemon_watch is None and self._session is session:
            await self.end_session(session.end_requested or EndReason.IDLE_TIMEOUT)
            self._publish()

    async def _request_end(self, session: Session) -> bool:
        """Ask the daemon to end `session`. True when it took the request."""
        return False

    # === Abstract methods for subclasses ===

    @abstractmethod
    async def _do_start(self) -> bool:
        """
        Source-specific startup implementation.

        Should:
        - Start systemd service if needed
        - Establish connections
        - Publish the source's view (`_publish()`)

        Returns:
            True if startup successful
        """
        pass

    async def _cleanup(self) -> None:
        """
        Source-specific resource cleanup (connections, tasks, state).

        Override in subclasses to clean up before service stop.
        Called by the default _do_stop() and can be called from _do_start()
        on failure. The outer stop() method handles exceptions.
        """
        pass

    async def _do_stop(self) -> bool:
        """
        Stop the source: cleanup resources then stop the service.

        Default implementation calls _cleanup() then _stop_service().
        Override for custom shutdown logic (e.g., saving state before cleanup).
        The outer stop() method handles exceptions.

        Returns:
            True if shutdown successful
        """
        await self._cleanup()
        return await self._stop_service()

    async def _handle_command(self, cmd: str, params: Optional[BaseModel]) -> Dict[str, Any]:
        """
        Source-specific command handling.

        Override to implement source-specific commands. command() has already
        rejected unknown commands and validated params against COMMANDS[cmd], so
        params is the validated model (or None for no-param commands).

        Args:
            cmd: Command name (guaranteed present in COMMANDS)
            params: Validated parameter model, or None

        Returns:
            Response dict
        """
        return self.error_response(f"Unhandled command: {cmd}")

    async def refresh_metadata(self) -> bool:
        """Re-read the underlying player: its playhead goes through
        `_observe_position()`, anything else through the source's own state.

        Run by refresh_when_idle() for AudioStateMachine.refresh_active_view()
        on the active source (GET /api/audio/state, WS handshake), as a message
        to the actor. Default: no-op for sources whose player pushes
        everything through an event feed.

        Returns:
            True if the player was re-read.
        """
        return False

    # === Timers ===

    def _arm_timer(self, name: str, delay: float, token: Optional[object] = None) -> object:
        """Arm the timer `name` for `delay` seconds, replacing any armed one.

        The expiry is posted, not run: it takes its turn behind whatever the
        source is doing, and is dropped if the timer was disarmed or re-armed
        meanwhile. `token` defaults to a fresh one; a session passed as the
        token makes the expiry die with that session too.
        """
        self._disarm_timer(name)
        token = object() if token is None else token

        async def expire():
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                return
            self._post(Timer(token, name))

        self._timers[name] = (asyncio.create_task(expire()), token)
        return token

    def _disarm_timer(self, name: str) -> None:
        """Disarm `name`. An expiry already in the mailbox is dropped when its
        turn comes (its token no longer matches)."""
        armed = self._timers.pop(name, None)
        if armed is not None:
            armed[0].cancel()

    def _timer_armed(self, name: str) -> bool:
        return name in self._timers

    def _cancel_pause_timer(self) -> None:
        """Disarm the auto-stop timer."""
        self._disarm_timer("idle")

    def _idle_follows_phase(self, session: Session, before: Optional[Phase]) -> None:
        """The pause timer follows the phase, the one arming for every source:
        entering PAUSED arms it where the idle policy ends a long pause
        (AUTO_STOP_SUPPORTED) and the global delay is not 0; leaving PAUSED
        disarms it. Armed on the session, so it dies with it. The player's
        announcement moves the phase (mpv's `pause`, a daemon's snapshot), so
        a play handled before the expiry disarms it, and a stop cuts it
        short if it is already running."""
        if session.phase is Phase.PAUSED:
            if before is not Phase.PAUSED and self.AUTO_STOP_SUPPORTED and self.auto_stop_enabled:
                self._arm_timer("idle", self.auto_stop_delay, session)
        elif before is Phase.PAUSED:
            self._disarm_timer("idle")

    async def _on_auto_stop(self) -> None:
        """The pause timer expired under IdlePolicy.AUTO_STOP (REQUEST_END asks
        the daemon instead, `_request_idle_end`): the paused session ends,
        IDLE_TIMEOUT — what RESUME_POLICY keeps of it is what play brings back —
        and the source stays selected with no session. MpvAudioSource also
        stops the player."""
        if self._session is None:
            return
        await self.end_session(EndReason.IDLE_TIMEOUT)
        self._publish()

    AUTO_STOP_SETTINGS_KEY = "audio.auto_stop_delay"

    async def _load_auto_stop_config(self) -> None:
        """Load the global auto-stop delay from settings: at every start (the
        base's, before `_do_start`), and again when the setting changes."""
        if not self._settings_service or not self.AUTO_STOP_SUPPORTED:
            return

        try:
            delay = await self._settings_service.get_setting(self.AUTO_STOP_SETTINGS_KEY)
            if delay is not None:
                if delay == 0:
                    self.auto_stop_enabled = False
                    self.auto_stop_delay = 10.0
                else:
                    self.auto_stop_enabled = True
                    self.auto_stop_delay = float(delay)

            self._logger.info(
                f"Auto-stop: enabled={self.auto_stop_enabled}, "
                f"delay={self.auto_stop_delay}s"
            )
        except Exception as e:
            self._logger.error(f"Auto-stop settings load failed: {e}")

    async def reload_auto_stop_config(self) -> bool:
        """
        Reload the global auto-stop delay and refresh any running timer.

        Called from the settings API when the global delay changes so live
        sources pick up the new value without a restart.
        """
        await self._load_auto_stop_config()

        # Refresh a pending timer so the new delay takes effect immediately.
        # On a fresh token: an expiry of the old timer already in the mailbox
        # must not match the new one. The timer still dies with the session,
        # since end_session disarms every timer but a DeviceToken's.
        if self._timer_armed("idle"):
            if self.auto_stop_enabled:
                self._arm_timer("idle", self.auto_stop_delay)
            else:
                self._cancel_pause_timer()
        # A resume point on screen counts the new delay from now.
        elif self._session is None and self._resume_point is not None:
            self._set_resume_point(self._resume_point)

        return True

    # === Helper methods ===

    async def _start_service(self, service_name: str = None) -> bool:
        """Start a systemd service (defaults to self.service_name)."""
        name = service_name or self.service_name
        if not name:
            return True

        try:
            return await self._service_manager.start(name)
        except Exception as e:
            self._logger.error(f"Failed to start service {name}: {e}")
            return False

    async def _stop_service(self, service_name: str = None) -> bool:
        """Stop a systemd service (defaults to self.service_name)."""
        name = service_name or self.service_name
        if not name:
            return True

        try:
            return await self._service_manager.stop(name)
        except Exception as e:
            self._logger.error(f"Failed to stop service {name}: {e}")
            return False

    async def _restart_service(self, service_name: str = None) -> bool:
        """Restart a systemd service (defaults to self.service_name)."""
        name = service_name or self.service_name
        if not name:
            return True

        try:
            return await self._service_manager.restart(name)
        except Exception as e:
            self._logger.error(f"Failed to restart service {name}: {e}")
            return False

    async def _is_service_active(self, service_name: str = None) -> bool:
        """Check if a systemd service is active (defaults to self.service_name)."""
        name = service_name or self.service_name
        if not name:
            return True

        try:
            return await self._service_manager.is_active(name)
        except Exception as e:
            self._logger.error(f"Failed to check if service '{name}' is active: {e}")
            return False

    async def _service_main_pid(self) -> Optional[int]:
        """The pid of this source's daemon, 0 when it has none, or None when
        it cannot be named.

        For a source whose *session* belongs to a daemon rather than to a link:
        `Restart=` puts a unit back to active within seconds of a crash under a
        new process that knows nothing of the old session, so "is the unit up"
        is not the question. None on any failure — a dev host injects no
        manager, and a source that cannot name its daemon must claim nothing
        rather than declare the session dead.
        """
        if not self.service_name or self._service_manager is None:
            return None

        try:
            return await self._service_manager.main_pid(self.service_name)
        except Exception as e:
            self._logger.warning(f"Could not read the main pid of {self.service_name}: {e}")
            return None

    async def _service_main_start_mono(self) -> Optional[int]:
        """When this source's daemon process started (µs, CLOCK_MONOTONIC), or
        None when it cannot be told — like `_service_main_pid`, claiming
        nothing then."""
        if not self.service_name or self._service_manager is None:
            return None
        try:
            return await self._service_manager.main_start_monotonic_usec(self.service_name)
        except Exception as e:
            self._logger.warning(f"Could not read when {self.service_name} started: {e}")
            return None

    async def probe_service_active(self) -> Optional[bool]:
        """Whether this source's unit is still up, or None when it cannot be told.

        Distinct from `_is_service_active`, which answers True for a source
        owning no unit — right for "is my service up", wrong for the question
        the state machine asks after a stop came back False: is something still
        holding the device? A source with no unit is holding nothing.
        """
        if not self.service_name:
            return False
        return await self._service_manager.probe_active(self.service_name)

    async def unit_active_state(self) -> Optional[str]:
        """This source's unit's ActiveState — `inactive` when the source owns
        no unit — or None when it cannot be read.

        What `probe_service_active` cannot say: it answers False for a unit
        still stopping (`deactivating`) as for one that is down, and a stop cut
        by its budget while systemd waits out the daemon's exit is the first
        case. The daemon still holds its device until then.
        """
        if not self.service_name:
            return "inactive"
        state = await self._unit_state()
        return None if state is None else state[0]

    async def wait_for_daemon_exit(self, timeout: float) -> Optional[bool]:
        """Wait, at most `timeout` seconds, for this source's daemon process to
        exit: what a unit read `deactivating` is waiting for, and what holds
        the device until then. Heard through a pidfd (ProcessWatch) when it
        happens, never polled.

        True once it has exited (a unit with no main process has nothing left
        to exit), False when `timeout` passed first, None when the daemon could
        not be named — nothing is claimed then.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        pid = await self._service_main_pid()
        if pid is None:
            return None
        if pid == 0:
            return True
        exited = loop.create_future()
        watch = ProcessWatch(pid, lambda: exited.done() or exited.set_result(None))
        try:
            await asyncio.wait_for(exited, max(0.0, deadline - loop.time()))
        except asyncio.TimeoutError:
            return False
        finally:
            watch.close()
        return True

    async def stop_unit(self) -> bool:
        """Stop this source's unit, outside the mailbox: the state machine's
        last resort once a STOP came back False and `probe_service_active`
        still saw the unit up.

        Touches systemd only, never the session — a mailbox message could wait
        behind the feeds of a player still playing. The end that follows comes
        through the player's link or the pidfd watch, as a unit stopped on
        purpose: USER_STOP.
        """
        return await self._stop_service()

    async def _start_service_and_wait(self, settle: float = 0.5) -> bool:
        """Start the systemd service and wait for it to settle."""
        if not await self._start_service():
            return False
        await asyncio.sleep(settle)
        return True

    async def _restart_service_and_wait(self, settle: float = 0.5) -> bool:
        """Restart the systemd service and wait for it to settle."""
        if not await self._restart_service():
            return False
        await asyncio.sleep(settle)
        return True

    async def initialize(self) -> bool:
        """
        Initialize the audio source.

        Called during application startup for sources that need
        early initialization (e.g., loading station data for API access).
        """
        self._initialized = True
        return True

    def broadcast_error(self, reason: str) -> None:
        """
        Broadcast a failed *operation* to the UI notification banner.

        Bypasses the active-source filter so errors are always shown
        regardless of which source is currently active.

        The source itself stays operational — a station that will not tune
        leaves the browser perfectly usable. A source whose start failed is
        `service: failed` in the state instead (the state machine settles it);
        the two never ride on the same event.
        """
        if not self.state_machine:
            return

        self._error_active = True
        self._bg.spawn(
            self.state_machine.broadcast(SourceError(
                source=self.source.value,
                reason=reason,
            )),
            label="broadcast_error",
        )

    def broadcast_error_cleared(self) -> None:
        """
        Clear any displayed error for this source.

        No-op if no error was previously broadcast — call sites can invoke
        this unconditionally on successful operations without producing wire
        noise. The UI dismisses the banner when the event is emitted.
        """
        if not self.state_machine or not self._error_active:
            return

        self._error_active = False
        self._bg.spawn(
            self.state_machine.broadcast(
                SourceErrorCleared(source=self.source.value)
            ),
            label="broadcast_error_cleared",
        )

    def success_response(self, message: str = None, **kwargs) -> Dict[str, Any]:
        """
        Create a success response for commands.

        Args:
            message: Optional success message
            **kwargs: Additional fields

        Returns:
            Response dict with success=True
        """
        response = {"success": True}
        if message:
            response["message"] = message
        return {**response, **kwargs}

    def error_response(self, error: str, **kwargs) -> Dict[str, Any]:
        """
        Create an error response for commands.

        Args:
            error: Error message
            **kwargs: Additional fields

        Returns:
            Response dict with success=False
        """
        return {"success": False, "error": error, **kwargs}
