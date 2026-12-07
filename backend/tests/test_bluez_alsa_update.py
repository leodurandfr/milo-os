# backend/tests/test_bluez_alsa_update.py
"""The Update Manager's bluez-alsa flow: what it refuses before anything stops,
the order it stops and starts BlueALSA's two units in, and what a failed install
puts back.

Same deliberate limit as test_update_service.py: UpdateService *is* an ordering,
so its phases are patched and what is asserted is which ran, in which order, and
which never did. The upstream tag list is pure logic and is driven directly.
"""
import re
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from backend.core.systemd import SystemdServiceManager
from backend.core.updates import update as update_module
from backend.core.updates.update import BLUEZ_ALSA_FILES, UpdateService
from backend.core.updates.version import VersionService

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY = REPO_ROOT / "rootfs/usr/local/bin/milo-deploy-update"
APLAY, DAEMON = "milo-bluealsa-aplay.service", "milo-bluealsa.service"


@pytest.fixture
def service(mock_settings_service):
    mock_settings_service._storage["updates.forced_versions"] = {}
    with patch.dict("os.environ", {}, clear=True):
        svc = UpdateService(systemd_manager=SystemdServiceManager(),
                            satellite_update_service=Mock(),
                            settings_service=mock_settings_service)
    return svc


def _status(svc, version=None):
    version = version or svc.programs["bluez-alsa"]["validated_version"]
    return {"latest": {"version": version, "tag_name": f"v{version}"}}


def test_the_root_helper_installs_the_files_the_update_backs_up():
    """The update backs up and stages `BLUEZ_ALSA_FILES`; the root helper installs
    its own list. A file only one side names is either never put back by a
    rollback or never installed by an update — a daemon and a CLI of two
    versions."""
    match = re.search(r"^BLUEZ_ALSA_FILES=\((.*?)^\)", DEPLOY.read_text(), re.S | re.M)
    assert match, "BLUEZ_ALSA_FILES=( … ) not found in milo-deploy-update"
    shell = match.group(1).split()
    assert "usr/bin/bluealsad" in shell, shell
    assert tuple(shell) == BLUEZ_ALSA_FILES


def test_upstream_tags_are_bare_versions_newest_first():
    """bluez-alsa publishes tags and no GitHub Release, so a suffixed tag is the
    only thing that marks a pre-release, and the tags API sorts by name."""
    versions = VersionService.__new__(VersionService)
    versions.programs = {"bluez-alsa": {"repo": "arkq/bluez-alsa", "version_regex": r"v(\d+\.\d+\.\d+)"}}
    tags = versions._stable_tags("bluez-alsa", ["v4.9.0", "v5.1.0-rc1", "v4.10.0", "latest", "v5.0.0"])
    assert [t["tag_name"] for t in tags] == ["v5.0.0", "v4.10.0", "v4.9.0"]
    assert tags[0]["html_url"] == "https://github.com/arkq/bluez-alsa/releases/tag/v5.0.0"


@pytest.mark.asyncio
async def test_a_unit_without_its_aac_build_is_refused_before_anything_moves(service, tmp_path):
    """Installing over the AAC binary a build without AAC would be a downgrade no
    one builds back once the marker exists, so the update needs the unit's own
    AAC build to have run."""
    with patch.object(update_module, "BLUEALSA_AAC_MARKER", str(tmp_path / "absent")), \
         patch.object(service, "_run_local", AsyncMock(return_value=(True, ""))), \
         patch.object(service, "_backup_bluez_alsa", AsyncMock()) as backup, \
         patch.object(service, "_stop_service", AsyncMock()) as stop, \
         patch.object(service, "_run_deploy", AsyncMock()) as deploy:
        result = await service._update_bluez_alsa(_status(service))
    assert result["success"] is False and "AAC" in result["error"]
    backup.assert_not_awaited()
    stop.assert_not_awaited()
    deploy.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_tag_on_another_commit_is_refused_before_anything_stops(service):
    """The validated version is held to BLUEZ_ALSA_COMMIT, as the image's clone is."""
    async def local(*args, **_kw):
        if args[:2] == ("git", "-C"):
            return True, "0" * 40
        return True, ""

    with patch.object(service, "_bluez_alsa_aac_ready", AsyncMock(return_value={"success": True})), \
         patch.object(service, "_backup_bluez_alsa", AsyncMock(return_value={"success": True})), \
         patch.object(service, "_run_local", side_effect=local), \
         patch.object(service, "_configure_source", AsyncMock()) as configure, \
         patch.object(service, "_stop_service", AsyncMock()) as stop:
        result = await service._update_bluez_alsa(_status(service))
    assert result["success"] is False and "dependencies.env declares" in result["error"]
    configure.assert_not_awaited()
    stop.assert_not_awaited()


def _built(service, **overrides):
    """Patch every phase before the stop to succeed."""
    phases = {
        "_bluez_alsa_aac_ready": {"success": True},
        "_backup_bluez_alsa": {"success": True},
        "_clone_tag": {"success": True},
        "_configure_source": {"success": True},
        "_compile_source": {"success": True},
        "_stage_bluez_alsa": {"success": True},
    }
    phases.update(overrides)
    return [patch.object(service, name, AsyncMock(return_value=value)) for name, value in phases.items()]


@pytest.mark.asyncio
async def test_the_writer_stops_first_and_starts_last_and_only_what_ran(service, tmp_path):
    calls = []
    service._systemd.probe_active = AsyncMock(side_effect=lambda s: {APLAY: True, DAEMON: True}[s])

    async def stop(s):
        calls.append(("stop", s))
        return True

    async def start(s):
        calls.append(("start", s))
        return True

    patches = _built(service) + [
        patch.object(service, "_stop_service", side_effect=stop),
        patch.object(service, "_start_service", side_effect=start),
        patch.object(service, "_install_bluez_alsa_tree", AsyncMock(return_value={"success": True})),
        patch.object(service, "_verify_bluez_alsa", AsyncMock(return_value={"success": True})),
        patch.object(service, "_end_session_before_the_stop", AsyncMock()),
        patch("pathlib.Path.read_text", return_value=""),
    ]
    for p in patches:
        p.start()
    try:
        result = await service._update_bluez_alsa(_status(service))
    finally:
        for p in patches:
            p.stop()
    assert result == {"success": True}
    assert calls == [("stop", APLAY), ("stop", DAEMON), ("start", DAEMON), ("start", APLAY)]


@pytest.mark.asyncio
async def test_a_failed_install_puts_the_backup_back_and_says_so(service):
    service._systemd.probe_active = AsyncMock(side_effect=lambda s: {APLAY: False, DAEMON: True}[s])
    patches = _built(service) + [
        patch.object(service, "_stop_service", AsyncMock(return_value=True)),
        patch.object(service, "_install_bluez_alsa_tree", AsyncMock(return_value={"success": False, "error": "boom"})),
        patch.object(service, "_rollback_bluez_alsa", AsyncMock(return_value=True)),
        patch.object(service, "_end_session_before_the_stop", AsyncMock()),
        patch("pathlib.Path.read_text", return_value=""),
    ]
    mocks = [p.start() for p in patches]
    try:
        result = await service._update_bluez_alsa(_status(service))
    finally:
        for p in patches:
            p.stop()
    rollback = mocks[-3]
    assert result["success"] is False and "Rolled back" in result["error"]
    rollback.assert_awaited_once()
    assert rollback.await_args.args[1] == {APLAY: False, DAEMON: True}
