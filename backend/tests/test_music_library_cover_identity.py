# backend/tests/test_music_library_cover_identity.py
"""CoverIdentity: whether two Navidrome cover ids show the same picture.

What the session's artwork is held by (test_music_library_source.py drives it
through "next"); here, the answers it must never give. A cover with no bytes, or
one Navidrome did not answer for, is never "the same" as anything — holding the
previous cover over a track nothing proved alike would show the wrong record.
"""
import logging

from backend.sources.music_library.cover_identity import CoverIdentity
from backend.sources.music_library.navidrome_client import CoverArt, NavidromeUnreachable


class _Navidrome:
    def __init__(self, covers, unreachable=()):
        self.covers = covers
        self.unreachable = set(unreachable)
        self.asked = []

    async def get_cover_art(self, cover_id, size=None):
        self.asked.append(cover_id)
        if cover_id in self.unreachable:
            raise NavidromeUnreachable("getCoverArt")
        data = self.covers.get(cover_id)
        return CoverArt(data, "image/jpeg", True) if data is not None else None


def _identity(navidrome):
    async def get_client():
        return navidrome
    return CoverIdentity(get_client)


async def test_same_bytes_are_one_picture_and_other_bytes_are_not():
    identity = _identity(_Navidrome({"mf-1": b"a", "mf-2": b"a", "mf-3": b"b"}))
    identity.learn(["mf-1", "mf-2", "mf-3"])
    await identity.settle()

    assert identity.same_picture("mf-1", "mf-2")
    assert not identity.same_picture("mf-1", "mf-3")


async def test_a_cover_with_no_bytes_is_never_the_same():
    """Two covers Navidrome has no art for must not match each other."""
    identity = _identity(_Navidrome({}))
    identity.learn(["al-1", "al-2"])
    await identity.settle()

    assert not identity.same_picture("al-1", "al-2")


async def test_each_cover_is_asked_once():
    """Learnt on every publish (each playhead tick): one fetch per cover."""
    navidrome = _Navidrome({"mf-1": b"a"})
    identity = _identity(navidrome)
    identity.learn(["mf-1", "mf-1"])
    identity.learn(["mf-1"])
    await identity.settle()
    identity.learn(["mf-1"])
    await identity.settle()

    assert navidrome.asked == ["mf-1"]


async def test_navidrome_restarting_stays_below_error_and_is_asked_again(caplog):
    """Navidrome restarting is not a fault (no banner), and the cover is
    learnt at the next publish once it answers."""
    navidrome = _Navidrome({"mf-1": b"a", "mf-2": b"a"}, unreachable={"mf-1"})
    identity = _identity(navidrome)
    with caplog.at_level(logging.INFO, logger="source.music_library.cover_identity"):
        identity.learn(["mf-1", "mf-2"])
        await identity.settle()
    assert not identity.same_picture("mf-1", "mf-2")
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    navidrome.unreachable.clear()
    identity.learn(["mf-1"])
    await identity.settle()
    assert identity.same_picture("mf-1", "mf-2")
