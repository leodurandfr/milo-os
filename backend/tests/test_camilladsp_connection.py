"""The CamillaDSP client's own lifecycle: connect, reconnect, disconnect, tear down.

`CamillaDSPService` is the appliance's *only* attenuation stage — the card's own
mixer is pinned at unity by `milo-alsa-passthrough` — so everything in this file
sits between a daemon restart and the level in the room. None of it had ever run:
the suite injected `_client` by hand and started from `_connected = True`, which
skips the whole connect path, the reconnection loop, the teardown and the status
read.

What that left unmeasured, in order of what it costs:

* the reconnect is the only thing that re-pushes volume and EQ after CamillaDSP
  restarts (it is `PartOf=milo-backend.service`, so it follows every backend
  restart). `_restore_after_reconnect` puts the graph back first and calls the
  volume callback *last*, by design — a restarted daemon is muted at its startup
  floor, so the graph goes back in silence and the unmute opens the room on the
  whole chain.
* `_connection_ready` is what `VolumeService._apply_startup_volume` waits on for
  10 s at every boot. Only the *loop* sets it — after the restore on a connect,
  so the startup unmute never races the graph rebuild, and on a failed connect;
  a connect that fails without the loop noticing costs ten seconds of the boot
  and then applies no volume at all.
* `_connect_once` clearing `_client` on failure is what every `if not self._client`
  guard in the file relies on.

The `never_the_real_camilladsp` fixture below is the reason this file can exist
at all: the daemon answers on 127.0.0.1:1234 on this machine, and the suite's
network guard lets loopback through on purpose.
"""
import asyncio
import contextlib
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, Mock, call

import pytest

import backend.core.equalizer.service as service_module
from backend.core.equalizer.service import CamillaDSPService, CamillaDspState
from backend.core.multiroom.client_registry import ClientRegistryService
from backend.core.volume import VolumeStateStore
from backend.tests.test_volume_dac_and_boot import LOCAL, _wired_service


class ReachedTheLiveDaemon(BaseException):
    """Raised when a double was bypassed and the real daemon was about to be built.

    Derived from `BaseException`, not `Exception`: `_connect_once` wraps the
    construction in `except Exception` and answers False, so an ordinary error
    here would be swallowed and the run would stay green with the guard breached.
    """


@pytest.fixture(autouse=True)
def never_the_real_camilladsp(monkeypatch):
    """Make a real `CamillaDspClient` impossible to build for the whole file.

    This checkout *is* the appliance and CamillaDSP is listening on
    127.0.0.1:1234 right now. `conftest.keep_the_suite_off_the_network` refuses
    connects *off this host* only — loopback is deliberately left open (mpv, the
    Tidal socket, D-Bus all need it) — so nothing else stands between a test that
    loses its double and the live attenuation stage. Reaching it would not merely
    read: `_restore_after_reconnect` pushes volume, EQ, compressor, loudness and
    mono into the daemon that is playing in the room.

    Fail the access rather than spy on it, the same way `test_wifi_adoption` does
    with nmcli.
    """
    def _refuse(*args, **kwargs):
        raise ReachedTheLiveDaemon(
            f"a test built the real CamillaDspClient{args!r} — it would have "
            "connected to the daemon driving this room"
        )

    monkeypatch.setattr(service_module, "CamillaDspClient", _refuse)


@pytest.fixture
def service(tmp_path, monkeypatch):
    """A service whose persistence points at `tmp_path`, never at the operator's EQ.

    `_load_saved_config` READS `STORAGE_PATH` and `cleanup` WRITES it. The write
    is refused by the appliance-data guard, but the read is not — pointed at the
    real file the tests would inherit whatever curve the owner last dialled in.
    """
    monkeypatch.setattr(CamillaDSPService, "STORAGE_PATH", tmp_path / "equalizer.json")
    settings = Mock()
    settings.get_setting = AsyncMock(return_value=None)
    settings.set_setting = AsyncMock()
    svc = CamillaDSPService(settings_service=settings)
    svc.state_machine = Mock()
    svc.state_machine.broadcast = AsyncMock()
    return svc


@pytest.fixture
def client_factory(monkeypatch):
    """Install a `CamillaDspClient` double and hand back the calls it recorded.

    Returns `(built, client)`: `built` collects one `(host, port)` per
    construction, so a test can state that a second connect did NOT build a
    second client — which is what the `_connected` early return is for.
    """
    built: list = []
    client = AsyncMock()
    client.get_state.return_value = "Running"
    client.get_volume.return_value = -20.0
    client.get_mute.return_value = False
    client.get_playback_peak_since.return_value = [-25.0, -25.0]

    def _build(host, port):
        built.append((host, port))
        return client

    monkeypatch.setattr(service_module, "CamillaDspClient", _build)
    return built, client


class TestConnectOnce:
    """One connection attempt: what it publishes, and what it leaves behind when it fails."""

    async def test_a_successful_connect_addresses_the_configured_daemon(
        self, service, client_factory
    ):
        """host/port come from the service, not from the client's own defaults.

        A satellite runs its own daemon; the server addresses only its own. A
        connect that ignored the constructor arguments would still succeed here,
        on the loopback daemon — which is the accident this asserts against.
        """
        built, _ = client_factory
        service.host, service.port = "10.0.0.9", 4321

        assert await service._connect_once() is True

        assert built == [("10.0.0.9", 4321)]

    async def test_a_successful_connect_reads_the_daemon_state_back(
        self, service, client_factory
    ):
        """`is_volume_control_available()` gates every volume write on `_state`.

        Left at DISCONNECTED after a successful connect, the service is connected
        and refuses to change the level: the knob turns and nothing happens.
        """
        _, client = client_factory
        client.get_state.return_value = "Paused"

        await service._connect_once()

        assert service.connected is True
        assert service.state is CamillaDspState.PAUSED
        assert service.is_volume_control_available() is True

    async def test_a_connect_alone_leaves_the_startup_waiter_armed(
        self, service, client_factory
    ):
        """The waiter is released by the loop once the graph is restored, not here.

        `VolumeService._apply_startup_volume` unmutes as soon as it is released.
        Released at the connect, it opened the room on the config file's graph
        while the loop was still putting the trim's neighbors back.
        """
        await service._connect_once()

        assert service.connected is True
        assert not service._connection_ready.is_set()

    async def test_a_successful_connect_announces_the_state_it_found(
        self, service, client_factory
    ):
        """The frontend's equalizer view reads `equalizer/state_changed`.

        Without the broadcast the UI keeps showing "disconnected" over a daemon
        that came back, and the EQ controls stay greyed out until something else
        happens to emit.
        """
        _, client = client_factory
        client.get_state.return_value = "Inactive"

        await service._connect_once()

        event = service.state_machine.broadcast.await_args.args[0]
        assert event.CATEGORY == "equalizer"
        assert event.TYPE == "state_changed"
        assert event.state == "inactive"

    async def test_an_already_connected_service_does_not_build_a_second_client(
        self, service, client_factory
    ):
        """Four callers can race here — the loop, `connect()`, and two route paths.

        A second client would replace a live one mid-command; the first one's
        pending executor call then writes through a socket nobody owns.
        """
        built, _ = client_factory
        await service._connect_once()

        assert await service._connect_once() is True

        assert len(built) == 1

    async def test_a_refused_connect_drops_the_client_it_half_built(self, service, monkeypatch):
        """Every guard in the service is `if not self._client`.

        `CamillaDspClient(...)` succeeds before `connect()` is attempted, so a
        failure leaves a live-looking handle on a socket that was never opened.
        Kept, `_run` would hand it commands forever and each one would raise.
        """
        client = AsyncMock()
        client.connect.side_effect = OSError("connection refused")
        monkeypatch.setattr(service_module, "CamillaDspClient", lambda host, port: client)

        assert await service._connect_once() is False

        assert service._client is None
        assert service.connected is False
        assert service.state is CamillaDspState.DISCONNECTED

    async def test_a_refused_connect_leaves_the_startup_waiter_armed(self, service, monkeypatch):
        """The failed attempt does NOT release the waiter — the loop does, later.

        This is the division of labour between `_connect_once` and
        `_connection_loop`, and the reason the loop has its own `is_set()` check.
        Setting it here would tell `_apply_startup_volume` the daemon is ready
        when it is not, and the startup volume would be pushed into nothing.
        """
        client = AsyncMock()
        client.connect.side_effect = OSError("connection refused")
        monkeypatch.setattr(service_module, "CamillaDspClient", lambda host, port: client)

        await service._connect_once()

        assert not service._connection_ready.is_set()

    async def test_only_a_later_refusal_is_a_warning(self, service, monkeypatch, caplog):
        """The first attempt is refused on every backend restart: it reaches the
        journal at info. A refusal after it is a daemon that went away, and
        errors.log keeps it."""
        client = AsyncMock()
        client.connect.side_effect = ConnectionRefusedError(111, "Connection refused")
        monkeypatch.setattr(service_module, "CamillaDspClient", lambda host, port: client)

        with caplog.at_level(logging.INFO, logger="backend.core.equalizer.service"):
            await service._connect_once()
            first = [r.levelno for r in caplog.records]
            caplog.clear()
            await service._connect_once()
            second = [r.levelno for r in caplog.records]

        assert first == [logging.INFO]
        assert second == [logging.WARNING]

    async def test_connect_is_the_public_name_for_one_attempt(self, service, client_factory):
        """`AudioRoutingService` calls `connect()` at startup, not the private twin."""
        built, _ = client_factory

        assert await service.connect() is True

        assert len(built) == 1


