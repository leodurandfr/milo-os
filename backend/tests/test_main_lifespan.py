"""The lifespan itself: what the boot does after the services are wired, and the
order the shutdown table encodes.

`run_teardown` was already tested; `lifespan` was not — its 26 lines had never
run. Four things live only there:

* **the join.** Startup is not complete until `init_task` has finished; yielding
  earlier serves the first HTTP request over a half-wired graph.
* **the lingering-unit sweep's place.** Source units carry `BindsTo=milo-backend`,
  so systemd restarts them *with* the backend, and a unit left running holds
  `hw:Loopback,0,0` against the first source the user picks. The backend is
  Type=notify and those units are ordered after it, so their starts are held
  until READY=1: the sweep runs once READY=1 is out, not in the lifespan, and
  a MENU press during init selects a source whose unit it must leave up; what
  it stops is tested on the machine.
* **the shutdown table's ORDER**, whose reasoning is a paragraph of comment in
  `main.py` and was asserted nowhere: the registry's producer is silenced first,
  then the two entries that WRITE, and only then CamillaDSP — the entry most
  likely to block on a daemon going down with us.
* **the startup failure arm**, which must re-raise so systemd sees a failed unit
  instead of an app answering over a graph that never came up.

Everything the lifespan touches is a module global of `backend.main`, so the
doubles are installed there. `initialize_services` is doubled too: the real one
runs every service's `initialize()`, which on this machine means pyudev, D-Bus,
mpv, Navidrome and CamillaDSP on 127.0.0.1:1234.
"""
import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

import backend.main as main
from backend.core.models.audio_state import AudioSource
from backend.core.state import AudioStateMachine
from backend.core.system import boot_count
from backend.tests.architecture.test_service_wiring import hardware_controllers_with_cleanup
from backend.tests.golden.harness import settle
from backend.tests.test_audio_state_machine import Systemd, unit_source


class RanTheRealBoot(BaseException):
    """Raised if the real `initialize_services` is reached.

    `BaseException` because `lifespan` wraps its whole startup in
    `except Exception`, which would log the breach and re-raise it as an
    ordinary startup failure — green run, real graph half-built.
    """


