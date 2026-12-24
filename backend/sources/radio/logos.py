# backend/sources/radio/logos.py
"""
Station logos: every external station image, fetched once, checked, squared, kept.

A station's `favicon` is whatever someone typed into radio-browser's public
directory, and every client draws it through one route, `GET /api/radio/favicon`
— the kiosk, Milo-Mac, Milo-iOS (whose lock screen reads the session artwork,
which is that same route) and the stored favorites. So this is the one place
that decides what a logo is. Measured 2026-09-28 over the directory's 3000 most
played stations, what arrives there is:

- **A Wikimedia thumbnail at a width Wikimedia no longer serves.** Hotlinked
  thumbnails must use a standard width (T414805, https://w.wiki/GHai) and
  everything else answers 400 — France Culture, FIP, France Musique, Mouv' all
  carry `1024px-`. `repair_url` rounds the width up to one that is served.
- **An image in a format one client cannot draw.** iOS draws neither WebP nor
  SVG; Wikimedia hands out WebP to whoever advertises it. Every logo, an SVG
  included (rasterized here by cairosvg — see `_rasterize_svg`), is therefore stored once as WebP and served as JPEG to a caller
  that does not ask for WebP, as `/api/radio/images/` already does for uploads.
- **Something that is not an image at all.** A page answering 200 with HTML, a
  16 px icon. Re-served from Milō's origin, the first would render foreign HTML
  on `milo.local`; drawn full-screen, the second is a smear. Neither passes:
  the route answers 204 and every client falls back to the station's generated
  avatar.
- **A wide logo.** Every renderer fills a square with `object-fit: cover`,
  which cut the sides off one logo in ten. A logo is padded to a square here,
  once, for all of them.
- **A transparent logo.** One in three; drawn on a dark surface, a dark one
  vanishes, and drawn on white a white one does. Each is flattened here onto
  the ground its own ink reads on (`_backdrop`).

A dead host used to cost a 5 s timeout on every render, for every client. An
answer that settles the question — a logo, or a server saying there is none —
is now kept on disk; a transport failure is not, since an offline unit would
otherwise remember every logo as missing.
"""
import asyncio
import contextlib
import hashlib
import io
import ipaddress
import logging
import re
import socket
import sys
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import aiofiles
import aiohttp
from PIL import Image, ImageChops, ImageStat

from backend.config.constants import RADIO_COVERS_DIR, RADIO_LOGOS_DIR
from backend.shared.background import BackgroundTaskSet
from backend.shared.decorators import handle_errors
from backend.shared.persistence import write_bytes_atomically
from backend.sources.radio.data import ImageManager, encode_jpeg, encode_webp, flatten, has_alpha

logger = logging.getLogger("source.radio.logos")

# The widths Wikimedia serves to a hotlink; any other answers 400.
WIKIMEDIA_WIDTHS = (20, 40, 60, 120, 250, 330, 500, 960, 1280, 1920, 3840)
# Past this a logo only costs bytes: it is downscaled to MAX_DIMENSIONS anyway.
WIKIMEDIA_MAX_WIDTH = 1280
# What an SVG original is rasterized at by Wikimedia on our behalf.
WIKIMEDIA_SVG_WIDTH = 960

_WIKIMEDIA_THUMB = re.compile(
    r"^(https?://upload\.wikimedia\.org/wikipedia/[^/]+/thumb/[0-9a-f]/[0-9a-f]{2}/[^/]+/"
    r"(?:lang[a-z-]+-)?)(\d+)(px-[^/?#]+)$"
)
_WIKIMEDIA_SVG = re.compile(
    r"^(https?://upload\.wikimedia\.org/wikipedia/[^/]+)/([0-9a-f]/[0-9a-f]{2})/([^/?#]+\.svg)$",
    re.IGNORECASE,
)

