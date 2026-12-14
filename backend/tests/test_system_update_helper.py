"""`milo-system-update`, the root half of a system update, on plain files.

It writes a release into the slot that does not run and carries into it what
the unit is rather than what the release is. Get one of those wrong and the
new slot boots someone else's disk, comes up with the factory password (and
SSH refusing to open), a new host key on every client, no sound card, or does
not boot at all — on the trial's first boot, where the firmware's way back is
the only one left. Consumers: `UpdateService._update_milo_system` (install,
tryboot), `milo-update-guard commit`, milo-system-trial.service (deadline).

The partitions themselves cannot be written here: what touches a device is
`write_piece` (run against a regular file) and the mounts around carry_unit,
which runs on two directory trees standing for the two slots.
"""
import hashlib
import lzma
import os
import shutil
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HELPER = REPO / "rootfs" / "usr" / "local" / "bin" / "milo-system-update"
MAKE_AB = REPO / "pi-gen" / "make-ab-image.sh"


def _load():
    """The helper as a module, without leaving a __pycache__ in rootfs/."""
    module = types.ModuleType("milo_system_update")
    module.__file__ = str(HELPER)
    exec(compile(HELPER.read_text(), str(HELPER), "exec"), module.__dict__)  # noqa: S102
    return module


msu = _load()

DISK = "55607139"
NEW_CMDLINE = ("console=serial0,115200 console=tty1 root=PARTUUID=4b31361f-05 rootfstype=ext4 "
               "fsck.repair=yes rootwait quiet splash panic=10 cfg80211.ieee80211_regdom=GB\n")
RUNNING_CMDLINE = ("console=serial0,115200 console=tty1 root=PARTUUID=55607139-05 rootfstype=ext4 "
                   "fsck.repair=yes rootwait quiet splash panic=10 cfg80211.ieee80211_regdom=FR\n")
NEW_FSTAB = (
    "proc            /proc           proc    defaults          0       0\n"
    "PARTUUID=4b31361f-02  /boot/firmware  vfat    defaults          0       2\n"
    "PARTUUID=4b31361f-05  /               ext4    defaults,noatime  0       1\n"
)
NEW_CONFIG = (
    "[all]\n"
    "dtparam=audio=off\n"
    "# BEGIN MILO SYSTEM\n"
    "disable_splash=1\n"
    "# END MILO SYSTEM\n"
    "# BEGIN MILO AUDIO\n"
    "# END MILO AUDIO\n"
)
RUNNING_CONFIG = (
    "[all]\n"
    "dtparam=audio=off\n"
    "# BEGIN MILO SYSTEM\n"
    "disable_splash=1\n"
    "dtoverlay=an-old-release-line\n"
    "# END MILO SYSTEM\n"
    "# BEGIN MILO AUDIO\n"
    "dtoverlay=hifiberry-dacplushd\n"
    "# END MILO AUDIO\n"
    "# BEGIN MILO SCREEN\n"
    "dtoverlay=vc4-kms-dsi-waveshare-panel,7_9_inch\n"
    "# END MILO SCREEN\n"
)


# --------------------------------------------------------------------------- #
# The text the new slot boots with.
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("root", [5, 6])
def test_the_new_cmdline_names_its_own_root_on_this_card(root):
    line = msu.rewrite_cmdline(NEW_CMDLINE, RUNNING_CMDLINE, DISK, root)

    assert f" root=PARTUUID={DISK}-0{root} " in line
    assert "4b31361f" not in line, "the build's disk id is no partition of this card"
    assert line.endswith("\n") and line.count("\n") == 1, "cmdline.txt is one line"
    assert " panic=10 " in line, "the release's own tokens stay"


def test_the_new_cmdline_carries_the_units_wifi_country_and_only_it():
    """The release's image may carry one; the unit's is the one it was given."""
    carried = msu.rewrite_cmdline(NEW_CMDLINE, RUNNING_CMDLINE, DISK, 6)
    assert carried.split().count("cfg80211.ieee80211_regdom=FR") == 1
    assert "regdom=GB" not in carried

    none = msu.rewrite_cmdline(NEW_CMDLINE, RUNNING_CMDLINE.replace(" cfg80211.ieee80211_regdom=FR", ""), DISK, 6)
    assert "regdom" not in none


def test_a_cmdline_naming_no_root_is_refused():
    with pytest.raises(msu.Refused):
        msu.rewrite_cmdline("console=tty1 rootwait\n", RUNNING_CMDLINE, DISK, 6)


