"""Album covers the files lack — found by the shared resolver, served by the
cover route behind Navidrome (album_covers.py says why).

The outside world here is Navidrome (a fake client answering getAlbum and the
list calls), the shared iTunes resolver (a fake answering a URL or None) and
the store's CDN (a fake aiohttp session).

What breaks when these fail: an album with no picture in its files keeps the
placeholder although a cover exists online; a cover found online hides the real
one Navidrome resolves later; the refresh hook mistakes a stamped row for a
covered one and never re-resolves an iPod's covers; or the grid of a library
asks Navidrome for every album it already has a cached cover for.
"""
import logging
from unittest.mock import AsyncMock

import pytest

from backend.sources.music_library import album_covers
from backend.sources.music_library.album_covers import (
    AlbumCoverService,
    album_cover_id,
    has_own_cover,
    parse_album_cover_id,
)
from backend.sources.music_library.navidrome_client import NavidromeClient, NavidromeUnreachable


# --- the id ------------------------------------------------------------------

def test_the_minted_id_reads_back_and_so_does_navidromes_own():
    """Navidrome names a cover it resolved ``al-<id>_<hash>``; one it loses
    again (its folder image removed) must still find its album here."""
    assert parse_album_cover_id(album_cover_id("1lQ8Meg")) == "1lQ8Meg"
    assert parse_album_cover_id("al-1lQ8Meg_26ad734bc8b36af8") == "1lQ8Meg"
    assert parse_album_cover_id("ar-1lQ8Meg") is None
    assert parse_album_cover_id("mf-1lQ8Meg") is None
    assert parse_album_cover_id("al-") is None
    # An underscore inside an id is the id; only a trailing hex hash is a suffix.
    assert parse_album_cover_id(album_cover_id("ab_cd")) == "ab_cd"
    assert parse_album_cover_id("al-ab_cd_26ad734bc8b36af8") == "ab_cd"


def test_only_navidromes_own_id_counts_as_a_cover():
    """The refresh hook reads this to find the albums Navidrome gave up on; a
    stamped row read as covered would never be re-resolved."""
    assert has_own_cover({"id": "b1", "coverArt": "al-b1_26ad"})
    assert not has_own_cover({"id": "b1", "coverArt": album_cover_id("b1")})
    assert not has_own_cover({"id": "b1"})


async def test_every_producer_stamps_the_rows_navidrome_has_no_art_for():
    """The frontend asks for a cover by ``coverArt`` and skips the request when
    it is absent, so a row left bare never reaches the fallback. Every way an
    album or a song reaches a screen is driven; a row with its own art keeps it.
    """
    client = NavidromeClient("milo-svc", "secret")
    covered = {"id": "c1", "coverArt": "al-c1_9f"}
    client._make_request = AsyncMock(return_value={
        "searchResult3": {"artist": [], "album": [{"id": "b1"}, dict(covered)],
                          "song": [{"id": "s1", "albumId": "b1"}]},
        "artist": {"id": "a1", "album": [{"id": "b2"}]},
        "album": {"id": "b3", "song": [{"id": "s3", "albumId": "b3"}]},
        "albumList2": {"album": [{"id": "b4"}]},
        "songsByGenre": {"song": [{"id": "s5", "albumId": "b5"}]},
        "playlist": {"id": "p1", "entry": [{"id": "s6", "albumId": "b6"}]},
        "starred2": {"album": [{"id": "b7"}], "song": [{"id": "s8", "albumId": "b8"}]},
    })

    search = await client.search3("x", [2])
    album = await client.get_album("b3")
    starred = await client.get_starred([2])
    rows = [
        *search["album"], *search["song"],
        *(await client.get_artist("a1"))["album"],
        album, *album["song"],
        *await client.get_album_list([2]),
        *await client.get_songs_by_genre("Jazz", [2]),
        *(await client.get_playlist("p1"))["entry"],
        *starred["album"], *starred["song"],
    ]

    assert len(rows) == 11
    for row in rows:
        if row["id"] == "c1":
            assert row["coverArt"] == covered["coverArt"]
        else:
            album_id = row.get("albumId", row["id"])
            assert parse_album_cover_id(row["coverArt"]) == album_id


# --- the service -------------------------------------------------------------

