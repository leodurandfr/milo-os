# backend/tests/test_api_system.py
"""
/api/system — the two power actions and the three telemetry reads.

Why this file exists: measured 2026-08-25, `backend/api/system.py` ran at 16.8 %
of its lines, the worst file of `backend/api/`. All nine of its routes were
silent, including `restart_system` and `shutdown_system`.

Nothing here spawns a process. That is the point of the fixture below: two of
these routes shell out (`vcgencmd`, `hostname -I`) and two hand
`SystemdServiceManager.power` to a BackgroundTask that TestClient then runs for
real — and this checkout is the appliance. A spawn that got past a guard here
would reboot the machine running the suite, so the spawn is wired to raise
rather than recorded after the fact (the model is `test_wifi_adoption.py`).

What breaks when these fail:

* the two power routes are the UI's Restart and Shut down buttons, and the
  hostname-conflict screen's only way out. Called inline instead of deferred,
  the box goes down before the response flushes and the UI reports a failure on
  every successful shutdown;
* `/status` and `/recheck-hostname` back the banner that tells an operator two
  Milōs are claiming the same name — the state where neither is reachable by
  name;
* `/network-info` is the IP the settings screen prints. It is what someone types
  when mDNS does not resolve, so an address from the wrong interface is a unit
  that looks unreachable.
"""
import asyncio
import builtins
import io
import logging
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from unittest.mock import AsyncMock, Mock

import backend.main as main
from backend.api import system as api_system
from backend.api.middleware import RECOVERY_AP_REFUSAL, RecoveryAccessPointGuard
from backend.api.network import create_network_router
from backend.api.system import create_system_router
from backend.core.system import localtime as localtime_module
from backend.tests.conftest import shortened_wait_for


class _Proc:
    """One scripted `vcgencmd`/`hostname` process."""

    def __init__(self, returncode=0, stdout="", hangs=False):
        self.returncode = returncode
        self._out = stdout.encode()
        self._hangs = hangs
        self.killed = False

    # A bounded hang, not an endless one: a mutation that removes the
    # production `wait_for` must make this suite RED, not make it wait — the
    # soft cousin of a mutation that loops instead of failing (T7-1).
    HANG_SECONDS = 2.0

    async def communicate(self):
        if self._hangs:
            await asyncio.sleep(self.HANG_SECONDS)
        return self._out, b""

    def kill(self):
        self.killed = True


@pytest.fixture
def shell(monkeypatch):
    """Every shell spawn explodes until a test scripts one.

    A spy asserted afterwards is too late: `vcgencmd` is harmless, but the guard
    that lets one through is the same guard that lets `sudo systemctl reboot`
    through, and this checkout runs on the appliance.
    """
    scripted = {}

    async def _spawn(command, **kwargs):
        for prefix, proc in scripted.items():
            if command.startswith(prefix):
                return proc
        raise AssertionError(f"an unscripted shell command was spawned: {command!r}")

    monkeypatch.setattr(api_system.asyncio, "create_subprocess_shell", _spawn)
    return scripted


@pytest.fixture
def systemd():
    manager = Mock()
    manager.power = AsyncMock()
    return manager


@pytest.fixture
def hostname_conflict():
    service = Mock()
    service.get_state = Mock(return_value={"hostname_conflict": True, "hostname": "milo-2"})
    service.check = AsyncMock()
    return service


@pytest.fixture
def client(systemd, hostname_conflict):
    app = FastAPI()
    app.include_router(
        create_system_router(systemd, hostname_conflict),
        prefix="/api/system",
    )
    return TestClient(app)


@pytest.fixture
def timeline(systemd, hostname_conflict):
    """A client that records when the response body left, against when the
    power action ran.

    Measured, not assumed: TestClient runs BackgroundTasks itself, so
    `power.assert_awaited_once_with(...)` passes just as well on an inline
    `await` — verified ESCAPED before this fixture existed. Only the ordering
    of the ASGI `http.response.body` message against the call separates the two.
    """
    order = []
    systemd.power = AsyncMock(side_effect=lambda *_: order.append("power"))

    inner = FastAPI()
    inner.include_router(
        create_system_router(systemd, hostname_conflict),
        prefix="/api/system",
    )

    async def app(scope, receive, send):
        async def _send(message):
            if message["type"] == "http.response.body" and not message.get("more_body"):
                order.append("response")
            await send(message)
        await inner(scope, receive, _send)

    return TestClient(app), order


# =============================================================================
# The two power actions
# =============================================================================

class TestPower:

    @pytest.mark.parametrize("route,action", [("restart", "reboot"), ("shutdown", "poweroff")])
    def test_the_box_goes_down_after_the_response_and_not_during_it(
        self, client, systemd, route, action
    ):
        """`power()` shells `sudo systemctl reboot|poweroff`.

        The delay is asserted with the verb — it is what lets the response flush
        once the task does run, and a zero there is the same failure as an
        inline call with no symptom on a fast LAN.
        """
        response = client.post(f"/api/system/{route}")

        assert response.status_code == 200
        assert response.json() == {"status": "success"}
        systemd.power.assert_awaited_once_with(action, 2.0)

    def test_the_response_leaves_before_the_box_goes_down(self, timeline):
        """Awaited inline, `power` takes the machine down mid-response: the
        browser sees a dropped connection, the UI reports the shutdown failed,
        and the user presses the button again on a box already going down.
        """
        client, order = timeline

        client.post("/api/system/restart")

        assert order == ["response", "power"]

    @pytest.mark.parametrize("route", ["restart", "shutdown"])
    def test_every_page_is_told_before_the_box_goes_down(self, systemd, route):
        """The kiosk draws the screen the unit goes down behind only if it is
        told: a phone pressing the button is the only one that knows. Sent
        before the power action, whose socket would not outlive it.
        """
        from backend.core.models.ws_events import SystemPowerRequested

        order = []
        state_machine = Mock()
        state_machine.broadcast = AsyncMock(side_effect=lambda event: order.append(event))
        systemd.power = AsyncMock(side_effect=lambda *args: order.append("power") or True)
        app = FastAPI()
        app.include_router(create_system_router(systemd, state_machine=state_machine), prefix="/api/system")

        TestClient(app).post(f"/api/system/{route}")

        assert len(order) == 2 and order[1] == "power"
        assert isinstance(order[0], SystemPowerRequested)
        assert order[0].action == route

    @pytest.mark.parametrize("route", ["restart", "shutdown"])
    def test_a_refused_power_action_takes_the_screen_down_again(self, systemd, route):
        """logind refuses while apt installs: every page, the kiosk's first,
        stayed on a black "Restarting" with no way out but the plug."""
        state_machine = Mock(broadcast=AsyncMock())
        systemd.power = AsyncMock(return_value=False)
        app = FastAPI()
        app.include_router(create_system_router(systemd, state_machine=state_machine), prefix="/api/system")

        TestClient(app).post(f"/api/system/{route}")

        assert [c.args[0].action for c in state_machine.broadcast.await_args_list] == [route, None]

    def test_restart_and_shutdown_do_not_answer_for_each_other(self, client, systemd):
        """Two routes, two literals, one argument apart — and the wrong one
        leaves a speaker off in a house whose owner asked for a reboot.
        """
        client.post("/api/system/restart")
        client.post("/api/system/shutdown")

        assert [c.args[0] for c in systemd.power.await_args_list] == ["reboot", "poweroff"]