MAX_REDIRECTS = 3
FETCH_TIMEOUT_S = 5
# Wikimedia answers `429 Retry-After: 1` on a thumbnail it has not rendered
# yet; waiting that second once is what turns it into a logo.
MAX_RETRY_AFTER_S = 2
MAX_BYTES = ImageManager.MAX_FILE_SIZE_BYTES
# Below this a logo upscales into a smear; the generated avatar reads better.
MIN_LOGO_PX = 48
# What a decode may cost in memory, two at once in a backend capped at 512 MB:
# a flat 13000x13000 PNG weighs 500 KB and decodes to 676 MB.
MAX_LOGO_PIXELS = 25_000_000
# Decodes, resizes and encodes (or renders an SVG) at once. A search page opens ~40 uncached logos
# together; unbounded, that is every core of the Pi busy with PIL while the
# multiroom stream needs it.
PIL_CONCURRENCY = 2

# The two grounds a transparent logo is flattened onto: white, unless its ink
# is light (mean relative luminance past LIGHT_INK) and sparse (under
# SPARSE_INK of the square) — white text on nothing, which white would erase.
# A dense light logo is a tile with rounded corners: white extends it
# seamlessly. Calibrated 2026-10-02 against the ~500 transparent logos of a
# unit's cache. The dark ground is the frontend's --color-background-contrast.
LIGHT_BACKDROP = (255, 255, 255)
DARK_BACKDROP = (0x18, 0x1D, 0x1E)
LIGHT_INK = 0.45
SPARSE_INK = 0.6
# sRGB → linear light, the scale relative luminance is defined on.
_LINEAR = [round(255 * ((v / 255) / 12.92 if v <= 10 else ((v / 255 + 0.055) / 1.055) ** 2.4))
           for v in range(256)]

# An SVG is a program for its renderer: nested <use> multiplies the work at
# each level (a 1.2 KB file measured 14 s of CPU on the Pi at 1024 px), and a
# thread cannot be stopped. It is drawn in a niced child process, killed past
# this — a real logo took 0.23 s, plus 0.38 s to start the child.
SVG_RENDER_TIMEOUT_S = 5
# cairosvg's default (unsafe=False) fetches nothing an SVG references but a
# data: URL — no host on the network, no file on the unit.
_SVG_RENDERER = (
    "import os, sys, cairosvg; os.nice(10); "
    "sys.stdout.buffer.write(cairosvg.svg2png(bytestring=sys.stdin.buffer.read(), "
    "output_width={0}, output_height={1}))"
).format(*ImageManager.MAX_DIMENSIONS)

LOGO_TTL_S = 30 * 24 * 3600
MISS_TTL_S = 6 * 3600

# What the cache may hold on the SD card, logos, renditions and misses together.
# The route answers a plain `<img>` from any page open on the LAN, so the URLs
# it is asked about are not bounded; past either bound the oldest written goes
# (a read keeps its mtime, which is the TTL's clock). Measured 2026-11-03:
# 2.3 MB in 267 files.
CACHE_MAX_BYTES = 64 * 1024 * 1024
CACHE_MAX_FILES = 2000

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

# A browser-like header set: many station hosts sit behind a WAF (Akamai,
# Cloudflare) that rejects a request carrying only a bare User-Agent. `Accept`
# is the exception to the mimicry: it does not name WebP, so Wikimedia answers
# PNG instead of a format the JPEG rendition would have to undo.
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "image/png,image/jpeg,image/svg+xml,image/*;q=0.8,*/*;q=0.5",
    "Accept-Language": "en-US,en;q=0.9",
    "Accept-Encoding": "gzip, deflate",
    "Sec-Fetch-Dest": "image",
    "Sec-Fetch-Mode": "no-cors",
    "Sec-Fetch-Site": "cross-site",
}