class TestConnectionLoop:
    """The reconnection loop: back-off, the idle wait, and who releases the boot."""

    @pytest.fixture
    def sleeps(self, monkeypatch):
        """Record every sleep the loop asks for and return immediately.

        The real delays are 5 s growing to 30 s. Recorded rather than skipped
        because the back-off *is* the behaviour under test: a loop that lost its
        growth would hammer a dead daemon at 5 s forever, and a loop that lost
        its cap would take half a minute to notice one that came back.
        """
        recorded: list = []
        real_sleep = asyncio.sleep

        async def _sleep(delay, *args, **kwargs):
            recorded.append(delay)
            return await real_sleep(0)

        monkeypatch.setattr("backend.core.equalizer.service.asyncio.sleep", _sleep)
        return recorded

    @staticmethod
    def _stop_after(service, sleeps_wanted):
        """Fail every connection, and stop the loop after `sleeps_wanted` back-offs.

        The flag is cleared on the attempt AFTER the last one we want to sleep
        for, because `_connection_loop` re-reads `self._running` between the
        attempt and its sleep — clearing it on attempt N drops N's own back-off.

        Bounded on purpose: `while self._running` against a double that never
        says stop is the shape that exhausted this machine's memory during B8a.
        A `StopIteration` would be swallowed by the loop's own `except
        Exception`, so the counter flips `_running` instead.
        """
        calls = {"n": 0}

        async def _attempt():
            calls["n"] += 1
            if calls["n"] > sleeps_wanted:
                service._running = False
            return False

        return _attempt, calls

    async def test_a_dead_daemon_releases_the_boot_instead_of_holding_it(
        self, service, sleeps
    ):
        """The loop sets `_connection_ready` when the connect failed.

        This is the whole reason `_apply_startup_volume` finishes on a unit whose
        CamillaDSP is down: the waiter is released with `_connected` still False,
        so it leaves the level to the reconnect and moves on instead of the boot
        stalling. Losing it costs ten seconds of every degraded boot.
        """
        attempt, _ = self._stop_after(service, 1)
        service._connect_once = attempt

        await service._connection_loop()

        assert service._connection_ready.is_set()
        assert service.connected is False

    async def test_the_back_off_grows_between_attempts(self, service, sleeps):
        """5 s, then 7.5 s, then 11.25 s — the daemon is `Restart=always`.

        A flat retry is not harmless here: every attempt builds a client and
        opens a socket, and the loop is running for the whole life of the process.
        """
        attempt, _ = self._stop_after(service, 3)
        service._connect_once = attempt

        await service._connection_loop()

        assert sleeps == [
            service.RECONNECT_DELAY,
            service.RECONNECT_DELAY * 1.5,
            service.RECONNECT_DELAY * 1.5 * 1.5,
        ]

    async def test_the_back_off_stops_growing_at_the_cap(self, service, sleeps):
        """Without the cap the delay passes a minute after ~20 minutes down.

        CamillaDSP comes back with the backend it is `PartOf=`; a client that has
        drifted to a multi-minute wait leaves the room silent long after the
        daemon is up.
        """
        service.RECONNECT_DELAY = service.MAX_RECONNECT_DELAY
        attempt, _ = self._stop_after(service, 3)
        service._connect_once = attempt

        await service._connection_loop()

        assert sleeps == [service.MAX_RECONNECT_DELAY] * 3

    async def test_the_boot_is_released_only_once_the_graph_is_restored(self, service, sleeps):
        """`VolumeService._apply_startup_volume` blocks on this event for 10 s.

        It is the boot's rendezvous: without the set, startup volume is applied
        ten seconds late at best, and skipped at worst; set before the restore,
        the startup unmute races it.
        """
        seen_by_the_restore = []
        service._restore_after_reconnect = AsyncMock(
            side_effect=lambda: seen_by_the_restore.append(service._connection_ready.is_set())
        )

        async def _connect():
            service._connected = True
            service._running = False
            return True

        service._connect_once = _connect

        await service._connection_loop()

        assert seen_by_the_restore == [False]
        assert service._connection_ready.is_set()
        assert await service.wait_for_connection(timeout=0.01) is True

    async def test_a_reconnected_daemon_gets_its_state_pushed_back(self, service, sleeps):
        """`_restore_after_reconnect` is the only re-push after a daemon restart.

        Skipped, the daemon keeps whatever pipeline it restarted with — its own
        defaults — while Milō and the UI still report the user's settings. The
        volume callback inside it is what stands between that and a room at the
        daemon's default gain.
        """
        restored = []
        service._restore_after_reconnect = AsyncMock(side_effect=lambda: restored.append(1))

        async def _connect():
            service._connected = True
            service._running = False
            return True

        service._connect_once = _connect

        await service._connection_loop()

        assert restored == [1]

    async def test_the_back_off_resets_once_a_connection_lands(self, service, sleeps):
        """A daemon that flaps must not inherit the delay grown while it was gone.

        Two failures push the delay to 11.25 s; a session that lands and is lost
        later brings it back to 5 s, so the failure after it waits five seconds
        and not eleven. (The 5.0 in the middle is the session's idle keepalive
        tick; the keepalive finds no client and loses it.)
        """
        service._restore_after_reconnect = AsyncMock()
        outcomes = [False, False, True, False]
        calls = {"n": 0}

        async def _attempt():
            calls["n"] += 1
            if calls["n"] > len(outcomes):
                service._running = False
                return False
            ok = outcomes[calls["n"] - 1]
            service._connected = ok
            return ok

        service._connect_once = _attempt

        await service._connection_loop()

        assert sleeps == [5.0, 7.5, 5.0, 5.0]

    @pytest.fixture
    def daemon(self, service, monkeypatch, mock_camilla_client):
        """CamillaDSP as the loop's connects meet it: `connects` lists what each
        one meets — an exception to raise, or None for a daemon that answers —
        and the loop is stopped once the list runs out. Every construction
        hands back the same `mock_camilla_client`."""
        script: list = []

        async def connect():
            if not script:
                service._running = False
                raise ConnectionRefusedError(111, "Connection refused")
            outcome = script.pop(0)
            if outcome is not None:
                raise outcome

        mock_camilla_client.connect.side_effect = connect
        monkeypatch.setattr(service_module, "CamillaDspClient", lambda host, port: mock_camilla_client)
        return script, mock_camilla_client

    async def test_a_refused_connect_retries_from_half_a_second(self, service, sleeps, daemon):
        """Every backend restart: CamillaDSP restarts with it (PartOf=) and is
        not listening at the first attempt. The room sits muted at its floor
        (invariant 7) until the loop gets in, so a refusal is retried from the
        satellite's step, not from five seconds — and still backs off, since a
        daemon that never comes back must not be hammered."""
        script, _ = daemon
        script.extend([ConnectionRefusedError(111, "Connection refused")] * 3)

        await service._connection_loop()

        assert sleeps == [
            service.REFUSED_RETRY_DELAY,
            service.REFUSED_RETRY_DELAY * 1.5,
            service.REFUSED_RETRY_DELAY * 1.5 * 1.5,
        ]

    async def test_a_refusal_and_any_other_failure_back_off_apart(self, service, sleeps, daemon):
        """Only nothing listening earns the short step: a handshake that timed
        out is a daemon that is there and not answering, and keeps the
        five-second ladder — each ladder growing on its own."""
        script, _ = daemon
        refused = ConnectionRefusedError(111, "Connection refused")
        script.extend([refused, refused, TimeoutError("handshake timed out"), refused])

        await service._connection_loop()

        assert sleeps == [
            service.REFUSED_RETRY_DELAY,
            service.REFUSED_RETRY_DELAY * 1.5,
            service.RECONNECT_DELAY,
            service.REFUSED_RETRY_DELAY * 1.5 * 1.5,
        ]

    async def test_a_lost_session_is_reconnected_at_once(self, service, sleeps, daemon):
        """The daemon restarted under a working session (an update, a crash):
        the next attempt follows the keepalive that noticed, with no back-off
        between them. Only the idle tick that ran the keepalive is slept."""
        script, client = daemon
        script.append(None)
        sleeps_at_connect = []
        connect = client.connect.side_effect

        async def connect_recorded():
            sleeps_at_connect.append(list(sleeps))
            await connect()

        async def get_state():
            # Answers the connect's read; the keepalive after the idle tick
            # finds the socket closed.
            if sleeps:
                raise ConnectionError("closed")
            return "Running"

        client.connect.side_effect = connect_recorded
        client.get_state.side_effect = get_state

        await service._connection_loop()

        assert sleeps_at_connect == [[], [service.RECONNECT_DELAY]]
        assert sleeps == [service.RECONNECT_DELAY]

    async def test_a_session_that_landed_resets_the_refused_ladder(self, service, sleeps, daemon):
        """A daemon that flapped earlier in the process's life must not slow the
        next restart: its refusals retry from half a second again, not from the
        step grown before — up to 30 s of a room muted at its floor."""
        script, client = daemon
        refused = ConnectionRefusedError(111, "Connection refused")
        script.extend([refused, refused, None, refused])

        async def get_state():
            # Answers the connect's read; the keepalive after the idle tick
            # finds the socket closed.
            if sleeps and sleeps[-1] == service.RECONNECT_DELAY:
                raise ConnectionError("closed")
            return "Running"

        client.get_state.side_effect = get_state

        await service._connection_loop()

        assert sleeps == [
            service.REFUSED_RETRY_DELAY,
            service.REFUSED_RETRY_DELAY * 1.5,
            service.RECONNECT_DELAY,
            service.REFUSED_RETRY_DELAY,
        ]

    async def test_a_restore_the_daemon_dropped_backs_off(self, service, sleeps, daemon):
        """Connected, then the daemon closed the socket during the restore:
        retried at once, this pass would churn a client per round trip forever."""
        script, client = daemon
        script.extend([None, None])
        client.get_config.side_effect = ConnectionError("closed")
        client.read_config_file.side_effect = ConnectionError("closed")
        client.set_config.side_effect = ConnectionError("closed")

        await service._connection_loop()

        assert sleeps == [service.RECONNECT_DELAY, service.RECONNECT_DELAY * 1.5]

    async def test_the_idle_loop_keeps_probing_a_live_connection(self, service, sleeps):
        """Without this the loop sleeps forever on a `_connected` that nothing
        re-examines."""
        probes = []

        async def _probe():
            probes.append(1)
            if len(probes) >= 3:
                service._running = False

        service._probe_connection = _probe
        service._restore_after_reconnect = AsyncMock()

        async def _connect():
            service._connected = True
            return True

        service._connect_once = _connect

        # Bounded by construction: without the keepalive the idle wait never
        # re-examines `_connected`, and this loop would spin on a patched
        # sleep(0) until the machine gave up — the failure shape this file's
        # `_stop_after` exists to avoid. A timeout turns that into a red test.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(service._connection_loop(), timeout=2)

        assert len(probes) == 3

    async def test_a_keepalive_that_fails_sends_the_loop_back_to_connecting(
        self, service, sleeps
    ):
        """The end-to-end shape: a daemon that died in silence is noticed, and the
        loop reconnects and restores — with no command from anyone."""
        restored = []
        service._restore_after_reconnect = AsyncMock(side_effect=lambda: restored.append(1))
        attempts = {"n": 0}

        async def _connect():
            attempts["n"] += 1
            if attempts["n"] > 2:
                service._running = False
                return False
            service._connected = True
            return True

        async def _probe():
            service._connected = False  # what _run does on a failed call

        service._connect_once = _connect
        service._probe_connection = _probe

        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(service._connection_loop(), timeout=2)

        assert restored == [1, 1], "a silent death was not noticed, or not restored"

    async def test_a_cancelled_loop_stops_without_sleeping_again(self, service, sleeps):
        """Teardown cancels this task; the `break` is what lets `cleanup` join it.

        Swallowed into the generic `except Exception` instead, the loop would
        answer a cancel with another back-off sleep and `cleanup` would block
        until systemd's 10 s TimeoutStopSec killed the process.

        The counter is not decoration: a double that raises forever turns the
        `break`-less version of this loop into a busy spin rather than a failure,
        which is the shape that took this machine down in B8a. Bound every path
        the mutation can open, not only the one the passing test walks.
        """
        calls = {"n": 0}

        async def _cancelled():
            calls["n"] += 1
            if calls["n"] >= 3:
                service._running = False
            raise asyncio.CancelledError

        service._connect_once = _cancelled

        await service._connection_loop()

        assert calls["n"] == 1
        assert sleeps == []

    async def test_a_raising_attempt_does_not_kill_the_loop(self, service, sleeps, caplog):
        """A loop body that dies stops reconnecting for the life of the process.

        Nothing restarts it: `initialize` spawns it once. The room would then
        stay on whatever the daemon holds until the backend is restarted by hand.
        """
        calls = {"n": 0}

        async def _boom():
            calls["n"] += 1
            if calls["n"] >= 2:
                service._running = False
            raise RuntimeError("socket exploded")

        service._connect_once = _boom

        with caplog.at_level(logging.ERROR):
            await service._connection_loop()

        assert calls["n"] == 2
        assert "Connection loop error" in caplog.text

    async def test_the_idle_wait_ends_when_a_command_marks_us_disconnected(
        self, service, sleeps
    ):
        """`_run` clears `_connected` on the first failed command; this is the pickup.

        No close event reaches the service itself — the client raises, `_run`
        demotes — so the inner idle loop polling `_connected` is the entire
        detection path for a daemon that went away mid-session.
        """
        service._restore_after_reconnect = AsyncMock()
        ticks = {"n": 0}
        real_sleep = asyncio.sleep

        async def _sleep(delay, *args, **kwargs):
            sleeps.append(delay)
            ticks["n"] += 1
            if ticks["n"] == 2:
                service._connected = False
            if ticks["n"] >= 3:
                service._running = False
            return await real_sleep(0)

        import backend.core.equalizer.service as mod
        mod.asyncio.sleep = _sleep
        try:
            async def _connect():
                service._connected = True
                return True

            service._connect_once = _connect

            await service._connection_loop()
        finally:
            mod.asyncio.sleep = real_sleep

        assert ticks["n"] == 3


