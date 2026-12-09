# backend/sources/music_library/routes.py
"""FastAPI routes for the Music Library source (Family C).

REST surface for the indexed catalog served by the Navidrome sidecar:
- Browse   — artists (A–Z index), a single artist/album, album lists, genres.
- Search   — fuzzy search3 across artists/albums/songs.
- Genres   — the genre list plus songs-by-genre (a play context).
- Playlists — list, a single playlist with its entries, which playlists already
             hold a given set of songs, and create/rename/add-tracks/reorder/
             remove/delete (Subsonic create/update/delete).
- Cover    — a localhost-only proxy for Navidrome getCoverArt bytes, so the
             frontend never talks to Navidrome (or sees its credentials) directly.
- Favorites — star/unstar a song/album/artist.
- Scan     — trigger a rescan on demand.
- Queue    — the whole play queue, which the state carries only a window of.
- Shares   — CRUD for SMB/NFS network shares: add/edit/remove a share,
             which persists its non-secret config, (re)mounts it read-only under
             /media/milo through milo-mount, and rescans. Credentials are write-
             only — the password is handed to milo-mount and never read back.
- Storages — the storage spaces music can come from (shares + known USB keys)
             with the library id that scopes a browse call to one of them, their
             track/album counts, and a live ``mounted`` flag; plus renaming and
             forgetting a USB key.

Every browse route takes an optional ``library_id``: it is the Navidrome library
of one storage space (see libraries.py). Omitting it browses **every storage
space that is mounted**, not the whole catalog — an unplugged key keeps its index
on purpose, and Navidrome serves its files as HTTP 200 with a JSON error body, so
nothing downstream can tell the difference at play time. The scope is resolved
once per request by ``source.browse_scope`` and the three descent routes, which
Subsonic gives no scope at all, post-filter against ``source.mounted_album_ids``.

There is **no scan-status route**: the scan flag rides the ``/storages`` payload
and the ``source/storages_changed`` push, so one backend watcher observes
Navidrome for the whole appliance instead of every browser polling for itself.
A second endpoint reporting Navidrome's own global counter is what showed a
frozen "2419 tracks indexed…" for the 18 minutes it took to index an iPod.

Playback (play_context/transport) is NOT here — it goes through the generic
`/api/audio/control/{source}` path and lands in source.py. All catalog
reads go through the source's shared NavidromeClient; a missing cred file (daemon
not provisioned yet) surfaces as 503 on browse routes.
"""
import asyncio
import logging
from collections import Counter
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from backend.api.route_helpers import CONTRACTED, api_error_handler
from backend.api.responses import image_responses
from backend.api.source_dependency import make_source_dependency
from backend.sources.music_library.artist_filter import is_placeholder_artist
from backend.sources.music_library.browse import browse_share
from backend.sources.music_library.disc_merge import (
    expand_merged_album,
    is_merged_id,
    merge_albums,
    parse_merged_id,
)
from backend.sources.music_library.discovery import discover_servers
from backend.sources.music_library.models import (
    AlbumResponse,
    AlbumsResponse,
    ArtistResponse,
    CreatePlaylistRequest,
    QueueResponse,
    SearchResponse,
    ShareBrowseRequest,
    ShareRequest,
    StarRequest,
    UpdatePlaylistRequest,
    UsbNameRequest,
)
from backend.sources.music_library.navidrome_client import (
    ALBUM_LIST_TYPES,
    NavidromeAuthError,
    NavidromeClient,
    NavidromeUnreachable,
    ScanRequest,
)
from backend.sources.music_library.shares import ShareLoginNeedsPassword
from backend.sources.music_library.source import ALBUM_PAGE, MusicLibrarySource

logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/music-library",
    tags=["music-library"],
    responses={404: {"description": "Not found"}},
)

set_source_provider, get_source = make_source_dependency("Music Library")

# Every browse route shares this one: the Navidrome library id of a storage
# space, from GET /storages. Omitted = every storage space that is mounted.
LIBRARY_ID_DESC = "Scope to one storage space (Navidrome library id)"


def _is_playable(entry: Dict[str, Any], album_ids: set) -> bool:
    """Whether a mounted storage space serves this album or playlist entry —
    the one rule the filtered reads show by and a playlist edit is checked by."""
    return entry.get("albumId") in album_ids


def _keep_playable(item: Dict[str, Any], key: str, album_ids: set) -> None:
    """Drop an album's or playlist's entries that no storage space can serve.

    In place, and the two header fields that describe those entries are retallied
    with them: left at their catalog values, ``songCount`` and ``duration`` would
    announce tracks the page no longer lists (AlbumView reads both, and
    ``GET /playlists`` counts its rows by the same rule). Every entry
    carries its own ``albumId``, so a merged multi-disc set spanning a mounted
    and an absent space keeps exactly the discs that play.
    """
    kept = [entry for entry in item.get(key) or [] if _is_playable(entry, album_ids)]
    item[key] = kept
    _tally(item, kept)


def _tally(item: Dict[str, Any], entries: List[Dict[str, Any]]) -> None:
    """Set an item's ``songCount`` and ``duration`` to those of ``entries``."""
    item["songCount"] = len(entries)
    item["duration"] = sum(int(entry.get("duration") or 0) for entry in entries)