# =============================================================================
# Hostname conflict + audio card
# =============================================================================

class TestSystemStatus:

    def test_status_merges_the_conflict_service_over_its_own_defaults(self, client):
        """`systemStore` reads the conflict off this response. A merge that
        drops it leaves the banner permanently at its default — no conflict —
        which is exactly what a healthy unit looks like.
        """
        data = client.get("/api/system/status").json()["data"]

        assert data["hostname_conflict"] is True

    def test_status_answers_without_the_optional_services(self, systemd):
        """All three are injected optionally and a dev host has none of them.
        Failing here would take the whole settings screen with it.
        """
        app = FastAPI()
        app.include_router(create_system_router(systemd), prefix="/api/system")

        data = TestClient(app).get("/api/system/status").json()["data"]

        assert data == {
            "hostname_conflict": False,
            "audio_card_missing": None,
            "setup_awaiting_network": False,
        }

    def test_status_carries_the_missing_card_label(self, systemd):
        """The label reaches the banner through this response and nothing else:
        a HAT is not hot-pluggable, so the answer is settled at boot and there
        is no WS delta to catch it — it has to be here, on every load."""
        hardware = Mock()
        hardware.get_missing_audio_card = Mock(return_value="HiFiBerry Amp2")

        app = FastAPI()
        app.include_router(
            create_system_router(systemd, hardware_service=hardware), prefix="/api/system"
        )

        data = TestClient(app).get("/api/system/status").json()["data"]

        assert data["audio_card_missing"] == "HiFiBerry Amp2"

    def test_the_manual_recheck_runs_a_check_and_answers_the_new_state(
        self, client, hostname_conflict
    ):
        """The button exists because Avahi's own conflict signal can be missed.
        Answering the cached state without re-checking makes the button a no-op
        that looks like it worked.
        """
        data = client.post("/api/system/recheck-hostname").json()["data"]

        hostname_conflict.check.assert_awaited_once()
        assert data["hostname_conflict"] is True

    def test_the_recheck_is_harmless_without_the_service(self, systemd):
        app = FastAPI()
        app.include_router(create_system_router(systemd), prefix="/api/system")

        response = TestClient(app).post("/api/system/recheck-hostname")

        assert response.status_code == 200
        assert response.json()["data"] == {"hostname_conflict": False}


# =============================================================================
# Temperature
# =============================================================================

class TestTemperature:

    def test_the_reading_is_parsed_out_of_vcgencmd(self, client, shell):
        """`temp=68.1'C` is what the tool on this unit answers, measured
        2026-08-25. The settings screen calls `.toFixed(1)` on whatever comes
        back, so a string would render as a crash, not as a wrong number.
        """
        shell["vcgencmd measure_temp"] = _Proc(stdout="temp=68.1'C\n")

        data = client.get("/api/system/temperature").json()

        assert data["temperature"] == 68.1
        assert isinstance(data["temperature"], float)

    @pytest.mark.parametrize("out,rc", [
        ("", 127),                            # no vcgencmd — a dev host
        ("VCHI initialization failed", 0),
        ("temp=68.1", 0),                     # truncated, no trailing unit
        ("temp=68.1'C", 1),                   # well-formed text, failed exit
    ])
    def test_anything_unparseable_answers_a_null_reading_not_a_failure(
        self, client, shell, out, rc
    ):
        """The screen renders "not available" for null and the error banner for
        a 500. A dev host has no vcgencmd at all, and this route is polled every
        five seconds — a raised failure would be a permanent banner.

        The last case is the one the text alone cannot decide: a reading that
        parses next to a non-zero exit. The exit status is the authority, and
        trusting the text instead is the "success reported over a failed
        subprocess" class that `tests/architecture/test_silent_failure.py`
        exists for.
        """
        shell["vcgencmd measure_temp"] = _Proc(returncode=rc, stdout=out)

        data = client.get("/api/system/temperature").json()

        assert data == {"status": "success", "temperature": None}

    def test_a_hung_vcgencmd_is_killed_rather_than_held(self, client, shell):
        """Without the timeout the request never returns, and the settings
        screen's five-second poll stacks one stuck request on the next.
        """
        proc = _Proc(hangs=True)
        shell["vcgencmd measure_temp"] = proc

        # The production bound is 5 s and nothing here asserts on its value;
        # paying it would put five seconds into the suite for one branch.
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(api_system.asyncio, "wait_for", shortened_wait_for())
            data = client.get("/api/system/temperature").json()

        assert proc.killed, "the hung process was left running"
        assert data["temperature"] is None


# =============================================================================
# Network info
# =============================================================================

class TestNetworkInfo:

    def test_the_first_ipv4_is_the_one_reported(self, client, shell):
        """`hostname -I` lists every address on the box. Measured on this unit
        it answers eth0, then wlan0, then a tunnel, then the v6 addresses —
        so the first v4 is the LAN address someone can actually type. Reporting
        a v6 or the 100.64/10 carrier-grade NAT address instead is a unit that
        reads as unreachable from its own settings screen.
        """
        shell["hostname -I"] = _Proc(stdout=(
            "192.168.1.55 100.64.0.1 2001:db8:0:1:a4c3:1eff:fe2b:9d55\n"
        ))

        data = client.get("/api/system/network-info").json()

        assert data == {"status": "success", "ip": "192.168.1.55"}

    def test_an_ipv6_only_answer_reports_no_address(self, client, shell):
        """Better than printing an address the user cannot type into a browser
        bar without brackets.
        """
        shell["hostname -I"] = _Proc(stdout="2001:db8:0:1:a4c3:1eff:fe2b:9d55\n")

        data = client.get("/api/system/network-info").json()

        assert data["status"] == "error"
        assert data["ip"] is None

    @pytest.mark.parametrize("out,rc", [
        ("", 1),
        ("192.168.1.55", 1),   # addresses printed next to a failed exit
    ])
    def test_a_failed_lookup_answers_an_envelope_and_not_a_crash(
        self, client, shell, out, rc
    ):
        """The second case is the one the text alone cannot decide. `hostname`
        writing something on its way to a non-zero exit is the "success reported
        over a failed subprocess" class — the exit status is the authority.
        """
        shell["hostname -I"] = _Proc(returncode=rc, stdout=out)

        data = client.get("/api/system/network-info").json()

        assert data["status"] == "error"
        assert data["ip"] is None


