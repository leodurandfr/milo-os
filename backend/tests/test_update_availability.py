"""
Whether any update is offered — the dot on Settings › Updates.

What breaks when these fail: the dot and the update screen disagree. The dot
claims an update the screen does not offer (a satellite offline, a GitHub read
that failed), or misses one it does (a satellite's app, a dependency); or every
check re-announces an unchanged answer to every screen. The outside world here
is GitHub and the satellites, reached through the update services' public API.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import BackgroundTasks

from backend.api.models import ProgramUpdateRequest
from backend.api.programs import create_programs_router
from backend.core.models.ws_events import ProgramsAvailabilityChanged
from backend.core.updates.availability import UpdateAvailabilityService, satellite_offers


def _satellite(**fields):
    row = {
        "mac_id": "aa:bb", "online": True, "snapclient_version": "0.35.0",
        "camilladsp_version": "3.0.1", "app_payload": "abc",
    }
    row.update(fields)
    return row


def _world(programs=None, satellites=None, snapclient="0.35.0", camilladsp="3.0.1", payload="abc"):
    """GitHub and the fleet, as the two update services report them."""
    update_service = MagicMock()
    update_service.get_all_program_status = AsyncMock(return_value=programs or {})
    latest = {"multiroom": snapclient, "camilladsp": camilladsp}
    update_service.get_latest_github_version = AsyncMock(
        side_effect=lambda key: (
            {"status": "success", "version": latest[key]} if latest[key]
            else {"status": "error", "message": "rate limited"}
        )
    )
    satellite_service = MagicMock()
    satellite_service.list_satellites = AsyncMock(return_value=satellites or [])
    satellite_service.get_client_payload_version = AsyncMock(return_value=payload)
    satellite_service.get_server_version = AsyncMock(return_value="v1.0.0")
    state_machine = MagicMock()
    state_machine.broadcast = AsyncMock()
    service = UpdateAvailabilityService(update_service, satellite_service, state_machine)
    return service, update_service, satellite_service, state_machine


def _announced(state_machine):
    return [
        call.args[0].update_available
        for call in state_machine.broadcast.await_args_list
        if isinstance(call.args[0], ProgramsAvailabilityChanged)
    ]


class TestSatelliteOffers:
    def test_an_offline_satellite_is_offered_no_dependency(self):
        """Its versions are unknown: nothing can be installed on it now."""
        offers = satellite_offers(
            _satellite(online=False, snapclient_version=None, camilladsp_version=None),
            "0.35.0", "3.0.1", "abc",
        )
        assert offers["update_available"] is False
        assert offers["camilladsp_update_available"] is False

    def test_a_version_below_the_installed_one_is_offered_too(self):
        """The return from a trial is an update the screen offers."""
        offers = satellite_offers(_satellite(snapclient_version="0.36.0"), "0.35.0", "3.0.1", "abc")
        assert offers["update_available"] is True

    def test_the_app_is_decided_on_the_payload(self):
        """A release that did not touch milo-client/ offers no push."""
        assert satellite_offers(_satellite(), "0.35.0", "3.0.1", "abc")["app_update_available"] is False
        assert satellite_offers(_satellite(), "0.35.0", "3.0.1", "def")["app_update_available"] is True


class TestCheck:
    async def test_nothing_is_announced_before_a_read(self):
        service, *_ = _world()
        assert service.update_available is None

    @pytest.mark.parametrize("programs, satellites", [
        ({"milo": {"update_available": True}}, []),
        ({"go-librespot": {"update_available": True}}, []),
        # Upstream past the manifest: the screen's button installs it.
        ({"go-librespot": {"update_available": False,
                           "latest": {"upstream": {"version": "0.10.8", "ahead": True}}}}, []),
        ({}, [_satellite(app_payload="old")]),
        ({}, [_satellite(snapclient_version="0.34.0")]),
        ({}, [_satellite(camilladsp_version="3.0.0")]),
    ])
    async def test_any_offered_row_lights_the_dot(self, programs, satellites):
        service, _, _, state_machine = _world(programs=programs, satellites=satellites)
        await service.check()
        assert _announced(state_machine) == [True]

    @pytest.mark.parametrize("program", [
        # Upstream not ahead of the manifest (or the unit already runs it).
        {"update_available": False, "latest": {"upstream": {"version": "0.10.7", "ahead": False}}},
        # Past the manifest: the "validated" target is the return, kept in the
        # menu — the screen lights no button for it.
        {"update_available": True, "latest": {"validated": {"version": "0.10.7"}}},
    ])
    async def test_a_row_without_a_lit_button_leaves_the_dot_out(self, program):
        service, _, _, state_machine = _world(programs={"go-librespot": program})
        await service.check()
        assert _announced(state_machine) == [False]

    async def test_a_check_that_failed_offers_nothing(self):
        """A rate limit is not an update: the dot claims only what was read."""
        service, _, _, state_machine = _world(
            programs={"milo": {"update_available": False, "check_failed": True}},
            satellites=[_satellite(snapclient_version="0.34.0", camilladsp_version="3.0.0")],
            snapclient=None, camilladsp=None,
        )
        await service.check()
        assert _announced(state_machine) == [False]

    async def test_an_unchanged_answer_is_announced_once(self):
        service, _, _, state_machine = _world(programs={"milo": {"update_available": True}})
        await service.check()
        await service.check()
        assert _announced(state_machine) == [True]

    async def test_a_half_that_cannot_be_read_keeps_its_answer(self):
        """A satellite list that failed says nothing about the fleet's offers."""
        service, _, satellite_service, state_machine = _world(
            satellites=[_satellite(app_payload="old")]
        )
        await service.check()
        satellite_service.list_satellites.side_effect = OSError("unreachable")
        await service.check()
        assert service.update_available is True
        assert _announced(state_machine) == [True]

    async def test_the_dot_goes_out_once_the_update_is_installed(self):
        service, update_service, _, state_machine = _world(
            programs={"go-librespot": {"update_available": True}}
        )
        await service.check()
        update_service.get_all_program_status.return_value = {"go-librespot": {"update_available": False}}
        await service.check()
        assert _announced(state_machine) == [True, False]


