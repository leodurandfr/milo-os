# backend/core/multiroom/routing.py
"""
Audio routing service: the multiroom/direct mode and the equalizer-effects
switch, persisted in settings.json (`routing.*`), and the snapcast units'
lifecycle that follows the mode.
"""
import contextlib
import itertools
import logging
import asyncio
import os
from typing import Any, Dict, Optional, TYPE_CHECKING
from backend.config.constants import (
    ALLOWED_FRAME_LENGTHS,
    ALLOWED_LATENCY_PROFILES,
    DEFAULT_ROC_CONFIG,
    MULTIROOM_STREAMS,
    ROC_TARGET_LATENCY_RANGE,
)
from backend.core.models.audio_state import AudioSource
from backend.core.models.ws_events import (
    EqualizerEnabledChanged,
    RoutingMultiroomDisabling,
    RoutingMultiroomEnabling,
    RoutingMultiroomError,
    RoutingMultiroomReady,
)
from backend.core.systemd import SystemdServiceManager  # noqa: F401 (patched in tests)
from backend.shared.decorators import handle_errors

if TYPE_CHECKING:
    from backend.core.settings import SettingsService
    from backend.core.state import AudioStateMachine


# =============================================================================
# Environment files — three independent regenerate functions, each driven
# strictly by settings.json (no class-level caches, no os.environ as truth).
#
# File ownership:
#   /var/lib/milo/routing.env     → MILO_MODE only (consumed by all sources + camilladsp)
#   /var/lib/milo/mac.env         → ROC_* (consumed by milo-mac)
#   /var/lib/milo/snapclient.env  → MILO_SNAPCLIENT_* (consumed by milo-snapclient-multiroom)
# =============================================================================

DEFAULT_SNAPCLIENT_CONFIG = {
    "buffer_time": 80,
    "fragments": 4,
}

# Monotonic counter making each in-flight env temp file unique (see _atomic_write).
_temp_counter = itertools.count()

# The one accepted range for that pair, and the only place it is declared on
# this side: PUT /api/routing/snapcast/server-config rejects a request outside
# it, and everything reading the stored value goes through the clamp below.
# The local env writer used to stop at 200 while the satellites accepted 300,
# so one write left the local speaker on a different ALSA buffer than the rest
# of the house. milo-client/ restates the range in its own Pydantic model — a
# satellite tarball ships without backend/ — and the two declarations are
# pinned together by tests/contracts/test_milo_client_contract.py.
SNAPCLIENT_LIMITS = {
    "buffer_time": (60, 300),
    "fragments": (2, 8),
}

# What the server-config route tunes in snapserver.conf, kept in settings.json as
# `multiroom.<key>`.
SERVER_CONFIG_KEYS = ("buffer_ms", "codec", "chunk_ms")


def _clamp_snapclient(key: str, value: Any) -> int:
    """Coerce one snapclient value to an int inside SNAPCLIENT_LIMITS[key].

    Absent or unparseable falls back to DEFAULT_SNAPCLIENT_CONFIG[key]; a stored
    value out of range is clamped rather than rejected, so a hand-edited
    settings.json still boots.
    """
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = DEFAULT_SNAPCLIENT_CONFIG[key]
    low, high = SNAPCLIENT_LIMITS[key]
    return max(low, min(high, value))


async def resolve_snapclient_config(settings_service) -> tuple:
    """Read the stored (buffer_time, fragments) pair, defaulted and clamped.

    One resolution path for both readers of the pair — the GET that reports it
    and the reconnection push that re-sends it to a satellite. Each used to
    carry its own `80`/`4` literals, which is two more defaults for one setting.
    """
    buffer_time = fragments = None
    if settings_service:
        buffer_time = await settings_service.get_setting('multiroom.snapclient_buffer_time')
        fragments = await settings_service.get_setting('multiroom.snapclient_fragments')
    return (
        _clamp_snapclient("buffer_time", buffer_time),
        _clamp_snapclient("fragments", fragments),
    )


def _write_atomically(path: str, content: str, temp_path: str) -> None:
    """Write file atomically: temp file + fsync + os.replace. Blocking.

    Twin of ``shared/persistence.py::_write_bytes_atomically`` for the three plain-text
    env files, which carry no schema and cannot go through the versioned-JSON
    primitive. Every syscall runs on the same (worker) thread — see
    :func:`_atomic_write`. A file that already holds the content is left alone:
    that is nearly every boot, and a card gone read-only then changes nothing.
    """
    with contextlib.suppress(OSError, UnicodeDecodeError), open(path) as f:
        if f.read() == content:
            return
    try:
        with open(temp_path, "w") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            if os.path.exists(temp_path):
                os.remove(temp_path)
        raise


async def _atomic_write(path: str, content: str) -> None:
    """Write an env file atomically, off the event loop.

    Measured on this appliance's SD card: open+write+fsync+replace of a 110 B
    file is 7.06 ms median and 18.6 ms at worst, and ``regenerate_env_files``
    does three in a row (~21 ms). On the event loop that blocks *every* WS, HTTP
    and monitor task — during a multiroom transition, which is the moment the
    appliance is busiest. Same reason ``shared/persistence.py`` moved its own
    write to a worker thread.

    The temp name is unique per write (pid + counter) rather than a shared
    ``<file>.tmp``: with the sequence on a worker thread two writers of the same
    file really can overlap, and a shared temp makes the loser's ``os.replace``
    raise FileNotFoundError. ``os.replace`` stays atomic, so the final file is
    always a complete payload.
    """
    temp_path = f"{path}.{os.getpid()}.{next(_temp_counter)}.tmp"
    await asyncio.to_thread(_write_atomically, path, content, temp_path)