# =============================================================================
# CPU + RAM
# =============================================================================

class TestResources:

    def test_the_two_proc_files_of_this_host_parse_into_a_usable_answer(self, client):
        """Read against the real /proc, deliberately: the shape of `/proc/stat`
        and `/proc/meminfo` belongs to the kernel, and a fixture inventing it
        would agree with the parser rather than with Linux.

        Nothing is asserted against a value this test wrote — only that the two
        extractors produced something the settings screen can draw: a percentage
        it puts in a bar, and a used/total split it prints in MB.
        """
        data = client.get("/api/system/resources").json()

        assert data["status"] == "success"
        assert isinstance(data["cpu_percent"], float)
        assert 0.0 <= data["cpu_percent"] <= 100.0
        assert data["ram"]["total_mb"] > 0
        assert 0 < data["ram"]["used_mb"] < data["ram"]["total_mb"]
        assert data["disk"]["total_gb"] > 0
        assert 0 < data["disk"]["used_gb"] < data["disk"]["total_gb"]
        assert isinstance(data["network"]["rx_bytes_per_s"], int)
        assert data["network"]["rx_bytes_per_s"] >= 0
        assert data["network"]["tx_bytes_per_s"] >= 0

    def test_the_percentage_is_the_delta_between_two_snapshots(self, client, monkeypatch):
        """Pure arithmetic, on two snapshots shaped like this host's real
        `/proc/stat` (`cpu` + 10 counters, captured 2026-08-25).

        The real-procfs test above cannot see any of this: every plausible
        misreading of those counters still lands inside 0-100 %. Measured — it
        stayed green against three separate mutations, including reading the
        absolute counters instead of their difference, which reports the average
        load since boot on a screen that says "now".

        First snapshot: idle 700 + iowait 100 of 1000 ticks. Second: idle 1400 +
        iowait 300 of 2000. So 1000 ticks passed, 900 of them idle — 10 % busy.
        """
        snapshots = iter([
            "cpu  100 0 100 700 100 0 0 0 0 0\n",
            "cpu  150 0 150 1400 300 0 0 0 0 0\n",
        ])
        meminfo = (
            "MemTotal:       2048000 kB\n"
            "MemFree:         100000 kB\n"
            "MemAvailable:   1024000 kB\n"
        )
        real_open = builtins.open

        def _fake_proc(file, *args, **kwargs):
            if str(file) == "/proc/stat":
                return io.StringIO(next(snapshots))
            if str(file) == "/proc/meminfo":
                return io.StringIO(meminfo)
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", _fake_proc)

        data = client.get("/api/system/resources").json()

        assert data["cpu_percent"] == 10.0
        assert data["ram"] == {"used_mb": 1000, "total_mb": 2000}

    def test_the_throughput_counts_physical_interfaces_only(
        self, client, monkeypatch, tmp_path
    ):
        """Two `/proc/net/dev` snapshots shaped like this host's (captured
        2026-09-26), 0.5 s apart. Only eth0 and wlan0 have a `device` link in
        the fake sysfs: `lo` and `wg0` carry large deltas that would
        dominate the answer if they were counted — the tunnel's bytes already
        crossed eth0, so counting it doubles the rate the screen prints.

        `wg0:71070984` has no space after the colon, as the kernel
        writes it once the counter is wide enough.

        eth0 +1000 rx / +400 tx, wlan0 +500 rx / +100 tx over 0.5 s →
        3000 B/s down, 1000 B/s up.
        """
        header = (
            "Inter-|   Receive                                                |  Transmit\n"
            " face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed\n"
        )

        def _snapshot(lo, eth, wlan, ts):
            return header + (
                f"    lo: {lo} 1 0 0 0 0 0 0 {lo} 1 0 0 0 0 0 0\n"
                f"  eth0: {eth[0]} 1 0 0 0 0 0 0 {eth[1]} 1 0 0 0 0 0 0\n"
                f" wlan0: {wlan[0]} 1 0 0 0 0 0 0 {wlan[1]} 1 0 0 0 0 0 0\n"
                f"wg0:{ts} 1 0 0 0 0 0 0 {ts} 1 0 0 0 0 0 0\n"
            )

        snapshots = iter([
            _snapshot(21187490135, (12741930461, 38326590305), (263822103, 11574718), 71070984),
            _snapshot(21197490135, (12741931461, 38326590705), (263822603, 11574818), 72070984),
        ])
        clock = iter([100.0, 100.5])
        for name in ("eth0", "wlan0"):
            (tmp_path / name / "device").mkdir(parents=True)
        for name in ("lo", "wg0"):
            (tmp_path / name).mkdir()
        monkeypatch.setattr(api_system.constants, "SYSFS_NET", str(tmp_path))
        monkeypatch.setattr(api_system, "monotonic", lambda: next(clock))

        real_open = builtins.open

        def _fake_proc(file, *args, **kwargs):
            if str(file) == "/proc/net/dev":
                return io.StringIO(next(snapshots))
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", _fake_proc)

        data = client.get("/api/system/resources").json()

        assert data["network"] == {"rx_bytes_per_s": 3000, "tx_bytes_per_s": 1000}

    def test_a_host_whose_proc_cannot_be_read_still_answers(self, client, monkeypatch):
        """`InfoSettings.vue` reads `cpu_percent`, `ram`, `disk` and `network`
        straight off the body. A raised failure there is the error banner,
        permanently, on a route polled every five seconds.

        All four readers are refused, not some: they sit in separate try
        blocks, and breaking a single one leaves the others filling their part
        of the body. The disk comes from `statvfs`, not procfs, so it is
        refused on its own.
        """
        real_open = builtins.open

        def _refuse_procfs(file, *args, **kwargs):
            if str(file).startswith("/proc/"):
                raise OSError("procfs is not mounted")
            return real_open(file, *args, **kwargs)

        def _refuse_statvfs(path):
            raise OSError("no such filesystem")

        monkeypatch.setattr(builtins, "open", _refuse_procfs)
        monkeypatch.setattr(api_system.os, "statvfs", _refuse_statvfs)

        data = client.get("/api/system/resources").json()

        assert data == {
            "status": "success",
            "cpu_percent": None,
            "ram": None,
            "disk": None,
            "network": None,
        }


