# backend/sources/cd/data.py
"""
CD data service for disc detection, metadata lookup, and caching.

Responsibilities (the drive itself is drive.py's):
- Read disc TOC via python-discid (libdiscid)
- Lookup metadata from MusicBrainz (with fuzzy TOC fallback)
- Download cover art from MusicBrainz Cover Art Archive
- Cache disc metadata locally in /var/lib/milo/cd_data.json
- Provide offline fallback with untitled tracks

Data is persisted to /var/lib/milo/cd_data.json
Cover art is stored in /var/lib/milo/cd_covers/
"""
import asyncio
import contextlib
import json
import logging
import os
import time
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

import aiofiles

from backend.config.constants import CD_COVERS_DIR, CD_DATA_FILE, CD_DEVICE
from backend.core.updates.catalog import PROGRAMS
from backend.sources.cd.models import DiscInfo, TrackInfo
from backend.shared.decorators import handle_errors

logger = logging.getLogger("source.cd.data")

# Who MusicBrainz is told is asking, as its policy requires: the application,
# its version and a contact it can reach before it blocks a client. The
# version is the string the server shows for itself (the update catalog's
# command for Milō), read at initialize.
MUSICBRAINZ_APP = "Milo"
MUSICBRAINZ_CONTACT = "https://milo-audio.com"
MILO_VERSION_COMMAND = PROGRAMS["milo"]["commands"]["main"]
MILO_VERSION_TIMEOUT_S = 5.0

# How long one MusicBrainz or Cover Art Archive socket may stay silent before
# that try fails. musicbrainzngs hands urllib no timeout, so a connection the
# other end stopped answering held its thread for good — with the library's
# rate-limit lock, so every later lookup queued behind it, and with
# `_lookup_inflight`, so every later disc played unnamed until the backend
# restarted. Its own retries still apply (8 tries, 56 s of sleeps): a server
# that never answers ends a request within ~140 s.
MUSICBRAINZ_SOCKET_TIMEOUT_S = 10.0

# How long a caller waits for a jacket before treating the archive as
# unreachable. The download itself ends within ~140 s (above); this bounds a
# server that trickles, and the player veils its placeholder until then.
COVER_FETCH_TIMEOUT_S = 150.0

# How long an in-flight lookup is awaited before its caller is answered
# unnamed (the lookup goes on and names the disc when it ends); the source
# already plays the disc unnamed after IDENTIFY_GRACE_S. Only one lookup is
# ever in flight: musicbrainzngs holds its rate-limit lock for the whole
# request, so a second thread would only queue behind a stalled one — which
# is why that one has to end (MUSICBRAINZ_SOCKET_TIMEOUT_S).
LOOKUP_TIMEOUT_S = 120.0


def _opener_with_timeout(*handlers: Any) -> urllib.request.OpenerDirector:
    """musicbrainzngs' `compat.build_opener`, with a socket timeout on every
    request it opens: both its calls (`opener.open(req)` and
    `opener.open(req, body)`) go through here, for MusicBrainz and the Cover
    Art Archive alike.

    `timeout` stays a parameter: urllib's redirect handler re-opens the target
    through this same method with `timeout=req.timeout`, and the Cover Art
    Archive answers every image with a redirect to archive.org. Without it each
    cover download raised TypeError (measured 2026-11-25: no CD showed a
    jacket, and the error reached the banner)."""
    opener = urllib.request.build_opener(*handlers)
    open_without_timeout = opener.open

    def open_with_timeout(
        request: Any, data: Any = None, timeout: float = MUSICBRAINZ_SOCKET_TIMEOUT_S
    ) -> Any:
        return open_without_timeout(request, data, timeout=timeout)

    opener.open = open_with_timeout
    return opener


def _archive_failure(error: BaseException) -> bool:
    """Whether a cover download failed because the archive could not answer
    (network, 5xx, redirect loop), rather than for a fault of Milō's own."""
    try:
        import musicbrainzngs
    except ImportError:
        return False
    return isinstance(error, musicbrainzngs.WebServiceError)


