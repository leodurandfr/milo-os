"""Reading and writing `/etc/snapserver.conf`, and waiting for the control
socket the restart closed (`wait_for_control`) — the restart itself is
`AudioRoutingService.restart_snapserver`, issued by the server-config route.

What breaks when these fail: this is the write half of the network-preset
resource — the one endpoint on the appliance that edits a file under `/etc` and
then restarts a daemon whose restart **cuts the sound in every room**. Measured
2026-08-27, all four steps ran at 0 %: `_read_snapserver_conf`,
`_modify_config_content`, `_update_config_file` and the restart (then a method
here) were 68 of this module's 93 uncovered lines, and B1 closed with them named
and untouched.

The read half already paid for its own defect (B1-1: the daemon nests streams
under `"server"`, so the merge collapsed to the file and the settings page
reported a preset snapserver was not running). The write half carries three
invariants nothing was holding:

* **the argv is the contract.** `sudo milo-deploy-update write-config <tmp> <dest>`
  is the `milo` user's only way to write `/etc`. Sudoers grants the whole
  helper, so what holds the argv is the helper's own validation: the verb, a
  source under `/tmp` or `/var/tmp`, a destination under `/etc`. A changed verb,
  a reordered pair or a staging file elsewhere is a refusal on the unit and
  nowhere else.
* **a failed write must not reach the restart.** The file lands on disk *before*
  snapserver is asked to reload it, so an accepted write followed by a refused
  restart already leaves the new preset on disk with the old one playing. A
  write that failed and restarted anyway would cut every room for nothing —
  held at the route, which issues the restart
  (`test_routes_snapcast.py::test_write_server_config_failure_is_not_a_200`).
* **32-bit is forced, whatever the caller asked for.** `sampleformat` is the
  pipeline's own format, not a preference.

Every subprocess spawn in this file is replaced, not observed: this checkout is
the appliance, `DEPLOY_UPDATE_CMD` is a real root-owned helper, and the systemd
manager here restarts the live snapserver. `snapserver_conf` and the staging
directory are pointed at the pytest tmpdir for the same reason.
"""
import asyncio
import fnmatch
import ipaddress
import logging
import os
import re
import stat
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.config.constants import DEPLOY_UPDATE_CMD
from backend.core.multiroom import snapcast
from backend.core.multiroom.snapcast import (
    SNAPSERVER_CONTROL_ADDRESS,
    SnapcastRequestError,
    SnapcastService,
)
from backend.tests.architecture.test_multiroom_capture_map import conf_sections, flashed_conf
from backend.tests.snapserver_world import FakeSnapserver, serving

DEPLOY_HELPER = Path(__file__).resolve().parents[2] / "rootfs/usr/local/bin/milo-deploy-update"

LIVE_CONF = """\
# Snapserver configuration
[stream]
default_source = Multiroom
buffer = 700
codec = flac
chunk_ms = 40
sampleformat = 48000:32:2
# chunk_ms = 10   ; documented alternative, not in force
source = meta:///Bluetooth/ROC/Spotify?name=Multiroom
source = alsa:///?name=Bluetooth&device=hw:1,1,1&idle_threshold=5000
source = alsa:///?name=ROC&device=hw:1,1,2&idle_threshold=5000

[http]
enabled = true
bind_to_address = 0.0.0.0
port = 1780
doc_root = /usr/share/snapserver/snapweb/

[server]
threads = 4
"""

# The server's conf as it stood on 2026-11-02, flashed before DLNA left the
# repository on 2026-09-24 and tuned since from the settings page.
UNIT_CONF = """\
[stream]
default_source = Multiroom

buffer = 200
codec = pcm
chunk_ms = 20
sampleformat = 48000:32:2

source = meta:///Bluetooth/ROC/Spotify/Radio/Podcast/AirPlay/CD/DLNA/Qobuz/Tidal/MusicLibrary?name=Multiroom

source = alsa:///?name=Bluetooth&device=hw:1,1,1&idle_threshold=5000
source = alsa:///?name=ROC&device=hw:1,1,2&idle_threshold=5000
source = alsa:///?name=Spotify&device=hw:1,1,3&idle_threshold=5000
source = alsa:///?name=Radio&device=hw:1,1,4&idle_threshold=5000
source = alsa:///?name=Podcast&device=hw:1,1,5&idle_threshold=5000
source = alsa:///?name=AirPlay&device=hw:1,1,6&idle_threshold=5000
source = alsa:///?name=CD&device=hw:1,1,7&idle_threshold=5000
source = alsa:///?name=DLNA&device=hw:2,1,0&idle_threshold=5000
source = alsa:///?name=Qobuz&device=hw:2,1,1&idle_threshold=5000
source = alsa:///?name=MusicLibrary&device=hw:2,1,2&idle_threshold=5000
source = alsa:///?name=Tidal&device=hw:2,1,3&idle_threshold=5000

[http]
enabled = true
bind_to_address = 0.0.0.0
port = 1780
doc_root = /usr/share/snapserver/snapweb/

[server]
threads = 4

[logging]
enabled = true
"""


CONTROL = ("http", "tcp-control")


def _source_lines(conf):
    return [ln for ln in conf.splitlines() if ln.strip().startswith("source =")]