class _Response:
    def __init__(self, status, body):
        self.status, self._body = status, body

    async def read(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _CDN:
    """The store's image CDN: every URL answers ``body`` with ``status``."""

    def __init__(self, status=200, body=b"JPEG"):
        self.status, self.body, self.urls = status, body, []

    def get(self, url):
        self.urls.append(url)
        return _Response(self.status, self.body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def cdn(monkeypatch):
    cdn = _CDN()
    monkeypatch.setattr(album_covers.aiohttp, "ClientSession", lambda **_k: cdn)
    return cdn


@pytest.fixture
def navidrome():
    client = AsyncMock()
    client.get_album = AsyncMock(
        return_value={"id": "b1", "name": "Le réveil", "artist": "Koma"}
    )
    return client


@pytest.fixture
def resolver():
    """The shared iTunes resolver, answering."""
    resolver = AsyncMock()
    resolver.resolve = AsyncMock(return_value="https://is1.mzstatic.com/600x600bb.jpg")
    resolver.answering = True
    return resolver


@pytest.fixture
def found():
    """The clients' side of the push: every cover id announced."""
    return []


@pytest.fixture
def service(monkeypatch, tmp_path, navidrome, resolver, found):
    monkeypatch.setattr(album_covers, "ALBUM_COVERS_DIR", tmp_path)

    async def _announce(cover_id):
        found.append(cover_id)

    return AlbumCoverService(AsyncMock(return_value=navidrome), resolver, on_found=_announce)


async def test_a_cover_not_cached_is_answered_at_once_and_looked_up_behind(
    service, resolver, cdn, navidrome, found
):
    """The route never waits on the store: a grid asks for dozens of covers at
    once, and answered inline they held every connection the kiosk's browser
    opens to Milō, so a "next" pressed meanwhile arrived half a minute late.
    The first ask answers None and starts the lookup — by album and artist,
    never by a title —; the cover found is announced under the id the rows
    carry, so the views that drew it missing ask again; and that ask is served
    from the cache without asking Navidrome anything."""
    assert await service.get_cover("al-b1") is None
    await service.settle()
    resolver.resolve.assert_awaited_once_with("Koma", "", "Le réveil")
    assert cdn.urls == ["https://is1.mzstatic.com/600x600bb.jpg"]
    assert found == ["al-b1"]

    navidrome.get_album.reset_mock()
    assert await service.get_cover("al-b1") == (b"JPEG", "image/jpeg")
    navidrome.get_album.assert_not_awaited()


async def test_an_album_asked_for_twice_is_looked_up_once(service, resolver, cdn):
    """The grid and the player can draw the same album together."""
    assert await service.get_cover("al-b1") is None
    assert await service.get_cover("al-b1") is None
    await service.settle()
    assert resolver.resolve.await_count == 1


async def test_other_kinds_of_id_are_left_to_their_owner(service, navidrome):
    """The route calls every fallback on a miss; this one claims ``al-`` only."""
    assert await service.get_cover("ar-a1") is None
    assert await service.get_cover("mf-s1") is None
    await service.settle()
    navidrome.get_album.assert_not_awaited()


async def test_an_album_not_found_online_is_looked_up_once_until_a_rescan(
    service, resolver, cdn, tmp_path, found
):
    """A library of records the store does not sell costs one lookup each, not
    one per draw; a rescan, when names change, gives each another chance."""
    resolver.resolve.return_value = None
    for _ in range(2):
        await service.get_cover("al-b1")
        await service.settle()
    assert resolver.resolve.await_count == 1
    assert cdn.urls == [] and found == []
    assert list(tmp_path.iterdir()) == []

    service.invalidate()
    await service.get_cover("al-b1")
    await service.settle()
    assert resolver.resolve.await_count == 2


async def test_a_store_that_could_not_be_asked_is_not_a_miss(service, resolver):
    """The resolver answers None for both; remembered as a miss, an offline
    minute would leave the album without its cover until the next rescan."""
    resolver.resolve.return_value = None
    resolver.answering = False
    for _ in range(2):
        await service.get_cover("al-b1")
        await service.settle()
    assert resolver.resolve.await_count == 2


async def test_a_failed_download_is_not_cached_as_a_cover(service, cdn, tmp_path, found):
    """A cache hit is the file existing: an empty or refused body written there
    would be served for good."""
    cdn.status = 404
    await service.get_cover("al-b1")
    await service.settle()
    assert list(tmp_path.iterdir()) == []
    assert found == []


async def test_a_catalog_restarting_skips_the_lookup_and_the_next_draw_retries(
    service, navidrome, resolver, cdn, caplog
):
    """Navidrome restarting fails the background lookup below ERROR (the log
    banner), and nothing is remembered: the next draw starts a new one."""
    navidrome.get_album.side_effect = [
        NavidromeUnreachable("getAlbum"),
        {"id": "b1", "name": "Le réveil", "artist": "Koma"},
    ]
    with caplog.at_level(logging.INFO):
        await service.get_cover("al-b1")
        await service.settle()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    await service.get_cover("al-b1")
    await service.settle()
    assert await service.get_cover("al-b1") == (b"JPEG", "image/jpeg")


async def test_a_fault_in_the_lookup_reaches_the_error_log(service, navidrome, caplog):
    """Only the catalog restarting is expected; anything else is a fault, and a
    fault logged at INFO would leave every cover a placeholder unnoticed."""
    navidrome.get_album.side_effect = TypeError("a renamed field")
    with caplog.at_level(logging.INFO):
        await service.get_cover("al-b1")
        await service.settle()
    assert [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_an_album_with_no_name_is_not_searched(service, navidrome, resolver):
    """Measured on the iPod: an album named " ". An empty search would hand the
    artist's first record to every untitled album."""
    navidrome.get_album.return_value = {"id": "b1", "name": " ", "artist": "Koma"}
    await service.get_cover("al-b1")
    await service.settle()
    resolver.resolve.assert_not_awaited()
