# backend/tests/test_install_service.py
"""InstallService — the components the image leaves to the unit (core/installs/).

The outside world is stood in for: the installer is UpdateService's public
`install_validated` (here a double that lays the component's file down, or
does not), the link is a connectivity level with its listener, the Dock is the
settings' `dock.enabled_apps`, and the state machine is a double whose calls
are what the service owes it. The component's presence is a real file under
tmp_path, so "installed" is what the service reads off the disk, never what
the double answered.

What breaks when these fail: a freshly flashed unit whose Spotify never
appears (nothing queued at start, or never again once the link came back), a
unit hammering GitHub in a loop after a failed download, three installs at
once on a unit that is playing, or a selection that waits behind Tidal's
264 MB while it asked for go-librespot's 6.
"""
import asyncio
from pathlib import Path
from typing import Callable, List
from unittest.mock import AsyncMock, Mock

import pytest

from backend.core.installs.registry import COMPONENTS, Component, Installer
from backend.core.installs.service import MILO_PROGRAM, InstallService
from backend.core.models.audio_state import AudioSource, ConnectivityLevel


class Link:
    """The connectivity service as the install service sees it."""

    def __init__(self, level: ConnectivityLevel):
        self.level = level
        self._listeners: List[Callable] = []

    def add_level_listener(self, listener):
        self._listeners.append(listener)

    def comes_back(self):
        self.level = ConnectivityLevel.FULL
        for listener in self._listeners:
            listener(ConnectivityLevel.FULL)


class Installs:
    """UpdateService.install_validated: lays the component's file down unless
    told to fail, and can be held open to see what runs meanwhile."""

    def __init__(self, components):
        self.markers = {c.key: Path(c.marker) for c in components}
        self.calls: List[str] = []
        self.failing = set()
        self.raising = set()
        self.held = {}

    def hold(self, key):
        self.held[key] = asyncio.Event()
        return self.held[key]

    async def install_validated(self, key):
        self.calls.append(key)
        if key in self.held:
            await self.held[key].wait()
        if key in self.raising:
            raise OSError("connection reset")
        if key in self.failing:
            return {"success": False, "error": "checksum mismatch"}
        self.markers[key].write_text("binary")
        return {"success": True}


def components(tmp_path, *sources):
    return tuple(
        Component(key=f"daemon-{s.value}", source=s, installer=Installer.RELEASE_BINARY,
                  marker=str(tmp_path / f"daemon-{s.value}"))
        for s in sources
    )


class Updates:
    """UpdateService as the install service sees it: the first install, and
    the listener its update flows tell."""

    def __init__(self, installs):
        self.install_validated = AsyncMock(side_effect=installs.install_validated)
        self._listeners = []

    def add_program_update_listener(self, listener):
        self._listeners.append(listener)

    def tell(self, key, running):
        for listener in self._listeners:
            listener(key, running)


def make(tmp_path, mock_settings_service, *, sources=(AudioSource.SPOTIFY,),
         dock=("spotify",), level=ConnectivityLevel.FULL, clock_set=True):
    comps = components(tmp_path, *sources)
    mock_settings_service._storage["dock.enabled_apps"] = list(dock)
    installs = Installs(comps)
    updates = Updates(installs)
    installs.updates = updates
    link = Link(level)
    timesync = tmp_path / "timesync"
    timesync.mkdir()
    if clock_set:
        (timesync / "synchronized").touch()
    service = InstallService(mock_settings_service, updates, link, components=comps, timesync_dir=timesync)
    machine = Mock(transition_to_source=AsyncMock(return_value=True), publish_state=AsyncMock())
    service.set_state_machine(machine)
    return service, installs, link, machine


async def until(predicate, timeout=2.0):
    """Wait for what the service's own tasks (and to_thread reads) settle on."""
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.005)


async def idle(service):
    """Let every task the service spawned run out, then end it."""
    for _ in range(20):
        await asyncio.sleep(0.005)
    await service.cleanup()


async def test_the_registry_names_files_the_catalog_installs():
    """Each component's marker is where its catalog entry installs the binary:
    a marker elsewhere reads "missing" forever, and the queue reinstalls it at
    every start."""
    from backend.core.updates.catalog import PROGRAMS
    assert COMPONENTS, "the registry is empty"
    for component in COMPONENTS:
        if component.installer is Installer.RELEASE_BINARY:
            assert component.marker == PROGRAMS[component.key]["binary_path"]
            assert "asset_url" in PROGRAMS[component.key]
        if component.installer is Installer.PYTHON_VENV:
            assert component.marker.startswith(PROGRAMS[component.key]["venv_path"] + "/")


