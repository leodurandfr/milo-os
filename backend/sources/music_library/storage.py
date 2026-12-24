# backend/sources/music_library/storage.py
"""USB storage layer for the Music Library source.

Navidrome indexes whatever is mounted under /media/milo but never mounts anything
itself — that is this module's job. ``StorageManager`` watches the ``block``
subsystem with pyudev (unprivileged, the analog of the CD disc-watcher), mounts
each USB partition read-only under the mount root through the ``milo-mount``
privileged helper, and asks Navidrome to rescan. On removal it unmounts through
``milo-umount`` and asks for no scan: the key keeps its library and its index
for when it comes back (see ``_unmount``).

The watcher runs for the whole backend lifetime, independent of playback: a key
plugged in while another source plays is mounted all the same. Navidrome is not
always on — it runs exactly while the dock enables Music Library
(``MusicLibrarySource.set_catalog_running``) — so what is mounted is indexed
only while the catalog runs.

SMB/NFS network shares are handled alongside. Unlike USB there is no hotplug event to
rediscover them, so their config is persisted (MusicLibraryDataService) and the
source replays it at boot via :meth:`mount_share`. The same milo-mount helper
mounts them read-only under the mount root; CIFS credentials are handed to it on
stdin (never argv) and it persists them to a root-only cred file the milo backend
cannot read.

Fail-open throughout: no udev (a dev host without libudev), no sudoers rule, or
Navidrome not provisioned yet must degrade to "auto-mount disabled" and log,
never crash the backend.
"""
import asyncio
import contextlib
import logging
import os
import re
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from backend.config.constants import (
    MILO_MOUNT_CMD,
    MILO_UMOUNT_CMD,
    MUSIC_LIBRARY_MOUNT_ROOT,
)
from backend.shared.background import BackgroundTaskSet
from backend.sources.music_library.navidrome_client import NavidromeClient, ScanRequest

logger = logging.getLogger("source.music_library.storage")

# How the manager reaches the catalog: the source's shared-client accessor, which
# returns None until Navidrome's cred file exists.
NavidromeProvider = Callable[[], Awaitable[Optional[NavidromeClient]]]

# Called after every mount/unmount, before the rescan, so the layer above can
# bring Navidrome's libraries in line with the new set of storage spaces (a
# library must exist before the scan that fills it).
StorageChangedHook = Callable[[], Awaitable[None]]

# Called once Navidrome is scanning on Milō's behalf: a scan Milō asked for was
# accepted, or one already running holds back the scan a mount is owed (see
# request_scan). Never before — a watcher told before the request reads "no
# scan" and goes back to sleep, which is how the add-share wizard concluded
# "no music in this folder" while its scan had not even started.
ScanningHook = Callable[[], Awaitable[None]]

# The Navidrome library ids a scan names: those of the storage spaces mounted
# now, so an unplugged key keeps its index without being walked. None when
# Navidrome could not be asked; an empty list when nothing is mounted.
ScanTargetsHook = Callable[[], Awaitable[Optional[List[int]]]]

# Called once Navidrome accepted a scan of the given libraries (the mounted
# ones): a storage space that came back needs what the scan does not do for it,
# its covers — see navidrome_artwork.py, the one production hook.
ScanRequestedHook = Callable[[NavidromeClient, List[int]], Awaitable[object]]

# Filesystems worth mounting — mirrors milo-mount's allowlist. The helper is the
# real security boundary and re-validates independently; this is only a fast
# pre-filter so we don't shell out for a partition Navidrome couldn't read anyway.
_MOUNTABLE_FSTYPES = frozenset(
    {"vfat", "exfat", "ntfs", "ext2", "ext3", "ext4", "hfsplus"}
)

# Filesystem labels of a Raspberry Pi system disk, never a music storage: a card
# or a key carrying a MilOS (or Raspberry Pi OS) image, plugged in through a USB
# reader to be flashed or inspected, shows its boot and system slots (`bootfs`,
# `rootfs` — pi-gen's names), the A/B image's `AUTOBOOT` and MilOS's
# `milo-data`. Mounted, each became a storage space of its own in the library,
# and `rootfs` was indexed for the sample files it carries. Compared casefolded,
# since a FAT label may come back upper-cased.
_SYSTEM_PARTITION_LABELS = frozenset({"bootfs", "rootfs", "autoboot", "milo-data"})

