# backend/core/installs/service.py
"""The installs a unit makes for itself, one at a time (`registry.py`).

A component is installed when a source the Dock enables needs it and it is
not there: at the backend's start, again whenever the link comes back to full
connectivity, again once a Milō update has ended (it holds every install while
it runs, so one refused under it is asked for again: a system update's new
slot carries none of them, and its first start meets the trial), and first of
all when its source is selected — that selection
moves it to the head of the queue and fails, as a start that cannot run, and
the source is selected again by itself once the component lands, if it is
still the one selected and its start still failed (the transition decides
that, under its lock). Nothing else retries a failed install: no loop, no
timer; the next of those triggers does.

What it says to the screen is the source's availability, through the state
machine: `installing` while the component waits in the queue or installs,
`download_failed` once its install failed (until the next attempt), `updating`
while Settings › Updates or a Milō update replaces it (UpdateService tells it,
`add_program_update_listener`), nothing otherwise — a component present, or
never asked for. A source is not started while its component is replaced: the
start fails like one that finds it missing, and the source is selected again
once the update ended with the component in place.

Installs wait for the link: one starts only once NetworkManager reports full
connectivity — told at the backend's start too (`add_level_listener`), so a
unit that booted online is not kept waiting. The unknown level is not taken
for full here, unlike everywhere else: right after a boot it is what the
level reads before NetworkManager has probed, and installs tried then failed
on name resolution (measured on a fresh card, 2026-12-02: go-librespot and
qobuz-proxy, retried a minute later at the link's first full). It fails open
only after UNKNOWN_GRACE_S, for a unit whose NetworkManager never answers.
They wait for the clock as well: a unit booted on a clock older than GitHub's
or PyPI's certificate refuses it, and the link is up ~20 s before timesyncd
answers. The component reads `installing` meanwhile, and a link whose time
servers never answer fails open after CLOCK_GRACE_S.
One runs at a time — a unit at its first start must not spend its CPU, card
and link on three at once while it plays.
"""
import asyncio
import logging
from enum import Enum
from pathlib import Path
from time import monotonic
from typing import Any, Dict, Iterable, List, Optional, Tuple

from backend.config.constants import DEPLOY_UPDATE_CMD
from backend.core.installs.registry import COMPONENTS, Component, Installer
from backend.core.models.audio_state import AudioSource, ConnectivityLevel
from backend.shared.background import BackgroundTaskSet
from backend.shared.clock_sync import TIMESYNC_DIR, clock_synchronized

logger = logging.getLogger(__name__)

# How long an unknown level holds the queue before it fails open: NetworkManager
# answers within seconds of the backend's start when it answers at all.
UNKNOWN_GRACE_S = 90.0

# How long an unset clock holds the queue once the link is up, and how often it
# is read meanwhile.
CLOCK_GRACE_S = 180.0
CLOCK_POLL_S = 2.0

# The program key under which UpdateService tells the end of a Milō update.
MILO_PROGRAM = "milo"


def failure_cause(output: str) -> str:
    """What a root builder that failed says went wrong, in one line.

    The helper's own `ERROR: … could not be built` always comes last and names
    nothing, so it is never the answer alone: the builder's last `FATAL:` line
    is (a digest mismatch, a misaligned library), with the indented lines under
    it — verify() names the libraries it refuses there, one per line, and its
    heading alone names none — else the last two lines, which hold a
    traceback's exception before the wrapper. The helper's output reaches no
    journal but this one log line."""
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    if not lines:
        return "no output"
    fatal = [i for i, line in enumerate(lines) if line.startswith("FATAL:")]
    if fatal:
        cause = [lines[fatal[-1]]]
        for line in lines[fatal[-1] + 1:]:
            if not line[0].isspace():
                break
            cause.append(line.strip())
        return " / ".join(cause)
    return " / ".join(line.strip() for line in lines[-2:])


class InstallState(Enum):
    """Where one component stands on this unit."""
    PRESENT = "present"
    ABSENT = "absent"          # not there, not asked for (no Dock app wants it yet)
    QUEUED = "queued"          # asked for, waiting for its turn or for the link
    INSTALLING = "installing"
    UPDATING = "updating"      # an in-app update is replacing it
    FAILED = "failed"          # its last install ended without it


