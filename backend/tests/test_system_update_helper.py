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
import json
import lzma
import os
import shutil
import subprocess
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


# --------------------------------------------------------------------------- #
# What the helper refuses, and how it writes.
# --------------------------------------------------------------------------- #

class CardRead(Exception):
    """The helper went on to read the card: every refusal before it held."""


@pytest.fixture
def card(tmp_path, monkeypatch):
    """The helper's view of this boot, with the pieces downloaded and a card
    that stops the run the moment it is read."""
    downloads = tmp_path / "system-update"
    downloads.mkdir()
    for name in ("boot.img.xz", "root.img.xz"):
        (downloads / name).write_bytes(b"x")
    monkeypatch.setattr(msu, "SYSTEM_DOWNLOAD_DIR", str(downloads))
    monkeypatch.setattr(msu, "TRYBOOT_FLAG", str(tmp_path / "tryboot"))
    monkeypatch.setattr(msu, "COMMIT_MARKER", str(tmp_path / "run" / "committed"))
    monkeypatch.setattr(msu, "LOCK_FILE", str(tmp_path / "run" / "lock"))
    monkeypatch.setattr(msu, "REBOOT_PARAM", str(tmp_path / "reboot-param"))

    def the_card():
        raise CardRead

    monkeypatch.setattr(msu, "the_card", the_card)
    args = [str(downloads / "boot.img.xz"), "a" * 64, "1", str(downloads / "root.img.xz"), "b" * 64, "1"]

    def tryboot(value: int):
        (tmp_path / "tryboot").write_bytes(value.to_bytes(4, "big"))

    return types.SimpleNamespace(tmp=tmp_path, args=args, tryboot=tryboot)


@pytest.mark.parametrize("flag", [1, None], ids=["on-trial", "firmware-silent"])
def test_the_slot_the_firmware_boots_is_never_written_from_a_trial(card, flag):
    """On a slot on trial, the other slot is the one autoboot.txt names: written
    over, a cut would leave the card booting a wiped system. A firmware that
    does not say is refused too: nothing can tell the two cases apart."""
    if flag is not None:
        card.tryboot(flag)

    with pytest.raises(msu.Refused, match="on trial"):
        msu.install(card.args)


@pytest.mark.parametrize("committed_in_this_boot", [False, True], ids=["normal-boot", "committed-tryboot"])
def test_a_slot_the_firmware_boots_for_good_goes_on_to_the_card(card, committed_in_this_boot):
    card.tryboot(1 if committed_in_this_boot else 0)
    if committed_in_this_boot:
        msu.mark_committed()

    with pytest.raises(CardRead):
        msu.install(card.args)