@pytest.fixture
def boot(monkeypatch, tmp_path):
    """Replace every module global the lifespan reads, and forbid the real boot.

    Returns the shutdown-order log plus the handful of doubles the tests drive.
    """
    import backend.dependencies as deps

    def _refuse_to_build(name):
        raise RanTheRealBoot(
            f"the real factory built {name!r}: its initialize() reaches this "
            "machine's pyudev, D-Bus, mpv, Navidrome and CamillaDSP"
        )

    # Two nets, and the second is the one that matters. The double below stands
    # in for the boot; this makes the REAL boot unable to build anything if a
    # test ever replaces the double with something that calls through.
    monkeypatch.setattr(deps, "_create_service", _refuse_to_build)
    monkeypatch.setattr(main, "initialize_services", AsyncMock())
    monkeypatch.setattr(main, "get_init_task", lambda: None)
    # Written once the app listens.
    monkeypatch.setattr(boot_count, "OK_FILE", str(tmp_path / "boot-ok"))

    order: list = []

    def _torn_down(name):
        svc = MagicMock(name=name)

        async def _cleanup():
            order.append(name)

        svc.cleanup = _cleanup
        svc.shutdown = _cleanup
        return svc

    state_machine = MagicMock()
    state_machine.stop_lingering_units = AsyncMock()
    state_machine.cleanup = MagicMock()
    state_machine.start_inactivity_monitor = MagicMock()

    systemd = MagicMock()

    network = MagicMock()
    network.evaluate_reachability = AsyncMock()
    network.cleanup = _torn_down("network").cleanup

    ws_log_handler = MagicMock()

    named = {}
    for name in (
        "snapcast_websocket_service", "client_registry_service", "volume_service",
        "camilladsp_service", "equalizer_proxy_service", "levels_monitor",
        "screen_controller", "bt_remote_controller", "ir_remote_controller",
        "fan_controller", "routing_service", "crossover_service",
        "rotary_controller",
    ):
        named[name] = _torn_down(name)
        monkeypatch.setattr(main, name, named[name])

    monkeypatch.setattr(main, "state_machine", state_machine)
    monkeypatch.setattr(main, "systemd_manager", systemd)
    monkeypatch.setattr(main, "network_service", network)
    monkeypatch.setattr(main, "settings_service", MagicMock())
    monkeypatch.setattr(main, "_ws_log_handler", ws_log_handler)
    # Read once the socket listens: no journal, nothing to commit or resume.
    updates = MagicMock()
    updates.milo_update_state = MagicMock(return_value=None)
    updates.run_post_commit = AsyncMock()
    updates.release_stale_inhibitor = AsyncMock()
    monkeypatch.setattr(main, "update_service", updates)
    ready = []
    monkeypatch.setattr(main, "_sd_notify", lambda message: ready.append(message) or True)

    by_service_name = {
        "pending_clients_service": _torn_down("pending_clients"),
        "calibration_service": _torn_down("calibration"),
        "mac_link_calibration_service": _torn_down("mac_link_calibration"),
        "connectivity_service": _torn_down("connectivity"),
        "hostname_conflict_service": _torn_down("hostname_conflict"),
        "unit_identity_service": _torn_down("unit_identity"),
        "push_service": _torn_down("push_service"),
        "apns_client": _torn_down("apns"),
        "journal_retention_service": _torn_down("journal_retention"),
        "update_availability_service": _torn_down("update_availability"),
        "install_service": _torn_down("installs"),
    }
    music_library = MagicMock()
    music_library.shares = _torn_down("music_library_shares")
    by_service_name["music_library_source"] = music_library
    satellites = MagicMock()
    satellites.get_server_version = AsyncMock(return_value="v0.1.1-12-g84ea873f")
    by_service_name["satellite_update_service"] = satellites
    monkeypatch.setattr(main, "get_service", lambda n: by_service_name[n])

    return {
        "order": order,
        "state_machine": state_machine,
        "systemd": systemd,
        "network": network,
        "ws_log_handler": ws_log_handler,
        "named": named,
        "satellites": satellites,
        "updates": updates,
        "ready": ready,
        "monkeypatch": monkeypatch,
    }


async def _run_lifespan(boot):
    async with main.lifespan(MagicMock()):
        pass


