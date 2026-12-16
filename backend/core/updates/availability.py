# backend/core/updates/availability.py
"""
Whether anything on the update screen offers an update, known without opening it.

The Settings home draws a dot on the Updates tile when the screen behind it
would offer at least one update — Milō itself, one of its dependencies, or a
satellite's snapclient, app or CamillaDSP. The screen decides each row by
reading GitHub (cached an hour by `VersionService`) and every satellite's
`/status`, and nothing did that before the screen was opened, so the dot needs
a read of its own: one at boot, once the unit has settled, then every
`CHECK_INTERVAL_S`, and again after every update that ended, since an update
is what most often moves the answer.

The two screen reads feed it too (`observe_programs`, `observe_satellites`):
the dot and the rows they draw then answer from the same read, and opening the
screen corrects a dot that a GitHub release published since the last check had
left stale, with no request of its own.

The answer is the screen's own: a row counts iff the screen would light its
button (`program_offered` — the manifest's version or upstream's past it — and
for a satellite `satellite_offers`'s three). A check that
failed counts as nothing offered — the dot claims an update only where one was
read. Each half is kept apart, so a read of one leaves the other's answer as it
was.
"""
import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any, Dict, Iterable, List, Optional

from backend.core.models.ws_events import ProgramsAvailabilityChanged
from backend.core.updates.version import running_system_epoch
from backend.shared.background import BackgroundTaskSet

if TYPE_CHECKING:
    from backend.core.state import AudioStateMachine
    from backend.core.updates.satellite import SatelliteUpdateService
    from backend.core.updates.update import UpdateService

logger = logging.getLogger(__name__)

# After the boot, not during it: the boot already reads the satellites'
# admissions and may run a Milō update's post-commit phase.
FIRST_CHECK_DELAY_S = 120
# Releases are rare: four checks a day find one within hours, and cost four
# GitHub reads per program — far inside the unauthenticated quota.
CHECK_INTERVAL_S = 6 * 3600

SATELLITE_OFFERS = ("update_available", "app_update_available", "camilladsp_update_available")


def program_offered(program: Dict[str, Any]) -> bool:
    """Whether the screen lights a local program's button, decided as its row is.

    Two offers light the same button (UpdateManager.vue's `rows`): catching up
    with the manifest (`update_available`, unless a `validated` block says the
    unit sits past it — that target is the return, kept in the menu), and what
    upstream published past the manifest (`latest.upstream.ahead`, already
    cleared by `VersionService` when the unit runs that release). Counting the
    first alone left the dot out while the screen offered a new go-librespot.
    """
    latest = program.get("latest") or {}
    if program.get("update_available") is True and not latest.get("validated"):
        return True
    return (latest.get("upstream") or {}).get("ahead") is True


def satellite_offers(
    satellite: Dict[str, Any],
    snapclient_latest: Optional[str],
    camilladsp_latest: Optional[str],
    server_payload: Optional[str],
) -> Dict[str, bool]:
    """The three updates the screen offers one satellite, decided as its row is.

    Not "is the target newer": the server sends a version below the installed
    one too — ending a trial of an unvalidated release, or following a manifest
    rolled back. Asking only about newer leaves such a satellite reading "up to
    date" with a disabled button and no way back.

    The app is decided on the payload, the fingerprint of the `milo-client/`
    tree the tarball carries, never on the displayed version: most releases
    never touch that directory, and deciding on the version lit the button
    across the whole fleet for a byte-identical push every time.
    """
    online = satellite.get("online", False)
    return {
        "update_available": online and bool(snapclient_latest) and (
            satellite.get("snapclient_version") != snapclient_latest
        ),
        "app_update_available": (
            bool(server_payload) and satellite.get("app_payload") != server_payload
        ),
        "camilladsp_update_available": online and bool(camilladsp_latest) and (
            satellite.get("camilladsp_version") != camilladsp_latest
        ),
    }


async def read_satellite_rows(
    update_service: "UpdateService",
    satellite_service: "SatelliteUpdateService",
) -> List[Dict[str, Any]]:
    """The satellites the update screen lists, each with what it is offered.

    Online satellites, plus the ones that hold an app push they did not take:
    a failure must not vanish with the unit it is about. A GitHub read that
    failed offers nothing and says so (`check_failed`), by the rule the local
    rows follow: otherwise the rows read "up to date" while the local Multiroom
    row, fed by the same read, says it could not ask.
    """
    satellites, snapclient_github, server_payload, server_version, camilladsp_github = (
        await asyncio.gather(
            satellite_service.list_satellites(),
            update_service.get_latest_github_version("multiroom"),
            satellite_service.get_client_payload_version(),
            satellite_service.get_server_version(),
            update_service.get_latest_github_version("camilladsp"),
        )
    )
    server_epoch = await _server_epoch()
    snapclient_check_failed = snapclient_github.get("status") != "success"
    camilladsp_check_failed = camilladsp_github.get("status") != "success"
    snapclient_latest = None if snapclient_check_failed else snapclient_github.get("version")
    camilladsp_latest = None if camilladsp_check_failed else camilladsp_github.get("version")

    for satellite in satellites:
        satellite["latest_version"] = snapclient_latest
        satellite["check_failed"] = snapclient_check_failed
        # Displayed and decided are two values: the row shows the server's own
        # version string, the button is lit by the payload (`satellite_offers`).
        satellite["server_version"] = server_version
        satellite["camilladsp_latest_version"] = camilladsp_latest
        satellite["camilladsp_check_failed"] = camilladsp_check_failed
        satellite.update(satellite_offers(
            satellite, snapclient_latest, camilladsp_latest, server_payload
        ))
        satellite["system_offer"] = system_offer(satellite.get("system"), server_epoch)
    return satellites