def _unowned(conf):
    """The setting and comment lines the backend does not own: neither a capture
    nor in a control section."""
    kept, section = [], None
    for line in conf.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            section = stripped[1:-1]
        if stripped and section not in CONTROL and not stripped.startswith("source ="):
            kept.append(line)
    return kept


class SpawnedPastTheGuards(BaseException):
    """A real subprocess was about to run.

    BaseException-derived: `_update_config_file` is wrapped in
    `@handle_errors`, which catches `Exception` and returns the
    declared default — an ordinary error would leave the run green with a real
    `sudo` having been attempted.
    """


class FakeProc:
    """Stands in for the deploy wrapper, and records how it was invoked."""

    def __init__(self, returncode=0, stderr=b""):
        self.returncode = returncode
        self._stderr = stderr

    async def communicate(self):
        return b"", self._stderr


@pytest.fixture
def service(tmp_path, monkeypatch):
    """The service with its conf redirected and every spawn wired to explode."""

    def _never(*args, **kwargs):
        raise SpawnedPastTheGuards(f"a subprocess was spawned past the doubles: {args}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _never)
    svc = SnapcastService()
    svc.snapserver_conf = tmp_path / "snapserver.conf"
    svc.snapserver_conf.write_text(LIVE_CONF)
    return svc


@pytest.fixture
def staging(tmp_path, monkeypatch):
    """Point the staging directory at the pytest tmpdir: the real one is /tmp,
    which this checkout shares with the live backend."""
    staged = tmp_path / "staging"
    staged.mkdir()
    monkeypatch.setattr(snapcast, "STAGING_DIR", str(staged))
    return staged


@pytest.fixture
def deploy(monkeypatch, staging):
    """Replace the privileged write with a double that records its argv, and
    what the staged file held when the wrapper was called: the writer removes
    it once the wrapper has answered."""
    calls, staged = [], []
    outcome = {"proc": FakeProc()}

    async def _exec(*args, **kwargs):
        calls.append(args)
        staged.append(Path(args[4]).read_text())
        return outcome["proc"]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _exec)
    return calls, staged, outcome


class TestReadingTheConfFile:
    """The parser. Its `buffer` is the only place `buffer_ms` exists at all —
    snapserver's JSON-RPC does not expose it."""

    async def test_it_reads_the_stream_section_the_settings_page_shows(self, service):
        parsed = (await service._read_snapserver_conf())["parsed_config"]

        assert parsed["stream"]["buffer"] == "700"
        assert parsed["stream"]["codec"] == "flac"
        assert parsed["stream"]["chunk_ms"] == "40"
        assert parsed["stream"]["sampleformat"] == "48000:32:2"

    async def test_every_source_line_is_kept_not_just_the_last(self, service):
        """`[stream]` carries one `source =` per audio source — ten on this
        appliance. Storing them as a plain key would keep one and lose the rest,
        which is the list `provisioning/snapcast.sh` builds the whole ALSA loopback
        map from."""
        parsed = (await service._read_snapserver_conf())["parsed_config"]

        assert parsed["stream"]["sources"] == [
            "meta:///Bluetooth/ROC/Spotify?name=Multiroom",
            "alsa:///?name=Bluetooth&device=hw:1,1,1&idle_threshold=5000",
            "alsa:///?name=ROC&device=hw:1,1,2&idle_threshold=5000",
        ]

    async def test_a_value_containing_an_equals_sign_survives_intact(self, service):
        """Every `source` line is a URI with a query string. Splitting on every
        `=` instead of the first would raise on each of them, and the whole parse
        is fail-open — the settings page would silently show defaults."""
        service.snapserver_conf.write_text(
            "[stream]\nsource = alsa:///?name=CD&device=hw:1,1,7&idle_threshold=5000\n"
        )

        parsed = (await service._read_snapserver_conf())["parsed_config"]

        assert parsed["stream"]["sources"] == [
            "alsa:///?name=CD&device=hw:1,1,7&idle_threshold=5000"
        ]

    async def test_sections_are_kept_apart(self, service):
        """`[http]` and `[server]` hold keys with no overlap today, but the
        writer's whole guard is "am I inside [stream]" — a parser that flattened
        them would make the reader disagree with the writer about scope."""
        parsed = (await service._read_snapserver_conf())["parsed_config"]

        assert parsed["http"]["port"] == "1780"
        assert parsed["server"]["threads"] == "4"
        assert "port" not in parsed["stream"]

    async def test_a_commented_key_inside_a_section_is_not_a_setting(self, service):
        """`provisioning/snapcast.sh` leaves documented alternatives in the file. Read
        as live values they would go straight into the settings page, and the
        page's own write path would then make them real."""
        parsed = (await service._read_snapserver_conf())["parsed_config"]

        assert parsed["stream"]["chunk_ms"] == "40"
        assert not any(k.startswith("#") for k in parsed["stream"])
        assert "" not in parsed

    async def test_a_key_before_any_section_is_ignored_not_fatal(self, service):
        """The parse is fail-open as a whole, so anything that raises inside it
        costs the *entire* file — `buffer_ms` included, which exists nowhere
        else. A hand-edited conf with a stray leading key must cost that key."""
        service.snapserver_conf.write_text("orphan = 1\n" + LIVE_CONF)

        parsed = (await service._read_snapserver_conf())["parsed_config"]

        assert parsed["stream"]["buffer"] == "700"
        assert "orphan" not in parsed

    async def test_a_fresh_image_without_the_file_is_not_an_error(self, service, caplog):
        """`GET /api/routing/snapcast/server-config` runs on every settings-page
        open. Reaching the fail-open catch instead of the guard turns each one
        into an ERROR line, which is what raises the UI's fault banner."""
        service.snapserver_conf.unlink()

        with caplog.at_level(logging.ERROR, logger="backend.core.multiroom.snapcast"):
            assert await service._read_snapserver_conf() == {}

        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    async def test_the_raw_text_is_returned_alongside_the_parse(self, service):
        """`_update_config_file` rewrites the file it read; the parse alone
        cannot reproduce comments, ordering or the source list."""
        result = await service._read_snapserver_conf()

        assert result["raw_content"] == LIVE_CONF

    async def test_a_missing_file_is_an_empty_parse_not_a_failure(self, service):
        """A fresh image before `provisioning/snapcast.sh` has run. The read is
        fail-open by design so the settings page loads with defaults."""
        service.snapserver_conf.unlink()

        assert await service._read_snapserver_conf() == {}


