"""`core/system/identity.py` — what tells one Milō server from another.

Both servers of a hostname conflict show the takeover with the button that
erases the unit it is pressed on (frontend HostnameConflictView). What this
service answers is what the owner decides on: the in-service date, and what the
unit holds. What breaks when these fail: a unit in use for months reads
"in service since today" (a stamp rewritten, or taken on the unsynchronized
clock of a Pi without RTC), or the other server's line stays empty while it
answers — and the owner erases the wrong one. The relay is how either unit is
converted or turned off from the screen in front of the owner: when it fails,
the button on the other unit's card does nothing, or reaches a host the
browser named.
"""
import asyncio
import os
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from backend.core.system import identity as identity_module
from backend.core.system.identity import OtherMiloUnreachable, UnitIdentityService


def client(is_local):
    return types.SimpleNamespace(is_local=is_local)


@pytest.fixture
def paths(tmp_path):
    return types.SimpleNamespace(marker=tmp_path / "in-service-since", synced=tmp_path / "synchronized")


def make(paths, *, setup_completed=True, audio_id="hifiberry_amp4", clients=(), other=None, network=None):
    settings = MagicMock()
    settings.get_setting = AsyncMock(side_effect=lambda key: {"setup_completed": setup_completed}[key])
    hardware = MagicMock()
    hardware.get_audio_id = MagicMock(return_value=audio_id)
    registry = MagicMock()
    registry.get_all_clients = MagicMock(return_value={f"c{i}": c for i, c in enumerate(clients)})
    conflict = types.SimpleNamespace(other_milo=other)
    return UnitIdentityService(
        settings_service=settings, hardware_service=hardware,
        client_registry_service=registry, hostname_conflict_service=conflict,
        network_service=network, marker=paths.marker, synchronized=paths.synced,
    )