def repair_url(url: str) -> str:
    """The URL a logo is actually served at.

    A Wikimedia thumbnail's width is rounded up to the next width Wikimedia
    serves; an SVG original becomes its PNG rendering, which every client can
    draw. Any other URL is returned unchanged.
    """
    url = url.strip()
    thumb = _WIKIMEDIA_THUMB.match(url)
    if thumb:
        wanted = min(int(thumb.group(2)), WIKIMEDIA_MAX_WIDTH)
        width = next(w for w in WIKIMEDIA_WIDTHS if w >= wanted)
        return f"{thumb.group(1)}{width}{thumb.group(3)}"
    svg = _WIKIMEDIA_SVG.match(url)
    if svg:
        base, hashed, name = svg.groups()
        return f"{base}/thumb/{hashed}/{name}/{WIKIMEDIA_SVG_WIDTH}px-{name}.png"
    return url


async def target_allowed(url: str) -> bool:
    """False when `url` is not http(s), or names an address on this LAN.

    The URL comes from a public directory anyone may add to, so without this the
    route is a request-forgery primitive: a station naming
    `http://192.168.1.1/` would make this appliance fetch it. Checked on every
    redirect hop, so a public host cannot bounce the fetch onto the LAN, and
    held again by `_GlobalOnlyResolver` on the answer the connection uses, so a
    name cannot rebind onto the LAN between the check and the connect.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.hostname:
        return False
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            parsed.hostname, None, type=socket.SOCK_STREAM
        )
    except (OSError, UnicodeError):
        return False
    return _all_global(info[4][0] for info in infos)


def _all_global(hosts: Iterable[str]) -> bool:
    """True when there is an address and every one is on the public internet."""
    hosts = list(hosts)
    if not hosts:
        return False
    for host in hosts:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return False
        # `is_global` is the one predicate that covers loopback, RFC1918,
        # link-local and the 100.64/10 carrier-grade NAT range.
        if not address.is_global:
            return False
    return True


class _GlobalOnlyResolver(aiohttp.abc.AbstractResolver):
    """aiohttp's threaded resolver, refusing what `target_allowed` refuses.

    The check and the connection each ask DNS, and a name answered with a TTL
    of 0 can be public for the first and on this LAN for the second: the rule
    must judge the answer the connection uses. aiohttp skips the resolver for an
    address literal, which cannot rebind and is left to `target_allowed`.
    """

    def __init__(self) -> None:
        self._inner = aiohttp.ThreadedResolver()

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> List[aiohttp.abc.ResolveResult]:
        results = await self._inner.resolve(host, port, family)
        if not _all_global(result["host"] for result in results):
            raise OSError(f"{host} resolves off the public internet")
        return results

    async def close(self) -> None:
        await self._inner.close()


class _NoAnswer(Exception):
    """The logo's host could not be asked: refused target, unreachable, timed out.

    Kept apart from a host that answered "no", because only the latter is worth
    remembering — an offline unit would otherwise cache every logo as missing.
    """


def _retry_delay(header: Optional[str]) -> Optional[float]:
    """The wait a 429 asks for, if it is one worth making."""
    try:
        delay = float(header) if header is not None else None
    except ValueError:
        return None
    if delay is None or not 0 <= delay <= MAX_RETRY_AFTER_S:
        return None
    return delay


async def _download(url: str) -> Optional[bytes]:
    """The body the host serves for `url`, or None when it answers without one.

    Raises _NoAnswer when the host could not be asked at all.
    """
    target = url
    hops = 0
    retried = False
    try:
        connector = aiohttp.TCPConnector(resolver=_GlobalOnlyResolver())
        async with aiohttp.ClientSession(connector=connector) as session:
            while True:
                if not await target_allowed(target):
                    raise _NoAnswer(f"refused target {target}")
                async with session.get(
                    target,
                    timeout=aiohttp.ClientTimeout(total=FETCH_TIMEOUT_S),
                    allow_redirects=False,
                    headers=_HEADERS,
                ) as resp:
                    if resp.status in _REDIRECT_STATUSES:
                        location = resp.headers.get("Location")
                        hops += 1
                        if not location or hops > MAX_REDIRECTS:
                            return None
                        target = urljoin(target, location)
                        continue
                    if resp.status == 429 and not retried:
                        delay = _retry_delay(resp.headers.get("Retry-After"))
                        if delay is not None:
                            retried = True
                            await asyncio.sleep(delay)
                            continue
                    if resp.status == 429 or resp.status >= 500:
                        # Busy or broken for now is not "no logo": asking
                        # again later may work.
                        raise _NoAnswer(f"HTTP {resp.status}")
                    if resp.status != 200:
                        return None
                    # Chunk by chunk to the end: `content.read(n)` answers with
                    # whatever has arrived so far, which truncated real logos.
                    body = bytearray()
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        body += chunk
                        if len(body) > MAX_BYTES:
                            return None
                    return bytes(body)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
        raise _NoAnswer(str(e) or type(e).__name__) from e


def _is_svg(body: bytes) -> bool:
    """An SVG document, whatever precedes its root: an XML declaration, a
    generator comment, a doctype. A page that merely inlines one has `<html`."""
    head = body[:4096].lower()
    return b"<svg" in head and b"<html" not in head


def _border_fill(image: Image.Image) -> Tuple[int, ...]:
    """What to pad a logo with so the padding reads as its own background.

    Transparent when any border pixel is — `_backdrop` then chooses the ground
    for the padding and the logo alike. Otherwise the border's mean color,
    which extends a flat background seamlessly.
    """
    w, h = image.size
    strips = [
        image.crop((0, 0, w, 1)), image.crop((0, h - 1, w, h)),
        image.crop((0, 0, 1, h)), image.crop((w - 1, 0, w, h)),
    ]
    stats = [(ImageStat.Stat(s), s.width * s.height) for s in strips]
    if image.mode == "RGBA" and min(st.extrema[3][0] for st, _ in stats) < 250:
        return (0, 0, 0, 0)
    total = sum(n for _, n in stats)
    rgb = tuple(round(sum(st.mean[band] * n for st, n in stats) / total) for band in range(3))
    return rgb + (255,) if image.mode == "RGBA" else rgb


def _square(image: Image.Image) -> Image.Image:
    w, h = image.size
    if w == h:
        return image
    image = image.convert("RGBA" if has_alpha(image) else "RGB")
    side = max(w, h)
    canvas = Image.new(image.mode, (side, side), _border_fill(image))
    canvas.paste(image, ((side - w) // 2, (side - h) // 2))
    return canvas


def _backdrop(image: Image.Image) -> Tuple[int, int, int]:
    """The ground a transparent RGBA logo reads on (see LIGHT_INK)."""
    alpha = image.getchannel("A")
    coverage = ImageStat.Stat(alpha).mean[0] / 255
    if coverage == 0 or coverage >= SPARSE_INK:
        return LIGHT_BACKDROP
    linear = Image.merge("RGB", [band.point(_LINEAR) for band in image.convert("RGB").split()])
    luminance = linear.convert("L", matrix=(0.2126, 0.7152, 0.0722, 0))
    ink = ImageStat.Stat(ImageChops.multiply(luminance, alpha)).mean[0] / 255 / coverage
    return DARK_BACKDROP if ink > LIGHT_INK else LIGHT_BACKDROP


async def _rasterize_svg(body: bytes) -> Optional[bytes]:
    """The SVG as a PNG filling a MAX_DIMENSIONS square, centered, aspect kept
    — or None if it does not render within SVG_RENDER_TIMEOUT_S."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _SVG_RENDERER,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        png, _ = await asyncio.wait_for(proc.communicate(body), SVG_RENDER_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.warning("Station logo SVG took over %d s to render, refused", SVG_RENDER_TIMEOUT_S)
        return None
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return png if proc.returncode == 0 else None