class TestRewritingTheStreamSection:
    """`_modify_config_content`: what actually changes on disk."""

    def test_the_wire_name_and_the_file_name_are_bridged(self, service):
        """The conf calls it `buffer`, the API calls it `buffer_ms`. They are one
        setting, and the mapping lives only here."""
        out = service._modify_config_content(LIVE_CONF, {"buffer_ms": 1500})

        assert "buffer = 1500" in out
        assert "buffer = 700" not in out

    def test_the_sample_format_is_forced_regardless_of_what_was_asked(self, service):
        """32-bit is the pipeline's format, not a user preference: CamillaDSP and
        every ALSA loopback leg are configured for it."""
        out = service._modify_config_content(LIVE_CONF, {"sampleformat": "44100:16:2"})

        assert "sampleformat = 48000:32:2" in out
        assert "44100:16:2" not in out

    def test_keys_outside_the_stream_section_are_left_alone(self, service):
        """`[server]` sets the thread count. A writer that matched a stream key
        by name anywhere in the file would rewrite it from a stream payload."""
        content = LIVE_CONF.replace("[server]\nthreads = 4", "[server]\ncodec = 4")

        out = service._modify_config_content(content, {"codec": "opus"})

        assert "[stream]" in out and "codec = opus" in out
        assert conf_sections(out)["server"] == {"codec": "4"}

    def test_a_commented_key_is_not_revived(self, service):
        """`provisioning/snapcast.sh` leaves documentation lines in the file; turning
        one into a live setting would change behaviour nobody asked for."""
        content = LIVE_CONF.replace("buffer = 700", "# buffer = 700")

        out = service._modify_config_content(content, {"buffer_ms": 1500})

        assert "# buffer = 700" in out
        assert "buffer = 1500" not in out

    def test_a_write_carries_the_capture_map_and_keeps_everything_else(self, service):
        """The `source =` lines are the ALSA loopback map and the control
        sections the ports snapserver opens, so a preset write leaves them as
        the backend's tables say, never as it found them: copied, a stale map or
        an open port would be written back with every new preset. Every other
        line is the payload's or nobody's, and stays."""
        out = service._modify_config_content(LIVE_CONF, {"chunk_ms": 20})

        assert _source_lines(out) == _source_lines(flashed_conf())
        assert _control(out) == _control(flashed_conf())
        assert _unowned(out) == [
            ln.replace("chunk_ms = 40", "chunk_ms = 20") for ln in _unowned(LIVE_CONF)
        ]

    def test_a_key_absent_from_the_file_is_silently_dropped(self, service):
        """Measured limit, recorded rather than fixed (B1-9).

        The writer only rewrites lines that already exist, so a setting with no
        line in `[stream]` is lost while `write_server_config` returns success
        and restarts snapserver anyway. Latent on this fleet only because
        `provisioning/snapcast.sh` writes all four keys — an image that omitted one,
        or a fifth setting added to the payload, would fail exactly this way.
        """
        content = LIVE_CONF.replace("chunk_ms = 40\n", "")

        out = service._modify_config_content(content, {"chunk_ms": 20})

        live = [ln for ln in out.splitlines() if ln.strip().startswith("chunk_ms")]
        assert live == []


