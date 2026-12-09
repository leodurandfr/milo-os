"""Unit tests for the Music Library Navidrome client + REST routes.

Two layers, both off the real Navidrome daemon:
- NavidromeClient: the browse/search/genres/playlists/star/coverArt surface,
  tested by mocking `_make_request` (the JSON boundary) with canned Subsonic
  payloads and asserting the extraction + param mapping. get_cover_art bypasses
  `_make_request`, so its aiohttp session is stubbed directly.
- Routes: the /api/music-library/* envelopes, 404/503/400 handling, the cover
  proxy and the resilient scan-status endpoint, via a FastAPI TestClient over a
  fake source whose get_navidrome_client returns a mock client.

Payloads mirror the Subsonic 1.16.1 shapes Navidrome returns (subsonic-response
already unwrapped by _make_request, so the fixtures start at the inner objects).
"""
import logging
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.sources.music_library.artist_images import parse_artist_cover_id
from backend.sources.music_library.disc_merge import build_merged_id
from backend.sources.music_library.navidrome_client import (
    PLACEHOLDER_PROBE_SIZES,
    CoverArt,
    NavidromeClient,
    NavidromeUnreachable,
    ScanRequest,
)
from backend.sources.music_library.routes import (
    router,
    setup_music_library_routes,
)


# =============================================================================
# NavidromeClient — browse / search / playlists / star
# =============================================================================

@pytest.fixture
def client():
    return NavidromeClient("milo-svc", "secret")


class TestNavidromeBrowse:
    async def test_get_artists_returns_index_buckets(self, client):
        client._make_request = AsyncMock(return_value={
            "artists": {
                "ignoredArticles": "The",
                "index": [
                    {"name": "D", "artist": [{"id": "a1", "name": "Daft Punk"}]},
                ],
            }
        })
        index = await client.get_artists([2])
        assert index == [
            {"name": "D", "artist": [
                {"id": "a1", "name": "Daft Punk", "coverArt": "ar-a1"}
            ]}
        ]

    async def test_get_artist_unwraps_artist(self, client):
        client._make_request = AsyncMock(return_value={
            "artist": {"id": "ar-1", "name": "Daft Punk", "album": [{"id": "al-1"}]}
        })
        artist = await client.get_artist("ar-1")
        assert artist["name"] == "Daft Punk"
        client._make_request.assert_awaited_once_with("getArtist", {"id": "ar-1"})

    async def test_get_album_unwraps_album(self, client):
        client._make_request = AsyncMock(return_value={
            "album": {"id": "al-1", "name": "Discovery", "song": [{"id": "s-1"}]}
        })
        album = await client.get_album("al-1")
        assert album["name"] == "Discovery"
        assert album["song"][0]["id"] == "s-1"

    async def test_get_album_missing_returns_none(self, client):
        client._make_request = AsyncMock(return_value={})
        assert await client.get_album("nope") is None

    async def test_get_album_list_maps_params_and_extracts(self, client):
        client._make_request = AsyncMock(return_value={
            "albumList2": {"album": [{"id": "al-1"}, {"id": "al-2"}]}
        })
        albums = await client.get_album_list(
            [2, 5], list_type="byGenre", size=10, offset=20, genre="Techno"
        )
        assert [a["id"] for a in albums] == ["al-1", "al-2"]
        _, params = client._make_request.await_args.args
        assert params["type"] == "byGenre"
        assert params["size"] == 10
        assert params["offset"] == 20
        assert params["genre"] == "Techno"
        # The whole scope goes out as one call: _encode_query repeats the key,
        # and Navidrome adds the libraries up (155 + 43 = 198 on the unit).
        assert params["musicFolderId"] == [2, 5]

    async def test_get_songs_by_genre_extracts_list(self, client):
        client._make_request = AsyncMock(return_value={
            "songsByGenre": {"song": [{"id": "s-1"}, {"id": "s-2"}]}
        })
        songs = await client.get_songs_by_genre("Techno", [2], count=50, offset=0)
        assert [s["id"] for s in songs] == ["s-1", "s-2"]
        _, params = client._make_request.await_args.args
        assert params == {
            "genre": "Techno", "count": 50, "offset": 0, "musicFolderId": [2],
        }

    async def test_get_playlists_extracts_list(self, client):
        client._make_request = AsyncMock(return_value={
            "playlists": {"playlist": [{"id": "pl-1", "name": "Chill"}]}
        })
        assert (await client.get_playlists())[0]["name"] == "Chill"

    async def test_get_playlist_unwraps(self, client):
        client._make_request = AsyncMock(return_value={
            "playlist": {"id": "pl-1", "entry": [{"id": "s-1"}]}
        })
        pl = await client.get_playlist("pl-1")
        assert pl["entry"][0]["id"] == "s-1"

    async def test_search3_shapes_result(self, client):
        client._make_request = AsyncMock(return_value={
            "searchResult3": {
                "artist": [{"id": "a1"}],
                "album": [{"id": "b1"}],
                "song": [{"id": "s-1", "albumId": "b1"}],
            }
        })
        result = await client.search3("daft", [2])
        assert result == {
            "artist": [{"id": "a1", "coverArt": "ar-a1"}],
            "album": [{"id": "b1", "coverArt": "al-b1"}],
            "song": [{"id": "s-1", "albumId": "b1", "coverArt": "al-b1"}],
        }

    async def test_every_artist_producer_stamps_a_resolvable_cover_id(self, client):
        """Every artist row the client hands up carries the cover id its photo
        is served by, and the photo resolver reads that id back whole.

        What breaks when this fails: nothing raises and nothing logs — the
        Artists tab simply shows a placeholder for every artist in the library.
        The frontend asks for art by `artist.coverArt` and skips the request when
        it is absent, so the cover route's fallback, which is where the photos
        actually come from, is never reached. That is the shape of the 0.64.0
        regression: Navidrome stopped supplying the field, since its artwork
        worker now emits one only for art it resolved itself, and artist art is
        precisely the tier Milō took over.

        All three producers are driven, because the Artists tab, an artist page
        and a search each reach a different one.
        """
        client._make_request = AsyncMock(return_value={
            "artists": {"index": [
                {"name": "D", "artist": [{"id": "a1"}, {"id": "a2"}]},
                {"name": "P", "artist": [{"id": "a3"}]},
            ]},
            # One id carries an underscore: it is what a parse that trims a
            # suffix off the end would eat, and there is no suffix any more.
            "artist": {"id": "a_4", "album": [{"id": "al-1"}]},
            "searchResult3": {"artist": [{"id": "a5"}], "album": [], "song": []},
        })

        rows = [
            artist
            for bucket in await client.get_artists([2])
            for artist in bucket["artist"]
        ]
        rows.append(await client.get_artist("a_4"))
        rows.extend((await client.search3("daft", [2]))["artist"])

        # The producers have to have produced something, or the loop below is
        # an assertion about an empty list.
        assert [row["id"] for row in rows] == ["a1", "a2", "a3", "a_4", "a5"]
        for row in rows:
            assert parse_artist_cover_id(row["coverArt"]) == row["id"]

    async def test_the_two_listings_leave_out_credits_that_are_not_people(self, client):
        """Both ways into an artist page are closed, not just the tab.

        The Artists tab and the search panel are the only two places that offer
        an artist to open — the album page reaches one too, but decides for
        itself whether to link it. Filtering one listing and not the other would
        leave "Various Artists" browsable from the search field.
        """
        client._make_request = AsyncMock(return_value={
            "artists": {"index": [
                {"name": "A", "artist": [{"id": "a1", "name": "Adele"}]},
                {"name": "V", "artist": [
                    {"id": "a2", "name": "Various Artists"},
                    {"id": "a3", "name": "Vitalic"},
                ]},
            ]},
            "searchResult3": {
                "artist": [{"id": "a2", "name": "Various Artists"},
                           {"id": "a4", "name": "Vanessa Paradis"}],
                "album": [], "song": [],
            },
        })

        index = await client.get_artists([2])
        assert [
            [artist["name"] for artist in bucket["artist"]] for bucket in index
        ] == [["Adele"], ["Vitalic"]]

        found = (await client.search3("various", [2]))["artist"]
        assert [artist["name"] for artist in found] == ["Vanessa Paradis"]

    async def test_a_letter_left_with_nobody_behind_it_is_dropped(self, client):
        """The A–Z rail is drawn from these buckets, so an emptied letter would
        be a rung that scrolls to nothing."""
        client._make_request = AsyncMock(return_value={
            "artists": {"index": [
                {"name": "A", "artist": [{"id": "a1", "name": "Adele"}]},
                {"name": "V", "artist": [{"id": "a2", "name": "Various Artists"}]},
            ]},
        })

        assert [bucket["name"] for bucket in await client.get_artists([2])] == ["A"]

    async def test_an_album_cover_id_is_not_mistaken_for_an_artist(self, client):
        """The other half of the round trip: the resolver is called on every
        cover miss, album ids included, and must claim only its own."""
        assert parse_artist_cover_id("al-7c2Tw1CEUz988dA2iSGNU2_1e50acd9") is None

    @pytest.mark.parametrize("payload", [None, {"_network_error": True}])
    async def test_list_methods_degrade_to_empty(self, client, payload):
        """A None (API error) or network-error sentinel yields empty, never raises."""
        client._make_request = AsyncMock(return_value=payload)
        assert await client.get_artists([2]) == []
        assert await client.get_playlists() == []

    async def test_a_single_item_read_that_failed_is_a_miss(self, client):
        """An API error is a server that answered: the item reads as absent and
        the route answers 404. The network sentinel is not this — see the
        transport tests, where it raises."""
        client._make_request = AsyncMock(return_value=None)
        assert await client.get_artist("ar-1") is None
        assert await client.get_album("al-1") is None

    @pytest.mark.parametrize("payload", [None, {"_network_error": True}])
    async def test_a_failed_album_page_is_not_an_empty_one(self, client, payload):
        """getAlbumList2 is the paged call, so it must not degrade to [].

        The caller walks pages until a short one ends the loop: an error read as
        an empty page ends it too, and the truncated catalog it yields is
        indistinguishable from the real thing.
        """
        client._make_request = AsyncMock(return_value=payload)
        assert await client.get_album_list([2]) is None

    @pytest.mark.parametrize("payload", [None, {"_network_error": True}])
    async def test_a_failed_genre_page_is_not_an_empty_one(self, client, payload):
        """getSongsByGenre is paged too: the genre page walks its offsets until
        a short page, so a failure read as [] ended the walk and the genre
        played, counted and listed whatever came before it as the whole."""
        client._make_request = AsyncMock(return_value=payload)
        assert await client.get_songs_by_genre("Techno", [2]) is None

    async def test_a_genre_read_to_its_end_is_still_empty(self, client):
        """The other half: the page past the last song is a real end."""
        client._make_request = AsyncMock(return_value={"songsByGenre": {}})
        assert await client.get_songs_by_genre("Techno", [2], offset=500) == []

    async def test_a_genuinely_empty_album_list_is_still_empty(self, client):
        """The other half: an empty albumList2 is a real end of catalog, not a
        failure, and must stay distinguishable from one."""
        client._make_request = AsyncMock(return_value={"albumList2": {}})
        assert await client.get_album_list([2]) == []

    async def test_an_empty_scope_reads_nothing_at_all(self, client):
        """No readable library must never become "the whole catalog".

        To Subsonic an absent musicFolderId means *everything*, so a scope that
        resolved to nothing — every key unplugged, the NAS asleep — would answer
        with the 919 albums of the unplayable catalog if the request went out at
        all. The assertion is that it does not go out.
        """
        client._make_request = AsyncMock(return_value={})

        assert await client.get_artists([]) == []
        assert await client.get_album_list([]) == []
        assert await client.get_songs_by_genre("Techno", []) == []
        assert await client.search3("daft", []) == {"artist": [], "album": [], "song": []}
        assert await client.get_starred([]) == {"song": [], "album": [], "artist": []}

        client._make_request.assert_not_awaited()