class TestKeepalive:
    """The connection asks the daemon a question, because a live socket is not an answer.

    Measured on the unit: a CamillaDSP restart left the appliance muted (the
    daemon starts with -m) for 94 seconds with the kiosk open, the Mac app
    polling every 2 s and radio playing. Waiting for a command to fail is not
    detection — `/api/audio/state` and `/api/volume/state` read the store, and
    LevelsMonitor samples the daemon only while an equalizer view holds a
    keepalive.

    The socket now carries WebSocket ping/pong on its own, which `pycamilladsp`
    could not, and that covers a peer that closed. It does not cover a daemon
    that answers pings while its command loop is wedged, which is why the probe
    still asks `GetState`.
    """

    async def test_a_failing_keepalive_marks_the_daemon_gone(
        self, service, mock_camilla_client
    ):
        """This is the whole mechanism: `_run` demotes us, and the loop that owns
        the reconnect + restore takes it from there."""
        service._client = mock_camilla_client
        service._connected = True
        mock_camilla_client.get_state.side_effect = ConnectionError("closed")

        await service._probe_connection()

        assert service._connected is False

    async def test_a_successful_keepalive_changes_nothing(
        self, service, mock_camilla_client
    ):
        """Twelve round-trips a minute on a loopback socket must stay invisible —
        no state touched, no log line, no broadcast."""
        service._client = mock_camilla_client
        service._connected = True

        await service._probe_connection()

        assert service._connected is True

    async def test_a_keepalive_without_a_client_demotes_rather_than_raising(self, service):
        """Reachable between a failed command and the reconnect: `_run` clears
        `_client` on the way down, and the idle loop can still be inside its wait.
        """
        service._client = None
        service._connected = True

        await service._probe_connection()

        assert service._connected is False