class TestTheWriteToEtc:
    """`_update_config_file`: the one privileged write on this path."""

    async def test_the_deploy_wrapper_is_called_with_the_argv_it_validates(
        self, service, deploy, staging
    ):
        """Invariant 1. The `milo` user's only route to `/etc/snapserver.conf` is
        this helper, which refuses any other verb, a source outside `/tmp` or
        `/var/tmp` and a destination outside `/etc`: a changed verb, a reordered
        pair or a staging file elsewhere is a refusal that reproduces on a unit
        and nowhere else."""
        calls, _, _ = deploy

        assert await service._update_config_file({"buffer_ms": 1500}) is True

        assert len(calls) == 1
        sudo, option, helper, verb, source, destination = calls[0]
        assert (sudo, option, helper, verb, destination) == (
            "sudo", "-n", DEPLOY_UPDATE_CMD, "write-config", str(service.snapserver_conf),
        )
        assert Path(source).parent == staging
        assert Path(source).name.startswith("snapserver.conf.")

    def test_the_staging_directory_is_one_the_wrapper_accepts(self):
        """The helper takes its source only where `validate_temp_path` says, so a
        staging directory moved elsewhere refuses every write on the unit, with
        the fixtures here pointing it at the tmpdir."""
        helper = DEPLOY_HELPER.read_text()
        body = helper.split("validate_temp_path() {", 1)[1].split("\n}", 1)[0]
        accepted = re.search(r"^\s*(\S+)\)\s*;;", body, re.MULTILINE).group(1).split("|")
        assert accepted and all(pattern.startswith("/") for pattern in accepted)

        assert any(
            fnmatch.fnmatchcase(f"{snapcast.STAGING_DIR}/snapserver.conf.x1y2z3", pattern)
            for pattern in accepted
        )

    async def test_the_staged_file_carries_the_modified_content(
        self, service, deploy, staging
    ):
        """The wrapper copies the staging file verbatim, so the whole edit has to
        be in it. A deploy of the file as it was read succeeds, restarts
        snapserver, and changes nothing — with the settings page reporting the
        new preset."""
        _, staged, _ = deploy

        assert await service._update_config_file({"buffer_ms": 180, "codec": "pcm"}) is True

        assert len(staged) == 1
        assert "buffer = 180" in staged[0]
        assert "codec = pcm" in staged[0]
        assert list(staging.iterdir()) == []

    async def test_a_refused_deploy_is_a_failure_and_says_why(
        self, service, deploy, staging, caplog
    ):
        """The wrapper refuses a destination outside its whitelist. Reporting
        success would have the caller restart snapserver for a file that never
        changed — every room silent, nothing different afterwards."""
        _, _, outcome = deploy
        outcome["proc"] = FakeProc(returncode=1, stderr=b"refused: destination not allowed")

        with caplog.at_level(logging.ERROR, logger="backend.core.multiroom.snapcast"):
            assert await service._update_config_file({"buffer_ms": 1500}) is False

        assert any("destination not allowed" in r.message for r in caplog.records)
        # The helper removes its source only after a copy: what it refused stays
        # in /tmp unless the writer removes it.
        assert list(staging.iterdir()) == []

    async def test_a_missing_conf_file_is_refused_before_anything_is_staged(
        self, service, deploy, staging, caplog
    ):
        """Writing a file the appliance does not have would create one snapserver
        never reads, from a template that is not the one the image baked."""
        service.snapserver_conf.unlink()
        calls, _, _ = deploy

        with caplog.at_level(logging.ERROR, logger="backend.core.multiroom.snapcast"):
            assert await service._update_config_file({"buffer_ms": 1500}) is False

        assert calls == []
        assert list(staging.iterdir()) == []
        assert any("not found" in r.message for r in caplog.records)

    async def test_the_staged_file_is_readable_by_snapserver(
        self, service, staging, monkeypatch
    ):
        """snapserver runs as `milo`, not root, and a `cp` that creates its
        destination gives it the source's mode: a staging file only its owner
        can read would become an /etc/snapserver.conf snapserver cannot open."""
        modes = []

        async def _helper(*args, **kwargs):
            modes.append(os.stat(args[4]).st_mode)
            return FakeProc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _helper)

        assert await service._update_config_file({"buffer_ms": 700}) is True

        assert len(modes) == 1
        assert modes[0] & stat.S_IROTH

    async def test_two_concurrent_writes_never_share_a_staging_file(
        self, service, staging, monkeypatch
    ):
        """Two writers in flight at once each hand the helper a file of their
        own. The helper `cp`s its source into place then `rm -f`s it: on one
        shared path the second writer truncated the first's content before its
        copy, and the first's removal left the second refused with "Source file
        does not exist", or copying an empty file into /etc. The double below
        holds both calls until both are in flight, then copies and removes its
        source as the helper does. Which write lands last is not this layer's
        to decide: the route runs its writes one at a time under the routing
        lock (TestAServerConfigWriteRacingTheToggle in test_routes_snapcast.py),
        and the start's reconcile runs before the API serves anything."""
        calls, copies = [], []
        both_in_flight = asyncio.Event()

        async def _helper(*args, **kwargs):
            calls.append(args)
            if len(calls) == 2:
                both_in_flight.set()
            await asyncio.wait_for(both_in_flight.wait(), timeout=5)
            source = Path(args[4])
            if not source.exists():
                return FakeProc(returncode=1, stderr=b"Source file does not exist")
            copies.append(source.read_text())
            source.unlink()
            return FakeProc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _helper)
        first, second = {"buffer_ms": 180}, {"buffer_ms": 900}

        assert await asyncio.gather(
            service._update_config_file(first), service._update_config_file(second)
        ) == [True, True]

        assert len({args[4] for args in calls}) == 2
        assert sorted(copies) == sorted(
            service._modify_config_content(LIVE_CONF, config) for config in (first, second)
        )
        assert list(staging.iterdir()) == []


