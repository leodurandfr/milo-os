# backend/core/state.py
"""
Audio State Machine - single source of truth for audio state.

Owns the selection (which source, whether a switch is under way) and the
service axis (running, starting, failed), composes them with what the selected
source publishes (its view) and with every source's availability into the one
`AudioState` the wire carries, and broadcasts
it as `source/state` whenever it changes.

Usage:
    from backend.core.state import AudioStateMachine

    state_machine = AudioStateMachine()

    # Activate a source
    await state_machine.transition_to_source(AudioSource.RADIO)
"""
import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, Awaitable, Callable, Dict, List, Optional

from backend.core.models.audio_state import (
    AudioSource,
    ConnectivityLevel,
    NetworkRequirement,
    NetworkUnavailable,
)
from backend.core.models.audio_wire import (
    AudioState,
    Availability,
    PositionAnchor,
    ServiceError,
    SourceView,
)
from backend.core.models.session import ServiceState
from backend.core.models.ws_events import (
    AudioStateChanged,
    SourcePosition,
    SourceSessionEnded,
    WsEvent,
)
from backend.core.audio_source import BaseAudioSource
from backend.shared.clock_step import WallClockStepWatch
from backend.shared.decorators import handle_errors
from backend.shared import timing

logger = logging.getLogger(__name__)


@dataclass
class SystemAudioState:
    """The state machine's own record. What the wire shows is composed from
    it by `AudioStateMachine.state()`."""
    active_source: AudioSource = AudioSource.NONE
    # A source switch is running: the target's publishes are dropped until the
    # post-start resync reads its view.
    transitioning: bool = False
    # Multiroom toggles in flight (AudioRoutingService, `multiroom_switch()`).
    multiroom_switches: int = 0
    # The last start failed (sticky until a start succeeds): `service: failed`.
    service_error: Optional[ServiceError] = None
    # What the active source last published.
    view: SourceView = field(default_factory=SourceView)

    @property
    def switching(self) -> bool:
        return self.transitioning or self.multiroom_switches > 0


def _without_position(state: Dict[str, Any]) -> Dict[str, Any]:
    """The wire state minus the position axis, for "did it change"."""
    session = state.get("session")
    if not session or session.get("position") is None:
        return state
    return {**state, "session": {**session, "position": True}}


