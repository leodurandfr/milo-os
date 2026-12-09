# backend/sources/music_library/cover_identity.py
"""Which cover ids show the same picture.

A cover id is not a picture. An iPod's files each carry their own copy of the
album's cover, so Navidrome names one per track (``mf-<track id>``): measured
on an iPod album, every track answers the same bytes under a different id.
Published as is, the session's artwork changed URL at every "next", and every
client — the kiosk, Milo-Mac's Now Playing, the iPhone's lock screen — reloaded
the same image. A library whose cover sits beside the files names one per
album and never showed it.

So the source keeps the artwork it published while the next track's cover is
the same picture (``same_picture``), and this module answers that question
from the bytes: a digest per cover id, learnt in the background — the current
track's and its neighbours', so the answer is there before "next" is pressed.
Nothing waits on it: a cover not learnt yet is a different picture, which is
what every cover was before.
"""
import asyncio
import hashlib
import logging
from collections import OrderedDict
from typing import Awaitable, Callable, Dict, Iterable, Optional

from backend.shared.background import BackgroundTaskSet
from backend.sources.music_library.navidrome_client import NavidromeUnreachable

logger = logging.getLogger("source.music_library.cover_identity")

# Digests kept, most recently learnt last. A queue's neighbourhood is three
# ids at a time; this is many queues' worth, for a few kilobytes.
_KEPT = 256


class CoverIdentity:
    """Digests of cover bytes, keyed by Navidrome cover id."""

    def __init__(self, get_client: Callable[[], Awaitable[Optional[object]]]):
        self._get_client = get_client
        self._digests: "OrderedDict[str, str]" = OrderedDict()
        self._learning: Dict[str, asyncio.Task] = {}
        self._bg = BackgroundTaskSet(logger, "cover_identity")

    def same_picture(self, a: str, b: str) -> bool:
        """True when both covers were learnt and their bytes are the same."""
        digest = self._digests.get(a)
        return digest is not None and digest == self._digests.get(b)

    def learn(self, cover_ids: Iterable[Optional[str]]) -> None:
        """Digest these covers in the background, each once."""
        for cover_id in cover_ids:
            if not cover_id or cover_id in self._digests or cover_id in self._learning:
                continue
            task = self._bg.spawn(self._learn(cover_id), label="learn")
            if task is not None:
                self._learning[cover_id] = task

    async def _learn(self, cover_id: str) -> None:
        try:
            client = await self._get_client()
            if client is None:
                return
            cover = await client.get_cover_art(cover_id)
            if cover is None:
                # No art Navidrome serves (an album Milō looks up online, or
                # none at all): nothing to compare, so never "the same".
                return
            self._digests[cover_id] = hashlib.sha256(cover.data).hexdigest()
            while len(self._digests) > _KEPT:
                self._digests.popitem(last=False)
        except NavidromeUnreachable as exc:
            # Navidrome restarting: the cover is simply not learnt, and the
            # next publish asks again. Any other failure reaches the task
            # set's done callback, at ERROR.
            logger.info("Cover %s not learnt: %s", cover_id, exc)
        finally:
            self._learning.pop(cover_id, None)

    async def settle(self) -> None:
        """Wait for the digests in flight to end."""
        # Waits only: a failure is reported by the task set's done callback.
        while self._learning:
            await asyncio.wait(list(self._learning.values()))

    async def cleanup(self) -> None:
        await self._bg.cancel_all()
