# backend/core/equalizer/service.py
"""
CamillaDSP service for Milo - WebSocket client for CamillaDSP daemon.
Replaces alsaequal with full parametric EQ capabilities.
"""
import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Any, Optional
from enum import Enum

from backend.config.constants import LOUDNESS_REFERENCE_DB
from backend.core.equalizer.camilladsp_client import CamillaDspClient
from backend.core.equalizer.config_builder import (
    compressor_processor_def,
    eq_filter_def,
    headroom_filter_def,
    loudness_filter_def,
)
from backend.core.equalizer.eq_response import headroom_db
from backend.core.equalizer.rate_adjust_watch import StuckRateAdjust
from backend.core.equalizer.presets import get_builtin_presets, DEFAULT_CUSTOM_GAINS, DEFAULT_EQ_FREQS
from backend.core.models.ws_events import (
    EqualizerStateChanged,
    WsEvent,
)
from backend.core.multiroom.models import (
    CompressorSettings,
    EqFilter,
    EqualizerSettings,
    FilterType,
    LoudnessSettings,
)
from backend.shared.background import BackgroundTaskSet
from backend.shared.decorators import handle_errors
from backend.shared.persistence import (
    load_versioned_json,
    save_versioned_json,
    set_aside,
)

# The window each level reading covers. CamillaDSP plays in bursts here (snapcast
# and the Loopback feed it unevenly): measured 2026-11-27, a 0.1 s window often
# held no chunk at all and answered [], 0.15 s always held one. LevelsMonitor
# samples at 10 Hz, so consecutive readings overlap a little, which the meter
# reads as a short hold. The satellite declares its own (equalizer.py).
METER_WINDOW_S = 0.2


class CamillaDspState(str, Enum):
    """CamillaDSP daemon states"""
    DISCONNECTED = "disconnected"
    INACTIVE = "inactive"  # Connected but not processing
    RUNNING = "running"    # Processing audio
    PAUSED = "paused"      # Paused (no audio flow)


@dataclass(frozen=True)
class DspVolume:
    """The main fader and its mute, as the daemon answered them."""
    db: float
    muted: bool