@pytest.mark.parametrize("root, boot", [(5, 2), (6, 3)])
def test_the_new_fstab_mounts_its_own_pair(root, boot):
    fstab = msu.rewrite_fstab(NEW_FSTAB, DISK, root)

    assert f"PARTUUID={DISK}-0{boot}  /boot/firmware" in fstab
    assert f"PARTUUID={DISK}-0{root}  /               ext4" in fstab
    assert fstab.startswith("proc ")


def test_an_fstab_missing_its_root_or_boot_is_refused():
    with pytest.raises(msu.Refused):
        msu.rewrite_fstab(NEW_FSTAB.splitlines()[0] + "\n", DISK, 6)


def test_the_units_blocks_of_config_txt_are_carried_and_the_releases_kept():
    """The card's overlay must be there at the trial's first boot (no sound
    otherwise, and on a server no wizard either); the SYSTEM block is the
    release's own and comes from the new slot."""
    config = msu.carry_config(NEW_CONFIG, RUNNING_CONFIG)
    blocks = msu.config_blocks(config)

    assert blocks["AUDIO"][1:-1] == ["dtoverlay=hifiberry-dacplushd"]
    assert blocks["SCREEN"][1:-1] == ["dtoverlay=vc4-kms-dsi-waveshare-panel,7_9_inch"], "appended when missing"
    assert blocks["SYSTEM"][1:-1] == ["disable_splash=1"], "the release's block is never the old slot's"
    assert config.count("# BEGIN MILO AUDIO") == 1
    assert config.index("# BEGIN MILO AUDIO") < config.index("# BEGIN MILO SCREEN")


def test_a_block_the_running_slot_lacks_stays_the_new_slots():
    new = NEW_CONFIG + "# BEGIN MILO IR\ndtoverlay=gpio-ir,gpio_pin=17\n# END MILO IR\n"
    assert msu.config_blocks(msu.carry_config(new, RUNNING_CONFIG))["IR"][1:-1] == ["dtoverlay=gpio-ir,gpio_pin=17"]


def test_the_two_accounts_keep_their_passwords():
    """The factory password back is SSH refused (opening it is refused while
    the factory password is in place) and the owner's password forgotten."""
    new = "root:*:20000:0:99999:7:::\nmilo:$y$factory:20000::::::\nmilo-client:$y$factory:20000::::::\n"
    running = "root:!:19000:0:99999:7:::\nmilo:$y$owners:19500::::::\nmilo-client:$y$set:19600::::::\n"

    shadow = msu.carry_shadow(new, running)

    assert shadow.splitlines() == [
        "root:*:20000:0:99999:7:::", "milo:$y$owners:19500::::::", "milo-client:$y$set:19600::::::",
    ]


@pytest.mark.parametrize("boot, other", [(2, 3), (3, 2)])
def test_autoboot_boots_the_committed_slot_and_tries_the_other(boot, other):
    text = msu.autoboot_text(boot)
    assert text == f"[all]\ntryboot_a_b=1\nboot_partition={boot}\n[tryboot]\nboot_partition={other}\n"


def test_slot_as_autoboot_is_the_one_a_fresh_image_carries():
    """Committing slot A writes exactly what make-ab-image.sh wrote into p1:
    two spellings of one file would make the first commit a change."""
    script = MAKE_AB.read_text()
    printed = next(line for line in script.splitlines() if "autoboot.txt" in line and "printf" in line)
    literal = printed.split("printf '", 1)[1].split("'", 1)[0]
    assert literal.encode().decode("unicode_escape") == msu.autoboot_text(2)


# --------------------------------------------------------------------------- #
# The carry-over, on two trees.
# --------------------------------------------------------------------------- #

def _slot(root: Path, *, cmdline, config, fstab, shadow, host_keys, identity):
    (root / "boot" / "firmware").mkdir(parents=True)
    (root / "etc" / "ssh").mkdir(parents=True)
    (root / "boot" / "firmware" / "cmdline.txt").write_text(cmdline)
    (root / "boot" / "firmware" / "config.txt").write_text(config)
    (root / "etc" / "fstab").write_text(fstab)
    (root / "etc" / "shadow").write_text(shadow)
    os.chmod(root / "etc" / "shadow", 0o640)
    for name, text in host_keys.items():
        (root / "etc" / "ssh" / name).write_text(text)
        os.chmod(root / "etc" / "ssh" / name, 0o600 if not name.endswith(".pub") else 0o644)
    (root / "etc" / "ssh" / "sshd_config").write_text("the release's\n")
    for name, text in identity.items():
        (root / "etc" / name).write_text(text)
    return root