# The epoch of the slot this server runs: a file of the slot, so it moves only
# with a reboot into another one. Read once.
_epoch: Optional[int] = None


async def _server_epoch() -> int:
    global _epoch
    if _epoch is None:
        _epoch = await asyncio.to_thread(running_system_epoch)
    return _epoch


def system_offer(system: Optional[Dict[str, Any]], server_epoch: int) -> Optional[str]:
    """What the satellite's system panel offers beside a factory reset: an
    `update` to this server's system when the satellite's is older, a `repair`
    when it is the same, nothing when this server runs none (one system on its
    card), the satellite answers none (an app from before system orders, or a
    card that holds one system), or an order runs."""
    if not isinstance(system, dict) or system.get("root") not in (5, 6) or server_epoch <= 0:
        return None
    if system.get("phase") or system.get("order_id"):
        return None
    epoch = system.get("epoch")
    if not isinstance(epoch, int):
        return None
    if epoch < server_epoch:
        return "update"
    return "repair" if epoch == server_epoch else None


class UpdateAvailabilityService:
    """Keeps whether any update is offered, and announces it when it moves."""

    def __init__(
        self,
        update_service: "UpdateService",
        satellite_update_service: "SatelliteUpdateService",
        state_machine: "AudioStateMachine",
    ):
        self._update_service = update_service
        self._satellite_service = satellite_update_service
        self._state_machine = state_machine
        # None until a read answered: the dot is then simply not drawn.
        self._programs: Optional[bool] = None
        self._satellites: Optional[bool] = None
        self._announced: Optional[bool] = None
        self._lock = asyncio.Lock()
        self._loop_task: Optional[asyncio.Task] = None
        self._bg = BackgroundTaskSet(logger, "update_availability")

    @property
    def update_available(self) -> Optional[bool]:
        """True when a row offers an update, None before anything was read."""
        if self._programs is None and self._satellites is None:
            return None
        return bool(self._programs or self._satellites)

    def start(self) -> None:
        """Start the periodic check (the first one after FIRST_CHECK_DELAY_S)."""
        if self._loop_task is not None and not self._loop_task.done():
            return
        self._loop_task = asyncio.create_task(self._periodic_loop())

    async def cleanup(self) -> None:
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
            self._loop_task = None
        await self._bg.cancel_all()

    def recheck_soon(self) -> None:
        """Read everything again in the background — after an update ended."""
        self._bg.spawn(self.check(), label="recheck")

    async def _periodic_loop(self) -> None:
        delay = FIRST_CHECK_DELAY_S
        while True:
            try:
                await asyncio.sleep(delay)
                delay = CHECK_INTERVAL_S
                await self.check()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("Periodic update availability check crashed: %s", exc)

    async def check(self) -> None:
        """Read the screen's two halves and announce the answer if it moved.

        One half that cannot be read keeps its previous answer: a satellite
        list that failed says nothing about what the programs offer.
        """
        async with self._lock:
            programs, satellites = await asyncio.gather(
                self._update_service.get_all_program_status(),
                read_satellite_rows(self._update_service, self._satellite_service),
                return_exceptions=True,
            )
            if isinstance(programs, Exception):
                logger.warning("Update availability: programs not read: %s", programs)
            else:
                self._programs = self._offered(programs.values())
            if isinstance(satellites, Exception):
                logger.warning("Update availability: satellites not read: %s", satellites)
            else:
                self._satellites = self._satellites_offer(satellites)
            await self._announce()

    async def observe_programs(self, programs: Dict[str, Dict[str, Any]]) -> None:
        """Take the answer GET /api/programs just computed for the local rows."""
        self._programs = self._offered(programs.values())
        await self._announce()

    async def observe_satellites(self, satellites: List[Dict[str, Any]]) -> None:
        """Take the answer GET /api/programs/satellites just computed."""
        self._satellites = self._satellites_offer(satellites)
        await self._announce()

    @staticmethod
    def _offered(rows: Iterable[Dict[str, Any]]) -> bool:
        return any(program_offered(row) for row in rows)

    @staticmethod
    def _satellites_offer(satellites: List[Dict[str, Any]]) -> bool:
        return any(s.get(key) is True for s in satellites for key in SATELLITE_OFFERS)

    async def _announce(self) -> None:
        available = self.update_available
        if available is None or available == self._announced:
            return
        self._announced = available
        logger.info("Update availability: %s", "an update is offered" if available else "nothing offered")
        await self._state_machine.broadcast(ProgramsAvailabilityChanged(update_available=available))
