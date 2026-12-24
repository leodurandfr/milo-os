# backend/tests/test_version_service.py
"""
Tests for VersionService — version detection, GitHub API, caching.
"""
import asyncio
import subprocess
import time
from pathlib import Path

import pytest
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from backend.core.updates.version import RELEASES_RETRY_S, VersionService
from backend.tests.conftest import shortened_wait_for
from backend.tests.release_signing import make_key, manifest_for


def nothing_on_disk():
    """The program's file absent, whatever the unit running this suite holds.

    A program with no version read is "not_installed" only when its file is
    not there (`VersionService._installed_on_disk`), and that is read off the
    real disk: on a unit, /usr/local/bin/go-librespot and shairport-sync are
    there, and a test about absence read "unreadable" instead.
    """
    return patch("backend.core.updates.version.os.path.lexists", return_value=False)


@pytest.fixture
def version_service(mock_settings_service):
    """Fresh VersionService instance with no GitHub token"""
    # A healthy settings.json always carries the section: `_validate_and_merge`
    # emits it unconditionally, and the update service reads it without a
    # fallback so a degraded read surfaces instead of passing as "none forced".
    mock_settings_service._storage["updates.forced_versions"] = {}
    with patch.dict("os.environ", {}, clear=True):
        return VersionService(mock_settings_service)


@pytest.fixture
def version_service_with_token(mock_settings_service):
    """VersionService with a GitHub token configured"""
    # A healthy settings.json always carries the section: `_validate_and_merge`
    # emits it unconditionally, and the update service reads it without a
    # fallback so a degraded read surfaces instead of passing as "none forced".
    mock_settings_service._storage["updates.forced_versions"] = {}
    with patch.dict("os.environ", {"GITHUB_TOKEN": "ghp_testtoken123"}):
        return VersionService(mock_settings_service)


class TestVersionServiceInit:
    """Tests for VersionService initialization"""

    def test_no_github_token(self, version_service):
        assert version_service.github_token is None

    def test_with_github_token(self, version_service_with_token):
        assert version_service_with_token.github_token == "ghp_testtoken123"

    def test_programs_configured(self, version_service):
        expected_keys = {"milo", "go-librespot", "shairport-sync", "multiroom", "camilladsp", "qobuz-proxy", "bluez-alsa", "navidrome"}
        assert set(version_service.programs.keys()) == expected_keys

    def test_cache_initialized_empty(self, version_service):
        assert version_service._github_cache == {}
        assert version_service._last_github_fetch == {}
        assert version_service._cache_timeout == 3600


class TestGetGithubHeaders:
    """Tests for _get_github_headers()"""

    def test_headers_without_token(self, version_service):
        headers = version_service._get_github_headers()
        assert headers["Accept"] == "application/vnd.github.v3+json"
        assert headers["User-Agent"] == "Milo-Audio-System"
        assert "Authorization" not in headers

    def test_headers_with_token(self, version_service_with_token):
        headers = version_service_with_token._get_github_headers()
        assert headers["Authorization"] == "token ghp_testtoken123"


class TestExecuteVersionCommand:
    """Tests for _execute_version_command()"""

    @pytest.mark.asyncio
    async def test_version_extracted_with_primary_regex(self, version_service):
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(b"snapserver v0.28.0\n", b""))

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            raw_output, version = await version_service._execute_version_command(
                ["snapserver", "--version"],
                r"v(\d+\.\d+\.\d+)"
            )
        assert version == "0.28.0"
        assert "snapserver" in raw_output

    @pytest.mark.asyncio
    async def test_version_from_stderr(self, version_service):
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(b"", b"version 1.2.3\n"))

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            raw_output, version = await version_service._execute_version_command(
                ["some-cmd"], r"(\d+\.\d+\.\d+)"
            )
        assert version == "1.2.3"

    @pytest.mark.asyncio
    async def test_fallback_pattern_used(self, version_service):
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(b"something 4.5.6 output\n", b""))

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            # Primary regex won't match, but fallback \d+\.\d+\.\d+ will
            raw_output, version = await version_service._execute_version_command(
                ["cmd"], r"NOMATCH_(\d+)"
            )
        assert version == "4.5.6"

    @pytest.mark.asyncio
    async def test_no_version_found(self, version_service):
        mock_proc = AsyncMock()
        mock_proc.communicate = AsyncMock(return_value=(b"no version here\n", b""))

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            raw_output, version = await version_service._execute_version_command(
                ["cmd"], r"NOMATCH_(\d+)"
            )
        assert version is None

    @pytest.mark.asyncio
    async def test_timeout_raises(self, version_service):
        async def hangs():
            await asyncio.Event().wait()

        mock_proc = AsyncMock()
        mock_proc.communicate = hangs
        mock_proc.kill = Mock()  # asyncio.subprocess.Process.kill is synchronous
        mock_proc.wait = AsyncMock()

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            with patch("asyncio.wait_for", shortened_wait_for()):
                with pytest.raises(Exception, match="Command timeout"):
                    await version_service._execute_version_command(["cmd"], r"(\d+)")

    @pytest.mark.asyncio
    async def test_command_not_found(self, version_service):
        with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError()):
            with pytest.raises(Exception, match="Command not found"):
                await version_service._execute_version_command(["nonexistent"], r"(\d+)")


class TestGetInstalledVersion:
    """Tests for get_installed_version()"""

    @pytest.mark.asyncio
    async def test_unknown_program(self, version_service):
        result = await version_service.get_installed_version("unknown_program")
        assert result["status"] == "error"
        assert result["message"] == "Unknown program"

    @pytest.mark.asyncio
    async def test_version_detected(self, version_service):
        with patch.object(version_service, "_execute_version_command", return_value=("snapserver v0.28.0", "0.28.0")):
            result = await version_service.get_installed_version("multiroom")

        assert result["status"] == "installed"
        assert "snapserver" in result["versions"]
        assert result["errors"] == [] or len(result["errors"]) < len(result["versions"])

    @pytest.mark.asyncio
    async def test_no_version_detected(self, version_service):
        with patch.object(version_service, "_execute_version_command", return_value=None), \
                nothing_on_disk():
            result = await version_service.get_installed_version("go-librespot")

        assert result["status"] == "not_installed"
        assert result["versions"] == {}

    @pytest.mark.asyncio
    async def test_command_error_accumulated(self, version_service):
        with patch.object(
            version_service, "_execute_version_command",
            side_effect=Exception("Command not found")
        ), nothing_on_disk():
            result = await version_service.get_installed_version("go-librespot")

        assert result["status"] == "not_installed"
        assert len(result["errors"]) > 0
        assert "Command not found" in result["errors"][0]


