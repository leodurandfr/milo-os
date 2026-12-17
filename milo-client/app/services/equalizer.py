"""
CamillaDSP service for Milo Client.

Controls local CamillaDSP daemon via WebSocket for:
- Parametric EQ (filters)
- Compressor
- Loudness compensation
- Volume/mute control
- Crossover filters (highpass/lowpass)
"""
import asyncio
import functools
import logging
import time
from pathlib import Path
import yaml
from typing import Dict, Any, Optional, List, Tuple

from atomic_file import write_atomic
from services.camilladsp_client import CamillaDspClient
from services.camilladsp_update import CAMILLADSP_SERVICE
from services.rate_adjust_watch import StuckRateAdjust

# Constants
CAMILLADSP_HOST = "127.0.0.1"
CAMILLADSP_PORT = 1234
CONFIG_FILE = "/var/lib/milo-client/camilladsp/config.yml"
# The config this release ships, in the milo-client/ tree this module was loaded
# from (a push swaps configs/ in beside app/), never in the server's own tree.
SHIPPED_CONFIG_FILE = str(
    Path(__file__).resolve().parents[2] / "configs" / "camilladsp" / "config.yml"
)
# The sections of the live config that belong to the release rather than to the
# room: the rest (filters, processors, pipeline) is the EQ the server pushed.
SHIPPED_SECTIONS = ("devices", "mixers")
RECONNECT_DELAY = 5.0
MAX_RECONNECT_DELAY = 30.0
# A connect nothing listened to: at startup the daemon is ~0.2 s away, since
# its unit is ordered After= this one and starts only at our READY=1.
REFUSED_RETRY_DELAY = 0.5
# Biquad types that take no `gain`: CamillaDSP refuses the whole config when one
# carries it ("unknown field `gain`, expected `freq` or `q`").
PASS_TYPES = ("Lowpass", "Highpass")

# What the main fader holds the moment CamillaDSP starts, set by `--gain` in
# milo-client-camilladsp.service. Mirrored here because a systemd unit and a
# Python module cannot share a declaration: the unit is the authority — it is
# what actually configures the daemon — and this is where the volume cache
# starts, which the connection loop pushes on every connect, the first one
# included. backend/tests/architecture/test_camilladsp_startup_floor.py fails
# the moment the two disagree, in either direction, and also the moment either
# one rises above the backend's MIN_VOLUME_DB — a floor is only a floor while
# it stays at the bottom.
STARTUP_GAIN_DB = -80.0

# A room is silent when no channel of what it captured peaked above
# SILENCE_DBFS over the last SILENCE_WINDOW_S. CamillaDSP reads digital silence
# as -1000 dB, and music peaks far above -80 dB in any ten seconds; the window
# outlasts a gap between two tracks, and fits in the 1024 chunks of history
# CamillaDSP keeps (21 s at the shipped 1024 frames, 48 kHz).
SILENCE_DBFS = -80.0
SILENCE_WINDOW_S = 10.0

# The window each level reading covers. CamillaDSP plays in bursts here (snapcast
# and the Loopback feed it unevenly): measured 2026-11-27, a 0.1 s window often
# held no chunk at all and answered [], 0.15 s always held one. The server
# samples at 10 Hz, so consecutive readings overlap a little, which the meter
# reads as a short hold.
METER_WINDOW_S = 0.2


def serialised_config_write(method):
    """Hold the config lock for a whole read-modify-write.

    Every setter below reads the live config, mutates its own corner of it and
    writes the whole document back, so two of them running at once lose one
    mutation silently — reachable because the server pushes a record from a
    background task (the reconnection sync) while a targeted write from the UI
    can land at the same moment. Decorated methods must never call each other:
    the lock is not reentrant.
    """
    @functools.wraps(method)
    async def wrapper(self, *args, **kwargs):
        async with self._config_lock:
            return await method(self, *args, **kwargs)
    return wrapper


def _without_nulls(value):
    """`value` with every null-valued key dropped, at any depth."""
    if isinstance(value, dict):
        return {k: _without_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_without_nulls(v) for v in value]
    return value


