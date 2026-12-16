"""Every path the code names is on the data partition, or the slot's for a stated reason.

On an A/B card a system update replaces the whole root, so anything written at run
time outside the data partition's bind mounts (`rootfs/etc/milo/data-paths`) is lost
at the next system update — silently, on a unit that comes back up looking fine
without its settings, its WiFi networks or its pairings. The new slot keeps such a
file only if the installer copies it across, a replay at the first boot rewrites it,
or the slot ships it itself.

So every absolute path named by the code that runs on a unit — the backend, the
satellite's app, both rootfs trees' helpers and the generator — is either under a
data path, or listed in OUTSIDE_DATA with the reason it is safe outside. A path
added outside both fails here, before it costs a unit its state. The list is held
the other way too: an entry no code names any more is removed.
"""
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
DATA_PATHS = REPO / "rootfs" / "etc" / "milo" / "data-paths"

SCANNED = ("backend", "milo-client/app", "rootfs/usr/local", "rootfs/usr/lib",
           "milo-client/rootfs/usr/local")
PATH_RE = re.compile(r"(?<![\w.$/~-])/(?:var|etc|home|opt|srv|data|boot)(?:/[A-Za-z0-9_.@+-]+)+/?")

SLOT = "the slot's own: shipped by the image and rewritten by every update (rootfs/, system/)"
READ = "only read"
COPIED = "copied into the new slot by the system installer"
REPLAYED = "rewritten from data at each start or by the new slot's first boot"
ROLE = "a step of the role milo-first-boot applies, replayed when the slot-id differs"

# Exact paths, or directories whose every path is covered (a key followed by "/").
OUTSIDE_DATA = {
    # The checkouts and the satellite's app: the slot's, a system update carries its own
    "/home/milo/milo/": "the server's checkout, which a slot carries (a slot is a whole release)",
    "/home/milo": "the account's home, read for its checkout and its .ssh (on data)",
    "/home/milo-client": "the satellite account's home; its .ssh is on data",
    "/home/milo-client/repo/": "the satellite's app, which every push from the server rewrites "
                               "and the role replay installs again",
    "/home/milo-client/venv": "the satellite's venv, built from the app's lock with the app",
    "/home/milo/.milo-app-backup": "what an app update kept aside (venv, dist, data snapshot): "
                                   "put back by renames, so on the checkout's filesystem, and "
                                   "only ever read by the slot that took it",

    # Boot partition: the hardware replay writes the new slot's own
    "/boot/firmware/": "the slot's boot partition; its managed blocks are replayed from "
                       "hardware.json and the settings against the new slot's",
    "/boot/config.txt": "the pre-bookworm location, named to be refused",

    # Identity and system files, copied or replayed
    "/etc/hostname": COPIED,
    "/etc/hosts": COPIED + ", with /etc/hostname: milo-first-boot writes both with the name",
    "/etc/machine-info": COPIED + ", with /etc/hostname (the Bluetooth name)",
    "/etc/localtime": COPIED,
    "/etc/shadow": COPIED + ": the milo and milo-client lines (their passwords), the rest the release's",
    "/etc/timezone": "named only to say it is not kept: the timezone is /etc/localtime",
    "/etc/rc_keymaps/": REPLAYED + ": the backend applies the IR keymap at each start, "
                        "from hardware.json",
    "/etc/systemd/journald.conf.d/99-milo-retention.conf":
        REPLAYED + ": the backend rewrites it at each start when it disagrees with the setting",
    "/etc/avahi/avahi-daemon.conf": REPLAYED + ": milo-apply-avahi-iface bakes the interfaces "
                                    "in before each avahi start",
    "/etc/avahi/services/milo.service": ROLE,
    "/etc/NetworkManager/dispatcher.d/90-milo-network": ROLE,
    "/etc/modprobe.d": ROLE,
    "/etc/sudoers.d": ROLE,
    "/etc/subuid": ROLE,
    "/etc/subgid": ROLE,
    "/etc/systemd/system/": SLOT + "; the satellite's units, installed by the role",

    # Files the trees ship
    "/etc/milo/": "the slot's identity and keys, written by the build (slot-id, system-epoch, "
                  "the release key, the layout)",
    "/etc/NetworkManager/conf.d/99-milo-connectivity.conf": SLOT,
    "/etc/apt/apt.conf.d/52milo-unattended-upgrades": SLOT,
    "/etc/asound.conf": SLOT,
    "/etc/nginx": SLOT,
    "/etc/sysctl.d/90-milo-linkdown.conf": SLOT,
    "/etc/systemd/journald.conf.d": SLOT,
    "/etc/systemd/journald.conf.d/99-milo-journald.conf": SLOT,
    "/etc/sudoers.d/milo-backend": SLOT,
    "/etc/sudoers.d/milo-ir-remote": SLOT,
    "/etc/sudoers.d/010_pi-nopasswd": "the base image's grant, which the policies take back",
    "/etc/snapserver.conf": SLOT,

    # Read only
    "/etc/os-release": READ,
    "/etc/resolv.conf": READ,
    "/var/lib": READ + " (the free space the diagnostic reports)",
    "/var/lib/dpkg/lock": READ + ": a lock the updater waits on",
    "/var/lib/dpkg/lock-frontend": READ + ": a lock the updater waits on",
    "/var/lib/apt/lists/lock": READ + ": a lock the updater waits on",
    "/var/log/nginx/error.log": READ + " by the diagnostic",
    "/var/run/reboot-required": READ + ": Debian's flag after an upgrade",

    # Disposable
    "/var/tmp/": "scratch space, never kept",
    "/var/lib/bluealsa": "BlueALSA's per-device volumes, named only to check the build: a new "
                         "slot starts them again",
    "/var/lib/plymouth/boot-duration": "the splash's estimate, which the next boot measures again",
}


