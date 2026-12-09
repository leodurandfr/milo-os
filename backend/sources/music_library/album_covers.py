# backend/sources/music_library/album_covers.py
"""Album covers for the Music Library when the files carry none.

Navidrome reads an album's cover from the files only: an image beside the
tracks, then art embedded in them (``CoverArtPriority`` in navidrome.toml). Its
one online tier for album art is Last.fm, which needs an API key Milō does not
hold. So a record whose files have no picture has no cover — measured on an
iPod synced by iTunes: 308 of its 764 albums, MP3s with no picture stream and no
folder image, since an iPod keeps none.

The question this answers — which cover goes with an artist and an album name —
is the one ``shared/artwork_resolver.py`` already answers for radio and
Bluetooth, so the Music Library asks it there rather than growing a lookup of
its own: one module, one judgment of a match, one choice of provider (iTunes,
measured against Cover Art Archive in that module's docstring).

How the cover reaches the screen mirrors the artist photos (artist_images.py):

- every album or song row Navidrome lists without a ``coverArt`` is given
  ``al-<album id>`` (``navidrome_client._stamp_album_covers``), the bare form of
  Navidrome's own album cover id;
- the cover route asks Navidrome first — for an album with no art it answers
  with its stand-in, which ``get_cover_art`` reports as a miss — and then this
  module, which serves the cover it holds, or answers "none yet" at once and
  looks for it in the background.

The route never waits on the store. Lookups run one at a time, spaced, 1-3 s
each, and a grid asks for dozens of covers at once: answered inline, they held
all six connections the kiosk's browser opens to Milō, and a "next" pressed
meanwhile waited its turn behind them — measured, six presses delivered in the
same second, half a minute late. So a cover not cached yet is a 404 the browser
keeps nothing of, and it shows the next time the album is drawn.

A cover served this way never hides a real one that arrives later. Navidrome
names an album it resolved art for ``al-<id>_<hash>`` (measured: every resolved
row carries the suffix), a different id from the bare one minted here, so the
row moves to a new URL and the year-long browser cache of the old one is never
read again.
"""
import logging
import os
import re
from pathlib import Path
from typing import Optional, Tuple

import aiofiles
import aiohttp

from backend.config.constants import ALBUM_COVERS_DIR
from backend.shared.artwork_resolver import ArtworkResolver
from backend.shared.background import BackgroundTaskSet
from backend.shared.network import describe_network_error, is_network_error
from backend.shared.persistence import write_bytes_atomically

logger = logging.getLogger("source.music_library.album_covers")

# Navidrome's album cover id, bare: ``al-<album id>``. Resolved art adds
# ``_<hash>``, which the parse below drops, so a resolved cover that Navidrome
# loses again (its folder image removed) still finds its album here.
_ALBUM_COVER_PREFIX = "al-"

_HTTP_TIMEOUT = 15

_HEX_SUFFIX = re.compile(r"[0-9a-f]{8,}")


def album_cover_id(album_id: str) -> str:
    """The cover id minted for an album with no art — the one place it is spelled."""
    return f"{_ALBUM_COVER_PREFIX}{album_id}"


def parse_album_cover_id(cover_id: str) -> Optional[str]:
    """The album id inside an album cover id, or None for any other kind of id."""
    if not cover_id.startswith(_ALBUM_COVER_PREFIX):
        return None
    album_id = cover_id[len(_ALBUM_COVER_PREFIX):]
    # Only a trailing hex hash is Navidrome's suffix; an underscore inside an
    # id is the id (the artist twin was bitten by trimming more than that).
    head, sep, tail = album_id.rpartition("_")
    if sep and head and _HEX_SUFFIX.fullmatch(tail):
        album_id = head
    return album_id or None


def has_own_cover(album: dict) -> bool:
    """Whether Navidrome resolved art for this album row — as opposed to no
    ``coverArt`` at all, or the id minted here for an album with none."""
    cover = album.get("coverArt")
    return bool(cover) and cover != album_cover_id(album.get("id", ""))