class TestTheScreenFeedsIt:
    def _router(self, service, update_service, satellite_service, state_machine):
        update_service.milo_update_active = False
        update_service.milo_update_holds_installs = False
        update_service.milo_update_state = MagicMock(return_value=None)
        update_service.last_update_record = MagicMock(return_value=None)
        return create_programs_router(
            update_service, satellite_service, state_machine, update_availability=service
        )

    @staticmethod
    def _endpoint(router, path, method="GET"):
        for route in router.routes:
            if route.path == path and method in route.methods:
                return route.endpoint
        raise AssertionError(f"no {method} {path}")

    async def test_reading_the_screen_updates_the_dot_without_a_check_of_its_own(self):
        """The rows and the dot answer from the same read."""
        world = _world(
            programs={"milo": {"update_available": True}},
            satellites=[_satellite(app_payload="old")],
        )
        service, update_service, satellite_service, state_machine = world
        router = self._router(*world)

        await self._endpoint(router, "/api/programs")()
        assert _announced(state_machine) == [True]
        rows = (await self._endpoint(router, "/api/programs/satellites")())["satellites"]
        assert rows[0]["app_update_available"] is True
        assert (await self._endpoint(router, "/api/programs/availability")())["update_available"] is True
        assert update_service.get_all_program_status.await_count == 1
        assert satellite_service.list_satellites.await_count == 1

    async def test_an_ended_update_reads_everything_again(self):
        world = _world(programs={"go-librespot": {"update_available": True}})
        service, update_service, _, state_machine = world
        update_service.can_update_program = AsyncMock(
            return_value={"can_update": True, "available_version": "1.2.3"}
        )
        update_service.update_program = AsyncMock(return_value={"success": True})
        router = self._router(*world)
        await service.check()

        update_service.get_all_program_status.return_value = {"go-librespot": {"update_available": False}}
        tasks = BackgroundTasks()
        await self._endpoint(router, "/api/programs/{program_key}/update", "POST")(
            "go-librespot", ProgramUpdateRequest(target="validated"), tasks
        )
        await tasks()
        for _ in range(50):  # the recheck runs in the background
            if _announced(state_machine) == [True, False]:
                break
            await asyncio.sleep(0)
        assert _announced(state_machine) == [True, False]
