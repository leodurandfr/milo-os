"""`refresh_uncovered_albums` — the one call that gives a returning storage
space its covers back (the module docstring says why nothing else does).

The outside world here is Navidrome: its Subsonic album list (a fake client
answering pages) and its CLI (a recorded subprocess). The CLI's argv *is* the
contract — `artwork refresh al <ids>` drops each album's state and re-queues it
with a fresh budget, where `reprocess` would leave a queued row in its backoff —
so it is asserted. Its stdout is the per-item line `cmd/artwork.go` prints
(0.65.0, read in the tag's source and run on this unit on 2026-12-09).

What breaks when these fail: a key plugged back in keeps its catalog but shows
no cover; a storage space that is away gets its albums re-queued for nothing;
a mount stalls behind a CLI that never returns; or an unprovisioned unit gets
an empty database created under Navidrome's feet.
"""
import asyncio
import logging
from unittest.mock import AsyncMock, patch

import pytest

from backend.sources.music_library import navidrome_artwork
from backend.sources.music_library.navidrome_artwork import refresh_uncovered_albums


def _proc(returncode=0, stdout=b"", stderr=b""):
    proc = AsyncMock()
    proc.communicate = AsyncMock(return_value=(stdout, stderr))
    proc.returncode = returncode
    proc.kill = lambda: None
    return proc


def _queued(ids):
    """What the CLI prints for the ids it refreshed."""
    return "".join(f"al/{i}: queued\n" for i in ids).encode()


def _echo_refresh(*args, **_kwargs):
    """A CLI that refreshes every id it is given."""
    return _proc(stdout=_queued(args[4:]))


def _catalog(albums):
    """A Subsonic client whose album list holds ``albums`` (id, has_cover),
    paged as getAlbumList2 pages."""
    # As the client hands them up: Navidrome's own id carries its hash suffix
    # (measured), and a row it has no art for carries the bare id the client
    # stamps for album_covers.py — present, and still not a cover of its own.
    rows = [
        {"id": i, "coverArt": f"al-{i}_5e1f" if covered else f"al-{i}"}
        for i, covered in albums
    ]
    client = AsyncMock()

    async def _list(ids, list_type, size, offset):
        return rows[offset:offset + size]

    client.get_album_list = AsyncMock(side_effect=_list)
    return client


@pytest.fixture
def provisioned(tmp_path, monkeypatch):
    """A catalog that has a database, wherever this suite runs."""
    db = tmp_path / "navidrome.db"
    db.write_bytes(b"")
    monkeypatch.setattr(navidrome_artwork, "NAVIDROME_DB_FILE", db)
    monkeypatch.setattr(navidrome_artwork, "NAVIDROME_DATA_DIR", tmp_path)
    monkeypatch.setattr(navidrome_artwork, "NAVIDROME_CONFIG_FILE", tmp_path / "navidrome.toml")
    return tmp_path


async def test_only_the_albums_without_a_cover_are_refreshed(provisioned):
    client = _catalog([("a1", True), ("a2", False), ("a3", False)])
    with patch("asyncio.create_subprocess_exec", side_effect=_echo_refresh) as spawn:
        assert await refresh_uncovered_albums(client, [6]) == 2

    assert spawn.call_args.args[1:] == ("artwork", "refresh", "al", "a2", "a3")
    kwargs = spawn.call_args.kwargs
    assert kwargs["env"]["ND_CONFIGFILE"] == str(provisioned / "navidrome.toml")
    assert kwargs["cwd"] == str(provisioned)


async def test_only_the_libraries_scanned_are_listed(provisioned):
    """The mounted ones: a storage space that is away is never re-queued."""
    client = _catalog([])
    with patch("asyncio.create_subprocess_exec") as spawn:
        assert await refresh_uncovered_albums(client, [2, 6]) == 0
    assert client.get_album_list.call_args.args[0] == [2, 6]
    spawn.assert_not_called()


async def test_a_large_library_is_walked_to_its_end_and_sent_in_chunks(provisioned, monkeypatch):
    """The 764-album iPod spans two pages; a walk stopped at the first would
    leave the rest without covers, and one argv per library is unbounded."""
    monkeypatch.setattr(navidrome_artwork, "_PAGE", 3)
    monkeypatch.setattr(navidrome_artwork, "_CHUNK", 4)
    client = _catalog([(f"a{n}", False) for n in range(7)])
    with patch("asyncio.create_subprocess_exec", side_effect=_echo_refresh) as spawn:
        assert await refresh_uncovered_albums(client, [6]) == 7
    sent = [call.args[4:] for call in spawn.call_args_list]
    assert sent == [("a0", "a1", "a2", "a3"), ("a4", "a5", "a6")]