class TestStartup:
    """What has to have happened before the first request is served."""

    async def test_the_services_are_joined_before_the_app_starts_serving(self, boot):
        """`init_async` is a task, not an await inside `initialize_services`.

        Not joined, `lifespan` yields while the sources are still initialising:
        FastAPI starts accepting, and the first `GET /api/audio/state` reads a
        state machine with no sources registered yet.
        """
        joined = []

        async def _init_task_body():
            await asyncio.sleep(0)
            joined.append("init")

        task = asyncio.create_task(_init_task_body())
        boot["monkeypatch"].setattr(main, "get_init_task", lambda: task)

        async with main.lifespan(MagicMock()):
            assert joined == ["init"]

    async def test_a_boot_with_no_init_task_still_starts(self, boot):
        """`get_init_task()` answers None until `initialize_services` has run.

        Awaited unconditionally, a boot that bailed before STEP 4 would raise
        `TypeError: object NoneType can't be used in 'await'` on top of whatever
        actually went wrong, hiding it.
        """
        await _run_lifespan(boot)

        boot["state_machine"].start_inactivity_monitor.assert_called_once()
        boot["state_machine"].start_clock_step_watch.assert_called_once()

    async def test_a_source_selected_during_init_keeps_its_unit(self, boot):
        """The IR listener is live once `init_async` has started it, before the
        join: a MENU press in that window selects the next dock source, whose
        unit is up when the sweep looks.

        Swept with the rest, the screen said Spotify while the speaker was gone
        from the phone's Connect list, and re-selecting Spotify answered
        "Already on source" — only another source brought it back.

        Its start is held until READY=1, as systemd holds a start ordered
        After= a Type=notify unit still starting. Swept inside the lifespan,
        the sweep waited for the transition lock that start sits in, and the
        lifespan for the sweep: READY=1 never came before the start's own
        timeout failed the source.
        """
        systemd = Systemd(up={"milo-radio.service"})
        systemd.start_held = asyncio.Event()
        machine = AudioStateMachine()
        machine.register_source(AudioSource.RADIO, unit_source(systemd, "milo-radio.service"))
        machine.register_source(AudioSource.SPOTIFY, unit_source(systemd, "milo-spotify.service"))
        boot["monkeypatch"].setattr(main, "state_machine", machine)
        boot["monkeypatch"].setattr(main, "systemd_manager", systemd)
        boot["monkeypatch"].setattr(
            main, "_sd_notify", lambda message: systemd.start_held.set() or True
        )

        async def _menu_press_during_init():
            await asyncio.sleep(0)
            await machine.transition_to_source(AudioSource.SPOTIFY)

        menu = asyncio.create_task(_menu_press_during_init())
        await asyncio.sleep(0)  # the press is in, its start held
        boot["monkeypatch"].setattr(main, "get_init_task", lambda: None)

        lifespan = main.lifespan(MagicMock())
        entered = asyncio.create_task(lifespan.__aenter__())
        await settle()
        assert entered.done(), "the lifespan waited on a start held until READY=1"
        await entered

        main.mark_listening()
        await settle()
        await menu
        assert systemd.calls == [
            "start milo-spotify.service", "stop milo-radio.service",
        ]
        assert systemd.active["milo-spotify.service"] is True
        assert machine.system_state.active_source == AudioSource.SPOTIFY
        await lifespan.__aexit__(None, None, None)

    async def test_the_sweep_runs_once_ready_was_sent(self, boot):
        """Not before READY=1: milo-bluealsa and milo-bluealsa-aplay, which
        systemd starts at boot, and a source unit a backend restart brings
        back, are ordered after the backend, so until READY=1 they are down
        with their start queued. A sweep then reads them `inactive`, spares
        them, and they come up a moment later holding the loopback.

        What the sweep stops is the machine's to answer
        (`test_audio_state_machine.py::TestLingeringUnitSweep`).
        """
        steps = []
        boot["monkeypatch"].setattr(
            main, "_sd_notify", lambda message: steps.append(message) or True
        )
        boot["state_machine"].stop_lingering_units = AsyncMock(
            side_effect=lambda _systemd: steps.append("sweep")
        )

        async with main.lifespan(MagicMock()):
            await settle()
            assert steps == [], "READY=1 and the sweep wait for the socket to listen"
            main.mark_listening()
            await settle()

        assert steps == [b"READY=1", "sweep"]
        boot["state_machine"].stop_lingering_units.assert_awaited_once_with(boot["systemd"])

    async def test_the_error_banner_is_armed_with_the_state_machine(self, boot):
        """`WebSocketLogHandler` is attached to the `backend` logger at import,
        but it can only broadcast once it has the machine. Unarmed, every
        backend ERROR is journalled and none of them reaches the UI banner."""
        await _run_lifespan(boot)

        boot["ws_log_handler"].set_state_machine.assert_called_once_with(
            boot["state_machine"]
        )

    async def test_the_inactivity_monitor_is_started_by_the_boot(self, boot):
        """Nothing else starts it, and it is what returns the appliance to NONE
        after a source is left idle — the state the screen sleeps on."""
        await _run_lifespan(boot)

        boot["state_machine"].start_inactivity_monitor.assert_called_once()
        boot["state_machine"].start_clock_step_watch.assert_called_once()

    async def test_the_clock_step_watch_is_up_before_any_source_starts(self, boot):
        """The kernel reports a step of the wall clock once, to a timerfd that
        exists when it lands, and timesyncd's boot step came 5-7 s after the
        end of the init join on four boots measured. Armed after the join, a
        slower init or a faster NTP answer lets a source that started during
        init keep its pre-step anchor, with nothing in the journal to say so.
        Armed first, a step before any source plays finds none to re-date."""
        steps = []

        async def _init_task_body():
            await asyncio.sleep(0)
            steps.append("init")

        task = asyncio.create_task(_init_task_body())
        boot["monkeypatch"].setattr(main, "get_init_task", lambda: task)
        boot["monkeypatch"].setattr(
            main, "initialize_services", AsyncMock(side_effect=lambda: steps.append("services"))
        )
        boot["state_machine"].start_clock_step_watch = MagicMock(
            side_effect=lambda: steps.append("watch")
        )

        await _run_lifespan(boot)

        assert steps == ["watch", "services", "init"]

    async def test_the_schema_names_the_build_the_unit_runs(self, boot):
        """`info.version` of /api/openapi.json is what an integrator quotes in a
        report, and the release notes are read against it; FastAPI's own default
        reads "0.1.0" on every unit, whatever it runs."""
        app = MagicMock()

        async with main.lifespan(app):
            pass

        assert app.version == "v0.1.1-12-g84ea873f"

    async def test_a_unit_that_cannot_run_git_still_starts(self, boot):
        """The version is a label on the schema: a missing git binary costs it,
        never the boot."""
        boot["satellites"].get_server_version = AsyncMock(side_effect=FileNotFoundError("git"))
        app = MagicMock(version="0.1.0")

        async with main.lifespan(app):
            pass

        assert app.version == "0.1.0"
        boot["state_machine"].start_inactivity_monitor.assert_called_once()
        boot["state_machine"].start_clock_step_watch.assert_called_once()

    async def test_reachability_is_evaluated_once_the_graph_is_up(self, boot):
        """A unit powered on with no network has no other way to be reached, and
        the wizard is behind that access point.

        Called with no arguments on purpose: this used to be
        `maybe_start_hotspot(settings_service)`, i.e. the network layer asking
        the settings layer whether setup was finished. That coupling *was* the
        bug — an AP gated on `setup_completed` cannot come back for a unit whose
        saved WiFi password turns out to be wrong.
        """
        await _run_lifespan(boot)

        boot["network"].evaluate_reachability.assert_awaited_once_with()

    async def test_a_failed_startup_is_logged_and_re_raised(self, boot, caplog):
        """Swallowed, uvicorn would start serving over a graph that never came up
        and systemd would report the unit healthy — the failure mode with no
        symptom except that nothing works.
        """
        async def _boom():
            raise RuntimeError("settings.json unreadable")

        boot["monkeypatch"].setattr(main, "initialize_services", _boom)

        with caplog.at_level(logging.ERROR):
            with pytest.raises(RuntimeError, match="settings.json unreadable"):
                await _run_lifespan(boot)

        assert "Application startup failed" in caplog.text

    async def test_a_startup_that_failed_runs_no_teardown(self, boot):
        """The context manager never yields, so the shutdown half is unreachable.

        Stated because the alternative is worse than it looks: tearing down
        services that were never initialised would call `cleanup()` on
        half-constructed objects while the operator is reading the startup error.
        """
        async def _boom():
            raise RuntimeError("nope")

        boot["monkeypatch"].setattr(main, "initialize_services", _boom)

        with pytest.raises(RuntimeError):
            await _run_lifespan(boot)

        assert boot["order"] == []