# =============================================================================
# Remote access, account password, timezone
# =============================================================================

@pytest.fixture
def spawn(monkeypatch):
    """Every `create_subprocess_exec` explodes until a test scripts one.

    Same doctrine as the `shell` fixture above and the same stake: the argv
    these routes build starts with `sudo`, and this checkout runs on the
    appliance. Records what was spawned and what was written to its stdin.
    """
    calls = []
    scripted = {"proc": None}

    class _ExecProc:
        def __init__(self, returncode, stderr):
            self.returncode = returncode
            self._stderr = stderr
            self.stdin_bytes = None

        async def communicate(self, payload=None):
            self.stdin_bytes = payload
            return b"", self._stderr

        def kill(self):
            pass

    def script(returncode=0, stderr=b""):
        scripted["proc"] = _ExecProc(returncode, stderr)
        return scripted["proc"]

    async def _spawn(*argv, **kwargs):
        if scripted["proc"] is None:
            raise AssertionError(f"an unscripted process was spawned: {argv!r}")
        calls.append(argv)
        return scripted["proc"]

    monkeypatch.setattr(api_system.asyncio, "create_subprocess_exec", _spawn)
    return type("Spawn", (), {"calls": calls, "script": staticmethod(script),
                              "proc": property(lambda _: scripted["proc"])})()


@pytest.fixture
def marker(tmp_path, monkeypatch):
    """The password-changed marker, relocated under tmp_path.

    A `Path`, not a mock: the production code only ever asks `.exists()`, and a
    real path keeps the test from passing on a method that was renamed.
    """
    path = tmp_path / "password-changed"
    monkeypatch.setattr(api_system, "PASSWORD_CHANGED_MARKER", path)
    return path


@pytest.fixture
def localtime(tmp_path, monkeypatch):
    """`/etc/localtime`, relocated — the symlink itself, so `current_timezone`
    runs its real readlink rather than a stubbed answer."""
    link = tmp_path / "localtime"
    monkeypatch.setattr(localtime_module, "LOCALTIME_LINK", str(link))

    def point_at(zone, relative=False):
        """`relative=True` is the link timedated writes (`../usr/share/zoneinfo/…`),
        the image's is absolute. Relative to where the relocated link sits, so it
        still lands on the real zoneinfo tree."""
        if link.is_symlink() or link.exists():
            link.unlink()
        target = f"{localtime_module.ZONEINFO_PREFIX}{zone}"
        link.symlink_to(os.path.relpath(target, start=link.parent) if relative else target)

    return point_at


class TestResetSetup:
    """`POST /api/system/reset-setup` — the way back from a locked-in role.

    A speaker powered on before the server it should join finds no milo.local,
    stays a server, and shows its own wizard; finishing that wizard used to lock
    the role for good (`become-client` refuses an already-configured device,
    `milo-first-boot` exits early on the flag, and nothing else could clear it).
    The only way out was a reflash.
    """

    @pytest.fixture
    def reset_marker(self, tmp_path, monkeypatch):
        path = tmp_path / "reset-setup"
        monkeypatch.setattr(api_system, "RESET_SETUP_MARKER", path)
        return path

    def test_the_marker_is_dropped_and_the_box_reboots(self, client, systemd, reset_marker):
        response = client.post("/api/system/reset-setup")

        assert response.status_code == 200
        assert reset_marker.exists()
        systemd.power.assert_awaited_once_with("reboot", 2.0)

    def test_settings_json_is_not_touched_here(self, client, reset_marker, monkeypatch):
        """The deletion belongs to milo-first-boot, with the backend down.

        Deleting settings.json from under a live SettingsService leaves any
        write in the second before the reboot — a volume change, a
        screen-activity save — recreating the file with setup_completed still
        true: a reset that silently did nothing.
        """
        unlinked = []
        real_unlink = api_system.RESET_SETUP_MARKER.__class__.unlink
        monkeypatch.setattr(
            "pathlib.Path.unlink",
            lambda self, *a, **k: (unlinked.append(str(self)), real_unlink(self, *a, **k))[1],
        )

        client.post("/api/system/reset-setup")

        assert unlinked == []


class TestRemoteAccess:
    """`GET`/`PUT /api/system/ssh` — the switch, and what travels beside it.

    `GET` reports whether the password is still the shipped one, which is what
    lets the UI say why the switch will not open: a `password_is_default` that
    stops travelling leaves the owner in front of a refusal nothing explains.
    """

    def test_ssh_is_not_opened_on_the_factory_password(self, client, systemd, marker):
        """Same value on every unit, published with the source: a door opened on
        it is open to whoever reads the repository."""
        systemd.set_enabled = AsyncMock(return_value=True)

        response = client.put("/api/system/ssh", json={"enabled": True})

        assert response.status_code == 409
        systemd.set_enabled.assert_not_awaited()

    def test_closing_is_never_refused(self, client, systemd, marker):
        """The factory password stops the door opening, never closing."""
        systemd.set_enabled = AsyncMock(return_value=True)
        systemd.is_enabled = AsyncMock(return_value=False)
        systemd.is_active = AsyncMock(return_value=False)

        assert client.put("/api/system/ssh", json={"enabled": False}).status_code == 200
        systemd.set_enabled.assert_awaited_once_with("ssh.service", False)

    def test_state_reports_systemd_and_the_marker_together(self, client, systemd, marker):
        """One screen, one read: the switch and what is said next to it."""
        systemd.is_enabled = AsyncMock(return_value=True)
        systemd.is_active = AsyncMock(return_value=True)
        marker.touch()

        data = client.get("/api/system/ssh").json()["data"]

        assert data == {"enabled": True, "active": True, "password_is_default": False}
        systemd.is_enabled.assert_awaited_with("ssh.service")

    def test_a_systemd_refusal_is_a_500_and_not_a_success(self, client, systemd, marker):
        """`set_enabled` reports by return value, not by raising: answering 200
        over its False is the "success on failure" class — the UI would show a
        switch that moved on a box where nothing did."""
        marker.touch()
        systemd.set_enabled = AsyncMock(return_value=False)
        systemd.is_enabled = AsyncMock(return_value=False)
        systemd.is_active = AsyncMock(return_value=False)

        assert client.put("/api/system/ssh", json={"enabled": True}).status_code == 500