def _reordered(
    entries: List[Dict[str, Any]],
    shown_ids: List[str],
    track_ids: List[str],
    album_ids: set,
) -> Optional[List[str]]:
    """A raw playlist's ids once the entries ``GET /playlist/{id}`` shows, which
    the caller saw as ``shown_ids``, are put in ``track_ids``'s order — a reorder,
    or a removal where some are left out.

    The shown entries ``track_ids`` leaves out are dropped and the ranks of the
    others are filled in its order; an entry no mounted space serves keeps its
    place among them. Written as sent, the list deleted those entries from
    Navidrome, which keeps an unplugged key's index on purpose.

    None when the shown entries are no longer ``shown_ids`` — a storage space was
    plugged or unplugged, a catalog read came back short, another edit landed —
    or when ``track_ids`` is not drawn from them: an entry left out could then be
    one the caller never saw, and an entry named could have no rank to fill.
    """
    shown = [entry["id"] for entry in entries if _is_playable(entry, album_ids)]
    if shown != shown_ids or Counter(track_ids) - Counter(shown):
        return None
    dropped = Counter(shown) - Counter(track_ids)
    order = iter(track_ids)
    kept = []
    for entry in entries:
        if not _is_playable(entry, album_ids):
            kept.append(entry["id"])
        elif dropped[entry["id"]]:
            dropped[entry["id"]] -= 1
        else:
            kept.append(next(order))
    return kept


def _without(entries: List[Dict[str, Any]], song_ids: List[str]) -> List[str]:
    """A raw playlist's ids with every occurrence of ``song_ids`` taken out,
    whichever storage space holds them, mounted or not."""
    removed = set(song_ids)
    return [entry["id"] for entry in entries if entry["id"] not in removed]