class InstallService:
    """The components the image leaves to the unit, and their one queue."""

    def __init__(
        self,
        settings_service,
        update_service,
        connectivity_service,
        components: Tuple[Component, ...] = COMPONENTS,
        timesync_dir: Path = TIMESYNC_DIR,
    ):
        self._settings = settings_service
        self._updates = update_service
        self._connectivity = connectivity_service
        self._components: Dict[str, Component] = {c.key: c for c in components}
        self._by_source: Dict[AudioSource, Component] = {c.source: c for c in components}
        # Unread until initialize(): a component nobody looked for yet is one
        # the screen says nothing about.
        self._state: Dict[str, InstallState] = {}
        self._queue: List[str] = []
        self._draining = False
        self._timesync_dir = timesync_dir
        # Set once the clock was set, or was waited for long enough.
        self._clock_ready = False
        self._awaiting_clock = False
        # Set once an unknown level has held the queue for UNKNOWN_GRACE_S.
        self._unknown_failed_open = False
        self._state_machine = None
        self._bg = BackgroundTaskSet(logger, "installs")
        connectivity_service.add_level_listener(self._on_connectivity)
        update_service.add_program_update_listener(self._on_program_update)

    def set_state_machine(self, state_machine) -> None:
        self._state_machine = state_machine

    async def initialize(self) -> bool:
        """Read which components are there, and queue those a Dock app wants."""
        for component in self._components.values():
            present = await self._present(component)
            self._state[component.key] = InstallState.PRESENT if present else InstallState.ABSENT
        self._bg.spawn(self._fail_open_after_grace(), label="unknown-grace")
        await self._queue_wanted()
        return True

    # === What the rest of the backend asks ===

    def reason(self, source: AudioSource) -> Optional[str]:
        """Why `source` cannot work now because of its component, or None."""
        component = self._by_source.get(source)
        if component is None:
            return None
        state = self._state.get(component.key)
        if state in (InstallState.QUEUED, InstallState.INSTALLING):
            return "installing"
        if state is InstallState.UPDATING:
            return "updating"
        if state is InstallState.FAILED:
            return "download_failed"
        return None

    async def ensure(self, source: AudioSource) -> bool:
        """Whether `source`'s component is there. When it is not, it goes to
        the head of the queue: its source was just selected."""
        component = self._by_source.get(source)
        if component is None:
            return True
        # Its file is there all through an update, which swaps it at the end,
        # and may be before an install's last check (a venv's script, before
        # `--check`): the daemon is not started under either, and their end
        # selects the source again.
        state = self._state.get(component.key)
        if state is InstallState.UPDATING:
            logger.info("%s selected while %s is being updated: it starts after", source.value, component.key)
            return False
        if state is InstallState.INSTALLING:
            return False
        if await self._present(component):
            self._state[component.key] = InstallState.PRESENT
            return True
        logger.info("%s selected without %s: installing it first", source.value, component.key)
        self._enqueue(component, first=True)
        self._drain()
        return False

    def want(self, apps: Iterable[str]) -> None:
        """Queue the components of the Dock apps just enabled."""
        apps = set(apps)
        for component in self._components.values():
            if component.source.value in apps:
                self._enqueue(component)
        self._drain()

    async def cleanup(self) -> None:
        """Backend teardown. A root helper already running is root's and runs
        on until the backend's cgroup goes; an install cut leaves nothing in
        place (the helpers rename into place last), so the next start queues
        it again."""
        await self._bg.cancel_all()

    # === The queue ===

    def _enqueue(self, component: Component, *, first: bool = False) -> None:
        state = self._state.get(component.key)
        if state in (InstallState.PRESENT, InstallState.INSTALLING, InstallState.UPDATING):
            return
        # Not read yet (a Dock enable before initialize): it may well be there,
        # and initialize() queues it from the Dock if it is not. A selection
        # (`first`) has just read the disk itself.
        if state is None and not first:
            return
        if component.key in self._queue:
            if not first:
                return
            self._queue.remove(component.key)
        if first:
            self._queue.insert(0, component.key)
        else:
            self._queue.append(component.key)
        if state is not InstallState.QUEUED:
            self._state[component.key] = InstallState.QUEUED
            self._publish()

    async def _queue_wanted(self) -> None:
        """Queue every component not there whose Dock app is enabled, in the
        registry's order."""
        apps = await self._settings.get_setting("dock.enabled_apps")
        self.want(apps)

    def _online(self) -> bool:
        level = self._connectivity.level
        if level is ConnectivityLevel.FULL:
            return True
        return level is ConnectivityLevel.UNKNOWN and self._unknown_failed_open

    async def _fail_open_after_grace(self) -> None:
        await asyncio.sleep(UNKNOWN_GRACE_S)
        if self._connectivity.level is ConnectivityLevel.UNKNOWN:
            logger.warning(
                "Connectivity still unknown %.0f s after start: installing anyway", UNKNOWN_GRACE_S
            )
        self._unknown_failed_open = True
        self._drain()

    def _on_connectivity(self, level: ConnectivityLevel) -> None:
        """The link moved. Back to full, the queue runs again, and what failed
        while it was down is asked for once more."""
        if level is ConnectivityLevel.FULL:
            self._bg.spawn(self._queue_wanted(), label="link-back")

    def _on_program_update(self, key: str, running: bool) -> None:
        """An in-app update of `key` started or ended (UpdateService). The end
        of Milō's own (`MILO_PROGRAM`) frees the installs it held."""
        component = self._components.get(key)
        if component is None:
            if key == MILO_PROGRAM and not running:
                self._bg.spawn(self._queue_wanted(), label="milo-update-ended")
            return
        if running:
            self._state[key] = InstallState.UPDATING
            self._publish()
        else:
            self._bg.spawn(self._update_ended(component), label="update-ended")

    async def _update_ended(self, component: Component) -> None:
        """An update ended, whatever it gave: one that failed rolled its
        backup back. Present, the source is selected again where its start
        failed meanwhile; absent, it reads as a failed install and the next
        trigger installs it."""
        present = await self._present(component)
        self._state[component.key] = InstallState.PRESENT if present else InstallState.FAILED
        self._publish()
        if present:
            self._bg.spawn(self._select_again(component.source), label="select-again")

    def _drain(self) -> None:
        if self._draining or not self._queue or not self._online():
            return
        if not self._clock_ready:
            if not self._awaiting_clock:
                self._awaiting_clock = True
                self._bg.spawn(self._drain_once_clock_is_set(), label="clock")
            return
        self._draining = True
        self._bg.spawn(self._run_queue(), label="queue")

    async def _drain_once_clock_is_set(self) -> None:
        """Counted from the link's rise, and given up when it drops: the next
        rise waits again."""
        try:
            began = monotonic()
            while not await asyncio.to_thread(clock_synchronized, self._timesync_dir):
                if not self._online():
                    return
                if monotonic() - began >= CLOCK_GRACE_S:
                    logger.warning("Clock still not set %.0f s after the link came up: installing anyway", CLOCK_GRACE_S)
                    break
                await asyncio.sleep(CLOCK_POLL_S)
            self._clock_ready = True
        finally:
            self._awaiting_clock = False
        self._drain()

    async def _run_queue(self) -> None:
        try:
            while self._queue and self._online():
                await self._install(self._components[self._queue.pop(0)])
        finally:
            self._draining = False

    async def _install(self, component: Component) -> None:
        self._state[component.key] = InstallState.INSTALLING
        self._publish()
        logger.info("Installing %s (the image does not carry it)", component.key)
        began = monotonic()
        try:
            result = await self._run_installer(component)
        except Exception as e:
            result = {"success": False, "error": str(e)}
        installed = await self._present(component)
        self._state[component.key] = InstallState.PRESENT if installed else InstallState.FAILED
        self._publish()
        if installed:
            logger.info("%s installed in %.1f s", component.key, monotonic() - began)
            self._bg.spawn(self._select_again(component.source), label="select-again")
        else:
            # WARNING, never ERROR: the card already says so, and an ERROR
            # under `backend` would be a second report of it, on the banner.
            logger.warning(
                "%s not installed: %s", component.key, result.get("error") or "the helper left nothing"
            )

    async def _run_installer(self, component: Component) -> Dict[str, Any]:
        if component.installer in (Installer.RELEASE_BINARY, Installer.PYTHON_VENV):
            return await self._updates.install_validated(component.key)
        if component.installer is Installer.ROOT_BUILDER:
            return await self._run_root_builder(component)
        raise ValueError(f"No installer for {component.installer}")

    @staticmethod
    async def _run_root_builder(component: Component) -> Dict[str, Any]:
        """`sudo -n milo-deploy-update <subcommand>`. It runs in the
        backend's cgroup, as every sudo child does: a backend restart kills a
        build in flight, which leaves only the staging directory the next build
        starts by removing."""
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", DEPLOY_UPDATE_CMD, component.subcommand,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        stdout, _ = await proc.communicate()
        if proc.returncode == 0:
            return {"success": True}
        output = stdout.decode(errors="replace").strip()
        return {"success": False, "error": f"helper exit {proc.returncode}: {failure_cause(output)}"}

    async def _select_again(self, source: AudioSource) -> None:
        """The start that asked for the component failed, and its source stayed
        selected with `service: failed`: selecting it again is the retry the
        user would make, made here — skipped by the transition once another
        source was selected, and a no-op for one whose start did not fail."""
        if self._state_machine is not None:
            await self._state_machine.transition_to_source(source, expected_source=source)

    def _publish(self) -> None:
        """The availability of a source moved: the state goes out again."""
        if self._state_machine is not None:
            self._bg.spawn(self._state_machine.publish_state(), label="publish")

    @staticmethod
    async def _present(component: Component) -> bool:
        return await asyncio.to_thread(Path(component.marker).is_file)