class TestTheCaptureMapReconcile:
    """`reconcile_conf`: the only way a capture reaches a flashed card.

    snapserver.conf is written at image build and no OTA ships it, so a source
    added, moved or retired since a card was flashed reaches its conf only
    through this rewrite, which the routing service runs at every start. The
    control sections ride on it (TestTheControlSurfaces).
    """

    async def test_stale_source_lines_are_rewritten_from_the_capture_map(
        self, service, deploy, staging
    ):
        """The server still captured DLNA, gone from the repository for weeks:
        its stream is rewritten to the capture map, and the preset the settings
        page tuned (buffer 200, pcm, 20 ms) is the file's, kept as it was."""
        service.snapserver_conf.write_text(UNIT_CONF)
        calls, written, _ = deploy

        assert await service.reconcile_conf({}) is True

        assert len(calls) == 1
        staged = written[0]
        assert _source_lines(staged) == _source_lines(flashed_conf())
        assert _control(staged) == _control(flashed_conf())
        assert _unowned(staged) == _unowned(UNIT_CONF)
        verb, source, destination = calls[0][3:]
        assert (verb, destination) == ("write-config", str(service.snapserver_conf))
        assert Path(source).parent == staging

    async def test_the_stored_values_are_written_into_the_file_an_update_brought(
        self, service, deploy, staging
    ):
        """The conf is the system slot's: after an update the house ran the
        image's buffer under its own snapclient setting, and dropped out until
        the owner found the page again."""
        service.snapserver_conf.write_text(flashed_conf())
        _, written, _ = deploy

        assert await service.reconcile_conf({"buffer_ms": 900, "codec": "opus", "chunk_ms": 20}) is True

        stream = [line for line in written[0].splitlines() if line.split(" =")[0] in ("buffer", "codec", "chunk_ms")]
        assert stream == ["buffer = 900", "codec = opus", "chunk_ms = 20"]
        assert _source_lines(written[0]) == _source_lines(flashed_conf())

    async def test_a_stored_value_never_chosen_or_unusable_leaves_its_line(self, service, staging):
        """settings.json hand-edited: snapserver refuses to start on a codec it
        does not know. The `service` fixture fails the test on a write."""
        service.snapserver_conf.write_text(flashed_conf())

        assert await service.reconcile_conf(
            {"buffer_ms": None, "codec": "mp3", "chunk_ms": 4000}
        ) is False

    async def test_the_flashed_conf_is_a_fixed_point(self, service, staging):
        """A card flashed from this tree starts with the lines the rewrite would
        write. Anything but a no-op here restarts snapserver -- a cut in every
        room -- at every boot of every fresh unit. The `service` fixture fails
        the test if a process is spawned."""
        service.snapserver_conf.write_text(flashed_conf())

        assert await service.reconcile_conf({}) is False
        assert list(staging.iterdir()) == []

    async def test_a_refused_write_is_no_change_and_says_why(
        self, service, deploy, staging, caplog
    ):
        """The caller restarts snapserver only on a change: a refused write
        reported as one would cut every room to reload the stale file."""
        service.snapserver_conf.write_text(UNIT_CONF)
        _, _, outcome = deploy
        outcome["proc"] = FakeProc(returncode=1, stderr=b"refused: destination not allowed")

        with caplog.at_level(logging.ERROR, logger="backend.core.multiroom.snapcast"):
            assert await service.reconcile_conf({}) is False

        assert any("destination not allowed" in r.message for r in caplog.records)


# The control block every card flashed before the loopback bind carries.
OPEN_HTTP = """\
[http]
enabled = true
bind_to_address = 0.0.0.0
port = 1780
doc_root = /usr/share/snapserver/snapweb/
"""


def _control(conf):
    sections = conf_sections(conf)
    return {name: sections.get(name) for name in CONTROL}


def _opened(conf):
    """`conf` with its control sections replaced by the open block: the captures
    as current as the file's, the control ports on the LAN."""
    head, rest = conf.split("[http]\n", 1)
    tail = rest.split("[server]\n", 1)[1]
    return head + OPEN_HTTP + "\n[server]\n" + tail


