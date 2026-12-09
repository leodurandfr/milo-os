# backend/sources/music_library/navidrome_artwork.py
"""Give a storage space that came back its covers back.

Navidrome resolves artwork ahead of any request, in a queue with a 12 h retry
budget (``core/artwork/worker.go``, 0.65.0). An album whose library root is
absent fails every attempt (``stat /media/milo/<key>: no such file or
directory``) and, once the budget is spent, is *settled absent*: its state row
says "no image" and nothing re-queues it — not a view (``serveEntity``: "a view
does not retry it, only a scan change, a refresh or a reprocess does"), and not
the incremental scan Milō asks for when the key comes back, which re-queues
only items with no state row (``EnqueueAllMissing``) or folders whose image
files changed. An unchanged USB key plugged back in has neither.

Measured on this unit (2026-12-08): the iPod's 764 albums carried state rows
from 2026-09-14, all absent with that trace, untouched by the four mounts of
2026-11-25 — its catalog came back whole and its covers never did.

So after every scan Milō asks for, the albums of the *mounted* storage spaces
that Subsonic lists without a cover of their own (a row carries Navidrome's
``coverArt`` only once the worker resolved it; the client stamps the others
with the id album_covers.py serves — ``has_own_cover`` tells them apart) are handed to Navidrome's CLI,
``navidrome artwork refresh al <id>...``: it drops each one's state and queues it
at the top priority with a fresh budget, already-queued rows included. Neither
API exposes that verb. The alternative, ``artwork reprocess --source failed``,
has no library filter and leaves queued rows alone: every mount would re-queue
the given-up items of storage spaces still away (thousands of warnings in
Navidrome's journal for nothing), and a key plugged back in while its items
waited out a backoff would wait hours more for its covers.

An album that genuinely has no cover is refreshed again at each scan: it
resolves absent at once, a few file stats. One that fails for a lasting reason
(an unreadable picture) is re-armed too, and warns again in Navidrome's journal
through one retry budget per scan — accepted: telling it from an absent root
needs the trace, and the scans that re-arm it are the ones that must find a
returning key's albums. Navidrome opens its database in WAL
mode with a 15 s busy timeout, so the CLI writes beside the running server as
its own tooling expects.

Fail-open like the rest of the storage layer: a catalog not answering, a
missing binary, a timeout or a non-zero exit is logged and the scan goes on.
"""
import asyncio
import logging
import os
import re
import weakref
from typing import List, Optional, Sequence

from backend.config.constants import (
    NAVIDROME_BIN,
    NAVIDROME_CONFIG_FILE,
    NAVIDROME_DATA_DIR,
    NAVIDROME_DB_FILE,
)
from backend.sources.music_library.album_covers import has_own_cover
from backend.sources.music_library.navidrome_client import NavidromeClient

logger = logging.getLogger("source.music_library.navidrome_artwork")

# One CLI run opens the database, refreshes its ids and exits. The ceiling
# only bounds a database held locked past Navidrome's own busy timeout.
_TIMEOUT_S = 60

# Ids per CLI run: 764 album ids fit in one argv, but an argv is not where a
# library's size should be able to fail.
_CHUNK = 200

# getAlbumList2's page; the walk ends on a short one.
_PAGE = 500

# cmd/artwork.go::refreshItems prints this per item it queued.
_QUEUED = re.compile(r"^al/\S+: queued$", re.MULTILINE)

# Two scans asked together (a key and the shares at boot) must not run two
# writers on the same SQLite file at once. One per running loop: a lock is
# bound to the first loop that contends it, and a test suite runs many.
_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


def _writer_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = _locks[loop] = asyncio.Lock()
    return lock


async def refresh_uncovered_albums(
    client: NavidromeClient, library_ids: Sequence[int]
) -> Optional[int]:
    """Re-resolve the cover of every album of ``library_ids`` that has none.

    Returns how many albums were queued (0 when every album has its cover), or
    None when the catalog could not be listed or the CLI did not succeed —
    already logged.
    """
    if not NAVIDROME_DB_FILE.exists():
        # Not provisioned yet: the CLI would create an empty database.
        logger.debug("Navidrome has no database yet; no cover to refresh")
        return None
    album_ids = await _uncovered_album_ids(client, library_ids)
    if album_ids is None:
        return None
    if not album_ids:
        logger.debug("Every album of libraries %s has its cover", list(library_ids))
        return 0

    # A chunk that fails (an id the running scan removed since the listing makes
    # the CLI exit non-zero, after queuing the rest of its chunk) does not cost
    # the chunks after it their covers.
    queued, failed = 0, 0
    async with _writer_lock():
        for start in range(0, len(album_ids), _CHUNK):
            done = await _refresh(album_ids[start:start + _CHUNK])
            if done is None:
                failed += 1
            else:
                queued += done
    if failed and not queued:
        return None
    logger.info(
        "Asked Navidrome to resolve the cover of %d album(s) that had none", queued
    )
    return queued


async def _uncovered_album_ids(
    client: NavidromeClient, library_ids: Sequence[int]
) -> Optional[List[str]]:
    """The ids of the albums of ``library_ids`` Subsonic lists without a cover,
    or None when a page went unanswered (a truncated walk is not a result)."""
    ids: List[str] = []
    offset = 0
    while True:
        page = await client.get_album_list(
            list(library_ids), "alphabeticalByName", size=_PAGE, offset=offset
        )
        if page is None:
            logger.debug("Navidrome did not list its albums; no cover refreshed")
            return None
        ids.extend(album["id"] for album in page if not has_own_cover(album))
        if len(page) < _PAGE:
            return ids
        offset += _PAGE


async def _refresh(album_ids: List[str]) -> Optional[int]:
    """One ``navidrome artwork refresh al <ids>`` run: how many it queued, or
    None when it could not run or exited non-zero."""
    # The unit's own config file: DataFolder, and the artwork settings the
    # queued items are resolved against.
    env = {**os.environ, "ND_CONFIGFILE": str(NAVIDROME_CONFIG_FILE)}
    try:
        proc = await asyncio.create_subprocess_exec(
            NAVIDROME_BIN, "artwork", "refresh", "al", *album_ids,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(NAVIDROME_DATA_DIR),
            env=env,
        )
    except OSError as exc:
        logger.warning("Could not run Navidrome's artwork refresh: %s", exc)
        return None
    try:
        out_b, err_b = await asyncio.wait_for(proc.communicate(), timeout=_TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        logger.warning(
            "Navidrome's artwork refresh did not finish within %d s; killed", _TIMEOUT_S
        )
        return None
    if proc.returncode != 0:
        # It refreshes what it can before failing (an id gone since the
        # listing): the rest of the chunk is queued all the same.
        err = err_b.decode("utf-8", "replace").strip().splitlines()
        logger.warning(
            "Navidrome's artwork refresh exited %s: %s",
            proc.returncode, err[-1] if err else "(no output)",
        )
        return None
    return len(_QUEUED.findall(out_b.decode("utf-8", "replace")))