class TestDevicePassword:
    """`POST /api/system/password`."""

    def test_the_password_travels_on_stdin_and_never_in_argv(self, client, spawn):
        """/proc/<pid>/cmdline is world-readable. A password in argv is
        published to every process on the box for the life of the call — and it
        is the sudo password of an account that can reach systemd.
        """
        spawn.script(returncode=0)

        response = client.post("/api/system/password", json={"password": "correct horse"})

        assert response.status_code == 200
        argv = spawn.calls[0]
        assert argv == ("sudo", "-n", "/usr/local/bin/milo-set-password")
        assert "correct horse" not in " ".join(argv)
        assert spawn.proc.stdin_bytes == b"correct horse"

    def test_a_helper_failure_is_a_500_and_not_a_success(self, client, spawn):
        spawn.script(returncode=1, stderr=b"password must be at least 8 characters")

        response = client.post("/api/system/password", json={"password": "shortish"})

        assert response.status_code == 500

    @pytest.mark.parametrize("password", ["short", "with\x07bell"])
    def test_a_password_the_helper_would_reject_never_reaches_it(self, client, spawn, password):
        """Rejected by the model, so nothing is spawned: the floor and the
        printable rule are stated on both sides on purpose, and this is the
        side that produces a message instead of a 500."""
        response = client.post("/api/system/password", json={"password": password})

        assert response.status_code == 422
        assert spawn.calls == []


class TestRecoveryAccessPoint:
    """What a client of the recovery AP may still do: read, and, before setup, the wizard.

    The AP (`core/network/service.py`) is open on purpose: it is how an owner
    repairs a unit that lost its network. Anyone in radio range can join it too,
    and nothing on this API authenticates, so `PUT /ssh` then `POST /password`
    used to hand root to a passer-by, and both survived the link coming back.
    The guard is `api/middleware.py::RecoveryAccessPointGuard`, mounted here in
    front of the real system and network routers, so a refusal is one the
    endpoint never ran behind.
    """

    @pytest.fixture
    def network(self):
        """The guard's half of NetworkService (whether an open AP, and this unit's
        own, may be up) and the network router's (the two wizard writes, recorded)."""
        service = Mock()
        service.open_ap_reachable = True
        service.recovery_ap_possible = True
        service.set_country = AsyncMock()
        service.save_network = AsyncMock()
        return service

    @pytest.fixture
    def settings(self):
        stored = {"setup_completed": True}
        service = Mock()
        service.get_setting = AsyncMock(side_effect=lambda key: stored[key])
        service.read_failed = False
        service.stored = stored
        return service

    @pytest.fixture
    def reached_from(self, systemd, hostname_conflict, network, settings):
        app = FastAPI()
        app.include_router(
            create_system_router(systemd, hostname_conflict),
            prefix="/api/system",
        )
        app.include_router(create_network_router(network))
        app.add_middleware(
            RecoveryAccessPointGuard, network_service=network, settings_service=settings,
        )
        return lambda peer: TestClient(app, client=(peer, 41000))

    @pytest.fixture
    def routes(self, systemd, network, spawn, tmp_path, monkeypatch):
        """Each write: the request that drives it, and whether it touched the box."""
        reset_marker = tmp_path / "reset-setup"
        monkeypatch.setattr(api_system, "RESET_SETUP_MARKER", reset_marker)
        # Set, so that opening SSH is refused by the guard under test alone.
        password_changed = tmp_path / "password-changed"
        password_changed.touch()
        monkeypatch.setattr(api_system, "PASSWORD_CHANGED_MARKER", password_changed)
        systemd.set_enabled = AsyncMock(return_value=True)
        systemd.is_enabled = AsyncMock(return_value=True)
        systemd.is_active = AsyncMock(return_value=True)
        spawn.script(returncode=0)
        return {
            "ssh": (
                "put", "/api/system/ssh", {"enabled": True},
                lambda: systemd.set_enabled.await_count > 0,
            ),
            "password": (
                "post", "/api/system/password", {"password": "correct horse"},
                lambda: bool(spawn.calls),
            ),
            "reset-setup": (
                "post", "/api/system/reset-setup", None,
                lambda: reset_marker.exists() or systemd.power.await_count > 0,
            ),
            "restart": (
                "post", "/api/system/restart", None,
                lambda: systemd.power.await_count > 0,
            ),
            "wifi-country": (
                "put", "/api/network/wifi/country", {"country_code": "FR"},
                lambda: network.set_country.await_count > 0,
            ),
            "wifi-save": (
                "post", "/api/network/wifi/save", {"ssid": "Home", "password": "correct horse"},
                lambda: network.save_network.await_count > 0,
            ),
        }

    OUTLIVE_THE_OUTAGE = ["ssh", "password", "reset-setup", "restart"]
    WIZARD = ["wifi-country", "wifi-save"]
    # The wizard's writes a unit set up still takes over its own AP.
    ONCE_SET_UP = ["wifi-save"]

    THROUGH = [
        pytest.param("127.0.0.1", "10.42.0.5", id="through-nginx"),
        pytest.param("10.42.0.5", None, id="straight-to-8000"),
        pytest.param("10.42.0.5", "127.0.0.1", id="forged-header-straight-to-8000"),
    ]

    @staticmethod
    def _send(client, route, real_ip):
        method, path, body, touched = route
        headers = {"X-Real-IP": real_ip} if real_ip else {}
        response = getattr(client, method)(path, json=body, headers=headers)
        return response.status_code, touched()

    @pytest.mark.parametrize("setup_done", [True, False], ids=["set-up", "first-boot"])
    @pytest.mark.parametrize("name", OUTLIVE_THE_OUTAGE)
    @pytest.mark.parametrize("peer,real_ip", THROUGH)
    def test_what_outlives_the_outage_is_refused_set_up_or_not(
        self, reached_from, routes, settings, name, peer, real_ip, setup_done,
    ):
        """A 200 here is SSH opened, the sudo password set, the unit rebooted or sent
        back to its wizard by whoever happened to be in radio range. Before setup
        too: a fresh unit's AP is as open, and its factory password is published."""
        settings.stored["setup_completed"] = setup_done
        assert self._send(reached_from(peer), routes[name], real_ip) == (403, False)

    @pytest.mark.parametrize("name", WIZARD)
    @pytest.mark.parametrize("peer,real_ip", THROUGH)
    def test_the_wizard_writes_over_the_ap_until_setup_is_done(
        self, reached_from, routes, network, settings, name, peer, real_ip,
    ):
        """The first-boot wizard runs over this AP from a phone; refused, a fresh unit
        cannot be given its home network. Once set up, saving a network is still
        the repair of a unit whose home WiFi changed; the rest is refused."""
        settings.stored["setup_completed"] = False
        assert self._send(reached_from(peer), routes[name], real_ip) == (200, True)

        settings.stored["setup_completed"] = True
        network.reset_mock()
        expected = (200, True) if name in self.ONCE_SET_UP else (403, False)
        assert self._send(reached_from(peer), routes[name], real_ip) == expected

    @pytest.mark.parametrize("failure", ["read-failed", "read-answers-nothing"])
    def test_a_setting_that_cannot_be_read_counts_as_set_up(
        self, reached_from, routes, settings, failure,
    ):
        """Opening on a failed read would hand the wizard's writes to the AP of a unit
        set up whenever its settings misbehave. A failed read serves the defaults'
        "not set up" without raising, as `SettingsService` does, and says so."""
        if failure == "read-failed":
            settings.stored["setup_completed"] = False
            settings.read_failed = True
        else:
            settings.get_setting = AsyncMock(return_value=None)

        assert self._send(reached_from("10.42.0.5"), routes["wifi-country"], None) == (403, False)

    def test_a_client_of_the_ap_may_still_read(self, reached_from, routes):
        """The AP exists so the owner can see what is wrong; status reads are its point.
        (`routes` scripts the systemd answers the read needs.)"""
        response = reached_from("10.42.0.5").get("/api/system/ssh")

        assert response.status_code == 200

    def test_a_refusal_says_why_in_the_shape_apicall_reads(self, reached_from, routes):
        """apiCall surfaces `detail`, as for any HTTPException; another shape is a
        blank error toast on the phone of the owner trying a repair."""
        response = reached_from("10.42.0.5").put("/api/system/ssh", json={"enabled": True})

        assert response.status_code == 403
        assert response.json() == {"detail": RECOVERY_AP_REFUSAL}

    @pytest.mark.parametrize("name", OUTLIVE_THE_OUTAGE + WIZARD)
    @pytest.mark.parametrize("peer,real_ip,ap_up", [
        pytest.param("127.0.0.1", None, True, id="kiosk-over-loopback"),
        pytest.param("127.0.0.1", "192.168.1.20", True, id="lan-through-nginx"),
        pytest.param("10.42.0.5", None, False, id="lan-numbered-like-the-ap"),
    ])
    def test_everyone_else_is_served(
        self, reached_from, routes, network, name, peer, real_ip, ap_up,
    ):
        """The kiosk is the owner at the unit itself, and the way to repair it once
        set up; a home LAN may well be 10.42.0.0/24."""
        network.open_ap_reachable = ap_up

        assert self._send(reached_from(peer), routes[name], real_ip) == (200, True)

    def test_one_warning_per_client_per_access_point_episode(
        self, reached_from, routes, network, caplog,
    ):
        """A phone left on the AP retries what it is refused; a warning each time
        fills errors.log, and silence after the first hides a second phone."""
        caplog.set_level(logging.DEBUG, logger="backend.api.middleware")
        client = reached_from("127.0.0.1")

        def refuse(real_ip):
            assert self._send(client, routes["ssh"], real_ip)[0] == 403

        refuse("10.42.0.5")
        refuse("10.42.0.5")
        refuse("10.42.0.6")
        network.open_ap_reachable = False
        client.get("/api/system/ssh")
        network.open_ap_reachable = True
        refuse("10.42.0.5")

        warned = [
            r.getMessage().split(" to ", 1)[1].split(",", 1)[0]
            for r in caplog.records
            if r.name == "backend.api.middleware" and r.levelno == logging.WARNING
        ]
        assert warned == ["10.42.0.5", "10.42.0.6", "10.42.0.5"]