def test_carry_unit_makes_the_new_slot_this_unit(tmp_path):
    running = _slot(
        tmp_path / "a", cmdline=RUNNING_CMDLINE, config=RUNNING_CONFIG, fstab="",
        shadow="milo:$y$owners:1::::::\n",
        host_keys={"ssh_host_ed25519_key": "UNIT KEY", "ssh_host_ed25519_key.pub": "UNIT PUB"},
        identity={"machine-id": "unit-machine-id\n", "hostname": "milo\n",
                  "hosts": "127.0.1.1\tmilo\n", "machine-info": "PRETTY_HOSTNAME=Salon\n"},
    )
    os.symlink("/usr/share/zoneinfo/Europe/Paris", running / "etc" / "localtime")
    new = _slot(
        tmp_path / "b", cmdline=NEW_CMDLINE, config=NEW_CONFIG, fstab=NEW_FSTAB,
        shadow="milo:$y$factory:2::::::\n",
        host_keys={"ssh_host_rsa_key": "BUILD KEY", "ssh_host_ed25519_key": "BUILD KEY"},
        identity={"machine-id": "build-machine-id\n", "hostname": "milo\n"},
    )
    os.symlink("/usr/share/zoneinfo/Etc/UTC", new / "etc" / "localtime")

    for root, wifi, blocked in ((running, "true", "0"), (new, "false", "1")):
        (root / "var/lib/NetworkManager").mkdir(parents=True)
        (root / "var/lib/NetworkManager/NetworkManager.state").write_text(f"[main]\nWirelessEnabled={wifi}\n")
        (root / "var/lib/systemd/rfkill").mkdir(parents=True)
        (root / "var/lib/systemd/rfkill/platform-fe300000.mmcnr:wlan").write_text(blocked + "\n")
    (new / "var/lib/systemd/rfkill/platform-build:bluetooth").write_text("1\n")

    msu.carry_unit(str(running), str(new), str(new / "boot" / "firmware"), DISK, 6)

    assert (new / "var/lib/NetworkManager/NetworkManager.state").read_text() == "[main]\nWirelessEnabled=true\n", (
        "Wi-Fi left off by the image strands a unit whose only link is Wi-Fi"
    )
    assert sorted(p.name for p in (new / "var/lib/systemd/rfkill").iterdir()) == ["platform-fe300000.mmcnr:wlan"]
    assert (new / "var/lib/systemd/rfkill/platform-fe300000.mmcnr:wlan").read_text() == "0\n"
    assert f"root=PARTUUID={DISK}-06 " in (new / "boot" / "firmware" / "cmdline.txt").read_text()
    assert "hifiberry-dacplushd" in (new / "boot" / "firmware" / "config.txt").read_text()
    assert f"PARTUUID={DISK}-03  /boot/firmware" in (new / "etc" / "fstab").read_text()
    assert (new / "etc" / "shadow").read_text() == "milo:$y$owners:1::::::\n"
    assert (new / "etc" / "shadow").stat().st_mode & 0o777 == 0o640, "the shadow keeps the new slot's mode"
    assert (new / "etc" / "machine-id").read_text() == "unit-machine-id\n", "the journal directory is named after it"
    assert (new / "etc" / "machine-info").read_text() == "PRETTY_HOSTNAME=Salon\n"
    assert os.readlink(new / "etc" / "localtime") == "/usr/share/zoneinfo/Europe/Paris"
    keys = sorted(p.name for p in (new / "etc" / "ssh").iterdir())
    assert keys == ["ssh_host_ed25519_key", "ssh_host_ed25519_key.pub", "sshd_config"], (
        "the build's host keys go, the unit's come: a client never sees the key change"
    )
    assert (new / "etc" / "ssh" / "ssh_host_ed25519_key").read_text() == "UNIT KEY"
    assert (new / "etc" / "ssh" / "ssh_host_ed25519_key").stat().st_mode & 0o777 == 0o600
    assert (new / "etc" / "ssh" / "sshd_config").read_text() == "the release's\n"


# --------------------------------------------------------------------------- #
# The write.
# --------------------------------------------------------------------------- #

needs_xz = pytest.mark.skipif(shutil.which("xz") is None, reason="xz is not installed")