class TestStuckRateAdjust:
    """The keepalive restarts a daemon whose rate adjust has locked into underruns.

    CamillaDSP 4.x can lock its rate adjust at the clamp and underrun every
    ~18 s for as long as it runs (rate_adjust_watch.py). Measured overnight on
    2026-12-17: nine hours, the speaker lagging the satellites. If this fails,
    the only way out is a person restarting the backend by hand.
    """

    @pytest.fixture
    def watched(self, tmp_path, monkeypatch, mock_camilla_client):
        """A connected service with a systemd double, and a clock the test moves."""
        monkeypatch.setattr(CamillaDSPService, "STORAGE_PATH", tmp_path / "equalizer.json")
        settings = Mock()
        settings.get_setting = AsyncMock(return_value=None)
        systemd = Mock()
        systemd.restart = AsyncMock(return_value=True)
        svc = CamillaDSPService(settings_service=settings, systemd_manager=systemd)
        svc._client = mock_camilla_client
        svc._connected = True
        now = [0.0]
        svc._clock = lambda: now[0]
        return svc, mock_camilla_client, systemd, now

    @staticmethod
    async def probe_for(svc, now, seconds):
        start = now[0]
        while now[0] <= start + seconds:
            await svc._probe_connection()
            now[0] += svc.RECONNECT_DELAY

    async def test_a_rate_adjust_stuck_past_the_hold_restarts_the_daemon_once(self, watched):
        from backend.core.equalizer.rate_adjust_watch import HOLD_S
        svc, client, systemd, now = watched
        client.get_rate_adjust.return_value = 0.995

        await self.probe_for(svc, now, HOLD_S + 30)

        systemd.restart.assert_awaited_once_with("milo-camilladsp.service")

    async def test_a_lock_that_survives_its_restart_is_restarted_again_only_after_the_cooldown(self, watched):
        from backend.core.equalizer.rate_adjust_watch import COOLDOWN_S, HOLD_S
        svc, client, systemd, now = watched
        client.get_rate_adjust.return_value = 0.995

        await self.probe_for(svc, now, COOLDOWN_S - HOLD_S)
        assert systemd.restart.await_count == 1

        await self.probe_for(svc, now, 2 * HOLD_S)
        assert systemd.restart.await_count == 2

    async def test_a_restart_that_failed_is_tried_again_without_waiting_the_cooldown(self, watched):
        from backend.core.equalizer.rate_adjust_watch import HOLD_S
        svc, client, systemd, now = watched
        client.get_rate_adjust.return_value = 0.995
        systemd.restart.return_value = False

        await self.probe_for(svc, now, 2 * HOLD_S + 30)

        assert systemd.restart.await_count == 2

    async def test_a_hold_does_not_run_across_a_lost_connection(self, watched):
        """A daemon restarted by someone else starts a hold of its own: the
        readings before the loss must not count toward it."""
        from backend.core.equalizer.rate_adjust_watch import HOLD_S
        svc, client, systemd, now = watched
        client.get_rate_adjust.return_value = 0.995
        await self.probe_for(svc, now, HOLD_S - 30)

        client.get_state.side_effect = ConnectionError("restarted")
        await svc._probe_connection()
        client.get_state.side_effect = None
        svc._client = client
        svc._connected = True
        await self.probe_for(svc, now, HOLD_S - 30)

        systemd.restart.assert_not_awaited()

    async def test_a_refused_rate_adjust_read_keeps_the_connection(self, watched):
        """A daemon that answers GetState is alive: refusing GetRateAdjust must
        not make every probe reconnect and restore."""
        svc, client, systemd, now = watched
        client.get_rate_adjust.side_effect = RuntimeError("refused")

        await svc._probe_connection()

        assert svc._connected is True
        assert svc._client is client

    async def test_a_healthy_rate_adjust_restarts_nothing(self, watched):
        from backend.core.equalizer.rate_adjust_watch import HOLD_S
        svc, client, systemd, now = watched
        client.get_rate_adjust.return_value = 1.0002

        await self.probe_for(svc, now, 10 * HOLD_S)

        systemd.restart.assert_not_awaited()
        assert svc._connected is True