class RoutingEnv:
    """Writes /var/lib/milo/routing.env. Holds only MILO_MODE."""

    PATH = "/var/lib/milo/routing.env"

    @staticmethod
    async def regenerate(multiroom_enabled: bool) -> None:
        """Regenerate routing.env from a boolean state.

        Sets os.environ["MILO_MODE"] as a side effect for in-process ALSA
        resolution (e.g., aplay invocations). Never read os.environ as truth —
        the only authoritative input is the explicit `multiroom_enabled` arg.
        """
        logger = logging.getLogger(__name__)
        mode_value = "multiroom" if bool(multiroom_enabled) else "direct"

        content = (
            "# Milo Audio Routing Environment\n"
            "# Auto-generated by Milo backend. Do not edit manually.\n"
            "\n"
            f"MILO_MODE={mode_value}\n"
        )

        try:
            await _atomic_write(RoutingEnv.PATH, content)
        except Exception as e:
            logger.error(f"Failed to write {RoutingEnv.PATH}: {e}")
            raise RuntimeError(f"Failed to write routing.env: {e}")

        os.environ["MILO_MODE"] = mode_value
        logger.info(f"Updated routing.env: MODE={mode_value}")


class MacEnv:
    """Writes /var/lib/milo/mac.env. Holds ROC_* vars consumed by milo-mac."""

    PATH = "/var/lib/milo/mac.env"

    @staticmethod
    async def regenerate(mac_config: Optional[Dict[str, Any]]) -> None:
        """Regenerate mac.env from a pre-loaded `mac` config dict.

        Pure function: validates and clamps values to allowed ranges, falls
        back to DEFAULT_ROC_CONFIG when fields are missing. The caller owns
        the settings read (consolidated in
        AudioRoutingService.regenerate_env_files).
        """
        logger = logging.getLogger(__name__)

        if not isinstance(mac_config, dict):
            mac_config = {}

        target_latency = mac_config.get("target_latency_ms", DEFAULT_ROC_CONFIG["target_latency_ms"])
        latency_profile = mac_config.get("latency_profile", DEFAULT_ROC_CONFIG["latency_profile"])
        frame_length = mac_config.get("frame_length_ms", DEFAULT_ROC_CONFIG["frame_length_ms"])

        try:
            target_latency = int(target_latency)
        except (TypeError, ValueError):
            target_latency = DEFAULT_ROC_CONFIG["target_latency_ms"]
        target_latency = max(ROC_TARGET_LATENCY_RANGE[0], min(ROC_TARGET_LATENCY_RANGE[1], target_latency))

        if latency_profile not in ALLOWED_LATENCY_PROFILES:
            latency_profile = DEFAULT_ROC_CONFIG["latency_profile"]

        try:
            frame_length = int(frame_length)
        except (TypeError, ValueError):
            frame_length = DEFAULT_ROC_CONFIG["frame_length_ms"]
        if frame_length not in ALLOWED_FRAME_LENGTHS:
            frame_length = DEFAULT_ROC_CONFIG["frame_length_ms"]

        content = (
            "# Milo ROC (Mac streaming) Environment\n"
            "# Auto-generated by Milo backend. Do not edit manually.\n"
            "\n"
            f"ROC_TARGET_LATENCY={target_latency}ms\n"
            f"ROC_LATENCY_PROFILE={latency_profile}\n"
            f"ROC_FRAME_LENGTH={frame_length}ms\n"
        )

        try:
            await _atomic_write(MacEnv.PATH, content)
        except Exception as e:
            logger.error(f"Failed to write {MacEnv.PATH}: {e}")
            raise RuntimeError(f"Failed to write mac.env: {e}")

        logger.info(
            f"Updated mac.env: ROC latency={target_latency}ms profile={latency_profile} frame={frame_length}ms"
        )


class SnapclientEnv:
    """Writes /var/lib/milo/snapclient.env. Holds MILO_SNAPCLIENT_* vars consumed by milo-snapclient-multiroom."""

    PATH = "/var/lib/milo/snapclient.env"

    @staticmethod
    async def regenerate(buffer_time: Any, fragments: Any) -> None:
        """Regenerate snapclient.env from pre-loaded buffer_time / fragments values.

        Pure function: coerces and clamps both inputs through the one declared
        range (SNAPCLIENT_LIMITS), falling back to DEFAULT_SNAPCLIENT_CONFIG when
        either is None. The caller owns the settings read (consolidated in
        AudioRoutingService.regenerate_env_files since Phase 4).
        """
        logger = logging.getLogger(__name__)

        buffer_time = _clamp_snapclient("buffer_time", buffer_time)
        fragments = _clamp_snapclient("fragments", fragments)

        content = (
            "# Milo Snapclient Environment\n"
            "# Auto-generated by Milo backend. Do not edit manually.\n"
            "\n"
            f"MILO_SNAPCLIENT_BUFFER_TIME={buffer_time}\n"
            f"MILO_SNAPCLIENT_FRAGMENTS={fragments}\n"
        )

        try:
            await _atomic_write(SnapclientEnv.PATH, content)
        except Exception as e:
            logger.error(f"Failed to write {SnapclientEnv.PATH}: {e}")
            raise RuntimeError(f"Failed to write snapclient.env: {e}")

        logger.info(
            f"Updated snapclient.env: buffer_time={buffer_time}ms fragments={fragments}"
        )


