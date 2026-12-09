# backend/sources/music_library/navidrome_client.py
"""Async Subsonic API client for the Navidrome catalog engine.

Navidrome (milo-navidrome.service) indexes the mount root and exposes a
localhost Subsonic API. This client is the music_library source's window onto
that catalog — the analog of PodcastCatalog for the Podcast source, but the
"server" is our own localhost sidecar instead of a public REST service.

Auth is Subsonic token auth (`t = md5(password + salt)`, fresh salt per call),
using the single service account provisioned on first boot by
milo-navidrome-provision and stored in a milo-owned 0600 cred file
(NAVIDROME_CRED_FILE). Credentials never touch settings.json or WS payloads.

The surface covered: ping, scan trigger/status, the bit-perfect stream URL,
the browse calls /api/music-library/* consumes (getArtists/getArtist/getAlbum/
getAlbumList2/getSongsByGenre, getPlaylists/getPlaylist, search3), star/unstar,
getCoverArt bytes for the cover proxy, and the playlist write verbs
(createPlaylist/updatePlaylist/deletePlaylist).

**Every catalog read is scoped.** Each takes ``music_folder_ids`` — the Navidrome
libraries, i.e. the storage spaces, it may read — as a required argument sent as
a repeated ``musicFolderId``; there is no unscoped call to make. An empty list
therefore means "no library to read" and answers empty, never the whole catalog:
to Subsonic an absent ``musicFolderId`` is *everything*, so the one place that
distinction can be lost is here.
"""
import contextlib
import hashlib
import logging
import secrets
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Sequence, Tuple
from urllib.parse import urlencode

import aiohttp

from backend.config.constants import NAVIDROME_CRED_FILE, NAVIDROME_URL
from backend.shared import timing
from backend.shared.network import describe_network_error, is_network_error
from backend.sources.music_library.artist_filter import drop_placeholder_artists
from backend.sources.music_library.album_covers import album_cover_id
from backend.sources.music_library.artist_images import artist_cover_id

# The two sizes _is_placeholder asks for. Small on purpose: above an image's own
# resolution Navidrome returns the original unresized at every size, which would
# read as a placeholder. See that method for the measurement.
PLACEHOLDER_PROBE_SIZES = (32, 31)

# Subsonic protocol version we negotiate. Navidrome implements 1.16.1; token
# auth (s/t params) requires >= 1.13.0.
SUBSONIC_API_VERSION = "1.16.1"
# Client identifier sent as `c=` — surfaces in Navidrome's "players" list.
SUBSONIC_CLIENT_NAME = "milo"

# Valid `type` values for getAlbumList2. Routes validate against this before
# calling so an unknown type is a 400, not a silent empty list from Navidrome.
# `byGenre` needs `genre`; `byYear` needs `fromYear`/`toYear`.
ALBUM_LIST_TYPES = frozenset(
    {
        "random",
        "newest",
        "highest",
        "frequent",
        "recent",
        "alphabeticalByName",
        "alphabeticalByArtist",
        "starred",
        "byYear",
        "byGenre",
    }
)


class NavidromeAuthError(Exception):
    """Raised when Navidrome rejects our credentials (Subsonic error 40/41)."""


class NavidromeUnreachable(Exception):
    """Raised when Navidrome did not answer at all (refused, timed out, 502-504).

    Navidrome restarts with every backend restart and migrates its database
    before it listens: a self-healing window, which must not read as the item's
    absence — a 404 "not found" logged at ERROR, or favorites with every heart
    off — nor, for a write, as a refusal: "Navidrome rejected star" on the log
    banner and a 502, for a gesture the same call accepts seconds later. Reads
    and writes alike raise it; the routes answer 503 "not ready".
    """


class ScanRequest(Enum):
    """What became of a ``startScan``, as three outcomes that must not merge.

    ``UNAVAILABLE`` is Navidrome not answering at all — it restarts on every
    update and takes seconds to migrate its database, and the source asks for a
    scan the moment it starts. Reporting that as a refusal is what put a red
    banner, and an "there is nothing here" catalog, over a ten-second window.
    """
    STARTED = "started"
    UNAVAILABLE = "unavailable"
    REFUSED = "refused"