class TestTimezone:
    """`GET`/`PUT /api/system/timezone`."""

    def test_a_relative_localtime_link_is_read_as_its_zone(self, client, localtime):
        """timedated writes `/etc/localtime` as a relative link, so every zone
        set from Settings came back as `null` — on screen, in the PUT's answer,
        and in the daylight location the kiosk's theme reads sunset from."""
        localtime("Europe/Paris", relative=True)

        assert client.get("/api/system/timezone").json()["data"]["timezone"] == "Europe/Paris"
        assert client.get("/api/system/daylight-location").json()["timezone"] == "Europe/Paris"

    def test_a_failed_set_leaves_the_zone_unchosen(self, client, spawn, localtime):
        """A helper that refused changed nothing, so the shipped zone still
        invites the browser's."""
        localtime("Etc/UTC")
        spawn.script(returncode=1, stderr=b"Unknown timezone")

        client.put("/api/system/timezone", json={"timezone": "Asia/Singapore"})

        assert client.get("/api/system/timezone").json()["data"]["is_default"] is True

    def test_the_current_zone_is_read_from_the_link_the_c_library_follows(self, client, localtime):
        """`/etc/localtime` is what every timestamp on the box resolves
        through, so it cannot disagree with reality the way a second copy in
        /etc/timezone can."""
        localtime("America/Los_Angeles")

        assert client.get("/api/system/timezone").json()["data"]["timezone"] == "America/Los_Angeles"

    @pytest.mark.parametrize(
        "zone,is_default", [("Etc/UTC", True), ("Asia/Singapore", False)]
    )
    def test_the_shipped_zone_is_the_one_that_invites_adoption(
        self, client, localtime, zone, is_default
    ):
        """`is_default` is the only thing standing between "nobody has said"
        and a choice someone made: the frontend overwrites the zone on that
        flag alone, so a True here on a chosen zone silently reverts it.
        """
        localtime(zone)

        assert client.get("/api/system/timezone").json()["data"]["is_default"] is is_default

    def test_the_offered_zones_are_real_and_all_have_an_area(self, client, localtime):
        """The list feeds an Area → Location pair of dropdowns, so a bare
        legacy alias (`UTC`, `Zulu`, or the `localtime` symlink the scan picks
        up) would render as an area with no location under it. `Etc` names no
        place: offered, it put "Etc" before the owner and `Etc/GMT+1` — UTC−1,
        no daylight saving — within reach of someone looking for Paris.

        Asserts its own output is non-trivial first: a scan that found nothing
        must fail here, not pass on an empty list.
        """
        localtime("Etc/UTC")

        available = client.get("/api/system/timezone").json()["data"]["available"]

        assert len(available) > 100
        assert all("/" in zone for zone in available)
        assert "Europe/Paris" in available
        assert "localtime" not in available
        # Every area named is one this tzdata ships, and nothing else is.
        assert {zone.split("/", 1)[0] for zone in available} == set(api_system.PLACE_AREAS)

    @pytest.mark.parametrize("zone", ["UTC", "Etc/UTC", "Middle/Earth"])
    def test_an_unknown_timezone_is_refused_without_a_banner(
        self, client, spawn, localtime, caplog, zone
    ):
        """A zone the unit does not offer is the caller's mistake, not a fault.

        Chromium reports bare `UTC` (a link to `Etc/UTC`, which names no
        place) and `Etc/UTC` on a computer kept in UTC; a legacy CLDR id with a
        link to an offered zone is set as that zone (below). Logged at error, the refusal
        became `system/backend_error` — the red banner on every open screen,
        kiosk included, each time such a browser opened the UI. The warning
        still lands in `errors.log`.
        """
        caplog.set_level(logging.WARNING)
        localtime("Etc/UTC")

        response = client.put("/api/system/timezone", json={"timezone": zone})

        assert response.status_code == 400
        assert spawn.calls == []
        banner = [
            r.getMessage() for r in caplog.records
            if r.levelno >= logging.ERROR and r.name.startswith("backend")
        ]
        assert banner == [], "a refused zone reaches the error banner"
        assert any(
            r.levelno == logging.WARNING and r.name == "backend.api.system"
            for r in caplog.records
        ), "the refusal leaves no trace in errors.log"

    def test_a_known_zone_reaches_the_helper(self, client, spawn, localtime):
        localtime("Etc/UTC")
        spawn.script(returncode=0)

        response = client.put("/api/system/timezone", json={"timezone": "Asia/Singapore"})

        assert response.status_code == 200
        assert spawn.calls[0] == ("sudo", "-n", "/usr/local/bin/milo-set-timezone", "Asia/Singapore")

    def test_a_legacy_name_is_set_as_the_zone_it_links_to(
        self, client, spawn, localtime, tmp_path, monkeypatch
    ):
        """Chromium reports CLDR ids, `Asia/Calcutta` in India, which tzdata
        keeps only as a link line of tzdata.zi. Refused, a browser there never
        gave the unit its zone and the kiosk's Auto theme stayed light all day;
        set as given, the helper would refuse a name with no file behind it."""
        from backend.core.system import zone_coordinates

        links = tmp_path / "tzdata.zi"
        links.write_text("L Asia/Kolkata Asia/Calcutta\nL Etc/UTC UTC\n")
        monkeypatch.setattr(zone_coordinates, "ZONE_LINKS", str(links))
        localtime("Etc/UTC")
        spawn.script(returncode=0)

        response = client.put("/api/system/timezone", json={"timezone": "Asia/Calcutta"})

        assert response.status_code == 200
        assert spawn.calls == [("sudo", "-n", "/usr/local/bin/milo-set-timezone", "Asia/Kolkata")]

    def test_a_link_to_a_zone_the_list_does_not_offer_is_refused(
        self, client, spawn, localtime, tmp_path, monkeypatch
    ):
        """`UTC` is a link to `Etc/UTC`, which names no place and is the shipped
        default: resolved and set, a computer kept in UTC would mark the zone
        chosen and no browser could adopt one after it."""
        from backend.core.system import zone_coordinates

        links = tmp_path / "tzdata.zi"
        links.write_text("L Etc/UTC UTC\n")
        monkeypatch.setattr(zone_coordinates, "ZONE_LINKS", str(links))
        localtime("Etc/UTC")

        response = client.put("/api/system/timezone", json={"timezone": "UTC"})

        assert response.status_code == 400
        assert spawn.calls == []

    @pytest.mark.parametrize("country,zone", [("SG", "Asia/Singapore"), ("US", None), ("", None)])
    def test_the_kiosk_is_offered_the_zone_of_the_wifi_country(
        self, systemd, localtime, tmp_path, monkeypatch, country, zone
    ):
        """The kiosk's browser is this system and reports the shipped UTC, so the
        WiFi country the wizard asks for is what the kiosk adopts. None where the
        country keeps several clocks or none was chosen yet: the kiosk then
        leaves the zone to a phone or to Settings."""
        from backend.core.system import zone_coordinates

        table = tmp_path / "zone.tab"
        table.write_text(
            "SG\t+0117+10351\tAsia/Singapore\n"
            "US\t+404251-0740023\tAmerica/New_York\n"
            "US\t+340308-1181434\tAmerica/Los_Angeles\n"
        )
        monkeypatch.setattr(zone_coordinates, "COUNTRY_TABLE", str(table))
        stored = {"setup_completed": True, "wifi.country": country}
        settings = Mock()
        settings.get_setting = AsyncMock(side_effect=stored.get)
        app = FastAPI()
        app.include_router(create_system_router(systemd, settings_service=settings), prefix="/api/system")
        localtime("Etc/UTC")

        data = TestClient(app).get("/api/system/timezone").json()["data"]

        assert data["country_zone"] == zone

    def test_the_kiosk_is_offered_no_zone_while_the_wizard_runs(
        self, systemd, localtime, tmp_path, monkeypatch
    ):
        """The wizard's network step writes a country guessed from the UI
        language as it opens (French → FR), before anyone confirms it. Offered
        then, a kiosk reload in that window adopted Europe/Paris and marked it
        chosen, and a household in Quebec that corrected the country to CA kept
        a clock six hours off, with no browser able to hand it the right one."""
        from backend.core.system import zone_coordinates

        table = tmp_path / "zone.tab"
        table.write_text("FR\t+4852+00220\tEurope/Paris\n")
        monkeypatch.setattr(zone_coordinates, "COUNTRY_TABLE", str(table))
        stored = {"setup_completed": False, "wifi.country": "FR"}
        settings = Mock()
        settings.get_setting = AsyncMock(side_effect=stored.get)
        app = FastAPI()
        app.include_router(create_system_router(systemd, settings_service=settings), prefix="/api/system")
        localtime("Etc/UTC")

        client = TestClient(app)
        assert client.get("/api/system/timezone").json()["data"]["country_zone"] is None
        stored["setup_completed"] = True
        assert client.get("/api/system/timezone").json()["data"]["country_zone"] == "Europe/Paris"

    def test_a_new_zone_is_broadcast_with_its_point(self, systemd, spawn, localtime, tmp_path, monkeypatch):
        """The kiosk's `auto` theme reads sunset from the zone's point and never
        resyncs on its own; the zone is changed from another browser, so the
        point has to travel with the change or the kiosk keeps the old sun.

        The helper is a scripted process here, so the link is pointed at the
        new zone up front — the route reads the zone back the way it would
        after a real `milo-set-timezone`."""
        from backend.core.models.ws_events import SystemTimezoneChanged
        from backend.core.system import zone_coordinates

        table = tmp_path / "zone1970.tab"
        table.write_text("SG,MY\t+0117+10351\tAsia/Singapore\n")
        monkeypatch.setattr(zone_coordinates, "ZONE_TABLES", (str(table),))
        state_machine = Mock()
        state_machine.broadcast = AsyncMock()
        app = FastAPI()
        app.include_router(create_system_router(systemd, state_machine=state_machine), prefix="/api/system")
        localtime("Asia/Singapore")
        spawn.script(returncode=0)

        response = TestClient(app).put("/api/system/timezone", json={"timezone": "Asia/Singapore"})

        assert response.status_code == 200
        state_machine.broadcast.assert_awaited_once()
        event = state_machine.broadcast.await_args.args[0]
        assert isinstance(event, SystemTimezoneChanged)
        assert (event.timezone, event.latitude, event.longitude) == ("Asia/Singapore", 1.2833, 103.85)

    def test_a_helper_failure_broadcasts_nothing(self, systemd, spawn, localtime):
        state_machine = Mock()
        state_machine.broadcast = AsyncMock()
        app = FastAPI()
        app.include_router(create_system_router(systemd, state_machine=state_machine), prefix="/api/system")
        localtime("Etc/UTC")
        spawn.script(returncode=1, stderr=b"Unknown timezone")

        TestClient(app).put("/api/system/timezone", json={"timezone": "Asia/Singapore"})

        state_machine.broadcast.assert_not_awaited()

    def test_a_new_zone_is_handed_to_every_satellite(self, systemd, spawn, localtime):
        """A satellite has no browser to adopt a zone from: the server's change is its only one."""
        satellites = Mock()
        satellites.push_all = AsyncMock()
        app = FastAPI()
        app.include_router(
            create_system_router(systemd, satellite_timezone_service=satellites), prefix="/api/system"
        )
        localtime("Asia/Singapore")
        spawn.script(returncode=0)

        response = TestClient(app).put("/api/system/timezone", json={"timezone": "Asia/Singapore"})

        assert response.status_code == 200
        satellites.push_all.assert_awaited_once_with()

    def test_a_helper_failure_hands_nothing_to_the_satellites(self, systemd, spawn, localtime):
        satellites = Mock()
        satellites.push_all = AsyncMock()
        app = FastAPI()
        app.include_router(
            create_system_router(systemd, satellite_timezone_service=satellites), prefix="/api/system"
        )
        localtime("Etc/UTC")
        spawn.script(returncode=1, stderr=b"Unknown timezone")

        TestClient(app).put("/api/system/timezone", json={"timezone": "Asia/Singapore"})

        satellites.push_all.assert_not_awaited()

    def test_the_production_router_hands_a_change_to_the_satellites(self, spawn, localtime, monkeypatch):
        """The service is optional and the route answers the same without it, so
        a `main.py` that stopped passing it would leave every test above green
        while no change of the zone reached a satellite again."""
        from backend.dependencies import get_service

        push_all = AsyncMock()
        monkeypatch.setattr(get_service("satellite_timezone_service"), "push_all", push_all)
        monkeypatch.setattr(main.state_machine, "broadcast", AsyncMock())
        app = FastAPI()
        app.include_router(main.system_router, prefix="/api/system")
        localtime("Asia/Singapore")
        spawn.script(returncode=0)

        response = TestClient(app).put("/api/system/timezone", json={"timezone": "Asia/Singapore"})

        assert response.status_code == 200
        push_all.assert_awaited_once_with()

    def test_a_helper_failure_is_a_500_and_not_a_success(self, client, spawn, localtime):
        localtime("Etc/UTC")
        spawn.script(returncode=1, stderr=b"Unknown timezone")

        response = client.put("/api/system/timezone", json={"timezone": "Asia/Singapore"})

        assert response.status_code == 500