class AlbumCoverService:
    """Resolve, cache and serve the cover of an album Navidrome has none for.

    Owned by the Music Library source and reached as ``source.album_covers``;
    the cover route calls it when Navidrome has no art for an ``al-`` id.
    """

    def __init__(self, get_client, resolver: ArtworkResolver) -> None:
        # Async accessor for the shared Navidrome client — used only to turn an
        # album id into the names the resolver searches.
        self._get_client = get_client
        self._resolver = resolver
        # The lookups in flight, one per album however many screens ask.
        self._bg = BackgroundTaskSet(logger, "album_covers")
        self._pending: set = set()

    async def cleanup(self) -> None:
        await self._bg.cancel_all()

    async def get_cover(self, cover_id: str) -> Optional[Tuple[bytes, str]]:
        """Cover bytes + content type for a Navidrome *album* cover id, or None.

        Only ever what is cached: on a miss the lookup is started in the
        background and None answered at once (the module docstring says why).
        None for any other kind of id too, so the cover route can call this on
        every miss. A miss online is remembered by the resolver for the life of
        the process; a lookup that could not run is not, so it is tried again.
        """
        album_id = parse_album_cover_id(cover_id)
        if not album_id:
            return None
        cached = await self._read_cache(self._cache_path(album_id))
        if cached:
            return cached, "image/jpeg"
        if album_id not in self._pending:
            self._pending.add(album_id)
            self._bg.spawn(self._look_up(album_id), label="look-up")
        return None

    async def _look_up(self, album_id: str) -> None:
        try:
            await self._resolve(album_id)
        except Exception as exc:
            # Best-effort decoration: Navidrome restarting, the store's CDN
            # refusing. Nothing is cached, so the next draw asks again; at INFO,
            # since a Navidrome restart fails one lookup per album drawn.
            logger.info("Album cover lookup for %s failed: %s", album_id, exc)
        finally:
            self._pending.discard(album_id)

    async def _resolve(self, album_id: str) -> None:
        """Find the album's cover online and cache it; nothing on a miss."""
        path = self._cache_path(album_id)
        client = await self._get_client()
        if client is None:
            return
        album = await client.get_album(album_id)
        if not album:
            return
        artist = album.get("artist") or ""
        name = (album.get("name") or "").strip()
        if not name:
            return
        url = await self._resolver.resolve(artist, "", name)
        if not url:
            return
        data = await self._download(url)
        if not data:
            return
        # The album id, never its names: what is listened to stays out of the
        # journal (tests/contracts/test_diagnostic_redaction.py).
        logger.info("Album cover found online for album %s", album_id)
        await self._write_cache(path, data)

    @staticmethod
    def _cache_path(album_id: str) -> str:
        """Keyed by album id, so a cached cover is served without asking
        Navidrome anything. A retag changes the id, and with it the key."""
        return os.path.join(str(ALBUM_COVERS_DIR), f"{album_id}.jpg")

    @staticmethod
    async def _read_cache(path: str) -> Optional[bytes]:
        try:
            async with aiofiles.open(path, "rb") as f:
                return await f.read()
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("Could not read cached album cover %s: %s", path, exc)
            return None

    @staticmethod
    async def _write_cache(path: str, data: bytes) -> None:
        """Atomically: a cache hit is decided by the file existing, so a
        half-written one would be served for good."""
        try:
            await write_bytes_atomically(Path(path), data)
        except OSError as exc:
            logger.warning("Could not cache album cover %s: %s", path, exc)

    @staticmethod
    async def _download(url: str) -> Optional[bytes]:
        """Cover bytes from the store's CDN, or None on any failure."""
        try:
            timeout = aiohttp.ClientTimeout(total=_HTTP_TIMEOUT)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        logger.warning("Album cover HTTP %s for %s", resp.status, url)
                        return None
                    return await resp.read()
        except Exception as exc:
            if is_network_error(exc):
                logger.info("Album cover CDN did not answer: %s", describe_network_error(exc))
            else:
                logger.warning("Album cover download failed: %s", exc)
            return None