@dataclass(frozen=True)
class ScanStatus:
    """Navidrome's scan state, carrying the reachability answering it implies.

    ``available`` is the whole reason this is not a bare bool: a catalog that
    cannot be reached and a catalog with nothing in it look identical from every
    read here (each one fails open to an empty list), and only this says which.

    ``scanning`` is None when Navidrome did not say — unreachable, or reachable
    and answering an error. Not False: read as "idle", a failed poll is a scan
    that just ended, which drops every catalog cache built from the old index.
    """
    available: bool
    scanning: Optional[bool] = None


# The verdict when there is no client to ask at all — the cred file is not
# written yet, or an auth rejection dropped it. Exactly as unusable as a daemon
# that is down, and every catalog route answers 503 either way, so the caller
# reads it from here rather than restating it.
CATALOG_UNREACHABLE = ScanStatus(available=False)

# HTTP statuses that say "not answering" rather than "answered no": a gateway
# that could not reach the server, or a server that says it is not ready. They
# take the same sentinel as a refused connection, never the miss a 500 is.
_NOT_ANSWERING_STATUSES = frozenset({502, 503, 504})

# What _make_request answers when Navidrome did not answer at all.
_NETWORK_ERROR = {"_network_error": True}


class CoverArt(NamedTuple):
    """A cover the proxy serves. ``cacheable`` is False when the placeholder
    probe could not settle whether the image is real art, so a client must not
    keep it."""

    data: bytes
    content_type: str
    cacheable: bool


def _encode_query(query: Dict[str, Any]) -> List[Tuple[str, str]]:
    """Flatten a Subsonic param dict to aiohttp's list-of-pairs form.

    None values are dropped; a list/tuple value expands to a repeated key
    (``songId=a&songId=b``) — Subsonic's convention for the multi-valued params
    used by createPlaylist (``songId``) and updatePlaylist (``songIdToAdd``).
    """
    pairs: List[Tuple[str, str]] = []
    for key, value in query.items():
        if value is None:
            continue
        if isinstance(value, (list, tuple)):
            pairs.extend((key, str(item)) for item in value if item is not None)
        else:
            pairs.append((key, str(value)))
    return pairs