class TestShutdownTable:
    """The order the shutdown comment argues for, asserted.

    Each entry is isolated and bounded by `run_teardown`, so order is no longer
    about one hang denying the rest — it is about *state*: two of these entries
    write to disk, and one of them mutates what the other is about to flush.
    """

    async def test_the_registry_producer_is_silenced_before_the_flushes(self, boot):
        """`snapcast_websocket` is what MUTATES the registry.

        Flushing before its loop is cancelled leaves a debounce armed that
        nothing then gets to fire, so the last multiroom change is written by
        nobody and is gone at the next boot.
        """
        await _run_lifespan(boot)

        order = boot["order"]
        assert order.index("snapcast_websocket_service") < order.index("client_registry_service")
        assert order.index("snapcast_websocket_service") < order.index("volume_service")

    async def test_the_two_writers_flush_before_camilladsp(self, boot):
        """They used to sit behind it — the entry most likely to block on a
        daemon going down with us. `client_registry` and `volume` are the only
        two that WRITE (pending multiroom state, pending volume), and systemd's
        TimeoutStopSec is 10 s for the whole shutdown.
        """
        await _run_lifespan(boot)

        order = boot["order"]
        assert order.index("client_registry_service") < order.index("camilladsp_service")
        assert order.index("volume_service") < order.index("camilladsp_service")

    async def test_the_state_machine_is_cleaned_before_the_table_runs(self, boot):
        """It owns the inactivity monitor task, which can still fire a transition.

        A transition starting while the sources are being torn down would start a
        unit the shutdown has already stopped.
        """
        calls = []
        boot["state_machine"].cleanup = MagicMock(side_effect=lambda: calls.append("machine"))

        await _run_lifespan(boot)

        assert calls == ["machine"]
        assert boot["order"], "the teardown table did not run"

    async def test_every_service_with_a_cleanup_is_in_the_table(self, boot):
        """A `cleanup()` nobody calls is not a cleanup — and the AST guardrail in
        `test_service_wiring` proves the CALL is written here for the `core/`
        and `hardware/` services, never that the table is reached. This is the
        executed half of that pair, for the entries the fixture doubles only:
        a new entry with no double runs its real cleanup and logs nothing, so
        the set below cannot see it — the next test covers the controllers.
        """
        await _run_lifespan(boot)

        assert set(boot["order"]) == {
            "snapcast_websocket_service", "client_registry_service", "volume_service",
            "camilladsp_service", "pending_clients", "calibration",
            "mac_link_calibration", "equalizer_proxy_service",
            "levels_monitor", "screen_controller", "bt_remote_controller",
            "ir_remote_controller", "fan_controller", "connectivity", "network",
            "crossover_service", "hostname_conflict", "unit_identity",
            "music_library_shares", "rotary_controller", "apns", "push_service",
            "journal_retention", "update_availability", "installs",
        }

    async def test_every_hardware_controller_is_torn_down(self, boot):
        """The hardware controllers have no owner but main.py's table: a fan left
        out keeps the kernel governor disabled at its last duty after the
        backend exits. The names come from the registry, so a sixth controller
        fails here until the fixture doubles it — checked before the lifespan
        runs, since an undoubled one would run its real cleanup on this host —
        and the table is seen reaching it.
        """
        controllers = set(hardware_controllers_with_cleanup())
        undoubled = sorted(controllers - set(boot["named"]))
        assert not undoubled, f"double these in the boot fixture: {undoubled}"

        await _run_lifespan(boot)

        missing = sorted(controllers - set(boot["order"]))
        assert not missing, f"hardware controllers never torn down: {missing}"

    async def test_a_unit_with_no_encoder_tears_down_without_one(self, boot):
        """`rotary_controller` is None on a unit with no encoder — the creator
        answers None on purpose. Appended unconditionally, every such unit would
        raise `AttributeError` on shutdown, inside a teardown entry that logs and
        moves on, so the failure would be a line in a journal nobody reads.
        """
        boot["monkeypatch"].setattr(main, "rotary_controller", None)

        await _run_lifespan(boot)

        assert "rotary_controller" not in boot["order"]
        assert "fan_controller" in boot["order"]

    async def test_one_cleanup_that_raises_does_not_deny_the_rest(self, boot):
        """The property `run_teardown` exists for, stated end to end rather than
        on the helper alone: a daemon already gone is the normal case for
        CamillaDSP, and the flushes before it must still have happened.
        """
        async def _boom():
            raise RuntimeError("daemon already gone")

        boot["named"]["camilladsp_service"].cleanup = _boom

        await _run_lifespan(boot)

        assert "volume_service" in boot["order"]
        assert "crossover_service" in boot["order"]