async def wait_for(predicate, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


class TestInServiceStamp:
    async def test_nothing_is_stamped_before_the_clock_is_synchronized(self, paths):
        """A Pi has no RTC: before timesyncd answers, its clock can be weeks
        early, and a stamp taken then would make the new unit look older."""
        service = make(paths)
        with patch.object(identity_module, "STAMP_RETRY_S", 0.01):
            await service.initialize()
            await asyncio.sleep(0.1)
            assert not paths.marker.exists()

            paths.synced.touch()
            assert await wait_for(paths.marker.exists), "the stamp never came once the clock synchronized"
        await service.cleanup()
        assert await service.in_service_since() == paths.marker.read_text().strip()

    async def test_the_stamp_is_on_the_card_before_it_has_its_name(self, paths, monkeypatch):
        """Power cut right after the first synchronization: an empty file under
        the final name is never written again, and the date is lost for good."""
        synced_with = []

        def fsync(fd):
            synced_with.append((paths.marker.exists(), os.fstat(fd).st_size))

        monkeypatch.setattr(identity_module.os, "fsync", fsync)
        paths.synced.touch()
        service = make(paths)
        await service.initialize()
        assert await wait_for(paths.marker.exists)
        await service.cleanup()

        assert synced_with == [(False, len(paths.marker.read_text()))]
        assert list(paths.marker.parent.glob("in-service-since*")) == [paths.marker]

    async def test_a_stamp_already_there_is_never_rewritten(self, paths):
        paths.marker.write_text("2026-03-01T10:00:00+00:00\n")
        paths.synced.touch()
        service = make(paths)
        await service.initialize()
        await asyncio.sleep(0.05)
        await service.cleanup()
        assert await service.in_service_since() == "2026-03-01T10:00:00+00:00"

    async def test_a_marker_holding_no_date_is_shown_as_none_and_kept(self, paths):
        """Rewriting it would date the unit from today, the one wrong answer."""
        paths.marker.write_text("garbage\n")
        paths.synced.touch()
        service = make(paths)
        await service.initialize()
        await asyncio.sleep(0.05)
        await service.cleanup()
        assert await service.in_service_since() is None
        assert paths.marker.read_text() == "garbage\n"


class TestSummary:
    async def test_speakers_count_the_satellites_not_the_server_itself(self, paths):
        service = make(paths, clients=(client(True), client(False), client(False)))
        assert (await service.summary())["speakers"] == 2

    async def test_a_unit_not_set_up_and_without_a_card_says_so(self, paths):
        service = make(paths, setup_completed=False, audio_id="none")
        summary = await service.summary()
        assert summary["set_up"] is False
        assert summary["audio_card"] is None

    async def test_the_card_is_named_as_the_hardware_settings_name_it(self, paths):
        from backend.hardware.registry import AUDIO_CARDS

        summary = await make(paths, audio_id="hifiberry_amp4").summary()
        assert summary["audio_card"] == AUDIO_CARDS["hifiberry_amp4"]["label"]

    async def test_the_wired_link_is_read_from_the_network_status(self, paths):
        """The takeover offers the conversion only to a wired unit: role
        detection probes nothing over WiFi."""
        def network(connected):
            service = MagicMock()
            service.get_network_status = AsyncMock(
                return_value=types.SimpleNamespace(ethernet=types.SimpleNamespace(connected=connected)))
            return service

        assert (await make(paths, network=network(True)).summary())["ethernet"] is True
        assert (await make(paths, network=network(False)).summary())["ethernet"] is False

    async def test_a_link_that_cannot_be_read_offers_no_conversion(self, paths):
        """Wrongly offered, the conversion would erase a unit that comes back a
        server, on the same screen."""
        broken = MagicMock()
        broken.get_network_status = AsyncMock(side_effect=OSError("NetworkManager gone"))
        assert (await make(paths, network=broken).summary())["ethernet"] is False
        assert (await make(paths, network=None).summary())["ethernet"] is False


@pytest.fixture
async def other_milo():
    """The other server's `GET /api/system/identity` and the two routes a relay
    calls, on loopback; `posted` records what it was asked."""
    answers = {"status": 200, "body": None, "post_status": 200, "post_detail": None, "posted": []}

    async def identity(_request):
        if answers["status"] != 200:
            return web.json_response({"detail": "Not Found"}, status=answers["status"])
        return web.json_response({"status": "success", "data": answers["body"]})

    async def action(request):
        answers["posted"].append(request.path)
        if answers["post_status"] != 200:
            return web.json_response({"detail": answers["post_detail"]}, status=answers["post_status"])
        return web.json_response({"status": "success"})

    app = web.Application()
    app.router.add_get("/api/system/identity", identity)
    app.router.add_post("/api/system/reset-setup", action)
    app.router.add_post("/api/system/shutdown", action)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    yield answers, f"127.0.0.1:{server.port}"
    await server.close()


class TestOtherMilo:
    async def test_nothing_outside_a_conflict(self, paths):
        assert await make(paths, other=None).other_summary() is None

    async def test_the_other_server_is_asked_at_the_address_browsed(self, paths, other_milo):
        answers, address = other_milo
        answers["body"] = {
            "in_service_since": "2026-09-01T08:00:00+00:00", "set_up": True,
            "speakers": 2, "audio_card": "HiFiBerry Amp4", "ethernet": True,
        }
        other = await make(paths, other=("milo.local", address)).other_summary()
        assert other == {"name": "milo.local", "ip": address, "identity": answers["body"]}

    async def test_a_release_that_does_not_say_its_link_is_offered_no_conversion(self, paths, other_milo):
        answers, address = other_milo
        answers["body"] = {"in_service_since": None, "set_up": True, "speakers": 0, "audio_card": None}
        other = await make(paths, other=("milo.local", address)).other_summary()
        assert other["identity"]["ethernet"] is False

    async def test_an_older_release_is_shown_by_name_and_address_alone(self, paths, other_milo):
        answers, address = other_milo
        answers["status"] = 404
        other = await make(paths, other=("milo-2.local", address)).other_summary()
        assert other == {"name": "milo-2.local", "ip": address, "identity": None}

    async def test_a_silent_other_server_never_holds_the_answer_past_the_timeout(self, paths):
        async def never(_request):
            await asyncio.sleep(30)

        app = web.Application()
        app.router.add_get("/api/system/identity", never)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        try:
            with patch.object(identity_module, "OTHER_MILO_TIMEOUT_S", 0.1):
                other = await asyncio.wait_for(
                    make(paths, other=("milo.local", f"127.0.0.1:{server.port}")).other_summary(), 5,
                )
        finally:
            await server.close()
        assert other["identity"] is None

    async def test_no_address_browsed_is_no_request(self, paths):
        other = await make(paths, other=("milo.local", None)).other_summary()
        assert other == {"name": "milo.local", "ip": None, "identity": None}


class TestRelayToTheOtherMilo:
    @pytest.mark.parametrize("action", ["reset-setup", "shutdown"])
    async def test_the_action_reaches_the_other_server_at_the_address_browsed(self, paths, other_milo, action):
        answers, address = other_milo
        await make(paths, other=("milo.local", address)).ask_other(action)
        assert answers["posted"] == [f"/api/system/{action}"]

    async def test_nothing_is_sent_outside_a_conflict(self, paths):
        with pytest.raises(OtherMiloUnreachable) as refused:
            await make(paths, other=None).ask_other("reset-setup")
        assert refused.value.status_code == 409

    async def test_nothing_is_sent_without_an_address(self, paths):
        with pytest.raises(OtherMiloUnreachable) as refused:
            await make(paths, other=("milo.local", None)).ask_other("shutdown")
        assert refused.value.status_code == 409

    async def test_only_the_two_actions_are_relayed(self, paths, other_milo):
        """The relay calls the other unit's API with no authentication of its
        own: a third route would be one more root path through this unit."""
        answers, address = other_milo
        with pytest.raises(ValueError):
            await make(paths, other=("milo.local", address)).ask_other("password")
        assert answers["posted"] == []

    async def test_the_other_servers_refusal_is_passed_on_in_its_words(self, paths, other_milo):
        """A Milō update holds the other unit: its 409 says so, and the owner
        reads that rather than a generic failure."""
        answers, address = other_milo
        answers["post_status"] = 409
        answers["post_detail"] = "A Milō update is in progress"
        with pytest.raises(OtherMiloUnreachable) as refused:
            await make(paths, other=("milo.local", address)).ask_other("reset-setup")
        assert refused.value.status_code == 409
        assert "A Milō update is in progress" in str(refused.value)

    async def test_a_silent_other_server_is_a_bad_gateway(self, paths):
        async def never(_request):
            await asyncio.sleep(30)

        app = web.Application()
        app.router.add_post("/api/system/shutdown", never)
        server = TestServer(app, host="127.0.0.1")
        await server.start_server()
        try:
            with patch.object(identity_module, "OTHER_MILO_TIMEOUT_S", 0.1), \
                    pytest.raises(OtherMiloUnreachable) as refused:
                await asyncio.wait_for(
                    make(paths, other=("milo.local", f"127.0.0.1:{server.port}")).ask_other("shutdown"), 5,
                )
        finally:
            await server.close()
        assert refused.value.status_code == 502