class TestNavidromeStar:
    @pytest.mark.parametrize("kind,expected_param", [
        ("song", "id"),
        ("album", "albumId"),
        ("artist", "artistId"),
    ])
    async def test_star_maps_kind_to_param(self, client, kind, expected_param):
        client._make_request = AsyncMock(return_value={"status": "ok"})
        assert await client.star("x-1", kind=kind) is True
        endpoint, params = client._make_request.await_args.args
        assert endpoint == "star"
        assert params == {expected_param: "x-1"}

    async def test_unstar_hits_unstar_endpoint(self, client):
        client._make_request = AsyncMock(return_value={"status": "ok"})
        assert await client.unstar("s-1") is True
        assert client._make_request.await_args.args[0] == "unstar"

    async def test_star_refused_is_false(self, client):
        client._make_request = AsyncMock(return_value=None)
        assert await client.star("s-1") is False

    async def test_star_unanswered_is_not_a_refusal(self, client):
        """A Navidrome restarting refused nothing: read as False, the route
        logged "Navidrome rejected star" at ERROR and answered 502."""
        client._make_request = AsyncMock(return_value={"_network_error": True})
        with pytest.raises(NavidromeUnreachable):
            await client.star("s-1")


class TestNavidromePlaylistWrites:
    async def test_create_playlist_maps_name_and_songs(self, client):
        client._make_request = AsyncMock(return_value={
            "playlist": {"id": "pl-9", "name": "Road Trip"}
        })
        pl = await client.create_playlist("Road Trip", song_ids=["s-1", "s-2"])
        assert pl == {"id": "pl-9", "name": "Road Trip"}
        endpoint, params = client._make_request.await_args.args
        assert endpoint == "createPlaylist"
        assert params == {"name": "Road Trip", "songId": ["s-1", "s-2"]}

    async def test_create_playlist_without_songs(self, client):
        client._make_request = AsyncMock(return_value={"playlist": {"id": "pl-9"}})
        await client.create_playlist("Empty")
        _, params = client._make_request.await_args.args
        assert params == {"name": "Empty", "songId": None}

    async def test_create_playlist_refused_is_none(self, client):
        client._make_request = AsyncMock(return_value=None)
        assert await client.create_playlist("Road Trip") is None

    async def test_update_playlist_rename(self, client):
        client._make_request = AsyncMock(return_value={"status": "ok"})
        assert await client.update_playlist("pl-1", name="Renamed") is True
        endpoint, params = client._make_request.await_args.args
        assert endpoint == "updatePlaylist"
        assert params == {"playlistId": "pl-1", "name": "Renamed"}

    async def test_update_playlist_append_tracks(self, client):
        client._make_request = AsyncMock(return_value={"status": "ok"})
        assert await client.update_playlist("pl-1", song_ids_to_add=["s-3"]) is True
        _, params = client._make_request.await_args.args
        assert params == {"playlistId": "pl-1", "songIdToAdd": ["s-3"]}

    async def test_set_playlist_tracks_replaces_via_create(self, client):
        client._make_request = AsyncMock(return_value={"status": "ok"})
        assert await client.set_playlist_tracks("pl-1", ["s-2", "s-1"]) is True
        endpoint, params = client._make_request.await_args.args
        # Subsonic has no reorder verb: createPlaylist w/ playlistId rewrites order.
        assert endpoint == "createPlaylist"
        assert params == {"playlistId": "pl-1", "songId": ["s-2", "s-1"]}

    async def test_set_playlist_tracks_empty_clears(self, client):
        client._make_request = AsyncMock(return_value={"status": "ok"})
        assert await client.set_playlist_tracks("pl-1", []) is True
        _, params = client._make_request.await_args.args
        assert params == {"playlistId": "pl-1", "songId": []}

    async def test_delete_playlist_maps_id(self, client):
        client._make_request = AsyncMock(return_value={"status": "ok"})
        assert await client.delete_playlist("pl-1") is True
        endpoint, params = client._make_request.await_args.args
        assert endpoint == "deletePlaylist"
        assert params == {"id": "pl-1"}

    async def test_write_refused_is_false(self, client):
        client._make_request = AsyncMock(return_value=None)
        assert await client.update_playlist("pl-1", name="x") is False
        assert await client.set_playlist_tracks("pl-1", ["s-1"]) is False
        assert await client.delete_playlist("pl-1") is False

    @pytest.mark.parametrize("write", [
        lambda client: client.create_playlist("Road Trip"),
        lambda client: client.update_playlist("pl-1", name="x"),
        lambda client: client.set_playlist_tracks("pl-1", ["s-1"]),
        lambda client: client.delete_playlist("pl-1"),
        lambda client: client.unstar("s-1"),
        lambda client: client.scrobble("s-1"),
    ], ids=["create", "update", "set-tracks", "delete", "unstar", "scrobble"])
    async def test_a_write_navidrome_did_not_answer_is_not_a_refusal(self, client, write):
        """Every write verb, not only the reads: folded into False/None, the
        window Navidrome spends restarting was "Navidrome rejected …" at ERROR
        on the log banner and a 502, for a gesture the same call accepts seconds
        later. The route answers 503 "not ready" only if the verb says so."""
        client._make_request = AsyncMock(return_value={"_network_error": True})
        with pytest.raises(NavidromeUnreachable):
            await write(client)