# Ceiling on a single mount/unmount helper call (a hang must not wedge the
# monitor). It must outlast milo-mount's worst case, because killing sudo does
# not stop the root helper under it: a CIFS share is a reachability probe of up
# to PROBE_TIMEOUT (5 s), then two mount attempts in series of NET_MOUNT_TIMEOUT
# (20 s) each, so a shorter bound answered "not mounted" for a share that
# mounted seconds later and was then never scanned.
_HELPER_TIMEOUT_S = 50.0

# Cadence and ceiling for waiting out a scan that was already running when a
# mount landed (see _scan_when_idle). Past the ceiling the mount is left to
# the periodic backstop (shares.py, every **6h**) — so giving up early is not the
# cheap "within the hour" this used to claim.
#
# The ceiling has to outlast a first index, because that is the scan a second
# mount most often lands behind. Measured on the unit 2026-09-02: indexing a
# 10 069-track iPod took 18m12s, against a 600 s ceiling — the waiter gave up
# nine minutes before the scan it was waiting for ended, and would have dropped
# a key plugged in meanwhile to the 6-hourly backstop.
_SCAN_WAIT_POLL_S = 5.0
_SCAN_WAIT_CEILING_S = 1800.0


_MOUNTINFO = Path("/proc/self/mountinfo")

# The kernel's mount table escapes these four bytes of a mountpoint as octal
# (\040 for a space); milo-mount and milo-umount escape their target the same way.
_MOUNT_TABLE_ESCAPE_RE = re.compile(r"\\(040|011|012|134)")


def mount_table_targets(mountinfo: str) -> List[str]:
    """The mountpoints a ``/proc/self/mountinfo`` text lists, unescaped.

    Read from the table and never by a stat of the target, which fails (after
    ~10 s) on a dead network share. The one notion of "mounted" the backend and
    the two helpers share.
    """
    targets = []
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        targets.append(
            _MOUNT_TABLE_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 8)), fields[4])
        )
    return targets


def _mounted_paths() -> set:
    """The mountpoints the kernel's mount table lists right now.

    Raises OSError when the table cannot be read: "nothing is mounted" is a
    different answer, and the one that would send a mounted share to milo-umount.
    """
    with open(_MOUNTINFO, "r", encoding="utf-8", errors="ignore") as fh:
        return set(mount_table_targets(fh.read()))


def _leftover_mountpoints(root: Path) -> List[str]:
    """The empty, unmounted directories directly under ``root``, sorted.

    An entry the table lists is skipped before anything stats it: on a dead CIFS
    share a stat blocks ~10 s. An entry that cannot be listed is skipped; raises
    OSError when the root or the table cannot be read.
    """
    mounted = _mounted_paths()
    leftovers = []
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.path in mounted or not entry.is_dir(follow_symlinks=False):
                continue
            try:
                empty = not os.listdir(entry.path)
            except OSError as exc:
                logger.warning("Leftover mountpoint %s not checked: %s", entry.path, exc)
                continue
            if empty:
                leftovers.append(entry.path)
    return sorted(leftovers)


