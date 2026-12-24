"""The system of a satellite: a release written into its other slot, on its server's order.

A satellite runs on the same A/B card as the server (two system slots and a data
partition) and its system moves the same way: the release is written into the
slot that does not run (`milo-system-update install`, the server's own root
helper, shipped by this tree as a twin), booted once (`tryboot`), and kept only
once this app has held HOLD_S on it (`commit`); anything else brings the
firmware back to the slot that ran, which says so. Three orders, from the
server's Multiroom panel and its own server only (`server_secret.py`):

  update         the server's release, which carries a newer system
  repair         the server's release, this system's epoch, written again; the
                 unit is carried over and the data stays
  factory_reset  the server's release as on a new card: nothing of the unit is
                 carried, and the new slot's trial formats the data partition
                 (milo-data), so the speaker comes back as a fresh card does

The satellite downloads the slot pieces itself, from the release the server
names: 1.3 GB is not relayed through the server. It verifies them with its own
keys: the signed manifest against /etc/milo/release-signing.pub
(release_signature.py, a twin of the server's), then each piece against the
manifest's digest, before anything is written.

The order's state is JOURNAL_NAME under STATE_DIR (on data, read by both
slots): written before the install, read at every start of this app
(`settle`): on the slot that was written, the trial (committed by
`commit_if_on_trial` once HOLD_S held); on the slot the order left, the
firmware's way back, recorded as rolled_back. LAST_NAME keeps how the last
order ended, which the server waits on (`GET /api/system/slots`).
"""
import asyncio
import contextlib
import hashlib
import json
import logging
import re
import shutil
import time
from pathlib import Path
from typing import Optional

import aiohttp

from atomic_file import write_atomic
from release_signature import SIGNATURE_SUFFIX, UnverifiableRelease, verified_manifest

logger = logging.getLogger(__name__)

STATE_DIR = Path("/var/lib/milo-client")
JOURNAL_NAME = "system-update.json"
LAST_NAME = "system-last.json"
# Where milo-system-update reads the pieces from, on data. /var/lib/milo is
# milo-client's on a satellite (milo-first-boot hands it over).
DOWNLOAD_DIR = Path("/var/lib/milo/system-update")
SIGNING_KEY = Path("/etc/milo/release-signing.pub")
EPOCH_PATH = Path("/etc/milo/system-epoch")
SLOT_ID_PATH = Path("/etc/milo/slot-id")
CMDLINE_PATH = Path("/proc/cmdline")
BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")
HELPER = "/usr/local/bin/milo-system-update"
ROOT_PARTITIONS = (5, 6)
_ROOT_RE = re.compile(r"(?:^|\s)root=PARTUUID=[0-9a-fA-F]+-0*([0-9]+)(?:\s|$)")

ACTIONS = ("update", "repair", "factory_reset")
# Room left on data once both pieces are down.
MARGIN_BYTES = 512 * 1024 * 1024
DOWNLOAD_READ_TIMEOUT_S = 120
CHUNK = 1024 * 1024
# A release asset is served by GitHub's release host, and nowhere else.
RELEASE_URL_RE = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/releases/download/[\w.+-]+/[\w.+-]+")
DETAIL_MAX = 500
# The app update's trial, open while a pushed app is on trial
# (services/app_update.py TRIAL_NAME).
APP_TRIAL_NAME = "update-trial"

# Journal keys and steps.
KEY_ORDER = "order_id"
KEY_ACTION = "action"
KEY_TAG = "tag"
KEY_VERSION = "version"
KEY_PAYLOAD = "payload"
KEY_ORIGIN_ROOT = "origin_root"
KEY_TARGET_ROOT = "target_root"
KEY_TARGET_SLOT_ID = "target_slot_id"
KEY_STEP = "step"
KEY_TRYBOOT_BOOT = "tryboot_boot"
STEP_INSTALLED = "installed"
STEP_TRIAL = "trial"


def running_root() -> Optional[int]:
    try:
        matched = _ROOT_RE.search(CMDLINE_PATH.read_text())
    except OSError:
        return None
    return int(matched.group(1)) if matched else None