class TestDroppingTheClient:
    """Letting go of a client is not the same as closing its socket.

    `_run` demotes on *any* exception, and a command the daemon understood and
    refused raises exactly like a dead socket does — but leaves the connection
    open and in step. The library's read and ping tasks hold that connection
    alive, so releasing the reference does not collect it: measured against a
    stand-in daemon, three refused commands left three live sockets pinging
    every 20 s while the loop opened replacements beside them.
    """

    async def test_a_failed_command_closes_the_socket_it_let_go_of(
        self, service, client_factory
    ):
        _, client = client_factory
        await service._connect_once()
        client.get_volume.side_effect = RuntimeError("daemon refused")

        with pytest.raises(RuntimeError):
            await service._run(service._client.get_volume)

        await asyncio.sleep(0)  # the close is spawned, not awaited in-line
        assert service._client is None
        client.disconnect.assert_awaited_once()

    async def test_the_close_does_not_delay_the_caller_that_failed(
        self, service, client_factory
    ):
        """A volume write that already failed must not then wait on a closing
        handshake with a peer that may be gone. The close is spawned."""
        _, client = client_factory
        await service._connect_once()
        closing = asyncio.Event()

        async def _hangs_up_slowly():
            await closing.wait()

        client.disconnect.side_effect = _hangs_up_slowly
        client.set_volume.side_effect = RuntimeError("daemon refused")

        with pytest.raises(RuntimeError):
            await asyncio.wait_for(
                service._run(service._client.set_volume, -20.0), timeout=1.0
            )

        closing.set()
        await service._bg.cancel_all()

    async def test_a_second_failure_does_not_close_the_same_client_twice(
        self, service, client_factory
    ):
        """`_run` only acts while `_connected`; the arm must stay single-shot or
        the replacement the loop just built would be closed under it."""
        _, client = client_factory
        await service._connect_once()
        client.get_volume.side_effect = RuntimeError("daemon refused")

        for _ in range(3):
            with contextlib.suppress(RuntimeError):
                await service._run(client.get_volume)
        await asyncio.sleep(0)

        client.disconnect.assert_awaited_once()

    async def test_a_cancelled_command_that_cost_the_socket_marks_the_service_disconnected(
        self, service, client_factory
    ):
        """A caller's `wait_for` that expires mid-reply cancels the command, and
        the client drops the socket the late reply would arrive on. Left
        connected, the service would hand the next command to a client with no
        socket and wait for that one to fail before reconnecting."""
        _, client = client_factory
        await service._connect_once()
        never = asyncio.Event()

        async def _loses_the_socket_then_waits():
            client.connected = False
            await never.wait()

        client.get_state.side_effect = _loses_the_socket_then_waits

        with pytest.raises(TimeoutError):
            await asyncio.wait_for(service._run(service._client.get_state), 0.05)

        assert service.connected is False
        assert service.state == CamillaDspState.DISCONNECTED


class TestInitialize:
    """Startup: what must happen before the loop is allowed to run."""

    async def test_initialize_loads_the_saved_curve_before_connecting(
        self, service, monkeypatch
    ):
        """Order matters: the loop's first success calls `_restore_after_reconnect`.

        Connect first and the daemon is handed the in-memory defaults — a flat
        EQ, no mono — and the user's saved curve is then overwritten by the
        persist that follows. The saved state has to be in the cache before the
        connection loop can push anything.
        """
        order: list = []
        service._load_saved_config = AsyncMock(side_effect=lambda: order.append("load"))

        async def _loop():
            order.append("loop")

        service._connection_loop = _loop

        assert await service.initialize() is True
        await service._reconnect_task

        assert order == ["load", "loop"]


class TestWaitForConnection:
    """The boot rendezvous, read from the waiting side."""

    async def test_a_connection_still_being_restored_holds_the_waiter(self, service):
        """`_connected` is true for the whole restore, so it cannot answer alone.

        A fast path on it released the startup volume into the middle of the
        graph rebuild — whenever the volume store was read after the connect,
        which is the common case at boot.
        """
        service._connected = True

        assert await service.wait_for_connection(timeout=0.01) is False

        service._connection_ready.set()

        assert await service.wait_for_connection(timeout=0.01) is True

    async def test_a_waiter_that_times_out_answers_false_rather_than_raising(
        self, service, caplog
    ):
        """`_apply_startup_volume` reads the boolean; a raise would abort the whole
        volume init and leave the local client with no level applied at all."""
        with caplog.at_level(logging.WARNING):
            assert await service.wait_for_connection(timeout=0.01) is False

        assert "connection wait timed out" in caplog.text

    async def test_a_released_waiter_still_reports_the_real_connection_state(self, service):
        """The loop sets the event on FAILURE too, so the event alone means nothing.

        Reading the event instead of `_connected` is how a dead daemon would be
        reported as ready, and the startup volume pushed into a service with no
        client behind it.
        """
        service._connection_ready.set()

        assert await service.wait_for_connection(timeout=0.01) is False


class TestDisconnect:
    """Letting go of the daemon, including when it will not let go back."""

    async def test_disconnect_clears_the_handle_and_announces_it(self, service, client_factory):
        _, client = client_factory
        await service._connect_once()
        service.state_machine.broadcast.reset_mock()

        await service.disconnect()

        client.disconnect.assert_called_once()
        assert service._client is None
        assert service.connected is False
        assert service.state is CamillaDspState.DISCONNECTED
        assert service.state_machine.broadcast.await_args.args[0].state == "disconnected"

    async def test_a_daemon_that_refuses_to_hang_up_is_dropped_anyway(
        self, service, client_factory, caplog
    ):
        """A dying daemon often errors on `disconnect` — that is the normal case.

        Kept `_connected` on the way out, the next `_connect_once` takes its
        early return and the service is wedged on a dead socket with no path back.
        """
        _, client = client_factory
        client.disconnect.side_effect = OSError("broken pipe")
        await service._connect_once()

        with caplog.at_level(logging.WARNING):
            await service.disconnect()

        assert service._client is None
        assert service.connected is False
        assert "Error disconnecting from CamillaDSP" in caplog.text