def test_a_second_run_on_the_card_is_refused(card):
    import fcntl

    card.tryboot(0)
    (card.tmp / "run").mkdir(exist_ok=True)
    with open(card.tmp / "run" / "lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(msu.Refused, match="another milo-system-update"):
            msu.install(card.args)


def test_a_refused_tryboot_leaves_no_argument_for_the_next_reboot(card, monkeypatch):
    """systemd keeps "0 tryboot" for the reboot(2) call before logind refuses:
    the next ordinary reboot would then try the other slot, with no trial open."""
    monkeypatch.setattr(msu, "the_card", lambda: None)
    monkeypatch.setattr(msu.os, "sync", lambda: None)
    (card.tmp / "reboot-param").write_text("0 tryboot")
    monkeypatch.setattr(msu.subprocess, "run", lambda *a, **k: types.SimpleNamespace(
        returncode=1, stdout="", stderr="Operation inhibited by \"milo-update\""))

    with pytest.raises(msu.Refused, match="Operation inhibited"):
        msu.tryboot([])

    assert not (card.tmp / "reboot-param").exists()


@pytest.mark.parametrize("paired", [True, False])
def test_the_ir_keymap_is_the_units(tmp_path, paired):
    """milo-ir-keytable-setup loads it at boot and the backend writes it only
    when a remote is paired: a slot without it keeps the remote dead."""
    keymap = "etc/rc_keymaps/milo-apple-remote.toml"
    trees = {}
    for name, cmdline, fstab in (("a", RUNNING_CMDLINE, ""), ("b", NEW_CMDLINE, NEW_FSTAB)):
        trees[name] = _slot(tmp_path / name, cmdline=cmdline, config=NEW_CONFIG, fstab=fstab,
                            shadow="milo:x:1::::::\n", host_keys={}, identity={})
    if paired:
        (trees["a"] / keymap).parent.mkdir(parents=True)
        (trees["a"] / keymap).write_text("[[protocols]]\nname = 'milo'\n")
    else:
        (trees["b"] / keymap).parent.mkdir(parents=True)
        (trees["b"] / keymap).write_text("a keymap the unit cleared\n")

    msu.carry_unit(str(trees["a"]), str(trees["b"]), str(trees["b"] / "boot" / "firmware"), DISK, 6)

    if paired:
        assert (trees["b"] / keymap).read_text() == "[[protocols]]\nname = 'milo'\n"
    else:
        assert not (trees["b"] / keymap).exists()


def test_the_keymap_carried_is_the_one_the_ir_helpers_write_and_load():
    for helper, variable in (("milo-apply-ir-keymap", "INSTALL_PATH"), ("milo-ir-keytable-setup", "KEYMAP_PATH")):
        text = (REPO / "rootfs" / "usr" / "local" / "bin" / helper).read_text()
        path = text.split(f'{variable}="', 1)[1].split('"', 1)[0]
        assert "/" + msu.UNIT_FILES[0] == path, helper


@needs_xz
def test_a_piece_is_written_whole_through_short_writes_and_flushes(tmp_path, monkeypatch):
    """os.write may write less than it was given; counted as written, the
    missing bytes would leave a slot whose digest held over a torn image."""
    body = os.urandom(3 * 1024 * 1024) + bytes(2 * 1024 * 1024)
    piece, digest = _piece(tmp_path, body)
    node = tmp_path / "partition"
    node.write_bytes(bytes(8 * 1024 * 1024))
    real_write = os.write
    monkeypatch.setattr(msu.os, "write", lambda fd, data: real_write(fd, bytes(data[:100_000])))
    monkeypatch.setattr(msu, "FLUSH_EVERY", 1024 * 1024)

    msu.write_piece(str(piece), digest, len(body), str(node))

    assert node.read_bytes()[:len(body)] == body


# --------------------------------------------------------------------------- #
# install, end to end on a card of plain files.
#
# The partitions are regular files, each filled with its own byte so a write
# shows; sfdisk, mount, umount, e2fsck, resize2fs, tune2fs and systemctl are
# doubles on PATH that log their argv. `mount` lays the new release's tree
# (or boot partition) out in the mount point, and `umount` moves what is there
# to written/<root|boot>, which is what the slot holds once installed.
# --------------------------------------------------------------------------- #

MIB = 1024 * 1024
# Partition sizes, in MiB: small, but each piece must fit its own.
LAYOUT = {1: 1, 2: 4, 3: 4, 5: 8, 6: 8, 7: 1}
NEW_SLOT_ID = "slot-b-of-v0.2.0"

STUB = r'''#!/usr/bin/python3 -I
import json, os, shutil, sys
CARD = {card!r}
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
with open(os.path.join(CARD, "calls"), "a") as f:
    f.write(json.dumps([name] + args) + "\n")
fail = os.path.join(CARD, "fail-" + name)
if os.path.exists(fail):
    sys.stderr.write(name + ": failed\n")
    sys.exit(int(open(fail).read() or 1))
if name == "sfdisk":
    print(open(os.path.join(CARD, "table.json")).read())
elif name == "mount":
    node, where = args
    kind = "root" if node[-1] in "56" else "boot"
    shutil.copytree(os.path.join(CARD, "release", kind), where, symlinks=True, dirs_exist_ok=True)
    with open(os.path.join(CARD, "mounts"), "a") as f:
        f.write(where + " " + kind + "\n")
elif name == "umount":
    (where,) = args
    mounts = [line.split() for line in open(os.path.join(CARD, "mounts")).read().splitlines()]
    kind = dict(mounts)[where]
    with open(os.path.join(CARD, "mounts"), "w") as f:
        f.writelines(w + " " + k + "\n" for w, k in mounts if w != where)
    shutil.copytree(where, os.path.join(CARD, "written", kind), symlinks=True, dirs_exist_ok=True)
    for entry in os.listdir(where):
        path = os.path.join(where, entry)
        shutil.rmtree(path) if os.path.isdir(path) and not os.path.islink(path) else os.unlink(path)
elif name == "systemctl" and args[0] == "is-enabled":
    print("enabled" if args[1] == "ssh.service" else "disabled")
'''


class Card:
    """A card of slot A (p5) running, or slot B (p6), laid out for two systems."""

    def __init__(self, tmp_path, monkeypatch, running: int):
        self.tmp, self.running = tmp_path, running
        self.card = tmp_path / "card"
        self.dev = self.card / "dev"
        self.dev.mkdir(parents=True)
        for number, mib in LAYOUT.items():
            (self.dev / f"mmcblk0p{number}").write_bytes(bytes([0x10 * number]) * (mib * MIB))
        self.layout(LAYOUT)

        sysfs = tmp_path / "sys"
        for number in LAYOUT:
            device = sysfs / "devices" / "mmc" / "mmcblk0" / f"mmcblk0p{number}"
            device.mkdir(parents=True)
            (device / "partition").write_text(f"{number}\n")
            (sysfs / "class" / "block").mkdir(parents=True, exist_ok=True)
            (sysfs / "class" / "block" / f"mmcblk0p{number}").symlink_to(device)
        self.mountinfo = tmp_path / "mountinfo"
        self.mountinfo.write_text(
            f"36 25 179:{running} / / rw,noatime shared:1 - ext4 /dev/mmcblk0p{running} rw\n")

        # The slot that runs, and the release the pieces carry.
        self.sysroot = _slot(
            tmp_path / "running", cmdline=RUNNING_CMDLINE, config=RUNNING_CONFIG, fstab="",
            shadow="milo:$y$owners:1::::::\n", host_keys={"ssh_host_ed25519_key": "UNIT KEY"},
            identity={"machine-id": "unit-machine-id\n", "hostname": "salon\n"},
        )
        release_root = _slot(
            self.card / "release" / "root", cmdline="", config="", fstab=NEW_FSTAB,
            shadow="milo:$y$factory:2::::::\n", host_keys={"ssh_host_ed25519_key": "BUILD KEY"},
            identity={"machine-id": "build-machine-id\n", "hostname": "milo\n"},
        )
        for name in ("cmdline.txt", "config.txt"):
            (release_root / "boot" / "firmware" / name).unlink()
        (release_root / "etc" / "milo").mkdir()
        (release_root / "etc" / "milo" / "slot-id").write_text(f"{NEW_SLOT_ID}\n")
        release_boot = self.card / "release" / "boot"
        release_boot.mkdir()
        (release_boot / "cmdline.txt").write_text(NEW_CMDLINE)
        (release_boot / "config.txt").write_text(NEW_CONFIG)

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name in ("sfdisk", "mount", "umount", "e2fsck", "resize2fs", "tune2fs", "systemctl"):
            stub = bin_dir / name
            stub.write_text(STUB.format(card=str(self.card)))
            stub.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")

        self.downloads = tmp_path / "system-update"
        self.downloads.mkdir()
        (tmp_path / "slot-id").write_text("slot-a\n")
        (tmp_path / "tryboot").write_bytes((0).to_bytes(4, "big"))
        self.work = tmp_path / "run" / "work"
        for name, value in {
            "SYSROOT": str(self.sysroot), "DEV_DIR": str(self.dev), "MOUNTINFO": str(self.mountinfo),
            "SYSFS": str(sysfs), "SYSTEM_DOWNLOAD_DIR": str(self.downloads),
            "SLOT_ID_FILE": str(tmp_path / "slot-id"), "TRYBOOT_FLAG": str(tmp_path / "tryboot"),
            "COMMIT_MARKER": str(tmp_path / "run" / "committed"), "LOCK_FILE": str(tmp_path / "run" / "lock"),
            "WORK_DIR": str(self.work),
        }.items():
            monkeypatch.setattr(msu, name, value)
        monkeypatch.setattr(msu.os, "nice", lambda increment: 0)
        monkeypatch.setattr(msu.os, "sync", lambda: None)

    def layout(self, layout: dict) -> None:
        """The partition table sfdisk answers, sizes in MiB."""
        (self.card / "table.json").write_text(json.dumps({"partitiontable": {
            "label": "dos", "id": "0x55607139", "device": "/dev/mmcblk0", "sectorsize": 512,
            "partitions": [{"node": f"/dev/mmcblk0p{n}", "size": mib * 2048} for n, mib in layout.items()],
        }}))

    def pieces(self, boot: bytes, root: bytes) -> list[str]:
        """The two pieces downloaded, as `install` is handed them."""
        args = []
        for name, body in (("milo-system-boot-v0.2.0.img.xz", boot), ("milo-system-root-v0.2.0.img.xz", root)):
            path = self.downloads / name
            path.write_bytes(lzma.compress(body, format=lzma.FORMAT_XZ))
            args += [str(path), hashlib.sha256(path.read_bytes()).hexdigest(), str(len(body))]
        return args

    def partition(self, number: int) -> bytes:
        return (self.dev / f"mmcblk0p{number}").read_bytes()

    def untouched(self, number: int) -> bool:
        return self.partition(number) == bytes([0x10 * number]) * (LAYOUT[number] * MIB)

    def calls(self) -> list[list[str]]:
        path = self.card / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def ran(self, name: str) -> list[list[str]]:
        return [call[1:] for call in self.calls() if call[0] == name]

    def fail(self, name: str, code: int = 1) -> None:
        (self.card / f"fail-{name}").write_text(str(code))

    def written(self, kind: str) -> Path:
        return self.card / "written" / kind

    def mounted_now(self) -> list[str]:
        path = self.card / "mounts"
        return path.read_text().split() if path.exists() else []


BOOT_BODY = os.urandom(1 * MIB) + bytes(MIB)
ROOT_BODY = os.urandom(2 * MIB) + bytes(2 * MIB)


@needs_xz
@pytest.mark.parametrize("running, boot, root, kept_boot", [(5, 3, 6, 2), (6, 2, 5, 3)],
                         ids=["from-slot-a", "from-slot-b"])
def test_install_writes_the_other_slot_and_never_the_running_one(
    tmp_path, monkeypatch, capsys, running, boot, root, kept_boot,
):
    """The one property nothing may break: the slot that runs, and its boot
    partition, the autoboot partition and data, are never written. The other
    slot gets both pieces, is checked, grown and given its own UUID, then
    carried into, and the backend is told which root it wrote."""
    card = Card(tmp_path, monkeypatch, running)

    assert msu.install(card.pieces(BOOT_BODY, ROOT_BODY)) == 0

    for number in (1, running, kept_boot, 7):
        assert card.untouched(number), f"p{number} was written"
    assert card.partition(boot)[:len(BOOT_BODY)] == BOOT_BODY
    assert card.partition(root)[:len(ROOT_BODY)] == ROOT_BODY
    node = str(card.dev / f"mmcblk0p{root}")
    assert card.ran("e2fsck") == [["-fy", node]]
    assert card.ran("resize2fs") == [[node]]
    assert card.ran("tune2fs") == [["-U", "random", node]]
    assert capsys.readouterr().out == f"{root} {NEW_SLOT_ID}\n", "what the backend checks the target against"

    # Carried: this card's own root and boot partitions, the unit's identity.
    assert f"root=PARTUUID={DISK}-{root:02d} " in (card.written("boot") / "cmdline.txt").read_text()
    assert "hifiberry-dacplushd" in (card.written("boot") / "config.txt").read_text()
    fstab = (card.written("root") / "etc" / "fstab").read_text()
    assert f"PARTUUID={DISK}-{root:02d}  /" in fstab and f"PARTUUID={DISK}-{boot:02d}  /boot" in fstab
    assert (card.written("root") / "etc" / "shadow").read_text() == "milo:$y$owners:1::::::\n"
    assert ["--root=" + card.ran("mount")[0][1], "--quiet", "enable", "ssh.service"] in card.ran("systemctl")

    # Nothing left behind: no mount, no mount point, no lock held.
    assert card.mounted_now() == []
    assert [call[0] for call in card.ran("umount")] == [card.ran("mount")[1][1], card.ran("mount")[0][1]]
    assert list(card.work.iterdir()) == []


@needs_xz
@pytest.mark.parametrize("arrange, says", [
    (lambda card: card.mountinfo.write_text(
        card.mountinfo.read_text() + f"40 25 179:6 / /mnt rw - ext4 {card.dev / 'mmcblk0p6'} rw\n"),
     "is mounted"),
    (lambda card: card.layout({**LAYOUT, 6: 3}), "root piece is larger"),
    (lambda card: card.layout({n: s for n, s in LAYOUT.items() if n != 7}), r"no partition \[7\]"),
    (lambda card: card.mountinfo.write_text("36 25 179:2 / / rw - ext4 /dev/mmcblk0p2 rw\n"),
     "not a slot partition"),
    (lambda card: (card.tmp / "slot-id").unlink(), "not a slot"),
], ids=["target-mounted", "piece-too-large", "no-data-partition", "old-layout", "no-slot-id"])
def test_install_refuses_before_it_writes_anything(tmp_path, monkeypatch, arrange, says):
    card = Card(tmp_path, monkeypatch, 5)
    pieces = card.pieces(BOOT_BODY, ROOT_BODY)
    arrange(card)

    with pytest.raises(msu.Refused, match=says):
        msu.install(pieces)

    assert all(card.untouched(number) for number in LAYOUT)
    assert card.ran("mount") == [] and card.ran("e2fsck") == []


@needs_xz
@pytest.mark.parametrize("arrange, says", [
    (lambda card, pieces: pieces.__setitem__(4, "0" * 64), "sha256"),
    (lambda card, pieces: card.fail("e2fsck", 4), "does not check clean"),
    (lambda card, pieces: card.fail("tune2fs"), "tune2fs"),
    (lambda card, pieces: (card.card / "release" / "root" / "etc" / "fstab").write_text("proc /proc proc 0 0\n"),
     "does not mount"),
], ids=["root-digest", "fsck", "tune2fs", "carry-over"])
def test_a_failure_once_writing_wipes_the_slot_and_leaves_nothing_mounted(tmp_path, monkeypatch, arrange, says):
    """Half written, the slot must read as no system at all, and the next try
    must find nothing mounted (it refuses a mounted target). The running slot
    is still untouched: a failure never reaches it."""
    card = Card(tmp_path, monkeypatch, 5)
    pieces = card.pieces(BOOT_BODY, ROOT_BODY)
    arrange(card, pieces)

    with pytest.raises((msu.Refused, subprocess.CalledProcessError), match=says):
        msu.install(pieces)

    for number in (3, 6):
        assert card.partition(number)[:MIB] == bytes(MIB), f"p{number} still starts with what was written"
    for number in (1, 2, 5, 7):
        assert card.untouched(number)
    assert card.mounted_now() == []
    assert not card.work.exists() or list(card.work.iterdir()) == []