class TestTheControlSurfaces:
    """`[http]` and `[tcp-control]`: who can drive snapserver besides the backend.

    snapserver's JSON-RPC answers any client with no authentication and no
    Origin check, and a group it mutes or moves stays so in server.json across
    its restarts. Bound to every interface, a page open anywhere on the LAN
    could post `Group.SetMute` (text/plain, no preflight) and silence a room
    for good under a screen showing it playing. No OTA ships the conf, so the
    backend's rewrite is what closes a card already flashed.
    """

    def test_control_surfaces_bind_to_loopback(self, service):
        """The flashed conf serves JSON-RPC on the loopback the backend dials, no
        web page, and no raw TCP control port; a conf flashed open is rewritten
        to the same surface, its stream preset kept, and rewrites to itself."""
        flashed = _control(flashed_conf())
        assert None not in flashed.values(), f"the heredoc lacks a control section: {flashed}"
        assert ipaddress.ip_address(flashed["http"]["bind_to_address"]).is_loopback
        assert flashed["http"]["bind_to_address"] == SNAPSERVER_CONTROL_ADDRESS
        assert "doc_root" not in flashed["http"]
        assert flashed["tcp-control"]["enabled"] == "false"

        closed = service._modify_config_content(LIVE_CONF, {})

        assert _control(closed) == flashed
        stream = conf_sections(closed)["stream"]
        assert (stream["buffer"], stream["codec"], stream["chunk_ms"]) == ("700", "flac", "40")
        assert service._modify_config_content(closed, {}) == closed

    def test_a_header_carrying_a_comment_is_still_its_section(self, service):
        """snapserver reads what follows a `#` as a comment, a header's too: a
        rewrite blind to `[http] # …` would leave the open block in place and
        append a second `[http]` after it."""
        content = LIVE_CONF.replace("[http]\n", "[http] # snapweb\n")

        out = service._modify_config_content(content, {})

        assert out.count("[http]") == 1
        assert _control(out) == _control(flashed_conf())

    def test_the_stream_listener_keeps_its_lan_bind(self, service):
        """Port 1704 is the satellites'. `[stream]` still names its address under
        snapserver 0.35 (deprecated for `[tcp-streaming]`), so a rewrite that
        matched `bind_to_address` outside `[http]` would put it on loopback and
        cut every room."""
        content = LIVE_CONF.replace(
            "default_source = Multiroom\n", "default_source = Multiroom\nbind_to_address = 0.0.0.0\n"
        ) + "\n[tcp-streaming]\nbind_to_address = 0.0.0.0\nport = 1704\n"

        out = conf_sections(service._modify_config_content(content, {}))

        assert out["http"]["bind_to_address"] == SNAPSERVER_CONTROL_ADDRESS
        assert out["stream"]["bind_to_address"] == "0.0.0.0"
        assert out["tcp-streaming"] == {"bind_to_address": "0.0.0.0", "port": "1704"}

    async def test_a_card_whose_captures_are_current_is_closed_once(
        self, service, deploy, staging
    ):
        """A card flashed after its captures last moved has nothing else to
        rewrite: left out of the change test, its control ports would stay open
        for good. Closed, it is a fixed point, and the next start writes
        nothing -- each write restarts snapserver, a cut in every room."""
        service.snapserver_conf.write_text(_opened(flashed_conf()))
        assert _source_lines(service.snapserver_conf.read_text()) == _source_lines(flashed_conf())
        calls, written, _ = deploy

        assert await service.reconcile_conf({}) is True

        assert len(calls) == 1
        staged = written[0]
        assert _control(staged) == _control(flashed_conf())

        service.snapserver_conf.write_text(staged)
        assert await service.reconcile_conf({}) is False
        assert len(calls) == 1


class TestTheControlSocketAfterARestart:
    """`wait_for_control`: the restart itself is AudioRoutingService's
    (`restart_snapserver`); what is this service's is the control socket every
    request rides, which the restart closed."""

    async def test_the_restart_is_done_once_the_control_socket_is_back(
        self, service, caplog
    ):
        """Reported done before it reconnects, the settings page's next read
        finds nothing to ask snapserver. In direct mode no socket is expected
        and none is waited for."""
        control = MagicMock()
        control.should_connect = True
        control.RECONNECT_MAX_DELAY_S = 30
        control.wait_for_ready = AsyncMock(return_value=False)
        service.set_control_channel(control)

        with caplog.at_level(logging.WARNING, logger="backend.core.multiroom.snapcast"):
            assert await service.wait_for_control() is False
        assert any("control WebSocket is not back" in r.message for r in caplog.records)

        control.wait_for_ready = AsyncMock(return_value=True)
        assert await service.wait_for_control() is True
        assert control.wait_for_ready.await_args.kwargs["timeout"] > control.RECONNECT_MAX_DELAY_S, (
            "a socket backed off before the restart would be reported as not back"
        )

        control.should_connect = False
        control.wait_for_ready = AsyncMock(return_value=False)
        assert await service.wait_for_control() is True
        control.wait_for_ready.assert_not_awaited()


class TestWaitingForTheDaemon:
    """`wait_until_available`: a wall-clock deadline, not a probe count."""

    async def test_the_wait_is_capped_in_wall_clock_not_in_attempts(
        self, service, monkeypatch
    ):
        """Each probe carries its own 3 s request timeout, so a loop counting
        attempts would wait several times the timeout against a hung snapserver —
        with the whole fleet already silent and an HTTP request held open."""
        clock = {"t": 1000.0}
        probes = []

        async def _probe():
            probes.append(clock["t"])
            clock["t"] += 3.0  # the request timeout a hung daemon costs
            return False

        async def _sleep(delay, *a, **k):
            clock["t"] += delay

        service.is_available = _probe
        monkeypatch.setattr("backend.core.multiroom.snapcast.time.monotonic", lambda: clock["t"])
        monkeypatch.setattr(asyncio, "sleep", _sleep)

        assert await service.wait_until_available(timeout=10.0) is False

        assert clock["t"] - 1000.0 <= 13.0, "the wait ran past its deadline plus one probe"
        assert len(probes) == 3

    async def test_it_returns_as_soon_as_the_daemon_answers(self, service, monkeypatch):
        answers = [False, True]
        service.is_available = AsyncMock(side_effect=answers)
        monkeypatch.setattr(asyncio, "sleep", AsyncMock())

        assert await service.wait_until_available(timeout=10.0) is True
        assert service.is_available.await_count == 2

    async def test_the_probe_is_one_http_request_to_the_daemon(self, caplog):
        """It runs while snapserver starts, before any control socket exists: an
        answer is availability, a JSON-RPC error or nobody listening is not."""
        async with serving(FakeSnapserver()) as fake:
            service = SnapcastService(host="127.0.0.1", port=fake.port)
            assert await service.is_available() is True
            assert fake.http_requests == 1

            fake.refuse["Server.GetRPCVersion"] = None
            assert await service.is_available() is False

        with caplog.at_level(logging.DEBUG, logger="backend.core.multiroom.snapcast"):
            assert await service.is_available() is False
        assert any("availability check failed" in r.message for r in caplog.records)