class TestEncodeQuery:
    """The dict → aiohttp list-of-pairs encoder that backs multi-valued params."""

    def test_scalars_are_stringified_pairs(self):
        from backend.sources.music_library.navidrome_client import _encode_query
        assert _encode_query({"a": "x", "n": 5}) == [("a", "x"), ("n", "5")]

    def test_list_value_expands_to_repeated_keys(self):
        from backend.sources.music_library.navidrome_client import _encode_query
        pairs = _encode_query({"songId": ["s-1", "s-2", "s-3"]})
        assert pairs == [("songId", "s-1"), ("songId", "s-2"), ("songId", "s-3")]

    def test_none_values_and_none_items_dropped(self):
        from backend.sources.music_library.navidrome_client import _encode_query
        assert _encode_query({"a": None, "songId": ["s-1", None]}) == [("songId", "s-1")]

    def test_empty_list_contributes_no_pairs(self):
        from backend.sources.music_library.navidrome_client import _encode_query
        assert _encode_query({"playlistId": "pl-1", "songId": []}) == [("playlistId", "pl-1")]


class TestNavidromeCoverArt:
    def _stub_session(self, client, *, status=200, content_type="image/jpeg", body=b"IMG"):
        class _Resp:
            def __init__(self, resp_status, resp_ct, resp_body):
                self.status = resp_status
                self.headers = {"Content-Type": resp_ct}
                self._body = resp_body

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def read(self):
                return self._body

        def _get(url, **kwargs):
            params = kwargs.get("params") or []
            d = params if isinstance(params, dict) else {k: v for k, v in params}
            # Navidrome resizes real artwork, so the same cover asked for at two
            # sizes answers with two different bodies. get_cover_art relies on
            # exactly that to tell art from a stand-in, and a stub that ignored
            # `size` would make every cover here look like one.
            suffix = str(d.get("size") or "full").encode()
            return _Resp(status, content_type, body + b"@" + suffix)

        client._ensure_session = AsyncMock()
        client._session = MagicMock()
        client._session.get = MagicMock(side_effect=_get)

    async def test_cover_art_returns_bytes_and_type(self, client):
        self._stub_session(client, content_type="image/png", body=b"PNGDATA")
        result = await client.get_cover_art("al-1", size=300)
        assert result == CoverArt(b"PNGDATA@300", "image/png", cacheable=True)

    async def test_cover_art_json_error_body_is_none(self, client):
        # Subsonic replies with a JSON error body (not an image) on a bad id.
        self._stub_session(client, content_type="application/json", body=b"{}")
        assert await client.get_cover_art("bad") is None

    async def test_cover_art_http_error_is_none(self, client):
        self._stub_session(client, status=404)
        assert await client.get_cover_art("al-1") is None


# =============================================================================
# Routes — /api/music-library/*
# =============================================================================

@pytest.fixture
def nav_client():
    """A mock NavidromeClient with every consumed method as an AsyncMock."""
    c = MagicMock()
    c.get_artists = AsyncMock(return_value=[{"name": "D", "artist": []}])
    c.get_artist = AsyncMock(return_value={"id": "ar-1", "name": "Daft Punk"})
    c.get_album = AsyncMock(return_value={"id": "al-1", "name": "Discovery"})
    c.get_album_list = AsyncMock(return_value=[{"id": "al-1"}])
    c.get_songs_by_genre = AsyncMock(return_value=[{"id": "s-1"}])
    # search3 hangs the artist's catalog-wide album count on the row it returns,
    # ignoring the musicFolderId it was given — hence 5 here against the 2 the
    # scoped index below reports for the same artist.
    c.search3 = AsyncMock(
        return_value={"artist": [{"id": "ar-1", "albumCount": 5}], "album": [], "song": []}
    )
    c.get_playlists = AsyncMock(return_value=[{"id": "pl-1"}])
    c.get_playlist = AsyncMock(return_value={"id": "pl-1", "entry": []})
    c.create_playlist = AsyncMock(return_value={"id": "pl-9", "name": "Road Trip"})
    c.update_playlist = AsyncMock(return_value=True)
    c.set_playlist_tracks = AsyncMock(return_value=True)
    c.delete_playlist = AsyncMock(return_value=True)
    c.get_cover_art = AsyncMock(return_value=CoverArt(b"IMG", "image/jpeg", cacheable=True))
    c.star = AsyncMock(return_value=True)
    c.unstar = AsyncMock(return_value=True)
    c.get_scan_status = AsyncMock(return_value={"scanning": False, "count": 100})
    c.start_scan = AsyncMock(return_value=True)
    return c


@pytest.fixture
def source(nav_client):
    src = MagicMock()
    src.get_navidrome_client = AsyncMock(return_value=nav_client)
    src.invalidate_navidrome_client = AsyncMock()
    # The storage layer the playlist routes reach for the playlist ↔ storage
    # space association (see shares.py).
    src.shares.forget_playlist = AsyncMock()
    src.shares.record_playlist_storage = AsyncMock()
    src.shares.note_scan_started = AsyncMock()
    src.shares.scan_accepted = MagicMock()
    src.shares.scan_targets = AsyncMock(return_value=[2])
    # Milō's own artist-photo resolver, which the cover route falls through to
    # whenever Navidrome has no art. Silent by default so the album cases below
    # read as they did before it existed (it only ever claims `ar-` ids).
    src.artist_images.get_cover = AsyncMock(return_value=None)
    # And the album-cover lookup after it (it only ever claims `al-` ids):
    # silent too, so a Navidrome miss stays a 404 unless a test says otherwise.
    src.album_covers.get_cover = AsyncMock(return_value=None)
    # The browse scope every catalog route resolves first: one mounted storage
    # space, whose catalog holds the single album "al-1".
    src.browse_scope = AsyncMock(return_value=[2])
    src.mounted_album_ids = AsyncMock(return_value={"al-1"})
    src.get_merged_albums = AsyncMock(return_value=[{"id": "al-1"}])
    # The scope's artist index — the one counter Navidrome computes per library.
    src.get_artist_index = AsyncMock(
        return_value=[{"name": "D", "artist": [{"id": "ar-1", "albumCount": 2}]}]
    )
    src.genres_in_scope = AsyncMock(return_value=[{"value": "Techno"}])
    src.playlists_in_scope = AsyncMock(return_value=[{"id": "pl-scoped"}])
    return src