class StorageManager:
    """Keeps /media/milo in sync with the USB drives that are plugged in.

    Owns a pyudev monitor thread (started in :meth:`initialize`, stopped in
    :meth:`cleanup`) and a devnode→volume map so a ``remove`` event can unmount
    the right target. All mount/unmount go through the milo-mount / milo-umount
    sudoers helpers; the layer above is notified and Navidrome told to rescan
    after every change.
    """

    def __init__(
        self,
        navidrome_provider: NavidromeProvider,
        on_storage_changed: StorageChangedHook,
        on_scanning: ScanningHook,
        scan_targets: ScanTargetsHook,
        *,
        on_scan_requested: Optional[ScanRequestedHook] = None,
    ) -> None:
        self.logger = logger
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._observer = None  # pyudev.MonitorObserver (monitor thread)
        # The catalog client is owned by the source and shared, not rebuilt here:
        # a second instance would keep its own aiohttp session and miss the
        # auth-recovery path that drops a stale client on a rotated cred file.
        self._navidrome_provider = navidrome_provider
        self._on_storage_changed = on_storage_changed
        self._on_scanning = on_scanning
        self._scan_targets = scan_targets
        self._on_scan_requested = on_scan_requested
        # Serializes mount/unmount so concurrent hotplug events can't race on the
        # mountpoint table or the helpers.
        self._lock = asyncio.Lock()
        # devnode (/dev/sda1) -> {mountpoint, uuid, label}  [USB]. The filesystem
        # UUID is carried because it is the only stable identity of a key: the
        # mountpoint follows the (renameable) filesystem label, and gains a suffix
        # when two keys collide on one.
        self._mounts: Dict[str, Dict[str, str]] = {}
        # share id -> mountpoint (/media/milo/<id>)  [network shares]
        self._share_mounts: Dict[str, str] = {}
        # A rescan owed to a mount that landed while another scan was running,
        # and the lock that keeps two mounts from each starting their own waiter.
        self._deferred_scan: Optional[asyncio.Task] = None
        # The after-scan step (scan_accepted): spawned, never awaited by a mount.
        self._bg = BackgroundTaskSet(self.logger, "storage")
        self._scan_lock = asyncio.Lock()

    async def initialize(self) -> bool:
        """Remove the mountpoints a shutdown left empty, mount any USB drive
        already present, then start the hotplug monitor.

        Returns False (auto-mount disabled) when udev is unavailable — e.g. a dev
        host without libudev — so the backend keeps running, just without USB.
        """
        self._loop = asyncio.get_running_loop()
        await self._remove_leftover_mountpoints()

        try:
            import pyudev
        except Exception as exc:
            self.logger.warning("pyudev unavailable, USB auto-mount disabled: %s", exc)
            return False

        try:
            context = pyudev.Context()
        except Exception as exc:
            self.logger.warning(
                "udev context unavailable, USB auto-mount disabled: %s", exc
            )
            return False

        await self._mount_present_devices(context)

        try:
            monitor = pyudev.Monitor.from_netlink(context)
            monitor.filter_by("block")
            self._observer = pyudev.MonitorObserver(
                monitor, callback=self._on_udev_event, name="milo-usb-monitor"
            )
            self._observer.daemon = True  # never block process shutdown
            self._observer.start()
        except Exception as exc:
            self.logger.warning("Failed to start USB monitor: %s", exc)
            return False

        self.logger.info(
            "USB storage monitor started (mount root %s)", MUSIC_LIBRARY_MOUNT_ROOT
        )
        return True

    async def cleanup(self) -> None:
        """Stop the monitor thread. The Navidrome client belongs to the source."""
        if self._deferred_scan is not None and not self._deferred_scan.done():
            self._deferred_scan.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._deferred_scan
        self._deferred_scan = None
        await self._bg.cancel_all()
        if self._observer is not None:
            try:
                self._observer.stop()
            except Exception as exc:
                self.logger.debug("USB monitor stop error: %s", exc)
            self._observer = None

    async def _remove_leftover_mountpoints(self) -> None:
        """Remove the empty mountpoints a shutdown left under the mount root.

        Only milo-umount removes a mountpoint, and a reboot or a power cut
        unmounts without it: the key or the NAS that is away at the next boot
        leaves an empty directory, which marks its library missing
        (provisioning/navidrome.sh). Runs before any mount or scan; milo-mount
        recreates the directory when the storage comes back.
        """
        async with self._lock:
            try:
                leftovers = await asyncio.to_thread(
                    _leftover_mountpoints, MUSIC_LIBRARY_MOUNT_ROOT
                )
            except OSError as exc:
                self.logger.warning(
                    "Leftover mountpoints under %s not checked: %s",
                    MUSIC_LIBRARY_MOUNT_ROOT, exc,
                )
                return
            for path in leftovers:
                if await self._run_helper(
                    MILO_UMOUNT_CMD, path, capture=False, failure_level=logging.WARNING
                ) == "":
                    self.logger.info("Removed leftover mountpoint %s", path)

    # =========================================================================
    # udev detection
    # =========================================================================

    async def _mount_present_devices(self, context) -> None:
        """Mount USB partitions already connected at startup (booted with a key in)."""
        try:
            devices = list(
                context.list_devices(subsystem="block", DEVTYPE="partition")
            )
        except Exception as exc:
            self.logger.warning("Enumerating block devices failed: %s", exc)
            return
        for device in devices:
            if self._is_usb_fs_partition(device):
                await self._mount(device.device_node, *self._identity(device))

    def _on_udev_event(self, device) -> None:
        """pyudev callback — runs on the monitor thread, bridges to the loop.

        Reads the primitives it needs here (the Device object stays on this
        thread) and schedules the async mount/unmount on the event loop.
        """
        try:
            action = device.action
            devnode = device.device_node
            if not devnode or self._loop is None:
                return
            if action == "add" and self._is_usb_fs_partition(device):
                coro = self._mount(devnode, *self._identity(device))
            elif action == "remove":
                coro = self._unmount(devnode)
            else:
                return
            asyncio.run_coroutine_threadsafe(coro, self._loop)
        except Exception as exc:
            # A raised exception would kill the monitor thread — swallow and log.
            self.logger.debug("udev event handling error: %s", exc)

    @staticmethod
    def _is_usb_fs_partition(device) -> bool:
        """True for a USB-bus partition carrying a filesystem we can mount.

        ID_USB_DRIVER and not ID_BUS: a disk whose enclosure passes ATA commands
        through reads ID_BUS=ata, set before udev's USB probe, which then adds
        only its ID_USB_* properties.

        A system disk's partitions are left alone (`_SYSTEM_PARTITION_LABELS`).
        """
        return (
            bool(device.get("ID_USB_DRIVER"))
            and device.get("DEVTYPE") == "partition"
            and device.get("ID_FS_TYPE") in _MOUNTABLE_FSTYPES
            and (device.get("ID_FS_LABEL") or "").casefold()
            not in _SYSTEM_PARTITION_LABELS
        )

    @staticmethod
    def _identity(device) -> tuple:
        """``(uuid, label)`` for a partition, read on the udev thread.

        The UUID is what a user-given name is filed under: it survives a relabel
        and a replug into another port, neither of which the mountpoint does. It
        falls back to the kernel name for the (rare) filesystem without one, so a
        key is never identity-less — as the bare name (``sda1``), because the
        identity travels in a URL path segment and ``/dev/sda1`` would match no
        route at all.
        """
        uuid = device.get("ID_FS_UUID") or ""
        if not uuid:
            uuid = (device.get("DEVNAME") or "").rsplit("/", 1)[-1]
        return uuid, device.get("ID_FS_LABEL") or ""

    # =========================================================================
    # mount / unmount via privileged helpers
    # =========================================================================

    async def _mount(self, devnode: str, uuid: str = "", label: str = "") -> None:
        async with self._lock:
            if devnode in self._mounts:
                return  # duplicate add / re-trigger — already mounted
            mountpoint = await self._run_helper(MILO_MOUNT_CMD, devnode, capture=True)
            if not mountpoint:
                return
            self._mounts[devnode] = {
                "mountpoint": mountpoint,
                "uuid": uuid,
                "label": label,
            }
            self.logger.info("Mounted %s at %s", devnode, mountpoint)
        await self._on_storage_changed()
        await self.request_scan()

    async def _unmount(self, devnode: str) -> None:
        async with self._lock:
            volume = self._mounts.pop(devnode, None)
            if not volume:
                return  # not one of ours (some other block device)
            mountpoint = volume["mountpoint"]
            if await self._run_helper(MILO_UMOUNT_CMD, mountpoint, capture=False) == "":
                self.logger.info("Unmounted %s (%s)", devnode, mountpoint)
        # No scan on removal, and deliberately so: the key keeps its library and
        # its index (libraries.py), and a scan here would only walk a path that no
        # longer exists. The layer above is still told, so the UI drops the key at
        # once. What actually protects the index is that the mountpoint is *gone*
        # rather than left behind empty — see milo-umount, and the asymmetry
        # provisioning/navidrome.sh depends on.
        await self._on_storage_changed()

    async def _run_helper(
        self,
        helper: str,
        *args: str,
        capture: bool,
        stdin: Optional[bytes] = None,
        failure_level: int = logging.ERROR,
    ) -> Optional[str]:
        """Run a milo-mount / milo-umount helper via ``sudo -n``.

        ``stdin`` carries CIFS credentials to milo-mount on the standard input
        (never argv, which is world-readable in /proc); None means no input
        (stdin is /dev/null so the helper's ``cat`` returns at once).

        Returns the helper's stripped stdout (the mountpoint) when ``capture`` is
        set and it exited 0, else None. Fail-open: a missing sudoers rule, absent
        helper or timeout logs (at ``failure_level``) and returns None rather
        than raising.
        """
        arg_str = " ".join(args)
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                "sudo", "-n", helper, *args,
                stdin=(
                    asyncio.subprocess.PIPE
                    if stdin is not None
                    else asyncio.subprocess.DEVNULL
                ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=stdin), timeout=_HELPER_TIMEOUT_S
            )
        except asyncio.TimeoutError:
            # No wait() after the kill: the orphaned helper still holds the
            # pipes, so it would block until the helper exits (never, on a mount
            # stuck in D state). asyncio's child watcher reaps sudo on its own.
            if proc:
                proc.kill()
            self.logger.log(failure_level, "%s timed out for %s", helper, arg_str)
            return None
        except Exception as exc:
            self.logger.log(
                failure_level, "%s failed to spawn for %s: %s", helper, arg_str, exc
            )
            return None

        if proc.returncode != 0:
            self.logger.log(
                failure_level,
                "%s failed (rc=%s) for %s: %s",
                helper, proc.returncode, arg_str,
                stderr.decode(errors="replace").strip(),
            )
            return None
        return stdout.decode(errors="replace").strip() if capture else ""

    # =========================================================================
    # network shares (SMB/NFS) via milo-mount --network
    # =========================================================================

    async def mount_share(
        self,
        share: Dict[str, Any],
        credentials: Optional[Dict[str, str]] = None,
        quiet: bool = False,
    ) -> Optional[str]:
        """Mount a configured SMB/NFS share read-only under the mount root.

        ``credentials`` (username/password/domain) are fed to milo-mount on stdin
        and persisted by it to a root-only cred file; pass None for a boot remount
        (the helper reuses the stored file). Returns the mountpoint on success or
        None (fail-open: an offline NAS logs and returns None, never raises, so a
        share that is down at boot can't block startup). Triggers a Navidrome
        rescan on success so the newly-visible tracks get indexed. ``quiet`` logs
        a failure at debug rather than error, for a background retry against a
        NAS known to be away: the outage is said once, not at every retry. (No
        banner either way: this logger hangs under ``source.``, and only
        ``backend.*`` reaches the WebSocketLogHandler — main.py.)
        """
        share_id = share["id"]
        args = (
            "--network", share["type"],
            "--id", share_id,
            "--host", share["host"],
            "--path", share["path"],
        )
        stdin = self._encode_credentials(credentials) if credentials else None
        async with self._lock:
            mountpoint = await self._run_helper(
                MILO_MOUNT_CMD, *args, capture=True, stdin=stdin,
                failure_level=logging.DEBUG if quiet else logging.ERROR,
            )
            if not mountpoint:
                return None
            self._share_mounts[share_id] = mountpoint
            self.logger.info(
                "Mounted %s share %s at %s", share["type"], share_id, mountpoint
            )
        await self._on_storage_changed()
        await self.request_scan()
        return mountpoint

    async def unmount_share(self, share_id: str) -> bool:
        """Unmount a share (edit/removal). No scan follows.

        Returns whether milo-umount confirmed the mountpoint gone from the mount
        table; a failure is logged by :meth:`_run_helper`, never announced as an
        unmount.

        Idempotent: falls back to the deterministic /media/milo/<id> mountpoint
        when the share isn't in the session map (e.g. mounted before a backend
        restart), and milo-umount no-ops on a path that isn't mounted.

        A scan here would walk a path that no longer exists, and nothing needs
        one: a removal retires the whole Navidrome library, and an edit's stale
        tracks are marked by the next ordinary scan (SharesService._unmount_share).
        """
        async with self._lock:
            mountpoint = self._share_mounts.pop(
                share_id, str(MUSIC_LIBRARY_MOUNT_ROOT / share_id)
            )
            unmounted = (
                await self._run_helper(MILO_UMOUNT_CMD, mountpoint, capture=False) == ""
            )
            if unmounted:
                self.logger.info("Unmounted share %s (%s)", share_id, mountpoint)
        # The library itself outlives an unmount that is only a remount (an edit
        # unmounts before it mounts again) — the caller decides, from the share
        # config, whether it still belongs; here we only report the change.
        await self._on_storage_changed()
        return unmounted

    async def forget_share_credentials(self, share_id: str) -> None:
        """Drop a share's root-only cred file (called on share deletion)."""
        async with self._lock:
            await self._run_helper(
                MILO_MOUNT_CMD, "--forget", "--id", share_id, capture=False
            )

    def recorded_share_ids(self) -> set:
        """Ids of the shares this session mounted (or found mounted) through
        :meth:`mount_share` and has not unmounted since.

        Not the same as :meth:`get_mounted_share_ids`: a mount left from before a
        backend restart is in the mount table but was never recorded, and recording
        it is what milo-mount's idempotent answer is for.
        """
        return set(self._share_mounts)

    def get_mounted_share_ids(self) -> set:
        """Ids currently mounted under the mount root, read live from the mount table.

        Lets the settings UI show which shares are actually connected right now (a
        share can be configured but its NAS offline). Reading the table is a
        procfs op — it never touches the network filesystem, so it can't hang on a
        dead CIFS/NFS mount the way stat()/os.path.ismount would. Fail-open: an
        unreadable table yields an empty set.
        """
        root = f"{MUSIC_LIBRARY_MOUNT_ROOT}/"
        try:
            targets = _mounted_paths()
        except OSError as exc:
            self.logger.debug("Could not read %s: %s", _MOUNTINFO, exc)
            return set()
        # Only the first path segment is the id.
        return {
            target[len(root):].split("/")[0]
            for target in targets
            if target.startswith(root)
        }

    def get_usb_mounts(self) -> List[Dict[str, str]]:
        """USB volumes mounted read-only under the mount root right now.

        One entry per mounted *partition*, so a key holding two of them is two
        volumes here — as it is two directories under the mount root and two
        Navidrome libraries. Reads the in-session devnode→volume map (network
        shares live in a separate one), so it never stats a mountpoint and can't
        hang. ``label`` is the mountpoint's final segment, which is the sanitized
        filesystem label milo-mount chose; ``uuid`` is the stable identity a
        user-given name is filed under.
        """
        return [
            {
                "uuid": volume["uuid"],
                "label": volume["mountpoint"].rsplit("/", 1)[-1],
                "mountpoint": volume["mountpoint"],
            }
            for volume in self._mounts.values()
        ]

    @staticmethod
    def _encode_credentials(credentials: Dict[str, str]) -> bytes:
        """Serialize credentials as the ``key=value`` lines milo-mount writes to
        the CIFS cred file — only the three keys mount.cifs reads, empty ones
        dropped. Returns empty bytes when nothing usable is present."""
        lines = [
            f"{key}={credentials[key]}"
            for key in ("username", "password", "domain")
            if credentials.get(key)
        ]
        return ("\n".join(lines) + "\n").encode("utf-8") if lines else b""

    # =========================================================================
    # Navidrome rescan
    # =========================================================================

    async def request_scan(self) -> None:
        """Ask Navidrome to rescan /media/milo after a mount change.

        One flavour only. The scan both indexes what appeared and marks what it
        cannot find — including, on a reconnection, un-marking everything that
        came back with the storage space, which is what repairs a library whose
        tracks were marked while it was away.

        A scan already in flight started before this mount existed, so it cannot
        possibly index it — and asking anyway achieves nothing: Navidrome answers
        `startScan` with HTTP 200 "ok" and its full scanStatus while logging
        "Error scanning: already scanning" server-side, so the refusal is
        invisible from here and start_scan() returns True on a call that did
        nothing. The only honest reading is scanStatus.scanning *before* asking,
        which is why this checks first and hands a busy scanner to
        :meth:`_scan_when_idle` rather than firing into it.

        There is no folder watcher to fall back on. inotify reports neither the
        mount that made these files visible (the contents come from another
        superblock — no events) nor later writes on the far side of a network
        share, so nothing else announces a storage space appearing.
        """
        client = await self._navidrome_provider()
        if client is None:
            # First boot provisions the cred file asynchronously; the provider
            # builds the client on first use, so a later mount still scans.
            self.logger.info("Navidrome client unavailable; skipping rescan")
            return

        async with self._scan_lock:
            if self.scan_pending():
                # A waiter is already owed a scan — fold this request into it
                # rather than queueing a second pass over the same tree.
                return
            deferred = await self._scan_in_progress(client)
            if deferred:
                self._deferred_scan = asyncio.create_task(self._scan_when_idle())

        if deferred:
            # Indexing is under way from here — the running scan, then the one
            # owed to this mount — and whoever reports it has to know now: its
            # idle cadence is minutes long.
            await self._on_scanning()
            return
        await self._start_scan(client)

    def scan_pending(self) -> bool:
        """Whether a mount is still owed the scan it is waiting to run.

        True from the moment a request lands behind a running scan until the
        scan it is owed has been asked for. Between the two scans Navidrome
        reports itself idle, so whoever reports indexing reads this as well —
        or the end of the scan that was already running reads as the end of
        the mount's own, before it began.
        """
        return self._deferred_scan is not None and not self._deferred_scan.done()

    async def _scan_in_progress(self, client: NavidromeClient) -> bool:
        """Whether Navidrome is scanning right now; False when it can't say.

        Unknown counts as idle on purpose: a scan we fire needlessly is a wasted
        incremental pass, while one we skip on a failed poll is a storage space
        that stays uncatalogued until the 6-hourly schedule.
        """
        try:
            return bool((await client.get_scan_status()).scanning)
        except Exception as exc:
            self.logger.debug("Could not read Navidrome scan status: %s", exc)
            return False

    async def _scan_when_idle(self) -> None:
        """Wait out the running scan, then run the one the mount is owed.

        Tracked on ``self`` and cancelled in :meth:`cleanup`. Giving up at the
        ceiling is not a lost catalog — the periodic backstop (shares.py) scans
        the mount regardless — but that pass runs every 6h, so this decides whether the new
        storage space appears in seconds or somewhere in the next six hours.
        """
        waited = 0.0
        try:
            client = await self._navidrome_provider()
            while client is not None and await self._scan_in_progress(client):
                if waited >= _SCAN_WAIT_CEILING_S:
                    self.logger.warning(
                        "Navidrome still scanning after %.0fs; leaving the mount "
                        "to the scheduled rescan", waited
                    )
                    return
                await asyncio.sleep(_SCAN_WAIT_POLL_S)
                waited += _SCAN_WAIT_POLL_S
            if client is None:
                return
            await self._start_scan(client)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.logger.warning("Deferred Navidrome rescan failed: %s", exc)

    def scan_accepted(self, client: NavidromeClient, library_ids: List[int]) -> None:
        """Navidrome accepted a scan of ``library_ids``: hand them to the layer
        above, in the background. Called for every scan Milō asks for — here and
        by the refresh route — so a scan pressed by hand restores covers too.

        Spawned, never awaited: the step lists the albums and runs Navidrome's
        CLI (up to a minute per batch on a locked database), and a share added
        from the wizard or a key plugged in must not wait on it."""
        if self._on_scan_requested is None:
            return
        self._bg.spawn(self._scan_requested(client, library_ids), label="after-scan")

    async def _scan_requested(self, client: NavidromeClient, library_ids: List[int]) -> None:
        """Best-effort: the scan is asked for and announced already, and
        nothing here may undo that."""
        try:
            await self._on_scan_requested(client, library_ids)
        except Exception as exc:
            self.logger.warning("After-scan step failed: %s", exc)

    async def _start_scan(self, client: NavidromeClient) -> None:
        """Where every scan asked through :meth:`request_scan` (a mount or a
        replug, the source opening, Navidrome or a share coming back) is asked
        for, and announced once Navidrome accepted it. ``POST /scan``
        (routes.trigger_scan) asks for and announces its own, through
        ``note_scan_started``, outside ``_scan_lock`` and the deferred scan:
        these are the two announcers."""
        try:
            library_ids = await self._scan_targets()
            if library_ids is None:
                # The library list went unanswered, so the scan would have too.
                self.logger.debug("Navidrome not answering yet; no scan requested")
                return
            if not library_ids:
                self.logger.debug("No storage space mounted; nothing to scan")
                return
            outcome = await client.start_scan(library_ids)
        except Exception as exc:
            self.logger.warning("Navidrome scan trigger failed: %s", exc)
            return
        if outcome is ScanRequest.STARTED:
            await self._on_scanning()
            self.scan_accepted(client, library_ids)
        elif outcome is ScanRequest.REFUSED:
            self.logger.warning("Navidrome refused the scan request")
        elif outcome is ScanRequest.UNAVAILABLE:
            # Navidrome coming back asks again (the scan watcher's regained
            # edge); nothing is lost by not having asked, and this fires on
            # every boot.
            self.logger.debug("Navidrome not answering yet; no scan requested")