class TestDaemonState:
    """Mapping the daemon's own state names onto ours."""

    @pytest.mark.parametrize("reported,expected", [
        ("Running", CamillaDspState.RUNNING),
        ("Paused", CamillaDspState.PAUSED),
        ("Inactive", CamillaDspState.INACTIVE),
    ])
    async def test_each_processing_state_maps_to_its_own(
        self, service, client_factory, reported, expected
    ):
        """PAUSED is the one that matters: it is the silence-pause failure mode,
        and `is_volume_control_available` must still say yes in it."""
        _, client = client_factory
        client.get_state.return_value = reported
        service._client = client
        service._connected = True

        assert await service._get_daemon_state() is expected

    async def test_an_unknown_state_is_read_as_inactive_not_disconnected(
        self, service, client_factory
    ):
        """Fail open: a CamillaDSP release that adds a state must not make the
        volume control disappear. INACTIVE keeps `is_volume_control_available`
        true; DISCONNECTED would refuse every write. `Starting` and `Stalled`
        are today's two — both transient, neither worth a state of our own."""
        _, client = client_factory
        client.get_state.return_value = "Starting"
        service._client = client
        service._connected = True

        service._state = await service._get_daemon_state()

        assert service._state is CamillaDspState.INACTIVE
        assert service.is_volume_control_available() is True

    async def test_no_client_means_disconnected(self, service):
        assert await service._get_daemon_state() is CamillaDspState.DISCONNECTED

    async def test_a_daemon_that_raises_answers_disconnected(self, service, client_factory):
        """`@handle_errors(default=DISCONNECTED)` — the read is on the connect path,
        so a raise here must not take the connection down with it."""
        _, client = client_factory
        client.get_state.side_effect = OSError("gone")
        service._client = client
        service._connected = True

        assert await service._get_daemon_state() is CamillaDspState.DISCONNECTED


class TestGetStatus:
    """`GET /api/equalizer/status` — the payload the settings screen reads."""

    async def test_a_disconnected_service_says_so_without_touching_a_client(self, service):
        status = await service.get_status()

        assert status == {
            "available": False,
            "state": "disconnected",
            "message": "CamillaDSP not connected",
        }

    async def test_a_connected_status_carries_the_whole_dsp_snapshot(
        self, service, client_factory
    ):
        """One request answers the screen; a missing key renders an empty control.

        The sub-reads are real calls into the service, so a status that stopped
        asking the daemon would show the cache instead of the truth.
        """
        _, client = client_factory
        await service._connect_once()

        status = await service.get_status()

        assert status["available"] is True
        assert status["state"] == "running"
        assert status["host"] == service.host
        assert status["port"] == service.port
        assert len(status["filters"]) == 10
        assert status["compressor"] == service._compressor
        assert status["loudness"] == service._loudness
        assert status["mono"] is False

    async def test_the_sample_rate_is_read_only_while_the_daemon_is_running(
        self, service, client_factory
    ):
        """The capture rate is nothing useful on an inactive daemon.

        Asked anyway it is one more round-trip per status poll for a value the
        screen would render as a stale rate from the previous stream.
        """
        _, client = client_factory
        client.get_capture_rate.return_value = 44100
        await service._connect_once()

        running = await service.get_status()

        client.get_state.return_value = "Inactive"
        inactive = await service.get_status()

        assert running["sample_rate"] == 44100
        assert "sample_rate" not in inactive
        client.get_capture_rate.assert_awaited_once()

    async def test_a_failed_rate_probe_does_not_cost_the_rest_of_the_status(
        self, service, client_factory
    ):
        """Debug-level on purpose: it is the one optional field of the payload.

        Escalated to the outer `except`, a daemon that dropped the rate query
        would render the whole EQ screen as unavailable.
        """
        _, client = client_factory
        client.get_capture_rate.side_effect = OSError("no rate")
        await service._connect_once()

        status = await service.get_status()

        assert status["available"] is True
        assert "sample_rate" not in status

    async def test_a_status_that_blew_up_reports_unavailable_with_the_reason(
        self, service, client_factory
    ):
        """The route returns HTTP 200 with the error inside (resilience pattern),
        so this dict is what the screen renders — the reason has to be in it."""
        _, client = client_factory
        await service._connect_once()
        service.get_filters = AsyncMock(side_effect=RuntimeError("graph unreadable"))

        status = await service.get_status()

        assert status["available"] is False
        assert status["state"] == "disconnected"
        assert "graph unreadable" in status["error"]


class TestCleanup:
    """Teardown, executed rather than read.

    `test_service_wiring::test_task_set_owners_drain_where_they_tear_down` already
    turns a mutation of this method red — but it parses the source and runs
    nothing, so all thirteen lines below stayed at zero coverage while looking
    protected. That AST rule proves `cancel_all()` is *written* here; these prove
    it is *reached*, and in the order the shutdown depends on.
    """

    async def test_cleanup_flushes_a_pending_persist_before_dropping_it(
        self, service, tmp_path
    ):
        """A 3 s EQ drag leaves one debounced write armed ~1 s out.

        Cancelled without the flush, the last drag is lost on every restart —
        the band the user just moved springs back on the next boot.
        """
        service._filters[0]["gain"] = 7.5
        service.schedule_persist()

        await service.cleanup()

        assert (tmp_path / "equalizer.json").exists()
        import json
        saved = json.loads((tmp_path / "equalizer.json").read_text())
        assert saved["filters"][0]["gain"] == 7.5

    async def test_cleanup_drains_the_task_set_it_owns(self, service):
        """`BackgroundTaskSet` outlives the service without this.

        The debounced persist lives in it, and a task still holding
        `STORAGE_PATH` while the process exits is how a truncated write happens.
        """
        drained = []
        service._bg.cancel_all = AsyncMock(side_effect=lambda: drained.append(1))

        await service.cleanup()

        assert drained == [1]

    async def test_cleanup_stops_the_connection_loop_and_joins_it(self, service):
        """`_running = False` alone is not enough — the loop may be inside a 30 s
        sleep. The cancel is what makes teardown fit inside systemd's 10 s stop
        timeout; without the await, the process can exit mid-reconnect."""
        started = asyncio.Event()

        async def _loop():
            started.set()
            await asyncio.sleep(3600)

        service._reconnect_task = asyncio.create_task(_loop())
        await started.wait()

        await service.cleanup()

        assert service._running is False
        assert service._reconnect_task.done()

    async def test_cleanup_lets_go_of_the_daemon(self, service, client_factory):
        """The daemon survives the backend (`PartOf=`, so it restarts with it).

        A socket left open by an exiting process is held until the kernel reaps
        it, and CamillaDSP refuses a second control connection while the first
        is alive — the restarted backend then cannot take its own DSP back.
        """
        _, client = client_factory
        await service._connect_once()

        await service.cleanup()

        client.disconnect.assert_called_once()
        assert service._client is None