class TestUnreadableIsNotAbsent:
    """No version read is two answers, and only one is "nothing to update".

    The Milō update's reconciliation skips a program the unit does not have and
    reinstalls one whose version it could not read. Folded together, a version
    command that timed out on a cold card left the old daemon in place with
    nothing logged, under code written for the new one.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("on_disk, status", [(True, "unreadable"), (False, "not_installed")])
    async def test_a_binary_program_is_judged_by_its_file(self, version_service, on_disk, status):
        """go-librespot's version is a `sh -c` pipeline: over a missing binary
        and over one whose banner moved it prints the same nothing."""
        binary = version_service.programs["go-librespot"]["binary_path"]
        with patch.object(version_service, "_execute_version_command", return_value=("", None)), \
                patch("backend.core.updates.version.os.path.lexists",
                      side_effect=lambda path: on_disk and path == binary):
            result = await version_service.get_installed_version("go-librespot")

        assert result["status"] == status

    @pytest.mark.asyncio
    async def test_a_command_that_timed_out_is_unreadable(self, version_service):
        """Multiroom names no file: its commands are found, so one that did not
        answer in time is a version unread, not a program absent."""
        with patch.object(version_service, "_execute_version_command",
                          side_effect=Exception("Execution error: Command timeout")):
            result = await version_service.get_installed_version("multiroom")

        assert result["status"] == "unreadable"

    @pytest.mark.asyncio
    async def test_commands_that_are_not_there_are_absent(self, version_service):
        with patch.object(version_service, "_execute_version_command",
                          side_effect=Exception("Command not found")):
            result = await version_service.get_installed_version("multiroom")

        assert result["status"] == "not_installed"


class TestGetLatestGithubVersion:
    """Tests for get_latest_github_version()"""

    @pytest.mark.asyncio
    async def test_unknown_program(self, version_service):
        result = await version_service.get_latest_github_version("unknown")
        assert result["status"] == "error"

    @pytest.mark.asyncio
    async def test_successful_fetch(self, version_service):
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.json = AsyncMock(return_value={
            "tag_name": "v0.28.0",
            "published_at": "2024-01-01T00:00:00Z",
            "html_url": "https://github.com/badaix/snapcast/releases/tag/v0.28.0"
        })

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_response),
            __aexit__=AsyncMock(return_value=False)
        ))

        with patch("aiohttp.ClientSession", return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_session),
            __aexit__=AsyncMock(return_value=False)
        )):
            result = await version_service.get_latest_github_version("multiroom")

        assert result["status"] == "success"
        # Every dependency is pinned, so what is *offered* is the validated
        # version and the fetched release lands under "upstream". Both halves
        # are read from the service's own config rather than restated here.
        assert result["version"] == version_service.programs["multiroom"]["validated_version"]
        assert result["upstream"]["version"] == "0.28.0"
        assert result["upstream"]["tag_name"] == "v0.28.0"

    @pytest.mark.asyncio
    async def test_cache_hit(self, version_service):
        """A warm cache answers without a fetch — and the pin still applies.

        What is cached is the release GitHub returned; which version the unit is
        meant to run is resolved on every call, because a forced version is
        written while the cache is still warm and would otherwise stay invisible
        for an hour.
        """
        version_service._github_cache["github_multiroom"] = {
            "status": "success",
            "version": "0.28.0",
            "tag_name": "v0.28.0",
            "published_at": None,
            "html_url": None
        }
        version_service._last_github_fetch["github_multiroom"] = time.time()

        with patch("aiohttp.ClientSession", side_effect=AssertionError("refetched a warm cache")):
            result = await version_service.get_latest_github_version("multiroom")

        assert result["version"] == version_service.programs["multiroom"]["validated_version"]
        assert result["upstream"]["version"] == "0.28.0"

    @pytest.mark.asyncio
    async def test_cache_expired(self, version_service):
        cached_result = {"status": "success", "version": "0.27.0", "tag_name": "v0.27.0", "published_at": None, "html_url": None}
        version_service._github_cache["github_multiroom"] = cached_result
        version_service._last_github_fetch["github_multiroom"] = time.time() - 7200  # 2 hours ago

        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.json = AsyncMock(return_value={
            "tag_name": "v0.28.0",
            "published_at": None,
            "html_url": None
        })

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_response),
            __aexit__=AsyncMock(return_value=False)
        ))

        with patch("aiohttp.ClientSession", return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_session),
            __aexit__=AsyncMock(return_value=False)
        )):
            result = await version_service.get_latest_github_version("multiroom")

        # The stale entry said 0.27.0 and carried no "upstream" at all, so this
        # can only have come from a refetch.
        assert result["upstream"]["version"] == "0.28.0"

    @pytest.mark.asyncio
    async def test_rate_limit_403(self, version_service):
        mock_response = AsyncMock()
        mock_response.status = 403
        mock_response.json = AsyncMock(return_value={"message": "API rate limit exceeded"})

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_response),
            __aexit__=AsyncMock(return_value=False)
        ))

        with patch("aiohttp.ClientSession", return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_session),
            __aexit__=AsyncMock(return_value=False)
        )):
            result = await version_service.get_latest_github_version("multiroom")

        assert result["status"] == "error"
        assert "rate limit" in result["message"].lower()

    @pytest.mark.asyncio
    async def test_http_error_status(self, version_service):
        mock_response = AsyncMock()
        mock_response.status = 500

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_response),
            __aexit__=AsyncMock(return_value=False)
        ))

        with patch("aiohttp.ClientSession", return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_session),
            __aexit__=AsyncMock(return_value=False)
        )):
            result = await version_service.get_latest_github_version("multiroom")

        assert result["status"] == "error"
        assert "500" in result["message"]

    @pytest.mark.asyncio
    async def test_timeout(self, version_service):
        with patch("aiohttp.ClientSession", side_effect=asyncio.TimeoutError()):
            result = await version_service.get_latest_github_version("multiroom")

        assert result["status"] == "error"
        assert "timeout" in result["message"].lower()

    @pytest.mark.asyncio
    async def test_network_error(self, version_service):
        with patch("aiohttp.ClientSession", side_effect=Exception("Connection refused")):
            result = await version_service.get_latest_github_version("multiroom")

        assert result["status"] == "error"

    @pytest.mark.asyncio
    async def test_tag_without_matching_regex(self, version_service):
        """When tag_name doesn't match version_regex, the raw tag is carried through.

        The pin decides what is *offered*; this is about what was *read*, so the
        raw tag now surfaces under "upstream" instead of at the top level.
        """
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.json = AsyncMock(return_value={
            "tag_name": "release-candidate",
            "published_at": None,
            "html_url": None
        })

        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_response),
            __aexit__=AsyncMock(return_value=False)
        ))

        with patch("aiohttp.ClientSession", return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_session),
            __aexit__=AsyncMock(return_value=False)
        )):
            result = await version_service.get_latest_github_version("multiroom")

        assert result["status"] == "success"
        assert result["upstream"]["version"] == "release-candidate"


def _patch_github_release(tag_name: str, assets=None):
    """Returns a patch() for aiohttp.ClientSession that yields a release with tag_name.

    `assets` defaults to the frontend artefact a Milō release publishes, because
    that is what a release built by this channel carries and the offer refuses a
    release without one. Pass `[]` to stand in for a tag whose build never got
    that far.
    """
    if assets is None:
        assets = [{"name": f"milo-frontend-{tag_name}.tar.gz"}]
    mock_response = AsyncMock()
    mock_response.status = 200
    mock_response.json = AsyncMock(return_value={
        "tag_name": tag_name,
        "published_at": "2026-05-21T00:00:00Z",
        "html_url": f"https://github.com/devgianlu/go-librespot/releases/tag/{tag_name}",
        "assets": assets,
    })

    mock_session = AsyncMock()
    mock_session.get = MagicMock(return_value=AsyncMock(
        __aenter__=AsyncMock(return_value=mock_response),
        __aexit__=AsyncMock(return_value=False)
    ))

    return patch("aiohttp.ClientSession", return_value=AsyncMock(
        __aenter__=AsyncMock(return_value=mock_session),
        __aexit__=AsyncMock(return_value=False)
    ))


class TestValidatedVersionPin:
    """Tests for the pin every dependency carries (`validated_version`).

    The version each dependency's entry declares is read from the repo's
    `dependencies.env`, the one place any of these numbers exists. It is a pin,
    not a ceiling: what the manifest says is what the update flow offers, and
    the release GitHub actually published is kept alongside rather than
    overwritten — the maintainer surface needs it to decide whether to bump.

    Most tests here arm the pin in-fixture on a chosen value so the assertion
    does not move every time the real set is bumped;
    `test_the_pin_is_armed_on_the_real_catalog` is the one that reads production.
    """

    @pytest.mark.asyncio
    async def test_upstream_above_the_validated_version_is_not_offered(self, version_service):
        """The whole point: a newer upstream release must not reach a unit.

        shairport-sync 5.1 shipped exactly this way — no error, no log line,
        AirPlay metadata simply gone. The offered version stays the validated
        one and the fetched release survives under "upstream".
        """
        version_service.programs["go-librespot"]["validated_version"] = "0.7.2"
        with _patch_github_release("v0.9.9"):
            result = await version_service.get_latest_github_version("go-librespot")

        assert result["version"] == "0.7.2"
        assert result["tag_name"] == "v0.7.2"
        assert result["html_url"].endswith("/releases/tag/v0.7.2")
        # The validated release's own publication date is not what this fetch
        # returned, so it is cleared rather than mislabelled.
        assert result["published_at"] is None

        assert result["upstream"]["version"] == "0.9.9"
        assert result["upstream"]["tag_name"] == "v0.9.9"
        assert result["upstream"]["published_at"] == "2026-05-21T00:00:00Z"
        assert result["upstream"]["ahead"] is True

    @pytest.mark.asyncio
    async def test_upstream_below_the_validated_version_is_not_offered_either(self, version_service):
        """A pin, not a clamp — this is what separates the two.

        A yanked release, or a set bumped ahead of the tag being published,
        makes `releases/latest` answer *below* the manifest. A clamp would let
        that through and install it, which would quietly make GitHub, not
        `dependencies.env`, the thing that decides what the appliance runs.
        """
        version_service.programs["go-librespot"]["validated_version"] = "0.7.2"
        with _patch_github_release("v0.7.1"):
            result = await version_service.get_latest_github_version("go-librespot")

        assert result["version"] == "0.7.2"
        assert result["tag_name"] == "v0.7.2"
        assert result["upstream"]["version"] == "0.7.1"
        assert result["upstream"]["ahead"] is False

    @pytest.mark.asyncio
    async def test_the_pinned_tag_keeps_the_repo_tag_convention(self, version_service):
        """Some repos tag "v1.2.3", others "1.2.3", and the manifest holds neither.

        It carries bare versions, so the prefix is derived from the tag actually
        fetched. Guessing it wrong points the source download at a tag that does
        not exist — a failed build rather than a wrong install, but only after
        several minutes of compiling.
        """
        version_service.programs["shairport-sync"]["validated_version"] = "4.3.7"
        with _patch_github_release("5.1"):
            result = await version_service.get_latest_github_version("shairport-sync")

        assert result["version"] == "4.3.7"
        assert result["tag_name"] == "4.3.7"
        assert result["html_url"].endswith("/releases/tag/4.3.7")

    @pytest.mark.asyncio
    async def test_the_pin_is_armed_on_the_real_catalog(self, version_service):
        """End to end: `dependencies.env` -> catalog -> the version offered.

        The structural half (every dependency declares one, read by lookup) is
        proven by `tests/architecture/test_dependency_manifest.py`. What is
        proven here is that the declaration is actually *wired* — an entry read
        into a key nothing consults would pass every structural rule and still
        hand the unit whatever upstream released.
        """
        validated = version_service.programs["navidrome"]["validated_version"]
        with _patch_github_release("v99.0.0"):
            result = await version_service.get_latest_github_version("navidrome")

        assert result["version"] == validated
        assert result["upstream"]["version"] == "99.0.0"

    @pytest.mark.asyncio
    async def test_the_app_itself_is_not_pinned(self, version_service):
        """`milo` is the app, not a dependency: it updates to whatever main is.

        Pinning it would mean the appliance could never update itself, and the
        absent "upstream" key is what tells a consumer this row has no set to
        compare against.
        """
        assert "validated_version" not in version_service.programs["milo"]

        with _patch_github_release("v9.9.9"):
            result = await version_service.get_latest_github_version("milo")

        assert result["version"] == "9.9.9"
        assert "upstream" not in result


class TestForcedVersions:
    """Tests for a version deliberately installed past the manifest.

    The maintainer surface can install what upstream published beyond
    `dependencies.env`, to try it before the set is bumped. Everything the UI
    draws from that state — which version is offered, which one the return
    button installs, whether upstream still has something newer — is decided
    here, and nothing downstream compares versions again.
    """

    @pytest.mark.asyncio
    async def test_a_forced_version_is_the_one_the_unit_is_offered(self, version_service, mock_settings_service):
        """The override outranks the manifest, and says so in the payload.

        Without `validated` alongside it there is no way back: the manifest's
        version appears nowhere else in the answer, so the return button would
        have nothing to install and the unit would stay off-pin for good.
        """
        version_service.programs["shairport-sync"]["validated_version"] = "5.2.2"
        mock_settings_service._storage["updates.forced_versions"] = {"shairport-sync": "5.2.3"}

        with _patch_github_release("5.2.3"):
            result = await version_service.get_latest_github_version("shairport-sync")

        assert result["version"] == "5.2.3"
        assert result["tag_name"] == "5.2.3"
        assert result["validated"]["version"] == "5.2.2"
        assert result["validated"]["tag_name"] == "5.2.2"
        # Nothing left to install: the trial already runs what upstream has.
        assert result["upstream"]["ahead"] is False

    @pytest.mark.asyncio
    async def test_upstream_moving_past_a_forced_version_is_still_offered(self, version_service, mock_settings_service):
        """A trial does not freeze the row — `ahead` measures against what runs.

        Comparing upstream to the manifest instead would leave `ahead` true for
        as long as the override lived, offering an update to the version the
        unit already runs.
        """
        version_service.programs["shairport-sync"]["validated_version"] = "5.2.2"
        mock_settings_service._storage["updates.forced_versions"] = {"shairport-sync": "5.2.3"}

        with _patch_github_release("5.2.4"):
            result = await version_service.get_latest_github_version("shairport-sync")

        assert result["version"] == "5.2.3"
        assert result["upstream"]["version"] == "5.2.4"
        assert result["upstream"]["ahead"] is True
        assert result["validated"]["version"] == "5.2.2"

    @pytest.mark.asyncio
    async def test_an_override_the_manifest_caught_up_with_is_ignored(self, version_service, mock_settings_service):
        """Bumping the set to the version that was forced ends the trial.

        Left standing, the entry would hold the unit at 5.2.3 through every
        later bump — the manifest landing *behind* the fleet, one program at a
        time, which is the failure it exists to prevent.
        """
        version_service.programs["shairport-sync"]["validated_version"] = "5.2.4"
        mock_settings_service._storage["updates.forced_versions"] = {"shairport-sync": "5.2.3"}

        with _patch_github_release("5.2.4"):
            result = await version_service.get_latest_github_version("shairport-sync")

        assert result["version"] == "5.2.4"
        assert "validated" not in result

    @pytest.mark.asyncio
    async def test_an_entry_naming_no_program_is_dropped(self, version_service, mock_settings_service):
        """A key nothing in the catalog answers to must not reach the flows.

        `_apply_pin` would hand it to a download that builds its URL from the
        catalog entry — so the read filters on the catalog rather than trusting
        what is stored.
        """
        mock_settings_service._storage["updates.forced_versions"] = {"not-a-program": "9.9.9"}

        assert await version_service.get_forced_versions() == {}


def _patch_github(latest_tag: str, releases):
    """Answer `releases/latest` with one tag and `releases` with a list.

    `releases` is the raw GitHub list, or an Exception the request raises.
    """
    def respond(url, **_):
        response = AsyncMock()
        response.status = 200
        if url.endswith("/releases/latest"):
            response.json = AsyncMock(return_value={
                "tag_name": latest_tag,
                "published_at": "2026-05-21T00:00:00Z",
                "html_url": f"https://example.invalid/{latest_tag}",
                "assets": [],
            })
        elif isinstance(releases, Exception):
            raise releases
        else:
            response.json = AsyncMock(return_value=releases)
        return AsyncMock(
            __aenter__=AsyncMock(return_value=response),
            __aexit__=AsyncMock(return_value=False),
        )

    mock_session = AsyncMock()
    mock_session.get = MagicMock(side_effect=respond)
    return patch("aiohttp.ClientSession", return_value=AsyncMock(
        __aenter__=AsyncMock(return_value=mock_session),
        __aexit__=AsyncMock(return_value=False),
    ))


def _release(tag, **flags):
    return {"tag_name": tag, "html_url": f"https://example.invalid/{tag}",
            "published_at": "2026-05-01T00:00:00Z", **flags}


class TestTrialWindow:
    """The versions the "change version" menu offers: past the manifest, up to latest.

    Below the manifest is outside the window on purpose — a forced version is
    by definition ahead of it, and `get_forced_versions` would drop anything
    else, leaving the unit off-pin with nothing recording it.
    """

    @pytest.mark.asyncio
    async def test_only_stable_releases_between_the_pin_and_latest(self, version_service):
        version_service.programs["go-librespot"]["validated_version"] = "0.7.2"
        releases = [
            _release("v0.9.0"),
            _release("v0.8.1"),
            _release("v1.0.0-rc1", prerelease=True),
            _release("v0.9.1", draft=True),
            _release("v0.7.5-beta"),
            _release("nightly"),
            _release("v0.8.0"),
            _release("v0.7.2"),
            _release("v0.7.1"),
        ]
        with _patch_github("v0.8.1", releases):
            result = await version_service.get_latest_github_version("go-librespot")

        # 0.9.0 is past what `releases/latest` answers, 0.7.2 is the pin itself.
        assert [r["version"] for r in result["trials"]] == ["0.8.1", "0.8.0"]
        assert result["trials"][0]["tag_name"] == "v0.8.1"

    @pytest.mark.asyncio
    async def test_the_window_is_ordered_by_version_not_by_listing(self, version_service):
        """GitHub lists by creation date; a backported 0.8.3 would sit above 0.9.0."""
        version_service.programs["shairport-sync"]["validated_version"] = "5.2"
        releases = [_release("5.2.3"), _release("5.3"), _release("5.2.10")]
        with _patch_github("5.3", releases):
            result = await version_service.get_latest_github_version("shairport-sync")

        assert [r["version"] for r in result["trials"]] == ["5.3", "5.2.10", "5.2.3"]
        assert result["trials"][0]["tag_name"] == "5.3"

    @pytest.mark.asyncio
    async def test_a_failed_list_leaves_the_offer_intact(self, version_service):
        """The list only feeds a menu; the update itself must not depend on it."""
        version_service.programs["go-librespot"]["validated_version"] = "0.7.2"
        with _patch_github("v0.8.1", Exception("rate limited")):
            result = await version_service.get_latest_github_version("go-librespot")

        assert result["status"] == "success"
        assert result["upstream"]["ahead"] is True
        assert result["trials"] == []

    @pytest.mark.asyncio
    async def test_a_failed_list_is_not_asked_again_on_every_read(self, version_service):
        """Every status read reaches this; uncached, a failure is paid on each one.

        Offline that is a 10 s timeout per opening of the update screen, and
        under the anonymous rate limit it spends the requests the offer needs.
        """
        version_service.programs["go-librespot"]["validated_version"] = "0.7.2"
        with _patch_github("v0.8.1", Exception("rate limited")) as client:
            await version_service.get_latest_github_version("go-librespot")
            await version_service.get_latest_github_version("go-librespot")

        session = client.return_value.__aenter__.return_value
        asked = [c.args[0] for c in session.get.call_args_list if c.args[0].endswith("per_page=30")]
        assert len(asked) == 1

    @pytest.mark.asyncio
    async def test_a_failed_refresh_keeps_the_last_good_list(self, version_service):
        """The install re-checks the chosen release against this list.

        Emptied by a refresh that failed (the rate limit, a network blip), it
        would refuse the version the menu offered a moment ago.
        """
        version_service.programs["go-librespot"]["validated_version"] = "0.7.2"
        with _patch_github("v0.8.1", [_release("v0.8.1"), _release("v0.8.0")]):
            await version_service.get_latest_github_version("go-librespot")

        version_service._last_github_fetch["github_releases_go-librespot"] -= version_service._cache_timeout
        with _patch_github("v0.8.1", Exception("rate limited")):
            result = await version_service.get_latest_github_version("go-librespot")

        assert [r["version"] for r in result["trials"]] == ["0.8.1", "0.8.0"]

    @pytest.mark.asyncio
    async def test_the_app_itself_has_no_window(self, version_service):
        with _patch_github_release("v9.9.9"):
            result = await version_service.get_latest_github_version("milo")

        assert "trials" not in result


class _GatedGitHub:
    """api.github.com behind two gates: it records every URL asked, and answers
    `releases/latest` and the release list only once each gate is open.

    The gates are events, not delays, so the test decides when GitHub answers.
    """

    def __init__(self, latest_status=200, latest_tag="v0.35.0", releases=()):
        self.asked = []
        self.latest_open = asyncio.Event()
        self.list_open = asyncio.Event()
        self._latest_status = latest_status
        self._latest_tag = latest_tag
        self._releases = list(releases)

    def open(self):
        self.latest_open.set()
        self.list_open.set()

    def count(self, suffix):
        return sum(url.endswith(suffix) for url in self.asked)

    def _get(self, url, **_):
        self.asked.append(url)
        response = AsyncMock()
        if url.endswith("/releases/latest"):
            gate = self.latest_open
            response.status = self._latest_status
            response.json = AsyncMock(return_value=(
                {"tag_name": self._latest_tag, "published_at": "2026-05-21T00:00:00Z",
                 "html_url": f"https://example.invalid/{self._latest_tag}", "assets": []}
                if self._latest_status == 200 else {"message": "API rate limit exceeded"}
            ))
        else:
            gate = self.list_open
            response.status = 200
            response.json = AsyncMock(return_value=self._releases)

        async def answer():
            await gate.wait()
            return response

        return AsyncMock(__aenter__=AsyncMock(side_effect=answer),
                         __aexit__=AsyncMock(return_value=False))

    def patch(self):
        session = MagicMock()
        session.get = MagicMock(side_effect=self._get)
        return patch("aiohttp.ClientSession", return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=session),
            __aexit__=AsyncMock(return_value=False),
        ))


async def _let_run():
    for _ in range(20):
        await asyncio.sleep(0)


class TestSharedGitHubReads:
    """The update screen reads `/api/programs` and `/api/programs/satellites` at
    once, and both ask for multiroom and camilladsp.

    Under the anonymous rate limit (60 requests an hour, shared by the whole
    household) a read that a second caller repeats, or a failure asked again on
    every opening of the screen, spends the requests the offer itself needs.
    """

    @pytest.mark.asyncio
    async def test_concurrent_status_reads_hit_github_once(self, version_service):
        github = _GatedGitHub(releases=[_release("v0.35.0")])
        with github.patch():
            readers = [
                asyncio.create_task(version_service.get_latest_github_version("multiroom"))
                for _ in range(2)
            ]
            await _let_run()
            github.latest_open.set()
            await _let_run()
            github.list_open.set()
            first, second = await asyncio.gather(*readers)

        assert github.count("/releases/latest") == 1
        assert github.count("per_page=30") == 1
        assert first["status"] == second["status"] == "success"
        assert first["upstream"]["version"] == second["upstream"]["version"]

    @pytest.mark.asyncio
    async def test_a_reader_that_gives_up_leaves_the_read_to_the_next(self, version_service):
        """A request cancelled while GitHub has not answered (a client closing the
        screen) must not hand the reader waiting beside it a CancelledError —
        it is a BaseException and would pass through the status read's
        `isinstance(..., Exception)` guard."""
        github = _GatedGitHub(releases=[_release("v0.35.0")])
        with github.patch():
            gone = asyncio.create_task(version_service.get_latest_github_version("multiroom"))
            waiting = asyncio.create_task(version_service.get_latest_github_version("multiroom"))
            await _let_run()
            # The read is in flight before the first reader leaves, so the
            # shield is what the rest of the test exercises.
            assert github.count("/releases/latest") == 1
            gone.cancel()
            github.open()
            result = await waiting

        assert result["status"] == "success"
        assert github.count("/releases/latest") == 1

    @pytest.mark.asyncio
    async def test_a_failed_latest_read_is_not_retried_before_the_retry_delay(self, version_service):
        github = _GatedGitHub(latest_status=403)
        github.open()
        with github.patch():
            results = [await version_service.get_latest_github_version("navidrome") for _ in range(3)]

        assert github.count("/releases/latest") == 1
        assert {r["status"] for r in results} == {"error"}

    @pytest.mark.asyncio
    async def test_a_failed_latest_read_is_asked_again_after_the_retry_delay(self, version_service):
        """Remembered for the retry delay, not for the hour a success is: an offer
        that came back would otherwise stay hidden long after GitHub answers."""
        github = _GatedGitHub(latest_status=403)
        github.open()
        with github.patch():
            await version_service.get_latest_github_version("navidrome")
            version_service._last_github_fetch["github_navidrome"] -= RELEASES_RETRY_S
            await version_service.get_latest_github_version("navidrome")

        assert github.count("/releases/latest") == 2


class TestRecheck:
    """The Updates screen's Retry, on a row whose check failed.

    A failed read is remembered for `RELEASES_RETRY_S` so that opening the
    screen does not cost a timeout each time; a Retry answered from that memory
    would print the same failure it was pressed to get past.
    """

    @pytest.mark.asyncio
    async def test_a_recheck_asks_github_again_at_once(self, version_service):
        github = _GatedGitHub(latest_status=403)
        github.open()
        with github.patch():
            await version_service.get_latest_github_version("navidrome")
            version_service.forget_failed_checks()
            await version_service.get_latest_github_version("navidrome")

        assert github.count("/releases/latest") == 2

    @pytest.mark.asyncio
    async def test_a_recheck_keeps_the_answers_github_gave(self, version_service):
        """A retry is about the rows that failed: asking again for the ones that
        answered spends the anonymous rate limit the failed ones need."""
        github = _GatedGitHub(latest_tag="v0.35.0", releases=[_release("v0.35.0")])
        github.open()
        with github.patch():
            await version_service.get_latest_github_version("multiroom")
            version_service.forget_failed_checks()
            await version_service.get_latest_github_version("multiroom")

        assert github.count("/releases/latest") == 1


class TestOffPinByAccident:
    """A unit running a version ABOVE the pin, with nothing recording a trial.

    Two ways in and neither writes `updates.forced_versions`: a manifest
    deliberately rolled back (a yanked release), and a strict record write that
    failed after the install went through — the branch `f31048a1` added so that
    state would at least be reported.

    What broke: `_apply_pin` emits the `validated` block only while an override
    is active, so the row had no return button, `update_available` was false
    (the pin is older than what runs), and the screen read "up to date" on a
    release nobody validated. `_reconcile_dependencies` brings such a unit back,
    but only during a Milo app update — never from this screen.
    """

    @staticmethod
    def _installed(version: str):
        return patch.object(VersionService, "get_installed_version", return_value={
            "status": "installed",
            "versions": {"main": version},
            "errors": [],
            "name": "go-librespot",
            "description": "updates.spotifyConnect",
        })

    @pytest.mark.asyncio
    async def test_a_unit_above_the_pin_is_offered_the_way_back(self, version_service):
        """The pin is named as `validated`, which is what the return button installs."""
        version_service.programs["go-librespot"]["validated_version"] = "0.7.2"

        with _patch_github_release("v0.9.9"), self._installed("0.9.9"):
            result = await version_service.get_program_full_status("go-librespot")

        latest = result["latest"]
        assert result["update_available"] is False
        assert latest["version"] == "0.7.2"
        assert latest["validated"]["version"] == "0.7.2"
        assert latest["validated"]["tag_name"] == "v0.7.2"
        # And the row stops offering an update to the release it already runs:
        # `ahead` is measured against the pin, which is right for a unit behind
        # the set and wrong for this one — it drew "0.9.9 > 0.9.9".
        assert latest["upstream"]["version"] == "0.9.9"
        assert latest["upstream"]["ahead"] is False

    @pytest.mark.asyncio
    async def test_a_unit_above_a_rolled_back_pin_is_offered_the_way_back(self, version_service):
        """The worst variant: upstream came back down too, so nothing was offered at all.

        A yanked release disappears from `releases/latest`, so the fetch answers
        the manifest's own version and `upstream.ahead` is false. Without a
        `validated` block the row had no button of any kind and said "up to
        date" while the unit ran the yanked release.
        """
        version_service.programs["go-librespot"]["validated_version"] = "0.7.2"

        with _patch_github_release("v0.7.2"), self._installed("0.9.9"):
            result = await version_service.get_program_full_status("go-librespot")

        assert result["update_available"] is False
        assert result["latest"]["validated"]["version"] == "0.7.2"
        assert result["latest"]["upstream"]["ahead"] is False

    @pytest.mark.asyncio
    async def test_a_recorded_trial_is_untouched(self, version_service, mock_settings_service):
        """The deliberate off-pin unit already had all of this, and must keep it.

        `_apply_pin` names the forced version as the offer and the manifest as
        `validated`; the correction above must not overwrite either, or the
        return button would install the trial it is meant to end.
        """
        version_service.programs["go-librespot"]["validated_version"] = "0.7.2"
        mock_settings_service._storage["updates.forced_versions"] = {"go-librespot": "0.9.9"}

        with _patch_github_release("v0.9.9"), self._installed("0.9.9"):
            result = await version_service.get_program_full_status("go-librespot")

        latest = result["latest"]
        assert latest["version"] == "0.9.9"
        assert latest["validated"]["version"] == "0.7.2"
        assert latest["upstream"]["ahead"] is False

    @pytest.mark.asyncio
    async def test_a_unit_behind_the_pin_keeps_the_ordinary_update(self, version_service):
        """Catching up is not a return: no `validated` block, and the trial stays on offer."""
        version_service.programs["go-librespot"]["validated_version"] = "0.7.2"

        with _patch_github_release("v0.9.9"), self._installed("0.5.0"):
            result = await version_service.get_program_full_status("go-librespot")

        assert result["update_available"] is True
        assert "validated" not in result["latest"]
        assert result["latest"]["upstream"]["ahead"] is True

    @pytest.mark.asyncio
    async def test_the_app_itself_is_never_given_a_return_button(self, version_service):
        """`milo` has no pin, so "above the offered release" means nothing for it.

        A dev unit sits on a tag GitHub has not released, which would otherwise
        grow a return button offering to install the app's own past.
        """
        with _patch_github_release("v0.1.0"), patch.object(
            VersionService, "get_installed_version", return_value={
                "status": "installed",
                "versions": {"main": "0.2.0"},
                "errors": [],
                "name": "Milō",
                "description": "updates.miloApp",
            }
        ):
            result = await version_service.get_program_full_status("milo")

        assert "validated" not in result["latest"]
        assert "upstream" not in result["latest"]


class TestGetProgramFullStatus:
    """Tests for get_program_full_status()"""

    @pytest.mark.asyncio
    async def test_update_available(self, version_service):
        with patch.object(version_service, "get_installed_version", return_value={
            "status": "installed",
            "versions": {"snapserver": "0.27.0", "snapclient": "0.27.0"},
            "errors": [],
            "name": "Multiroom",
            "description": "updates.multiroom"
        }):
            with patch.object(version_service, "get_latest_github_version", return_value={
                "status": "success",
                "version": "0.28.0",
                "tag_name": "v0.28.0",
                "published_at": None,
                "html_url": None
            }):
                result = await version_service.get_program_full_status("multiroom")

        assert result["update_available"] is True

    @pytest.mark.asyncio
    async def test_no_update_available(self, version_service):
        with patch.object(version_service, "get_installed_version", return_value={
            "status": "installed",
            "versions": {"snapserver": "0.28.0", "snapclient": "0.28.0"},
            "errors": [],
            "name": "Multiroom",
            "description": "updates.multiroom"
        }):
            with patch.object(version_service, "get_latest_github_version", return_value={
                "status": "success",
                "version": "0.28.0",
                "tag_name": "v0.28.0",
                "published_at": None,
                "html_url": None
            }):
                result = await version_service.get_program_full_status("multiroom")

        assert result["update_available"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("server, client, offered", [
        ("pin", "pin", False),
        ("pin", "0.0.1", True),
        ("0.0.1", "pin", True),
        ("pin", None, True),
    ], ids=["both-on-the-pin", "old-client", "old-server", "client-gone"])
    async def test_half_a_multiroom_install_is_never_up_to_date(
            self, version_service, server, client, offered):
        """An update cut between its two packages: read off the one that moved,
        the row said up to date and no reconciliation ever repaired the other."""
        pin = version_service.programs["multiroom"]["validated_version"]

        async def exec_(name, *_args, **_kwargs):
            version = {"snapserver": server, "snapclient": client}[name]
            if version is None:
                raise FileNotFoundError(name)
            version = pin if version == "pin" else version
            proc = MagicMock(returncode=0)
            proc.communicate = AsyncMock(return_value=(f"{name} v{version}".encode(), b""))
            return proc

        with patch("asyncio.create_subprocess_exec", side_effect=exec_), \
                patch.object(version_service, "get_latest_github_version", return_value={
                    "status": "success", "version": pin, "tag_name": f"v{pin}",
                    "published_at": None, "html_url": None}):
            result = await version_service.get_program_full_status("multiroom")

        assert result["update_available"] is offered
        assert (version_service.installed_version(result) == pin) is not offered
        # What the reconciliation of a Milō update skips on.
        assert not version_service.nothing_installed(result)

    @pytest.mark.asyncio
    async def test_github_error_handled(self, version_service):
        with patch.object(version_service, "get_installed_version", return_value={
            "status": "installed",
            "versions": {"snapserver": "0.28.0", "snapclient": "0.28.0"},
            "errors": [],
            "name": "Multiroom",
            "description": "updates.multiroom"
        }):
            with patch.object(version_service, "get_latest_github_version", return_value={
                "status": "error",
                "message": "timeout"
            }):
                result = await version_service.get_program_full_status("multiroom")

        assert result["update_available"] is False

    @pytest.mark.asyncio
    async def test_a_dependency_github_did_not_answer_is_a_failed_check(self, version_service):
        """`update_available` False alone reads "up to date" on the Updates
        screen, and a rate-limited or offline unit kept saying it for as long
        as GitHub did not answer. The row has to say the question went
        unanswered."""
        github = _GatedGitHub(latest_status=403)
        github.open()
        with patch.object(version_service, "get_installed_version", return_value={
            "status": "installed", "versions": {"main": "0.28.0"}, "errors": [],
        }), github.patch():
            result = await version_service.get_program_full_status("multiroom")

        assert result["latest"]["status"] == "error"
        assert result["update_available"] is False
        assert result["check_failed"] is True

    @pytest.mark.asyncio
    async def test_a_dependency_github_answered_is_not_a_failed_check(self, version_service):
        github = _GatedGitHub(latest_tag="v0.35.0", releases=[_release("v0.35.0")])
        github.open()
        with patch.object(version_service, "get_installed_version", return_value={
            "status": "installed", "versions": {"main": "0.35.0"}, "errors": [],
        }), github.patch():
            result = await version_service.get_program_full_status("multiroom")

        assert result["latest"]["status"] == "success"
        assert result["check_failed"] is False

    @pytest.mark.asyncio
    async def test_installed_error_handled(self, version_service):
        with patch.object(version_service, "get_installed_version",
                          side_effect=Exception("subprocess error")):
            with patch.object(version_service, "get_latest_github_version", return_value={
                "status": "success", "version": "1.0.0", "tag_name": "v1.0.0",
                "published_at": None, "html_url": None
            }):
                result = await version_service.get_program_full_status("multiroom")

        # Exception is caught and converted to error dict
        assert result["update_available"] is False


class TestGetAllProgramStatus:
    """Tests for get_all_program_status()"""

    @pytest.mark.asyncio
    async def test_returns_all_programs(self, version_service):
        mock_status = {
            "name": "Test",
            "description": "test",
            "installed": {"status": "installed", "versions": {"main": "1.0.0"}},
            "latest": {"status": "success", "version": "1.0.0"},
            "update_available": False
        }

        with patch.object(version_service, "get_program_full_status", return_value=mock_status):
            result = await version_service.get_all_program_status()

        assert set(result.keys()) == set(version_service.programs.keys())

    @pytest.mark.asyncio
    async def test_exception_captured(self, version_service):
        async def raise_for_milo(key):
            if key == "milo":
                raise Exception("milo error")
            return {"name": "Test", "update_available": False}

        with patch.object(version_service, "get_program_full_status", side_effect=raise_for_milo):
            result = await version_service.get_all_program_status()

        assert result["milo"]["status"] == "error"
        assert "milo error" in result["milo"]["message"]


class TestVersionDetectionResidue:
    """The three arms the programs panel reads when detection half-works."""

    @pytest.mark.asyncio
    async def test_a_git_program_carries_the_raw_describe_alongside_the_number(
            self, version_service):
        """Milō's own version is `v0.1.0-1673-gdeadbee`; the regex reduces it to
        `0.1.0`, which is the same for every commit since the tag. The satellite
        update path compares the *raw* describe on both sides, so dropping it
        makes every satellite look current."""
        with patch.object(version_service, "_execute_version_command",
                          return_value=("v0.1.0-1673-gdeadbee", "0.1.0")):
            result = await version_service.get_installed_version("milo")

        assert result["status"] == "installed"
        assert result["versions"]["main"] == "0.1.0"
        assert result["raw_version"] == "v0.1.0-1673-gdeadbee"

    @pytest.mark.asyncio
    async def test_a_program_without_a_checkout_carries_no_raw_version(self, version_service):
        """`raw_version` only means something for a git tree; on a binary it
        would be the `--version` banner, and the satellite comparison would then
        be against a string that never matches."""
        with patch.object(version_service, "_execute_version_command",
                          return_value=("snapserver v0.28.0", "0.28.0")):
            result = await version_service.get_installed_version("multiroom")

        assert "raw_version" not in result

    @pytest.mark.asyncio
    async def test_output_the_regex_cannot_read_is_an_error_not_a_version(
            self, version_service):
        """A binary that prints an unexpected banner after an upstream change
        must read as unreadable, so a Milō update reinstalls it — rather than
        as installed at some version nobody parsed."""
        with patch.object(version_service, "_execute_version_command",
                          return_value=("shairport-sync unknown build", None)), \
                patch("backend.core.updates.version.os.path.lexists", return_value=True):
            result = await version_service.get_installed_version("shairport-sync")

        assert result["status"] == "unreadable"
        assert result["versions"] == {}
        assert result["errors"] == ["main: Version not detected"]

    @pytest.mark.asyncio
    async def test_a_command_that_raises_is_collected_not_propagated(self, version_service):
        """`get_all_program_status` gathers seven of these; one raising would
        empty the whole panel."""
        with patch.object(version_service, "_execute_version_command",
                          side_effect=FileNotFoundError("shairport-sync")), nothing_on_disk():
            result = await version_service.get_installed_version("shairport-sync")

        assert result["status"] == "not_installed"
        assert "shairport-sync" in result["errors"][0]

    @pytest.mark.asyncio
    async def test_a_rate_limit_hit_with_a_token_configured_is_reported_differently(
            self, version_service_with_token):
        """Without a token, 403 means "wait an hour" and the log says to add
        one. With a token it means the token is wrong or exhausted, and telling
        the operator to add the token they already added is the wrong advice."""
        mock_response = AsyncMock()
        mock_response.status = 403
        mock_response.json = AsyncMock(return_value={"message": "Bad credentials"})
        mock_session = AsyncMock()
        mock_session.get = MagicMock(return_value=AsyncMock(
            __aenter__=AsyncMock(return_value=mock_response),
            __aexit__=AsyncMock(return_value=False)))

        with patch("aiohttp.ClientSession", return_value=AsyncMock(
                __aenter__=AsyncMock(return_value=mock_session),
                __aexit__=AsyncMock(return_value=False))), \
                patch.object(version_service_with_token.logger, "warning") as warned:
            result = await version_service_with_token.get_latest_github_version("multiroom")

        assert result == {"status": "error", "message": "Bad credentials"}
        assert "despite token" in warned.call_args.args[0]

    @pytest.mark.asyncio
    async def test_a_github_read_that_raises_is_turned_into_an_error_entry(
            self, version_service):
        """`asyncio.gather(..., return_exceptions=True)` hands the raw exception
        back; without the isinstance arm the next line calls `.get` on it."""
        with patch.object(version_service, "get_installed_version", return_value={
                "status": "installed", "versions": {"main": "0.28.0"}, "errors": []}), \
                patch.object(version_service, "get_latest_github_version",
                             side_effect=OSError("Name or service not known")):
            result = await version_service.get_program_full_status("multiroom")

        assert result["latest"]["status"] == "error"
        assert "Name or service not known" in result["latest"]["message"]
        assert result["update_available"] is False

    @pytest.mark.asyncio
    async def test_a_comparison_that_blows_up_becomes_an_error_row(self, version_service):
        """`get_all_program_status` gathers seven of these; one raising past the
        handler would empty the whole programs panel instead of greying out one
        row. Note the limit of that handler, measured and left as it is: it
        builds its answer from `self.programs[program_key]`, so it can only
        catch failures for a key that exists — which every one of its four call
        sites already guarantees."""
        with patch.object(version_service, "get_installed_version", return_value={
                "status": "installed", "versions": {"main": "0.28.0"}, "errors": []}), \
                patch.object(version_service, "get_latest_github_version", return_value={
                    "status": "success", "version": "0.29.0"}), \
                patch("backend.core.updates.version.compare_versions",
                      side_effect=ValueError("invalid literal for int()")):
            result = await version_service.get_program_full_status("multiroom")

        assert result["status"] == "error"
        assert "invalid literal" in result["message"]
        assert result["name"] == version_service.programs["multiroom"]["name"]
        # Undecided, so said as a failed check — an absent `update_available`
        # is what the screen reads as "up to date".
        assert result["update_available"] is False
        assert result["check_failed"] is True


# Captured before any test patches it: ssh-keygen runs for real under the
# doubles below, which stand in for git and GitHub only.
_REAL_EXEC = asyncio.create_subprocess_exec
REPO_ROOT = Path(__file__).resolve().parents[2]


_CONSTANTS = (
    "from pathlib import Path\n"
    "MILO_DATA_DIR = Path(\"/var/lib/milo\")\n"
    "SETTINGS_FILE = MILO_DATA_DIR / \"settings.json\"\n"
    "HARDWARE_FILE = MILO_DATA_DIR / \"hardware.json\"\n"
)


def _git_in(root: Path, *args) -> str:
    return subprocess.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t",
                           *args], check=True, capture_output=True, text=True).stdout.strip()


def _write_release(root: Path, settings_version: int, comment: str, *,
                   settings_module: str = "backend/core/settings.py") -> None:
    """One release's tree as the return check reads it: the data set
    (data_snapshot.py over constants.py) and its two owners' sources.
    HardwareService sits at one schema in every release, so the running tree
    always declares more than the owner that moved."""
    for stale in (root / "backend").rglob("*.py") if (root / "backend").exists() else ():
        stale.unlink()
    owner = settings_module[:-3].replace("/", ".") + ".SettingsService"
    files = {
        "backend/config/constants.py": _CONSTANTS,
        "backend/core/updates/data_snapshot.py": (
            "from backend.config.constants import HARDWARE_FILE, SETTINGS_FILE\n"
            "VERSIONED_DATA_FILES: dict = {\n"
            f"    \"{owner}\": SETTINGS_FILE,\n"
            "    \"backend.hardware.service.HardwareService\": HARDWARE_FILE,\n"
            "}\n"
        ),
        settings_module: f"# {comment}\nclass SettingsService:\n    SCHEMA_VERSION: int = {settings_version}\n",
        "backend/hardware/service.py": "class HardwareService:\n    SCHEMA_VERSION = 2\n",
    }
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)


def _two_releases(root: Path, *, bump: bool, head: str = "v0.3.0", move: bool = False) -> Path:
    """A real checkout holding two releases, v0.2.0 then v0.3.0, HEAD on `head`.

    The second commit raises SettingsService's SCHEMA_VERSION when `bump`, and
    otherwise moves a line beside it; with `move`, it also moves the class to
    another module, which the data set names in its place.
    """
    root.mkdir()
    _git_in(root, "init", "-q", "-b", "main")
    _write_release(root, 4, "first")
    _git_in(root, "add", "-A")
    _git_in(root, "commit", "-qm", "first")
    _git_in(root, "tag", "v0.2.0")
    _write_release(root, 5 if bump else 4, "second",
                   **({"settings_module": "backend/core/settings_service.py"} if move else {}))
    _git_in(root, "add", "-A")
    _git_in(root, "commit", "-qm", "second")
    _git_in(root, "tag", "v0.3.0")
    _git_in(root, "checkout", "-q", head)
    return root


def _a_unit_behind_its_origin(tmp_path: Path, *, hotfix_settings_version: int) -> tuple[Path, str]:
    """A unit on v0.3.0 (which raised SettingsService to 5), cloned from an
    origin that has since published v0.2.1: a fix cut on the v0.2 line, off
    v0.2.0, that the unit has never fetched. Returns (the unit, v0.2.1's commit)."""
    origin = _two_releases(tmp_path / "origin", bump=True)
    _git_in(origin, "checkout", "-q", "-b", "v0.2", "v0.2.0")
    _write_release(origin, hotfix_settings_version, "the fix")
    _git_in(origin, "commit", "-qam", "the fix")
    _git_in(origin, "tag", "v0.2.1")
    _git_in(origin, "checkout", "-q", "main")
    unit = tmp_path / "milo"
    subprocess.run(["git", "clone", "-q", "--no-local", "--no-tags", "--single-branch",
                    "--branch", "main", str(origin), str(unit)], check=True, capture_output=True)
    _git_in(unit, "fetch", "-q", "origin", "refs/tags/v0.3.0:refs/tags/v0.3.0")
    _git_in(unit, "checkout", "-q", "v0.3.0")
    return unit, _git_in(origin, "rev-parse", "v0.2.1^{commit}")


def _signed_release_assets(service, tag):
    """The asset list of a release this channel built and its owner signed."""
    milo = service.programs["milo"]
    manifest = milo["release_manifest_url"].format(tag=tag).rsplit("/", 1)[-1]
    return [{"name": name} for name in (
        f"milo-frontend-{tag}.tar.gz", f"milo-frontend-{tag}.tar.gz.sha256",
        manifest, f"{manifest}.sig",
    )]


class _MiloGitHub:
    """GitHub as Milō's offer reads it: `releases/latest` naming `tag` with
    `assets`, and the release download host serving exactly `files` — a 404
    for anything else, a 500 for a URL in `failing`. Records every URL asked."""

    def __init__(self, tag, assets, files):
        self.release = {
            "tag_name": tag,
            "published_at": "2026-11-21T00:00:00Z",
            "html_url": f"https://github.com/leodurandfr/milo-os/releases/tag/{tag}",
            "assets": assets,
        }
        self.files = files
        self.failing: set = set()
        self.requested: list = []

    def serving(self):
        return patch("aiohttp.ClientSession", side_effect=lambda *a, **k: self._session())

    def _session(self):
        github = self

        class _Response:
            def __init__(self, url):
                github.requested.append(url)
                self._body = github.files.get(url)
                if url.startswith("https://api.github.com/"):
                    self.status = 200
                elif url in github.failing:
                    self.status = 500
                else:
                    self.status = 200 if self._body is not None else 404

            async def json(self):
                return github.release

            @property
            def content(self):
                body = self._body

                class _Content:
                    async def iter_chunked(self, size):
                        for start in range(0, len(body), size):
                            yield body[start:start + size]

                return _Content()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class _Session:
            def get(self, url, **kwargs):
                return _Response(url)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        return _Session()


class TestTheMiloReleaseOffer:
    """Milo's row is decided on tag identity, not on version order.

    Milo is the app, not a dependency: it does not track an upstream project
    whose numbers only ever grow, it moves between the releases of this repo.
    Comparing versions there produced the state the whole update surface exists
    to make impossible — measured on the appliance, the row read
    `installed 0.1.0, latest 0.0.1, up to date` on a unit sitting 2017 commits
    past the tag whose number it was printing, offering nothing and able to
    install nothing.

    Three behaviours fall out of asking the question of the tag instead, and all
    three are the point: a pre-release is never offered, a withdrawn release is
    offered back to the units that took it, and a tree that is not at a tag is
    offered nothing at all.
    """

    @pytest.fixture(autouse=True)
    def _signing_key(self, version_service, tmp_path):
        """The key this unit trusts: every release `_row` publishes is signed
        with it unless a test says otherwise."""
        self.key = make_key(tmp_path / "keys")
        version_service.programs["milo"]["release_signing_key"] = str(self.key.allowed_signers)

    def _signed_files(self, service, tag, signature=None, commit="c" * 40):
        """The manifest and signature a signed release `tag` publishes."""
        url = service.programs["milo"]["release_manifest_url"].format(tag=tag)
        manifest = manifest_for(tag, commit, "d" * 64)
        return {url: manifest, f"{url}.sig": self.key.sign(manifest) if signature is None else signature}

    async def _row(self, service, *, exact, published, described=None, assets=None,
                   files=None, github=None, repo=None, commit=None):
        """One milo row, with both git reads and GitHub doubled.

        `exact` is what `git describe --tags --exact-match` answers — the tag,
        or None when HEAD is past one. `described` is the `--always` output the
        row falls back to for a development checkout. They are doubled
        separately because which of the two the offer reads *is* the question:
        one string answering both cannot tell "v0.2.0-rc1" (a tag) from
        "v0.1.0-2017-g36b9a0d7" (a tree 2017 commits past one). `published`
        None is a GitHub that does not answer. The release carries its frontend
        and a manifest signed by the trusted key unless `assets` and `files`
        say otherwise; ssh-keygen is the real one. Every ref of the doubled git
        holds this tree's own files, so a return crosses no data format; with
        `repo`, git is the real one over that checkout and `exact` is unused,
        and the manifest names `commit` — by default, the one `published`
        names there.
        """
        described = described or exact or "36b9a0d7"
        if repo is not None:
            service.programs["milo"]["git_path"] = str(repo)
            service.programs["milo"]["commands"] = {
                "main": ["git", "-C", str(repo), "describe", "--tags", "--always"]}

        async def git(*argv, **kwargs):
            if argv[0] == "ssh-keygen" or repo is not None:
                return await _REAL_EXEC(*argv, **kwargs)
            proc = AsyncMock()
            if "--exact-match" in argv:
                proc.returncode = 0 if exact else 128
                proc.communicate = AsyncMock(
                    return_value=((exact or "").encode(), b"fatal: no tag exactly matches")
                )
            elif "show" in argv:
                proc.returncode = 0
                proc.communicate = AsyncMock(return_value=(
                    (REPO_ROOT / argv[-1].split(":", 1)[1]).read_bytes(), b""))
            else:
                proc.returncode = 0
                proc.communicate = AsyncMock(return_value=(described.encode(), b""))
            return proc

        if published is None:
            served = patch("aiohttp.ClientSession", side_effect=Exception("no network"))
        else:
            if github is None:
                github = _MiloGitHub(
                    published, _signed_release_assets(service, published) if assets is None else assets,
                    self._signed_files(service, published, commit=commit or (
                    _git_in(repo, "rev-parse", f"{published}^{{commit}}") if repo is not None
                    else "c" * 40)) if files is None else files,
                )
            served = github.serving()
        with patch("asyncio.create_subprocess_exec", side_effect=git), served:
            return await service.get_program_full_status("milo")

    @pytest.mark.asyncio
    async def test_a_unit_at_a_tag_that_is_not_the_release_is_offered_it(self, version_service):
        row = await self._row(version_service, exact="v0.2.0", published="v0.3.0")

        assert row["update_available"] is True
        assert row["latest"]["tag_name"] == "v0.3.0"
        assert row["development_build"] is False
        assert row["installed"]["release_tag"] == "v0.2.0"

    @pytest.mark.asyncio
    async def test_a_unit_at_the_published_release_is_offered_nothing(self, version_service):
        row = await self._row(version_service, exact="v0.2.0", published="v0.2.0")

        assert row["update_available"] is False
        assert row["development_build"] is False

    @pytest.mark.asyncio
    async def test_the_installed_tag_is_asked_of_git_rather_than_parsed(self, version_service):
        """The shape of a `git describe --tags --always` output cannot answer it.
        "v0.2.0-rc1" is a tag and "v0.1.0-2017-g36b9a0d7" is not, and nothing but
        the convention of a suffix separates them — so git is asked directly.
        """
        seen = []

        async def git(*argv, **kwargs):
            seen.append(argv)
            proc = AsyncMock()
            proc.returncode = 0
            proc.communicate = AsyncMock(return_value=(b"v0.2.0", b""))
            return proc

        with patch("asyncio.create_subprocess_exec", side_effect=git), \
                _patch_github_release("v0.2.0"):
            await version_service.get_program_full_status("milo")

        assert seen, "no git command ran at all"
        assert any("--exact-match" in argv for argv in seen), seen

    @pytest.mark.asyncio
    async def test_a_tree_that_is_not_at_a_tag_is_a_development_build(self, version_service):
        """Such a tree is not behind a release, it is outside the channel: the
        install checks out a tag, so there is nothing for it to move between,
        and `git checkout --force` over uncommitted work is not an update.
        """
        row = await self._row(version_service, exact=None,
                              described="v0.2.0-2017-g36b9a0d7", published="v0.3.0")

        assert row["development_build"] is True
        assert row["update_available"] is False
        assert row["installed"]["release_tag"] is None

    @pytest.mark.asyncio
    async def test_a_checkout_with_no_tag_at_all_is_a_development_build(self, version_service):
        """`--always` falls back to a bare sha. A shallow clone reaches this."""
        row = await self._row(version_service, exact=None, described="36b9a0d7",
                              published="v0.3.0")

        assert row["development_build"] is True
        assert row["update_available"] is False

    @pytest.mark.asyncio
    async def test_a_prerelease_is_never_offered(self, version_service):
        """The property the fleet depends on.

        A pre-release exists to be installed on a unit somebody is watching, by
        somebody who chose it — never to arrive on an appliance in a living room
        because a version number went up. `releases/latest` already excludes one
        and the publish step marks it as such; refusing it here as well is what
        makes the guarantee Milō's own, so it survives either of those being
        changed by accident.
        """
        row = await self._row(version_service, exact="v0.2.0", published="v0.3.0-rc1")

        assert row["update_available"] is False
        assert "withdrawn" not in row["latest"]

    @pytest.mark.asyncio
    async def test_a_tag_shape_nobody_planned_for_is_never_offered(self, version_service):
        """The offer's contract is that what it names can be checked out and has
        a published frontend beside it. A tag that is not a plain X.Y.Z has
        neither, so it is refused rather than attempted.
        """
        row = await self._row(version_service, exact="v0.2.0", published="nightly-20260904")

        assert row["update_available"] is False

    @pytest.mark.asyncio
    async def test_a_unit_running_a_prerelease_is_not_a_development_build(self, version_service):
        """It sits on a tag, so it is told plainly what it runs. Reporting it as
        a development build would hide the one fact a test unit's operator needs.
        """
        row = await self._row(version_service, exact="v0.2.0-rc1", published="v0.1.0")

        assert row["development_build"] is False
        assert row["installed"]["release_tag"] == "v0.2.0-rc1"

    @pytest.mark.asyncio
    async def test_a_unit_running_a_prerelease_is_offered_the_stable_channel(self, version_service):
        """How a test unit gets back. The pre-release is not what the channel
        publishes, so the release that *is* published is offered — which is the
        same mechanism as a withdrawal, and the reason it needs no second one.
        """
        row = await self._row(version_service, exact="v0.2.0-rc1", published="v0.2.0")

        assert row["update_available"] is True
        assert row["latest"]["tag_name"] == "v0.2.0"

    @pytest.mark.asyncio
    async def test_a_withdrawn_release_is_offered_back(self, version_service):
        """Marked pre-release or deleted because it turned out bad: it stops
        being what `releases/latest` names, and every unit that took it is
        offered the return on its next check. Retracting is one gesture on
        GitHub, not N units visited one by one — which is the capability the
        semver comparison could not express at all, since it only ever looked
        upwards.
        """
        row = await self._row(version_service, exact="v0.3.0", published="v0.2.0")

        assert row["update_available"] is True
        assert row["latest"]["tag_name"] == "v0.2.0"
        assert row["latest"]["withdrawn"] is True

    @pytest.mark.asyncio
    async def test_an_ordinary_update_is_not_flagged_as_a_withdrawal(self, version_service):
        """The flag is what lets the button name itself, so it must not be set
        on the direction every update takes.
        """
        row = await self._row(version_service, exact="v0.2.0", published="v0.3.0")

        assert row["latest"]["withdrawn"] is False

    @pytest.mark.asyncio
    async def test_a_release_that_published_no_frontend_is_not_offered(self, version_service):
        """Half of "can this be installed" is an artefact, not a ref.

        A tag pushed without CI, a build that died after publishing the release,
        or a release predating this channel: the checkout would work and the
        frontend download would 404, so the unit walks through a ref move and a
        reboot to arrive at its own rollback. Measured on v0.0.1 — the one
        release this repo carried before the channel existed, offered to the
        appliance while carrying no asset at all.
        """
        row = await self._row(version_service, exact="v0.2.0", published="v0.3.0",
                              assets=[])

        assert row["update_available"] is False
        # Refused, not "up to date": the channel served a release this unit
        # will not install, as it does for one nobody signed.
        assert row["refused"] == "signature"
        assert row["check_failed"] is False

    @pytest.mark.asyncio
    async def test_a_signed_release_whose_frontend_is_missing_is_refused(self, version_service):
        """The manifest and its signature are there, the frontend the install
        downloads is not: the same refusal, before any download."""
        assets = [a for a in _signed_release_assets(version_service, "v0.3.0")
                  if a["name"] != "milo-frontend-v0.3.0.tar.gz"]
        github = _MiloGitHub("v0.3.0", assets, self._signed_files(version_service, "v0.3.0"))

        row = await self._row(version_service, exact="v0.2.0", published="v0.3.0", github=github)

        assert row["update_available"] is False
        assert row["refused"] == "signature"
        assert github.requested == ["https://api.github.com/repos/leodurandfr/milo-os/releases/latest"]

    @pytest.mark.asyncio
    async def test_a_release_carrying_some_other_asset_is_not_offered(self, version_service):
        """The image alone is not enough — the unit installs the frontend."""
        row = await self._row(version_service, exact="v0.2.0", published="v0.3.0",
                              assets=[{"name": "2026-09-04-milo.img.xz"}])

        assert row["update_available"] is False
        assert row["refused"] == "signature"

    @pytest.mark.asyncio
    async def test_a_github_that_did_not_answer_offers_nothing(self, version_service):
        """The settings screen must render on a unit with no internet, and an
        unanswered fetch is not a release to compare against — but the tag the
        unit sits on is still read: it is a local fact.
        """
        row = await self._row(version_service, exact="v0.2.0", published=None)

        assert row["update_available"] is False
        assert row["development_build"] is False
        assert row["installed"]["release_tag"] == "v0.2.0"
        # Offered nothing is not up to date: the screen says the check failed.
        assert row["check_failed"] is True

    @pytest.mark.asyncio
    async def test_a_unit_on_the_published_release_did_not_fail_its_check(self, version_service):
        row = await self._row(version_service, exact="v0.2.0", published="v0.2.0")

        assert row["check_failed"] is False

    @pytest.mark.asyncio
    async def test_a_development_build_says_so_without_github(self, version_service):
        """Whether the tree sits on a tag is asked of git, not of GitHub. Read
        only after a release answered, an offline checkout past its tag had no
        `development_build`, and the row fell back to "up to date"."""
        row = await self._row(version_service, exact=None, published=None)

        assert row["update_available"] is False
        assert row["development_build"] is True
        # Outside the channel there was nothing to ask GitHub about.
        assert row["check_failed"] is False

    # ── the signature ────────────────────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_a_signed_release_is_offered_and_says_nothing_is_refused(self, version_service):
        row = await self._row(version_service, exact="v0.2.0", published="v0.3.0")

        assert row["update_available"] is True
        assert row["refused"] is None

    @pytest.mark.asyncio
    async def test_a_release_nobody_signed_is_refused_rather_than_offered(self, version_service):
        """A release published without the owner's signature — the one an
        account that can publish could put up. Offered, it would draw a button
        the install refuses at every press; read as "up to date", the row would
        hide that the channel served something this unit will not run."""
        unsigned = [{"name": "milo-frontend-v0.3.0.tar.gz"},
                    {"name": "milo-frontend-v0.3.0.tar.gz.sha256"}]

        row = await self._row(version_service, exact="v0.2.0", published="v0.3.0",
                              assets=unsigned, files={})

        assert row["update_available"] is False
        assert row["refused"] == "signature"
        assert row["check_failed"] is False

    @pytest.mark.asyncio
    async def test_a_release_signed_by_a_key_this_unit_does_not_list_is_refused(
            self, version_service, tmp_path):
        intruder = make_key(tmp_path / "intruder", name="intruder")
        url = version_service.programs["milo"]["release_manifest_url"].format(tag="v0.3.0")
        manifest = manifest_for("v0.3.0", "c" * 40, "d" * 64)

        row = await self._row(version_service, exact="v0.2.0", published="v0.3.0",
                              files={url: manifest, f"{url}.sig": intruder.sign(manifest)})

        assert row["update_available"] is False
        assert row["refused"] == "signature"

    @pytest.mark.asyncio
    async def test_a_withdrawal_to_a_release_nobody_signed_is_refused_too(self, version_service):
        """The return is an install like any other: a release published
        before signing is not a way back a unit takes on the channel's word."""
        row = await self._row(version_service, exact="v0.3.0", published="v0.2.0",
                              assets=[{"name": "milo-frontend-v0.2.0.tar.gz"}], files={})

        assert row["update_available"] is False
        assert row["refused"] == "signature"
        assert "withdrawn" not in row["latest"]

    @pytest.mark.asyncio
    async def test_a_signature_that_could_not_be_read_is_a_failed_check(self, version_service):
        """GitHub answered which release is current and then failed the
        download: nothing was verified either way, so the row offers a retry,
        not a refusal of a release that may be fine."""
        github = _MiloGitHub("v0.3.0", _signed_release_assets(version_service, "v0.3.0"),
                             self._signed_files(version_service, "v0.3.0"))
        github.failing.add(version_service.programs["milo"]["release_manifest_url"].format(tag="v0.3.0"))

        row = await self._row(version_service, exact="v0.2.0", published="v0.3.0", github=github)

        assert row["update_available"] is False
        assert row["check_failed"] is True
        assert row["refused"] is None

    @pytest.mark.asyncio
    async def test_a_listed_signature_the_host_does_not_serve_is_a_failed_check(self, version_service):
        """The release's listing names the signature and the download host
        answers 404 for it: the host failed, the release lacks nothing. Read as
        a refusal, the row would say *Refused: signature* of a release that may
        be fine, for an hour, with no Retry to ask again."""
        url = version_service.programs["milo"]["release_manifest_url"].format(tag="v0.3.0")
        files = self._signed_files(version_service, "v0.3.0")
        del files[f"{url}.sig"]

        row = await self._row(version_service, exact="v0.2.0", published="v0.3.0", files=files)

        assert row["check_failed"] is True
        assert row["refused"] is None

    @pytest.mark.asyncio
    async def test_a_release_is_verified_once_not_at_every_status_read(self, version_service):
        """Every opening of the update screen reads the row: a download and an
        ssh-keygen per opening would cost the screen a round trip to GitHub
        each time. A published release's assets do not change."""
        github = _MiloGitHub("v0.3.0", _signed_release_assets(version_service, "v0.3.0"),
                             self._signed_files(version_service, "v0.3.0"))
        manifest_url = version_service.programs["milo"]["release_manifest_url"].format(tag="v0.3.0")

        for _ in range(3):
            row = await self._row(version_service, exact="v0.2.0", published="v0.3.0", github=github)

        assert row["update_available"] is True
        assert github.requested.count(manifest_url) == 1, github.requested

    @pytest.mark.asyncio
    async def test_a_retry_reads_a_signature_that_could_not_be_read(self, version_service):
        """Retry is pressed on a check that failed, and a signature that could
        not be downloaded is one: answered from memory, the retry would repeat
        the failure it was pressed to get past."""
        manifest_url = version_service.programs["milo"]["release_manifest_url"].format(tag="v0.3.0")
        github = _MiloGitHub("v0.3.0", _signed_release_assets(version_service, "v0.3.0"),
                             self._signed_files(version_service, "v0.3.0"))
        github.failing.add(manifest_url)
        assert (await self._row(version_service, exact="v0.2.0", published="v0.3.0",
                                github=github))["check_failed"] is True

        github.failing.clear()
        version_service.forget_failed_checks()
        row = await self._row(version_service, exact="v0.2.0", published="v0.3.0", github=github)

        assert row["update_available"] is True
        assert github.requested.count(manifest_url) == 2, github.requested

    @pytest.mark.asyncio
    async def test_a_retry_does_not_ask_a_refused_release_again(self, version_service, tmp_path):
        """A refusal is an answer: the signature was read, and it does not
        verify. Asked again, it would say the same."""
        intruder = make_key(tmp_path / "intruder", name="intruder")
        url = version_service.programs["milo"]["release_manifest_url"].format(tag="v0.3.0")
        manifest = manifest_for("v0.3.0", "c" * 40, "d" * 64)
        github = _MiloGitHub("v0.3.0", _signed_release_assets(version_service, "v0.3.0"),
                             {url: manifest, f"{url}.sig": intruder.sign(manifest)})
        assert (await self._row(version_service, exact="v0.2.0", published="v0.3.0",
                                github=github))["refused"] == "signature"

        version_service.forget_failed_checks()
        row = await self._row(version_service, exact="v0.2.0", published="v0.3.0", github=github)

        assert row["refused"] == "signature"
        assert github.requested.count(url) == 1, github.requested

    # ── a release older than the system that runs ────────────────────────────

    def _system_files(self, service, tag, epoch):
        """A signed release `tag` whose manifest carries system `epoch`
        (None: a release from before the A/B layout, with no system keys)."""
        url = service.programs["milo"]["release_manifest_url"].format(tag=tag)
        manifest = manifest_for(tag, "c" * 40, "d" * 64)
        if epoch is not None:
            manifest += (
                f"system_epoch={epoch}\n"
                f"boot_slot=milo-system-boot-{tag}.img.xz\nboot_slot_sha256={'a' * 64}\nboot_slot_size=1\n"
                f"root_slot=milo-system-root-{tag}.img.xz\nroot_slot_sha256={'b' * 64}\nroot_slot_size=1\n"
            ).encode()
        return {url: manifest, f"{url}.sig": self.key.sign(manifest)}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("release_epoch, refused", [
        (None, "system"), (1, "system"), (2, None), (3, None),
    ], ids=["before-ab", "older", "same", "newer"])
    async def test_a_release_older_than_the_running_system_is_refused(
        self, version_service, tmp_path, release_epoch, refused,
    ):
        """A withdrawal's return to a release built for an older system would
        put its app on a slot that moved past it (a kernel, a package removed,
        the layout), which no app update undoes: the row says so instead of a
        button. A system is fixed forward, like a data format."""
        from backend.core.updates import version as version_module

        epoch_file = tmp_path / "system-epoch"
        epoch_file.write_text("2\n")
        with patch.object(version_module, "SYSTEM_EPOCH_PATH", str(epoch_file)):
            row = await self._row(version_service, exact="v0.2.0", published="v0.3.0",
                                  files=self._system_files(version_service, "v0.3.0", release_epoch))

        assert row["refused"] == refused
        assert row["update_available"] is (refused is None)

    # ── a return across a data format ────────────────────────────────────────

    @pytest.mark.asyncio
    async def test_a_return_across_a_data_format_is_refused(self, version_service, tmp_path):
        """v0.3.0 raised SettingsService's schema and was withdrawn. The return
        is an ordinary install whose data copy was dropped at v0.3.0's commit,
        so v0.2.0 would set settings.json aside and start from its defaults —
        the settings and every speaker, zone and speaker EQ, on every unit that
        took v0.3.0. Offered, the button erases them; refused, the row says so."""
        repo = _two_releases(tmp_path / "milo", bump=True)

        row = await self._row(version_service, exact=None, published="v0.2.0", repo=repo)

        assert row["installed"]["release_tag"] == "v0.3.0", "the real checkout was not read"
        assert row["update_available"] is False
        assert row["refused"] == "schema"
        assert row["check_failed"] is False
        assert "withdrawn" not in row["latest"]

    @pytest.mark.asyncio
    async def test_a_return_within_one_data_format_is_offered(self, version_service, tmp_path):
        repo = _two_releases(tmp_path / "milo", bump=False)

        row = await self._row(version_service, exact=None, published="v0.2.0", repo=repo)

        assert row["update_available"] is True
        assert row["refused"] is None
        assert row["latest"]["withdrawn"] is True

    @pytest.mark.asyncio
    async def test_an_update_across_a_data_format_is_still_offered(self, version_service, tmp_path):
        """Only a return is judged: going forward is what a schema bump is for."""
        repo = _two_releases(tmp_path / "milo", bump=True, head="v0.2.0")

        row = await self._row(version_service, exact=None, published="v0.3.0", repo=repo)

        assert row["installed"]["release_tag"] == "v0.2.0"
        assert row["update_available"] is True
        assert row["latest"]["withdrawn"] is False

    @pytest.mark.asyncio
    async def test_a_return_across_a_moved_owner_is_still_refused(self, version_service, tmp_path):
        """v0.3.0 moved SettingsService to another module and raised its
        schema in the same release. Paired by class path, v0.2.0 read "no such
        owner" — so "nothing to lose" — and the return was offered: v0.2.0
        still reads settings.json under its old module, and sets it aside. The
        two releases are paired by the file each one's data set names."""
        repo = _two_releases(tmp_path / "milo", bump=True, move=True)

        row = await self._row(version_service, exact=None, published="v0.2.0", repo=repo)

        assert row["refused"] == "schema"
        assert row["update_available"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("hotfix_settings_version, offered", [(4, False), (5, True)])
    async def test_a_return_to_a_release_this_checkout_never_fetched_is_judged(
            self, version_service, tmp_path, hotfix_settings_version, offered):
        """v0.3.0 is withdrawn and the channel falls back to v0.2.1, cut after
        this unit last fetched — its tag, its commit, all of it new here.
        Nothing fetches outside an install, so judged from the local tags the
        row read "check failed" for good, Retry included, and every unit that
        took v0.3.0 had no way back. The release the manifest names is fetched
        and judged: refused when the fix kept v0.2's format, offered when it
        carried v0.3.0's."""
        repo, commit = _a_unit_behind_its_origin(
            tmp_path, hotfix_settings_version=hotfix_settings_version)

        row = await self._row(version_service, exact=None, published="v0.2.1", repo=repo,
                              commit=commit)

        assert row["installed"]["release_tag"] == "v0.3.0"
        assert row["check_failed"] is False
        assert row["update_available"] is offered
        assert row["refused"] == (None if offered else "schema")

    @pytest.mark.asyncio
    async def test_a_return_that_cannot_be_fetched_is_a_failed_check_asked_once(
            self, version_service, tmp_path, caplog):
        """Nothing tells whether the return crosses a format (the commit the
        manifest names is nowhere this unit can fetch): not offered, not
        refused — the check did not happen. Remembered like a failed release
        read, so the screen's every opening does not fetch and warn again;
        the screen's Retry asks afresh."""
        repo = _two_releases(tmp_path / "milo", bump=False)

        rows = [await self._row(version_service, exact=None, published="v0.2.1", repo=repo,
                                commit="e" * 40) for _ in range(2)]
        version_service.forget_failed_checks()
        await self._row(version_service, exact=None, published="v0.2.1", repo=repo, commit="e" * 40)

        for row in rows:
            assert row["update_available"] is False
            assert row["refused"] is None
            assert row["check_failed"] is True
        assert caplog.text.count("The data formats of release v0.2.1 could not be compared") == 2