class MultiroomDisabledError(RuntimeError):
    """Raised by `AudioRoutingService.snapcast_config_held` in direct mode,
    where both snapcast units are stopped and there is nothing to configure."""


class AudioRoutingService:
    """
    Audio routing service.

    `multiroom_enabled` is read directly from settings.json on every access
    (no in-memory cache). `equalizer_effects_enabled` is owned by
    CamillaDSPService and read through a property. The state machine reads
    both via these accessors when composing the audio state.
    """

    # One Server.GetStatus, then one Group.SetStream per room in parallel: a few
    # milliseconds on a live snapserver. Each call carries 3 s of its own, and
    # the transition this runs in has 15 s for both sources' stop and start, so
    # a wedged snapserver costs it this much and no more.
    STREAM_POINT_BUDGET_S = 3.0

    def __init__(self, settings_service: Optional["SettingsService"] = None,
                 systemd_manager: Optional[SystemdServiceManager] = None,
                 snapcast_service=None, camilladsp_service=None):
        self.logger = logging.getLogger(__name__)
        self.service_manager = systemd_manager
        self.settings_service = settings_service
        self._initial_detection_done = False

        # Acyclic deps (constructor-injected). snapcast_websocket_service /
        # state_machine / volume_service close real cycles → set post-construction.
        self.snapcast_service = snapcast_service
        self.camilladsp_service = camilladsp_service
        self.snapcast_websocket_service = None
        self.state_machine: Optional["AudioStateMachine"] = None
        self.volume_service = None

        # Lock to guarantee atomicity of routing operations
        self._routing_lock = asyncio.Lock()

        self.snapserver_service = "milo-snapserver-multiroom.service"
        self.snapclient_service = "milo-snapclient-multiroom.service"

    def set_snapcast_websocket_service(self, service) -> None:
        """Set SnapcastWebSocketService dependency."""
        self.snapcast_websocket_service = service

    def set_state_machine(self, state_machine: "AudioStateMachine") -> None:
        """Set state machine for event broadcasting."""
        self.state_machine = state_machine

    def set_volume_service(self, service) -> None:
        """Set VolumeService dependency."""
        self.volume_service = service

    # === Helper methods ===

    @staticmethod
    def _to_bool(value) -> bool:
        """Convert various types to boolean safely."""
        if value is None:
            return False
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.lower() in ('true', '1', 'yes', 'on', 'enabled')
        return bool(value)

    # === State accessors ===
    # multiroom_enabled is read from SettingsService's validated cache of
    # settings.json (the single source of truth, which every write keeps the
    # cache equal to). equalizer_effects_enabled is owned by CamillaDSPService
    # — we proxy reads/writes through a get/set pair for _guarded_simple_toggle.

    async def _get_equalizer_effects_enabled(self) -> bool:
        return self.equalizer_effects_enabled

    async def _set_equalizer_effects_state(self, value: bool) -> None:
        if self.camilladsp_service:
            self.camilladsp_service.set_effects_enabled(value)

    @property
    def multiroom_enabled(self) -> bool:
        """Read multiroom enabled state from settings.json (sync, cache-backed).

        SettingsService.get_setting_sync answers from its validated cache, which
        every settings write leaves holding what it wrote, so this is a hot-path
        dict lookup. It is a blocking disk read only when that cache is empty:
        before the boot's first read, or while a caller of `invalidate_cache`
        awaits its reload.
        """
        if not self.settings_service:
            return False
        return self._to_bool(self.settings_service.get_setting_sync('routing.multiroom_enabled'))

    @property
    def equalizer_effects_enabled(self) -> bool:
        if not self.camilladsp_service:
            return False
        return self.camilladsp_service.effects_enabled

    async def initialize(self) -> bool:
        """Initializes service state; False when detection failed (the next
        caller retries it)."""
        async with self._routing_lock:
            if not self._initial_detection_done:
                await self._detect_initial_state()
            return self._initial_detection_done

    async def _detect_initial_state(self):
        """Reconcile derived artifacts and live state to match settings.json.

        Source of truth is settings.routing.multiroom_enabled (read via the
        property). This pass:
          1. Warms the settings cache via async load.
          2. Re-derives routing/mac/snapclient env files from settings
             (idempotent — bootstrap also wrote them in dependencies.py).
          3. Reconciles snapcast systemd state.
          4. Ensures CamillaDSP is running.

        Leaves _initial_detection_done = False on failure so the next caller
        retries detection.

        Run under the routing lock by both callers — `initialize` at boot, and
        the multiroom toggle that retries a detection which failed there, while
        routes are served — so the mode the reconcile reads is the one in force
        when it restarts or stops snapcast. Nothing it calls takes the lock.
        """
        try:
            self.logger.info("Initializing routing state with persistence...")

            # Warm the settings cache via async load. The validated dict
            # populated here backs every subsequent sync get_setting_sync call
            # (notably regenerate_env_files() below).
            if self.settings_service:
                await self.settings_service.get_setting('routing.multiroom_enabled')
            else:
                self.logger.warning("SettingsService not available, multiroom will read False")

            self.logger.info(
                f"Loaded state from settings: multiroom={self.multiroom_enabled}, "
                f"equalizer_effects={self.equalizer_effects_enabled}"
            )

            await self.regenerate_env_files()
            await self._sync_snapcast_state()
            await self._initialize_camilladsp()

            self._initial_detection_done = True
            self.logger.info(
                f"Routing initialized: multiroom={self.multiroom_enabled}, "
                f"equalizer_effects={self.equalizer_effects_enabled}"
            )

        except Exception as e:
            # Leave _initial_detection_done = False so a transient init failure
            # can be retried on the next caller (e.g., set_multiroom_enabled).
            self.logger.error(f"Error during initial state detection: {e}")

    async def _sync_snapcast_state(self) -> None:
        """Reconcile running Snapcast services with persisted multiroom state.

        Source of truth: settings.routing.multiroom_enabled (mirrored in
        self.multiroom_enabled). Snapcast units carry no [Install] section, so
        they only run when this service starts them: `_start_snapcast` /
        `_stop_snapcast`, from here at boot and from the multiroom toggle. Their
        restarts — which start a stopped unit just as well — go through
        `restart_snapserver` and `restart_snapclient`, which refuse in direct
        mode. The only other hand on them is the multiroom update's install
        (UpdateService), which stops them and starts them back only while
        multiroom is on.

        snapserver.conf's captures, control sections and tuned values are
        rewritten first, in either mode: no OTA ships that file, and snapserver
        reads it only when it starts.
        """
        conf_changed = False
        if self.snapcast_service:
            conf_changed = await self.snapcast_service.reconcile_conf({
                key: await self.settings_service.get_setting(f"multiroom.{key}")
                for key in SERVER_CONFIG_KEYS
            } if self.settings_service else {})

        snapcast_status = await self.get_snapcast_status()
        server_running = snapcast_status.get("server_active", False)
        client_running = snapcast_status.get("client_active", False)
        services_running = snapcast_status.get("multiroom_available", False)
        target_mode = "multiroom" if self.multiroom_enabled else "direct"

        self.logger.info(
            f"SNAPCAST_RECONCILE: source_of_truth=settings.routing.multiroom_enabled={self.multiroom_enabled} "
            f"(target={target_mode}); observed snapserver={server_running}, snapclient={client_running}"
        )

        if self.multiroom_enabled and conf_changed:
            # A snapserver already up (a backend restart restarts it too, through
            # PartOf=) runs the old conf until restarted, and a start is a
            # no-op on it. Not gated on the probe: one that timed out reads as
            # stopped, and a restart starts a stopped unit all the same.
            self.logger.info("SNAPCAST_RECONCILE: restarting snapserver on its rewritten conf")
            await self.restart_snapserver()

        if self.multiroom_enabled and not services_running:
            self.logger.info("SNAPCAST_RECONCILE: starting snapcast services")
            started = await self._start_snapcast()
            self.logger.info(f"SNAPCAST_RECONCILE: start result={started}")
        elif not self.multiroom_enabled:
            # Not gated on the probe: one that timed out, or a unit `activating`
            # in a failure loop, reads as stopped, and this reconcile runs once.
            self.logger.info("SNAPCAST_RECONCILE: stopping snapcast services")
            stopped = await self._stop_snapcast()
            self.logger.info(f"SNAPCAST_RECONCILE: stop result={stopped}")
        else:
            self.logger.info(f"SNAPCAST_RECONCILE: already coherent for {target_mode} mode, no action")

    async def _initialize_camilladsp(self) -> None:
        """Ensure CamillaDSP systemd service is running.

        Connection + effect restore are owned by CamillaDSPService's own
        _connection_loop (driven by initialize()), which runs strictly after
        _load_saved_config() has populated _filters from equalizer.json.
        Doing the restore here would race with _load_saved_config and could
        push stale (default-zero) gains to the daemon if camilladsp was
        already up (PartOf= cycles it with milo-backend, so the sleep below
        is skipped).

        Read through `unit_state`, not `is_active`, which answers False for a
        unit `activating` — in its ExecStartPre, or waiting out RestartSec after
        a crash — and so logged a start for a daemon already on its way up. A
        unit going down (`deactivating`), stopped, failed, or one that cannot be
        read is started: a start queues behind a stop, and is a no-op on a unit
        that turns out to be up.
        """
        state = await self.service_manager.unit_state("milo-camilladsp.service")
        if state is not None and state[0] in ("active", "reloading", "activating"):
            return
        self.logger.info("Starting CamillaDSP service (always required for volume control)")
        await self.service_manager.start("milo-camilladsp.service")
        await asyncio.sleep(1.0)  # Give daemon time to start

    async def _guarded_simple_toggle(
        self,
        get_fn,
        set_fn,
        desired: bool,
        operation_name: str,
        body_fn,
    ) -> bool:
        """
        Execute a *simple* state toggle with lock, idempotency check, and rollback.

        Used by lightweight togglers (e.g. equalizer effects) where there is no
        service start/stop and no source restart. The multiroom transition has
        its own idempotent reconcile flow in `set_multiroom_enabled`.

        Args:
            get_fn: async () -> bool — read current state
            set_fn: async (bool) -> None — set state + any side effects
            desired: Target state value
            operation_name: For logging (e.g., "equalizer_effects")
            body_fn: async (bool) -> bool — the transition body, returns success
        """
        async with self._routing_lock:
            current = await get_fn()
            if current == desired:
                self.logger.info(f"{operation_name} already {'enabled' if desired else 'disabled'}")
                return True

            old_state = current
            try:
                await set_fn(desired)
                success = await body_fn(desired)
                if not success:
                    await set_fn(old_state)
                    self.logger.error(f"Failed to transition {operation_name} to {desired}, reverting to {old_state}")
                    return False
                return True
            except Exception as e:
                await set_fn(old_state)
                self.logger.error(f"Error changing {operation_name} state: {e}")
                return False

    async def set_multiroom_enabled(self, enabled: bool) -> bool:
        """Enable/disable multiroom mode via idempotent reconcile.

        No phased commit. Each step is either idempotent or a single atomic
        write:
          1. Pre-broadcast (UI loading state).
          2. `_apply_transition`: release the source → reconcile snapcast →
             persist the mode (strict; raises on disk failure) → enabling, open
             the control WS and point the groups → write routing.env (derived)
             → reacquire the source (best-effort).
          3. Post-transition (WS close on leaving, volume sync, ready broadcast).

        The mode is persisted as soon as the output is in it, and before the
        control WS opens: its connect sweep admits every room at once, and an
        admission reaches a satellite through the proxy, which refuses every
        request while the setting still says direct — measured, each satellite
        missed its first admission on every enable, logged five "Hardware
        failed" warnings for hardware nobody had contacted, and stayed muted
        3 s longer than the local speaker.

        On any exception in steps 1-2: log + broadcast `multiroom_error`, put
        the persisted mode back when this call had already written it, close a
        control WS the failed enable opened, return False. Step 3 is genuinely
        best-effort: `_apply_transition` has already started snapserver +
        snapclient, and both snapclient and the control WS auto-reconnect as
        the daemon finishes coming up — so a WS-not-ready-yet or a transient
        volume-push miss is self-healing (each client's admission applies its
        level). It is logged (warning) but does NOT fail the enable — the mode IS committed, so we always broadcast
        `state_changed` and return True. Failing here would contradict the
        committed mode (toggle stuck off, HTTP 500) with no upside. (A genuinely
        dead snapserver — unit active but JSON-RPC never answering — also fails
        `_start_snapcast`'s readiness poll, which logs it; it is a systemic fault
        surfaced elsewhere, not something this best-effort step should re-raise.)
        The system is in either old-consistent or new-consistent state; next
        backend boot re-reconciles via `_detect_initial_state` and
        `_sync_snapcast_state`. The output itself is never rolled back.

        routing.env is regenerated after the mode is persisted and before the
        source is reacquired, so the source unit restarted inside
        `_apply_transition` picks up the new MILO_MODE, and a persist that fails
        leaves routing.env on the old mode with the setting.
        """
        async with self._routing_lock:
            if not self._initial_detection_done:
                await self._detect_initial_state()

            old_state = self.multiroom_enabled
            if old_state == enabled:
                self.logger.info(f"multiroom already {'enabled' if enabled else 'disabled'}")
                return True

            self.logger.info(f"Reconciling multiroom {old_state} → {enabled}")

            # `switching` spans the whole toggle, volume sync included: its end
            # is the first state where it is false again, carrying the new
            # mode — what Milo-Mac and the frontend wait for.
            switch = (
                self.state_machine.multiroom_switch() if self.state_machine
                else contextlib.nullcontext()
            )
            # The volume state is published once the toggle has settled the
            # mode, never from a registry event halfway through it.
            volume_held = (
                self.volume_service.registry_publications_held() if self.volume_service
                else contextlib.nullcontext()
            )
            async with switch, volume_held:
                try:
                    await self._broadcast_transition_event(enabled)
                    await self._apply_transition(enabled)
                except Exception as e:
                    self.logger.error(f"multiroom transition failed: {e}")
                    # Written by the switch, which failed after it: the lock
                    # held here means no one else wrote it.
                    if self.settings_service and self.multiroom_enabled != old_state:
                        await self._restore_persisted_mode(old_state)
                    if enabled and self.snapcast_websocket_service:
                        # The mode stays direct: nothing may admit a room now.
                        try:
                            await self.snapcast_websocket_service.stop_connection()
                        except Exception as close_error:
                            self.logger.warning(f"Could not close the Snapcast WebSocket: {close_error}")
                    await self._broadcast_error(enabled)
                    return False

                # Physical mode is committed above. Follow-up sync (WS close on
                # leaving, volume push, multiroom_ready) is best-effort and
                # self-healing — it logs warnings but never fails the transition.
                await self._post_transition_setup_best_effort(enabled)

            self.logger.info(f"Multiroom transition complete: {enabled}")
            return True

    async def _restore_persisted_mode(self, old_state: bool) -> None:
        """Put the mode a failed toggle had already persisted back to the one in
        force: the switch did not complete, and the setting is what every
        reader — the proxy, the volume service, the next boot — takes for the
        output."""
        try:
            await self.settings_service.set_setting_strict('routing.multiroom_enabled', old_state)
        except Exception as e:
            self.logger.error(
                f"Could not put routing.multiroom_enabled back to {old_state} after the "
                f"failed toggle: {e}; the next boot reconciles the output to the setting"
            )

    async def _apply_transition(self, enabled: bool) -> None:
        """Carry the active source across the mode change, switching the output
        under it: reconcile snapcast, persist the mode, then regenerate
        routing.env.

        The source's side — reading which source is active inside the transition
        lock, RELEASE before the output moves, ACQUIRE after, settling it
        failed when the reacquire does not come back — is the state machine's
        (`reroute_active_source`). Lock order is always: `_routing_lock` (held
        by the caller) → the transition lock.

        Snapcast reconcile is idempotent. routing.env is regenerated AFTER
        snapcast settles and BEFORE the source is reacquired, so systemd sees
        the new MILO_MODE when it starts the source unit. Raises only when
        snapcast fails to move (both directions: a silent stop would leave
        snapclient holding the ALSA loopback while routing.env flips to direct,
        recreating the 2026-05-13 desync) or when the state machine is missing.
        """
        if not self.state_machine:
            raise RuntimeError("State machine not available for routing transition")

        async def switch_output() -> None:
            if enabled:
                self.logger.info("Starting snapcast services")
                if not await self._start_snapcast():
                    raise RuntimeError("Failed to start snapcast services")
            else:
                self.logger.info("Stopping snapcast services")
                if not await self._stop_snapcast():
                    raise RuntimeError("Failed to stop snapcast services")
            # The output is in the new mode: the setting says so before anything
            # can admit a room (see set_multiroom_enabled).
            if self.settings_service:
                await self.settings_service.set_setting_strict('routing.multiroom_enabled', enabled)
            if enabled:
                # The groups come back on whatever stream snapserver kept; the
                # source carried across is what they must play once reacquired.
                # Over the control socket, which direct mode closed: open first.
                await self._open_control_socket()
                await self._point_groups_at(self.state_machine.system_state.active_source)
            await RoutingEnv.regenerate(enabled)

        await self.state_machine.reroute_active_source(switch_output)

    async def point_multiroom_at(self, source: AudioSource) -> bool:
        """Point every room at `source`'s snapserver stream, before it starts.

        The state machine's transition calls it and never fails on the verdict:
        a refusal leaves a room on the previous stream until its next admission
        or the next switch, which the warning says. A no-op in direct mode,
        where snapserver is not the output.
        """
        if not self.multiroom_enabled:
            return True
        return await self._point_groups_at(source)

    async def _point_groups_at(self, source: AudioSource) -> bool:
        stream = MULTIROOM_STREAMS.get(source)
        if stream is None or self.snapcast_service is None:
            return True
        try:
            async with asyncio.timeout(self.STREAM_POINT_BUDGET_S):
                pointed = await self.snapcast_service.point_groups_at(stream.name)
        except TimeoutError:
            pointed = False
        if not pointed:
            self.logger.warning(
                f"Could not point every room at the {stream.name} stream; one left "
                "behind plays it from its next admission or source switch"
            )
        return pointed

    async def _open_control_socket(self) -> None:
        """Open the snapserver control WebSocket and wait until it is ready.

        Every JSON-RPC request rides it, so nothing can be asked of snapserver
        before. Best-effort, as the rest of the enable: a socket late past the
        wait leaves the pointing to each client's admission.
        """
        if not self.snapcast_websocket_service:
            return
        try:
            await self.snapcast_websocket_service.start_connection()
            if await self.snapcast_websocket_service.wait_for_ready(timeout=15.0):
                self.logger.info("Snapcast WebSocket is ready")
            else:
                self.logger.warning(
                    "Snapcast WebSocket not ready after 15s — each client's "
                    "admission applies its level and stream once it connects"
                )
        except Exception as e:
            self.logger.warning(f"Could not open the Snapcast WebSocket (non-fatal): {e}")

    async def _post_transition_setup_best_effort(self, enabled: bool) -> None:
        """Post-transition: the WebSocket's close on leaving, volume mode, the
        local trim, the subwoofer split on leaving, and the ready broadcast.

        Settings + routing.env are already committed by the caller and snapserver
        has been started, so every step here is best-effort and self-healing: a
        WS-not-ready-yet is recovered by each client's admission, which applies
        its level and retries. Failures are logged (warning) but never fail
        the transition — the physical mode has switched regardless.
        """
        # The WebSocket was opened by the switch itself on enabling (_open_control_socket).
        try:
            if self.snapcast_websocket_service and not enabled:
                await self.snapcast_websocket_service.stop_connection()
        except Exception as e:
            self.logger.warning(f"POST_TRANSITION: WS lifecycle failed (non-fatal): {e}")

        # Volume mode update. No level is pushed: switching modes changes what
        # the global figure denotes, not what any speaker plays at — each client
        # keeps its own, and a satellite re-applies it on admission.
        try:
            if self.volume_service:
                await self.volume_service.update_volume_mode(enabled)
        except Exception as e:
            self.logger.warning(f"POST_TRANSITION: Volume mode update failed (non-fatal): {e}")

        # The local level trim, in both directions. Leaving multiroom clears it —
        # it balances this speaker against the others and in direct mode there
        # are none, so a lingering trim would shift the whole volume range of the
        # only speaker left, with no control on screen to explain it (the tuning
        # section is multiroom-only). Coming back re-applies the record, and this
        # is the only thing that does: the mode switch does not restart
        # CamillaDSP (measured — its ActiveEnterTimestamp is unchanged across
        # off/on), so no reconnect callback fires, and the admission sweep's full
        # recipe only runs for a client the persisted registry has never seen.
        try:
            if self.volume_service:
                await self.volume_service.sync_local_gain()
        except Exception as e:
            self.logger.warning(f"POST_TRANSITION: Could not sync the level trim: {e}")

        # The zone's subwoofer split, leaving only: in direct mode there is no
        # subwoofer to hand the low band to, so a highpass left in plays the only
        # speaker with no bass, and a lowpass plays nothing else. Nothing else
        # removes it — snapclient stops first, the local client goes offline, and
        # the zone recalculation skips an offline member. Each setter clears its
        # cache even when the daemon refuses, so a CamillaDSP reconnect drops what
        # is left rather than putting it back. Coming back needs nothing here: the
        # local client's admission recalculates its zone.
        if not enabled and self.camilladsp_service:
            for label, setter in (
                ("highpass", self.camilladsp_service.set_crossover_filter),
                ("lowpass", self.camilladsp_service.set_lowpass_filter),
            ):
                try:
                    if not await setter(False):
                        self.logger.warning(
                            f"POST_TRANSITION: CamillaDSP did not drop the subwoofer {label}; "
                            "its next reconnect removes it"
                        )
                except Exception as e:
                    self.logger.warning(f"POST_TRANSITION: Could not drop the subwoofer {label}: {e}")

        # multiroom_ready — clears the UI transition spinner. Fires whenever
        # enabling (the mode IS up); each client's level arrives with its own
        # admission, which the spinner never waited for anyway.
        if enabled and self.state_machine:
            try:
                self.logger.info("POST_TRANSITION: Broadcasting multiroom_ready event")
                await self.state_machine.broadcast(RoutingMultiroomReady())
            except Exception as e:
                self.logger.warning(f"POST_TRANSITION: multiroom_ready broadcast failed: {e}")

    async def _broadcast_transition_event(self, enabled: bool) -> None:
        """Broadcast pre-transition event to let frontend react."""
        if not self.state_machine:
            self.logger.warning("state_machine not available, cannot broadcast event")
            return
        event = RoutingMultiroomEnabling() if enabled else RoutingMultiroomDisabling()
        self.logger.info(f"Broadcasting {event.TYPE} event")
        await self.state_machine.broadcast(event)
        await asyncio.sleep(0.1)  # Let frontend react

    async def _broadcast_error(self, attempted_state: bool) -> None:
        """Broadcast a multiroom_error event after a failed transition."""
        if not self.state_machine:
            return
        try:
            await self.state_machine.broadcast(RoutingMultiroomError(
                reason="enable_failed" if attempted_state else "disable_failed",
            ))
        except Exception as e:
            self.logger.warning(f"multiroom_error broadcast failed: {e}")

    async def set_equalizer_effects_enabled(self, enabled: bool) -> bool:
        """
        Enables/disables equalizer effects (not the service itself).

        CamillaDSP service stays ALWAYS running. This toggle only controls:
        - EQ filters (enabled/bypassed)
        - Compressor (enabled/bypassed)
        - Loudness (enabled/bypassed)

        Volume control via CamillaDSP is ALWAYS active regardless of this setting.
        """
        async def body(enabled: bool) -> bool:
            self.logger.info(f"{'Enabling' if enabled else 'Bypassing'} Equalizer effects")

            success = True
            if self.camilladsp_service:
                if enabled:
                    success = await self.camilladsp_service.restore_effects()
                    self.logger.info("Equalizer effects restored from settings" if success
                                     else "Failed to restore Equalizer effects")
                else:
                    success = await self.camilladsp_service.bypass_effects()
                    self.logger.info("Equalizer effects bypassed (volume unchanged)" if success
                                     else "Failed to bypass Equalizer effects")

                if not success:
                    return False

            if self.state_machine:
                await self.state_machine.broadcast(EqualizerEnabledChanged(enabled=enabled))

            if self.settings_service:
                await self.settings_service.set_setting('routing.equalizer_effects_enabled', enabled)

            self.logger.info(f"Equalizer effects {'enabled' if enabled else 'bypassed'}")
            return True

        success = await self._guarded_simple_toggle(
            self._get_equalizer_effects_enabled, self._set_equalizer_effects_state,
            enabled, "equalizer_effects", body,
        )
        # The state carries equalizer_effects_enabled, read from camilladsp.
        if success and self.state_machine:
            await self.state_machine.publish_state()
        return success

    async def regenerate_env_files(self) -> None:
        """Re-derive all three env files (routing/mac/snapclient) from settings.

        Sole entry point for the boot-time env-file write and for the
        `_detect_initial_state` reconcile pass. Reads `settings_service`
        synchronously (via the validation-strict `get_setting_sync`) and passes
        the extracted values to each pure env writer.

        This is the sole consolidation point for the sync settings read:
        - Only this method and the `multiroom_enabled` property call
          `get_setting_sync`. Every other reader goes async.
        - Multiroom-only transitions still call `RoutingEnv.regenerate(enabled)`
          directly from `_apply_transition` (targeted single-file write —
          mac.env / snapclient.env are unchanged by a mode toggle).

        Raises the first failure, once each file was tried.
        """
        multiroom, mac_config, buffer_time, fragments = False, None, None, None
        if self.settings_service:
            multiroom = self._to_bool(
                self.settings_service.get_setting_sync('routing.multiroom_enabled')
            )
            mac_config = self.settings_service.get_setting_sync('mac')
            buffer_time = self.settings_service.get_setting_sync('multiroom.snapclient_buffer_time')
            fragments = self.settings_service.get_setting_sync('multiroom.snapclient_fragments')

        outcomes = await asyncio.gather(
            RoutingEnv.regenerate(multiroom),
            MacEnv.regenerate(mac_config),
            SnapclientEnv.regenerate(buffer_time, fragments),
            return_exceptions=True,
        )
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome

    async def _wait_snapserver_ready(self, timeout: float = 10.0) -> bool:
        """Wait for snapserver's JSON-RPC to answer (real-condition, wall-clock).

        Thin guard around ``SnapcastService.wait_until_available`` — the poll
        itself lives with the service that owns ``is_available``.
        """
        if not self.snapcast_service:
            self.logger.warning("SnapcastService unavailable, cannot confirm snapserver readiness")
            return False
        return await self.snapcast_service.wait_until_available(timeout)

    async def restart_snapserver(self) -> bool:
        """Restart snapserver; True once its JSON-RPC answers again.

        The one restart recipe. `systemctl restart` returns once the new
        process started, so the old one is gone and the probe that follows can
        only reach the new daemon — no settle delay before it. Refused in
        direct mode, where a restart would START the unit behind the reconcile
        and take hw:Loopback from the direct-mode source: callers hold the
        routing lock (the reconcile, run by `_detect_initial_state` under it,
        or `snapcast_config_held`), so the mode read here is the one in force.
        """
        if not self._snapcast_restart_allowed(self.snapserver_service):
            return False
        if not await self.service_manager.restart(self.snapserver_service):
            return False
        if not await self._wait_snapserver_ready(timeout=10.0):
            self.logger.warning("Snapserver not ready 10s after its restart")
            return False
        return True

    async def restart_snapclient(self) -> bool:
        """Restart the local snapclient (to read a new snapclient.env).

        Refused in direct mode, as `restart_snapserver` is.
        """
        if not self._snapcast_restart_allowed(self.snapclient_service):
            return False
        return await self.service_manager.restart(self.snapclient_service)

    def _snapcast_restart_allowed(self, unit: str) -> bool:
        if self.multiroom_enabled:
            return True
        self.logger.error(f"Refusing to restart {unit} in direct mode: it would start a stopped unit")
        return False

    @handle_errors(default=False)
    async def _start_snapcast(self) -> bool:
        """Starts snapcast services and waits for snapserver readiness"""
        success = await self.service_manager.start(self.snapserver_service)
        if not success:
            return False

        # Wait for snapserver JSON-RPC to answer before starting snapclient —
        # a real-condition poll, no blind pre-sleep.
        if await self._wait_snapserver_ready(timeout=10.0):
            self.logger.info("Snapserver is ready")
        else:
            self.logger.warning("Snapserver not ready after 10s, proceeding anyway")

        success = await self.service_manager.start(self.snapclient_service)
        return success

    async def _stop_snapcast(self) -> bool:
        """Stop snapcast services. Returns True iff both stopped cleanly.

        Symmetric to ``_start_snapcast``: returns bool, never swallows.
        A silent failure here would leave snapclient holding ``hw:Loopback,0,0``
        via the camilladsp plug while ``routing.env=direct`` redirected
        ``milo_roc`` to the same device — the original 2026-05-13 incident
        class. Caller is expected to raise on False so the transition does
        not persist a half-applied state.
        """
        client_ok = await self.service_manager.stop(self.snapclient_service)
        server_ok = await self.service_manager.stop(self.snapserver_service)
        if not (client_ok and server_ok):
            self.logger.error(
                f"snapcast stop incomplete: client_ok={client_ok}, server_ok={server_ok}"
            )
        return client_ok and server_ok

    @contextlib.asynccontextmanager
    async def snapcast_config_held(self):
        """Hold the routing lock across a write of the snapcast configuration.

        The mode is read under the lock, never before it: a multiroom disable
        persists it only once both units are stopped, and every step of a
        server-config write ends in a `systemctl restart`, a verb that STARTS a
        stopped unit. Read outside, a disable landing mid-write was followed by
        a restart of snapserver and snapclient, which took hw:Loopback,0,0 from
        the direct-mode source. Held, a disable waits for the write to finish
        and two writes run one after the other.

        Raises MultiroomDisabledError in direct mode.
        """
        async with self._routing_lock:
            if not self.multiroom_enabled:
                raise MultiroomDisabledError("Multiroom is off; there is no snapserver to configure")
            yield

    def get_state(self) -> Dict[str, bool]:
        """The current routing state, as the settings hold it."""
        return {
            "multiroom_enabled": self.multiroom_enabled,
            "equalizer_effects_enabled": self.equalizer_effects_enabled
        }

    async def get_snapcast_status(self) -> Dict[str, Any]:
        """Gets snapcast services status"""
        try:
            server_active = await self.service_manager.is_active(self.snapserver_service)
            client_active = await self.service_manager.is_active(self.snapclient_service)

            return {
                "server_active": server_active,
                "client_active": client_active,
                "multiroom_available": server_active and client_active
            }
        except Exception as e:
            self.logger.error(f"Error getting snapcast status: {e}")
            return {"server_active": False, "client_active": False, "multiroom_available": False}