def _piece(tmp_path, body: bytes):
    path = tmp_path / "piece.img.xz"
    path.write_bytes(lzma.compress(body, format=lzma.FORMAT_XZ))
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


@needs_xz
def test_a_piece_is_written_decompressed_once_its_digest_and_size_hold(tmp_path):
    body = os.urandom(3 * 1024 * 1024) + bytes(6 * 1024 * 1024)
    piece, digest = _piece(tmp_path, body)
    node = tmp_path / "partition"
    node.write_bytes(b"\xff" * (16 * 1024 * 1024))

    msu.write_piece(str(piece), digest, len(body), str(node))

    written = node.read_bytes()
    assert written[:len(body)] == body
    assert written[len(body):] == b"\xff" * (16 * 1024 * 1024 - len(body)), "nothing past the piece is touched"


@needs_xz
@pytest.mark.parametrize("change, says", [
    (lambda digest, size: ("0" * 64, size), "sha256"),
    (lambda digest, size: (digest, size + 1), "holds"),
    (lambda digest, size: (digest, size - 1), "past"),
])
def test_a_piece_that_is_not_the_manifests_is_refused(tmp_path, change, says):
    body = os.urandom(1024 * 1024)
    piece, digest = _piece(tmp_path, body)
    node = tmp_path / "partition"
    node.write_bytes(bytes(2 * 1024 * 1024))
    sha, size = change(digest, len(body))

    with pytest.raises(msu.Refused, match=says):
        msu.write_piece(str(piece), sha, size, str(node))


def test_a_piece_is_read_from_the_download_directory_only(tmp_path):
    outside = tmp_path / "root.img.xz"
    outside.write_bytes(b"x")
    with pytest.raises(msu.Refused, match="read from"):
        msu.piece_path(str(outside))


def test_the_helper_refuses_to_run_unprivileged():
    if os.geteuid() == 0:
        pytest.skip("runs as root here")
    assert msu.main(["milo-system-update", "commit"]) == 2


# --------------------------------------------------------------------------- #
# The deadline: judged by the firmware, never by the journal on data.
# --------------------------------------------------------------------------- #

class Rebooted(Exception):
    pass


@pytest.fixture
def boot(tmp_path, monkeypatch):
    """This boot as the deadline reads it: a slot, the firmware's tryboot flag,
    no commit yet, and no journal (the data partition did not mount)."""
    (tmp_path / "slot-id").write_text("slot-b\n")
    monkeypatch.setattr(msu, "SLOT_ID_FILE", str(tmp_path / "slot-id"))
    monkeypatch.setattr(msu, "TRYBOOT_FLAG", str(tmp_path / "tryboot"))
    monkeypatch.setattr(msu, "COMMIT_MARKER", str(tmp_path / "run" / "committed"))
    monkeypatch.setattr(msu, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(msu.os, "sync", lambda: None)

    def execv(path, argv):
        raise Rebooted(argv)

    monkeypatch.setattr(msu.os, "execv", execv)

    def set_flag(value: int | None):
        if value is not None:
            (tmp_path / "tryboot").write_bytes(value.to_bytes(4, "big"))

    return types.SimpleNamespace(tmp=tmp_path, tryboot=set_flag)


def test_a_tryboot_that_never_committed_is_let_go_of_without_a_journal(boot):
    """The trial slot that could not mount data has no journal, no guard at
    work and no WiFi networks: it would run as a blank unit for good."""
    boot.tryboot(1)

    with pytest.raises(Rebooted) as rebooted:
        msu.deadline([])

    assert rebooted.value.args[0] == ["systemctl", "reboot"]


def test_a_tryboot_that_committed_is_kept(boot):
    boot.tryboot(1)
    msu.mark_committed()

    assert msu.deadline([]) == 0


@pytest.mark.parametrize("flag", [0, None], ids=["normal-boot", "firmware-silent"])
def test_a_boot_that_is_not_a_tryboot_is_never_rebooted(boot, flag):
    """A normal boot of a slot whose journal still says "rebooting" is the
    commit's journal write cut short: autoboot.txt names this slot, and a
    reboot would come back to it — for good, every 15 minutes."""
    boot.tryboot(flag)
    (boot.tmp / "state").mkdir()
    (boot.tmp / "state" / msu.JOURNAL_NAME).write_text(
        '{"kind": "system", "step": "rebooting", "target_root": 6, "target_tag": "v0.2.0"}')

    assert msu.deadline([]) == 0