class TestTheWholeWrite:
    """`write_server_config`: validate, force, write — and restart nothing,
    which is the routing service's to do."""

    async def test_a_rejected_body_writes_nothing(self, service, deploy):
        """An unknown key means a body in the wrong shape; accepting it wrote
        nothing, returned success and restarted snapserver anyway — the only way
        this endpoint can lie."""
        calls, _, _ = deploy

        assert await service.write_server_config({"buffer_ms": 700, "bogus": 1}) is False

        assert calls == []

    async def test_the_sample_format_is_pinned_before_the_file_is_touched(self, service):
        """The caller's value never reaches the writer, whatever it sent."""
        seen = {}
        service._update_config_file = AsyncMock(side_effect=lambda cfg: seen.update(cfg) or True)

        assert await service.write_server_config(
            {"buffer_ms": 700, "sampleformat": "44100:16:2"}
        ) is True

        assert seen["sampleformat"] == "48000:32:2"


class TestReadingTheClientList:
    """`_parse_clients`: which snapserver entries become speakers in the UI."""

    @staticmethod
    def _status(clients):
        return {"server": {"groups": [{"clients": clients}]}}

    @staticmethod
    def _entry(*, client_id, name, ip, host="milo-client-x", connected=True, age=0.0):
        import time as _t

        return {
            "id": client_id,
            "connected": connected,
            "config": {"name": name, "volume": {"percent": 100, "muted": False}},
            "host": {"name": host, "ip": f"::ffff:{ip}", "mac": client_id},
            "lastSeen": {"sec": _t.time() - age},
        }

    def test_a_disconnected_entry_is_absent_not_flagged(self, service):
        """Absence is how `_process_disconnected_clients` detects a departure.
        Returning it with a flag would keep it in every caller's list."""
        parsed = service._parse_clients(self._status([
            self._entry(client_id="aa:bb:cc:dd:ee:01", name="Canapé", ip="192.168.1.153",
                        connected=False),
        ]))

        assert parsed == []

    def test_an_entry_that_is_not_live_is_dropped_before_its_identity_is_read(
        self, service, caplog
    ):
        """An entry announcing no usable id is skipped with a warning — only once
        it is known live. A disconnected entry is a record server.json keeps
        forever, and a stale `connected` one is a client that vanished without a
        TCP FIN, which snapserver never lets go of: reading their identity first
        would write that warning on every 30 s sweep, for a client that is not
        even there.
        """
        with caplog.at_level(logging.WARNING, logger="backend.core.multiroom.snapcast"):
            parsed = service._parse_clients(self._status([
                self._entry(client_id="", name="Ghost", ip="192.168.1.99", connected=False),
                self._entry(client_id="00:00:00:00:00:00", name="", ip="192.168.1.98",
                            age=service.LAST_SEEN_FRESHNESS_S + 5),
                self._entry(client_id="aa:bb:cc:dd:ee:01", name="Canapé", ip="192.168.1.153",
                            age=1.0),
            ]))

        assert [c["mac_id"] for c in parsed] == ["aa:bb:cc:dd:ee:01"]
        assert not [r.getMessage() for r in caplog.records]

    def test_a_connected_entry_with_no_usable_id_is_skipped_not_fatal(self, service, caplog):
        """A snapclient started without Milō's `--hostID` announces the zero id,
        which `compute_mac_id` refuses. Every caller reads this list as the whole
        fleet, so a refusal that escaped the parse took every speaker offline at
        once — the one entry is what has to go, and it is named."""
        with caplog.at_level(logging.WARNING, logger="backend.core.multiroom.snapcast"):
            parsed = service._parse_clients(self._status([
                self._entry(client_id="00:00:00:00:00:00", name="", ip="192.168.1.99"),
                self._entry(client_id="aa:bb:cc:dd:ee:01", name="Canapé", ip="192.168.1.153",
                            age=1.0),
            ]))

        assert [c["mac_id"] for c in parsed] == ["aa:bb:cc:dd:ee:01"]
        assert any("192.168.1.99" in r.getMessage() for r in caplog.records
                   if r.levelno == logging.WARNING)

    def test_a_local_entry_whose_mac_cannot_be_read_fails_the_whole_parse(
        self, service, monkeypatch
    ):
        """The skip is for a remote entry only. Skipping the loopback client
        would read as this appliance's own speaker leaving, and take it offline
        on every pass for as long as /sys cannot be read; failing the parse
        leaves every caller's pass undone instead, with nobody moved."""
        monkeypatch.setattr("backend.core.multiroom.identity.get_local_mac", lambda: None)

        with pytest.raises(RuntimeError):
            service._parse_clients(self._status([
                self._entry(client_id="aa:bb:cc:dd:ee:99", name="Milō", ip="127.0.0.1"),
                self._entry(client_id="aa:bb:cc:dd:ee:01", name="Canapé", ip="192.168.1.153",
                            age=1.0),
            ]))

    def test_snapservers_own_web_client_is_not_a_speaker(self, service):
        """snapweb registers as a client whenever it is opened — from anywhere
        on the LAN while snapserver served it there, and server.json keeps the
        entries. Admitting it would put a phantom speaker in the room list — and every admission path would then push volume, EQ and
        buffer config at a browser tab."""
        parsed = service._parse_clients(self._status([
            self._entry(client_id="ff:ff:ff:ff:ff:01", name="Snapweb client",
                        ip="192.168.1.20"),
        ]))

        assert parsed == []

    def test_a_stale_local_entry_is_skipped_and_named(self, service, monkeypatch, caplog):
        """A loopback client whose id is not this host's MAC is the previous
        snapclient still registered after a hostID change. Admitting it creates a
        second "local" identity, and the local client is the one that owns
        equalizer.json — the wrong one would be driven over HTTP instead."""
        monkeypatch.setattr(
            "backend.core.multiroom.identity.get_local_mac", lambda: "aa:bb:cc:dd:ee:99"
        )

        with caplog.at_level(logging.WARNING, logger="backend.core.multiroom.snapcast"):
            parsed = service._parse_clients(self._status([
                self._entry(client_id="00:11:22:33:44:55", name="Milō", ip="127.0.0.1"),
            ]))

        assert parsed == []
        assert any("stale local client" in r.message for r in caplog.records)

    def test_the_local_client_is_online_however_old_its_last_seen_is(
        self, service, monkeypatch
    ):
        """It plays through the loopback and does not stamp lastSeen the way a
        network client does. Applying the freshness rule to it would drop this
        appliance's own speaker out of its own UI after 20 seconds."""
        monkeypatch.setattr(
            "backend.core.multiroom.identity.get_local_mac", lambda: "aa:bb:cc:dd:ee:99"
        )

        parsed = service._parse_clients(self._status([
            self._entry(client_id="aa:bb:cc:dd:ee:99", name="Milō", ip="127.0.0.1",
                        age=3600.0),
        ]))

        assert [c["mac_id"] for c in parsed] == ["aa:bb:cc:dd:ee:99"]

    def test_a_remote_client_that_stopped_stamping_is_dropped(self, service):
        """snapserver keeps `connected: true` forever for a satellite that
        vanished without a TCP FIN — a power cut or a Wi-Fi drop. lastSeen is the
        only evidence, and this is where it is read."""
        parsed = service._parse_clients(self._status([
            self._entry(client_id="aa:bb:cc:dd:ee:01", name="Canapé", ip="192.168.1.153",
                        age=service.LAST_SEEN_FRESHNESS_S + 5),
        ]))

        assert parsed == []

    def test_a_recently_seen_remote_client_is_kept(self, service):
        """The other half of the same rule: a healthy client stamps ~1×/s."""
        parsed = service._parse_clients(self._status([
            self._entry(client_id="aa:bb:cc:dd:ee:01", name="Canapé", ip="192.168.1.153",
                        age=1.0),
        ]))

        assert [c["ip"] for c in parsed] == ["192.168.1.153"]