@pytest.fixture
def api(source):
    app = FastAPI()
    setup_music_library_routes(lambda: source)
    app.include_router(router, prefix="/api")
    return TestClient(app)


class TestBrowseRoutes:
    def test_artists_envelope(self, api, nav_client):
        r = api.get("/api/music-library/artists")
        assert r.status_code == 200
        assert r.json() == {
            "index": [{"name": "D", "artist": [{"id": "ar-1", "albumCount": 2}]}]
        }

    def test_artist_wraps(self, api):
        r = api.get("/api/music-library/artist/ar-1")
        assert r.status_code == 200
        assert r.json()["artist"]["name"] == "Daft Punk"

    def test_artist_404_when_missing(self, api, nav_client):
        nav_client.get_artist = AsyncMock(return_value=None)
        assert api.get("/api/music-library/artist/nope").status_code == 404

    def test_a_compilation_credit_has_no_page(self, api, nav_client):
        """The listings leave "Various Artists" out, so the page behind it has to
        refuse too — otherwise the backend gives two different answers about the
        same id, and the next feature that links an artist reopens the door."""
        nav_client.get_artist = AsyncMock(
            return_value={"id": "63sqASlAfjbGMuLP4JhnZU", "name": "Various Artists"}
        )
        assert api.get("/api/music-library/artist/63sqASlAfjbGMuLP4JhnZU").status_code == 404

    def test_album_404_when_missing(self, api, nav_client):
        nav_client.get_album = AsyncMock(return_value=None)
        assert api.get("/api/music-library/album/nope").status_code == 404

    def test_albums_passes_params(self, api, nav_client):
        r = api.get("/api/music-library/albums", params={
            "type": "alphabeticalByName", "genre": "Techno", "size": 10, "offset": 5
        })
        assert r.status_code == 200
        assert r.json() == {"albums": [{"id": "al-1"}]}
        nav_client.get_album_list.assert_awaited_once()
        # The resolved scope is the first argument — a page that went out
        # without it would be a page of the whole catalog.
        assert nav_client.get_album_list.await_args.args[0] == [2]
        kwargs = nav_client.get_album_list.await_args.kwargs
        assert kwargs["list_type"] == "alphabeticalByName"
        assert kwargs["genre"] == "Techno"
        assert kwargs["size"] == 10
        assert kwargs["offset"] == 5

    def test_albums_reports_a_failed_page_instead_of_an_empty_one(self, api, nav_client):
        # None means the request failed, and it reaches the browser as the same
        # transient 503 a not-yet-provisioned client gets. A 200 carrying [] is
        # the answer that makes a live catalog look emptied.
        nav_client.get_album_list = AsyncMock(return_value=None)
        r = api.get("/api/music-library/albums", params={"type": "newest"})
        assert r.status_code == 503

    def test_albums_rejects_invalid_type(self, api, nav_client):
        r = api.get("/api/music-library/albums", params={"type": "bogus"})
        assert r.status_code == 400
        nav_client.get_album_list.assert_not_called()

    def test_genres_are_derived_never_asked_of_navidrome(self, api, source):
        # getGenres ignores musicFolderId and answers with the whole catalog, so
        # the route derives the list from the scope's own albums instead — for
        # the default scope exactly as for a named storage space.
        assert api.get("/api/music-library/genres").json() == {"genres": [{"value": "Techno"}]}
        source.genres_in_scope.assert_awaited_once_with([2])

    def test_genre_songs_requires_genre(self, api):
        # `genre` is a required query param — omitting it is a 422 from FastAPI.
        assert api.get("/api/music-library/genre-songs").status_code == 422

    def test_genre_songs_envelope(self, api):
        r = api.get("/api/music-library/genre-songs", params={"genre": "Techno"})
        assert r.json() == {"songs": [{"id": "s-1"}]}

    def test_genre_songs_report_a_failed_page_instead_of_an_empty_one(
        self, api, nav_client, caplog
    ):
        # A 200 carrying [] is a genre that ends here: the page would list,
        # count and play what came before as the whole genre. And it is a
        # warning, never an error: Navidrome restarts with every backend
        # restart, and an error-level record is a banner on every screen.
        nav_client.get_songs_by_genre = AsyncMock(return_value=None)
        r = api.get("/api/music-library/genre-songs", params={"genre": "Techno"})
        assert r.status_code == 503
        assert [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.ERROR] == []

    def test_a_search_navidrome_did_not_answer_is_a_503(self, api, nav_client):
        # Three empty lists here are "No results for" a term the library holds.
        nav_client.search3 = AsyncMock(side_effect=NavidromeUnreachable("search3"))
        r = api.get("/api/music-library/search", params={"query": "daft"})
        assert r.status_code == 503


class TestDescentStaysInsideMountedStorage:
    """getArtist/getAlbum/getPlaylist take no scope in Subsonic, so what they
    return is post-filtered — the leak a scoped browse cannot close by itself.

    Measured on the unit with both keys unplugged: 62 of the 108 artists of the
    only mounted space led to 185 albums (2902 tracks) that no longer exist.
    Navidrome streams those with HTTP 200 and a JSON error body, so mpv skips
    them in silence and nothing downstream can catch it.
    """

    def test_artist_albums_of_an_absent_space_are_dropped(self, api, nav_client):
        nav_client.get_artist = AsyncMock(return_value={
            "id": "ar-1",
            "name": "Daft Punk",
            "album": [{"id": "al-1"}, {"id": "al-unplugged"}],
        })

        artist = api.get("/api/music-library/artist/ar-1").json()["artist"]

        assert [album["id"] for album in artist["album"]] == ["al-1"]

    def test_an_artist_left_with_nothing_is_an_empty_page_not_a_404(self, api, nav_client):
        # The id is legitimately held by a tab opened before the key was pulled.
        nav_client.get_artist = AsyncMock(return_value={
            "id": "ar-9", "name": "Gone", "album": [{"id": "al-unplugged"}]
        })

        r = api.get("/api/music-library/artist/ar-9")

        assert r.status_code == 200
        assert r.json()["artist"]["album"] == []

    def test_album_keeps_only_the_songs_a_mounted_space_serves(self, api, nav_client):
        # A merged multi-disc set can straddle two storage spaces; each song
        # carries its own albumId, so the discs are judged one by one.
        nav_client.get_album = AsyncMock(return_value={
            "id": "al-1",
            "songCount": 2,
            "duration": 300,
            "song": [
                {"id": "s-1", "albumId": "al-1", "duration": 100},
                {"id": "s-2", "albumId": "al-unplugged", "duration": 200},
            ],
        })

        album = api.get("/api/music-library/album/al-1").json()["album"]

        assert [song["id"] for song in album["song"]] == ["s-1"]
        # The header is drawn from these two, not from the song list.
        assert album["songCount"] == 1
        assert album["duration"] == 100

    def test_playlist_entries_of_an_absent_space_are_dropped(self, api, nav_client):
        nav_client.get_playlist = AsyncMock(return_value={
            "id": "pl-1",
            "songCount": 2,
            "duration": 300,
            "entry": [
                {"id": "s-1", "albumId": "al-1", "duration": 100},
                {"id": "s-2", "albumId": "al-unplugged", "duration": 200},
            ],
        })

        playlist = api.get("/api/music-library/playlist/pl-1").json()["playlist"]

        assert [entry["id"] for entry in playlist["entry"]] == ["s-1"]
        assert playlist["songCount"] == 1