def running_epoch() -> int:
    try:
        text = EPOCH_PATH.read_text().strip()
    except OSError:
        return 0
    return int(text) if text.isdigit() else 0


def _read_json(path: Path) -> Optional[dict]:
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.error(f"Cannot read {path}: {e}")
        return None
    return value if isinstance(value, dict) else None


def _boot_id() -> Optional[str]:
    try:
        return BOOT_ID_PATH.read_text().strip() or None
    except OSError:
        return None


class Refused(Exception):
    """An order this satellite does not carry out; nothing moved."""


class SystemUpdateService:
    """The satellite's half of a system order (above)."""

    def __init__(self, identity_writer=None):
        self.phase: Optional[str] = None
        self._task: Optional[asyncio.Task] = None
        # Writes the app's identity (version, payload) once a new system holds:
        # what runs is then the release the server ordered.
        self._identity_writer = identity_writer

    # ── what the server reads ────────────────────────────────────────────────

    def state(self) -> dict:
        journal = _read_json(STATE_DIR / JOURNAL_NAME)
        return {
            "epoch": running_epoch(),
            "root": running_root(),
            "phase": self.phase,
            "order_id": journal.get(KEY_ORDER) if journal else None,
            "last": _read_json(STATE_DIR / LAST_NAME),
        }

    # ── the order ────────────────────────────────────────────────────────────

    def start(self, order: dict) -> None:
        """Check what can be checked at once, then run the order in the
        background: its download takes minutes. Raises Refused."""
        if self._task is not None and not self._task.done():
            raise Refused("a system order is already running")
        if (STATE_DIR / JOURNAL_NAME).exists():
            raise Refused("the previous system order is not closed yet")
        if (STATE_DIR / APP_TRIAL_NAME).exists():
            # The app's own trial would be judged on a slot the order leaves.
            raise Refused("an app update is on trial: it must hold first")
        if order["action"] not in ACTIONS:
            raise Refused(f"not a system order: {order['action']}")
        if not SLOT_ID_PATH.exists() or running_root() not in ROOT_PARTITIONS:
            raise Refused("this card holds one system: it is installed by flashing its image")
        if not RELEASE_URL_RE.fullmatch(order["manifest_url"]):
            raise Refused(f"not a release asset: {order['manifest_url']}")
        self.phase = "download"
        self._task = asyncio.create_task(self._run(order))

    async def _run(self, order: dict) -> None:
        try:
            await self._carry_out(order)
        except Exception as e:
            detail = " ".join(str(e).split())[:DETAIL_MAX]
            logger.error(f"The system order {order['action']} of {order['tag']} failed: {detail}")
            journal = await asyncio.to_thread(_read_json, STATE_DIR / JOURNAL_NAME)
            if journal is not None and journal.get(KEY_STEP) != STEP_TRIAL:
                # Nothing boots the slot it was writing: no later order may wait on it.
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(self._close_journal)
            await asyncio.to_thread(self._clear_downloads)
            await asyncio.to_thread(self._record, order, "failed", detail)
            self.phase = None

    async def _carry_out(self, order: dict) -> None:
        action, tag = order["action"], order["tag"]
        manifest_url = order["manifest_url"]
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None, sock_read=DOWNLOAD_READ_TIMEOUT_S),
        ) as session:
            manifest_bytes = await self._fetch(session, manifest_url)
            signature = await self._fetch(session, manifest_url + SIGNATURE_SUFFIX)
            try:
                manifest = await verified_manifest(manifest_bytes, signature, SIGNING_KEY, tag)
            except UnverifiableRelease as e:
                raise Refused(f"{tag} does not verify: {e}") from None
            system = manifest.system
            if system is None:
                raise Refused(f"{tag} publishes no system")
            epoch = running_epoch()
            if action == "update" and system.epoch <= epoch:
                raise Refused(f"{tag} carries system epoch {system.epoch}, not above this one's ({epoch})")
            if action == "repair" and system.epoch != epoch:
                raise Refused(f"{tag} carries system epoch {system.epoch}, not this one's ({epoch})")
            if action == "factory_reset" and system.epoch < epoch:
                raise Refused(f"{tag} carries system epoch {system.epoch}, below this one's ({epoch})")
            sizes = order["sizes"]
            compressed = [sizes.get(system.boot.name), sizes.get(system.root.name)]
            if not all(isinstance(size, int) and size > 0 for size in compressed):
                raise Refused(f"the order names no size for {tag}'s system pieces")
            await asyncio.to_thread(self._make_room, sum(compressed))

            base = manifest_url.rsplit("/", 1)[0]
            pieces = []
            for piece, announced in zip((system.boot, system.root), compressed):
                dest = DOWNLOAD_DIR / piece.name
                await self._download(session, f"{base}/{piece.name}", dest, piece.sha256, announced)
                pieces += [str(dest), piece.sha256, str(piece.size)]

        self.phase = "install"
        origin = running_root()
        target = ROOT_PARTITIONS[1] if origin == ROOT_PARTITIONS[0] else ROOT_PARTITIONS[0]
        journal = {
            KEY_ORDER: order["order_id"], KEY_ACTION: action, KEY_TAG: tag,
            KEY_VERSION: order.get("version"), KEY_PAYLOAD: order.get("payload"),
            KEY_ORIGIN_ROOT: origin, KEY_TARGET_ROOT: target, KEY_TARGET_SLOT_ID: None,
            KEY_STEP: "started", KEY_TRYBOOT_BOOT: None,
        }
        await asyncio.to_thread(self._write_journal, journal)
        flags = ["--factory-reset"] if action == "factory_reset" else []
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", HELPER, "install", *flags, *pieces,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        code, output = proc.returncode, out.decode(errors="replace")
        if code != 0:
            await asyncio.to_thread(self._close_journal)
            raise Refused(f"the new system could not be written: {_last_line(output) or output}")
        words = _last_line(output).split()
        if len(words) != 2 or words[0] != str(target):
            await asyncio.to_thread(self._close_journal)
            raise Refused(f"the system helper wrote another slot than p{target}: {output!r}")
        journal.update({KEY_TARGET_SLOT_ID: words[1], KEY_STEP: STEP_TRIAL, KEY_TRYBOOT_BOOT: _boot_id()})
        await asyncio.to_thread(self._write_journal, journal)
        await asyncio.to_thread(self._clear_downloads)

        self.phase = "restart"
        logger.info(f"{tag} written into p{target} ({action}): rebooting into it once")
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", HELPER, "tryboot",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        code, output = proc.returncode, out.decode(errors="replace")
        # Below 0, a signal: the reboot it asked for ended it first. The journal
        # stays, or the new slot could not commit; if this boot goes on after
        # all, settle() says so at the app's next start.
        if code > 0:
            # The slot is written and stays so; nothing boots it.
            raise_detail = f"the reboot into the new system was refused: {_last_line(output) or output}"
            logger.error(raise_detail)
            await asyncio.to_thread(self._close_journal)
            await asyncio.to_thread(self._record, order, "failed", raise_detail)
            self.phase = None

    @staticmethod
    async def _fetch(session: aiohttp.ClientSession, url: str) -> bytes:
        async with session.get(url) as response:
            if response.status != 200:
                raise Refused(f"{url.rsplit('/', 1)[-1]}: HTTP {response.status}")
            # To its end: one read() returns what has arrived, and half a
            # manifest does not verify.
            body = b""
            async for chunk in response.content.iter_chunked(8192):
                body += chunk
                if len(body) > 64 * 1024:
                    raise Refused(f"{url.rsplit('/', 1)[-1]} is larger than a manifest")
            return body

    @staticmethod
    async def _download(session, url: str, dest: Path, sha256: str, max_bytes: int) -> None:
        """`url` into `dest`, refused unless it is the file the signed
        manifest names. Bounded by the size the order announced."""
        digest = hashlib.sha256()
        written = 0
        async with session.get(url) as response:
            if response.status != 200:
                raise Refused(f"{dest.name}: HTTP {response.status}")
            with open(dest, "wb") as f:
                async for chunk in response.content.iter_chunked(CHUNK):
                    written += len(chunk)
                    if written > max_bytes:
                        raise Refused(f"{dest.name} is larger than its release lists it")
                    digest.update(chunk)
                    await asyncio.to_thread(f.write, chunk)
        if digest.hexdigest() != sha256:
            raise Refused(f"{dest.name} is not the file the signed manifest names (sha256)")

    def _make_room(self, compressed: int) -> None:
        DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        self._clear_downloads()
        free = shutil.disk_usage(DOWNLOAD_DIR).free
        if compressed + MARGIN_BYTES > free:
            raise Refused(f"Not enough free space: the system needs {(compressed + MARGIN_BYTES) >> 20} MB, "
                          f"{free >> 20} MB are free")

    @staticmethod
    def _clear_downloads() -> None:
        if DOWNLOAD_DIR.is_dir():
            for path in DOWNLOAD_DIR.iterdir():
                with contextlib.suppress(OSError):
                    path.unlink()

    # ── the journal ──────────────────────────────────────────────────────────

    @staticmethod
    def _write_journal(journal: dict) -> None:
        write_atomic(STATE_DIR / JOURNAL_NAME, json.dumps(journal) + "\n")

    @staticmethod
    def _close_journal() -> None:
        (STATE_DIR / JOURNAL_NAME).unlink(missing_ok=True)

    @staticmethod
    def _record(journal: dict, outcome: str, detail: Optional[str]) -> None:
        write_atomic(STATE_DIR / LAST_NAME, json.dumps({
            "order_id": journal.get(KEY_ORDER) or journal.get("order_id"),
            "action": journal.get(KEY_ACTION) or journal.get("action"),
            "tag": journal.get(KEY_TAG) or journal.get("tag"),
            "outcome": outcome,
            "detail": detail,
            "at": int(time.time()),
        }) + "\n")

    # ── the trial ────────────────────────────────────────────────────────────

    def settle(self) -> None:
        """At each start of this app: what a journal left by the order means
        on the slot that runs. Blocking."""
        journal = _read_json(STATE_DIR / JOURNAL_NAME)
        if journal is None:
            return
        root = running_root()
        if journal.get(KEY_STEP) != STEP_TRIAL:
            # Cut before its tryboot (a power cut while writing): the running
            # slot was never left, and the other was wiped or is half written.
            self._close_journal()
            self._clear_downloads()
            self._record(journal, "failed", "the system order stopped before its reboot")
            return
        if root == journal.get(KEY_ORIGIN_ROOT):
            self._close_journal()
            if _boot_id() == journal.get(KEY_TRYBOOT_BOOT):
                detail = "the reboot into the new system did not happen"
            else:
                detail = f"{journal.get(KEY_TAG)} did not hold its trial: the speaker came back to its system"
            logger.warning(f"System order {journal.get(KEY_ACTION)}: {detail}")
            self._record(journal, "rolled_back", detail)

    async def commit_if_on_trial(self) -> None:
        """Once this app has held HOLD_S: a slot on trial is made the one the
        firmware boots, and the app's identity becomes the release ordered."""
        journal = await asyncio.to_thread(_read_json, STATE_DIR / JOURNAL_NAME)
        if journal is None or journal.get(KEY_STEP) != STEP_TRIAL or running_root() != journal.get(KEY_TARGET_ROOT):
            return
        proc = await asyncio.create_subprocess_exec(
            "sudo", "-n", HELPER, "commit",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        code, output = proc.returncode, out.decode(errors="replace")
        if code != 0:
            # The firmware then brings the previous slot back at the deadline.
            logger.error(f"The new system could not be committed: {_last_line(output) or output}")
            return
        if self._identity_writer is not None and journal.get(KEY_VERSION) and journal.get(KEY_PAYLOAD):
            await asyncio.to_thread(self._identity_writer, journal[KEY_VERSION], journal[KEY_PAYLOAD])
        await asyncio.to_thread(self._record, journal, "committed", None)
        await asyncio.to_thread(self._close_journal)
        logger.info(f"System {journal.get(KEY_TAG)} committed ({journal.get(KEY_ACTION)})")


def _last_line(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else ""