class TestDaylightLocation:
    """`GET /api/system/daylight-location` — where the kiosk's automatic theme
    reads sunset from."""

    @pytest.fixture
    def tables(self, tmp_path, monkeypatch):
        """The two tz tables, relocated and written by the test."""
        from backend.core.system import zone_coordinates

        primary = tmp_path / "zone1970.tab"
        legacy = tmp_path / "zone.tab"
        primary.write_text(
            "# comment\nFR,MC\t+4852+00220\tEurope/Paris\n"
            "BE,LU,NL\t+5050+00420\tEurope/Brussels\n"
        )
        legacy.write_text("NL\t+5222+00454\tEurope/Amsterdam\n")
        monkeypatch.setattr(zone_coordinates, "ZONE_TABLES", (str(primary), str(legacy)))

    def test_the_zone_in_force_answers_with_its_point(self, client, localtime, tables):
        """The zone is the one `/etc/localtime` follows, the same reading
        `GET /timezone` makes — so the sun moves when the timezone does."""
        localtime("Europe/Paris")

        body = client.get("/api/system/daylight-location").json()

        assert body == {
            "status": "success",
            "latitude": 48.8667,
            "longitude": 2.3333,
            "timezone": "Europe/Paris",
        }

    def test_a_zone_merged_out_of_zone1970_is_found_in_zone_tab(self, client, localtime, tables):
        """Europe/Amsterdam is still a zone a user picks, but zone1970.tab
        folded it into Brussels: without the second table the Netherlands
        would never get a dark theme."""
        localtime("Europe/Amsterdam")

        body = client.get("/api/system/daylight-location").json()

        assert (body["latitude"], body["longitude"]) == (52.3667, 4.9)

    def test_a_zone_with_no_point_answers_nulls(self, client, localtime, tables):
        """UTC has no city; the frontend reads null as always-day."""
        localtime("Etc/UTC")

        body = client.get("/api/system/daylight-location").json()

        assert body["status"] == "success"
        assert body["latitude"] is None and body["longitude"] is None
        assert body["timezone"] == "Etc/UTC"