def _stamp_artist_covers(artists: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Give every artist row the cover id its photo is served by.

    Navidrome no longer supplies one. Since 0.64.0 its artwork worker resolves
    art ahead of the request and a row carries `coverArt` only once that
    succeeded — and artist art is the one tier Milō took over (see
    artist_images), so it resolves none and the field vanished from every artist
    row at once. The frontend reads `artist.coverArt`, so it stopped asking, and
    the cover route's fallback — the resolver that holds the photos — was never
    reached again. Minting the id here is what keeps the three artist producers
    below to one spelling of it.
    """
    for artist in artists:
        artist_id = artist.get("id")
        if artist_id:
            artist["coverArt"] = artist_cover_id(artist_id)
    return artists


def _stamp_album_covers(albums: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Give every album row Navidrome resolved no art for the id its cover is
    found online by (album_covers.py). A row with its own art keeps it."""
    for album in albums:
        if not album.get("coverArt") and album.get("id"):
            album["coverArt"] = album_cover_id(album["id"])
    return albums


def _stamp_song_covers(songs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The same for song rows, through their album: a song with no art of its
    own shows its album's, which is what the player and the queue draw."""
    for song in songs:
        if not song.get("coverArt") and song.get("albumId"):
            song["coverArt"] = album_cover_id(song["albumId"])
    return songs


def load_navidrome_credentials(
    cred_file: Path = NAVIDROME_CRED_FILE,
) -> Optional[Dict[str, str]]:
    """Read the first-boot-provisioned `key=value` cred file.

    Returns ``{"username": ..., "password": ...}`` or None when the file is
    absent/unreadable/incomplete (fail open — the daemon may not have finished
    provisioning yet; the caller logs and retries).
    """
    try:
        creds: Dict[str, str] = {}
        for line in cred_file.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            creds[key.strip()] = value.strip()
        if creds.get("username") and creds.get("password"):
            return {"username": creds["username"], "password": creds["password"]}
        return None
    except OSError:
        return None


class NavidromeClient:
    """Async client for Navidrome's Subsonic REST API (localhost only).

    IDs are opaque Subsonic ids (songs/albums/artists/playlists/coverArt). One
    long-lived aiohttp session; the caller owns its lifecycle via ``close()``.
    """

    def __init__(
        self,
        username: str,
        password: str,
        base_url: str = NAVIDROME_URL,
        on_unanswered: Optional[Callable[[], None]] = None,
    ):
        self.logger = logging.getLogger("source.music_library.navidrome")
        # Told of every Subsonic call Navidrome did not answer (see
        # _make_request): the scan watcher's idle poll is minutes apart, and a
        # restart it never saw would leave every screen saying "ready" — the
        # reads that fail open answering empty lists — with no edge to reload on.
        self._on_unanswered = on_unanswered
        self._username = username
        self._password = password
        self._base_url = base_url.rstrip("/")
        self._session: Optional[aiohttp.ClientSession] = None
        # cover id → does it carry real artwork? Remembered so the two probe
        # fetches in _is_placeholder are paid once per item rather than once per
        # request — and only when the probe settled it: a probe that got nothing
        # has not seen the cover, so it is asked again on the next request.
        # Dropped by invalidate_cover_memo() on a rescan, which is the
        # only event that can change either answer: every tier Navidrome serves
        # art from is now a local file — CoverArtPriority has never listed
        # `external`, and ArtistArtPriority stopped listing it once Milō took the
        # online tier over (see artist_images.py). While Navidrome still went
        # online for artists, a *placeholder* verdict could not be remembered at
        # all: it re-asked its agent on every request, so an artist unresolved
        # this minute could have a photo the next.
        self._cover_verdict: Dict[str, bool] = {}

    @classmethod
    def from_cred_file(
        cls,
        cred_file: Path = NAVIDROME_CRED_FILE,
        base_url: str = NAVIDROME_URL,
        on_unanswered: Optional[Callable[[], None]] = None,
    ) -> Optional["NavidromeClient"]:
        """Build a client from the provisioned cred file, or None if unavailable."""
        creds = load_navidrome_credentials(cred_file)
        if not creds:
            return None
        return cls(
            creds["username"], creds["password"],
            base_url=base_url, on_unanswered=on_unanswered,
        )

    async def _ensure_session(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(headers={"User-Agent": "Milo/1.0"})

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None

    # === Auth ===

    def _auth_params(self) -> Dict[str, str]:
        """Subsonic token-auth params with a fresh per-call salt."""
        salt = secrets.token_hex(8)
        token = hashlib.md5(f"{self._password}{salt}".encode("utf-8")).hexdigest()
        return {
            "u": self._username,
            "t": token,
            "s": salt,
            "v": SUBSONIC_API_VERSION,
            "c": SUBSONIC_CLIENT_NAME,
        }

    def _build_url(self, endpoint: str, params: Dict[str, Any]) -> str:
        """Full authenticated `/rest/{endpoint}` URL (used for binary endpoints
        like stream/getCoverArt that a client such as mpv fetches directly)."""
        query = {**self._auth_params(), **{k: v for k, v in params.items() if v is not None}}
        return f"{self._base_url}/rest/{endpoint}?{urlencode(query)}"

    async def _make_request(
        self,
        endpoint: str,
        params: Optional[Dict[str, Any]] = None,
        *,
        report_unanswered: bool = True,
        timed: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """GET a Subsonic JSON endpoint and unwrap the ``subsonic-response``.

        Returns the response object on ``status == "ok"``; the
        ``{"_network_error": True}`` sentinel when Navidrome did not answer — a
        transient connectivity failure, or a 502/503/504 (Navidrome still
        starting up); None on any other HTTP or API error. Raises
        NavidromeAuthError on credential rejection so the caller can re-read the
        cred file rather than silently degrade.

        Every sentinel is also reported to ``on_unanswered``, read or write,
        strict or failing open — except where ``report_unanswered`` is False:
        the scan watcher's own poll, which reports for itself.

        Every request is timed (``music_library.navidrome_request``) — except
        where ``timed`` is False: that same poll, every 3 s through a scan,
        which nobody waits on and whose lines would crowd the journal out.
        """
        response = await self._request(endpoint, params, timed=timed)
        if (
            report_unanswered
            and self._on_unanswered is not None
            and response is not None
            and response.get("_network_error")
        ):
            self._on_unanswered()
        return response

    async def _request(
        self, endpoint: str, params: Optional[Dict[str, Any]], *, timed: bool = True
    ) -> Optional[Dict[str, Any]]:
        """The one GET behind _make_request, which documents what it answers."""
        await self._ensure_session()
        query = {**self._auth_params(), "f": "json", **(params or {})}

        # Every answer timed, the unanswered ones included (THRESHOLDS_MS: to
        # measure); a credential refusal, raised, is not a duration.
        with (
            timing.timed("music_library.navidrome_request", endpoint)
            if timed else contextlib.nullcontext()
        ):
            try:
                async with self._session.get(
                    f"{self._base_url}/rest/{endpoint}",
                    params=_encode_query(query),
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status in _NOT_ANSWERING_STATUSES:
                        self.logger.info(
                            f"Navidrome did not answer yet: HTTP {resp.status} on {endpoint}"
                        )
                        return dict(_NETWORK_ERROR)
                    if resp.status != 200:
                        body = await resp.text()
                        self.logger.error(
                            f"Navidrome HTTP {resp.status} on {endpoint}: {body[:300]}"
                        )
                        return None

                    payload = await resp.json()
                    response = payload.get("subsonic-response", {})

                    if response.get("status") == "ok":
                        return response

                    error = response.get("error", {})
                    code = error.get("code")
                    message = error.get("message", "unknown")
                    # 40 = wrong credentials, 41 = token auth not supported for user.
                    if code in (40, 41):
                        raise NavidromeAuthError(f"Navidrome auth rejected: {message}")
                    self.logger.error(
                        f"Navidrome API error on {endpoint}: code={code} {message}"
                    )
                    return None

            except NavidromeAuthError:
                raise
            except Exception as exc:
                if is_network_error(exc):
                    self.logger.info(
                        f"Navidrome did not answer yet: {describe_network_error(exc)}"
                    )
                    return dict(_NETWORK_ERROR)
                self.logger.error(f"Navidrome unexpected error on {endpoint}: {exc}")
                return None

    # === Health / scan ===

    async def start_scan(self, library_ids: Sequence[int]) -> ScanRequest:
        """Scan the libraries named, saying which of the three things happened.

        Always the incremental one. It indexes what appeared, marks what it can
        no longer find and un-marks what came back — every refresh Milo needs.
        A full scan only adds a re-read of every tag, which no Milo path asks
        for; ``navidrome scan --full`` on the unit is the escape hatch if a tag
        edit ever has to be picked up without its file's mtime moving.

        Each id goes as a ``target=<id>:`` (the library's root), so Navidrome
        scans those libraries and no other — an unplugged key keeps its library
        and is never walked. A scan of every library read the absent one too,
        and Navidrome answered it with an ERROR line per scan in the log page,
        for a storage space that is simply away. Callers pass the mounted ones
        (``NavidromeLibraryService.mounted_library_ids``) and never call with
        none: an empty target list would make Navidrome scan everything.
        """
        if not library_ids:
            raise ValueError("start_scan needs at least one library id")
        response = await self._make_request(
            "startScan",
            {"fullScan": "false", "target": [f"{library_id}:" for library_id in library_ids]},
        )
        if response is None:
            return ScanRequest.REFUSED
        if response.get("_network_error"):
            return ScanRequest.UNAVAILABLE
        return ScanRequest.STARTED

    async def get_scan_status(self) -> ScanStatus:
        """Whether a scan is running — and whether Navidrome answered at all.

        Its own per-scan counts are deliberately not carried: Subsonic reports
        one global track count that does not move until a scan ends (it read
        "2419" for the 18 minutes an iPod took to index), so progress comes from
        the per-library records in ``libraries.stats()`` instead.
        """
        # Not reported: this is the scan watcher's poll, the one caller that
        # decides for itself what an unanswered catalog means.
        response = await self._make_request("getScanStatus", report_unanswered=False, timed=False)
        if response is not None and response.get("_network_error"):
            return ScanStatus(available=False)
        if response is None:
            # It answered, just not with an answer (HTTP or API error, both
            # already logged above). Reachable; scan state unknown.
            return ScanStatus(available=True)
        status = response.get("scanStatus")
        if status is None:
            # An ok envelope with nothing in it says no more than an error does.
            return ScanStatus(available=True)
        return ScanStatus(available=True, scanning=bool(status.get("scanning")))

    # === Catalog browse ===

    async def search3(
        self,
        query: str,
        music_folder_ids: List[int],
        song_count: int = 20,
        album_count: int = 20,
        artist_count: int = 20,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Fuzzy search across artists/albums/songs (Subsonic ``search3``).

        Raises NavidromeUnreachable when Navidrome did not answer: read as three
        empty lists, a search typed while it restarts said "No results" for a
        term the library holds, and the route can only answer 503 if it knows.
        """
        if not music_folder_ids:
            return {"artist": [], "album": [], "song": []}
        response = await self._make_request(
            "search3",
            {
                "query": query,
                "songCount": song_count,
                "albumCount": album_count,
                "artistCount": artist_count,
                "musicFolderId": music_folder_ids,
            },
        )
        if response and response.get("_network_error"):
            raise NavidromeUnreachable("search3")
        if not response:
            return {"artist": [], "album": [], "song": []}
        result = response.get("searchResult3", {})
        return {
            "artist": _stamp_artist_covers(
                drop_placeholder_artists(result.get("artist", []) or [])
            ),
            "album": _stamp_album_covers(result.get("album", []) or []),
            "song": _stamp_song_covers(result.get("song", []) or []),
        }

    async def get_artists(self, music_folder_ids: List[int]) -> List[Dict[str, Any]]:
        """All artists as A–Z index buckets (Subsonic ``getArtists``).

        Returns the ``artists.index`` list — ``[{"name": "A", "artist": [...]},
        ...]`` — preserving the alphabetical grouping the Artists view renders,
        minus the rows that are a credit rather than a person (artist_filter).
        """
        if not music_folder_ids:
            return []
        response = await self._make_request(
            "getArtists", {"musicFolderId": music_folder_ids}
        )
        if not response or response.get("_network_error"):
            return []
        buckets = []
        for bucket in response.get("artists", {}).get("index", []) or []:
            artists = drop_placeholder_artists(bucket.get("artist") or [])
            if not artists:
                # The A–Z rail IS the bucket list, so a letter left with nothing
                # behind it would draw a rung that scrolls to an empty row.
                continue
            bucket["artist"] = _stamp_artist_covers(artists)
            buckets.append(bucket)
        return buckets

    async def get_artist(self, artist_id: str) -> Optional[Dict[str, Any]]:
        """A single artist with its albums (Subsonic ``getArtist``).

        Takes no scope, because Subsonic offers none here: the answer spans every
        library the account can read, which is why the route post-filters its
        album list against the storage spaces that are mounted (see routes.py).

        None on an HTTP or API error, which is how an unknown id answers;
        raises NavidromeUnreachable when Navidrome did not answer at all.
        """
        response = await self._make_request("getArtist", {"id": artist_id})
        if response and response.get("_network_error"):
            raise NavidromeUnreachable("getArtist")
        if not response:
            return None
        artist = response.get("artist")
        if artist:
            _stamp_artist_covers([artist])
            _stamp_album_covers(artist.get("album") or [])
        return artist

    async def get_album(self, album_id: str) -> Optional[Dict[str, Any]]:
        """A single album with its ordered songs (Subsonic ``getAlbum``).

        None on an HTTP or API error, which is how an unknown id answers;
        raises NavidromeUnreachable when Navidrome did not answer at all.
        """
        response = await self._make_request("getAlbum", {"id": album_id})
        if response and response.get("_network_error"):
            raise NavidromeUnreachable("getAlbum")
        if not response:
            return None
        album = response.get("album")
        if album:
            _stamp_album_covers([album])
            _stamp_song_covers(album.get("song") or [])
        return album

    async def get_album_list(
        self,
        music_folder_ids: List[int],
        list_type: str = "alphabeticalByName",
        size: int = 50,
        offset: int = 0,
        genre: Optional[str] = None,
        from_year: Optional[int] = None,
        to_year: Optional[int] = None,
    ) -> Optional[List[Dict[str, Any]]]:
        """A page of albums (Subsonic ``getAlbumList2``), None if the request failed.

        ``list_type`` is one of :data:`ALBUM_LIST_TYPES`. ``genre`` is required
        for ``byGenre``; ``from_year``/``to_year`` for ``byYear``. Callers page
        with ``size``/``offset``, and the page spans the storage spaces named by
        ``music_folder_ids`` — the counts add up (155 + 43 = 198, measured).

        The one list method here that does **not** degrade to ``[]``, because
        this is the one that is paged: a short page is what ends the walk, so a
        failure read as an empty page truncates the catalog instead of failing
        it. An empty ``albumList2`` still answers ``[]`` — that is a real end.
        """
        if not music_folder_ids:
            return []
        response = await self._make_request(
            "getAlbumList2",
            {
                "type": list_type,
                "size": size,
                "offset": offset,
                "genre": genre,
                "musicFolderId": music_folder_ids,
                "fromYear": from_year,
                "toYear": to_year,
            },
        )
        if not response or response.get("_network_error"):
            return None
        return _stamp_album_covers(response.get("albumList2", {}).get("album", []) or [])

    async def get_songs_by_genre(
        self,
        genre: str,
        music_folder_ids: List[int],
        count: int = 100,
        offset: int = 0,
    ) -> Optional[List[Dict[str, Any]]]:
        """A page of the songs tagged with ``genre`` (Subsonic ``getSongsByGenre``).

        None when the request failed, like get_album_list and for the same
        reason: it is a paged call, walked until a short page ends it, so a
        failure read as an empty page would end the walk on a genre cut short
        and indistinguishable from the whole one.
        """
        if not music_folder_ids:
            return []
        response = await self._make_request(
            "getSongsByGenre",
            {
                "genre": genre,
                "count": count,
                "offset": offset,
                "musicFolderId": music_folder_ids,
            },
        )
        if not response or response.get("_network_error"):
            return None
        return _stamp_song_covers(response.get("songsByGenre", {}).get("song", []) or [])

    @staticmethod
    def _written(response: Optional[Dict[str, Any]], endpoint: str) -> bool:
        """Whether a write verb was accepted: True, False for a refusal (an HTTP
        or API error, already logged), NavidromeUnreachable when Navidrome did
        not answer at all — the one outcome that refused nothing."""
        if response is not None and response.get("_network_error"):
            raise NavidromeUnreachable(endpoint)
        return bool(response)

    # === Playlists ===

    async def get_playlists(self) -> List[Dict[str, Any]]:
        """All playlists, without their entries (Subsonic ``getPlaylists``)."""
        response = await self._make_request("getPlaylists")
        if not response or response.get("_network_error"):
            return []
        return response.get("playlists", {}).get("playlist", []) or []

    async def get_playlist(self, playlist_id: str) -> Optional[Dict[str, Any]]:
        """A single playlist with its ordered entries (Subsonic ``getPlaylist``).

        None on an HTTP or API error, which is how an unknown id answers;
        raises NavidromeUnreachable when Navidrome did not answer at all.
        """
        response = await self._make_request("getPlaylist", {"id": playlist_id})
        if response and response.get("_network_error"):
            raise NavidromeUnreachable("getPlaylist")
        if not response:
            return None
        playlist = response.get("playlist")
        if playlist:
            _stamp_song_covers(playlist.get("entry") or [])
        return playlist

    async def create_playlist(
        self, name: str, song_ids: Optional[List[str]] = None
    ) -> Optional[Dict[str, Any]]:
        """Create a playlist (Subsonic ``createPlaylist``), optionally seeded with
        an ordered set of songs. Navidrome echoes the created playlist back, which
        is returned (with its generated id); None when Navidrome refused it,
        NavidromeUnreachable when it did not answer.
        """
        response = await self._make_request(
            "createPlaylist", {"name": name, "songId": song_ids}
        )
        if not self._written(response, "createPlaylist"):
            return None
        return response.get("playlist")

    async def update_playlist(
        self,
        playlist_id: str,
        name: Optional[str] = None,
        song_ids_to_add: Optional[List[str]] = None,
    ) -> bool:
        """Rename a playlist and/or append tracks (Subsonic ``updatePlaylist``).

        This is the surgical edit path — a rename or an append that doesn't need
        the current track list. Reordering/removal go through
        :meth:`set_playlist_tracks` (which rewrites the whole ordered list).
        """
        params: Dict[str, Any] = {"playlistId": playlist_id}
        if name is not None:
            params["name"] = name
        if song_ids_to_add:
            params["songIdToAdd"] = song_ids_to_add
        response = await self._make_request("updatePlaylist", params)
        return self._written(response, "updatePlaylist")

    async def set_playlist_tracks(
        self, playlist_id: str, song_ids: List[str]
    ) -> bool:
        """Replace a playlist's entire ordered track list.

        Subsonic has no reorder verb, so ``createPlaylist`` with an existing
        ``playlistId`` is the canonical way to rewrite the order (Navidrome
        replaces the tracks and keeps the name). Used for both reordering and
        removing tracks — the caller passes the full new order (``[]`` clears it).
        """
        response = await self._make_request(
            "createPlaylist", {"playlistId": playlist_id, "songId": song_ids}
        )
        return self._written(response, "createPlaylist")

    async def delete_playlist(self, playlist_id: str) -> bool:
        """Delete a playlist (Subsonic ``deletePlaylist``)."""
        response = await self._make_request("deletePlaylist", {"id": playlist_id})
        return self._written(response, "deletePlaylist")

    # === Favorites (star) ===

    async def star(self, item_id: str, kind: str = "song") -> bool:
        """Star a song/album/artist (Subsonic ``star``). ``kind`` picks the id
        param Subsonic expects (``id``/``albumId``/``artistId``)."""
        return await self._set_star("star", item_id, kind)

    async def unstar(self, item_id: str, kind: str = "song") -> bool:
        """Remove a star set by :meth:`star` (Subsonic ``unstar``)."""
        return await self._set_star("unstar", item_id, kind)

    async def get_starred(
        self, music_folder_ids: List[int]
    ) -> Dict[str, List[Dict[str, Any]]]:
        """All starred items (Subsonic ``getStarred2``, id3 shape).

        Returns the ``starred2`` envelope normalised to
        ``{"song": [...], "album": [...], "artist": [...]}`` — the read side of
        :meth:`star`/:meth:`unstar`, so favourites can actually be enumerated
        (the browse payloads only carry a per-item ``starred`` flag). Navidrome
        does honour the scope here, unlike on getGenres/getPlaylists.

        Raises NavidromeUnreachable when Navidrome did not answer: three empty
        lists would read as "nothing is liked"."""
        if not music_folder_ids:
            return {"song": [], "album": [], "artist": []}
        response = await self._make_request(
            "getStarred2", {"musicFolderId": music_folder_ids}
        )
        if response and response.get("_network_error"):
            raise NavidromeUnreachable("getStarred2")
        if not response:
            return {"song": [], "album": [], "artist": []}
        starred = response.get("starred2", {}) or {}
        return {
            "song": _stamp_song_covers(starred.get("song", []) or []),
            "album": _stamp_album_covers(starred.get("album", []) or []),
            "artist": starred.get("artist", []) or [],
        }

    async def _set_star(self, endpoint: str, item_id: str, kind: str) -> bool:
        param = {"song": "id", "album": "albumId", "artist": "artistId"}.get(
            kind, "id"
        )
        response = await self._make_request(endpoint, {param: item_id})
        return self._written(response, endpoint)

    # === Play history ===

    async def scrobble(self, song_id: str, submission: bool = True) -> bool:
        """Register a listen (Subsonic ``scrobble``).

        This is the ONLY thing that feeds Navidrome's ``play_date``/``play_count``
        — and therefore ``getAlbumList2`` ``type=recent``/``frequent``. Fetching
        ``stream`` never counts: OpenSubsonic forbids servers from treating it as
        a play, so without this call the listening history stays empty forever.

        ``submission=False`` is the "now playing" ping (shows the track as
        currently playing, counts nothing); ``submission=True`` is the play
        itself. Subsonic's optional ``time`` is not sent — every call here is
        made as the track plays, which is what Navidrome assumes without it.
        """
        response = await self._make_request(
            "scrobble", {"id": song_id, "submission": str(submission).lower()}
        )
        return self._written(response, "scrobble")

    # === Playback / media URLs ===

    def stream_url(self, song_id: str) -> str:
        """Authenticated bit-perfect stream URL for ``song_id``.

        ``format=raw`` makes Navidrome serve the original bytes with no
        transcode (FLAC/hi-res pass untouched to CamillaDSP). mpv loads this URL
        directly, so the auth params are embedded in the query string.
        """
        return self._build_url("stream", {"id": song_id, "format": "raw"})

    def invalidate_cover_memo(self) -> None:
        """Forget which covers carry real artwork (called on a library rescan).

        A rescan is when an item can gain or lose its art, which is the one event
        that makes the memo wrong — art now comes only from files on disk, and a
        scan is what notices those. Called with every catalog cache the source
        drops (``invalidate_album_cache``), a scan the watcher saw end included.
        """
        self._cover_verdict.clear()

    async def _is_placeholder(self, cover_id: str) -> Optional[bool]:
        """True when Navidrome is standing in for artwork it does not have.

        The whole test is that **Navidrome resizes real artwork and passes its
        own placeholders through untouched**: ask for the same cover at two
        different sizes and a real image answers twice with different bytes,
        while a placeholder answers twice with the same ones. Nothing is
        hardcoded, nothing has to be learned, and it holds for whatever
        placeholder the running Navidrome version ships — for artists, which get
        a different image from albums, as much as for albums.

        The two sizes are small on purpose. Asked for more pixels than an image
        actually has, Navidrome returns the original unresized — at *both* sizes,
        which reads as a placeholder. Probing at 32/31 keeps that failure below
        any real cover: art smaller than 32 px is not art. Measured across a
        262-cover library, artists and albums together: 11 placeholders, 251 real
        covers, no disagreement either way.

        None when a probe cannot be fetched: nothing was seen, so nothing is
        decided — the caller serves what it gets (a transient Navidrome error
        hides nothing) without remembering it.
        """
        try:
            first = await self._fetch_cover_bytes(cover_id, PLACEHOLDER_PROBE_SIZES[0])
            if first is None:
                return None
            second = await self._fetch_cover_bytes(cover_id, PLACEHOLDER_PROBE_SIZES[1])
        except NavidromeUnreachable:
            return None
        if second is None:
            return None
        return first[0] == second[0]

    async def _fetch_cover_bytes(
        self, cover_id: str, size: Optional[int]
    ) -> Optional[Tuple[bytes, str]]:
        """Raw getCoverArt fetch → ``(bytes, content_type)`` or None on a miss.

        A miss is a non-200 or a non-image body (Subsonic's XML/JSON error for an
        unknown/stale id), reported as None: the cover the caller asked for 404s,
        and a placeholder probe that gets None settles nothing (see
        :meth:`_is_placeholder`). Navidrome not answering at all raises
        NavidromeUnreachable instead, because it says nothing about the art.
        """
        await self._ensure_session()
        query = {**self._auth_params(), "id": cover_id, "size": size}
        try:
            async with self._session.get(
                f"{self._base_url}/rest/getCoverArt",
                params={k: v for k, v in query.items() if v is not None},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status != 200:
                    # Unusual (Navidrome itself erroring) but still a "no cover"
                    # outcome the frontend handles — a warning, not an error.
                    self.logger.warning(
                        f"Navidrome getCoverArt HTTP {resp.status} for {cover_id}"
                    )
                    return None
                content_type = resp.headers.get("Content-Type", "image/jpeg")
                if not content_type.startswith("image/"):
                    self.logger.info(
                        f"Navidrome has no cover for {cover_id} ({content_type})"
                    )
                    return None
                data = await resp.read()
        except Exception as exc:
            if is_network_error(exc):
                self.logger.info(
                    f"Navidrome did not answer for cover art {cover_id}: "
                    f"{describe_network_error(exc)}"
                )
                raise NavidromeUnreachable("getCoverArt") from exc
            self.logger.error(f"Navidrome getCoverArt error for {cover_id}: {exc}")
            return None
        return data, content_type

    async def get_cover_art(
        self, cover_id: str, size: Optional[int] = None
    ) -> Optional[CoverArt]:
        """Fetch cover-art bytes + content-type for the /api/music-library/cover
        proxy (the frontend never reaches Navidrome directly).

        Returns a :class:`CoverArt` on success, None on miss. A miss is
        either a Subsonic error body (unknown id) or one of Navidrome's stand-in
        images — both reported as None so the route 404s and the frontend shows
        Milō's own placeholder instead of a foreign asset. Which is not cosmetic:
        Navidrome answers 200 with a picture for an artist it could not resolve,
        so without this every such artist would look like it had a photo.

        Both settled verdicts are remembered (``_cover_verdict``), which is what
        keeps the two probe fetches to once per item instead of once per request
        — and the stand-in verdict is the one that matters most now, because it
        is the answer for nearly every artist: Navidrome no longer looks for
        artist art anywhere but on disk, so an artist with no ``artist.*`` file
        beside the music is a stand-in on every request until a rescan. A probe
        that settled nothing is neither remembered nor trusted: the image is
        served with ``cacheable=False``, so no client keeps what may turn out to
        be a stand-in, and the next request probes again.

        Raises NavidromeUnreachable when Navidrome did not answer the fetch
        itself: that is neither a cover nor a miss, and read as a miss it put
        Milō's own artist photo in every client for a year over an artist whose
        ``artist.*`` Navidrome serves once it is back.
        """
        real = self._cover_verdict.get(cover_id)
        if real is None:
            placeholder = await self._is_placeholder(cover_id)
            if placeholder is None:
                fetched = await self._fetch_cover_bytes(cover_id, size)
                return None if fetched is None else CoverArt(*fetched, cacheable=False)
            real = not placeholder
            self._cover_verdict[cover_id] = real
        if not real:
            self.logger.debug(
                "Cover %s is one of Navidrome's stand-ins — reporting as missing",
                cover_id,
            )
            return None

        fetched = await self._fetch_cover_bytes(cover_id, size)
        return None if fetched is None else CoverArt(*fetched, cacheable=True)
