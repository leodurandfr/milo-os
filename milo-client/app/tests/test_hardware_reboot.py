"""POST /api/hardware/reboot: run the apply script, and answer for the card that runs.

A card change is on disk before the script applies it, and the script can fail.
What breaks then: the heartbeat reports a DAC that never came up, the server
answers with 0 dB, the level of a card with an external amp, and the amplifier
still running plays at full scale (`running_audio`, services/registration.py).

The role lock (`setup_completed` in `/var/lib/milo/settings.json`) belongs to
milo-first-boot, which writes it when it converts a card into a satellite. The
route used to write it again after the script, into a directory a satellite
may not have: Canapé has no `/var/lib/milo`, so every reboot from the server's
hardware panel logged an ERROR there (measured 2026-11-01 and 2026-11-03).

Consumer: the server's satellite hardware panel, which calls this route after
`PUT /api/hardware/audio`.
"""
import asyncio
import json
import logging
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routes import create_hardware_router
from routes.hardware import APPLY_HARDWARE_SCRIPT
from services import registration

_writes: list[str] | None = None


def _refuse_writes(event, args):
    """Record every file opened for writing while armed, and stop the open, so a
    write the route attempts never reaches a real path — on a dev host
    `/var/lib/milo/settings.json` is the server's own."""
    if _writes is None or event != "open":
        return
    path, mode, flags = args
    if (mode and any(c in mode for c in "wax+")) or (flags and flags & 0o3):
        _writes.append(str(path))
        raise PermissionError(f"write refused by the test: {path}")


sys.addaudithook(_refuse_writes)


@pytest.fixture
def armed():
    global _writes
    _writes = []
    try:
        yield _writes
    finally:
        _writes = None


def _script(returncode=None, stderr=b"", ends=None):
    """The apply script: ends at once with `returncode`, when `ends` is set, or never."""
    process = MagicMock(returncode=returncode)

    async def communicate():
        if returncode is None:
            await asyncio.Event().wait()
        if ends is not None:
            await ends.wait()
        return b"", stderr

    process.communicate = communicate
    return patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=process))


@pytest.fixture
def apply_script_reboots(monkeypatch):
    """The apply script still running after the route's wait: the reboot is underway."""
    monkeypatch.setattr("routes.hardware.APPLY_ANSWER_S", 0.01)
    with _script() as exec_:
        yield exec_


def test_a_reboot_writes_no_file_and_logs_no_error(server, armed, apply_script_reboots, caplog):
    app = FastAPI()
    app.include_router(create_hardware_router())

    with caplog.at_level(logging.INFO):
        response = TestClient(app).post("/api/hardware/reboot", headers=server)

    assert response.status_code == 200
    assert apply_script_reboots.call_args.args[:3] == ("sudo", "-n", APPLY_HARDWARE_SCRIPT)
    assert armed == []
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []


AMP = {"audio_id": "hifiberry-amp100", "overlay": "hifiberry-amp100", "volume_control": True}
DAC = {"audio_id": "hifiberry-dacplus-std", "overlay": "hifiberry-dacplus-std", "volume_control": False}
AMP_RUNS = {"audio_id": AMP["audio_id"], "hardware_configured": True, "volume_control": True}
DAC_RUNS = {"audio_id": DAC["audio_id"], "hardware_configured": True, "volume_control": False}


@pytest.fixture
def new_boot(tmp_path, monkeypatch):
    """An amplifier in use on this boot; called, the unit has rebooted."""
    boot = tmp_path / "boot_id"
    boot.write_text("boot-1\n")
    monkeypatch.setattr(registration, "BOOT_ID_FILE", str(boot))
    monkeypatch.setattr(registration, "HARDWARE_FILE", str(tmp_path / "hardware.json"))
    (tmp_path / "hardware.json").write_text(json.dumps(
        {"audio": {"id": AMP["audio_id"], "overlay": AMP["overlay"], "volume_control": True}}))
    return lambda: boot.write_text("boot-2\n")


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(create_hardware_router())
    with TestClient(app) as running:
        yield running


def test_a_new_card_is_reported_once_its_reboot_happened(client, new_boot):
    assert client.put("/api/hardware/audio", json=DAC).status_code == 200

    assert registration._read_hardware_config() == AMP_RUNS
    answer = client.get("/api/hardware").json()
    assert answer["audio"]["id"] == DAC["audio_id"]
    assert answer["running_audio"]["volume_control"] is True

    new_boot()
    assert registration._read_hardware_config() == DAC_RUNS
    assert "running_audio" not in client.get("/api/hardware").json()


def test_a_refused_apply_gives_the_running_card_back(client, new_boot, server):
    client.put("/api/hardware/audio", json=DAC)
    with _script(1, b"No space left on device"):
        response = client.post("/api/hardware/reboot", headers=server)

    assert response.status_code == 500
    assert "No space left on device" in response.json()["detail"]
    new_boot()  # the card that never came up is not left for the next reboot either
    assert registration._read_hardware_config() == AMP_RUNS


@pytest.mark.asyncio
async def test_an_apply_that_fails_after_the_answer_gives_it_back_too(new_boot, monkeypatch):
    monkeypatch.setattr("routes.hardware.APPLY_ANSWER_S", 0.01)
    routes = {route.name: route.endpoint for route in create_hardware_router().routes}
    from routes.hardware import AudioUpdate
    await routes["set_audio"](AudioUpdate(**DAC))
    ends = asyncio.Event()
    with _script(1, b"No space left on device", ends):
        assert (await routes["reboot"]())["status"] == "success"
        ends.set()
        # The next card write waits for the script, then finds the amplifier.
        await routes["set_audio"](AudioUpdate(**AMP))
    new_boot()
    assert registration._read_hardware_config() == AMP_RUNS


def test_switching_volume_management_reports_at_once(client, new_boot):
    """The same card: nothing waits for a reboot, and none follows."""
    client.put("/api/hardware/audio", json={**AMP, "volume_control": False})
    assert registration._read_hardware_config() == {**AMP_RUNS, "volume_control": False}


def test_a_second_choice_before_the_reboot_still_reports_the_running_card(client, new_boot):
    client.put("/api/hardware/audio", json=DAC)
    client.put("/api/hardware/audio", json={**DAC, "audio_id": "other", "overlay": "hifiberry-dacplushd"})
    assert registration._read_hardware_config() == AMP_RUNS
    client.put("/api/hardware/audio", json=AMP)
    assert "running_audio" not in client.get("/api/hardware").json()