class AudioStateMachine:
    """
    Audio state machine - WebSocketManager for frontend broadcasting.

    Lock order: `_transition_lock` → `_state_lock`, never the reverse. The
    transition lock serializes whole source lifecycles (stop old / start new,
    seconds long); the state lock guards individual `system_state` writes and
    is held for microseconds. Taking the transition lock while holding the
    state lock would deadlock against transition_to_source(), which holds the
    former across every acquisition of the latter. The multiroom reroute obeys
    the same order: reroute_active_source() takes the transition lock and
    AudioRoutingService holds only its own `_routing_lock` above it.

    `_publish_lock` is taken last and alone: it orders what goes on the wire,
    so a state composed later is never sent before one composed earlier.
    """

    # Above one SystemdServiceManager call, deliberately not above a whole
    # transition. Dominating one is not achievable with a single number: a
    # transition costs 2 systemd calls on an mpv source and 4 on Bluetooth,
    # whose _do_start and _do_stop drive three units each — sizing for that
    # case puts the guard past 60s, and `_transition_lock` is held throughout,
    # so the appliance would ignore every source press for a minute on any
    # switch that wedges. The guard exists to stop the UI hanging forever on a
    # leaf that has no bound of its own (_save_progress writing to the SD card,
    # a _do_start reading the network), which argues for a short number.
    #
    # At 10.0 it sat below a single one of those calls, so it fired on bounded
    # work still legitimately in flight — measured on the unit, a stop issued
    # at 22:31:28.650 reached PID 1 only at 22:31:40.745 while the guard cut at
    # 22:31:38.4. 15.0 clears one call and nothing more; what happens *after*
    # it fires (a blind second stop, a "would not stop" nobody verified) is the
    # part that misreports, and it is not addressed here.
    TRANSITION_TIMEOUT = 15.0
    # How much longer a failed transition waits for a teardown the budget cut,
    # before giving the lock back with the unit possibly still stopping.
    TEARDOWN_GRACE = 15.0
    # How long a stop cut while its unit was still `deactivating` waits for
    # the daemon to exit before what follows goes ahead over it. A unit with no
    # TimeoutStopSec of its own (the mpv sources, Mac, AirPlay, BlueALSA) may
    # take systemd's 90 s default. Not paid out of TRANSITION_TIMEOUT: the stop
    # that found the unit stopping has already spent most of it.
    STOPPING_UNIT_WAIT_S = 15.0
    # Given to ALSA to release the device between a source's RELEASE and the
    # snapcast reconcile that reopens it.
    ALSA_RELEASE_SETTLE_S = 0.5
    INACTIVITY_TIMEOUT = 43200  # 12 hours in seconds

    def __init__(self):
        self.system_state = SystemAudioState()
        self.sources: Dict[AudioSource, Optional[BaseAudioSource]] = {
            source: None for source in AudioSource
            if source != AudioSource.NONE
        }
        self._transition_lock = asyncio.Lock()
        self._state_lock = asyncio.Lock()
        self._publish_lock = asyncio.Lock()
        # The last state broadcast, position axis aside, and the last anchor
        # sent (in that state or on its own).
        self._last_published: Optional[Dict[str, Any]] = None
        self._last_position: Optional[Dict[str, Any]] = None
        # Session ends not yet on the wire: each goes out ahead of the next
        # publish, so no client reads it after the state it led to.
        self._ended_sessions: List[SourceSessionEnded] = []

        # Inactivity monitor
        self._last_activity_time: float = monotonic()
        self._inactivity_monitor_task: Optional[asyncio.Task] = None
        self._clock_step_watch: Optional[WallClockStepWatch] = None

        # Set after creation in dependencies.py (circular dependency resolution).
        # Ownership map of the back-references composed into the state:
        #   routing_service      → multiroom_enabled; also points the rooms at
        #                          a source's stream before its start
        #   camilladsp_service   → effects_enabled (DSP plane; named for what it
        #                          holds — EQ is just one of its effects)
        #   connectivity_service → availability, crossed with each source's
        #                          NETWORK_REQUIREMENT
        #   install_service      → availability of a source whose component
        #                          the unit is installing; a start that
        #                          finds it missing asks for it and fails
        self.ws_manager = None
        self.routing_service = None
        self.camilladsp_service = None
        self.connectivity_service = None
        self.install_service = None
        self.push_service = None

    def register_source(self, source: AudioSource, instance: BaseAudioSource) -> None:
        """Register an audio source implementation."""
        if source in self.sources:
            self.sources[source] = instance
            logger.info(f"Source registered: {source.value}")

    def get_source(self, source: AudioSource) -> Optional[BaseAudioSource]:
        """Get audio source implementation for a specific source."""
        return self.sources.get(source)

    # === The state ===

    def _connectivity_reason(self, source: AudioSource) -> Optional[str]:
        """Whether `source` is blocked by the current link, and how.

        Two axes, both of which must say so: what NetworkManager reports, and
        what the source needs. A LAN-only link breaks Spotify and leaves
        AirPlay untouched; nothing breaks Bluetooth. Reporting on the level
        alone is what made the old banner fire while playing a CD.

        None whenever the source can work — including on UNKNOWN, the
        fail-open level.
        """
        if self.connectivity_service is None:
            return None

        level = self.connectivity_service.level
        if level in (ConnectivityLevel.FULL, ConnectivityLevel.UNKNOWN):
            return None

        instance = self.sources.get(source)
        requirement = instance.NETWORK_REQUIREMENT if instance else NetworkRequirement.NONE
        if requirement == NetworkRequirement.NONE:
            return None

        if level == ConnectivityLevel.NONE:
            return NetworkUnavailable.NO_NETWORK.value

        # PORTAL / LIMITED: the LAN is up, so only internet sources are blocked.
        if requirement == NetworkRequirement.INTERNET:
            return NetworkUnavailable.NO_INTERNET.value
        return None

    def availability_of(self, source: AudioSource) -> Optional[str]:
        """Why `source` cannot work now, or None: the link first, then a
        component the unit is installing for it, then the source's own reason."""
        reason = self._connectivity_reason(source)
        if reason is not None:
            return reason
        if self.install_service is not None:
            reason = self.install_service.reason(source)
            if reason is not None:
                return reason
        instance = self.sources.get(source)
        if instance is None:
            return None
        try:
            return instance.availability()
        except Exception as e:
            logger.error(f"{source.value} could not say whether it is available: {e}")
            return None

    def _service(self) -> ServiceState:
        sm = self.system_state
        if sm.active_source == AudioSource.NONE:
            return ServiceState.STOPPED
        if sm.transitioning:
            return ServiceState.STARTING
        if sm.service_error is not None:
            return ServiceState.FAILED
        if sm.switching:
            return ServiceState.STARTING
        return ServiceState.RUNNING

    def state(self) -> AudioState:
        """The whole state, as the wire carries it."""
        sm = self.system_state
        service = self._service()
        view = sm.view
        return AudioState(
            source=sm.active_source,
            switching=sm.switching,
            service=service,
            service_error=sm.service_error if service is ServiceState.FAILED else None,
            availability=Availability(**{
                source.value: self.availability_of(source)
                for source in AudioSource if source != AudioSource.NONE
            }),
            session=view.session,
            controls=list(view.controls) if service is ServiceState.RUNNING else [],
            resume=view.resume if view.session is None else None,
            details=view.details,
            multiroom_enabled=(
                self.routing_service.multiroom_enabled if self.routing_service else False
            ),
            equalizer_effects_enabled=(
                self.camilladsp_service.effects_enabled if self.camilladsp_service else False
            ),
        )

    def get_current_state(self) -> Dict[str, Any]:
        """The state as a JSON-ready dict (GET /api/audio/state, initial_state)."""
        return self.state().wire()

    async def publish_state(self) -> None:
        """Broadcast what moved since the last broadcast: `source/state` when
        anything but the playhead did, else `source/position` when the
        playhead alone did (a seek, a drift past the tolerance), else
        nothing.

        Every writer of anything the state is composed of calls it: the
        transitions, a source's publish, a source's availability, the
        connectivity service, the multiroom and equalizer toggles.
        """
        async with self._publish_lock:
            while self._ended_sessions:
                await self.broadcast(self._ended_sessions.pop(0))
            state = self.state()
            wire = state.wire()
            key = _without_position(wire)
            session = wire["session"]
            position = session["position"] if session else None
            if key != self._last_published:
                self._last_published = key
                self._last_position = position
                await self.broadcast(AudioStateChanged(**state.model_dump()))
            elif position is not None and position != self._last_position:
                self._last_position = position
                await self.broadcast(SourcePosition(
                    source=wire["source"], session_id=session["id"],
                    position=PositionAnchor(**position),
                ))

    def session_ended(self, event: SourceSessionEnded) -> None:
        """Queue a session's end for the next publish, ahead of its state.

        Synchronous on purpose: a source's own background tasks are cancelled
        by the STOP that can follow an end at once, and a clients' podcast card
        marks an episode listened only while its state still names the session
        the end names (frontend podcastStore.handleSessionEnded)."""
        self._ended_sessions.append(event)

    @contextlib.asynccontextmanager
    async def multiroom_switch(self):
        """Hold `switching` for a whole multiroom toggle (AudioRoutingService):
        from its start to the end of its volume sync. Its end is the first
        state where `switching` is false again.
        `restart_source_if_active` holds it too, around the source it carries:
        the flag is "a switch is in flight", whichever one it is."""
        async with self._state_lock:
            self.system_state.multiroom_switches += 1
        await self.publish_state()
        try:
            yield
        finally:
            async with self._state_lock:
                self.system_state.multiroom_switches -= 1
            await self.publish_state()

    async def reroute_active_source(
        self, apply_mode: Callable[[], Awaitable[None]]
    ) -> None:
        """Carry the active source across a multiroom MILO_MODE change.

        Under the transition lock, so it is mutually exclusive with
        transition_to_source(). The source to carry is read *inside* that lock,
        never handed in: a caller's read predates the lock, and a source picked
        in that window would be rerouted as the one it replaced — restarting a
        stopped source next to the new one.

        Posts RELEASE, runs `apply_mode` (snapcast reconcile + routing.env,
        owned by AudioRoutingService), then posts ACQUIRE. Messages the source
        receives meanwhile wait their turn in its mailbox. What the source
        publishes meanwhile reaches the wire live: `switching` (held by the
        caller, `multiroom_switch()`) already says the service is starting.
        ACQUIRE follows RELEASE even when `apply_mode` raised: the mode in force
        is then the old one, and a source left released would stay silent under
        it (as Spotify's output was, parked on `null`). `apply_mode` raising is
        re-raised after that, once the state says how the ACQUIRE went. One
        that does not come back raises nothing of its own: the source is
        settled as a failed start (stopped, `service: failed`), so re-selecting
        it is the retry.
        """
        async with self._transition_lock:
            active = self.system_state.active_source
            instance = self.sources.get(active) if active != AudioSource.NONE else None

            if instance is None:
                await apply_mode()
                return
            await self._carry(active, instance, apply_mode)

    async def restart_source_if_active(
        self, source: AudioSource, apply: Callable[[], Awaitable[None]]
    ) -> Optional[bool]:
        """Run `apply`, carrying `source` across it when it is the active one.

        The Mac panel's Apply restarts roc-recv on its new settings this way:
        carried by the source (RELEASE, `apply`, ACQUIRE, as a multiroom toggle
        does), the restart ends the session as a reroute each Mac reattaches
        from, where a restart behind the source's back read as the daemon dying.
        When another source is active `apply` runs alone: a receiver started for
        a setting while another source played put a second stream into
        CamillaDSP.

        Unlike `reroute_active_source`, no caller holds `switching` around it,
        so it holds it itself while the source is carried — without it clients
        saw the Mac session end and the idle card for the second roc-recv took
        to come back. Answers whether the source came back; None when it was not
        the active one.
        """
        async with self._transition_lock:
            instance = self.sources.get(source)
            if self.system_state.active_source != source or instance is None:
                await apply()
                return None
            async with self.multiroom_switch():
                return await self._carry(source, instance, apply)

    async def _carry(self, active: AudioSource, instance, apply_mode: Callable[[], Awaitable[None]]) -> bool:
        """RELEASE, `apply_mode`, ACQUIRE — under the transition lock the caller holds."""
        # Held across the three steps: a command, a daemon's message or a stop
        # arriving meanwhile waits for the whole of it, instead of landing on a
        # released source or being undone by the reacquire.
        async with instance.hold_mailbox():
            # The device is freed first: in direct mode the source holds
            # CamillaDSP's input, in multiroom mode snapclient needs it.
            logger.info("Releasing source %s to free the ALSA device", active.value)
            await instance.release_for_reroute()
            await asyncio.sleep(self.ALSA_RELEASE_SETTLE_S)

            switch_failed: Optional[BaseException] = None
            try:
                await apply_mode()
            except Exception as e:
                switch_failed = e

            logger.info("Re-acquiring source %s", active.value)
            reacquired = False
            try:
                reacquired = await instance.acquire_after_reroute()
                if not reacquired:
                    logger.warning(
                        "Source %s re-acquire returned False after the reroute; "
                        "settling it failed", active.value
                    )
            except Exception as e:
                logger.warning(
                    "Source %s re-acquire failed after the reroute; settling it failed: %s",
                    active.value, e,
                )
            if not reacquired:
                # Silent and not started: settled as a failed start, so the card
                # offers the retry and re-selecting the source is that retry.
                # The failure lands before the stop.
                error = ServiceError(
                    reason="start_failed",
                    message=f"{active.value} did not come back after the output switch",
                )
                await self._land_failure(active, error)
        if not reacquired:
            # Nothing awaited between the hold's end and this stop's post, so
            # the mailbox has not run what queued behind the hold: the stop
            # answers it as interrupted, never run against a stopped source.
            await self._settle_failed_transition(active, error, None)
        elif self.system_state.service_error is not None:
            # The reacquire is a full start that succeeded: the one thing
            # that lifts a failed start, which no publish of the source's may do.
            await self._resync_after_start(active, instance)
        if switch_failed is not None:
            raise switch_failed
        return reacquired

    async def _resync_after_start(self, active: AudioSource, instance) -> None:
        """Take the source's own view as the machine's, after a start succeeded."""
        async with self._state_lock:
            if self.system_state.active_source != active:
                return
            self.system_state.view = instance.view
            self.system_state.service_error = None
        await self.publish_state()

    async def transition_to_source(
        self,
        target_source: AudioSource,
        expected_source: Optional[AudioSource] = None,
        *,
        expected_activity: Optional[float] = None,
    ) -> bool:
        """Perform transition to new source with timeout.

        A selection that switches or retries a source counts as activity for
        the inactivity sweep, whether its start succeeds or fails; re-selecting
        the source already running changes nothing, the stamp included.

        Args:
            target_source: The source to transition to.
            expected_source: If set, the transition is skipped when the current
                active source no longer matches (the inactivity monitor's CAS
                guard, first half — catches a *different* source activated
                between the decision and the lock acquisition).
            expected_activity: If set, the transition is skipped when the
                activity stamp moved since the caller read it (second half —
                the same source retried meanwhile, or a session that opened,
                which the source alone cannot tell apart).
        """
        async with self._transition_lock:
            return await self._transition(
                target_source, expected_source, expected_activity=expected_activity,
            )

    async def retire_source(self, source: AudioSource, systemd_manager) -> bool:
        """Take a source the dock turned off out of play (`PUT /api/settings/dock-apps`).

        The active one is left for none, as a selection of none would; any
        other has its unit — the one it declares, which the boot's sweep
        (`stop_lingering_units`) reads too — stopped. Which of the two is read
        under the transition lock, so the retire comes after every selection
        asked before it: read outside it, a selection of the source queued
        behind a running transition found its unit already stopped, started
        it, and left it playing with no tile. Answers whether the source is
        out of play.
        """
        async with self._transition_lock:
            if self.system_state.active_source == source:
                return await self._transition(AudioSource.NONE)
            instance = self.sources.get(source)
            unit = instance.service_name if instance else None
            if not unit:
                return True
            logger.info("Stopping the unit of %s, turned off in the dock: %s", source.value, unit)
            return await systemd_manager.stop(unit)

    async def _transition(
        self,
        target_source: AudioSource,
        expected_source: Optional[AudioSource] = None,
        *,
        expected_activity: Optional[float] = None,
    ) -> bool:
        """`transition_to_source`'s work, under the transition lock its caller holds."""
        logger.debug(
            "START TRANSITION: %s -> %s",
            self.system_state.active_source.value,
            target_source.value
        )

        # CAS guard: abort if active source changed since caller's decision
        if expected_source is not None and self.system_state.active_source != expected_source:
            logger.info(
                "Transition skipped: expected %s but active is %s",
                expected_source.value,
                self.system_state.active_source.value
            )
            return False

        if expected_activity is not None and self._last_activity_time != expected_activity:
            logger.info(
                "Transition skipped: %s saw activity since the caller's decision",
                self.system_state.active_source.value,
            )
            return False

        # Re-selecting the active source is a no-op — unless its last start
        # failed, where the same gesture is the retry: a failed transition
        # leaves its source selected, so this is the path back.
        if self.system_state.active_source == target_source and \
           self.system_state.service_error is None:
            logger.info(f"Already on source {target_source.value}")
            return True

        # The key always exists — self.sources is built with every AudioSource
        # as a key — so it is the value that says whether a source was
        # registered. Checked here, before the old source is stopped.
        if target_source != AudioSource.NONE and not self.sources.get(target_source):
            logger.error(f"No source registered for: {target_source.value}")
            return False

        # The previous source's teardown, while it runs. The timeout below
        # cuts the *wait* for it, never the teardown itself (it is shielded,
        # and a source's stop runs in its own actor): a failed transition
        # waits for it to end before settling, so nothing — not even the
        # user's retry, queued on the lock — starts over a source still
        # letting go of the device.
        teardown: Optional[asyncio.Task] = None
        # The transition lock taken (the caller holds it, so the wait of a
        # transition queued behind another is not counted) → the final
        # publish, for a transition that succeeds; a failed one says so on its
        # own (`Transition failed`).
        timer = timing.start(
            "source.transition",
            f"{self.system_state.active_source.value} -> {target_source.value}",
        )

        try:
            async with asyncio.timeout(self.TRANSITION_TIMEOUT) as budget:
                async with self._state_lock:
                    old_source = self.system_state.active_source
                    self.system_state.transitioning = True
                    self.system_state.active_source = target_source
                    self.system_state.view = SourceView()
                    # A retry of a failed source starts from a clean slate.
                    self.system_state.service_error = None
                    # Stamped with the selection, so a start that fails is
                    # not swept at the next tick, and no tick lands in the
                    # final publish of one that succeeds.
                    self._last_activity_time = monotonic()

                await self.publish_state()

                # Stop old source
                if old_source != AudioSource.NONE:
                    teardown = asyncio.ensure_future(self._stop_source(old_source))
                    teardown.set_name(old_source.value)
                    stopping = await asyncio.shield(teardown)
                    if stopping is not None:
                        await self._wait_for_unit_down(stopping, budget)
                    # Over, its wait included: a failure from here on has
                    # nothing of it left to wait for.
                    teardown = None

                # Start new source — in multiroom, once every room is on its
                # stream, so its first samples are heard: the meta stream
                # left alone held the old one for its idle_threshold.
                if target_source != AudioSource.NONE:
                    if self.routing_service:
                        await self.routing_service.point_multiroom_at(target_source)
                    success = await self._start_source(target_source)
                    if not success:
                        raise ValueError(f"Failed to start {target_source.value}")

                async with self._state_lock:
                    self.system_state.transitioning = False
                    # Resync from the source's actual post-start view. This
                    # recovers any publish dropped while transitioning
                    # (_do_start may have opened a session) — there is no
                    # buffer/replay, just this re-read.
                    source = self.sources.get(target_source)
                    self.system_state.view = source.view if source else SourceView()

                await self.publish_state()
                timer.stop()

                # The one place the two axes are worth recording: a source
                # that started fine and still cannot work. Without it, "the
                # card showed the wrong screen" is unfalsifiable from the
                # logs — nothing else prints what the state carried.
                blocked = (
                    self.availability_of(target_source)
                    if target_source != AudioSource.NONE else None
                )
                logger.info(
                    "Transition completed: %s%s",
                    target_source.value,
                    f" (unavailable: {blocked})" if blocked else "",
                )
                return True

        except Exception as e:
            timer.cancel()
            # A timeout only earns its own reason; both failures settle
            # identically (asyncio.TimeoutError is a builtin Exception).
            if isinstance(e, asyncio.TimeoutError):
                error = ServiceError(
                    reason="start_timeout",
                    message=f"Transition timeout after {self.TRANSITION_TIMEOUT}s",
                )
            else:
                error = ServiceError(reason="start_failed", message=str(e))

            blocked = self._connectivity_reason(target_source)
            # WARNING, never ERROR. This module's logger is under the
            # `backend` hierarchy, which WebSocketLogHandler forwards to the
            # notification banner wholesale, so an ERROR here would be a
            # second user-facing report of one failure — the state already
            # says `service: failed`, and the card offers the retry.
            # errors.log and the journal keep WARNING and above.
            # The target first: a failed transition leaves it selected, and
            # the logs page reads which source was then from this line
            # (core/system/logs/service.py::_source_state_at).
            logger.warning(
                "Transition failed: %s: %s%s",
                target_source.value,
                error.message,
                f" (link is {blocked})" if blocked else "",
            )
            await self._land_failure(target_source, error)
            await self._settle_failed_transition(target_source, error, teardown)
            return False

    async def _land_failure(self, source: AudioSource, error: ServiceError) -> None:
        """Put a failed start on the wire before its source is stopped.

        `transitioning` is cleared in the same write: a "starting" left in it
        drew a spinner under the failure for as long as the failed target took
        to stop.
        """
        async with self._state_lock:
            self.system_state.transitioning = False
            self.system_state.view = SourceView()
            self.system_state.service_error = (
                error if source != AudioSource.NONE else None
            )
        await self.publish_state()

    async def update_source_view(self, source: AudioSource, view: SourceView) -> None:
        """Take what `source` published as the state's, and broadcast what
        moved (publish_state)."""
        async with self._state_lock:
            if source != self.system_state.active_source:
                logger.debug(f"Ignoring a publish from inactive source: {source.value}")
                return

            # Dropped, not buffered: publishes from _do_start during a transition
            # are recovered by the post-start resync in transition_to_source().
            if self.system_state.transitioning:
                logger.debug(f"Ignoring a publish during transition: {source.value}")
                return

            # A failed start is only lifted by a start that succeeds — through
            # the resync of a transition or of a reroute, never through here. A
            # source with a feed that outlives its start (the CD's disc watcher)
            # otherwise published over it: the card lost "Retry" and
            # re-selecting became a no-op.
            if self.system_state.service_error is not None:
                logger.debug(f"Ignoring a publish from {source.value}: its start failed")
                return

            # A live session is activity, and so is its end: one that published
            # nothing for hours (a Mac, a station with no titles) would otherwise
            # be found idle since it opened, seconds after it ended.
            if view.session is not None or self.system_state.view.session is not None:
                self._last_activity_time = monotonic()
            self.system_state.view = view

        await self.publish_state()

    @handle_errors(default=False, level='warning')
    async def refresh_active_view(self) -> bool:
        """Re-read the active source's player before the state is read
        (GET /api/audio/state, WS handshake), so the anchor it carries is the
        player's own. A move beyond the tolerance is published by the source
        itself; this copy only makes the read current.
        """
        active = self.system_state.active_source
        if active == AudioSource.NONE:
            return False

        source = self.sources.get(active)
        if not source:
            return False

        if not await source.refresh_when_idle():
            return False

        # The hook awaited the source's player, and a transition may have run
        # inside that await: a switch away makes this the outgoing source's
        # view, and one still in flight owns the record until its post-start
        # resync. Either way the read is stale.
        async with self._state_lock:
            sm = self.system_state
            if sm.active_source != active or sm.transitioning or sm.service_error is not None:
                return False
            sm.view = source.view
        return True

    @handle_errors(default=None)
    async def _stop_source(self, source: AudioSource) -> Optional[AudioSource]:
        """Stop specified source; when its unit is seen still up, stop the unit.
        Returns `source` when its unit was left stopping, for the caller to
        wait on (`_wait_for_unit_down`), else None.

        `stop()` reports its own refusal at warning — journal-only. A STOP can
        fail before it reaches the unit (the podcast's progress save raising
        first) and leave the daemon playing, and nothing downstream fails on
        it: mpv starts `--idle` with no output open, and each source writes its
        own Loopback substream. Starting the next source over it kept the old
        one audible (in multiroom, in every room), so the unit is stopped here,
        and the end that follows is the source's own (USER_STOP) — so is one
        read `active` over D-Bus after a probe that did not answer. A stop
        whose budget ran out while systemd was still waiting for the daemon to
        exit leaves the unit `deactivating`, the daemon still holding its
        device: that one is not stopped again, it is waited for — and so is a
        unit found stopping after a probe that did not answer, or after a unit
        stop of its own that came back False.

        The verdict is deliberately *not* propagated. Refusing the transition
        would turn every unclean stop into a source selection the user cannot
        make, and the two unwind callers could not act on it either.
        """
        instance = self.sources.get(source)
        if not instance or await instance.stop():
            return None

        # Selected again while this stop ran (a teardown the budget gave up on,
        # or a retry): its START comes next — queued behind this STOP, or next
        # in this task — and a unit stopped now could go down under it. Read
        # before the probe: a queued START runs while the probe answers.
        sm = self.system_state
        selected_again = sm.transitioning and sm.active_source == source

        # stop() answers False for two different facts: the unit refused, or
        # the call ran out of budget with nothing confirmed. Only the first
        # justifies a line that reaches the banner — the second used to borrow
        # its wording and accuse a source that had already stopped.
        still_up = await instance.probe_service_active()
        # Not seen up, two ways: the probe read the unit not active (down, or
        # still on its way down — it cannot tell), or it did not answer, of the
        # same saturated I/O as a cut STOP. One read of the unit says which; a
        # unit read `active` after a probe that did not answer is up, and is
        # stopped as one the probe saw up would be.
        state = None if still_up is True else await instance.unit_active_state()
        if still_up is None and state == "active":
            still_up = True
        if still_up is True and selected_again:
            logger.error(
                "%s would not stop; selected again, its start takes the unit over",
                source.value,
            )
            return None
        if still_up is True:
            logger.error("%s would not stop; stopping its unit", source.value)
            if await instance.stop_unit():
                return None
            # Refused, or cut by its budget while systemd waits out the
            # daemon — which leaves the unit `deactivating` as often as a cut
            # STOP does: read it again.
            state = await instance.unit_active_state()

        # Not confirmed down: a stopping unit is waited for whichever way it
        # was found. Never a stop sent on an unread state.
        if state == "deactivating":
            if not selected_again:
                return source
            logger.warning(
                "%s stop was cut while its unit was still stopping; selected "
                "again, its start queues behind the stop", source.value,
            )
        elif still_up is True:
            if state in ("inactive", "failed"):
                logger.info(
                    "%s unit stop was reported failed, but its unit is down", source.value
                )
            elif state is None:
                logger.warning(
                    "%s unit stop went unconfirmed — its unit's state could not "
                    "be read", source.value,
                )
            else:
                logger.error(
                    "%s unit refused its stop too; it may still be playing", source.value
                )
        elif still_up is None and state not in ("inactive", "failed"):
            logger.warning(
                "%s stop went unconfirmed — the unit may still hold the device",
                source.value,
            )
        elif state in ("inactive", "failed"):
            logger.info(
                "%s stop was reported failed, but its unit is down", source.value
            )
        elif state is None:
            logger.warning(
                "%s stop went unconfirmed — its unit's state could not be read",
                source.value,
            )
        else:
            logger.warning(
                "%s stop was reported failed, and its unit is %s", source.value, state
            )
        return None

    async def _wait_for_unit_down(
        self, source: AudioSource, budget: Optional[asyncio.Timeout] = None
    ) -> None:
        """Wait for the daemon of `source`, whose unit a stop left `deactivating`,
        to exit — at most STOPPING_UNIT_WAIT_S — so that what follows (the next
        source, or a retry once a failed transition settled) does not play over
        it.

        `budget` is the transition's: the wait is not counted against it. Its
        stop already spent most of it (a stop cut at CONTROL_TIMEOUT), and the
        wait counted would fail the very transition it holds for. Nor is what
        follows held to what the stop left: after a wait, the rest of the
        transition (the multiroom pointing, the target's start) is given a
        fresh TRANSITION_TIMEOUT — what it has behind a stop that answered at
        once. The remainder alone was 1.5 to 2.5 s, short of one start. Still a
        bound: a start that hangs fails start_timeout that long after the wait,
        never STOPPING_UNIT_WAIT_S later.
        """
        instance = self.sources.get(source)
        if instance is None:
            return
        logger.warning(
            "%s stop was cut while its unit was still stopping; waiting for its "
            "daemon to exit", source.value,
        )
        loop = asyncio.get_running_loop()
        began = loop.time()
        deadline = budget.when() if budget is not None and not budget.expired() else None
        if deadline is not None:
            budget.reschedule(deadline + self.STOPPING_UNIT_WAIT_S)
        exited = await instance.wait_for_daemon_exit(self.STOPPING_UNIT_WAIT_S)
        if deadline is not None and not budget.expired():
            # Never short of what was left, since the deadline was at most
            # TRANSITION_TIMEOUT past the wait's start.
            budget.reschedule(loop.time() + self.TRANSITION_TIMEOUT)

        if exited:
            logger.info(
                "%s daemon exited %.1fs into the wait", source.value, loop.time() - began
            )
        elif exited is None:
            logger.warning(
                "%s daemon could not be named; not waiting for it", source.value
            )
        else:
            logger.warning(
                "%s daemon still running %.0fs into the wait; no longer waiting "
                "for it", source.value, self.STOPPING_UNIT_WAIT_S,
            )

    @handle_errors(default=False)
    async def _start_source(self, source: AudioSource) -> bool:
        """Start specified source."""
        instance = self.sources.get(source)
        if not instance:
            return False

        if not instance.is_initialized and not await instance.initialize():
            return False

        # A component the image does not carry (core/installs/): its absence
        # is this start's failure, and the selection is what puts it first in
        # the queue. The card reads `installing` over the failure, and the
        # source is selected again once the component lands.
        if self.install_service is not None and not await self.install_service.ensure(source):
            logger.warning("%s cannot start before its component is installed", source.value)
            return False

        return await instance.start()

    async def _settle_failed_transition(
        self, target_source: AudioSource, error: ServiceError, teardown: Optional[asyncio.Task]
    ) -> None:
        """Let the old teardown finish, stop the source whose start failed, then
        settle it failed.

        The source stays *selected*: "this source's start failed" is exactly
        what happened, and dropping back to "no source" would throw that away —
        plus it is what makes the retry above reachable, since re-selecting a
        source only restarts it while its start is the one that failed.

        `teardown` is the previous source's stop when the timeout cut the wait
        for it: it is still running, it is awaited here and never re-issued (a
        second teardown is its own bug — Bluetooth's has no is-running guard).
        The target is always stopped: a start can fail after its systemd unit
        came up (e.g. mpv started, IPC connect failed), and a start the timeout
        gave up on is still running in the source's actor, which this stop cuts
        short.
        """
        if teardown is not None and not teardown.done():
            logger.info("Waiting for the previous source's teardown to finish")
            # Bounded: past TEARDOWN_GRACE, a teardown that never ends would
            # hold the transition lock — every source press, IR key and
            # multiroom toggle — for good. It goes on in its own actor.
            try:
                await asyncio.wait_for(asyncio.shield(teardown), self.TEARDOWN_GRACE)
            except asyncio.TimeoutError:
                logger.error(
                    "%s is still stopping %.0fs past the transition budget; "
                    "no longer waiting for it", teardown.get_name(), self.TEARDOWN_GRACE,
                )
        # A teardown the budget cut that left its unit stopping: the retry
        # queued on the lock must not start over it either.
        if teardown is not None and teardown.done() and not teardown.cancelled() \
                and teardown.exception() is None and teardown.result() is not None:
            await self._wait_for_unit_down(teardown.result())

        if target_source != AudioSource.NONE:
            stopping = await self._stop_source(target_source)
            if stopping is not None:
                await self._wait_for_unit_down(stopping)

        async with self._state_lock:
            self.system_state.active_source = target_source
            self.system_state.view = SourceView()
            self.system_state.service_error = (
                error if target_source != AudioSource.NONE else None
            )
            # A failure the user has just been shown is activity: a reroute
            # whose source did not come back stamps nothing else.
            self._last_activity_time = monotonic()

        # The settled state, once the target let go — republished only if it
        # moved (a publish from the stopping source was dropped meanwhile).
        await self.publish_state()

    # === Inactivity Monitor ===

    def start_inactivity_monitor(self) -> None:
        """Start the background task that deactivates idle sources."""
        if self._inactivity_monitor_task is None:
            self._inactivity_monitor_task = asyncio.create_task(
                self._monitor_inactivity()
            )
            logger.info("Inactivity monitor started (timeout: %ds)", self.INACTIVITY_TIMEOUT)

    # === Wall clock steps ===

    def start_clock_step_watch(self) -> None:
        """Have the kernel say when the wall clock is set (main.py's lifespan).
        Never raises: a host that cannot watch keeps re-dating each source at
        its next message."""
        if self._clock_step_watch is None:
            watch = WallClockStepWatch(self.clock_stepped, logger)
            if watch.start():
                self._clock_step_watch = watch

    def clock_stepped(self) -> None:
        """The wall clock was set: the active source re-dates its anchor and
        re-reads its player now, rather than at its daemon's next event."""
        active = self.system_state.active_source
        if active == AudioSource.NONE:
            return
        source = self.sources.get(active)
        if source is not None:
            source.follow_clock_step()

    async def reload_auto_stop_for_all_sources(self) -> bool:
        """Refresh the auto-stop delay on every registered source.

        Invoked by the settings API after `audio.auto_stop_delay`
        is updated so each live source picks up the new value without
        a restart. Failures on individual sources are logged but do not
        abort the rest of the fan-out.
        """
        all_ok = True
        for source, instance in self.sources.items():
            if instance is None:
                continue
            try:
                await instance.reload_auto_stop_config()
            except Exception as e:
                all_ok = False
                logger.error(
                    "Failed to reload auto-stop for %s: %s",
                    source.value, e
                )
        return all_ok

    async def _monitor_inactivity(self) -> None:
        """Deactivate the source after the inactivity timeout with no session."""
        with contextlib.suppress(asyncio.CancelledError):
            while True:
                await asyncio.sleep(60)
                # Per-iteration guard: transition_to_source() raising (a source
                # whose stop() blew up) must not kill the monitor for the rest
                # of the process's life — the next tick retries.
                try:
                    await self._check_inactivity()
                except Exception as e:
                    logger.error(f"Inactivity check failed: {e}")

    async def _check_inactivity(self) -> None:
        """One inactivity tick: deactivate the source if it has idled too long.

        Idle is a selected source with no session — nothing it could ever
        produce audio from, a failed start included: without it, a failed
        source would stay selected forever — the one outcome the 12 h sweep
        exists to prevent. The 12 h are counted from the last selection,
        settled failure, publish carrying a session, or end of one.

        The decision is taken on a snapshot, and the transition that carries it
        out waits for the lock: it is skipped when the source or the activity
        stamp moved meanwhile, so a retry queued ahead of it is not undone.
        """
        # Atomic snapshot under lock
        async with self._state_lock:
            sm = self.system_state
            source = sm.active_source
            idle = sm.view.session is None
            switching = sm.switching
            stamp = self._last_activity_time

        elapsed = monotonic() - stamp
        if (
            source != AudioSource.NONE
            and idle
            and not switching
            and elapsed >= self.INACTIVITY_TIMEOUT
        ):
            logger.info(
                "Deactivating idle source %s after %.0fs of inactivity",
                source.value,
                elapsed
            )
            # Any stamp written after this decision is at least 12 h past
            # `stamp`, so equality under the lock means nothing happened since.
            await self.transition_to_source(
                AudioSource.NONE, expected_source=source, expected_activity=stamp
            )

    def cleanup(self) -> None:
        """Cancel background tasks."""
        if self._inactivity_monitor_task:
            self._inactivity_monitor_task.cancel()
            self._inactivity_monitor_task = None
        if self._clock_step_watch is not None:
            self._clock_step_watch.close()
            self._clock_step_watch = None

    async def stop_lingering_units(self, systemd_manager) -> None:
        """Stop the unit of every source but the selected one (backend boot, main.py).

        Source units carry `BindsTo=milo-backend`, so systemd brings them back
        with a restarted backend, and a unit left up holds `hw:Loopback,0,0`
        against the first source picked. The boot runs this after `init_async`,
        which has already started the IR listener: a MENU press in that window
        selects a source, and its unit is up on purpose. Under the transition
        lock, so a press landing during the sweep starts its source after it.

        A unit is spared only when it is known down (`inactive`, `failed`) with
        no job queued: an unreadable state, one `activating` between two runs
        of `Restart=`, or a start still queued behind READY=1 (main.py runs
        this right after it, and systemd dispatches the held starts a moment
        later) is stopped, since a stop of a unit already down costs one spawn,
        a stop cancels a queued start, and a unit left up stays castable behind
        a UI showing no source.
        """
        async with self._transition_lock:
            active = self.system_state.active_source
            units = [
                instance.service_name for source, instance in self.sources.items()
                if source != active and instance and instance.service_name
            ]
            states = await asyncio.gather(*[systemd_manager.sweep_state(unit) for unit in units])
            lingering = [
                unit for unit, state in zip(units, states)
                if state is None or state[0] not in ("inactive", "failed") or state[1]
            ]
            if lingering:
                logger.info("Stopping lingering source services: %s", lingering)
                await asyncio.gather(*[systemd_manager.stop(svc) for svc in lingering])

    async def shutdown_sources(self) -> None:
        """End every registered source's mailbox (backend teardown, main.py)."""
        for instance in self.sources.values():
            if instance is not None:
                await instance.shutdown()

    # === WebSocket Broadcasting ===

    async def broadcast(self, event: WsEvent) -> None:
        """
        Broadcast a typed event to all connected WebSocket clients.

        Sole emission API — envelope {category, type, origin, data, timestamp}.
        Payload shape and consumers are documented on the event model
        (backend/core/models/ws_events.py).
        """
        if not self.ws_manager:
            return

        await self.ws_manager.broadcast_dict(event.to_envelope())

        # APNs fan-out rides the same single emission point, so there is no
        # second place to remember to notify. Synchronous and non-raising by
        # contract: it only marks state dirty, and the push happens on the
        # service's own loop — a slow Apple must never delay this broadcast.
        if self.push_service:
            self.push_service.on_event(event)