async def test_an_install_waits_for_the_clock_and_then_runs(tmp_path, mock_settings_service, monkeypatch):
    """Tried on the image's date, TLS refuses GitHub's certificate and the app
    reads "download failed" until its owner selects it, with nothing wrong."""
    monkeypatch.setattr("backend.core.installs.service.CLOCK_POLL_S", 0.005)
    service, installs, _, _ = make(tmp_path, mock_settings_service, clock_set=False)
    await service.initialize()
    for _ in range(10):
        await asyncio.sleep(0.005)
    assert installs.calls == []
    assert service.reason(AudioSource.SPOTIFY) == "installing"

    (tmp_path / "timesync" / "synchronized").touch()
    await until(lambda: service.reason(AudioSource.SPOTIFY) is None)
    assert installs.calls == ["daemon-spotify"]
    await idle(service)


async def test_a_clock_nobody_sets_does_not_hold_the_installs_for_good(
        tmp_path, mock_settings_service, monkeypatch):
    """A network that blocks NTP."""
    monkeypatch.setattr("backend.core.installs.service.CLOCK_POLL_S", 0.005)
    monkeypatch.setattr("backend.core.installs.service.CLOCK_GRACE_S", 0.02)
    service, installs, _, _ = make(tmp_path, mock_settings_service, clock_set=False)
    await service.initialize()
    await until(lambda: installs.calls == ["daemon-spotify"])
    await idle(service)


async def test_a_missing_component_the_dock_wants_is_installed_at_start(tmp_path, mock_settings_service):
    service, installs, _, machine = make(tmp_path, mock_settings_service)

    await service.initialize()
    await until(lambda: machine.transition_to_source.await_count == 1)
    await idle(service)

    assert installs.calls == ["daemon-spotify"]
    assert service.reason(AudioSource.SPOTIFY) is None
    # The source is selected again only where its failed start is still the
    # state: the transition decides that, under its lock, from this guard.
    machine.transition_to_source.assert_awaited_once_with(
        AudioSource.SPOTIFY, expected_source=AudioSource.SPOTIFY
    )


async def test_a_component_already_there_is_left_alone(tmp_path, mock_settings_service):
    service, installs, _, machine = make(tmp_path, mock_settings_service)
    Path(installs.markers["daemon-spotify"]).write_text("binary")

    await service.initialize()
    await idle(service)

    assert installs.calls == []
    assert service.reason(AudioSource.SPOTIFY) is None
    assert await service.ensure(AudioSource.SPOTIFY) is True


async def test_a_component_no_dock_app_wants_is_not_installed(tmp_path, mock_settings_service):
    service, installs, _, _ = make(tmp_path, mock_settings_service, dock=())

    await service.initialize()
    await idle(service)

    assert installs.calls == []
    assert service.reason(AudioSource.SPOTIFY) is None


async def test_enabling_its_app_in_the_dock_installs_it(tmp_path, mock_settings_service):
    service, installs, _, _ = make(tmp_path, mock_settings_service, dock=())
    await service.initialize()

    service.want(["spotify"])
    await until(lambda: installs.calls)
    await idle(service)

    assert installs.calls == ["daemon-spotify"]


async def test_a_dock_enable_before_the_first_read_installs_nothing_there(
        tmp_path, mock_settings_service):
    """The Dock answers from boot, before the service has looked at the disk:
    a component asked for then may be there already, and is not reinstalled
    under a daemon that may be running it."""
    service, installs, _, _ = make(tmp_path, mock_settings_service)
    Path(installs.markers["daemon-spotify"]).write_text("binary")

    service.want(["spotify"])
    await service.initialize()
    await idle(service)

    assert installs.calls == []


async def test_nothing_installs_offline_and_the_link_coming_back_starts_it(tmp_path, mock_settings_service):
    """A unit started without internet waits, says `installing` (under the
    `no_internet` the link puts first), and installs once the link is back."""
    service, installs, link, _ = make(tmp_path, mock_settings_service, level=ConnectivityLevel.NONE)

    await service.initialize()
    await idle(service)
    assert installs.calls == []
    assert service.reason(AudioSource.SPOTIFY) == "installing"

    link.comes_back()
    await until(lambda: service.reason(AudioSource.SPOTIFY) is None)
    await idle(service)
    assert installs.calls == ["daemon-spotify"]