class TestSearchRoute:
    def test_search_shapes_envelope(self, api):
        r = api.get("/api/music-library/search", params={"query": "daft"})
        assert r.status_code == 200
        assert r.json() == {
            "artists": [{"id": "ar-1", "albumCount": 2}],
            "albums": [],
            "songs": [],
        }

    def test_artist_count_comes_from_the_scoped_index_not_search3(self, api, source):
        """A search result must not advertise albums a mounted storage space
        cannot serve.

        search3 scopes the rows it returns but not the albumCount it puts on an
        artist row, so it answers the artist's whole-catalog total — 5 against
        the 2 the same scope really holds, measured on a unit with an unplugged
        USB library indexed. The row the artist page will render is the one from
        the scoped index, so that is the number the search shows.
        """
        artists = api.get(
            "/api/music-library/search", params={"query": "daft"}
        ).json()["artists"]
        assert [a["albumCount"] for a in artists] == [2]

    def test_artist_missing_from_the_scope_counts_zero(self, api, source):
        """An artist search3 returns that the scoped index does not hold has
        nothing to offer here — the count says so rather than keeping search3's.
        """
        source.get_artist_index = AsyncMock(return_value=[{"name": "D", "artist": []}])
        artists = api.get(
            "/api/music-library/search", params={"query": "daft"}
        ).json()["artists"]
        assert [a["albumCount"] for a in artists] == [0]

    def test_empty_query_short_circuits(self, api, nav_client):
        r = api.get("/api/music-library/search", params={"query": "  "})
        assert r.json() == {"artists": [], "albums": [], "songs": []}
        nav_client.search3.assert_not_called()


class TestPlaylistRoutes:
    def test_playlists_are_placed_before_being_listed(self, api, source):
        # Navidrome ignores musicFolderId on getPlaylists, so the placement is
        # the only thing between the user and a playlist of a storage space that
        # is away — and it now runs for the default scope too, not just a named
        # storage space. The raw library_id is what travels, not a resolved
        # scope: the source derives the scope from the storage list it has to
        # read anyway, so the request reads it once instead of twice.
        assert api.get("/api/music-library/playlists").json() == {
            "playlists": [{"id": "pl-scoped"}]
        }
        source.playlists_in_scope.assert_awaited_once()
        assert source.playlists_in_scope.await_args.args == ([{"id": "pl-1"}], None)

    def test_playlist_404_when_missing(self, api, nav_client):
        nav_client.get_playlist = AsyncMock(return_value=None)
        assert api.get("/api/music-library/playlist/nope").status_code == 404

    def test_an_empty_playlist_costs_no_read(self, api, source, nav_client):
        """An empty playlist has nothing to tally: reading it anyway would add
        one getPlaylist per empty playlist to every opening of the tab."""
        source.playlists_in_scope = AsyncMock(return_value=[{"id": "pl-0", "songCount": 0}])

        listed = api.get("/api/music-library/playlists").json()["playlists"]

        assert [playlist["id"] for playlist in listed] == ["pl-0"]
        nav_client.get_playlist.assert_not_awaited()


def _raw_playlist(*entries):
    """A playlist as Subsonic getPlaylist returns it: (song id, album id) pairs."""
    return {
        "id": "pl-1",
        "entry": [{"id": song_id, "albumId": album_id} for song_id, album_id in entries],
    }