def newest_first(albums: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """An artist's albums from the latest year to the earliest, as Spotify
    lists a discography. getArtist answers them oldest first, mostly — not
    always (an album placed after a later one was measured) — so the order is
    set here. Within a year the catalog's order is kept; an album with no year
    goes last."""
    return sorted(albums, key=lambda album: -(album.get("year") or 0))


def setup_music_library_routes(source_provider) -> APIRouter:
    """Configure routes with source provider."""
    set_source_provider(source_provider)
    return router


async def _require_client(source: MusicLibrarySource) -> NavidromeClient:
    """Return the source's Navidrome client, or 503 if it isn't ready yet.

    None means the cred file is still absent (Navidrome hasn't finished first-boot
    provisioning) — a transient, self-healing condition, hence 503 not 500.
    """
    client = await source.get_navidrome_client()
    if client is None:
        logger.error("Navidrome client unavailable (cred file missing)")
        source.shares.catalog_unanswered()
        raise HTTPException(status_code=503, detail="Music library catalog not ready")
    return client


@asynccontextmanager
async def _catalog_errors(context: str, source: MusicLibrarySource):
    """Error wrapper for catalog routes (api_error_handler + auth recovery).

    HTTPException passes through (404/503). NavidromeAuthError drops the cached
    client so the next request rebuilds it from a possibly-rotated cred file, and
    reports 503 (transient) rather than 500. NavidromeUnreachable — Navidrome
    restarting, or past its deadline, on a read or a write alike — is a 503 too,
    logged at warning with the client kept: it heals itself and is no credential
    fault, and above all no refusal. Anything else is logged and 500.

    The 503s that mean "the catalog is not there" are followed by a catalog
    edge — down, then up once it answers — which is what the library view
    reloads a failed list on: a call Navidrome did not answer is reported by the
    client itself (``on_unanswered``), and a refused credential here, since the
    client that would have reported it is dropped. A page Navidrome answered
    with an error (the strict album walk) or a cover past its deadline is a 503
    with no edge: the catalog did not go anywhere.
    """
    try:
        yield
    except HTTPException:
        raise
    except NavidromeAuthError as exc:
        await source.invalidate_navidrome_client()
        logger.error(f"{context}: {exc}")
        source.shares.catalog_unanswered()
        raise HTTPException(status_code=503, detail="Music library catalog auth failed")
    except NavidromeUnreachable as exc:
        logger.warning(f"{context}: Navidrome did not answer {exc}")
        raise HTTPException(status_code=503, detail="Music library catalog not ready")
    except Exception as exc:
        logger.error(f"{context}: {exc}")
        raise HTTPException(status_code=500, detail=str(exc))


# === Browse ===

@router.get("/artists")
async def get_artists(
    source: MusicLibrarySource = Depends(get_source),
    library_id: Optional[int] = Query(None, description=LIBRARY_ID_DESC),
) -> Dict[str, Any]:
    """All artists as A–Z index buckets (Subsonic getArtists)."""
    async with _catalog_errors("Error listing artists", source):
        await _require_client(source)
        scope = await source.browse_scope(library_id)
        return {"index": await source.get_artist_index(scope)}


@router.get("/artist/{artist_id}", response_model=ArtistResponse, openapi_extra=CONTRACTED)
async def get_artist(
    artist_id: str,
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """A single artist with its albums (Subsonic getArtist), newest first.

    The album list is collapsed for multi-disc sets (see disc_merge) — the artist
    page shows a split "… CD 1/CD 2" release as one album — and holds only the
    albums a mounted storage space can serve: getArtist answers across every
    library, which is how a correctly-scoped artist list still led to 2902
    unplayable tracks (62 of 108 artists, measured).

    An artist left with nothing renders an empty page rather than a 404: the id
    is legitimately held by a tab opened before the key was pulled, and a 404
    there reads as "this artist never existed".

    A compilation credit is the one case where that reading is the right one, so
    it is the one 404 here that is deliberate. The listings already leave those
    rows out (artist_filter), which is what makes this unreachable from the UI
    today — and is exactly why it is worth stating here rather than there: a
    later link to an artist, from a track row or a "more from", would otherwise
    reopen a page for "Various Artists" with nothing to notice it by.
    """
    async with _catalog_errors("Error getting artist", source):
        client = await _require_client(source)
        artist = await client.get_artist(artist_id)
        if artist is None:
            logger.error("Artist not found: %s", artist_id)
            raise HTTPException(status_code=404, detail="Artist not found")
        if is_placeholder_artist(artist):
            # Expected, not a fault: nothing offers this id, so reaching it is a
            # caller asking for a credit by hand. Kept below ERROR so it never
            # reaches the WebSocketLogHandler banner.
            logger.debug("Not a browsable artist: %s", artist.get("name"))
            raise HTTPException(status_code=404, detail="Artist not found")
        album_ids = await source.mounted_album_ids()
        artist["album"] = newest_first(merge_albums(
            [album for album in artist.get("album") or [] if album.get("id") in album_ids]
        ))
        return {"artist": artist}


@router.get("/album/{album_id}", response_model=AlbumResponse, openapi_extra=CONTRACTED)
async def get_album(
    album_id: str,
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """A single album with its ordered songs (Subsonic getAlbum).

    A synthetic ``mdisc:`` id (a merged multi-disc release) is expanded into one
    album with the members' tracks concatenated and disc-tagged; a plain id is a
    straight getAlbum. Songs a mounted storage space cannot serve are dropped,
    for the same reason as on the artist page.
    """
    async with _catalog_errors("Error getting album", source):
        client = await _require_client(source)
        if is_merged_id(album_id):
            album = await expand_merged_album(client.get_album, album_id)
        else:
            album = await client.get_album(album_id)
        if album is None:
            logger.error("Album not found: %s", album_id)
            raise HTTPException(status_code=404, detail="Album not found")
        _keep_playable(album, "song", await source.mounted_album_ids())
        return {"album": album}


@router.get("/albums", response_model=AlbumsResponse, openapi_extra=CONTRACTED)
async def get_albums(
    source: MusicLibrarySource = Depends(get_source),
    type: str = Query("newest", description="getAlbumList2 type"),
    size: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    genre: Optional[str] = Query(None, description="Required for type=byGenre"),
    from_year: Optional[int] = Query(None, description="Required for type=byYear"),
    to_year: Optional[int] = Query(None, description="Required for type=byYear"),
    library_id: Optional[int] = Query(None, description=LIBRARY_ID_DESC),
) -> Dict[str, Any]:
    """A page of albums (Subsonic getAlbumList2). See ALBUM_LIST_TYPES.

    Multi-disc sets are collapsed (see disc_merge). For the alphabetical grid
    (the only paged browse) the merge runs over the *whole* catalog — cached on
    the source — so a disc pair is never split across a page boundary; other
    list types merge within the returned page.

    ``byGenre`` is the genre page's Albums tab, which draws the whole genre: it
    is answered whole, every Navidrome page read until a short one and merged
    once, so ``size`` and ``offset`` do not apply. One page was a genre cut at
    500 with nothing said, beside a Songs tab that lists all of it; and merged
    page by page, a box set across the boundary was two rows.
    """
    async with _catalog_errors("Error listing albums", source):
        if type not in ALBUM_LIST_TYPES:
            logger.error("Invalid album list type: %s", type)
            raise HTTPException(status_code=400, detail=f"Invalid album list type: {type}")
        client = await _require_client(source)
        scope = await source.browse_scope(library_id)
        if type == "alphabeticalByName" and genre is None:
            merged = await source.get_merged_albums(scope)
            return {"albums": merged[offset:offset + size]}
        if type == "byGenre":
            return {"albums": merge_albums(await _whole_genre(client, scope, genre))}
        albums = await client.get_album_list(
            scope,
            list_type=type,
            size=size,
            offset=offset,
            genre=genre,
            from_year=from_year,
            to_year=to_year,
        )
        if albums is None:
            logger.warning("Navidrome did not answer the %s album list", type)
            raise HTTPException(
                status_code=503, detail="Music library catalog not ready"
            )
        return {"albums": merge_albums(albums)}


async def _whole_genre(
    client: NavidromeClient, scope: List[int], genre: Optional[str]
) -> List[Dict[str, Any]]:
    """Every album of a genre, unmerged: getAlbumList2 ``byGenre`` page after
    page until a short one.

    A page that failed (unanswered or refused) is a 503, never the end of the
    genre. A
    full page holding only albums already read is an offset lost on the way,
    which would answer the same page forever: a 503 too.
    """
    albums: List[Dict[str, Any]] = []
    seen: set = set()
    while True:
        page = await client.get_album_list(
            scope,
            list_type="byGenre",
            size=ALBUM_PAGE,
            offset=len(albums),
            genre=genre,
        )
        if page is None:
            logger.warning("A page of genre %s failed (unanswered or refused)", genre)
            raise HTTPException(
                status_code=503, detail="Music library catalog not ready"
            )
        albums.extend(page)
        if len(page) < ALBUM_PAGE:
            return albums
        ids = {album.get("id") for album in page}
        if ids <= seen:
            logger.warning("Navidrome answered genre %s's page again", genre)
            raise HTTPException(
                status_code=503, detail="Music library catalog not ready"
            )
        seen |= ids


# === Search ===

@router.get("/search", response_model=SearchResponse, openapi_extra=CONTRACTED)
async def search(
    source: MusicLibrarySource = Depends(get_source),
    query: str = Query("", description="Search term"),
    song_count: int = Query(20, ge=0, le=100),
    album_count: int = Query(20, ge=0, le=100),
    artist_count: int = Query(20, ge=0, le=100),
    library_id: Optional[int] = Query(None, description=LIBRARY_ID_DESC),
) -> Dict[str, Any]:
    """Fuzzy search across artists/albums/songs (Subsonic search3).

    The artist rows get their albumCount rewritten from the scope's artist index
    (see source.get_artist_index): search3 scopes the rows it returns but not
    that counter, so left as-is an artist row advertises albums held by an
    unplugged storage space — the very albums the list below it, and the artist
    page behind it, both correctly withhold.
    """
    async with _catalog_errors("Error searching library", source):
        if not query.strip():
            return {"artists": [], "albums": [], "songs": []}
        client = await _require_client(source)
        scope = await source.browse_scope(library_id)
        result = await client.search3(
            query,
            scope,
            song_count=song_count,
            album_count=album_count,
            artist_count=artist_count,
        )
        artists = result["artist"]
        if artists:
            counts = {
                artist["id"]: artist["albumCount"]
                for bucket in await source.get_artist_index(scope)
                for artist in bucket.get("artist") or []
            }
            for artist in artists:
                artist["albumCount"] = counts.get(artist["id"], 0)
        return {
            "artists": artists,
            "albums": merge_albums(result["album"]),
            "songs": result["song"],
        }


# === Genres ===

@router.get("/genres")
async def get_genres(
    source: MusicLibrarySource = Depends(get_source),
    library_id: Optional[int] = Query(None, description=LIBRARY_ID_DESC),
) -> Dict[str, Any]:
    """All genres with song/album counts, in the getGenres shape.

    getGenres itself is never called: it ignores musicFolderId and answers with
    the whole catalog, so every genre list here — scoped or default — is derived
    from the scope's own album catalog (see source.genres_in_scope). The client
    is still required, so a catalog that isn't ready says 503 instead of
    answering "no genres".
    """
    async with _catalog_errors("Error listing genres", source):
        await _require_client(source)
        scope = await source.browse_scope(library_id)
        return {"genres": await source.genres_in_scope(scope)}


@router.get("/genre-songs")
async def get_genre_songs(
    source: MusicLibrarySource = Depends(get_source),
    genre: str = Query(..., min_length=1, description="Genre name"),
    count: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    library_id: Optional[int] = Query(None, description=LIBRARY_ID_DESC),
) -> Dict[str, Any]:
    """A page of the songs tagged with a genre (Subsonic getSongsByGenre) — a
    play context.

    Paged, at most 500 a page as Subsonic caps it: the genre page walks the
    offsets until a short page, so it lists, counts and plays the whole genre.
    A page Navidrome did not answer is a 503, never an empty page — that would
    end the walk on a genre cut short.

    Genre is a query param (not a path segment) because genre names carry
    slashes and spaces (e.g. "Folk/Rock").
    """
    async with _catalog_errors("Error getting genre songs", source):
        client = await _require_client(source)
        songs = await client.get_songs_by_genre(
            genre, await source.browse_scope(library_id), count=count, offset=offset
        )
        if songs is None:
            logger.warning("Navidrome gave no songs page for genre %s", genre)
            raise HTTPException(
                status_code=503, detail="Music library catalog not ready"
            )
        return {"songs": songs}


# === Playlists ===

@router.get("/playlists")
async def get_playlists(
    source: MusicLibrarySource = Depends(get_source),
    library_id: Optional[int] = Query(None, description=LIBRARY_ID_DESC),
) -> Dict[str, Any]:
    """All playlists, without their entries (Subsonic getPlaylists).

    Navidrome keeps playlists catalog-wide and ignores musicFolderId here, so
    membership is decided by the source (see source.playlists_in_scope), not by a
    Subsonic param — for the default scope exactly as for a named storage space.

    ``songCount`` and ``duration`` are those of ``GET /playlist/{id}``: the
    entries a mounted storage space serves (``_is_playable``). Navidrome's own
    count takes in a key that is away, so a playlist straddling a NAS and an
    unplugged key read "20 tracks" in the list and 12 on its page. Subsonic has
    no count by storage, so every playlist holding entries is read — once per
    change of the playlist (``source.playlist_entries``, keyed on Navidrome's
    ``changed``), a few at a time, and not again after the placement just read
    it.

    The recount never costs the list. A playlist whose read failed — Navidrome
    did not answer, or answered with an error, whether the placement or the
    count read it — keeps Navidrome's counts (and, unrecorded, is shown in every
    scope for this load), and so does every row when the inventory of mounted
    albums stopped short (a page of a first index past its deadline): a row with
    Navidrome's count beats a tab on its Retry. One deleted between the list and
    its read stays listed too, and its page answers 404.
    """
    async with _catalog_errors("Error listing playlists", source):
        client = await _require_client(source)
        unread: set = set()
        playlists = await source.playlists_in_scope(
            await client.get_playlists(), library_id, unread=unread
        )
        # A playlist the placement could not read is not asked again here.
        filled = [
            playlist for playlist in playlists
            if playlist.get("songCount") and playlist["id"] not in unread
        ]
        if filled:
            try:
                album_ids = await source.mounted_album_ids()
            except NavidromeUnreachable as exc:
                logger.warning("Playlist counts left as Navidrome counts them: %s", exc)
                return {"playlists": playlists}
            reads = await asyncio.gather(
                *(
                    source.playlist_entries(playlist["id"], playlist.get("changed"))
                    for playlist in filled
                ),
                return_exceptions=True,
            )
            for playlist, entries in zip(filled, reads):
                if isinstance(entries, list):
                    _tally(playlist, [e for e in entries if _is_playable(e, album_ids)])
                elif entries is None or isinstance(entries, NavidromeUnreachable):
                    unread.add(playlist["id"])
                else:
                    raise entries
        if unread:
            logger.warning(
                "Playlists left at Navidrome's count, their read failed: %s",
                ", ".join(sorted(unread)),
            )
        return {"playlists": playlists}


@router.get("/playlists/containing")
async def get_playlists_containing(
    source: MusicLibrarySource = Depends(get_source),
    song_id: List[str] = Query(..., description="Song ids that must ALL be present"),
    library_id: Optional[int] = Query(None, description=LIBRARY_ID_DESC),
) -> Dict[str, Any]:
    """The in-scope playlists that already hold **every** one of these songs.

    Answers the "add to playlist" picker's one question in one request. Subsonic
    has no membership query — ``getPlaylists`` carries counts, not entries — so
    the fan-out is unavoidable; what matters is where it happens. Done from the
    browser it was one request per playlist, each re-resolving the storage scope
    (``storages()``, five JSON reads) and each shipping a full entry payload over
    the LAN to compute one boolean. Here the scope is resolved **once**, by
    ``playlists_in_scope``, and only the ids the caller asked about cross the wire.

    Entries are read raw, without ``_keep_playable``: the question is whether the
    playlist *contains* the song, which is what a second add would duplicate,
    and that is true whether or not its storage space is mounted right now. The
    filter would answer "absent" for a track on an unplugged key and hand the
    user a button that silently re-adds it.
    """
    async with _catalog_errors("Error resolving playlist membership", source):
        client = await _require_client(source)
        # get_playlists() first, so the shared aiohttp session exists before the
        # fan-out rather than being raced into being by it.
        playlists = await source.playlists_in_scope(
            await client.get_playlists(), library_id
        )
        wanted = set(song_id)
        entries = await asyncio.gather(
            *(client.get_playlist(playlist["id"]) for playlist in playlists)
        )
        return {
            "playlist_ids": [
                playlist["id"]
                for playlist, detail in zip(playlists, entries)
                if wanted <= {
                    entry.get("id") for entry in (detail or {}).get("entry") or []
                }
            ]
        }


@router.get("/playlist/{playlist_id}")
async def get_playlist(
    playlist_id: str,
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """A single playlist with its ordered entries (Subsonic getPlaylist).

    A playlist can mix storage spaces, so the entries no mounted space can serve
    are dropped in silence — the alternative is a queue that skips tracks with
    nothing said about why.
    """
    async with _catalog_errors("Error getting playlist", source):
        client = await _require_client(source)
        playlist = await client.get_playlist(playlist_id)
        if playlist is None:
            logger.error("Playlist not found: %s", playlist_id)
            raise HTTPException(status_code=404, detail="Playlist not found")
        _keep_playable(playlist, "entry", await source.mounted_album_ids())
        return {"playlist": playlist}


@router.post("/playlists")
async def create_playlist(
    request: CreatePlaylistRequest,
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """Create a playlist (Subsonic createPlaylist), optionally seeded with songs.

    Returns the created playlist (with its generated id) so the caller can open it.
    ``library_id`` ties it to the storage space it was created in — the only way
    an empty playlist can be placed, since it has no track to be judged by.
    """
    async with _catalog_errors("Error creating playlist", source):
        client = await _require_client(source)
        playlist = await client.create_playlist(request.name, song_ids=request.song_ids)
        if playlist is None:
            logger.error("Navidrome rejected playlist creation: %s", request.name)
            raise HTTPException(status_code=502, detail="Navidrome rejected playlist creation")
        if request.library_id is not None and playlist.get("id"):
            await source.shares.record_playlist_storage(
                playlist["id"], request.library_id
            )
        return {"status": "success", "playlist": playlist}


async def _raw_playlist(client: NavidromeClient, playlist_id: str) -> Dict[str, Any]:
    """The playlist as Navidrome stores it, every storage space's entries
    included — what an edit is computed against. Never passed to
    ``_keep_playable``, which filters in place."""
    playlist = await client.get_playlist(playlist_id)
    if playlist is None:
        logger.error("Playlist %s could not be read, edit not written", playlist_id)
        raise HTTPException(status_code=502, detail="Playlist could not be read")
    return playlist


@router.put("/playlist/{playlist_id}")
async def update_playlist(
    playlist_id: str,
    request: UpdatePlaylistRequest,
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """Edit a playlist (Subsonic update/create): rename, append tracks, reorder or
    remove the shown entries, or remove songs. The request carries exactly one of
    those operations (enforced by the model).

    Subsonic can only replace a playlist's list whole, so a reorder or a removal
    is computed here against the playlist as Navidrome stores it — never against
    the filtered read the caller saw, which leaves out every entry an unplugged
    key holds. A read that fails writes nothing, and so does a reorder whose
    shown entries moved since the caller read them (409: the view reloads).
    """
    async with _catalog_errors("Error updating playlist", source):
        client = await _require_client(source)
        if request.name is not None:
            ok = await client.update_playlist(playlist_id, name=request.name)
        elif request.song_ids_to_add is not None:
            ok = await client.update_playlist(
                playlist_id, song_ids_to_add=request.song_ids_to_add
            )
        else:
            entries = (await _raw_playlist(client, playlist_id)).get("entry") or []
            if request.remove_song_ids is not None:
                song_ids = _without(entries, request.remove_song_ids)
            else:
                song_ids = _reordered(
                    entries,
                    request.shown_track_ids,
                    request.track_ids,
                    await source.mounted_album_ids(),
                )
                if song_ids is None:
                    logger.error(
                        "Playlist %s changed since it was read, edit not written",
                        playlist_id,
                    )
                    raise HTTPException(
                        status_code=409, detail="Playlist changed since it was read"
                    )
            if song_ids == [entry["id"] for entry in entries]:
                return {"status": "success"}
            ok = await client.set_playlist_tracks(playlist_id, song_ids)
        if not ok:
            logger.error("Navidrome rejected playlist update: %s", playlist_id)
            raise HTTPException(status_code=502, detail="Navidrome rejected playlist update")
        # Its first track may have moved to another storage space, which is what
        # an unrecorded playlist is placed by.
        source.forget_playlist_placement(playlist_id)
        return {"status": "success"}


@router.delete("/playlist/{playlist_id}")
async def delete_playlist(
    playlist_id: str,
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """Delete a playlist (Subsonic deletePlaylist)."""
    async with _catalog_errors("Error deleting playlist", source):
        client = await _require_client(source)
        if not await client.delete_playlist(playlist_id):
            logger.error("Navidrome rejected playlist deletion: %s", playlist_id)
            raise HTTPException(status_code=502, detail="Navidrome rejected playlist deletion")
        await source.shares.forget_playlist(playlist_id)
        source.forget_playlist_placement(playlist_id)
        return {"status": "success"}


# === Cover art proxy ===

@router.get(
    "/cover/{cover_id}", response_class=Response, responses=image_responses("image/*"),
    openapi_extra=CONTRACTED,
)
async def get_cover(
    cover_id: str,
    source: MusicLibrarySource = Depends(get_source),
    size: Optional[int] = Query(None, ge=1, le=2000, description="Square px"),
) -> Response:
    """Proxy Navidrome getCoverArt bytes so the frontend stays on /api/*.

    Cached hard (1 year) — Navidrome cover ids are stable per album, and the
    frontend cache-busts by requesting a new id when art changes. Except for an
    image served while Navidrome could not say whether it is real art
    (``CoverArt.cacheable``): that one is ``no-store``, because once Navidrome
    answers again the same URL may turn out to be a stand-in — a 404, or Milō's
    own artist photo. The same holds the other way round for Milō's photo served
    while Navidrome did not answer at all: it may hold the artist's own
    ``artist.*``, so the photo is ``no-store`` too, and with no photo the
    answer is 503, not "not available".
    """
    async with _catalog_errors("Error getting cover art", source):
        client = await _require_client(source)
        unanswered: Optional[NavidromeUnreachable] = None
        try:
            cover = await client.get_cover_art(cover_id, size=size)
        except NavidromeUnreachable as exc:
            cover, unanswered = None, exc
        if cover is not None:
            data, content_type, cacheable = cover
        else:
            # An artist or an album Navidrome has no local art for: Milō finds
            # it itself — the artist's photo because Navidrome's online tier is
            # off (it picked the wrong person — see artist_images.py), the
            # album's because Navidrome has none for album art without a Last.fm
            # key (album_covers.py). Each answers None for the other's ids.
            photo = await source.artist_images.get_cover(cover_id)
            if photo is None:
                photo = await source.album_covers.get_cover(cover_id)
            if photo is None and unanswered is not None:
                raise unanswered
            if photo is None:
                # Expected, not an error: the album has no art (never had any, or
                # its folder image was removed) — the frontend shows its own
                # placeholder. Kept below ERROR so it never reaches the
                # WebSocketLogHandler banner.
                logger.debug("Cover art not available: %s", cover_id)
                # Kept by no client: the photo or cover Milō looks for online
                # is searched in the background and may be there next time.
                raise HTTPException(
                    status_code=404, detail="Cover art not available",
                    headers={"Cache-Control": "no-store"},
                )
            data, content_type = photo
            cacheable = unanswered is None
        return Response(
            content=data,
            media_type=content_type,
            headers={
                "Cache-Control": "public, max-age=31536000" if cacheable else "no-store"
            },
        )


# === Favorites (star) ===

def _star_targets(request: StarRequest) -> list:
    """Real Subsonic ids for a star toggle — fanning a merged album (``mdisc:``)
    out to its member album ids so favouriting the collapsed release stars every
    disc. Any other id is starred as-is."""
    if request.kind == "album" and is_merged_id(request.id):
        return parse_merged_id(request.id)
    return [request.id]


@router.post("/star")
async def star(
    request: StarRequest,
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """Star a song/album/artist (Subsonic star)."""
    async with _catalog_errors("Error starring item", source):
        client = await _require_client(source)
        for item_id in _star_targets(request):
            if not await client.star(item_id, kind=request.kind):
                logger.error("Navidrome rejected star for %s (%s)", item_id, request.kind)
                raise HTTPException(status_code=502, detail="Navidrome rejected star")
        return {"status": "success"}


@router.post("/unstar")
async def unstar(
    request: StarRequest,
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """Remove a star (Subsonic unstar)."""
    async with _catalog_errors("Error unstarring item", source):
        client = await _require_client(source)
        for item_id in _star_targets(request):
            if not await client.unstar(item_id, kind=request.kind):
                logger.error("Navidrome rejected unstar for %s (%s)", item_id, request.kind)
                raise HTTPException(status_code=502, detail="Navidrome rejected unstar")
        return {"status": "success"}


@router.get("/starred")
async def get_starred(
    source: MusicLibrarySource = Depends(get_source),
    library_id: Optional[int] = Query(None, description=LIBRARY_ID_DESC),
) -> Dict[str, Any]:
    """Starred songs (Subsonic getStarred2) — backs the virtual "Liked Songs"
    playlist. Songs only; albums/artists aren't surfaced as favourites."""
    async with _catalog_errors("Error listing starred songs", source):
        client = await _require_client(source)
        starred = await client.get_starred(await source.browse_scope(library_id))
        return {"songs": starred["song"]}


# === Scan status ===

@router.post("/scan")
async def trigger_scan(
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """Kick a Navidrome library rescan on demand ("I added music, refresh now").

    Milō asks for a scan here and through StorageManager.request_scan (a mount
    or a replug, the source opening, Navidrome or a share coming back); either
    covers both halves of a refresh:
    Navidrome walks the tree and *marks* what it cannot find, which is all that
    "remove deleted music" means here — the Subsonic API excludes a marked track
    from every answer, so it leaves the UI whether or not its row is ever purged
    (and with Scanner.PurgeMissing="never" it is not). Measured on the unit: a
    quick scan marks a deleted file and un-marks it when it comes back, in both
    cases without needing the folder's mtime to have changed.

    Needed because inotify does not report changes made on the far side of a
    CIFS/NFS mount, so files added directly on a NAS aren't picked up by the
    watcher — only by a scan. 503 until provisioned.

    Cheap on an already-indexed catalog: measured at 401 ms across 12 488 tracks
    on two storage spaces. Only *new* files cost real time (the first pass over a
    10 000-track iPod took 18 minutes). Scoped to the storage spaces mounted now
    (``shares.scan_targets``), like every scan Milō asks for: an unplugged key
    keeps its library and is not walked. With nothing mounted there is nothing to
    refresh, and the answer is a success that started no scan.
    """
    async with _catalog_errors("Error starting scan", source):
        client = await _require_client(source)
        library_ids = await source.shares.scan_targets()
        if library_ids is None:
            logger.info("Navidrome is not answering yet; scan not requested")
            raise HTTPException(status_code=503, detail="Music library catalog not ready")
        if not library_ids:
            logger.info("No storage space mounted; nothing to scan")
            return {"status": "success"}
        outcome = await client.start_scan(library_ids)
        if outcome is ScanRequest.UNAVAILABLE:
            # The same 503 _require_client serves, for the same reason one step
            # later: Navidrome restarts on every update and migrates its database
            # before it listens. Not an error — an error here reaches the log
            # banner, which is how ten seconds of booting became "Navidrome
            # refused the scan request" on screen.
            logger.info("Navidrome is not answering yet; scan not requested")
            raise HTTPException(status_code=503, detail="Music library catalog not ready")
        if outcome is ScanRequest.REFUSED:
            logger.error("Navidrome refused the scan request")
            raise HTTPException(status_code=502, detail="Navidrome refused the scan")
        # The catalog is about to change — drop the merged-album cache so the next
        # grid load reflects new/removed music without waiting for its TTL.
        source.invalidate_album_cache()
        # Only now: note_scan_started's own precondition is that a scan really
        # is running, and it pushes `scanning: true` to every client.
        await source.shares.note_scan_started()
        source.shares.scan_accepted(client, library_ids)
        return {"status": "success"}


# === Queue ===

@router.get("/queue", response_model=QueueResponse)
async def get_queue(
    source: MusicLibrarySource = Depends(get_source),
) -> QueueResponse:
    """The whole play queue and the current track's index in it.

    The live queue, else the saved one a play press reopens; empty with a null
    index when there is neither. The state carries a window of it around the
    current track (``details.queue``); this is what a list of every queued
    track is read from, and its index is the one ``play_index``,
    ``remove_from_queue`` and ``move_in_queue`` take. Read it again when the
    state's ``queue_offset + queue_index`` or ``queue_length`` moves: nothing
    pushes it.
    """
    return source.whole_queue


# === Network shares (SMB/NFS) ===

@router.get("/storages")
async def list_storages(
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """The storage spaces music can come from, with their library ids and counts.

    What the library view's storage filter is built from: one entry per
    configured share and per known USB key, each carrying the ``library_id`` a
    browse call is scoped by (null while Navidrome hasn't accepted it yet), a
    live ``mounted`` flag, and its track/album counts.

    The initial load only — every later change arrives as the
    ``source/storages_changed`` WS event, which carries this exact shape.
    """
    async with api_error_handler("Error listing storage spaces", logger):
        scan = source.shares.scan_state()
        return {
            "storages": await source.shares.storages_with_stats(),
            "scanning": bool(scan.get("scanning")),
        }


@router.put("/usb-devices/{uuid}")
async def rename_usb_device(
    uuid: str,
    request: UsbNameRequest,
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """Name a known USB key (filed under its filesystem UUID).

    The name follows the key across replugs and is what the settings row and the
    storage filter show; an empty name restores the filesystem label.
    """
    async with api_error_handler("Error renaming USB device", logger):
        if not await source.shares.rename_usb(uuid, request.name):
            logger.error("USB device not found: %s", uuid)
            raise HTTPException(status_code=404, detail="USB device not found")
        return {"status": "success"}


@router.delete("/usb-devices/{uuid}")
async def forget_usb_device(
    uuid: str,
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """Forget an unplugged USB key, retiring its Navidrome library and index.

    The counterpart to keeping a key's index forever: a key that will not come
    back would otherwise hold its catalog rows for good. 409 while it is plugged
    in — the mount would put it straight back on the next reconcile, so the only
    readable outcome is to unplug it first.
    """
    async with api_error_handler("Error forgetting USB device", logger):
        if await source.shares.usb_is_mounted(uuid):
            logger.error("USB device still plugged in: %s", uuid)
            raise HTTPException(
                status_code=409, detail="Unplug the key before forgetting it"
            )
        if not await source.shares.forget_usb(uuid):
            logger.error("USB device not found: %s", uuid)
            raise HTTPException(status_code=404, detail="USB device not found")
        return {"status": "success"}


@router.get("/shares/discover")
async def discover_shares() -> Dict[str, Any]:
    """SMB/NFS servers found on the LAN via mDNS, to prefill the add-share form.

    Resilient (always HTTP 200): discovery is a convenience over manual entry, so
    an unavailable Avahi, a timeout, or a parse miss yields an empty list rather
    than an error. Needs no source — it never touches Navidrome or credentials.
    """
    return {"servers": await discover_servers()}


@router.post("/shares/browse")
async def browse_share_route(request: ShareBrowseRequest) -> Dict[str, Any]:
    """Walk a server one level (SMB shares/folders, NFS exports) for the wizard.

    Unprivileged and mount-free (smbclient / showmount). Always HTTP 200 with a
    typed ``status`` (ok / auth_required / unreachable / error) the wizard branches
    on — a wrong password or an offline NAS is normal wizard flow, not a 5xx.
    Credentials are used transiently for the smbclient call, never persisted here.
    """
    result = await browse_share(
        share_type=request.type,
        host=request.host,
        path=request.path,
        credentials={
            "username": request.username,
            "password": request.password,
            "domain": request.domain,
        } if request.password or request.username else None,
    )
    return result


@router.get("/shares")
async def list_shares(
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """All configured network shares (non-secret metadata; never credentials)."""
    async with api_error_handler("Error listing shares", logger):
        return {"shares": await source.shares.list()}


@router.post("/shares")
async def create_share(
    request: ShareRequest,
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """Add a share, mount it read-only under /media/milo, and rescan.

    Returns the created share (with its generated id) minus any credentials.
    """
    async with api_error_handler("Error creating share", logger):
        return {"status": "success", "share": await source.shares.add(request)}


@router.put("/shares/{share_id}")
async def update_share(
    share_id: str,
    request: ShareRequest,
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """Replace a share's config, remount, and rescan (404 if unknown).

    Idempotent: a request that omits the password keeps the existing cred file.
    An empty username turns the share guest; a new username without its
    password is a 400, answered before the share is unmounted.
    """
    async with api_error_handler("Error updating share", logger):
        try:
            share = await source.shares.update(share_id, request)
        except ShareLoginNeedsPassword:
            logger.error("Share %s: a new username was sent without its password", share_id)
            raise HTTPException(
                status_code=400, detail="A new username needs its password"
            )
        if share is None:
            logger.error("Share not found: %s", share_id)
            raise HTTPException(status_code=404, detail="Share not found")
        return {"status": "success", "share": share}


@router.delete("/shares/{share_id}")
async def delete_share(
    share_id: str,
    source: MusicLibrarySource = Depends(get_source),
) -> Dict[str, Any]:
    """Unmount + remove a share and forget its credentials (404 if unknown)."""
    async with api_error_handler("Error deleting share", logger):
        if not await source.shares.remove(share_id):
            logger.error("Share not found: %s", share_id)
            raise HTTPException(status_code=404, detail="Share not found")
        return {"status": "success"}