async def test_a_failed_chunk_does_not_cost_the_others_their_covers(provisioned, monkeypatch):
    """The CLI exits non-zero when one id is gone (the running scan removed it
    since the listing), after queuing the rest of its chunk; the chunks after
    it are still sent."""
    monkeypatch.setattr(navidrome_artwork, "_CHUNK", 2)
    client = _catalog([(f"a{n}", False) for n in range(6)])

    def _spawn(*args, **_kwargs):
        if "a0" in args:
            return _proc(returncode=1, stdout=_queued(["a1"]), stderr=b"fatal\n")
        return _echo_refresh(*args)

    with patch("asyncio.create_subprocess_exec", side_effect=_spawn) as spawn:
        assert await refresh_uncovered_albums(client, [6]) == 4
    assert spawn.call_count == 3


async def test_an_unanswered_page_refreshes_nothing(provisioned):
    """A truncated walk is not a result: the next scan lists them again."""
    client = AsyncMock()
    client.get_album_list = AsyncMock(return_value=None)
    with patch("asyncio.create_subprocess_exec") as spawn:
        assert await refresh_uncovered_albums(client, [6]) is None
    spawn.assert_not_called()


async def test_an_unprovisioned_catalog_is_left_alone(tmp_path, monkeypatch):
    """The CLI would create an empty database where provisioning has not run."""
    monkeypatch.setattr(navidrome_artwork, "NAVIDROME_DB_FILE", tmp_path / "navidrome.db")
    client = _catalog([("a1", False)])
    with patch("asyncio.create_subprocess_exec") as spawn:
        assert await refresh_uncovered_albums(client, [6]) is None
    spawn.assert_not_called()


async def test_a_failed_run_is_reported_not_read_as_queued(provisioned, caplog):
    """An exit status is not an exception: read, or a scan says "asked" over a
    database the CLI could not open."""
    proc = _proc(returncode=1, stderr=b'level=fatal msg="Failed to refresh artwork" failed=1\n')
    with caplog.at_level(logging.WARNING, logger="source.music_library.navidrome_artwork"):
        with patch("asyncio.create_subprocess_exec", return_value=proc):
            assert await refresh_uncovered_albums(_catalog([("a1", False)]), [6]) is None
    assert "Failed to refresh artwork" in caplog.text


async def test_a_missing_binary_does_not_fail_the_scan(provisioned):
    with patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError("navidrome")):
        assert await refresh_uncovered_albums(_catalog([("a1", False)]), [6]) is None


async def test_a_cli_that_never_returns_is_killed(provisioned, monkeypatch):
    """A database held locked must not hold the mount path with it."""
    monkeypatch.setattr(navidrome_artwork, "_TIMEOUT_S", 0.01)
    killed = []
    proc = _proc()

    async def _hang(*_a, **_k):
        await asyncio.sleep(10)

    proc.communicate = _hang
    proc.kill = lambda: killed.append(True)
    proc.wait = AsyncMock(return_value=-9)
    with patch("asyncio.create_subprocess_exec", return_value=proc):
        assert await refresh_uncovered_albums(_catalog([("a1", False)]), [6]) is None
    assert killed == [True]


async def test_two_scans_never_run_two_writers_at_once(provisioned):
    """A key and the shares are scanned together at boot; two CLIs on one
    SQLite file is the lock contention the timeout would then have to absorb."""
    running = 0
    overlap = []

    async def _spawn(*args, **_k):
        proc = _proc()

        async def _communicate():
            nonlocal running
            running += 1
            overlap.append(running)
            await asyncio.sleep(0.01)
            running -= 1
            return _queued(args[4:]), b""

        proc.communicate = _communicate
        return proc

    with patch("asyncio.create_subprocess_exec", side_effect=_spawn):
        await asyncio.gather(
            refresh_uncovered_albums(_catalog([("a1", False)]), [2]),
            refresh_uncovered_albums(_catalog([("b1", False)]), [6]),
        )
    assert overlap == [1, 1]