async def _milo_version() -> str:
    """The version Milō shows for itself, or "unknown" when git cannot say.

    Bounded like VersionService's run of the same command: this one runs in
    the CD source's initialize, inside the parallel async init."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *MILO_VERSION_COMMAND,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as e:
        logger.warning(f"Could not read Milō's version for MusicBrainz: {e}")
        return "unknown"
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), MILO_VERSION_TIMEOUT_S)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        logger.warning(
            f"Could not read Milō's version for MusicBrainz: git did not answer "
            f"within {MILO_VERSION_TIMEOUT_S:.0f} s"
        )
        return "unknown"
    version = stdout.decode().strip()
    if proc.returncode != 0 or not version:
        logger.warning(
            f"Could not read Milō's version for MusicBrainz: {stderr.decode().strip()}"
        )
        return "unknown"
    return version


# What lookup_metadata writes into every cache entry. An entry missing one was
# written by an earlier release and is dropped on load — its disc is simply
# looked up again. The cache is disposable: it degrades, it never stops the
# source (an old entry reaching cover_fetchable raised KeyError at source open).
CACHE_ENTRY_KEYS = frozenset({
    "album", "artist", "year", "release_mbid", "release_group_mbid",
    "cover_missing", "tracks",
})


class CdDataService:
    """
    Service for CD disc detection, metadata lookup, and local caching.

    Uses an in-memory cache backed by cd_data.json for persistence.
    Blocking I/O (discid, musicbrainzngs) is offloaded to threads.
    """

    def __init__(self):
        self._data_file = str(CD_DATA_FILE)
        self._covers_dir = str(CD_COVERS_DIR)
        self._file_lock = asyncio.Lock()
        self._cache: Dict[str, Any] = {}
        # One download per disc, outliving the caller that started it: a
        # source closed and reopened during an outage waits on the same
        # thread instead of parking one more in the default executor.
        self._cover_downloads: Dict[str, asyncio.Future] = {}
        self._lookup_inflight: Optional[Tuple[str, asyncio.Future]] = None

    async def initialize(self) -> None:
        """Configure musicbrainzngs, load cached data from disk and ensure
        directories exist."""
        await self._configure_musicbrainz()
        os.makedirs(self._covers_dir, exist_ok=True)
        await self._load_data()

    async def _configure_musicbrainz(self) -> None:
        """Identify Milō to MusicBrainz and bound every socket the library
        opens. Both are module-level in musicbrainzngs, and idempotent."""
        try:
            import musicbrainzngs
            from musicbrainzngs import compat
        except ImportError:
            logger.warning("musicbrainzngs not installed, metadata lookup disabled")
            return
        compat.build_opener = _opener_with_timeout
        musicbrainzngs.set_useragent(
            MUSICBRAINZ_APP, await _milo_version(), MUSICBRAINZ_CONTACT
        )

    # =========================================================================
    # DISC TOC READING
    # =========================================================================

    async def read_disc(self) -> Optional[Tuple[str, str, List[Dict[str, Any]], int]]:
        """
        Read the disc TOC via libdiscid.

        Returns:
            (disc_id, toc_string, tracks, disc_end_lba) where tracks is a list of
            {"number": int, "duration": int, "offset": int} dicts and disc_end_lba
            is the total sector count (leadout), or None if read fails.
        """
        try:
            result = await asyncio.to_thread(self._read_disc_sync)
            return result
        except Exception as e:
            logger.error(f"Failed to read disc: {e}")
            return None

    def _read_disc_sync(self) -> Optional[Tuple[str, str, List[Dict[str, Any]], int]]:
        """Synchronous disc read (runs in thread).

        Returns:
            (disc_id, toc_string, tracks, disc_end_lba) where each track dict
            includes 'number', 'duration', and 'offset' (start sector LBA).
            disc_end_lba is the total sector count (leadout).
        """
        try:
            import discid
            disc = discid.read(CD_DEVICE)
        except Exception as e:
            logger.error(f"discid.read() failed: {e}")
            return None

        tracks = []
        for i, track in enumerate(disc.tracks):
            tracks.append({
                "number": i + 1,
                "duration": track.seconds,
                "offset": track.offset,
            })

        return disc.id, disc.toc_string, tracks, disc.length

    # =========================================================================
    # MUSICBRAINZ METADATA LOOKUP
    # =========================================================================

    async def lookup_metadata(
        self, disc_id: str, toc_string: str, tracks: List[Dict[str, Any]],
        on_late: Optional[Callable[[DiscInfo], None]] = None,
    ) -> DiscInfo:
        """
        Lookup disc metadata from cache or MusicBrainz.

        Falls back to untitled tracks if MusicBrainz is unavailable
        or the disc is unknown.

        Never reaches the Cover Art Archive: the archive's retries once held a
        known disc (and its auto-play) for 97 s. The jacket is `fetch_cover`'s job.

        Answers within LOOKUP_TIMEOUT_S, and at once while another disc's
        lookup is still in flight: past that, the disc comes back unnamed. The
        lookup itself goes on, and what it finds is cached whoever still
        waits; `on_late` is handed it when it names a disc this call had
        already answered unnamed. Measured on the unit 2026-11-08: an answer
        landing after its caller gave up was dropped, and the disc stayed
        unnamed until the next retry, up to a minute later.
        """
        cached = self._cache.get(disc_id)
        if cached:
            logger.info(f"Cache hit for disc {disc_id}")
            return self._disc_info_from_cache(disc_id, cached)

        inflight = self._lookup_inflight
        if inflight is not None and inflight[0] != disc_id:
            logger.warning(
                f"MusicBrainz lookup for disc {inflight[0]} still pending, "
                f"disc {disc_id} plays unnamed until a retry"
            )
            return self._build_fallback_disc_info(disc_id, tracks)
        if inflight is None:
            lookup = asyncio.get_running_loop().create_task(
                self._ask_musicbrainz(disc_id, toc_string, tracks))
            self._lookup_inflight = (disc_id, lookup)
            lookup.add_done_callback(self._forget_lookup)
        else:
            lookup = inflight[1]

        try:
            # Shielded like fetch_cover: a retry joins the same lookup.
            info = await asyncio.wait_for(asyncio.shield(lookup), LOOKUP_TIMEOUT_S)
        except TimeoutError:
            logger.warning(
                f"MusicBrainz did not answer for disc {disc_id} within "
                f"{LOOKUP_TIMEOUT_S:.0f} s, its answer will name it when it comes"
            )
            if on_late is not None:
                lookup.add_done_callback(lambda done: self._hand_late(done, on_late))
            info = None
        return info or self._build_fallback_disc_info(disc_id, tracks)

    async def _ask_musicbrainz(
        self, disc_id: str, toc_string: str, tracks: List[Dict[str, Any]]
    ) -> Optional[DiscInfo]:
        """One MusicBrainz lookup, cached when it names the disc — None when
        it does not. Runs to its end whether or not anyone still waits."""
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                None, self._lookup_musicbrainz_sync, disc_id, toc_string, len(tracks))
        except Exception as e:
            logger.warning(f"MusicBrainz lookup failed: {e}")
            return None
        if not result:
            return None
        album, artist, year, release_mbid, release_group_mbid, mb_tracks = result

        # Merge MusicBrainz track titles with TOC durations
        merged_tracks = self._merge_tracks(mb_tracks, tracks)

        cache_entry = {
            "album": album,
            "artist": artist,
            "year": year,
            "release_mbid": release_mbid,
            "release_group_mbid": release_group_mbid,
            "cover_missing": False,
            "tracks": [{"number": t["number"], "title": t["title"], "duration": t["duration"]} for t in merged_tracks],
            "cached_at": int(time.time()),
        }
        self._cache[disc_id] = cache_entry
        await self._save_data()
        return self._disc_info_from_cache(disc_id, cache_entry)

    @staticmethod
    def _hand_late(done: asyncio.Future, on_late: Callable[[DiscInfo], None]) -> None:
        if done.cancelled() or done.exception() is not None:
            return
        info = done.result()
        if info is not None:
            on_late(info)

    def _forget_lookup(self, done: asyncio.Future) -> None:
        if self._lookup_inflight is not None and self._lookup_inflight[1] is done:
            self._lookup_inflight = None
        if not done.cancelled() and done.exception() is not None:
            # Retrieved here, since its caller may be gone; said, since then
            # nobody else would.
            logger.error(f"MusicBrainz lookup could not be completed: {done.exception()}")

    def _lookup_musicbrainz_sync(
        self, disc_id: str, toc_string: str, track_count: int
    ) -> Optional[Tuple[str, str, str, str, str, List[Dict[str, Any]]]]:
        """
        Synchronous MusicBrainz lookup (runs in thread).

        Returns:
            (album, artist, year, release_mbid, release_group_mbid, tracks) or None
        """
        try:
            import musicbrainzngs
        except ImportError:
            return None

        includes = ["artists", "recordings", "release-groups"]

        # Try exact disc ID match first
        try:
            result = musicbrainzngs.get_releases_by_discid(
                disc_id, includes=includes
            )
            release = self._extract_release(result)
            if release:
                return self._parse_release(release, disc_id, track_count)
        except musicbrainzngs.ResponseError:
            logger.debug(f"No exact match for disc ID {disc_id}")

        # Fallback: fuzzy match by TOC
        try:
            result = musicbrainzngs.get_releases_by_discid(
                disc_id, toc=toc_string, includes=includes
            )
            release = self._extract_release(result)
            if release:
                return self._parse_release(release, disc_id, track_count)
        except musicbrainzngs.ResponseError:
            logger.debug("No fuzzy match for disc TOC")

        return None

    def _extract_release(self, result: Dict) -> Optional[Dict]:
        """Extract the best release from MusicBrainz response."""
        if "disc" in result and "release-list" in result["disc"]:
            releases = result["disc"]["release-list"]
            if releases:
                return releases[0]

        if "release-list" in result:
            releases = result["release-list"]
            if releases:
                return releases[0]

        return None

    @staticmethod
    def _inserted_medium(release: Dict, disc_id: str, track_count: int) -> Dict:
        """The disc of the release that is in the drive.

        The answer lists every disc of a set, whichever one was asked for: the
        one whose own disc list holds this id, else (a match by TOC) the one
        with as many tracks. Neither: no medium, and the tracks stay untitled
        rather than carry another disc's titles. A release of one disc leaves
        no choice.
        """
        media = release.get("medium-list", [])
        if len(media) == 1:
            return media[0]
        for medium in media:
            if any(disc.get("id") == disc_id for disc in medium.get("disc-list", [])):
                return medium
        for medium in media:
            if len(medium.get("track-list", [])) == track_count:
                return medium
        return {}

    def _parse_release(
        self, release: Dict, disc_id: str, track_count: int
    ) -> Tuple[Optional[str], Optional[str], str, str, str, List[Dict[str, Any]]]:
        """Parse a MusicBrainz release into structured data. What it does not
        name stays None: the screen names it in the listener's language."""
        album = release.get("title")
        release_mbid = release.get("id", "")
        release_group_mbid = release.get("release-group", {}).get("id", "")

        artist_credit = release.get("artist-credit", [])
        if artist_credit:
            artist = artist_credit[0].get("artist", {}).get("name")
        else:
            artist = None

        # Year
        date = release.get("date", "")
        year = date[:4] if date else ""

        tracks = []
        medium = self._inserted_medium(release, disc_id, track_count)
        for i, track in enumerate(medium.get("track-list", [])):
            recording = track.get("recording", {})
            # MusicBrainz duration is in milliseconds
            length_ms = recording.get("length")
            tracks.append({
                "number": i + 1,
                "title": recording.get("title"),
                "duration": int(int(length_ms) / 1000) if length_ms else 0,
            })

        return album, artist, year, release_mbid, release_group_mbid, tracks

    def _merge_tracks(
        self, mb_tracks: List[Dict], toc_tracks: List[Dict]
    ) -> List[Dict[str, Any]]:
        """Merge MusicBrainz titles with TOC durations (TOC durations are authoritative)."""
        merged = []
        for i, toc_track in enumerate(toc_tracks):
            title = mb_tracks[i].get("title") if i < len(mb_tracks) else None
            merged.append({
                "number": toc_track["number"],
                "title": title,
                "duration": toc_track["duration"],
            })
        return merged

    def _build_fallback_disc_info(
        self, disc_id: str, tracks: List[Dict[str, Any]]
    ) -> DiscInfo:
        """Build DiscInfo with untitled tracks when MusicBrainz is unavailable."""
        fallback_tracks = [
            TrackInfo(number=t["number"], title=None, duration=t["duration"])
            for t in tracks
        ]
        total_duration = sum(t["duration"] for t in tracks)

        return DiscInfo(
            disc_id=disc_id,
            track_count=len(fallback_tracks),
            total_duration=total_duration,
            tracks=fallback_tracks,
        )

    # =========================================================================
    # COVER ART
    # =========================================================================

    async def fetch_cover(self, disc_id: str) -> Optional[str]:
        """Make sure a known disc's jacket is on disk; return its URL or None.

        Runs off the publication path (the source spawns it after the disc is
        shown), so the archive's retries cost a late cover, never a late disc.
        Only a definitive absence is remembered: an archive that could not be
        reached is asked again on the next load. Remembering that too is how
        an archive outage (2026-09-22) left a disc the archive does illustrate
        cached as coverless for good.
        """
        if not self.cover_fetchable(disc_id):
            return None
        entry = self._cache[disc_id]

        cover_path = self._cover_path(disc_id)
        if not os.path.exists(cover_path):
            download = self._cover_downloads.get(disc_id)
            if download is None:
                download = asyncio.get_running_loop().run_in_executor(
                    None, self._download_cover_sync,
                    entry["release_mbid"], entry["release_group_mbid"],
                )
                self._cover_downloads[disc_id] = download
                download.add_done_callback(
                    lambda done, d=disc_id: self._forget_download(d, done))
            try:
                # Shielded: a cancelled or timed-out caller leaves the thread
                # to finish for whoever asks next.
                image_data = await asyncio.wait_for(
                    asyncio.shield(download), COVER_FETCH_TIMEOUT_S)
            except TimeoutError:
                logger.warning(
                    f"The Cover Art Archive did not answer for disc {disc_id} within "
                    f"{COVER_FETCH_TIMEOUT_S:.0f} s; asked again on the next load"
                )
                return None
            except Exception:
                # The download's own failure: said once, by _forget_download,
                # whether or not anyone still waits on it.
                return None

            if image_data is None:
                entry["cover_missing"] = True
                await self._save_data()
                return None

            # Atomic, like _save_data: a jacket interrupted mid-write would
            # be served forever — the existence check above never
            # re-downloads, and get_cover_path only tests existence.
            temp_path = cover_path + ".tmp"
            async with aiofiles.open(temp_path, "wb") as f:
                await f.write(image_data)
                await f.flush()
                os.fsync(f.fileno())
            os.replace(temp_path, cover_path)
            logger.info(f"Cover art saved for disc {disc_id}")

        return self._cover_url(disc_id)

    def _forget_download(self, disc_id: str, done: asyncio.Future) -> None:
        if self._cover_downloads.get(disc_id) is done:
            del self._cover_downloads[disc_id]
        if done.cancelled() or done.exception() is None:
            return
        # Retrieved here, since its caller may be gone; said once, here,
        # whoever still waits.
        error = done.exception()
        if _archive_failure(error):
            # A warning: the archive is a third party whose outage costs a
            # jacket, and the disc is named all the same (MusicBrainz
            # answered — it is not the one to blame).
            logger.warning(
                f"Cover art for disc {disc_id} unreachable at the Cover Art "
                f"Archive, asked again on the next load: {error}"
            )
        else:
            # Not an answer from the archive: a fault of this code (or of the
            # library's use), which neither service is to blame for.
            logger.error(f"Cover download for disc {disc_id} failed: {error!r}")

    def cover_fetchable(self, disc_id: str) -> bool:
        """Whether fetch_cover could still bring a jacket for this disc.

        False for a disc MusicBrainz never named (nothing cached), a release
        with no MBID, and one the archive already said has none — the source
        announces no pending cover for those, so the player never veils a
        placeholder that is the final answer.
        """
        entry = self._cache.get(disc_id)
        return bool(entry and entry["release_mbid"] and not entry["cover_missing"])

    def _download_cover_sync(self, release_mbid: str, release_group_mbid: str = "") -> Optional[bytes]:
        """Synchronous cover art download (runs in thread).

        Tries the specific release first, then falls back to the release group
        which aggregates cover art from all editions (CD, digital, vinyl, etc.).

        Three outcomes, and fetch_cover treats each differently: the image
        bytes; None when the archive answered that neither has one; an
        exception when it could not answer (network, 5xx, redirect loop:
        musicbrainzngs' WebServiceError, reported as the archive's outage) or
        for any other reason (reported as a fault of Milō's own).
        """
        import musicbrainzngs

        # Try release-level cover art (exact CD pressing)
        try:
            return musicbrainzngs.get_image_front(release_mbid, size="500")
        except musicbrainzngs.ResponseError:
            logger.debug(f"No cover art for release {release_mbid}")

        # Fallback: release group cover art (any edition of the album)
        if release_group_mbid:
            try:
                return musicbrainzngs.get_release_group_image_front(release_group_mbid, size="500")
            except musicbrainzngs.ResponseError:
                logger.debug(f"No cover art for release group {release_group_mbid}")

        return None

    def _cover_path(self, disc_id: str) -> str:
        return os.path.join(self._covers_dir, f"{disc_id}.jpg")

    def get_cover_path(self, disc_id: str) -> Optional[str]:
        """Get the file path for a disc's cover art, or None if not available."""
        cover_path = self._cover_path(disc_id)
        if os.path.exists(cover_path):
            return cover_path
        return None

    def _cover_url(self, disc_id: str) -> Optional[str]:
        """The URL the player requests, offered only when the route can serve it."""
        return f"/api/cd/cover/{disc_id}" if self.get_cover_path(disc_id) else None

    # =========================================================================
    # CACHE HELPERS
    # =========================================================================

    def _disc_info_from_cache(self, disc_id: str, entry: Dict) -> DiscInfo:
        """Build DiscInfo from a cache entry."""
        tracks = [TrackInfo(**t) for t in entry.get("tracks", [])]
        total_duration = sum(t.duration for t in tracks)

        return DiscInfo(
            disc_id=disc_id,
            album=entry.get("album"),
            artist=entry.get("artist"),
            year=entry.get("year"),
            cover_url=self._cover_url(disc_id),
            track_count=len(tracks),
            total_duration=total_duration,
            tracks=tracks,
            identified=True,
        )

    # =========================================================================
    # DATA PERSISTENCE
    # =========================================================================

    async def _load_data(self) -> None:
        """Load cached disc data from disk."""
        try:
            if os.path.exists(self._data_file):
                async with self._file_lock:
                    async with aiofiles.open(self._data_file, "r", encoding="utf-8") as f:
                        data = json.loads(await f.read())
                discs = data.get("discs", {})
                self._cache = {
                    disc_id: entry for disc_id, entry in discs.items()
                    if CACHE_ENTRY_KEYS <= entry.keys()
                }
                if len(self._cache) < len(discs):
                    logger.warning(
                        f"Dropped {len(discs) - len(self._cache)} cached disc(s) in an "
                        f"older shape from cd_data.json; they will be looked up again"
                    )
                logger.info(f"Loaded {len(self._cache)} cached disc(s)")
            else:
                self._cache = {}
        except Exception as e:
            logger.error(f"Error loading cd_data.json: {e}")
            self._cache = {}

    @handle_errors(default=False)
    async def _save_data(self) -> bool:
        """Save disc cache to disk with atomic write."""
        async with self._file_lock:
            temp_file = self._data_file + ".tmp"

            async with aiofiles.open(temp_file, "w", encoding="utf-8") as f:
                await f.write(json.dumps({"discs": self._cache}, ensure_ascii=False, indent=2))
                await f.write("\n")
                await f.flush()
                os.fsync(f.fileno())

            os.replace(temp_file, self._data_file)

        return True