def _data_paths():
    entries = [line.split()[0] for line in DATA_PATHS.read_text().splitlines()
               if line.strip() and not line.lstrip().startswith("#")]
    assert len(entries) >= 5
    return entries


def _named_paths():
    files = subprocess.run(["git", "ls-files", "-co", "--exclude-standard", *SCANNED],
                           cwd=REPO, capture_output=True, text=True, check=True).stdout.split()
    found = {}
    for name in files:
        if "/tests/" in name or name.endswith((".md", ".json", ".txt", ".lock", ".pyc")):
            continue
        try:
            text = (REPO / name).read_text()
        except (UnicodeDecodeError, IsADirectoryError, FileNotFoundError):
            continue
        for match in PATH_RE.finditer(text):
            found.setdefault(match.group(0).rstrip("/."), name)
    return found


def _under(path, root):
    root = root.rstrip("/")
    return path == root or path.startswith(root + "/")


def _on_data(path, data):
    return _under(path, "/data") or any(_under(path, root) for root in data)


def _covered_by(path):
    return [k for k in OUTSIDE_DATA if (k.endswith("/") and _under(path, k)) or path == k]


def test_the_scan_reads_the_paths_the_code_names():
    named = _named_paths()
    assert len(named) >= 60, "the scan found too few paths: the pattern or the trees moved"
    for expected in ("/var/lib/milo/settings.json", "/etc/localtime", "/home/milo/milo"):
        assert expected in named


def test_every_path_is_on_data_or_safe_outside_it():
    data = _data_paths()
    unaccounted = sorted(f"{path}  ({where})" for path, where in _named_paths().items()
                         if not _on_data(path, data) and not _covered_by(path))
    assert not unaccounted, (
        "a system update replaces the root, and these paths are neither on the data partition "
        "(rootfs/etc/milo/data-paths) nor in OUTSIDE_DATA with a reason:\n  "
        + "\n  ".join(unaccounted))


def test_every_listed_path_is_still_named():
    named = _named_paths()
    data = _data_paths()
    stale = [key for key in OUTSIDE_DATA
             if not any((key.endswith("/") and _under(p, key)) or p == key for p in named)]
    assert not stale, f"OUTSIDE_DATA lists paths no code names any more: {stale}"
    on_data = [key for key in OUTSIDE_DATA if _on_data(key.rstrip("/"), data)]
    assert not on_data, f"these are on the data partition, so need no reason: {on_data}"