class CamillaDSPService:
    """
    CamillaDSP WebSocket client service.

    Manages connection to CamillaDSP daemon and provides methods for:
    - Parametric EQ configuration (10 bands)
    - Real-time filter updates
    - Compressor and loudness compensation
    - Volume control
    - Preset management
    - Status monitoring
    """

    DEFAULT_HOST = "127.0.0.1"
    DEFAULT_PORT = 1234
    RECONNECT_DELAY = 5.0
    MAX_RECONNECT_DELAY = 30.0
    # A connect nothing listened to. Every backend restart makes one: CamillaDSP
    # is PartOf= the backend, restarts with it, and is not up yet at the first
    # attempt. The satellite retries the same refusal from the same step
    # (milo-client/app/services/equalizer.py::REFUSED_RETRY_DELAY).
    REFUSED_RETRY_DELAY = 0.5

    # Dedicated persistence file for filters / compressor / loudness / mono /
    # active_preset / custom_gains.
    STORAGE_PATH = Path("/var/lib/milo/equalizer.json")
    SCHEMA_VERSION: int = 2
    PERSIST_DEBOUNCE_S = 1.0

    # The unit the stuck rate adjust is cleared by restarting (rate_adjust_watch.py).
    SERVICE_UNIT = "milo-camilladsp.service"

    def __init__(self, settings_service=None, host: str = None, port: int = None,
                 systemd_manager=None):
        self.logger = logging.getLogger(__name__)
        self.settings_service = settings_service
        self._systemd = systemd_manager
        self._stuck_rate_adjust = StuckRateAdjust()
        self._clock = time.monotonic
        self._rate_adjust_unreadable = False
        self.host = host or self.DEFAULT_HOST
        self.port = port or self.DEFAULT_PORT

        self._client = None
        self._state = CamillaDspState.DISCONNECTED
        self._lock = asyncio.Lock()
        # Serializes the read-modify-write of the daemon config graph across
        # concurrent callers. The client serializes individual DSP calls, but NOT
        # the get_config/set_config *pair* — the await between them lets another
        # coroutine read the same pre-change graph and write a stale copy back
        # (last-writer-wins). This lock makes each RMW atomic.
        # Distinct from `_lock` (connect/disconnect) on purpose: a filter drag
        # must not queue behind a reconnect, and is only ever held across a local
        # DSP RMW (never across remote-proxy I/O), so the drag hot path stays free.
        self._config_lock = asyncio.Lock()
        self._reconnect_task: Optional[asyncio.Task] = None
        self._connected = False
        # Whether the last connect attempt found nothing listening, which picks
        # the loop's delay; and whether the process has made one yet, refused on
        # every start and therefore no warning.
        self._last_connect_refused = False
        self._first_attempt = True
        self._running = True
        self._connection_ready = asyncio.Event()  # Set once the first connection is restored (or failed)

        # State machine reference (set by container)
        self.state_machine = None

        # Callback for volume restoration after reconnection (set by dependencies.py)
        self._on_reconnect_callback = None

        # Initialize with 10 default flat bands so get_filters() never returns
        # an empty list before equalizer.json is loaded (fresh install) or
        # before restore_effects has had a chance to write to the daemon
        # (post-restart window, since milo-camilladsp.service is PartOf
        # milo-backend.service and thus resets to its config.yml defaults).
        self._filters: List[Dict[str, Any]] = [
            {
                "id": f"eq_band_{i:02d}",
                "type": "Peaking",
                "freq": float(freq),
                "gain": 0.0,
                "q": 1.41,
                "enabled": True,
            }
            for i, freq in enumerate(DEFAULT_EQ_FREQS)
        ]

        # Advanced equalizer settings cache
        self._compressor: Dict[str, Any] = {
            "enabled": False,
            "threshold": -20.0,
            "ratio": 4.0,
            "attack": 10.0,
            "release": 100.0,
            "makeup_gain": 0.0
        }
        self._loudness: Dict[str, Any] = {
            "enabled": False,
            "high_boost": 5.0,
            "low_boost": 8.0
        }

        self._mono: bool = False
        # Same arrangement for the subwoofer split: the zone record owns it
        # (CrossoverService derives it from the members' speaker types), these are
        # only what `_restore_after_reconnect` re-applies. Mirrors the caches the
        # satellite keeps in milo-client/app/services/equalizer.py.
        self._crossover = {"enabled": False, "frequency": 80.0, "q": 0.707}
        self._lowpass = {"enabled": False, "frequency": 80.0, "q": 0.707}

        # Preset / custom-gains state (formerly in settings.json under equalizer.*)
        self._active_preset: Optional[str] = None
        self._custom_gains: List[float] = list(DEFAULT_CUSTOM_GAINS)

        # Debounced persistence for equalizer.json (EQ rotary is a hot path)
        self._persist_debounce_task: Optional[asyncio.Task] = None
        self._persist_lock = asyncio.Lock()
        # Set when initialize() could not take the saved curve in — the card
        # refused the read, or the file could not be moved aside: its bytes are
        # still at STORAGE_PATH, unread, and no persist of this run writes over
        # them. The next start reads them again.
        self._file_unread = False
        self._bg = BackgroundTaskSet(self.logger, "equalizer")

        # Owned state: equalizer effects on/off. Loaded from
        # routing.equalizer_effects_enabled in settings.json. Read by
        # AudioStateMachine.state() when composing the audio state, and by
        # AudioRoutingService via property. It also gates what an edit may put
        # in the pipeline: a compressor, loudness or headroom edited during a
        # bypass is defined but not piped (AudioRoutingService sets this before
        # calling restore_effects, and rolls it back if that fails).
        self._effects_enabled: bool = False

    def set_state_machine(self, state_machine) -> None:
        self.state_machine = state_machine

    def set_on_reconnect_callback(self, callback) -> None:
        """Set async callback invoked after successful reconnection (used for volume restore)."""
        self._on_reconnect_callback = callback

    async def _run(self, call, *args):
        """Await one daemon call. Marks disconnected on failure."""
        try:
            return await call(*args)
        except asyncio.CancelledError:
            # A caller's budget that expires mid-reply costs the client its
            # socket, already aborted, so there is nothing left to close; a
            # cancel that left the socket in step changes nothing.
            if self._connected and self._client is not None and not self._client.connected:
                self._mark_disconnected("CamillaDSP command cancelled mid-reply")
                self._client = None
            raise
        except Exception:
            if self._connected:
                self._mark_disconnected("CamillaDSP command failed")
                self._drop_client()
            raise

    def _mark_disconnected(self, reason: str) -> None:
        self.logger.warning("%s, marking disconnected", reason)
        self._connected = False
        self._state = CamillaDspState.DISCONNECTED

    def _drop_client(self) -> None:
        """Let go of the client, and close the socket it may still be holding.

        Not every failure that lands here is a dead socket: a command the daemon
        understood and *refused* raises too, and leaves the connection open and
        in step. Releasing the reference does not close it — the client's read
        and ping tasks hold it alive — so it would sit there pinging every 20 s
        while the loop opens a replacement beside it. Measured: three refused
        commands, three live sockets.

        Closed in the background, because the closing handshake must not be paid
        by the volume write that just failed.
        """
        stale, self._client = self._client, None
        if stale is not None:
            self._bg.spawn(stale.disconnect(), label="close_stale_client")

    @property
    def state(self) -> CamillaDspState:
        return self._state

    @property
    def connected(self) -> bool:
        return self._connected and self._client is not None

    @property
    def effects_enabled(self) -> bool:
        """Whether equalizer effects (EQ, compressor, loudness) are active."""
        return self._effects_enabled

    def set_effects_enabled(self, value: bool) -> None:
        """Update the in-memory effects-enabled cache.

        AudioRoutingService is the orchestrator: it calls bypass_effects/
        restore_effects and persists to settings.json. This setter only updates
        the cache so the broadcaster (AudioStateMachine) reads the right value.
        """
        self._effects_enabled = bool(value)

    async def wait_for_connection(self, timeout: float = 10.0) -> bool:
        """
        Wait for the first CamillaDSP connection to be established and restored.

        This is used by VolumeService to ensure CamillaDSP is ready before applying
        startup volume/mute state. Services initialize in parallel, so we need
        to wait for the connection before sending commands.

        Restored, not merely connected: the daemon starts with the backend, muted
        at its floor on its config file's graph, and the startup unmute must not
        open the room while the loop is still putting the trim's neighbors back
        (effects, mono, crossover). So there is no fast path on `_connected`,
        which is true for the whole restore.

        Args:
            timeout: Maximum time to wait in seconds

        Returns:
            True if connected within timeout, False otherwise
        """
        try:
            await asyncio.wait_for(self._connection_ready.wait(), timeout=timeout)
            # Event was set, check actual connection status
            return self._connected
        except asyncio.TimeoutError:
            self.logger.warning(f"CamillaDSP connection wait timed out after {timeout}s")
            return False

    def is_volume_control_available(self) -> bool:
        """
        Check if CamillaDSP can be used for volume control.
        Returns True when connected and ready (inactive, running, or paused).
        Volume can be set even when no audio is playing (inactive state).
        """
        return self._connected and self._state in (CamillaDspState.INACTIVE, CamillaDspState.RUNNING, CamillaDspState.PAUSED)

    async def initialize(self) -> bool:
        """Load the saved curve, then start the connection loop whatever it held.

        An unreadable equalizer.json is set aside (by the loader, or by
        ``_load_saved_config`` for a value it cannot take) and the default
        curve is loaded: that is a load, reported once where it is set aside.
        Answers False only when the curve could not be taken in at all — the
        card refused the read, or the file could not be moved aside: the file
        stays where it is, and no EQ change of this run is written over it.
        The loop starts either way: it is the only thing that unmutes the
        daemon, which starts muted at its floor (invariant 7), so the boot
        loses the EQ rather than the sound.
        """
        self.logger.info("Initializing CamillaDSP service...")
        loaded = True
        try:
            await self._load_saved_config()
        except Exception as e:
            self._file_unread = True
            self.logger.error(
                f"Cannot load the saved equalizer from {self.STORAGE_PATH} "
                f"({type(e).__name__}: {e}). CamillaDSP opens on the default "
                "curve, and no EQ change of this run is written over the file"
            )
            loaded = False

        # Handles the initial connect + reconnection, and releases the boot's
        # rendezvous once the graph is restored (see wait_for_connection).
        self._reconnect_task = asyncio.create_task(self._connection_loop())
        return loaded

    async def connect(self) -> bool:
        """Public connect method for external callers (e.g., routing.py startup)."""
        return await self._connect_once()

    async def _connection_loop(self) -> None:
        """Connection loop with exponential backoff reconnection.

        Connects to CamillaDSP, restores state, then idles until _run()
        detects a command failure and clears _connected. Follows the same
        pattern as SnapcastWebSocketService._connection_loop(), and retries the
        way the satellite's loop does (milo-client/app/services/equalizer.py) —
        two halves of one appliance, one daemon each.
        """
        reconnect_delay = self.RECONNECT_DELAY
        refused_delay = self.REFUSED_RETRY_DELAY

        while self._running:
            usable = False
            try:
                connected = await self._connect_once()

                if connected:
                    # A new connection may be a new daemon: its hold starts over.
                    self._stuck_rate_adjust.reset()
                    await self._restore_after_reconnect()
                    # The boot's rendezvous, released only now: see wait_for_connection.
                    self._connection_ready.set()
                    # A session that survived its restore: the backoff has
                    # served its purpose and starts over. One the daemon dropped
                    # during the restore is a connect-then-fail pass, which backs
                    # off below like a failed connect.
                    usable = self._connected
                    if usable:
                        reconnect_delay = self.RECONNECT_DELAY
                        refused_delay = self.REFUSED_RETRY_DELAY

                    # Idle, keeping the connection under observation. Waiting for
                    # a command to fail is not detection: measured on the unit,
                    # a CamillaDSP restart left the appliance muted (the daemon
                    # starts with -m) for 94 s with the kiosk open, the Mac app
                    # polling every 2 s and radio playing, because nothing that
                    # runs on its own touches the daemon — /api/audio/state and
                    # /api/volume/state read the store, and LevelsMonitor samples
                    # only while an equalizer view holds a keepalive.
                    while self._running and self._connected:
                        await asyncio.sleep(self.RECONNECT_DELAY)
                        if self._connected:
                            await self._probe_connection()

            except asyncio.CancelledError:
                break
            except Exception as e:
                self.logger.error(f"Connection loop error: {e}")

            if not self._running:
                break
            if not self._connection_ready.is_set():
                self._connection_ready.set()
            # A session that worked and then lost its socket is retried at once:
            # the daemon restarted (an update, a crash under Restart=), and it
            # starts muted at its floor (invariant 7), so the room stays silent
            # for as long as this loop waits. What must back off is everything
            # else, from two steps: a connect nothing listened to retries from
            # half a second — the daemon is usually that far from listening —
            # and a connect that failed otherwise, or a restore the daemon
            # dropped, from five.
            if usable:
                continue
            if self._last_connect_refused:
                delay = refused_delay
                refused_delay = min(refused_delay * 1.5, self.MAX_RECONNECT_DELAY)
            else:
                delay = reconnect_delay
                reconnect_delay = min(reconnect_delay * 1.5, self.MAX_RECONNECT_DELAY)
            self.logger.info(f"Reconnecting to CamillaDSP in {delay:.1f}s...")
            await asyncio.sleep(delay)

    async def _probe_connection(self) -> None:
        """Keepalive on the daemon connection — not a poll for state.

        The socket now carries WebSocket ping/pong on its own (the library pings
        every 20 s, and CamillaDSP answers in 0.25 ms — measured over a 45 s idle
        connection on 2026-09-14), which is what `pycamilladsp` could never do:
        it was synchronous, with no loop to receive a pong in. That covers a peer
        that closed or a socket that died.

        This `GetState` covers strictly more, which is why it stays: a daemon
        whose command loop is wedged answers pings all the same, and so does one
        that is alive but no longer processing. Both leave the room silent (cf.
        the silence-pause failure, which shows up nowhere but /proc/asound). The
        satellite asks the same question the same way
        (milo-client/app/services/equalizer.py::_probe_connection) — two halves
        of one appliance.

        The failure path is `_run`'s: it marks us disconnected, and the loop
        above reconnects and restores.

        It also reads the rate adjust, the one state the daemon exposes with no
        event to announce it, for `_restart_if_rate_adjust_stuck`. The satellite
        reads it the same way.
        """
        if self._client is None:
            self._connected = False
            return
        try:
            state = await self._run(self._client.get_state)
        except Exception as e:
            self.logger.warning(f"CamillaDSP connection lost (detected by keepalive): {e}")
            self._stuck_rate_adjust.reset()
            return
        # Read apart from the liveness check: a daemon that refuses this one
        # command is still alive, and must not be reconnected every 5 s for it.
        client = self._client
        if client is None:
            return
        try:
            rate_adjust = float(await client.get_rate_adjust())
        except Exception as e:  # a skipped reading, said once below
            if not self._rate_adjust_unreadable:
                self._rate_adjust_unreadable = True
                self.logger.warning("CamillaDSP rate adjust unreadable, stuck-rate watch paused: %s", e)
            self._stuck_rate_adjust.reset()
            return
        self._rate_adjust_unreadable = False
        await self._restart_if_rate_adjust_stuck(state, rate_adjust)

    async def _restart_if_rate_adjust_stuck(self, state: Optional[str], rate_adjust: float) -> None:
        """Restart the daemon when its rate adjust has locked into underruns.

        A CamillaDSP 4.x defect, with no other way out: see rate_adjust_watch.py,
        which goes away with the move to 5.0. The restart starts the daemon muted
        at its floor, and the loop above reconnects and restores volume, mute
        and effects, as after any restart.
        """
        if not self._stuck_rate_adjust.observe(rate_adjust, state == "Running", self._clock()):
            return
        if self._systemd is None:
            return
        self.logger.warning(
            "CamillaDSP rate adjust stuck at %.5f (a CamillaDSP 4.x defect, gone in 5.0): "
            "restarting %s, or underruns go on until it restarts", rate_adjust, self.SERVICE_UNIT,
        )
        if not await self._systemd.restart(self.SERVICE_UNIT):
            # Not counted: the next stuck hold may try again, without the cooldown.
            self._stuck_rate_adjust.forget_restart()

    async def _connect_once(self) -> bool:
        """Attempt a single connection to CamillaDSP. Returns True on success."""
        async with self._lock:
            self._last_connect_refused = False
            if self._connected:
                return True

            first_attempt, self._first_attempt = self._first_attempt, False
            try:
                self._client = CamillaDspClient(self.host, self.port)

                # Called directly rather than through _run(): the reactive
                # disconnect detection there has nothing to demote yet.
                await self._client.connect()

                self._connected = True
                self._state = await self._get_daemon_state()

                self.logger.info(f"Connected to CamillaDSP at {self.host}:{self.port}, state: {self._state}")

                await self._broadcast(EqualizerStateChanged(state=self._state.value))

                return True

            except Exception as e:
                self._connected = False
                self._state = CamillaDspState.DISCONNECTED
                self._drop_client()
                if isinstance(e, ConnectionRefusedError):
                    self._last_connect_refused = True
                    # The process's first attempt is refused on every backend
                    # restart, so it is no warning; any later refusal is a
                    # daemon that went away.
                    if first_attempt:
                        self.logger.info(f"CamillaDSP not listening yet at {self.host}:{self.port}")
                        return False
                self.logger.warning(f"Failed to connect to CamillaDSP: {e}")
                return False

    async def _restore_after_reconnect(self) -> None:
        """Restore full DSP state after reconnection: the graph first, the volume last.

        The restarted daemon is muted at its startup floor (`-m`), so the graph
        goes back in silence, and the volume callback's unmute opens the room on
        the whole chain. The callback runs even when the graph restore raised,
        so nothing in it can leave the room muted.
        """
        try:
            # Check if equalizer effects are enabled or bypassed
            # Each of the three refuses by returning False, never by raising, so
            # the enclosing except cannot see them. A refusal here means the
            # daemon came back and would not take its own state: the pipeline is
            # then whatever CamillaDSP restarted with, not what the user set —
            # error level, so it reaches the banner rather than only the journal.
            if self._effects_enabled:
                self.logger.info("Reconnected: restoring equalizer effects from settings")
                applied = await self.restore_effects()
                effect = "restore equalizer effects"
            else:
                self.logger.info("Reconnected: effects disabled, bypassing")
                applied = await self.bypass_effects()
                effect = "bypass equalizer effects"

            if not applied:
                self.logger.error(f"Reconnected but CamillaDSP refused to {effect}")

            # Mono and the subwoofer split are spatial settings, not effects —
            # restored independently of bypass, and in both directions. A restarted
            # daemon comes back with its config file's graph (stereo, no split), but
            # a refused command also drops the connection to a daemon that kept
            # running its own, and a setting switched off meanwhile reached the
            # cache alone (`update_cache`, CrossoverService). So what is off is
            # pushed only where the live graph still holds it: a pristine graph
            # costs no reload. Only the first Mixer step says mono — the config
            # file defines the mono mixer whether it is used or not. An effects push
            # refused above has already dropped the client; the setters below then
            # refuse by name rather than this read raising.
            live = await self._get_config() if self.connected else {"filters": {}, "pipeline": []}
            mixer = next((s for s in live["pipeline"] if s.get("type") == "Mixer"), {})
            if self._mono:
                if not await self.set_mono(enabled=True, persist=False):
                    self.logger.error("Reconnected but CamillaDSP refused to restore mono")
            elif mixer.get("name") == "mono" and not await self.set_mono(enabled=False, persist=False):
                self.logger.error("Reconnected but CamillaDSP refused to drop mono")

            # The satellite needs no equivalent for the split: its config file
            # carries the filters across a restart, this one's does not. Updating
            # CamillaDSP from the Update Manager stops and starts this unit alone,
            # and without this the speaker came back full range under a subwoofer
            # still playing bass, until the next client admission re-derived it.
            wired = {n for s in live["pipeline"] if s.get("type") == "Filter" for n in s.get("names", [])}
            for label, cache, setter in (
                ("highpass", self._crossover, self.set_crossover_filter),
                ("lowpass", self._lowpass, self.set_lowpass_filter),
            ):
                name = f"crossover_{label}"
                if cache["enabled"]:
                    if not await setter(True, cache["frequency"], cache["q"]):
                        self.logger.error(f"Reconnected but CamillaDSP refused to restore the {label}")
                elif (name in live["filters"] or name in wired) and not await setter(False):
                    self.logger.error(f"Reconnected but CamillaDSP refused to drop the {label}")

        except Exception as e:
            self.logger.error(f"Error restoring the DSP graph after reconnect: {e}")

        if self._on_reconnect_callback:
            try:
                await self._on_reconnect_callback()
            except Exception as e:
                self.logger.error(f"Error restoring the volume after reconnect: {e}")

    async def disconnect(self) -> None:
        async with self._lock:
            if self._client:
                try:
                    await self._run(self._client.disconnect)
                except Exception as e:
                    self.logger.warning(f"Error disconnecting from CamillaDSP: {e}")

                self._client = None

            self._connected = False
            self._state = CamillaDspState.DISCONNECTED

            # Broadcast state change event (frontend listens for 'state_changed')
            await self._broadcast(EqualizerStateChanged(state=self._state.value))

    @handle_errors(default=CamillaDspState.DISCONNECTED)
    async def _get_daemon_state(self) -> CamillaDspState:
        if not self._client:
            return CamillaDspState.DISCONNECTED

        state = await self._run(self._client.get_state)

        # The daemon names its own states: Running / Paused / Inactive /
        # Starting / Stalled. The last two are transient and read as INACTIVE.
        state_map = {
            "RUNNING": CamillaDspState.RUNNING,
            "PAUSED": CamillaDspState.PAUSED,
            "INACTIVE": CamillaDspState.INACTIVE,
        }

        return state_map.get(str(state).upper(), CamillaDspState.INACTIVE)

    async def get_status(self) -> Dict[str, Any]:
        try:
            if not self._connected:
                return {
                    "available": False,
                    "state": CamillaDspState.DISCONNECTED.value,
                    "message": "CamillaDSP not connected"
                }

            state = await self._get_daemon_state()
            self._state = state

            status = {
                "available": True,
                "state": state.value,
                "host": self.host,
                "port": self.port,
                "filters": await self.get_filters(),
                "compressor": self._compressor,
                "loudness": self._loudness,
                "mono": self._mono,
            }

            # Add rate/buffer info if running
            if state == CamillaDspState.RUNNING:
                try:
                    rate = await self._run(self._client.get_capture_rate)
                    status["sample_rate"] = rate
                except Exception as e:
                    self.logger.debug("CamillaDSP sample rate probe failed: %s", e)

            return status

        except Exception as e:
            self.logger.error(f"Error getting CamillaDSP status: {e}")
            return {
                "available": False,
                "state": CamillaDspState.DISCONNECTED.value,
                "error": str(e)
            }

    # === Config Helper ===

    async def _get_config(self) -> Dict[str, Any]:
        """Get config from active or file if inactive. Always returns a valid config dict."""
        config = await self._run(self._client.get_config)
        if config is None:
            path = await self._run(self._client.get_config_file_path)
            if path:
                config = await self._run(self._client.read_config_file, path)
        if config is None:
            config = {}
        config.setdefault("filters", {})
        config.setdefault("pipeline", [])
        return config

    async def _set_config(self, config: Dict) -> None:
        """Apply config to CamillaDSP"""
        await self._run(self._client.set_config, config)

    # === Pure Config Mutators (no I/O, no lock) ===
    #
    # In-place mutations of a config dict already fetched by `_get_config`. Single
    # source of truth for each effect's graph shape, shared by the single-parameter
    # setters and the batched `apply_settings`, so the two can never drift. Each
    # reads the in-memory cache (`_compressor`/`_loudness`/`_mono`), so callers must
    # update the cache before invoking. Callers hold `_config_lock` around the
    # surrounding get→mutate→set.

    def _config_set_eq_filter(self, config: Dict, filter_id: str, freq: float,
                              gain: float, q: float, filter_type: str) -> None:
        """Write one EQ band definition. Does not touch pipeline membership —
        bands are added to the pipeline by `restore_effects`, matching the
        steady-state behavior of `set_filter`."""
        config["filters"][filter_id] = eq_filter_def(freq, gain, q, filter_type)

    def _config_apply_compressor(self, config: Dict) -> None:
        """Add or remove the compressor processor + pipeline ref per cache state."""
        if not config.get("processors"):
            config["processors"] = {}
        if self._compressor["enabled"]:
            config["processors"]["compressor"] = compressor_processor_def(self._compressor)
            if self._effects_enabled:
                self._add_processor_to_pipeline(config, "compressor")
            else:
                self._remove_processor_from_pipeline(config, "compressor")
        else:
            if "compressor" in config.get("processors", {}):
                del config["processors"]["compressor"]
            self._remove_processor_from_pipeline(config, "compressor")

    def _config_apply_loudness(self, config: Dict) -> None:
        """Define or drop the native Loudness filter per cache state; pipe it only
        while the EQ is not bypassed, like the headroom — a loudness edit made
        during a bypass must not make the loudness audible on its own."""
        self._remove_filter_from_pipeline(config, "loudness")
        if self._loudness["enabled"]:
            config["filters"]["loudness"] = loudness_filter_def(self._loudness, LOUDNESS_REFERENCE_DB)
            if self._effects_enabled:
                self._add_filter_to_pipeline(config, "loudness")
        else:
            config["filters"].pop("loudness", None)

    def _config_apply_headroom(self, config: Dict) -> None:
        """Keep the EQ curve's peak at 0 dB with a Gain stage at the head of the chain.

        Computed from the bands as they are in the cache, and present only while
        the effects are live and the bands are piped: a bypassed EQ boosts
        nothing, and a curve that only cuts needs no attenuation. First in each channel's filters, so
        it attenuates before anything that boosts.
        """
        self._remove_filter_from_pipeline(config, "headroom")
        attenuation = headroom_db(
            (f.get("type", "Peaking"), f["freq"], f.get("gain", 0), f.get("q", 1.0))
            for f in self._filters
        )
        bands_piped = any(
            f["id"] in step.get("names", [])
            for step in config.get("pipeline", []) if step.get("type") == "Filter"
            for f in self._filters
        )
        if attenuation < 0:
            config["filters"]["headroom"] = headroom_filter_def(attenuation)
            if self._effects_enabled and bands_piped:
                self._add_filter_to_pipeline(config, "headroom", head=True)
        else:
            config["filters"].pop("headroom", None)

    def _config_apply_mono(self, config: Dict) -> None:
        """Swap the pipeline Mixer step between stereo passthrough and mono sum.

        Both mixers are defined by the shipped config.yml, which every Milō
        update installs.
        """
        target_name = "mono" if self._mono else "stereo"
        for step in config.get("pipeline", []):
            if step.get("type") == "Mixer":
                step["name"] = target_name
                break

    # === Filter Management ===

    async def get_filters(self) -> List[Dict[str, Any]]:
        """Get current EQ filters from the in-memory persisted state.

        We deliberately do NOT read from the CamillaDSP daemon here. The
        daemon's runtime state is briefly out of sync with the source of
        truth (equalizer.json) right after a milo-backend restart: the
        daemon resets to its config.yml defaults (all 0 dB) and stays that
        way until `restore_effects()` finishes writing back the file's
        values. Reading from the daemon during that window would return 0s
        and clobber the correct in-memory state. All writes go through
        `set_filter()`, which keeps the two stores synchronized in the
        steady state.
        """
        return list(self._filters)

    @handle_errors(default=False)
    async def set_filter(self, filter_id: str, freq: float, gain: float,
                         q: float, filter_type: str = "Peaking",
                         persist: bool = True) -> bool:
        """
        Update a single filter band's tuning.

        Takes no `enabled`: a band's presence in the pipeline is owned by the
        master toggle (bypass_effects/restore_effects), so the band's cached
        flag is carried through unchanged here.

        Announces nothing: the caller (MultiroomEqualizerService) broadcasts the
        change against its target, which is the only granularity a consumer can
        act on.

        Args:
            persist: Set to False during bypass operations
        """
        if not self._connected:
            self.logger.warning("Cannot set filter: not connected")
            return False

        async with self._config_lock:
            config = await self._get_config()
            self._config_set_eq_filter(config, filter_id, freq, gain, q, filter_type)
            # The cache takes the band before the write, since the headroom is
            # computed from it, and gives it back if the daemon refuses: the
            # cache is what get_filters and the next persist report.
            band = next((f for f in self._filters if f["id"] == filter_id), None)
            before = dict(band) if band else None
            if band:
                band.update({"type": filter_type, "freq": freq, "gain": gain, "q": q})
            try:
                self._config_apply_headroom(config)
                await self._set_config(config)
            except Exception:
                if band:
                    band.clear()
                    band.update(before)
                raise

        # Persist filters to settings (skip during bypass operations)
        if persist:
            await self._save_filters()

        return True

    # === Volume Control ===

    async def get_volume(self) -> DspVolume:
        """Read the fader and the mute from the daemon. Raises when it cannot answer.

        Never a cached value: what Milō last asked for is not what the daemon
        holds after it restarted on its own, at its startup floor.
        """
        if not self._connected:
            raise RuntimeError("CamillaDSP not connected")
        return DspVolume(
            db=await self._run(self._client.get_volume),
            muted=await self._run(self._client.get_mute),
        )

    @handle_errors(default=False)
    async def set_volume(self, volume: float) -> bool:
        """Set main volume in dB"""
        if not self._connected:
            self.logger.warning(f"set_volume({volume:.1f}dB) rejected: CamillaDSP not connected")
            return False
        await self._run(self._client.set_volume, volume)
        return True

    @handle_errors(default=False)
    async def set_mute(self, muted: bool) -> bool:
        if not self._connected:
            self.logger.warning(f"set_mute({muted}) rejected: CamillaDSP not connected")
            return False
        await self._run(self._client.set_mute, muted)
        return True

    # === Pipeline Management ===

    def _add_filter_to_pipeline(self, config: Dict, name: str, channels: List[int] = None,
                                head: bool = False) -> None:
        """Add `name` to the first Filter step of each channel, last — or first with `head`."""
        pipeline = config.setdefault("pipeline", [])
        for ch in (channels or [0, 1]):
            step = next((s for s in pipeline if s.get("type") == "Filter" and ch in s.get("channels", [])), None)
            if step:
                if name not in step.get("names", []):
                    step["names"].insert(0 if head else len(step["names"]), name)
            else:
                pipeline.append({"type": "Filter", "channels": [ch], "names": [name]})

    def _remove_filter_from_pipeline(self, config: Dict, name: str) -> None:
        for step in config.get("pipeline", []):
            if step.get("type") == "Filter" and name in step.get("names", []):
                step["names"].remove(name)

    def _add_processor_to_pipeline(self, config: Dict, name: str) -> None:
        pipeline = config.setdefault("pipeline", [])
        if not any(s.get("type") == "Processor" and s.get("name") == name for s in pipeline):
            pipeline.append({"type": "Processor", "name": name})

    def _remove_processor_from_pipeline(self, config: Dict, name: str) -> None:
        config["pipeline"] = [s for s in config.get("pipeline", [])
                              if not (s.get("type") == "Processor" and s.get("name") == name)]

    # === Compressor ===

    async def set_compressor(
        self,
        enabled: bool = None,
        threshold: float = None,
        ratio: float = None,
        attack: float = None,
        release: float = None,
        makeup_gain: float = None,
        persist: bool = True,
    ) -> bool:
        """
        Update compressor settings.

        Args:
            persist: Set to False during bypass operations
        """
        if not self._connected:
            self.logger.warning("Cannot set compressor: not connected")
            return False

        # Update local cache after connection check
        if enabled is not None:
            self._compressor["enabled"] = enabled
        if threshold is not None:
            self._compressor["threshold"] = threshold
        if ratio is not None:
            self._compressor["ratio"] = ratio
        if attack is not None:
            self._compressor["attack"] = attack
        if release is not None:
            self._compressor["release"] = release
        if makeup_gain is not None:
            self._compressor["makeup_gain"] = makeup_gain

        return await self._apply_effect(self._config_apply_compressor, persist=persist)

    @handle_errors(default=False)
    async def _apply_effect(self, mutate, *, persist: bool) -> bool:
        """Push one effect's cache state to the daemon, then persist it.

        The three effect setters (compressor / loudness / mono) differ only in
        which pure mutator writes the graph, so they share this: the lock scope
        and the persist suppression used by bypass are decided once. None of them
        announces anything — MultiroomEqualizerService broadcasts the change
        against its target, which is the only granularity a consumer can act on.
        """
        async with self._config_lock:
            config = await self._get_config()
            mutate(config)
            await self._set_config(config)

        if persist:
            self._schedule_persist()

        return True

    # === Loudness Compensation ===

    async def set_loudness(
        self,
        enabled: bool = None,
        high_boost: float = None,
        low_boost: float = None,
        persist: bool = True,
    ) -> bool:
        """
        Update loudness compensation settings.

        Args:
            persist: Set to False during bypass operations
        """
        if not self._connected:
            self.logger.warning("Cannot set loudness: not connected")
            return False

        # Update local cache after connection check
        if enabled is not None:
            self._loudness["enabled"] = enabled
        if high_boost is not None:
            self._loudness["high_boost"] = high_boost
        if low_boost is not None:
            self._loudness["low_boost"] = low_boost

        return await self._apply_effect(self._config_apply_loudness, persist=persist)

    # === Mono Mixing ===

    async def set_mono(
        self,
        enabled: bool,
        persist: bool = True,
    ) -> bool:
        """
        Switch between stereo passthrough and mono summing in CamillaDSP.

        Swaps the pipeline's Mixer step between "stereo" (passthrough) and
        "mono" (L+R summed at -6dB to both outputs).

        Args:
            persist: Set to False during batch zone updates
        """
        if not self._connected:
            self.logger.warning("Cannot set mono: not connected")
            return False

        self._mono = enabled
        return await self._apply_effect(self._config_apply_mono, persist=persist)

    # === Crossover Filters ===

    @handle_errors(default=False)
    async def _set_passband_filter(self, filter_name: str, filter_type: str,
                                    enabled: bool, freq: float, q: float) -> bool:
        """Internal helper for highpass/lowpass filters"""
        cache = self._crossover if filter_name == "crossover_highpass" else self._lowpass
        cache["enabled"] = enabled
        if enabled:
            cache["frequency"] = freq
            cache["q"] = q

        if not self._connected:
            return False

        async with self._config_lock:
            config = await self._get_config()

            if enabled:
                config["filters"][filter_name] = {
                    "type": "Biquad",
                    "parameters": {"type": filter_type, "freq": freq, "q": q}
                }
                self._add_filter_to_pipeline(config, filter_name)
            else:
                if filter_name in config["filters"]:
                    del config["filters"][filter_name]
                self._remove_filter_from_pipeline(config, filter_name)

            await self._set_config(config)
        return True

    async def set_crossover_filter(self, enabled: bool, frequency: float = 80.0, q: float = 0.707) -> bool:
        """Apply highpass filter to remove bass from speakers (for subwoofer setups)"""
        return await self._set_passband_filter("crossover_highpass", "Highpass", enabled, frequency, q)

    async def set_lowpass_filter(self, enabled: bool, frequency: float = 80.0, q: float = 0.707) -> bool:
        """Apply lowpass filter to send only bass to subwoofer."""
        return await self._set_passband_filter("crossover_lowpass", "Lowpass", enabled, frequency, q)

    # === Level Trim ===

    @handle_errors(default=False)
    async def set_gain(self, gain_db: float) -> bool:
        """Set this unit's level trim — a fixed Gain stage on both channels.

        The local half of the per-client trim the satellites carry
        (milo-client/app/services/equalizer.py::set_gain), and the same two
        properties hold here: it is named apart from eq_band_*/loudness_*/
        compressor so the master bypass cannot strip it, and it is not the
        volume fader, which keeps its own full range.

        This holds no state of its own, on purpose. The server never writes its
        CamillaDSP config to disk (`_set_config` is set_active only), so a cache
        here would be a second copy of a value whose one durable home is
        `Client.gain_db` in the multiroom registry — and it is VolumeService that
        re-derives it from there on every event that can empty the graph
        (`sync_local_gain`). This is the primitive that writes it, nothing more,
        exactly like `_set_passband_filter`. A trim only cuts, as on a satellite:
        a registry written before that bound can still replay a positive one.
        """
        gain_db = max(-12.0, min(0.0, gain_db))

        if not self._connected:
            return False

        async with self._config_lock:
            config = await self._get_config()

            # A push that changes nothing must not reload the pipeline: the boot
            # push and the reconnect callback both re-send the record, and the
            # common case is a fleet where nothing was ever trimmed.
            current = config["filters"].get("gain_trim", {}).get("parameters", {}).get("gain")
            if current == (gain_db if gain_db != 0.0 else None):
                return True

            if gain_db != 0.0:
                config["filters"]["gain_trim"] = {
                    "type": "Gain",
                    "parameters": {"gain": gain_db, "inverted": False, "mute": False}
                }
                self._add_filter_to_pipeline(config, "gain_trim")
            else:
                if "gain_trim" in config["filters"]:
                    del config["filters"]["gain_trim"]
                self._remove_filter_from_pipeline(config, "gain_trim")

            await self._set_config(config)

        self.logger.info(f"Level trim set to {gain_db:+.1f} dB")
        return True

    # === Level Monitoring ===

    @handle_errors(default={"available": False}, level='debug')
    async def get_levels(self) -> Dict[str, Any]:
        """What LevelsMonitor reads: the playback peak (`output_peak`, what
        reaches the DAC) and the same peak before the fader (`signal_peak`).

        The meter draws `signal_peak`: after the fader, a room listened to at
        -46 dB peaks near -55 dBFS and fills a tenth of the bar whatever plays.
        The fader is the pipeline's last stage, so the playback peak minus it
        is the music as the EQ, the loudness and the trim leave it. Two
        commands, both consumed; the capture peak stays unread.
        """
        if not self._connected:
            return {"available": False}

        playback = await self._run(self._client.get_playback_peak_since, METER_WINDOW_S)
        fader_db = await self._run(self._client.get_volume)
        return {
            "available": True,
            "output_peak": playback,
            "signal_peak": [peak - fader_db for peak in playback],
        }

    # === Preset Management ===

    def get_presets(self) -> List[Dict]:
        return get_builtin_presets()

    def set_custom_gains(self, gains: List[float]) -> None:
        """Replace the saved custom-preset gains.

        Used by the per-client access layer when a full EQ record carrying
        custom_gains is applied to the local client; persistence is handled
        separately by the caller (persist_state).
        """
        if gains and len(gains) >= 10:
            self._custom_gains = [float(g) for g in gains[:10]]

    async def get_custom_gains(self) -> List[float]:
        if self._custom_gains and len(self._custom_gains) >= 10:
            return list(self._custom_gains)
        return list(DEFAULT_CUSTOM_GAINS)

    async def get_active_preset(self) -> Optional[str]:
        return self._active_preset

    # === Effects Bypass/Restore (for equalizer toggle) ===

    @handle_errors(default=False)
    async def bypass_effects(self) -> bool:
        """
        Bypass all equalizer effects while keeping volume control active.

        Pipeline-only bypass: removes EQ / headroom / compressor / loudness references
        from CamillaDSP's pipeline so the daemon stops applying them. The
        in-memory cache (`self._filters`, `self._compressor`, `self._loudness`)
        is the source of truth for user intent and is **never** mutated here —
        that is what lets `restore_effects()` re-push the exact pre-bypass
        values without going through disk.

        Filter / processor definitions stay intact in `config["filters"]` and
        `config["processors"]`; only their pipeline references are removed.
        Crossover filters share `config["pipeline"]` but use different names
        (`crossover_*`) so they are untouched.
        """
        if not self._connected:
            self.logger.warning("Cannot bypass effects: not connected")
            return False

        self.logger.info("Bypassing equalizer effects (pipeline-only)")

        async with self._config_lock:
            config = await self._get_config()

            for f in self._filters:
                self._remove_filter_from_pipeline(config, f["id"])

            self._remove_processor_from_pipeline(config, "compressor")
            self._remove_filter_from_pipeline(config, "loudness")
            self._remove_filter_from_pipeline(config, "headroom")

            await self._set_config(config)

        self.logger.info("Equalizer effects bypassed (volume unchanged)")
        return True

    @handle_errors(default=False)
    async def restore_effects(self) -> bool:
        """
        Restore all equalizer effects from the in-memory cache.

        Pushes the user's saved EQ / compressor / loudness state from
        `self._filters`, `self._compressor`, `self._loudness` to the daemon
        as a single config write: writes the definitions into
        `config["filters"]` / `config["processors"]` and (re)adds their
        pipeline references. Compressor and loudness are only added to the
        pipeline if their `enabled` flag is True in the cache — preserving
        the user's per-effect on/off choice across a master bypass/restore
        cycle.
        """
        if not self._connected:
            self.logger.warning("Cannot restore effects: not connected")
            return False

        self.logger.info("Restoring equalizer effects from cache")

        async with self._config_lock:
            config = await self._get_config()
            config.setdefault("filters", {})
            config.setdefault("processors", {})

            for f in self._filters:
                config["filters"][f["id"]] = eq_filter_def(
                    f["freq"], f.get("gain", 0), f.get("q", 1.0), f.get("type", "Peaking")
                )
                self._add_filter_to_pipeline(config, f["id"])

            self._config_apply_headroom(config)
            self._config_apply_compressor(config)
            self._config_apply_loudness(config)

            await self._set_config(config)

        self.logger.info("Equalizer effects restored")
        return True

    # === Batched Full-Record Apply ===

    @handle_errors(default=False)
    async def apply_settings(
        self,
        settings: "EqualizerSettings",
        persist: bool = True,
    ) -> bool:
        """Apply a full EQ record (filters + compressor + loudness + mono) in a
        SINGLE daemon round-trip.

        Replaces the per-parameter loop the multiroom layer used to run
        (10× set_filter + set_compressor + set_loudness + set_mono = 13 read-
        modify-write cycles on the single-thread executor). The caches are
        updated first so the pure config mutators read the new intent, then one
        get_config → mutate-all → set_config is issued under `_config_lock`,
        keeping the whole apply atomic against concurrent single-parameter edits.

        EQ-band pipeline membership is left untouched (matching `set_filter` /
        the old loop): bands enter the pipeline via `restore_effects`. Volume,
        mute and the master effects toggle are never touched here. No WebSocket
        event is emitted: the multiroom layer announces the target's record
        itself (`MultiroomEqualizerService.apply_equalizer` for a full record,
        `_apply_partial_update` for one setting).
        """
        if not self._connected:
            self.logger.warning("Cannot apply settings: not connected")
            return False

        # Stage the new intent into the caches first — the pure mutators read
        # _filters/_compressor/_loudness/_mono. Snapshot the previous values so a
        # failed daemon write can roll them back: otherwise the cache would sit
        # ahead of the daemon, drifting the zone WS broadcast and the next persist
        # (equalizer.json) from what the DSP is actually playing.
        prev = (
            self._filters,
            self._compressor,
            self._loudness,
            self._mono,
            self._active_preset,
        )

        self._stage_record(settings)
        if settings.active_preset:
            self._active_preset = settings.active_preset

        try:
            async with self._config_lock:
                config = await self._get_config()
                for f in self._filters:
                    self._config_set_eq_filter(
                        config, f["id"], f["freq"], f["gain"], f["q"], f["type"]
                    )
                self._config_apply_headroom(config)
                self._config_apply_compressor(config)
                self._config_apply_loudness(config)
                self._config_apply_mono(config)
                await self._set_config(config)
        except Exception:
            # Daemon write failed — restore the caches so cache/daemon/disk stay
            # consistent (@handle_errors turns the re-raise into a False return).
            (
                self._filters,
                self._compressor,
                self._loudness,
                self._mono,
                self._active_preset,
            ) = prev
            raise

        if persist:
            self._schedule_persist()

        return True

    # === Configuration Persistence ===

    async def _load_saved_config(self) -> None:
        """Load persisted equalizer state from /var/lib/milo/equalizer.json.

        A file the loader cannot read, or one holding a gain that is not a
        number, is set aside and the in-memory defaults stay. The
        effects-enabled toggle lives in settings.json under
        routing.equalizer_effects_enabled.
        """
        if self.settings_service:
            saved_effects_enabled = await self.settings_service.get_setting(
                "routing.equalizer_effects_enabled"
            )
            if saved_effects_enabled is not None:
                self._effects_enabled = bool(saved_effects_enabled)
                self.logger.info(f"Loaded saved effects_enabled: {self._effects_enabled}")

        data = await load_versioned_json(self.STORAGE_PATH, self.SCHEMA_VERSION)
        if not data:
            return  # Fresh install — in-memory defaults stay

        # The one conversion that can raise (a null gain) runs before anything is
        # kept, so a file that fails keeps none of its values.
        saved_gains = data.get("custom_gains")
        try:
            custom_gains = (
                [float(g) for g in saved_gains]
                if isinstance(saved_gains, list) and len(saved_gains) >= 10 else None
            )
        except (TypeError, ValueError) as e:
            await set_aside(self.STORAGE_PATH, f"a gain that is not a number: {e}")
            return

        saved_filters = data.get("filters")
        if isinstance(saved_filters, list) and saved_filters:
            self._filters = saved_filters

        saved_compressor = data.get("compressor")
        if isinstance(saved_compressor, dict):
            self._compressor.update(saved_compressor)

        saved_loudness = data.get("loudness")
        if isinstance(saved_loudness, dict):
            self._loudness.update(saved_loudness)

        saved_mono = data.get("mono")
        if isinstance(saved_mono, bool):
            self._mono = saved_mono

        saved_preset = data.get("active_preset")
        if isinstance(saved_preset, str):
            self._active_preset = saved_preset

        if custom_gains is not None:
            self._custom_gains = custom_gains

        self.logger.info(
            f"Loaded equalizer.json: {len(self._filters)} filters, "
            f"preset={self._active_preset}, mono={self._mono}"
        )

    @handle_errors(default=None)
    async def _save_filters(self) -> None:
        """Persist filters (used by set_filter for auto-persistence)."""
        self._schedule_persist()

    def _schedule_persist(self) -> None:
        """Schedule a debounced persist (~1s after last change). Safe to call rapidly."""
        if self._persist_debounce_task and not self._persist_debounce_task.done():
            self._persist_debounce_task.cancel()

        async def _debounced():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(self.PERSIST_DEBOUNCE_S)
                await self._persist_state_async()

        self._persist_debounce_task = self._bg.spawn(_debounced(), label="persist_state")

    async def _persist_state_async(self) -> None:
        """Write current equalizer state to /var/lib/milo/equalizer.json atomically.

        The write runs in a worker thread, which a cancellation does not stop:
        a cancelled persist still waits for its file to land, and the lock
        keeps every later write behind it, so the newest state is the last
        one renamed into place. Nothing is written over a file initialize()
        could not take in (``_file_unread``).
        """
        if self._file_unread:
            self.logger.debug(f"Not persisting over the unread {self.STORAGE_PATH}")
            return
        cancelled = False
        try:
            async with self._persist_lock:
                data = {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "active_preset": self._active_preset,
                    "custom_gains": list(self._custom_gains),
                    "mono": self._mono,
                    "filters": self._filters,
                    "compressor": dict(self._compressor),
                    "loudness": dict(self._loudness),
                }
                write = asyncio.ensure_future(
                    save_versioned_json(self.STORAGE_PATH, data, self.SCHEMA_VERSION)
                )
                while not write.done():
                    try:
                        await asyncio.wait({write})
                    except asyncio.CancelledError:
                        cancelled = True
                write.result()
            self.logger.debug(
                f"Persisted equalizer state: {len(self._filters)} filters, preset={self._active_preset}"
            )

        except Exception as e:
            self.logger.error(f"Error persisting equalizer state: {e}", exc_info=True)
        if cancelled:
            raise asyncio.CancelledError

    async def persist_state(self) -> None:
        """Immediately flush the local client's full EQ state to equalizer.json.

        Public entry point for the per-client EQ access layer when the write is
        a single deliberate gesture (loading a preset, saving a custom curve).
        The live cache is already updated by then; this snapshots it to disk
        (cancelling any pending debounced write first) so the local client's
        record survives a restart. A *streamed* write — the band drag, which
        emits 20 requests a second — must use :meth:`schedule_persist` instead.
        """
        await self._cancel_debounced_persist()
        await self._persist_state_async()

    async def _cancel_debounced_persist(self) -> None:
        """Cancel the pending debounced write and wait for it to settle."""
        pending = self._persist_debounce_task
        if pending and not pending.done():
            pending.cancel()
            await asyncio.wait({pending})

    def schedule_persist(self) -> None:
        """Snapshot the live cache to equalizer.json ~1 s after the last change.

        The debounced twin of :meth:`persist_state`, for the partial-update path.
        A 3 s EQ drag measured 61 immediate rewrites + fsyncs of equalizer.json;
        the debounce collapses them to one, and ``cleanup()`` flushes whatever is
        still pending, so a restart never loses the last drag.
        """
        self._schedule_persist()

    async def update_cache(self, settings: EqualizerSettings) -> None:
        """Unconditionally overwrite the in-memory EQ cache from a full record, then persist.

        Used by the per-client access layer on the DISCONNECTED local path: while
        CamillaDSP is down the live apply (``set_filter`` etc.) no-ops because it
        guards on ``connected``, so the live cache would drift from the intended EQ
        and equalizer.json would go stale. This snapshots the intent into the cache
        + equalizer.json so the reconnect (``restore_effects``) re-pushes the correct
        values to the daemon.

        Does NOT talk to the daemon (it is disconnected) and does NOT touch
        ``_effects_enabled`` (the master toggle, owned by AudioRoutingService /
        settings.json and restored independently on reconnect).
        """
        self._stage_record(settings)
        self._active_preset = settings.active_preset
        if settings.custom_gains and len(settings.custom_gains) >= 10:
            self._custom_gains = [float(g) for g in settings.custom_gains[:10]]
        await self._persist_state_async()

    def _stage_record(self, settings: EqualizerSettings) -> None:
        """Overwrite the effect caches from a full record.

        The pure config mutators read `_filters`/`_compressor`/`_loudness`/`_mono`,
        so both paths that take a whole record — the batched apply and the
        disconnected-path snapshot — stage the intent here first. The preset name
        and custom gains stay with the callers: the two paths treat them
        differently on purpose.
        """
        if settings.filters:
            self._filters = [
                {
                    "id": f.id,
                    "type": f.filter_type.value if hasattr(f.filter_type, "value") else f.filter_type,
                    "freq": float(f.frequency),
                    "gain": float(f.gain),
                    "q": float(f.q),
                    "enabled": bool(f.enabled),
                }
                for f in settings.filters
            ]
        self._compressor = settings.compressor.to_dict()
        self._loudness = settings.loudness.to_dict()
        self._mono = bool(settings.mono)

    def get_equalizer_settings(self) -> EqualizerSettings:
        """Snapshot the local client's full EQ as a unified EqualizerSettings record.

        Reads the in-memory cache (the source of truth — see get_filters for why
        the daemon is not read). This is the local client's one EQ record in the
        unified per-client model; ``enabled`` reflects the master effects toggle.
        """
        filters = [
            EqFilter(
                id=f["id"],
                frequency=int(f["freq"]),
                gain=float(f.get("gain", 0.0)),
                q=float(f.get("q", 1.41)),
                filter_type=FilterType(f.get("type", "Peaking")),
                enabled=bool(f.get("enabled", True)),
            )
            for f in self._filters
        ]
        return EqualizerSettings(
            enabled=self._effects_enabled,
            filters=filters,
            compressor=CompressorSettings.from_dict(self._compressor),
            loudness=LoudnessSettings.from_dict(self._loudness),
            active_preset=self._active_preset,
            mono=self._mono,
            custom_gains=list(self._custom_gains) if self._custom_gains else None,
        )

    # === Event Broadcasting ===

    async def _broadcast(self, event: WsEvent) -> None:
        """Broadcast a typed equalizer event via state machine (WebSocket)."""
        if self.state_machine:
            await self.state_machine.broadcast(event)

    # === Cleanup ===

    async def cleanup(self) -> None:
        """Clean up resources"""
        self.logger.info("Cleaning up CamillaDSP service...")

        # Flush any pending debounced persist before shutdown, then drain the
        # task set that owns it (and anything else spawned through _bg).
        if self._persist_debounce_task and not self._persist_debounce_task.done():
            await self._cancel_debounced_persist()
            await self._persist_state_async()
        await self._bg.cancel_all()

        # Stop the connection loop
        self._running = False
        if self._reconnect_task and not self._reconnect_task.done():
            self._reconnect_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reconnect_task

        # Disconnect from daemon
        await self.disconnect()

        self.logger.info("CamillaDSP service cleanup complete")