class EqualizerService:
    """
    CamillaDSP control service.

    Manages connection to local CamillaDSP daemon and provides methods for:
    - EQ filter configuration
    - Compressor settings
    - Loudness compensation
    - Level trim (speaker balance)
    - Volume/mute control
    - Crossover filters
    """

    def __init__(self, host: str = None, port: int = None, config_file: str = None,
                 shipped_config_file: str = None):
        self.logger = logging.getLogger(f"{__name__}.EqualizerService")
        self.host = host or CAMILLADSP_HOST
        self.port = port or CAMILLADSP_PORT
        self.config_file = config_file or CONFIG_FILE
        self.shipped_config_file = shipped_config_file or SHIPPED_CONFIG_FILE
        self._shipped_refused = False

        self._client = None
        self._connected = False
        self._reconnect_lock = asyncio.Lock()
        self._config_lock = asyncio.Lock()
        self._reconnect_task: Optional[asyncio.Task] = None
        self._running = True
        self._last_connect_refused = False
        self._first_attempt = True
        self._stuck_rate_adjust = StuckRateAdjust()
        self._clock = time.monotonic
        self._rate_adjust_unreadable = False
        # The CamillaDSP update, which stops and starts the same unit: the
        # watchdog stands aside while it runs. Set by main.py.
        self.camilladsp_update = None

        # Cached state
        self._filters: List[Dict[str, Any]] = []
        self._compressor = {
            "enabled": False,
            "threshold": -20.0,
            "ratio": 4.0,
            "attack": 10.0,
            "release": 100.0,
            "makeup_gain": 0.0
        }
        self._loudness = {
            "enabled": False,
            "high_boost": 5.0,
            "low_boost": 8.0,
            "reference_level": None,  # sent by the server with every loudness push
        }
        self._gain_db: float = 0.0
        self._headroom_db: float = 0.0
        self._volume = {"main": STARTUP_GAIN_DB, "mute": True}  # Matches CamillaDSP's -m + --gain start
        self._mono: bool = False
        self._equalizer_enabled = True

    @property
    def connected(self) -> bool:
        """Returns whether CamillaDSP is connected."""
        return self._connected

    @property
    def compressor(self) -> Dict[str, Any]:
        """Returns compressor state."""
        return self._compressor

    @property
    def loudness(self) -> Dict[str, Any]:
        """Returns loudness state."""
        return self._loudness

    @property
    def mono(self) -> bool:
        """Returns mono state."""
        return self._mono

    @property
    def gain_db(self) -> float:
        """Level trim in dB (a fixed Gain stage, never the volume fader)."""
        return self._gain_db

    @property
    def volume_state(self) -> Dict[str, Any]:
        """Returns volume state."""
        return self._volume

    async def _connect_once(self) -> bool:
        """Single connection attempt, guarded by lock to prevent concurrent connects.

        `_connection_loop` is the only caller, and it is what makes a connection
        usable: it follows a successful attempt with `_restore_after_reconnect()`
        and `_load_state_from_config()`, in that order, outside this lock. A
        second caller would hand out a connection to a daemon still sitting at
        its `--gain` floor — which is the whole of the 2026-09-20 incident.
        A refusal — nothing listening on the port — is told apart from every
        other failure in `_last_connect_refused`, which picks the loop's delay.
        """
        async with self._reconnect_lock:
            self._last_connect_refused = False
            if self._connected:
                return True

            first_attempt, self._first_attempt = self._first_attempt, False
            try:
                # The client this one replaces may still be holding an open
                # socket: a command the daemon *refused* clears _connected the
                # same way a dead one does, and releasing the reference does not
                # close it — the client's read and ping tasks hold it alive.
                # Left behind it would ping the local daemon every 20 s for ever.
                await self._drop_client()
                self._client = CamillaDspClient(self.host, self.port, timeout=RECONNECT_DELAY)
                await self._client.connect()
                self._connected = True
                self.logger.info(f"Connected to CamillaDSP at {self.host}:{self.port}")
                return True
            except ConnectionRefusedError as e:
                self._last_connect_refused = True
                # The process's first attempt is refused on every start, so it
                # is no warning; any later refusal is a daemon that went away.
                if first_attempt:
                    self.logger.info(f"CamillaDSP not listening yet at {self.host}:{self.port}")
                else:
                    self.logger.warning(f"Failed to connect to CamillaDSP: {e}")
                self._connected = False
                self._client = None
                return False
            except Exception as e:
                self.logger.warning(f"Failed to connect to CamillaDSP: {e}")
                self._connected = False
                self._client = None
                return False

    def start_connection_loop(self) -> None:
        """Start background connection monitoring task."""
        self._reconnect_task = asyncio.create_task(self._connection_loop())

    async def stop_connection_loop(self) -> None:
        """Stop background connection monitoring and clean up."""
        self._running = False
        if self._reconnect_task:
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except asyncio.CancelledError:
                pass
        if self._client:
            await self._client.disconnect()

    async def _connection_loop(self) -> None:
        """Background reconnection loop with exponential backoff and periodic probe.

        Follows the same pattern as CamillaDSPService._connection_loop() in the
        main backend, with an added periodic probe since the satellite receives
        infrequent commands and needs proactive disconnection detection.
        """
        reconnect_delay = RECONNECT_DELAY
        refused_delay = REFUSED_RETRY_DELAY

        while self._running:
            usable = False
            try:
                connected = await self._connect_once()

                if connected:

                    # Volume and mute first, config second, and the order is
                    # load-bearing twice over. `_connect_once` publishes
                    # `_connected` before either runs, so whatever comes first
                    # is the window in which a command can reach a daemon still
                    # on its `--gain` floor — a `GetConfig` round trip is orders
                    # of magnitude wider than the hop between these two lines.
                    # And `_load_state_from_config` goes through `_exec`, which
                    # no longer reconnects: a failure there clears `_connected`,
                    # so anything after it is skipped. Behind it, that meant the
                    # cached level never reached the daemon and the speaker sat
                    # muted at the floor until the next pass.
                    # A new connection may be a new daemon: its hold starts over.
                    self._stuck_rate_adjust.reset()
                    if await self._restore_after_reconnect():
                        await self._load_state_from_config()
                        # A session that reached the daemon: the backoff has
                        # served its purpose and starts over. A config read
                        # refused after the restore is not one: the load
                        # swallows its own error, and only `_exec` clearing
                        # `_connected` says it failed.
                        usable = self._connected
                        if usable:
                            reconnect_delay = RECONNECT_DELAY
                            refused_delay = REFUSED_RETRY_DELAY

                        # Idle: periodically probe CamillaDSP to detect silent disconnections
                        while self._running and self._connected:
                            await asyncio.sleep(RECONNECT_DELAY)
                            if self._connected:
                                await self._probe_connection()

            except asyncio.CancelledError:
                break
            except Exception as e:
                self.logger.error(f"Connection loop error: {e}")

            # Outside the try, so no path can skip it — but not on every pass.
            # A session that worked and then lost its socket is retried at once,
            # because `_exec` no longer reconnects and every `/equalizer/*` call
            # answers 400 until the loop is back: waiting there would spend the
            # server's sync retries on a daemon that is probably already up.
            # What must back off is the connect-then-fail pass — a restore the
            # daemon refuses, a GetConfigJson timing out under CPU starvation, a
            # config file it cannot read — which otherwise churns a fresh
            # websocket client and its log lines at the pace of the failure for
            # ever, and in a hot loop when the refusal comes back at once.
            # A connect nothing listened to backs off too, but from a shorter
            # step: it is every start's first attempt, made before the daemon's
            # unit is even started, and the room sits muted at its floor for as
            # long as the loop waits.
            if self._running and not usable:
                if self._last_connect_refused:
                    delay = refused_delay
                    refused_delay = min(refused_delay * 1.5, MAX_RECONNECT_DELAY)
                else:
                    delay = reconnect_delay
                    reconnect_delay = min(reconnect_delay * 1.5, MAX_RECONNECT_DELAY)
                self.logger.info(f"Reconnecting to CamillaDSP in {delay:.1f}s...")
                await asyncio.sleep(delay)

    async def _probe_connection(self) -> None:
        """Probe CamillaDSP connection to detect silent disconnections.

        Unlike the main backend (which gets frequent commands from the frontend),
        the satellite may go long periods without any _exec() call. This probe
        ensures _connected stays accurate for the /health endpoint.

        It also reads the rate adjust, the one state the daemon exposes with no
        event to announce it, for `_restart_if_rate_adjust_stuck`, as the
        server's probe does.
        """
        client = self._client
        if client is None:
            self._connected = False
            return
        try:
            state = await client.get_state()
        except Exception as e:
            self.logger.warning(f"CamillaDSP connection lost (detected by probe): {e}")
            self._connected = False
            self._stuck_rate_adjust.reset()
            await self._drop_client()
            return
        # Read apart from the liveness check: a daemon that refuses this one
        # command is still alive, and must not be reconnected every 5 s for it.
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
        which goes away with the move to 5.0. A stop then a start, the two
        verbs the policy grants on this unit, as the CamillaDSP update uses
        them. The daemon starts muted at its floor, and the connection loop
        restores the cached level and the config on disk, as after any restart.
        """
        if self._update_running():
            self._stuck_rate_adjust.reset()
            return
        if not self._stuck_rate_adjust.observe(rate_adjust, state == "Running", self._clock()):
            return
        self.logger.warning(
            "CamillaDSP rate adjust stuck at %.5f (a CamillaDSP 4.x defect, gone in 5.0): "
            "restarting %s, or underruns go on until it restarts", rate_adjust, CAMILLADSP_SERVICE,
        )
        # A failed stop still goes on to the start, and the start is tried
        # again: a daemon left stopped is a silent room, and no reading comes
        # from it to try anew.
        await self._systemctl("stop")
        for _ in range(3):
            if self._update_running():
                return
            if await self._systemctl("start"):
                return
        self._stuck_rate_adjust.forget_restart()

    def _update_running(self) -> bool:
        return self.camilladsp_update is not None and self.camilladsp_update.update_in_progress

    async def _systemctl(self, action: str) -> bool:
        try:
            proc = await asyncio.create_subprocess_exec(
                "sudo", "-n", "systemctl", action, CAMILLADSP_SERVICE,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await proc.communicate()
        except OSError as e:
            self.logger.error("systemctl %s %s failed: %s", action, CAMILLADSP_SERVICE, e)
            return False
        if proc.returncode != 0:
            self.logger.error(
                "systemctl %s %s failed: %s",
                action, CAMILLADSP_SERVICE, stderr.decode(errors="replace").strip(),
            )
            return False
        return True

    async def _restore_after_reconnect(self) -> bool:
        """Restore volume/mute from cache after CamillaDSP reconnection, reporting.

        The loop needs the outcome, not just the attempt: a connection whose
        restore failed is not a usable one, and treating it as one is what let
        a refusing daemon churn a fresh client every backoff for ever.

        CamillaDSP starts muted (-m flag). DSP effects (EQ, compressor, loudness,
        crossover) are already restored from the config file on disk. Only volume
        and mute are runtime-only parameters that need explicit restoration.
        """
        try:
            # Each value is read just before its own command, never both up
            # front: a set_mute that lands during the SetVolume round trip has
            # already written the cache, and a mute read before it would be
            # sent after the server's and undo it.
            volume = self._volume["main"]
            await self._exec(lambda c: c.set_volume(volume))
            mute = self._volume["mute"]
            await self._exec(lambda c: c.set_mute(mute))
            self.logger.info(
                f"Restored volume after reconnect: {volume:.1f} dB, mute={mute}"
            )
            return True
        except Exception as e:
            self.logger.error(f"Error restoring volume after reconnect: {e}")
            return False

    async def _drop_client(self) -> None:
        """Let go of the client, closing the socket it may still be holding.

        Awaited rather than spawned: both callers are the connection loop or a
        reconnect, neither of which is on a request's critical path, and the
        satellite has no task set to hand it to.
        """
        stale, self._client = self._client, None
        if stale is not None:
            await stale.disconnect()

    async def _exec(self, call):
        """Await one daemon call, marking the service disconnected on failure.

        It never opens a connection. `_connection_loop` owns every attempt, the
        first one included, because a connection is only usable once the cached
        volume and mute have been pushed over the floor CamillaDSP starts at
        (`-m` and `--gain=STARTUP_GAIN_DB`), and the loop is the only thing that
        does that.

        Measured on the fleet, 2026-09-20 01:43:23: an app update restarted the
        daemon, the loop was asleep in its 5 s backoff, and the server's
        `PUT /equalizer/mute` opened the connection here and applied
        `set_mute(False)` to a bare 0 dB fader — 3 s of full-scale music in a
        room set to -52.8 dB. A refusal costs nothing here: `set_volume` and
        `set_mute` write the cache before calling, so the loop replays them in
        the right order, and the server retries the sync six times at 3 s.

        Mirror of `CamillaDSPService._run` in the backend. `call` is handed the
        live client rather than closing over one, because a reconnect builds a
        new one.
        """
        if not self._connected or self._client is None:
            raise ConnectionError("Not connected to CamillaDSP")
        try:
            return await call(self._client)
        except Exception:
            self.logger.warning("CamillaDSP command failed, marking disconnected")
            self._connected = False
            raise

    async def _load_state_from_config(self):
        """Load compressor/loudness/trim state from current CamillaDSP config.

        Under the config lock, like the setters: it rewrites the caches they
        build their config from, so a setter that wrote its cache during the
        GetConfigJson round trip would send the reloaded state instead — the
        compressor or loudness dropped, the trim not sent at all — and answer
        success. Never call it from a setter: the lock is not reentrant.
        """
        async with self._config_lock:
            try:
                config = await self._get_config()
                if not config:
                    return

                await self._adopt_shipped_sections(config)

                # A section the YAML leaves out comes back as null, not absent: the
                # shipped config has no `processors`, which CamillaDSP returns as None.
                processors = config.get("processors") or {}
                filters = config.get("filters") or {}
                pipeline = config.get("pipeline") or []

                # Check for compressor in processors
                if "compressor" in processors:
                    proc = processors["compressor"]
                    params = proc.get("parameters", {})
                    self._compressor = {
                        "enabled": True,
                        "threshold": params.get("threshold", -20.0),
                        "ratio": params.get("factor", 4.0),
                        "attack": params.get("attack", 0.01) * 1000,  # Convert to ms
                        "release": params.get("release", 0.1) * 1000,
                        "makeup_gain": params.get("makeup_gain", 0.0)
                    }
                    self.logger.info("Loaded compressor state from config")
                else:
                    self._compressor["enabled"] = False

                # The native Loudness filter (absent filter == loudness off)
                loudness = filters.get("loudness")
                if loudness and loudness.get("type") == "Loudness":
                    params = loudness.get("parameters", {})
                    self._loudness["enabled"] = True
                    self._loudness["low_boost"] = params.get("low_boost", self._loudness["low_boost"])
                    self._loudness["high_boost"] = params.get("high_boost", self._loudness["high_boost"])
                    self._loudness["reference_level"] = params.get("reference_level")
                    self.logger.info("Loaded loudness state from config")
                else:
                    self._loudness["enabled"] = False

                # The EQ headroom (absent filter == none)
                headroom = filters.get("headroom", {})
                self._headroom_db = headroom.get("parameters", {}).get("gain", 0.0)

                # Check for the level trim (absent filter == no trim)
                if "gain_trim" in filters:
                    self._gain_db = filters["gain_trim"].get("parameters", {}).get("gain", 0.0)
                    self.logger.info(f"Loaded level trim from config: {self._gain_db:+.1f} dB")
                else:
                    self._gain_db = 0.0

                # Check for mono mixer (pipeline's Mixer step name)
                for step in pipeline:
                    if step.get("type") == "Mixer":
                        self._mono = step.get("name") == "mono"
                        if self._mono:
                            self.logger.info("Loaded mono state from config")
                        break

                # Derive master equalizer-enabled state from the persisted pipeline.
                # set_equalizer_enabled() bypasses by removing eq_band_* from the pipeline
                # while keeping their definitions, so "bands defined but none piped" means
                # effects are bypassed. This makes the bypass state survive a restart.
                eq_band_defs = [n for n in filters if n.startswith("eq_band_")]
                if eq_band_defs:
                    piped = set()
                    for step in pipeline:
                        if step.get("type") == "Filter":
                            piped.update(step.get("names", []))
                    self._equalizer_enabled = any(name in piped for name in eq_band_defs)

            except Exception as e:
                self.logger.warning(f"Could not load state from config: {e}")

    async def _adopt_shipped_sections(self, config: Dict[str, Any]) -> None:
        """Replace the live `devices` and `mixers` with the shipped ones if they differ.

        The live config.yml is copied from the shipped one once, at first boot,
        and rewritten by every EQ change after that, so this is the only path
        by which a release's correction to those sections (a silence timeout, a
        Loopback slot, the mono mixer) reaches a unit already in service.

        Compared with unset keys dropped: GetConfigJson hands back every
        optional key, the unset ones as null, and a reload of the devices cuts
        the sound — once per release is the price, once per connect is not.
        New devices make the daemon reopen both ends, so the cached level is
        sent again behind them: a room's fader never rests on the daemon
        keeping it across that.

        A refusal is tried once per process: `_exec` drops the link on it, and
        retrying at every reconnect would keep the satellite out of reach of
        the server for as long as the release it runs.
        """
        if self._shipped_refused:
            return
        try:
            shipped = await asyncio.get_running_loop().run_in_executor(
                None, self._read_shipped_config
            )
        except (OSError, yaml.YAMLError, ValueError) as e:
            self.logger.error(
                f"Shipped CamillaDSP config {self.shipped_config_file} unreadable, "
                f"live devices and mixers kept: {e}"
            )
            return

        stale = [
            name for name in SHIPPED_SECTIONS
            if _without_nulls(config.get(name)) != _without_nulls(shipped[name])
        ]
        if not stale:
            return

        sections = " and ".join(stale)
        for name in SHIPPED_SECTIONS:
            config[name] = shipped[name]
        try:
            await self._exec(lambda c: c.set_config(config))
        except Exception as e:
            self._shipped_refused = True
            self.logger.error(
                f"CamillaDSP refused the shipped {sections}, kept the live ones "
                f"until the app restarts: {e}"
            )
            return
        await self._restore_after_reconnect()
        try:
            await self._save_config_to_file(config)
        except OSError as e:
            self.logger.error(f"Applied the shipped {sections} but could not persist them: {e}")
            return
        self.logger.info(f"Applied the shipped {sections}")

    def _read_shipped_config(self) -> Dict[str, Any]:
        with open(self.shipped_config_file) as f:
            shipped = yaml.safe_load(f)
        missing = [name for name in SHIPPED_SECTIONS if not (shipped or {}).get(name)]
        if missing:
            raise ValueError(f"no {', '.join(missing)} section")
        return shipped

    async def get_status(self) -> Dict[str, Any]:
        """Get equalizer status."""
        try:
            state = await self._exec(lambda c: c.get_state())
            state_str = str(state).lower()

            return {
                "available": True,
                "state": state_str,
                "filters": await self.get_filters(),
                "compressor": self._compressor,
                "loudness": self._loudness,
                "mono": self._mono,
                "equalizer_enabled": self._equalizer_enabled
            }
        except Exception as e:
            self.logger.error(f"Error getting equalizer status: {e}")
            return {"available": False, "error": str(e)}

    async def _read_config(self) -> Tuple[Optional[Dict[str, Any]], bool]:
        """The CamillaDSP config, and whether it is the one the daemon runs.

        A daemon with no config loaded answers GetConfigJson with null; its
        config file is read instead, which the daemon does not run.
        """
        config = await self._exec(lambda c: c.get_config())
        if config is not None:
            return config, True
        config_path = await self._exec(lambda c: c.get_config_file_path())
        if config_path:
            return await self._exec(lambda c: c.read_config_file(config_path)), False
        return None, False

    async def _get_config(self) -> Optional[Dict[str, Any]]:
        """Get CamillaDSP config."""
        config, _ = await self._read_config()
        return config

    async def _config_to_edit(self) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """A setter's starting point: the config to mutate, and what the daemon
        runs as `_apply_config` compares it — None when it runs none, so the
        config is always sent."""
        config, running = await self._read_config()
        return config, (_without_nulls(config) if running and config else None)

    async def _apply_config(self, config: Dict[str, Any], running: Optional[Dict[str, Any]]) -> bool:
        """Apply config to CamillaDSP, then persist it. True if the daemon took a new one.

        The one rule every setter shares: neither the daemon nor the SD card is
        sent what it already holds. The server re-sends the whole record on
        every admission, through eight setters, and a config the daemon gets
        again is still a reload of its pipeline. `running` is what the setter
        read before it mutated anything (`_config_to_edit`), compared as the
        daemon reads it: GetConfigJson hands every unset optional key back as
        null (a filter's or a pipeline step's `description`, a step's
        `bypassed`, a Gain stage's `scale`), which a setter never writes, so a
        plain `==` reads every filter as changed. The file has the same rule
        (`_save_config_to_file`) and is checked even when the daemon is left
        alone: a save that failed after the daemon took the config is put
        right by the server's next push of it, which the daemon reads as no
        change.

        set_active first — the audible effect must not wait on the disk — and the
        persist leg raises rather than reporting success: a satellite that
        answered 200 with nothing written comes back on its old EQ at the next
        reboot, and only a second physical unit shows it.
        """
        changed = running is None or _without_nulls(config) != running
        if changed:
            await self._exec(lambda c: c.set_config(config))
        await self._save_config_to_file(config)
        return changed

    async def _save_config_to_file(self, config: Dict[str, Any]) -> None:
        """Persist config to disk atomically. Raises if it did not land.

        Atomically, because the recovery path re-reads this same file
        (_get_config falls back to read_and_parse_file): a config.yml a power
        cut truncated would keep the room silent until someone deleted it.

        A config the file already holds is not written again (the rule
        `_apply_config` states), compared as the daemon reads it, never as
        text: GetConfigJson hands every number back as a float and every unset
        key as null, while a setter writes what the server sent (a band's
        `freq: 31`, a Gain stage with no `scale`), so one config spelled both
        ways cost a save at each leg that crossed between them — three per
        admission on Canapé, two on Bureau, measured 2026-11-07.
        """
        loop = asyncio.get_running_loop()
        held = await loop.run_in_executor(None, self._read_if_present, self.config_file)
        if held is not None and _without_nulls(held) == _without_nulls(config):
            return
        config_yaml = yaml.dump(config, default_flow_style=False, allow_unicode=True)
        await loop.run_in_executor(None, write_atomic, self.config_file, config_yaml)
        self.logger.info("Config saved to disk")

    @staticmethod
    def _read_if_present(path: str) -> Optional[Any]:
        """The file's document, or None when it cannot be read — then the write repairs it."""
        try:
            with open(path) as f:
                return yaml.safe_load(f)
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            return None

    async def get_filters(self) -> List[Dict[str, Any]]:
        """Get current EQ filter configuration."""
        if not self._connected:
            return self._filters

        try:
            config = await self._get_config()
            if config and "filters" in config:
                # A band is enabled iff it is referenced in a Filter pipeline step
                # (per-band disable / master bypass both work by un-piping the band).
                piped = set()
                for step in config.get("pipeline", []):
                    if step.get("type") == "Filter":
                        piped.update(step.get("names", []))
                self._filters = []
                for name, filter_data in config["filters"].items():
                    if not name.startswith("eq_band_"):
                        continue
                    params = filter_data.get("parameters", {})
                    self._filters.append({
                        "id": name,
                        "type": params.get("type", "Peaking"),
                        "freq": params.get("freq", 1000),
                        "gain": params.get("gain", 0),
                        "q": params.get("q", 1.0),
                        "enabled": name in piped
                    })
                self._filters.sort(key=lambda f: f["id"])
            return self._filters
        except Exception as e:
            self.logger.error(f"Error getting filters: {e}")
            return self._filters

    @serialised_config_write
    async def set_filter(self, filter_id: str, gain: float,
                         freq: float = None, q: float = None,
                         filter_type: str = None, headroom_db: float = None) -> bool:
        """Update a filter band's tuning, and the headroom the whole curve needs.

        Mutates the Biquad parameters only — the band's presence in the pipeline
        is owned by set_equalizer_enabled(), so editing a band never un-bypasses
        a bypassed client. Mirrors the server's CamillaDSPService.set_filter().
        The headroom is computed by the server from every band and sent with
        each one; None leaves it as it is.
        """
        try:
            config, running = await self._config_to_edit()
            if not config:
                return False

            if "filters" not in config or filter_id not in config["filters"]:
                return False

            params = config["filters"][filter_id]["parameters"]
            params["gain"] = gain
            if freq is not None:
                params["freq"] = freq
            if q is not None:
                params["q"] = q
            if filter_type is not None:
                params["type"] = filter_type
            if params.get("type") in PASS_TYPES:
                params.pop("gain", None)
            if headroom_db is not None:
                self._config_apply_headroom(config, headroom_db, self._equalizer_enabled)

            await self._apply_config(config, running)
            if headroom_db is not None:
                self._headroom_db = headroom_db
            return True
        except Exception as e:
            self.logger.error(f"Error setting filter {filter_id}: {e}")
            return False

    @serialised_config_write
    async def set_filters_batch(self, filters: List[dict], headroom_db: float = None) -> bool:
        """
        Update multiple filters in one operation with a single disk save.

        Applies the same tuning keys as set_filter(), so a whole-record push and
        a single-band push cannot leave the client in different states. A band
        the config does not define is skipped, never created.

        Args:
            filters: List of filter dicts with keys: id, gain, freq (optional),
                q (optional), filter_type (optional)
        """
        try:
            config, running = await self._config_to_edit()
            if not config or "filters" not in config:
                return False

            for f in filters:
                filter_id = f.get("id")
                if filter_id and filter_id in config["filters"]:
                    params = config["filters"][filter_id]["parameters"]
                    if "gain" in f:
                        params["gain"] = f["gain"]
                    if "freq" in f:
                        params["freq"] = f["freq"]
                    if "q" in f:
                        params["q"] = f["q"]
                    if f.get("filter_type") is not None:
                        params["type"] = f["filter_type"]
                    if params.get("type") in PASS_TYPES:
                        params.pop("gain", None)
            if headroom_db is not None:
                self._config_apply_headroom(config, headroom_db, self._equalizer_enabled)

            await self._apply_config(config, running)
            if headroom_db is not None:
                self._headroom_db = headroom_db
            return True
        except Exception as e:
            self.logger.error(f"Error in batch filter update: {e}")
            return False

    @serialised_config_write
    async def set_compressor(self, enabled: bool = None, threshold: float = None,
                             ratio: float = None, attack: float = None,
                             release: float = None, makeup_gain: float = None) -> bool:
        """Update compressor settings."""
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

        try:
            config, running = await self._config_to_edit()
            if not config:
                return False

            if not config.get("processors"):
                config["processors"] = {}

            self._remove_processor_from_pipeline(config, "compressor")
            if self._compressor["enabled"]:
                config["processors"]["compressor"] = {
                    "type": "Compressor",
                    "parameters": {
                        "channels": 2,
                        "threshold": self._compressor["threshold"],
                        "factor": self._compressor["ratio"],
                        "attack": self._compressor["attack"] / 1000.0,
                        "release": self._compressor["release"] / 1000.0,
                        "makeup_gain": self._compressor["makeup_gain"]
                    }
                }
                # Piped only while the EQ is, like the loudness and the headroom.
                if self._equalizer_enabled:
                    self._add_processor_to_pipeline(config, "compressor")
            else:
                if "compressor" in config.get("processors", {}):
                    del config["processors"]["compressor"]

            await self._apply_config(config, running)
            return True
        except Exception as e:
            self.logger.error(f"Error setting compressor: {e}")
            return False

    @serialised_config_write
    async def set_loudness(self, enabled: bool = None,
                           high_boost: float = None, low_boost: float = None,
                           reference_level: float = None) -> bool:
        """Update loudness settings: CamillaDSP's native Loudness filter, on the
        main fader, flat from `reference_level` up and full 20 dB below it."""
        if reference_level is not None:
            self._loudness["reference_level"] = reference_level
        if enabled and self._loudness.get("reference_level") is None:
            # The reference is the server's to give. Answering success without
            # a filter would show loudness on while nothing plays it.
            self.logger.error("Loudness refused: no reference_level has been sent")
            return False
        if enabled is not None:
            self._loudness["enabled"] = enabled
        if high_boost is not None:
            self._loudness["high_boost"] = high_boost
        if low_boost is not None:
            self._loudness["low_boost"] = low_boost

        try:
            config, running = await self._config_to_edit()
            if not config:
                return False

            if "filters" not in config:
                config["filters"] = {}

            self._remove_filter_from_pipeline(config, "loudness")
            if self._loudness["enabled"]:
                config["filters"]["loudness"] = {
                    "type": "Loudness",
                    "parameters": {
                        "fader": "Main",
                        "reference_level": self._loudness["reference_level"],
                        "high_boost": self._loudness["high_boost"],
                        "low_boost": self._loudness["low_boost"],
                        "attenuate_mid": False,
                    }
                }
                # Piped only while the EQ is: a loudness edit made during a
                # bypass must not make the loudness audible on its own.
                if self._equalizer_enabled:
                    self._add_filter_to_pipeline(config, "loudness")
            else:
                config["filters"].pop("loudness", None)

            await self._apply_config(config, running)
            return True
        except Exception as e:
            self.logger.error(f"Error setting loudness: {e}")
            return False

    @serialised_config_write
    async def set_mono(self, enabled: bool) -> bool:
        """Switch between stereo passthrough and mono summing in CamillaDSP."""
        self._mono = enabled
        try:
            config, running = await self._config_to_edit()
            if not config:
                return False

            # Swap the pipeline's Mixer step name
            target_name = "mono" if enabled else "stereo"
            for step in config.get("pipeline", []):
                if step.get("type") == "Mixer":
                    step["name"] = target_name
                    break

            if await self._apply_config(config, running):
                self.logger.info(f"Mono {'enabled' if enabled else 'disabled'}")
            return True
        except Exception as e:
            self.logger.error(f"Error setting mono: {e}")
            return False

    @serialised_config_write
    async def set_gain(self, gain_db: float) -> bool:
        """Set the level trim — a fixed Gain stage on both channels, in dB.

        This is a calibration, not an effect: it compensates this speaker's
        sensitivity against the rest of the system so every client can sit at
        the same volume. Two consequences it must keep.

        It is deliberately NOT named eq_band_* / loudness_* / compressor, which
        is what keeps `set_equalizer_enabled` from stripping it: a master bypass
        that unbalanced the room would be a bug, not a bypass.

        And it is not the volume fader, which keeps its own full range — that
        separation is the whole point, since a shared level change can then move
        every client without one of them reaching a limit before the others.

        A trim only cuts: a stage above unity is gain the headroom reserve never
        covers. A positive value, which an older server can still send, applies
        as 0 — and a trim of 0 removes the filter entirely rather than writing a
        0 dB one, so the config of an untrimmed speaker is the config it always had.
        """
        self._gain_db = max(-12.0, min(0.0, gain_db))

        try:
            config, running = await self._config_to_edit()
            if not config:
                return False

            if "filters" not in config:
                config["filters"] = {}

            if self._gain_db != 0.0:
                config["filters"]["gain_trim"] = {
                    "type": "Gain",
                    "parameters": {"gain": self._gain_db, "inverted": False, "mute": False}
                }
                self._add_filter_to_pipeline(config, "gain_trim")
            else:
                if "gain_trim" in config.get("filters", {}):
                    del config["filters"]["gain_trim"]
                self._remove_filter_from_pipeline(config, "gain_trim")

            if await self._apply_config(config, running):
                self.logger.info(f"Level trim set to {self._gain_db:+.1f} dB")
            return True
        except Exception as e:
            self.logger.error(f"Error setting gain: {e}")
            return False

    async def room_is_silent(self) -> Optional[bool]:
        """Whether nothing has reached this speaker for SILENCE_WINDOW_S, which
        is what lets an app update reboot it (app_update.py). None when
        CamillaDSP cannot say: the caller then never reboots.

        The capture, not the playback: a room muted or turned down still has
        the music on its way, and whoever turns it back up expects it there,
        not a speaker gone for a minute.
        """
        try:
            peaks = await self._exec(lambda c: c.get_capture_peak_since(SILENCE_WINDOW_S))
        except Exception as e:
            self.logger.warning(f"Could not read the capture level: {e}")
            return None
        if not isinstance(peaks, list) or not peaks:
            # No chunk captured in the window: a stalled capture, not a silence.
            return None
        try:
            return all(float(peak) < SILENCE_DBFS for peak in peaks)
        except (TypeError, ValueError):
            self.logger.warning(f"CamillaDSP answered the capture level with {peaks!r}")
            return None

    async def get_levels(self) -> Dict[str, Any]:
        """What the server's LevelsMonitor reads: the playback peak
        (`output_peak`, what reaches the DAC) and the same peak before the
        fader (`signal_peak`), the one the meter draws — the fader is the
        pipeline's last stage, as on the server."""
        try:
            playback = await self._exec(lambda c: c.get_playback_peak_since(METER_WINDOW_S))
            fader_db = await self._exec(lambda c: c.get_volume())
            return {
                "available": True,
                "output_peak": playback,
                "signal_peak": [peak - fader_db for peak in playback],
            }
        except Exception as e:
            self.logger.debug(f"Error getting levels: {e}")
            return {"available": False}

    async def set_volume(self, volume: float) -> bool:
        """Set equalizer volume in dB."""
        self._volume["main"] = max(-80, min(0, volume))

        try:
            await self._exec(lambda c: c.set_volume(self._volume["main"]))
            self.logger.debug(f"Volume set to {self._volume['main']:.1f} dB")
            return True
        except Exception as e:
            self.logger.error(f"Error setting volume: {e}")
            return False

    async def set_mute(self, muted: bool) -> bool:
        """Set equalizer mute state."""
        self._volume["mute"] = muted

        try:
            await self._exec(lambda c: c.set_mute(muted))
            self.logger.info(f"Mute set to {muted}")
            return True
        except Exception as e:
            self.logger.error(f"Error setting mute: {e}")
            return False

    @serialised_config_write
    async def set_crossover(self, enabled: bool, frequency: float, q: float) -> bool:
        """The highpass of a speaker in a zone with a subwoofer: the bass below
        `frequency` goes to the sub, not to this speaker."""
        return await self._set_pass_filter("crossover_highpass", "Highpass", enabled, frequency, q)

    @serialised_config_write
    async def set_lowpass(self, enabled: bool, frequency: float, q: float) -> bool:
        """The lowpass of a subwoofer: only the bass below `frequency` reaches it."""
        return await self._set_pass_filter("crossover_lowpass", "Lowpass", enabled, frequency, q)

    async def _set_pass_filter(self, name: str, kind: str, enabled: bool,
                               frequency: float, q: float) -> bool:
        """Define and pipe the Biquad `name` of type `kind` (Highpass or Lowpass)
        on every channel, or take it out of the config, mirroring the server's
        CamillaDSPService._set_passband_filter. Outside the master bypass: the
        crossover splits the room's sound, it is not an effect. The frequency
        and Q are the server's (crossover.py), sent with every push, disable
        included. Called with the config lock held, by the two setters above.
        """
        try:
            config, running = await self._config_to_edit()
            if not config:
                return False

            if "filters" not in config:
                config["filters"] = {}

            if enabled:
                config["filters"][name] = {
                    "type": "Biquad",
                    "parameters": {"type": kind, "freq": frequency, "q": q},
                }
                self._add_filter_to_pipeline(config, name)
            else:
                config["filters"].pop(name, None)
                self._remove_filter_from_pipeline(config, name)

            if await self._apply_config(config, running):
                if enabled:
                    self.logger.info(f"{kind} filter {name} enabled at {frequency} Hz (Q={q})")
                else:
                    self.logger.info(f"{kind} filter {name} disabled")
            return True

        except Exception as e:
            self.logger.error(f"Error setting {name}: {e}")
            return False

    def _config_apply_headroom(self, config: Dict, headroom_db: float, enabled: bool) -> None:
        """Keep the EQ curve's peak at 0 dB with a Gain stage at the head of the chain.

        Defined whenever it attenuates — in the file too, so a satellite that
        restarts bypassed finds it when the EQ comes back — and piped only while
        the master toggle is on; first in each channel's filters. Mirrors the
        server's CamillaDSPService._config_apply_headroom.
        """
        self._remove_filter_from_pipeline(config, "headroom")
        if headroom_db < 0:
            config.setdefault("filters", {})["headroom"] = {
                "type": "Gain",
                "parameters": {"gain": headroom_db, "inverted": False, "mute": False},
            }
            if enabled:
                self._add_filter_to_pipeline(config, "headroom", head=True)
        else:
            config.get("filters", {}).pop("headroom", None)

    def _add_filter_to_pipeline(self, config: Dict, filter_name: str,
                                channels: List[int] = None, head: bool = False) -> None:
        """Add a filter to each channel's first Filter step, last — or first with `head`."""
        if "pipeline" not in config:
            config["pipeline"] = []

        if channels is None:
            channels = [0, 1]

        for channel in channels:
            for step in config["pipeline"]:
                if step.get("type") == "Filter" and channel in step.get("channels", []):
                    if filter_name not in step.get("names", []):
                        step["names"].insert(0 if head else len(step["names"]), filter_name)
                    break  # Continue to next channel, not return

    def _remove_filter_from_pipeline(self, config: Dict, filter_name: str) -> None:
        """Remove a filter from the pipeline."""
        if "pipeline" not in config:
            return
        for step in config["pipeline"]:
            if step.get("type") == "Filter" and "names" in step:
                if filter_name in step["names"]:
                    step["names"].remove(filter_name)

    def _add_processor_to_pipeline(self, config: Dict, processor_name: str) -> None:
        """Add a processor to the pipeline."""
        if "pipeline" not in config:
            config["pipeline"] = []
        for step in config["pipeline"]:
            if step.get("type") == "Processor" and step.get("name") == processor_name:
                return
        config["pipeline"].append({"type": "Processor", "name": processor_name})

    def _remove_processor_from_pipeline(self, config: Dict, processor_name: str) -> None:
        """Remove a processor from the pipeline."""
        if "pipeline" not in config:
            return
        config["pipeline"] = [
            step for step in config["pipeline"]
            if not (step.get("type") == "Processor" and step.get("name") == processor_name)
        ]

    @serialised_config_write
    async def set_equalizer_enabled(self, enabled: bool) -> bool:
        """
        Master toggle for equalizer effects (EQ bands + compressor + loudness).

        Pipeline-only bypass, mirroring the main backend's bypass_effects/
        restore_effects (backend/core/equalizer/service.py): the effect
        *definitions* in config["filters"]/["processors"] are never touched —
        only their pipeline references are removed (disable) or re-added
        (enable). This keeps the exact tuning so restore is lossless, lets the
        bypass state survive a restart (derived from the persisted pipeline in
        _load_state_from_config), and leaves volume/mute and crossover_* alone.
        Idempotent: re-applying the current state reloads nothing (`_apply_config`).
        """
        try:
            config, running = await self._config_to_edit()
            if not config:
                return False

            eq_bands = [n for n in config.get("filters", {}) if n.startswith("eq_band_")]

            if enabled:
                for name in eq_bands:
                    self._add_filter_to_pipeline(config, name)
                # Compressor/loudness only return to the pipeline if individually on,
                # preserving the user's per-effect choice across a master toggle.
                if self._compressor["enabled"]:
                    self._add_processor_to_pipeline(config, "compressor")
                if self._loudness["enabled"] and "loudness" in config.get("filters", {}):
                    self._add_filter_to_pipeline(config, "loudness")
            else:
                for name in eq_bands:
                    self._remove_filter_from_pipeline(config, name)
                self._remove_processor_from_pipeline(config, "compressor")
                self._remove_filter_from_pipeline(config, "loudness")
            self._config_apply_headroom(config, self._headroom_db, enabled)

            applied = await self._apply_config(config, running)
            self._equalizer_enabled = enabled
            if applied:
                self.logger.info(f"Equalizer effects {'restored' if enabled else 'bypassed'} (volume unchanged)")
            return True

        except Exception as e:
            self.logger.error(f"Error setting equalizer enabled: {e}")
            return False