def _process(body: bytes) -> Optional[bytes]:
    """The raster body as a stored logo (WebP), or None if it is not one.

    Blocking (PIL): call via `to_thread`.
    """
    try:
        with Image.open(io.BytesIO(body)) as source:
            if source.width * source.height > MAX_LOGO_PIXELS:
                return None
            source.load()
            if min(source.size) < MIN_LOGO_PX:
                return None
            source.thumbnail(ImageManager.MAX_DIMENSIONS, Image.Resampling.LANCZOS)
            image = _square(source.copy())
        if has_alpha(image):
            image = image.convert("RGBA")
            image = flatten(image, _backdrop(image))
        return encode_webp(image)
    except Exception as e:
        # Bytes from any host on the internet: PIL's decoders answer a malformed
        # file with OSError, EOFError, SyntaxError, struct.error, IndexError…
        # Whatever it is, it is not a logo — and it must not become a 500.
        logger.debug("Undecodable station logo: %s: %s", type(e).__name__, e)
        return None


class StationLogos:
    """The disk cache behind `GET /api/radio/favicon`, keyed by repaired URL."""

    LOGOS_DIR: Path = RADIO_LOGOS_DIR

    def __init__(self) -> None:
        self.logger = logger
        # One fetch per logo however many tiles ask for it at once.
        self._inflight: Dict[str, asyncio.Task] = {}
        self._bg = BackgroundTaskSet(logger, "radio_logos")
        self._pil = asyncio.Semaphore(PIL_CONCURRENCY)
        # One writer at a time, or two could each count the room the other takes.
        self._room = asyncio.Lock()

    @handle_errors(default=None)
    async def initialize(self) -> None:
        """Create the directory and drop what has expired.

        A cache that cannot sweep is no reason for radio not to start: the
        fetch path creates the directory again on its first write.
        """
        await asyncio.to_thread(self._sweep)

    def _sweep(self) -> None:
        self.LOGOS_DIR.mkdir(parents=True, exist_ok=True)
        for path in self.LOGOS_DIR.iterdir():
            ttl = MISS_TTL_S if path.suffix == ".miss" else LOGO_TTL_S
            if path.suffix == ".tmp" or not self._fresh(path, ttl):
                path.unlink(missing_ok=True)

    async def _store(self, path: Path, data: bytes) -> None:
        """Write one cache file, within the cache's bounds."""
        async with self._room:
            await asyncio.to_thread(self._make_room, path, len(data))
            await write_bytes_atomically(path, data)

    def _make_room(self, path: Path, size: int) -> None:
        """Evict the oldest written files until `size` more bytes at `path` fit.

        A temp file is a write in flight, counted once it lands; `path` itself
        is about to be replaced, so what it holds now is not counted. The other
        files of the same logo are counted but kept: a rendition written must
        not evict the logo it renders.
        """
        self.LOGOS_DIR.mkdir(parents=True, exist_ok=True)
        entries = []
        for entry in self.LOGOS_DIR.iterdir():
            if entry.suffix == ".tmp" or entry == path:
                continue
            with contextlib.suppress(FileNotFoundError):
                stat = entry.stat()
                entries.append((stat.st_mtime, entry, stat.st_size))
        entries.sort()
        count = len(entries) + 1
        total = sum(size for _, _, size in entries) + size
        for _, entry, entry_size in entries:
            if count <= CACHE_MAX_FILES and total <= CACHE_MAX_BYTES:
                break
            if entry.stem == path.stem:
                continue
            entry.unlink(missing_ok=True)
            count -= 1
            total -= entry_size

    async def cleanup(self) -> None:
        """Cancel the fetches in flight (backend teardown)."""
        await self._bg.cancel_all()

    @staticmethod
    def _fresh(path: Path, ttl: float) -> bool:
        try:
            return time.time() - path.stat().st_mtime < ttl
        except FileNotFoundError:
            return False

    async def get(self, url: str, accept: str) -> Optional[Tuple[bytes, str]]:
        """The logo for `url` as (bytes, media type) the caller can draw, or None.

        `accept` is the caller's own Accept header: a browser names WebP,
        iOS's URLSession sends `*/*` and cannot draw it.
        """
        repaired, key = self._keyed(url)
        data = await self._entry(key, repaired)
        if data is None:
            return None
        if "image/webp" in accept:
            return data, "image/webp"
        return await self._jpeg(key, data), "image/jpeg"

    @staticmethod
    def _keyed(url: str) -> Tuple[str, str]:
        repaired = repair_url(url)
        return repaired, hashlib.sha256(repaired.encode()).hexdigest()

    def warm(self, url: str) -> None:
        """Fetch `url` into the cache now, for a caller that will ask soon.
        Free when it is there already or on its way."""
        repaired, key = self._keyed(url)
        if key in self._inflight or self._fresh(self.LOGOS_DIR / f"{key}.webp", LOGO_TTL_S):
            return
        self._bg.spawn(self._entry(key, repaired), label="warm")

    async def _entry(self, key: str, url: str) -> Optional[bytes]:
        path = self.LOGOS_DIR / f"{key}.webp"
        if self._fresh(path, LOGO_TTL_S):
            # Expired and swept under us: fetch it again.
            with contextlib.suppress(FileNotFoundError):
                async with aiofiles.open(path, "rb") as f:
                    return await f.read()
        if self._fresh(self.LOGOS_DIR / f"{key}.miss", MISS_TTL_S):
            return None

        task = self._inflight.get(key)
        if task is None:
            task = self._bg.spawn(self._resolve(key, url), label="fetch")
            if task is None:
                return None
            self._inflight[key] = task
            task.add_done_callback(lambda _, k=key: self._inflight.pop(k, None))
        # Shielded: a client that gives up leaves the fetch to finish for the next.
        return await asyncio.shield(task)

    async def _resolve(self, key: str, url: str) -> Optional[bytes]:
        try:
            body = await _download(url)
        except _NoAnswer as e:
            logger.debug("Station logo %s not reachable, not remembered: %s", url, e)
            return None

        data = None
        async with self._pil:
            if body and _is_svg(body):
                body = await _rasterize_svg(body)
            if body:
                data = await asyncio.to_thread(_process, body)
        try:
            if data is None:
                logger.debug("Station logo %s is not a usable image", url)
                await self._store(self.LOGOS_DIR / f"{key}.miss", b"")
            else:
                await self._store(self.LOGOS_DIR / f"{key}.webp", data)
                # A rendition of the previous version must not outlive it.
                (self.LOGOS_DIR / f"{key}.jpg").unlink(missing_ok=True)
                (self.LOGOS_DIR / f"{key}.miss").unlink(missing_ok=True)
        except OSError as e:
            logger.warning("Could not cache station logo %s: %s", url, e)
        return data

    async def _jpeg(self, key: str, webp: bytes) -> bytes:
        path = self.LOGOS_DIR / f"{key}.jpg"
        with contextlib.suppress(FileNotFoundError):
            async with aiofiles.open(path, "rb") as f:
                return await f.read()

        def _convert() -> bytes:
            with Image.open(io.BytesIO(webp)) as image:
                return encode_jpeg(image)

        async with self._pil:
            jpeg = await asyncio.to_thread(_convert)
        try:
            await self._store(path, jpeg)
        except OSError as e:
            logger.warning("Could not keep JPEG rendition %s: %s", path.name, e)
        return jpeg


class TrackCovers(StationLogos):
    """The disk cache behind `GET /api/radio/covers/{id}`: Radio France song
    covers, kept like logos — checked, stored WebP, a JPEG for iOS — in their
    own directory, so a day of songs does not evict the stations' logos."""

    LOGOS_DIR: Path = RADIO_COVERS_DIR