class TestOtherMiloRelay:
    """`POST /other-milo/{reset-setup,shutdown}` — the buttons on the other
    unit's card in the "Other Milō detected" takeover. What breaks when these
    fail: a refusal reaches the screen as a 500, or a press reads as done while
    nothing was sent."""

    @staticmethod
    def _client(identity):
        app = FastAPI()
        app.include_router(create_system_router(Mock(), unit_identity_service=identity), prefix="/api/system")
        return TestClient(app)

    @pytest.mark.parametrize("path, action", [("reset-setup", "reset-setup"), ("shutdown", "shutdown")])
    def test_each_button_relays_its_own_action(self, path, action):
        identity = Mock()
        identity.ask_other = AsyncMock()
        response = self._client(identity).post(f"/api/system/other-milo/{path}")
        assert response.status_code == 200
        identity.ask_other.assert_awaited_once_with(action)

    @pytest.mark.parametrize("status", [409, 502])
    def test_a_relay_that_failed_answers_its_own_status(self, status):
        from backend.core.system.identity import OtherMiloUnreachable

        identity = Mock()
        identity.ask_other = AsyncMock(side_effect=OtherMiloUnreachable("milo.local refused", status))
        response = self._client(identity).post("/api/system/other-milo/shutdown")
        assert response.status_code == status
        assert response.json()["detail"] == "milo.local refused"