class TestPersistState:
    """What actually reaches `equalizer.json`."""

    async def test_the_persisted_record_carries_the_whole_live_cache(
        self, service, tmp_path
    ):
        """One file holds the local client's entire EQ; a field missing from this
        dict is a setting that silently resets at the next boot."""
        import json

        service._active_preset = "rock"
        service._mono = True
        service._custom_gains = [1.0] * 10
        service._compressor["enabled"] = True
        service._loudness["enabled"] = True
        service._filters[0]["gain"] = -3.5

        await service.persist_state()

        saved = json.loads((tmp_path / "equalizer.json").read_text())
        assert saved["schema_version"] == service.SCHEMA_VERSION
        assert saved["active_preset"] == "rock"
        assert saved["mono"] is True
        assert saved["custom_gains"] == [1.0] * 10
        assert saved["compressor"]["enabled"] is True
        assert saved["loudness"]["enabled"] is True
        assert saved["filters"][0]["gain"] == -3.5
        assert "timestamp" in saved

    async def test_persist_state_cancels_a_pending_debounce_first(self, service):
        """Otherwise the deliberate write (a preset load) is followed a second
        later by the debounced one, which snapshots the same cache again — two
        fsyncs of the same bytes, and a race on the temp file name."""
        service.schedule_persist()
        pending = service._persist_debounce_task

        await service.persist_state()

        assert pending.cancelled() or pending.done()

    async def test_a_write_that_fails_is_logged_and_does_not_propagate(
        self, service, monkeypatch, caplog
    ):
        """Every caller is a UI gesture; a raise here would turn a band drag into
        an HTTP 500 over a purely cosmetic durability failure."""
        async def _boom(*args, **kwargs):
            raise OSError("read-only filesystem")

        monkeypatch.setattr(
            "backend.core.equalizer.service.save_versioned_json", _boom
        )

        with caplog.at_level(logging.ERROR):
            await service.persist_state()

        assert "Error persisting equalizer state" in caplog.text

    async def test_the_saved_file_reloads_into_an_identical_cache(self, service, tmp_path):
        """The round trip is the contract: `_load_saved_config` at boot must
        rebuild what `_persist_state_async` wrote, or a restart silently reverts
        the user's EQ to defaults."""
        service._active_preset = "jazz"
        service._mono = True
        service._custom_gains = [2.0] * 10
        service._filters[0]["gain"] = 6.0
        await service.persist_state()

        reloaded = CamillaDSPService(settings_service=service.settings_service)
        reloaded.STORAGE_PATH = Path(tmp_path / "equalizer.json")
        await reloaded._load_saved_config()

        assert reloaded._active_preset == "jazz"
        assert reloaded._mono is True
        assert reloaded._custom_gains == [2.0] * 10
        assert reloaded._filters[0]["gain"] == 6.0

    async def test_a_file_that_fails_halfway_leaves_the_defaults_whole(self, service, tmp_path):
        """A file set aside is reported as "starts again from its defaults".

        Kept field by field up to the value that raised, the cache would hold the
        file's bands and mono over default gains — a curve nobody set, which the
        next persist then writes back as if it were the user's.
        """
        service._filters[0]["gain"] = 6.0
        service._mono = True
        await service.persist_state()
        saved = json.loads((tmp_path / "equalizer.json").read_text())
        saved["custom_gains"] = [None] * 10
        (tmp_path / "equalizer.json").write_text(json.dumps(saved))

        fresh = CamillaDSPService(settings_service=service.settings_service)
        fresh.STORAGE_PATH = Path(tmp_path / "equalizer.json")
        await fresh._load_saved_config()

        assert fresh.get_equalizer_settings() == CamillaDSPService().get_equalizer_settings()
        assert not (tmp_path / "equalizer.json").exists()


async def _a_trimmed_unit_under_a_subwoofer(
    mock_camilla_client, camilla_daemon, tmp_path, monkeypatch, *, local_level=-30.0, trim=-12.0
):
    """A real DSP service, registry, router and VolumeService over the daemon double.

    The local speaker carries a `trim` (-12 dB) and a highpass in the cache, and
    the daemon has just restarted on its config file's graph, which holds
    neither. `local_level` None leaves the volume store without the local
    client, as at a boot whose CamillaDSP connected before the store was read.
    """
    monkeypatch.setattr(CamillaDSPService, "STORAGE_PATH", tmp_path / "equalizer.json")
    monkeypatch.setattr(VolumeStateStore, "STORAGE_PATH", tmp_path / "last_volume.json")
    dsp = CamillaDSPService(settings_service=Mock(
        get_setting=AsyncMock(return_value=None), set_setting=AsyncMock()
    ))
    dsp.state_machine = Mock(broadcast=AsyncMock())
    dsp._client = mock_camilla_client
    dsp._connected = True

    registry = ClientRegistryService(
        settings_service=AsyncMock(get_setting=AsyncMock(return_value=None))
    )
    await registry.initialize()
    await registry.register_client(LOCAL, "Main", "127.0.0.1")
    await registry.set_client_gain(LOCAL, trim)
    volume = _wired_service(Mock(broadcast=AsyncMock()), dsp, registry)
    volume.attach_registry(registry)
    volume.set_routing_service(Mock(get_state=Mock(return_value={"multiroom_enabled": True})))
    if local_level is not None:
        volume._state_store.ensure_local_client(LOCAL, local_level)
    dsp.set_on_reconnect_callback(volume.reapply_current_volume)

    camilla_daemon.load({"filters": {}, "pipeline": []})
    await dsp.set_crossover_filter(True, 120.0, 0.5)
    camilla_daemon.load({"filters": {}, "pipeline": []})  # restarted on the file's graph
    mock_camilla_client.reset_mock()
    return dsp, volume


def _unmutes_and_writes(mock_camilla_client):
    calls = mock_camilla_client.mock_calls
    unmutes = [i for i, c in enumerate(calls) if c == call.set_mute(False)]
    writes = [i for i, c in enumerate(calls) if c[0] == "set_config"]
    return unmutes, writes


class TestRestoreOrder:
    """The order a reconnect puts the daemon back together in.

    A restarted CamillaDSP comes back muted at its startup floor (`-m`,
    invariant 7) with the graph its config file holds, which carries neither the
    level trim nor the crossover. Rebuilding that graph while it is still muted
    is silent; unmuting first plays the room on a half-built chain — 12 dB over
    its trim, or full range on a speaker under a subwoofer — until the last
    config write lands. CamillaDSP's unmute ramp (~400 ms on 4.1.3) is what
    hides it on the unit, so the order of the calls is the only place it shows.
    """

    async def test_a_reconnect_unmutes_last(
        self, mock_camilla_client, camilla_daemon, tmp_path, monkeypatch
    ):
        dsp, _ = await _a_trimmed_unit_under_a_subwoofer(
            mock_camilla_client, camilla_daemon, tmp_path, monkeypatch
        )

        await dsp._restore_after_reconnect()

        unmutes, writes = _unmutes_and_writes(mock_camilla_client)
        assert {"gain_trim", "crossover_highpass"} <= set(camilla_daemon.last_pushed["filters"])
        assert unmutes, "the reconnect never unmuted the restarted daemon"
        assert unmutes[-1] > writes[-1]