class TestPlaylistWriteRoutes:
    def test_create_returns_playlist(self, api, nav_client):
        r = api.post("/api/music-library/playlists", json={"name": "Road Trip"})
        assert r.status_code == 200
        assert r.json() == {"status": "success", "playlist": {"id": "pl-9", "name": "Road Trip"}}
        nav_client.create_playlist.assert_awaited_once_with("Road Trip", song_ids=None)

    def test_create_with_seed_songs(self, api, nav_client):
        api.post("/api/music-library/playlists", json={"name": "Mix", "song_ids": ["s-1", "s-2"]})
        nav_client.create_playlist.assert_awaited_once_with("Mix", song_ids=["s-1", "s-2"])

    def test_create_rejects_empty_name(self, api):
        assert api.post("/api/music-library/playlists", json={"name": ""}).status_code == 422

    def test_create_502_when_navidrome_rejects(self, api, nav_client):
        nav_client.create_playlist = AsyncMock(return_value=None)
        assert api.post("/api/music-library/playlists", json={"name": "x"}).status_code == 502

    def test_update_rename(self, api, nav_client):
        r = api.put("/api/music-library/playlist/pl-1", json={"name": "Renamed"})
        assert r.status_code == 200
        nav_client.update_playlist.assert_awaited_once_with("pl-1", name="Renamed")
        nav_client.set_playlist_tracks.assert_not_called()

    def test_update_append_tracks(self, api, nav_client):
        api.put("/api/music-library/playlist/pl-1", json={"song_ids_to_add": ["s-3"]})
        nav_client.update_playlist.assert_awaited_once_with("pl-1", song_ids_to_add=["s-3"])

    def test_update_replace_order(self, api, nav_client):
        nav_client.get_playlist = AsyncMock(return_value=_raw_playlist(("s-1", "al-1"), ("s-2", "al-1")))
        api.put(
            "/api/music-library/playlist/pl-1",
            json={"shown_track_ids": ["s-1", "s-2"], "track_ids": ["s-2", "s-1"]},
        )
        nav_client.set_playlist_tracks.assert_awaited_once_with("pl-1", ["s-2", "s-1"])
        nav_client.update_playlist.assert_not_called()

    def test_update_replace_empty_clears(self, api, nav_client):
        # track_ids=[] is a valid single op (distinct from None) — clears the playlist.
        nav_client.get_playlist = AsyncMock(return_value=_raw_playlist(("s-1", "al-1"), ("s-2", "al-1")))
        r = api.put(
            "/api/music-library/playlist/pl-1",
            json={"shown_track_ids": ["s-1", "s-2"], "track_ids": []},
        )
        assert r.status_code == 200
        nav_client.set_playlist_tracks.assert_awaited_once_with("pl-1", [])

    # The edits below run against a playlist mixing the mounted space (album
    # al-1) with an unplugged key (al-usb), whose index Navidrome keeps on
    # purpose: GET /playlist/{id} shows [a, b], Navidrome stores [a, u, b].
    @staticmethod
    def _mixed():
        return _raw_playlist(("a", "al-1"), ("u", "al-usb"), ("b", "al-1"))

    def test_a_reorder_keeps_the_entries_no_mounted_space_can_serve(self, api, nav_client):
        """The playlist view sends the order of the rows it shows, which never
        include an unplugged key's tracks. Written as is, the list deleted them
        from Navidrome for good — still gone once the key was back."""
        nav_client.get_playlist = AsyncMock(return_value=self._mixed())

        r = api.put(
            "/api/music-library/playlist/pl-1",
            json={"shown_track_ids": ["a", "b"], "track_ids": ["b", "a"]},
        )

        assert r.status_code == 200
        nav_client.set_playlist_tracks.assert_awaited_once_with("pl-1", ["b", "u", "a"])

    def test_a_removal_from_the_visible_order_keeps_the_absent_space(self, api, nav_client):
        """Removing a row in the playlist view sends the rows left: the hidden
        track stays, and stays where it was against the rows around it."""
        nav_client.get_playlist = AsyncMock(return_value=self._mixed())

        r = api.put(
            "/api/music-library/playlist/pl-1",
            json={"shown_track_ids": ["a", "b"], "track_ids": ["b"]},
        )

        assert r.status_code == 200
        nav_client.set_playlist_tracks.assert_awaited_once_with("pl-1", ["u", "b"])

    def test_a_removal_keeps_the_entries_of_an_absent_space(self, api, nav_client):
        """Unchecking a playlist in the ⋯ picker removes that song and nothing
        else. It recomputed the remaining list from the filtered read, so every
        track of an unplugged key left with it."""
        nav_client.get_playlist = AsyncMock(return_value=self._mixed())

        r = api.put("/api/music-library/playlist/pl-1", json={"remove_song_ids": ["a"]})

        assert r.status_code == 200
        nav_client.set_playlist_tracks.assert_awaited_once_with("pl-1", ["u", "b"])

    def test_a_removal_takes_the_song_off_every_storage_space(self, api, nav_client):
        """The picker's checkmark comes from the raw playlist, so unchecking it
        must take the song out wherever it sits, an unplugged key included —
        every occurrence of it, or the checkmark comes back on the next open."""
        nav_client.get_playlist = AsyncMock(
            return_value=_raw_playlist(("u", "al-usb"), ("a", "al-1"), ("u", "al-usb"))
        )

        api.put("/api/music-library/playlist/pl-1", json={"remove_song_ids": ["u"]})

        nav_client.set_playlist_tracks.assert_awaited_once_with("pl-1", ["a"])

    def test_a_removal_of_a_song_not_in_the_playlist_writes_nothing(self, api, nav_client):
        nav_client.get_playlist = AsyncMock(return_value=self._mixed())

        r = api.put("/api/music-library/playlist/pl-1", json={"remove_song_ids": ["zz"]})

        assert r.status_code == 200
        nav_client.set_playlist_tracks.assert_not_called()

    @pytest.mark.parametrize(
        "edit",
        [{"shown_track_ids": ["a", "b"], "track_ids": ["a"]}, {"remove_song_ids": ["a"]}],
    )
    def test_an_edit_is_refused_when_the_raw_playlist_cannot_be_read(self, api, nav_client, edit):
        """A failed read used to become an empty list, and the empty list a
        write that cleared the whole playlist — reported as a success."""
        nav_client.get_playlist = AsyncMock(return_value=None)

        r = api.put("/api/music-library/playlist/pl-1", json=edit)

        assert r.status_code == 502
        nav_client.set_playlist_tracks.assert_not_called()

    @pytest.mark.parametrize(
        ("mounted_now", "stored", "shown", "order"),
        [
            # The key came back in: u is shown now, so leaving it out of the
            # order read as removing it, and it was deleted for good.
            ({"al-1", "al-usb"}, [("a", "al-1"), ("u", "al-usb"), ("b", "al-1")], ["a", "b"], ["b"]),
            # An album page failed on this read: b is not shown now, so
            # removing it changed nothing and was answered as a success.
            (set(), [("u", "al-usb"), ("b", "al-1")], ["b"], []),
        ],
        ids=["a space appeared", "the inventory came back short"],
    )
    def test_an_edit_made_from_other_shown_entries_is_refused(
        self, api, nav_client, source, mounted_now, stored, shown, order
    ):
        """What a reorder or a removal leaves out is read against what the view
        was shown. If that has changed since, a shown entry left out may be one
        the user never saw: nothing is written, and the view reloads."""
        nav_client.get_playlist = AsyncMock(return_value=_raw_playlist(*stored))
        source.mounted_album_ids = AsyncMock(return_value=mounted_now)

        r = api.put(
            "/api/music-library/playlist/pl-1",
            json={"shown_track_ids": shown, "track_ids": order},
        )

        assert r.status_code == 409
        nav_client.set_playlist_tracks.assert_not_called()

    def test_a_reorder_naming_an_entry_no_longer_shown_is_refused(self, api, nav_client):
        """The view read u while its key was in; unplugged since, u has no rank
        among the shown entries left to put it in."""
        nav_client.get_playlist = AsyncMock(return_value=self._mixed())

        r = api.put(
            "/api/music-library/playlist/pl-1",
            json={"shown_track_ids": ["a", "u", "b"], "track_ids": ["u", "b", "a"]},
        )

        assert r.status_code == 409
        nav_client.set_playlist_tracks.assert_not_called()

    def test_a_reorder_cannot_duplicate_a_shown_entry(self, api, nav_client):
        nav_client.get_playlist = AsyncMock(return_value=self._mixed())

        r = api.put(
            "/api/music-library/playlist/pl-1",
            json={"shown_track_ids": ["a", "b"], "track_ids": ["a", "a"]},
        )

        assert r.status_code == 409
        nav_client.set_playlist_tracks.assert_not_called()

    @pytest.mark.parametrize(
        "edit",
        [{"track_ids": ["a"]}, {"shown_track_ids": ["a"]}],
        ids=["no shown order", "shown order alone"],
    )
    def test_a_reorder_comes_with_the_order_it_was_made_from(self, api, edit):
        assert api.put("/api/music-library/playlist/pl-1", json=edit).status_code == 422

    def test_update_rejects_two_list_operations(self, api):
        r = api.put(
            "/api/music-library/playlist/pl-1",
            json={"shown_track_ids": ["a"], "track_ids": ["a"], "remove_song_ids": ["b"]},
        )
        assert r.status_code == 422

    def test_update_rejects_no_operation(self, api):
        assert api.put("/api/music-library/playlist/pl-1", json={}).status_code == 422

    def test_update_rejects_multiple_operations(self, api):
        r = api.put("/api/music-library/playlist/pl-1", json={"name": "x", "track_ids": ["s-1"]})
        assert r.status_code == 422

    def test_update_502_when_navidrome_rejects(self, api, nav_client):
        nav_client.update_playlist = AsyncMock(return_value=False)
        assert api.put("/api/music-library/playlist/pl-1", json={"name": "x"}).status_code == 502

    def test_delete_success(self, api, nav_client):
        r = api.delete("/api/music-library/playlist/pl-1")
        assert r.status_code == 200
        assert r.json() == {"status": "success"}
        nav_client.delete_playlist.assert_awaited_once_with("pl-1")

    def test_delete_502_when_navidrome_rejects(self, api, nav_client):
        nav_client.delete_playlist = AsyncMock(return_value=False)
        assert api.delete("/api/music-library/playlist/pl-1").status_code == 502