@pytest.mark.parametrize("how", ["failing", "raising"])
async def test_a_failed_install_says_so_and_waits_for_the_next_trigger(
        tmp_path, mock_settings_service, how):
    """No retry loop: a failed download is tried again when something asks —
    the link coming back here — never on a timer of its own."""
    service, installs, link, machine = make(tmp_path, mock_settings_service)
    getattr(installs, how).add("daemon-spotify")

    await service.initialize()
    await until(lambda: service.reason(AudioSource.SPOTIFY) == "download_failed")
    await idle(service)
    assert installs.calls == ["daemon-spotify"]
    machine.transition_to_source.assert_not_awaited()

    getattr(installs, how).clear()
    link.comes_back()
    await until(lambda: service.reason(AudioSource.SPOTIFY) is None)
    await idle(service)
    assert installs.calls == ["daemon-spotify", "daemon-spotify"]


async def test_an_install_a_milo_update_refused_runs_once_the_update_ends(
        tmp_path, mock_settings_service):
    """A Milō update holds every install while it runs, and the first start of
    a system update's new slot — which carries no go-librespot — meets its
    trial. Measured on Bureau (v0.1.7 -> v0.1.8): Spotify read "download
    failed" until the next boot, since no other trigger came. The update's end
    is that trigger."""
    service, installs, _, _ = make(tmp_path, mock_settings_service)
    installs.failing.add("daemon-spotify")

    await service.initialize()
    await until(lambda: service.reason(AudioSource.SPOTIFY) == "download_failed")

    installs.failing.clear()
    installs.updates.tell(MILO_PROGRAM, True)
    await asyncio.sleep(0.02)
    assert installs.calls == ["daemon-spotify"], "the start of a Milō update is no trigger"

    installs.updates.tell(MILO_PROGRAM, False)
    await until(lambda: service.reason(AudioSource.SPOTIFY) is None)
    await idle(service)
    assert installs.calls == ["daemon-spotify", "daemon-spotify"]


async def test_a_selection_finds_it_missing_and_puts_it_first(tmp_path, mock_settings_service):
    """The source selected is the one waited for: it overtakes what the
    registry's order put ahead of it, behind only the install running."""
    sources = (AudioSource.SPOTIFY, AudioSource.QOBUZ, AudioSource.TIDAL)
    service, installs, _, _ = make(
        tmp_path, mock_settings_service, sources=sources, dock=("spotify", "qobuz", "tidal"),
    )
    first = installs.hold("daemon-spotify")

    await service.initialize()
    await until(lambda: installs.calls == ["daemon-spotify"])
    assert service.reason(AudioSource.SPOTIFY) == "installing"

    assert await service.ensure(AudioSource.TIDAL) is False
    first.set()
    await until(lambda: len(installs.calls) == 3)
    await idle(service)

    assert installs.calls == ["daemon-spotify", "daemon-tidal", "daemon-qobuz"]


async def test_one_install_at_a_time(tmp_path, mock_settings_service):
    sources = (AudioSource.SPOTIFY, AudioSource.QOBUZ)
    service, installs, _, _ = make(
        tmp_path, mock_settings_service, sources=sources, dock=("spotify", "qobuz"),
    )
    first = installs.hold("daemon-spotify")

    await service.initialize()
    await until(lambda: installs.calls)
    for _ in range(20):
        await asyncio.sleep(0.005)
    assert installs.calls == ["daemon-spotify"]
    assert service.reason(AudioSource.QOBUZ) == "installing"

    first.set()
    await until(lambda: len(installs.calls) == 2)
    await idle(service)


async def test_a_selection_while_it_installs_queues_it_no_second_time(tmp_path, mock_settings_service):
    service, installs, _, _ = make(tmp_path, mock_settings_service)
    held = installs.hold("daemon-spotify")

    await service.initialize()
    await until(lambda: installs.calls)
    assert await service.ensure(AudioSource.SPOTIFY) is False
    held.set()
    await until(lambda: service.reason(AudioSource.SPOTIFY) is None)
    await idle(service)

    assert installs.calls == ["daemon-spotify"]


async def test_a_source_with_no_component_is_never_held(tmp_path, mock_settings_service):
    service, _, _, _ = make(tmp_path, mock_settings_service)
    await service.initialize()

    assert await service.ensure(AudioSource.RADIO) is True
    assert service.reason(AudioSource.RADIO) is None
    await idle(service)


async def test_every_move_of_a_component_puts_the_state_out(tmp_path, mock_settings_service):
    """The card reads the availability off the state: an install that moved
    without a publish leaves "Installing…" on screen after it landed."""
    service, _, _, machine = make(tmp_path, mock_settings_service)

    await service.initialize()
    await until(lambda: machine.transition_to_source.await_count == 1)
    await idle(service)

    # Queued, installing, installed.
    assert machine.publish_state.await_count == 3