class TestBootOrder:
    """The same order at a backend start, where a second writer joins the reconnect.

    milo-camilladsp is `PartOf=milo-backend.service`, so every backend start is
    also a daemon restart: muted at the floor, on the config file's graph. Two
    things then put the room back — the connection loop's restore, and
    `VolumeService._apply_startup_volume`, which waits on `wait_for_connection`.
    Released at the connect, the startup unmuted while the loop was still
    rebuilding the graph (measured on the unit: "Startup state applied …
    mute=False" 67 ms before the reconnect's "Re-applied volume"), and with no
    trim at all when the reconnect had found the store not yet read (the trim
    then came at the local admission, 5.2 s later).

    Every daemon round-trip is a WebSocket exchange, so the double yields to
    the loop on each one: without that the two writers could not interleave. A
    config exchange yields longer than a volume command, as on the unit, where
    it carries the whole graph and a set reloads the pipeline.
    """

    @pytest.fixture
    def a_daemon_that_answers_over_a_socket(self, mock_camilla_client, camilla_daemon, monkeypatch):
        def yielding(fn, turns):
            async def wrapped(*args, **kwargs):
                for _ in range(turns):
                    await asyncio.sleep(0)
                return fn(*args, **kwargs)
            return wrapped

        mock_camilla_client.get_config.side_effect = yielding(camilla_daemon.get_config, 5)
        mock_camilla_client.set_config.side_effect = yielding(camilla_daemon.set_config, 5)
        for name in ("set_volume", "set_mute"):
            getattr(mock_camilla_client, name).side_effect = yielding(lambda *a, **kw: None, 1)
        monkeypatch.setattr(service_module, "CamillaDspClient", lambda host, port: mock_camilla_client)
        return mock_camilla_client

    @staticmethod
    @contextlib.asynccontextmanager
    async def _the_connection_loop(dsp, client):
        """Run the real loop from a fresh connect, and let it reach its idle wait.

        Left only once the daemon has received its first keepalive — which the
        loop sends after the restore — so a writer that returned early is not
        excused by the restore being cut off at the end of the test.
        """
        dsp._connected = False
        dsp._client = None
        dsp.RECONNECT_DELAY = 0.001
        task = asyncio.create_task(dsp._connection_loop())
        try:
            yield task

            async def _idle():
                while client.get_state.await_count < 2:
                    await asyncio.sleep(0.001)

            await asyncio.wait_for(_idle(), timeout=2.0)
        finally:
            dsp._running = False
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    @pytest.mark.parametrize("trim, rebuilt", [
        (-12.0, {"gain_trim", "crossover_highpass"}),
        # The fleet's case: no trim to push, so nothing holds the startup's
        # unmute behind the crossover's config write but the rendezvous itself.
        (0.0, {"crossover_highpass"}),
    ])
    async def test_the_startup_volume_unmutes_after_the_graph_is_back(
        self, a_daemon_that_answers_over_a_socket, camilla_daemon, tmp_path, monkeypatch,
        trim, rebuilt,
    ):
        client = a_daemon_that_answers_over_a_socket
        dsp, volume = await _a_trimmed_unit_under_a_subwoofer(
            client, camilla_daemon, tmp_path, monkeypatch, trim=trim
        )

        async with self._the_connection_loop(dsp, client):
            await volume._apply_startup_volume()

        unmutes, writes = _unmutes_and_writes(client)
        assert set(camilla_daemon.last_pushed["filters"]) == rebuilt
        assert unmutes, "the boot never unmuted the restarted daemon"
        assert unmutes[0] > writes[-1]

    async def test_a_startup_the_reconnect_could_not_level_still_trims_before_it_unmutes(
        self, a_daemon_that_answers_over_a_socket, camilla_daemon, tmp_path, monkeypatch
    ):
        client = a_daemon_that_answers_over_a_socket
        dsp, volume = await _a_trimmed_unit_under_a_subwoofer(
            client, camilla_daemon, tmp_path, monkeypatch, local_level=None
        )

        async with self._the_connection_loop(dsp, client):
            assert await dsp.wait_for_connection(timeout=1.0) is True
            # The store is read once the daemon is back: the reconnect skipped.
            volume._state_store.ensure_local_client(LOCAL, -30.0)
            await volume._apply_startup_volume()

        unmutes, writes = _unmutes_and_writes(client)
        assert "gain_trim" in camilla_daemon.last_pushed["filters"]
        assert unmutes, "the boot never unmuted the restarted daemon"
        assert unmutes[0] > writes[-1]

    @pytest.mark.parametrize("content", [
        '{"schema_version": 2, "filters": [',  # cut short: an SD card that lost the tail
        "",
        json.dumps({"schema_version": 2, "custom_gains": [None] * 10}),  # edited by hand
    ], ids=["truncated", "empty", "null_gain"])
    async def test_an_unreadable_equalizer_json_still_opens_the_dsp(
        self, a_daemon_that_answers_over_a_socket, camilla_daemon, tmp_path, monkeypatch,
        caplog, content,
    ):
        """The connection loop is the only thing that unmutes the daemon.

        CamillaDSP starts muted at its floor (`-m`, invariant 7) and only the
        reconnect's volume callback opens the room. A boot that gave up on the
        loop because the saved curve could not be read left the server's speaker
        silent at every boot, behind a UI showing a source playing — the EQ is
        worth losing, the sound is not. The unreadable file is set aside, so its
        bytes outlive the next EQ change, which writes the defaults.
        """
        client = a_daemon_that_answers_over_a_socket
        dsp, _ = await _a_trimmed_unit_under_a_subwoofer(
            client, camilla_daemon, tmp_path, monkeypatch
        )
        dsp._connected = False
        dsp._client = None
        dsp.RECONNECT_DELAY = 0.001
        saved = tmp_path / "equalizer.json"
        saved.write_text(content)

        try:
            with caplog.at_level(logging.ERROR):
                assert await dsp.initialize() is True
            assert await dsp.wait_for_connection(timeout=2.0) is True
        finally:
            dsp._running = False
            if dsp._reconnect_task:
                dsp._reconnect_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dsp._reconnect_task

        assert call.set_mute(False) in client.mock_calls
        assert any(
            r.levelno == logging.ERROR and str(saved) in r.getMessage() for r in caplog.records
        )
        (kept,) = tmp_path.glob("equalizer.json.*.bad")
        assert kept.read_text() == content

    async def test_an_equalizer_json_the_card_cannot_read_still_opens_the_dsp(
        self, a_daemon_that_answers_over_a_socket, camilla_daemon, tmp_path, monkeypatch
    ):
        """The one load that is not a set-aside: the card refused the read, so
        the file stays where it is and the boot reports a service that did not
        complete. The connection loop starts anyway and unmutes the room, as
        on a boot that read its curve: the EQ is worth losing, the sound is not.
        """
        client = a_daemon_that_answers_over_a_socket
        dsp, _ = await _a_trimmed_unit_under_a_subwoofer(
            client, camilla_daemon, tmp_path, monkeypatch
        )
        dsp._connected = False
        dsp._client = None
        dsp.RECONNECT_DELAY = 0.001
        saved = tmp_path / "equalizer.json"
        saved.mkdir()  # read → IsADirectoryError, an OSError like EIO

        try:
            assert await dsp.initialize() is False
            assert await dsp.wait_for_connection(timeout=2.0) is True
        finally:
            dsp._running = False
            if dsp._reconnect_task:
                dsp._reconnect_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dsp._reconnect_task

        assert call.set_mute(False) in client.mock_calls
        assert saved.is_dir() and list(tmp_path.glob("equalizer.json.*.bad")) == []