class TestCoverRoute:
    def test_cover_returns_bytes_with_cache_header(self, api):
        r = api.get("/api/music-library/cover/al-1")
        assert r.status_code == 200
        assert r.content == b"IMG"
        assert r.headers["content-type"] == "image/jpeg"
        assert "max-age=31536000" in r.headers["cache-control"]

    def test_a_cover_served_on_an_unsettled_probe_is_not_cached(self, api, source):
        """The other half of that header. A probe Navidrome did not answer
        cannot tell art from a stand-in, so the image is served (fail open) but
        must not stay a year in the browser, the kiosk and Milo-Mac: once
        Navidrome is back, the same URL may well be Milō's 404."""

        class _Resp:
            status = 200
            headers = {"Content-Type": "image/jpeg"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def read(self):
                return b"IMG"

        class _Session:
            closed = False

            def get(self, url, **kwargs):
                if kwargs["params"].get("size") == PLACEHOLDER_PROBE_SIZES[0]:
                    raise aiohttp.ClientOSError(111, "Connection refused")
                return _Resp()

        real = NavidromeClient("milo-svc", "secret")
        real._session = _Session()
        source.get_navidrome_client = AsyncMock(return_value=real)

        r = api.get("/api/music-library/cover/al-1")

        assert r.status_code == 200
        assert r.content == b"IMG"
        assert r.headers["cache-control"] == "no-store"

    @staticmethod
    def _navidrome(source):
        """The real client over a Navidrome serving real art (resized: other
        bytes at every size) while ``up``, and refusing every request once it
        goes down — restarting with the backend."""
        class _Image:
            status = 200
            headers = {"Content-Type": "image/jpeg"}

            def __init__(self, data):
                self.data = data

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def read(self):
                return self.data

        class _Navidrome:
            closed = False
            up = True

            def get(self, url, **kwargs):
                if not self.up:
                    raise aiohttp.ClientOSError(111, "Connection refused")
                return _Image(f"ART-{kwargs['params'].get('size')}".encode())

        real = NavidromeClient("milo-svc", "secret")
        real._session = _Navidrome()
        source.get_navidrome_client = AsyncMock(return_value=real)
        return real._session

    @pytest.mark.parametrize("seen_before", [False, True])
    def test_milos_photo_served_while_navidrome_is_down_is_not_cached(
        self, api, source, seen_before
    ):
        """Navidrome not answering is not Navidrome having no art. An artist
        with an `artist.*` beside the music was served Milō's Deezer photo with
        the one-year header, so every client kept the wrong picture at that URL
        long after Navidrome came back — whether the probe had not run yet, or
        had already confirmed the art."""
        navidrome = self._navidrome(source)
        source.artist_images.get_cover = AsyncMock(return_value=(b"PHOTO", "image/jpeg"))
        if seen_before:
            first = api.get("/api/music-library/cover/ar-1?size=160")
            assert first.content == b"ART-160"
            assert "max-age=31536000" in first.headers["cache-control"]
        navidrome.up = False

        r = api.get("/api/music-library/cover/ar-1?size=600")

        assert r.status_code == 200
        assert r.content == b"PHOTO"
        assert r.headers["cache-control"] == "no-store"

    def test_a_cover_navidrome_did_not_answer_for_is_not_reported_missing(
        self, api, source, caplog
    ):
        """With no photo to stand in, the answer is "not ready", not "no art"."""
        self._navidrome(source).up = False

        r = api.get("/api/music-library/cover/al-1")

        assert r.status_code == 503
        assert [rec.getMessage() for rec in caplog.records if rec.levelno >= logging.ERROR] == []

    def test_cover_404_when_unavailable(self, api, nav_client):
        nav_client.get_cover_art = AsyncMock(return_value=None)
        r = api.get("/api/music-library/cover/al-1")
        assert r.status_code == 404
        # Kept by no client: the cover Milō looks for online in the background
        # may be there the next time the album is drawn.
        assert r.headers["cache-control"] == "no-store"

    def test_artist_with_no_navidrome_art_gets_milos_photo(self, api, nav_client, source):
        """Navidrome's online tier for artist art is off (it picked the wrong
        person), so an artist it has nothing local for is Milō's to resolve —
        without that fallthrough every artist would render as a placeholder."""
        nav_client.get_cover_art = AsyncMock(return_value=None)
        source.artist_images.get_cover = AsyncMock(return_value=(b"PHOTO", "image/jpeg"))

        r = api.get("/api/music-library/cover/ar-1_0")

        assert r.status_code == 200
        assert r.content == b"PHOTO"
        source.artist_images.get_cover.assert_awaited_once_with("ar-1_0")

    def test_navidromes_own_art_is_never_overridden(self, api, source):
        """The local tiers still come first: an `artist.*` file the user shipped
        beside their music wins over anything fetched online."""
        r = api.get("/api/music-library/cover/ar-1_0")

        assert r.content == b"IMG"
        source.artist_images.get_cover.assert_not_awaited()


class TestStarRoutes:
    def test_star_passes_id_and_kind(self, api, nav_client):
        r = api.post("/api/music-library/star", json={"id": "al-1", "kind": "album"})
        assert r.status_code == 200
        assert r.json() == {"status": "success"}
        nav_client.star.assert_awaited_once_with("al-1", kind="album")

    def test_star_defaults_to_song_kind(self, api, nav_client):
        api.post("/api/music-library/star", json={"id": "s-1"})
        nav_client.star.assert_awaited_once_with("s-1", kind="song")

    def test_star_rejects_empty_id(self, api):
        assert api.post("/api/music-library/star", json={"id": ""}).status_code == 422

    def test_star_502_when_navidrome_rejects(self, api, nav_client):
        nav_client.star = AsyncMock(return_value=False)
        assert api.post("/api/music-library/star", json={"id": "s-1"}).status_code == 502

    def test_unstar(self, api, nav_client):
        r = api.post("/api/music-library/unstar", json={"id": "s-1"})
        assert r.status_code == 200
        nav_client.unstar.assert_awaited_once_with("s-1", kind="song")


class TestClientUnavailable:
    def test_browse_503_when_client_missing(self, api, source):
        source.get_navidrome_client = AsyncMock(return_value=None)
        assert api.get("/api/music-library/artists").status_code == 503


class TestScanRoute:
    def test_scan_triggers_start_scan(self, api, nav_client):
        r = api.post("/api/music-library/scan")
        assert r.status_code == 200
        assert r.json() == {"status": "success"}
        nav_client.start_scan.assert_awaited_once()

    def test_a_scan_pressed_by_hand_runs_the_after_scan_step(self, api, nav_client, source):
        """The rescan button is what the owner presses when covers are missing;
        it reaches the step every other scan runs (navidrome_artwork.py), for
        the libraries it scanned."""
        api.post("/api/music-library/scan")
        source.shares.scan_accepted.assert_called_once_with(nav_client, [2])

    def test_a_refused_scan_runs_no_after_scan_step(self, api, nav_client, source):
        nav_client.start_scan = AsyncMock(return_value=ScanRequest.REFUSED)
        api.post("/api/music-library/scan")
        source.shares.scan_accepted.assert_not_called()

    def test_scan_503_when_client_missing(self, api, source):
        source.get_navidrome_client = AsyncMock(return_value=None)
        assert api.post("/api/music-library/scan").status_code == 503
        source.shares.catalog_unanswered.assert_called_once_with()

    def test_an_unanswered_scan_is_a_503_not_a_start(self, api, source, nav_client):
        """Unanswered is reported by the client itself (on_unanswered); the
        route only must not announce a scan nobody accepted."""
        nav_client.start_scan = AsyncMock(return_value=ScanRequest.UNAVAILABLE)

        assert api.post("/api/music-library/scan").status_code == 503
        source.shares.note_scan_started.assert_not_awaited()


class TestAuthRecovery:
    def test_auth_error_invalidates_client_and_503(self, api, source, nav_client):
        from backend.sources.music_library.navidrome_client import NavidromeAuthError
        nav_client.get_artist = AsyncMock(side_effect=NavidromeAuthError("bad creds"))
        r = api.get("/api/music-library/artist/ar-1")
        assert r.status_code == 503
        source.invalidate_navidrome_client.assert_awaited_once()

    def test_a_refused_credential_marks_the_catalog_down(self, api, source, nav_client):
        """The library view draws every 503 as "the catalog is starting" and
        reloads the list when the catalog comes back. This one is reported by
        nobody else — the client that could have is dropped — so without it the
        tab waited on a spinner for an edge that never came."""
        from backend.sources.music_library.navidrome_client import NavidromeAuthError
        nav_client.get_starred = AsyncMock(side_effect=NavidromeAuthError("bad creds"))

        assert api.get("/api/music-library/starred").status_code == 503
        source.shares.catalog_unanswered.assert_called_once_with()


class TestCatalogUnreachable:
    """Navidrome not answering is a 503, never a "not found" and never empty.

    It restarts with every backend restart and migrates its database before it
    listens, and a slow index can take it past the 15 s deadline. A 404 there
    was an album or an artist "not found" — logged at ERROR, so a red banner,
    and on Milo-Mac a contracted route answering "absent" — and an empty 200 was
    a Liked Songs view with every heart off until the next resync.
    """

    @pytest.fixture(autouse=True)
    def unreachable(self, nav_client):
        failure = AsyncMock(side_effect=NavidromeUnreachable("did not answer"))
        nav_client.get_album = failure
        nav_client.get_artist = failure
        nav_client.get_playlist = failure
        nav_client.get_starred = failure
        for write in ("create_playlist", "update_playlist", "set_playlist_tracks",
                      "delete_playlist", "star", "unstar"):
            setattr(nav_client, write, failure)

    @pytest.fixture(autouse=True)
    def nothing_reaches_the_banner(self, caplog, source):
        """What every case below also holds: the condition heals itself, so it
        stays under the WebSocketLogHandler's ERROR threshold, and it is not a
        credential problem, so the cached client is kept."""
        yield
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []
        source.invalidate_navidrome_client.assert_not_awaited()

    def test_album_503_when_the_catalog_does_not_answer(self, api):
        assert api.get("/api/music-library/album/al-1").status_code == 503

    def test_artist_503_when_the_catalog_does_not_answer(self, api):
        assert api.get("/api/music-library/artist/ar-1").status_code == 503

    def test_playlist_503_when_the_catalog_does_not_answer(self, api):
        assert api.get("/api/music-library/playlist/pl-1").status_code == 503

    def test_starred_503_when_the_catalog_does_not_answer(self, api):
        assert api.get("/api/music-library/starred").status_code == 503

    @pytest.mark.parametrize("call", [
        lambda api: api.post("/api/music-library/star", json={"id": "s-1"}),
        lambda api: api.post("/api/music-library/unstar", json={"id": "s-1"}),
        lambda api: api.post("/api/music-library/playlists", json={"name": "Road Trip"}),
        lambda api: api.put("/api/music-library/playlist/pl-1", json={"name": "Renamed"}),
        lambda api: api.delete("/api/music-library/playlist/pl-1"),
    ], ids=["star", "unstar", "create", "rename", "delete"])
    def test_a_write_the_catalog_did_not_answer_is_not_a_rejection(self, api, call):
        """The writes answered 502 "Navidrome rejected …" logged at ERROR — the
        banner — for the window in which the reads already said "not ready"."""
        assert call(api).status_code == 503

    def test_a_merged_album_with_a_disc_that_does_not_answer_is_not_served_short(
        self, api, nav_client
    ):
        """A two-CD release whose second member timed out opened with one disc
        and nothing said: the whole album is the read that failed."""
        nav_client.get_album = AsyncMock(side_effect=[
            {"id": "al-1", "name": "Live (CD 1)", "song": [{"id": "s-1", "albumId": "al-1"}]},
            NavidromeUnreachable("did not answer"),
        ])

        merged = build_merged_id(["al-1", "al-2"])

        assert api.get(f"/api/music-library/album/{merged}").status_code == 503


class TestAnInventoryThatDoesNotAnswer:
    """The descent routes' filter is the mounted inventory, walked page by page
    (getAlbumList2). getAlbum can answer while that walk does not — Navidrome
    indexing a large key past its 15 s deadline — and an inventory cut short,
    read as the catalog, dropped every track past the break in silence: an
    album opened with no songs, a two-CD set with one disc, on the kiosk and on
    Milo-Mac (whose album fan-out then queues nothing for it).

    The real source and the real client; only Navidrome's answers
    (``_make_request``) and the storage list are simulated.
    """

    PAGE = 500  # source.ALBUM_PAGE: a full page is what makes the walk go on

    @pytest.fixture
    def inventory(self):
        """What the getAlbumList2 walk answers: page offset -> albums, or the
        network sentinel for a page Navidrome did not answer."""
        return {0: {"_network_error": True}}

    @pytest.fixture
    def writes(self):
        return []

    @pytest.fixture
    def real_api(self, inventory, writes):
        from backend.sources.music_library.source import MusicLibrarySource

        def answer(endpoint, params):
            if endpoint == "getAlbumList2":
                page = inventory[params["offset"]]
                return page if "_network_error" in page else {"albumList2": {"album": page}}
            if endpoint == "getAlbum":
                n = params["id"].rsplit("-", 1)[-1]
                return {"album": {"id": params["id"], "name": f"Live (CD {n})", "song": [
                    {"id": f"s-{n}", "albumId": params["id"], "duration": 100},
                ]}}
            if endpoint == "getArtist":
                return {"artist": {"id": params["id"], "name": "Daft Punk", "album": [
                    {"id": "al-1", "name": "Discovery"},
                ]}}
            if endpoint == "getPlaylist":
                return {"playlist": {"id": params["id"], "entry": [
                    {"id": "s-1", "albumId": "al-1", "duration": 100},
                    {"id": "s-2", "albumId": "al-1", "duration": 100},
                ]}}
            writes.append(endpoint)
            return {}

        nav = NavidromeClient("milo-svc", "secret")

        async def make_request(endpoint, params=None):
            return answer(endpoint, params or {})

        nav._make_request = make_request
        src = MusicLibrarySource(config={}, state_machine=MagicMock())
        src._shares = MagicMock()
        src._shares.storages = AsyncMock(return_value=[
            {"kind": "share", "id": "nas-1", "library_id": 2, "mounted": True},
        ])
        src.get_navidrome_client = AsyncMock(return_value=nav)
        app = FastAPI()
        setup_music_library_routes(lambda: src)
        app.include_router(router, prefix="/api")
        return TestClient(app)

    @pytest.fixture(autouse=True)
    def nothing_reaches_the_banner(self, caplog):
        yield
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == []

    def test_a_walk_that_answers_lets_the_album_through(self, real_api, inventory):
        """The rig's control: with the inventory read, the same album opens
        whole — so a 503 below is the walk's, not the rig's."""
        inventory[0] = [{"id": "al-1", "name": "Discovery"}]

        r = real_api.get("/api/music-library/album/al-1")

        assert r.status_code == 200
        assert [song["id"] for song in r.json()["album"]["song"]] == ["s-1"]

    def test_an_album_is_not_opened_empty(self, real_api):
        assert real_api.get("/api/music-library/album/al-1").status_code == 503

    def test_a_merged_album_is_not_opened_with_one_disc(self, real_api, inventory):
        """Disc 1 sits on the inventory's first page, the page that would have
        held disc 2 did not answer."""
        inventory[0] = [{"id": "al-1", "name": "Live (CD 1)"}] + [
            {"id": f"pad-{i}", "name": f"Pad {i:04d}"} for i in range(self.PAGE - 1)
        ]
        inventory[self.PAGE] = {"_network_error": True}

        merged = build_merged_id(["al-1", "al-2"])

        assert real_api.get(f"/api/music-library/album/{merged}").status_code == 503

    def test_an_artist_is_not_opened_with_no_albums(self, real_api):
        assert real_api.get("/api/music-library/artist/ar-1").status_code == 503

    def test_a_playlist_is_not_opened_empty(self, real_api):
        assert real_api.get("/api/music-library/playlist/pl-1").status_code == 503

    def test_a_reorder_writes_nothing(self, real_api, writes):
        r = real_api.put(
            "/api/music-library/playlist/pl-1",
            json={"shown_track_ids": ["s-1", "s-2"], "track_ids": ["s-2", "s-1"]},
        )

        assert r.status_code == 503
        assert writes == []