async def test_an_update_says_updating_and_holds_the_start_until_it_ends(tmp_path, mock_settings_service):
    """The file is there all through an update, which swaps it at the end: a
    selection meanwhile must not start the daemon under the swap, and the
    update's end is what selects the source again."""
    service, installs, _, machine = make(tmp_path, mock_settings_service)
    Path(installs.markers["daemon-spotify"]).write_text("binary")
    await service.initialize()

    installs.updates.tell("daemon-spotify", True)
    assert service.reason(AudioSource.SPOTIFY) == "updating"
    assert await service.ensure(AudioSource.SPOTIFY) is False
    machine.transition_to_source.assert_not_awaited()

    installs.updates.tell("daemon-spotify", False)
    await until(lambda: machine.transition_to_source.await_count == 1)
    await idle(service)

    assert service.reason(AudioSource.SPOTIFY) is None
    assert installs.calls == []
    machine.transition_to_source.assert_awaited_once_with(
        AudioSource.SPOTIFY, expected_source=AudioSource.SPOTIFY
    )


async def test_an_update_that_left_no_binary_reads_as_a_failed_install(tmp_path, mock_settings_service):
    service, installs, link, machine = make(tmp_path, mock_settings_service)
    marker = Path(installs.markers["daemon-spotify"])
    marker.write_text("binary")
    await service.initialize()

    installs.updates.tell("daemon-spotify", True)
    marker.unlink()
    installs.updates.tell("daemon-spotify", False)
    await until(lambda: service.reason(AudioSource.SPOTIFY) == "download_failed")
    machine.transition_to_source.assert_not_awaited()

    link.comes_back()
    await until(lambda: service.reason(AudioSource.SPOTIFY) is None)
    await idle(service)
    assert installs.calls == ["daemon-spotify"]


async def test_an_update_of_a_program_no_component_names_changes_nothing(tmp_path, mock_settings_service):
    service, installs, _, machine = make(tmp_path, mock_settings_service)
    Path(installs.markers["daemon-spotify"]).write_text("binary")
    await service.initialize()

    installs.updates.tell("camilladsp", True)
    assert service.reason(AudioSource.SPOTIFY) is None
    installs.updates.tell("camilladsp", False)
    await idle(service)
    machine.publish_state.assert_not_awaited()


async def test_a_marker_that_appears_before_the_install_ends_starts_nothing(tmp_path, mock_settings_service):
    """A venv's script is written before its launcher's `--check` runs: a
    selection in between must not start a sidecar the check may still refuse
    (and the install then remove)."""
    service, installs, _, _ = make(tmp_path, mock_settings_service)
    held = installs.hold("daemon-spotify")

    await service.initialize()
    await until(lambda: installs.calls)
    Path(installs.markers["daemon-spotify"]).write_text("script")

    assert await service.ensure(AudioSource.SPOTIFY) is False
    held.set()
    await until(lambda: service.reason(AudioSource.SPOTIFY) is None)
    await idle(service)


async def test_an_unknown_level_at_boot_waits_for_full(tmp_path, mock_settings_service):
    """Right after a boot the level reads unknown until NetworkManager has
    probed: installs tried then failed on name resolution (a fresh card,
    2026-12-02). They wait for the first full level instead."""
    service, installs, link, _ = make(tmp_path, mock_settings_service, level=ConnectivityLevel.UNKNOWN)

    await service.initialize()
    for _ in range(20):
        await asyncio.sleep(0.005)
    assert installs.calls == []
    assert service.reason(AudioSource.SPOTIFY) == "installing"

    link.comes_back()
    await until(lambda: service.reason(AudioSource.SPOTIFY) is None)
    await idle(service)
    assert installs.calls == ["daemon-spotify"]


async def test_a_level_unknown_for_good_fails_open_after_the_grace(tmp_path, mock_settings_service, monkeypatch):
    """A unit whose NetworkManager never answers still installs: unknown is
    taken for full once the grace has run out."""
    from backend.core.installs import service as service_module
    monkeypatch.setattr(service_module, "UNKNOWN_GRACE_S", 0.05)
    service, installs, _, _ = make(tmp_path, mock_settings_service, level=ConnectivityLevel.UNKNOWN)

    await service.initialize()
    await until(lambda: service.reason(AudioSource.SPOTIFY) is None)
    await idle(service)
    assert installs.calls == ["daemon-spotify"]