class TestTheCommandsAndQueries:
    """The thin JSON-RPC calls, where the method name and the body are the contract."""

    async def test_the_client_list_comes_from_the_server_status(self, service):
        """One RPC, then the same parse the reconcile sweep uses — so both agree
        on which clients are live."""
        status = {"server": {"groups": []}}
        service._request = AsyncMock(return_value=status)
        service.extract_clients = MagicMock(return_value=["parsed"])

        assert await service.get_clients() == ["parsed"]

        service._request.assert_awaited_once_with("Server.GetStatus")
        service.extract_clients.assert_called_once_with(status)

    async def test_an_unreachable_server_flattens_to_an_empty_list(self, service):
        """Fail-open by design, and the reason `extract_clients` is public: a
        caller that would read [] as "every client vanished" has to fetch the
        status itself."""
        service._request = AsyncMock(side_effect=SnapcastRequestError("down"))

        assert await service.get_clients() == []

    async def test_the_status_query_is_fail_open_too(self, service):
        """Its callers guard on an empty dict; propagating would take down the
        connect sweep and the reconcile loop with it."""
        service._request = AsyncMock(side_effect=SnapcastRequestError("down"))

        assert await service.get_server_status() == {}


class TestTheRequest:
    """`_request`: every request rides the control WebSocket, never HTTP."""

    async def test_with_no_control_socket_a_request_is_a_typed_failure(self, service):
        """Callers catch one type; there is no other way to snapserver to fall back to."""
        with pytest.raises(SnapcastRequestError, match="no control WebSocket"):
            await service._request("Server.GetStatus")

    async def test_a_slow_answer_is_recorded_because_it_is_the_desync_symptom(
        self, service, monkeypatch, caplog
    ):
        """A snapserver that takes half a second to answer on loopback is CPU
        starvation, which is what desynchronises the fleet — and it leaves no
        other trace: the RPC still succeeds, so nothing else in the stack notices.
        """
        service.set_control_channel(FakeSnapserver().control_channel())
        ticks = iter([1000.0, 1000.8])
        monkeypatch.setattr("backend.core.multiroom.snapcast.time.time", lambda: next(ticks))

        with caplog.at_level(logging.DEBUG, logger="backend.core.multiroom.snapcast"):
            await service._request("Server.GetStatus")

        assert any("SNAPCAST_SLOW" in r.message and "800ms" in r.message
                   for r in caplog.records)
