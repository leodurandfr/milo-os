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
import re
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


IMAGE_IR_BLOCK = "# BEGIN MILO IR\ndtoverlay=gpio-ir,gpio_pin=17\n# END MILO IR\n"


def test_a_block_the_unit_removed_is_not_brought_back_by_the_image():
    """The running slot's writer manages IR and the running slot has none: the
    unit's receiver is off, and the image's default would claim GPIO 17."""
    config = msu.carry_config(NEW_CONFIG + IMAGE_IR_BLOCK, RUNNING_CONFIG, frozenset({"AUDIO", "SCREEN", "IR"}))
    assert "IR" not in msu.config_blocks(config)
    assert "gpio-ir" not in config
    assert msu.config_blocks(config)["AUDIO"][1:-1] == ["dtoverlay=hifiberry-dacplushd"]


def test_a_block_the_running_release_never_wrote_stays_the_new_slots():
    """A block a newer release introduced: the running slot cannot have
    chosen it away, so the release's default holds."""
    config = msu.carry_config(NEW_CONFIG + IMAGE_IR_BLOCK, RUNNING_CONFIG, frozenset({"AUDIO", "SCREEN"}))
    assert msu.config_blocks(config)["IR"][1:-1] == ["dtoverlay=gpio-ir,gpio_pin=17"]


# The two hardware writers, each with the helper library of its own tree.
WRITERS = {
    "server": (REPO / "rootfs", REPO / "rootfs" / "usr" / "local" / "bin" / "milo-apply-hardware"),
    "satellite": (REPO / "milo-client" / "rootfs",
                  REPO / "milo-client" / "rootfs" / "usr" / "local" / "bin" / "milo-client-apply-hardware"),
}


def test_the_managed_blocks_are_read_from_both_writers_of_the_running_slot():
    """A slot holds the server's writer and the satellite's (one image for both
    roles): each name found is a block one of them writes, and the satellite's
    own audio block is among them, or a satellite's new slot would keep an
    image block its unit removed."""
    tree = REPO / "rootfs"
    satellite = REPO / "milo-client" / "rootfs"
    assert [str(Path(w).relative_to("usr/local/bin")) for w in msu.HARDWARE_WRITERS] == [
        "milo-apply-hardware", "milo-client-apply-hardware"]
    server_blocks = msu.managed_blocks(str(tree))
    assert len(server_blocks) >= 3, server_blocks
    for name in server_blocks:
        assert f"# BEGIN MILO {name}\n" in WRITERS["server"][1].read_text(), name
    assert "CLIENT AUDIO" in msu.managed_blocks(str(satellite))
    assert not server_blocks & set(msu.RELEASE_BLOCKS)
    assert msu.managed_blocks(str(REPO / "no-such-tree")) == frozenset()


# A line that writes config.txt: sed -i, an append, tee, a copy over it. In
# the writers config.txt is "$CONFIG_FILE" or its draft (their "$file" is the EEPROM's
# config); a helper may name it through a local "$file" too.
_WRITE = r'(?:\bsed\s+-i\b|>>|\btee\b|\bcp\b|\bmv\b).*"\$(?:{0})"|"\$(?:{0})".*>>'
_CONFIG_WRITE_RE = re.compile(_WRITE.format("CONFIG_FILE|CONFIG_DRAFT"))
_HELPER_WRITE_RE = re.compile(_WRITE.format("CONFIG_FILE|CONFIG_DRAFT|file"))
# The helper library's own writes, each inside a function that writes a whole
# MILO block or keeps a copy: nothing else of the file.
_BLOCK_HELPERS = {"begin_config_edit", "commit_config_edit", "remove_block", "backup_config"}


def _config_writes(script: str) -> list[str]:
    """Every line of `script` that writes config.txt, an append by the block's
    first line (the heredoc's first non-blank line)."""
    lines = script.splitlines()
    found = []
    for i, line in enumerate(lines):
        code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
        if not _CONFIG_WRITE_RE.search(code):
            continue
        if "<< EOF" in code and ">>" in code:
            found.append(next(b.strip() for b in lines[i + 1:] if b.strip()))
        else:
            found.append(code.strip())
    return found


def _functions_writing_config(library: str) -> set[str]:
    owners = set()
    current = None
    for line in library.splitlines():
        head = re.match(r"^(\w+)\(\) \{", line)
        if head:
            current = head.group(1)
        elif line.startswith("}"):
            current = None
        elif _HELPER_WRITE_RE.search(line.split("#", 1)[0]):
            owners.add(current)
    return owners


@pytest.mark.parametrize("role", sorted(WRITERS))
def test_the_hardware_writer_puts_nothing_in_config_txt_outside_a_block_it_manages(role):
    """A slot install carries config.txt's MILO blocks from the running slot
    and nothing else, so a line a hardware writer writes outside one is lost at
    the first system update — appended, edited with sed -i or tee'd alike.
    Measured twice: `usb_max_current_enable=1` (an Apple SuperDrive, back at
    600 mA, cut off at every spin-up), then `dtparam=audio=on` back and
    `vc4-kms-v3d` without `,noaudio` (vc4hdmi0/1 as ALSA cards 0 and 1). A
    setting every unit holds belongs to the release: SYSTEM_CONFIG_TXT, or
    milo-deploy-update's apply_config_txt for a line of the image's own."""
    tree, writer = WRITERS[role]
    managed = msu.managed_blocks(str(tree))
    writes = _config_writes(writer.read_text())
    assert writes, f"{writer.name}: no config.txt write extracted"
    for first in writes:
        name = first.removeprefix("# BEGIN MILO ")
        assert first != name and name in managed, f"{writer.name}: config.txt write outside a managed block: {first}"
    library = (tree / "usr" / "local" / "lib" / "milo" / "hardware-helpers.sh").read_text()
    owners = _functions_writing_config(library)
    assert owners and owners <= _BLOCK_HELPERS, f"hardware-helpers.sh writes config.txt in {owners - _BLOCK_HELPERS}"


@pytest.mark.parametrize("script", [
    'backup_config\necho "usb_max_current_enable=1" >> "$CONFIG_FILE"\n',
    "sed -i '/^dtparam=audio=on$/d' \"$CONFIG_FILE\"\n",
    'echo dtparam=audio=off | tee -a "$CONFIG_FILE"\n',
], ids=["append", "sed-i", "tee"])
def test_the_write_extractor_sees_a_line_outside_a_block(script):
    """Red on the drifts it guards: the lines that lost the USB current limit
    and the HDMI audio, and a tee."""
    assert _config_writes(script) and not _config_writes(script)[0].startswith("# BEGIN MILO")


def test_the_helper_extractor_sees_a_function_that_edits_config_txt():
    library = 'disable_vc4_audio() {\n    sed -i "s/x/y/" "$file"\n}\nremove_block() {\n    mv -f "$tmp" "$CONFIG_FILE"\n}\n'
    assert _functions_writing_config(library) == {"disable_vc4_audio", "remove_block"}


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
    (new / "var/lib/systemd/rfkill/a-directory").mkdir()
    (new / "var/lib/systemd/rfkill/a-directory/entry").write_text("1\n")
    for root, mtime in ((running, 1_800_000_000), (new, 1_700_000_000)):
        (root / "var/lib/systemd/timesync").mkdir(parents=True)
        (root / msu.CLOCK_FILE).write_text("")
        os.utime(root / msu.CLOCK_FILE, (mtime, mtime))

    msu.carry_unit(str(running), str(new), str(new / "boot" / "firmware"), DISK, 6)

    assert (new / "var/lib/NetworkManager/NetworkManager.state").read_text() == "[main]\nWirelessEnabled=true\n", (
        "Wi-Fi left off by the image strands a unit whose only link is Wi-Fi"
    )
    assert sorted(p.name for p in (new / "var/lib/systemd/rfkill").iterdir()) == ["platform-fe300000.mmcnr:wlan"]
    assert (new / "var/lib/systemd/rfkill/platform-fe300000.mmcnr:wlan").read_text() == "0\n"
    assert (new / msu.CLOCK_FILE).stat().st_mtime == 1_800_000_000, "an offline boot would run at the build date"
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
if os.path.exists(fail) and "--lazy" not in args:
    sys.stderr.write(name + ": failed\n")
    sys.exit(int(open(fail).read() or 1))
if name == "sfdisk":
    print(open(os.path.join(CARD, "table.json")).read())
elif name == "mount" and args[0] == "--bind":
    with open(os.path.join(CARD, "mounts"), "a") as f:
        f.write(args[2] + " bind\n")
elif name == "mount":
    options = args[args.index("-o") + 1] if "-o" in args else ""
    with open(os.path.join(CARD, "mount-options"), "a") as f:
        f.write(options + "\n")
    node, where = [a for i, a in enumerate(args) if a != "-o" and (i == 0 or args[i - 1] != "-o")]
    kind = {{"1": "autoboot", "5": "root", "6": "root"}}.get(node[-1], "boot")
    shutil.copytree(os.path.join(CARD, "release", kind), where, symlinks=True, dirs_exist_ok=True)
    with open(os.path.join(CARD, "mounts"), "a") as f:
        f.write(where + " " + kind + "\n")
elif name == "umount":
    where = args[-1]
    known = os.path.join(CARD, "mounts")
    if args[0] == "--lazy" and (not os.path.exists(known) or where not in dict(
            line.split() for line in open(known))):
        sys.exit(0)
    mounts = [line.split() for line in open(os.path.join(CARD, "mounts")).read().splitlines()]
    kind = dict(mounts)[where]
    with open(os.path.join(CARD, "mounts"), "w") as f:
        f.writelines(w + " " + k + "\n" for w, k in mounts if w != where)
    if kind == "bind":
        sys.exit(0)
    shutil.copytree(where, os.path.join(CARD, "written", kind), symlinks=True, dirs_exist_ok=True)
    for entry in os.listdir(where):
        path = os.path.join(where, entry)
        shutil.rmtree(path) if os.path.isdir(path) and not os.path.islink(path) else os.unlink(path)
elif name == "systemctl" and args[0] == "is-enabled":
    enabled = os.path.join(CARD, "enabled-units")
    units = open(enabled).read().split() if os.path.exists(enabled) else ["ssh.service"]
    print("enabled" if args[1] in units else "disabled")
elif name == "chroot":
    with open(os.path.join(CARD, "chroot-mounts"), "w") as f:
        f.write(open(os.path.join(CARD, "mounts")).read())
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
        (self.card / "release" / "autoboot").mkdir()
        (self.card / "release" / "autoboot" / "autoboot.txt").write_text(msu.autoboot_text(2))
        release_boot = self.card / "release" / "boot"
        release_boot.mkdir()
        (release_boot / "cmdline.txt").write_text(NEW_CMDLINE)
        (release_boot / "config.txt").write_text(NEW_CONFIG)

        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        for name in ("sfdisk", "mount", "umount", "e2fsck", "resize2fs", "tune2fs", "systemctl", "chroot"):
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
def test_a_factory_reset_carries_nothing_of_the_unit_and_leaves_its_marker(tmp_path, monkeypatch, capsys):
    """A factory reset is the unit as from a new card: the slot boots on this
    card (its own PARTUUIDs, nothing else of the running cmdline), with the
    image's passwords, host keys, names and config.txt, and the marker its
    trial formats data on. The running slot and data are still never written:
    the format is the new slot's, in its own trial."""
    card = Card(tmp_path, monkeypatch, 5)

    assert msu.install(["--factory-reset", *card.pieces(BOOT_BODY, ROOT_BODY)]) == 0

    for number in (1, 5, 2, 7):
        assert card.untouched(number), f"p{number} was written"
    assert capsys.readouterr().out == f"6 {NEW_SLOT_ID}\n"
    cmdline = (card.written("boot") / "cmdline.txt").read_text()
    assert cmdline == NEW_CMDLINE.replace("4b31361f-05", f"{DISK}-06"), "the image's line, on this card"
    assert (card.written("boot") / "config.txt").read_text() == NEW_CONFIG
    fstab = (card.written("root") / "etc" / "fstab").read_text()
    assert f"PARTUUID={DISK}-06  /" in fstab and f"PARTUUID={DISK}-03  /boot" in fstab
    root = card.written("root")
    assert (root / "etc" / "shadow").read_text() == "milo:$y$factory:2::::::\n"
    assert (root / "etc" / "hostname").read_text() == "milo\n"
    assert (root / "etc" / "machine-id").read_text() == "build-machine-id\n"
    assert (root / "etc" / "ssh" / "ssh_host_ed25519_key").read_text() == "BUILD KEY"
    assert (root / msu.FACTORY_RESET_MARKER).is_file()
    assert card.ran("systemctl") == [], "SSH and the kiosk start as the image says"
    assert card.mounted_now() == []


def test_the_helper_leaves_the_factory_reset_marker_where_milo_data_reads_it():
    """Two spellings of one path across two programs: a marker written where
    milo-data does not look formats nothing, and the factory reset comes back
    as a unit with all its data, on a fresh system."""
    source = (REPO / "rootfs" / "usr" / "local" / "bin" / "milo-data").read_text()
    module = types.ModuleType("milo_data")
    exec(compile(source.split("\ndef ", 1)[0], "milo-data", "exec"), module.__dict__)  # noqa: S102
    assert module.FACTORY_RESET_MARKER == os.path.join(module.ETC, "factory-reset")
    assert "/" + msu.FACTORY_RESET_MARKER == "/etc/milo/factory-reset" == module.FACTORY_RESET_MARKER
    assert module.TRYBOOT_FLAG == msu.TRYBOOT_FLAG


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


def test_a_leftover_mount_of_an_earlier_run_is_detached_and_the_slot_written(tmp_path, monkeypatch):
    """A run killed between its mount and its unmount (the backend's sudo
    killed, the helper with it) left the target mounted under WORK_DIR: the
    next run detaches it rather than refusing forever with "is mounted"."""
    card = Card(tmp_path, monkeypatch, 5)
    leftover = str(card.work / "root.killed")
    card.mountinfo.write_text(
        card.mountinfo.read_text() + f"40 25 179:6 / {leftover} rw - ext4 {card.dev / 'mmcblk0p6'} rw\n")

    assert msu.install(card.pieces(BOOT_BODY, ROOT_BODY)) == 0

    assert ["--lazy", leftover] in card.ran("umount")
    assert card.partition(6)[:len(ROOT_BODY)] == ROOT_BODY


@needs_xz
def test_an_unmount_that_fails_after_a_failure_does_not_hide_it(tmp_path, monkeypatch):
    """The carry-over failed and then the unmount did too: the error said is
    the carry-over's, the mount is detached, and the slot is wiped."""
    card = Card(tmp_path, monkeypatch, 5)
    pieces = card.pieces(BOOT_BODY, ROOT_BODY)
    (card.card / "release" / "root" / "etc" / "fstab").write_text("proc /proc proc 0 0\n")
    card.fail("umount")

    with pytest.raises(msu.Refused, match="does not mount"):
        msu.install(pieces)

    assert card.mounted_now() == []
    assert [args[0] for args in card.ran("umount")].count("--lazy") == 2
    assert card.partition(6)[:MIB] == bytes(MIB)


# --------------------------------------------------------------------------- #
# The minor paths: a piece that does not decompress, a failing card, the
# unit's service states, its clock, the commit.
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("damage, says", [
    (lambda xz: xz[: len(xz) // 2], "ends before its xz stream"),
    (lambda xz: xz[:64] + bytes(len(xz) - 64), "could not be decompressed"),
], ids=["truncated", "corrupted"])
def test_a_piece_that_does_not_decompress_is_refused(tmp_path, damage, says):
    """Signed as it is (the digest matches the damaged file): the refusal
    says what is wrong with it rather than blaming the manifest."""
    body = os.urandom(2 * MIB)
    piece = tmp_path / "piece.img.xz"
    piece.write_bytes(damage(lzma.compress(body, format=lzma.FORMAT_XZ)))
    node = tmp_path / "partition"
    node.write_bytes(bytes(4 * MIB))

    with pytest.raises(msu.Refused, match=says):
        msu.write_piece(str(piece), hashlib.sha256(piece.read_bytes()).hexdigest(), len(body), str(node))


def test_a_damaged_piece_that_is_not_the_signed_one_is_named_by_its_digest(tmp_path):
    body = os.urandom(MIB)
    piece = tmp_path / "piece.img.xz"
    piece.write_bytes(lzma.compress(body, format=lzma.FORMAT_XZ)[: MIB // 2])
    node = tmp_path / "partition"
    node.write_bytes(bytes(2 * MIB))

    with pytest.raises(msu.Refused, match="sha256"):
        msu.write_piece(str(piece), "0" * 64, len(body), str(node))


def test_a_card_that_fails_a_read_is_one_line_never_a_traceback(monkeypatch, capsys):
    """The backend shows the helper's last line: an OSError's traceback ends
    on the exception's repr, after a screen of frames."""
    monkeypatch.setattr(msu.os, "geteuid", lambda: 0)

    def failing(args):
        raise OSError(5, "Input/output error", "/dev/mmcblk0p6")

    monkeypatch.setitem(msu.COMMANDS, "commit", failing)

    assert msu.main(["milo-system-update", "commit"]) == 1
    err = capsys.readouterr().err
    assert err == "milo-system-update: Input/output error: /dev/mmcblk0p6\n"


@pytest.fixture
def systemctl(tmp_path, monkeypatch):
    """systemctl on PATH: `is-enabled` answers what the test sets, every call
    is logged."""
    states, log = tmp_path / "states.json", tmp_path / "systemctl.log"
    stub = tmp_path / "bin" / "systemctl"
    stub.parent.mkdir()
    stub.write_text(f"""#!/usr/bin/python3 -I
import json, sys
with open({str(log)!r}, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1] == "is-enabled":
    print(json.load(open({str(states)!r})).get(sys.argv[2], ""))
""")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub.parent}:{os.environ['PATH']}")

    def answer(**by_unit):
        states.write_text(json.dumps({unit.replace("_", "-") + ".service": state for unit, state in by_unit.items()}))
        msu.carry_unit_states("/new")
        return [json.loads(line)[2:] for line in log.read_text().splitlines() if json.loads(line)[0] != "is-enabled"]

    return answer


@pytest.mark.parametrize("state, expected", [
    ("enabled", [["unmask", "ssh.service"], ["enable", "ssh.service"]]),
    ("disabled", [["unmask", "ssh.service"], ["disable", "ssh.service"]]),
    ("masked", [["mask", "ssh.service"]]),
    ("enabled-runtime", [["unmask", "ssh.service"], ["disable", "ssh.service"]]),
    ("not-found", []),
])
def test_ssh_starts_on_the_new_slot_as_it_does_on_this_one(systemctl, state, expected):
    """A mask is the owner's, and is carried; an enabling in /run is gone at
    the next boot; a unit the running slot does not know leaves the image's."""
    calls = systemctl(ssh=state, milo_kiosk="disabled")
    assert [call for call in calls if call[-1] == "ssh.service"] == expected


def test_the_clock_moves_forward_and_keeps_the_new_images_owner(tmp_path):
    running, new = tmp_path / "a", tmp_path / "b"
    for root, mtime in ((running, 1_800_000_000), (new, 1_700_000_000)):
        (root / "var/lib/systemd/timesync").mkdir(parents=True)
        (root / msu.CLOCK_FILE).write_text("")
        os.utime(root / msu.CLOCK_FILE, (mtime, mtime))
    owner = (new / msu.CLOCK_FILE).stat().st_uid

    msu.carry_clock(str(running), str(new))

    assert (new / msu.CLOCK_FILE).stat().st_mtime == 1_800_000_000
    assert (new / msu.CLOCK_FILE).stat().st_uid == owner


def test_a_clock_newer_on_the_new_slot_is_kept(tmp_path):
    running, new = tmp_path / "a", tmp_path / "b"
    for root, mtime in ((running, 1_700_000_000), (new, 1_800_000_000)):
        (root / "var/lib/systemd/timesync").mkdir(parents=True)
        (root / msu.CLOCK_FILE).write_text("")
        os.utime(root / msu.CLOCK_FILE, (mtime, mtime))

    msu.carry_clock(str(running), str(new))

    assert (new / msu.CLOCK_FILE).stat().st_mtime == 1_800_000_000


def test_a_clock_the_new_image_lacks_is_created(tmp_path):
    running, new = tmp_path / "a", tmp_path / "b"
    (running / "var/lib/systemd/timesync").mkdir(parents=True)
    (running / msu.CLOCK_FILE).write_text("")
    os.utime(running / msu.CLOCK_FILE, (1_800_000_000, 1_800_000_000))
    new.mkdir()

    msu.carry_clock(str(running), str(new))

    assert (new / msu.CLOCK_FILE).stat().st_mtime == 1_800_000_000


@pytest.mark.parametrize("running, boot", [(5, 2), (6, 3)])
def test_commit_makes_the_firmware_boot_the_slot_that_runs(tmp_path, monkeypatch, running, boot):
    card = Card(tmp_path, monkeypatch, running)
    (card.card / "release" / "autoboot" / "autoboot.txt").write_text(msu.autoboot_text(5 - boot))

    assert msu.commit([]) == 0

    autoboot = card.written("autoboot")
    assert (autoboot / "autoboot.txt").read_text() == msu.autoboot_text(boot)
    assert sorted(p.name for p in autoboot.iterdir()) == ["autoboot.txt"], "the temporary file was left on p1"
    assert card.ran("mount")[0][0] == str(card.dev / "mmcblk0p1")
    assert os.path.exists(msu.COMMIT_MARKER)
    assert card.mounted_now() == [] and list(card.work.iterdir()) == []


def test_a_commit_already_made_writes_nothing(tmp_path, monkeypatch):
    card = Card(tmp_path, monkeypatch, 5)

    assert msu.commit([]) == 0

    assert not card.written("autoboot").exists() or (
        card.written("autoboot") / "autoboot.txt").read_text() == msu.autoboot_text(2)
    assert os.path.exists(msu.COMMIT_MARKER), "the deadline would reboot a committed slot"
    assert card.mounted_now() == []


# --------------------------------------------------------------------------- #
# fall-back: the boot counter's way to the other slot (milo-boot-count).
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("running, other_boot", [(6, 2), (5, 3)])
def test_fall_back_makes_the_firmware_boot_the_other_slot(tmp_path, monkeypatch, running, other_boot):
    """The only write is autoboot.txt; the other slot is read, never written
    (mounted read-only, its journal not replayed), and this slot is not marked
    committed: it is the one left."""
    card = Card(tmp_path, monkeypatch, running)
    other = 11 - running
    _a_whole_system(card, other)

    assert msu.fall_back([]) == 0

    assert (card.written("autoboot") / "autoboot.txt").read_text() == msu.autoboot_text(other_boot)
    assert all(card.untouched(number) for number in LAYOUT if number != 1)
    options = (card.card / "mount-options").read_text().splitlines()
    assert options[:2] == ["ro,noload", "ro"], "the other slot is only read"
    assert not os.path.exists(msu.COMMIT_MARKER)
    assert card.mounted_now() == []


def _a_whole_system(card, root):
    """The other slot as `install` leaves it: a kernel, and a cmdline.txt naming
    its own root on this card."""
    boot = card.card / "release" / "boot"
    (boot / "kernel_2712.img").write_bytes(b"kernel")
    (boot / "cmdline.txt").write_text(NEW_CMDLINE.replace("4b31361f-05", f"{DISK}-{root:02d}"))


@pytest.mark.parametrize("break_it", [
    lambda card: (card.card / "release" / "root" / "etc" / "milo" / "slot-id").unlink(),
    lambda card: (card.card / "release" / "root" / "etc" / "milo" / "factory-reset").write_text("x"),
    lambda card: (card.card / "release" / "boot" / "kernel_2712.img").unlink(),
    lambda card: (card.card / "release" / "boot" / "cmdline.txt").write_text(NEW_CMDLINE),
], ids=["no-slot-id", "factory-reset-never-run", "no-kernel", "cmdline-not-carried"])
def test_fall_back_refuses_a_slot_that_holds_no_system(tmp_path, monkeypatch, break_it):
    """A slot a failed install wiped, one never written (a fresh image's slot
    B), one a factory reset wrote and never ran, one whose install was cut
    before its carry-over: pointed at, the firmware would boot nothing, or a
    server with nothing of this unit."""
    card = Card(tmp_path, monkeypatch, 6)
    _a_whole_system(card, 5)
    break_it(card)

    with pytest.raises(msu.Refused, match="holds no system"):
        msu.fall_back([])

    assert not (card.written("autoboot") / "autoboot.txt").exists()
    assert card.mounted_now() == []


def test_fall_back_is_refused_on_a_trial(tmp_path, monkeypatch):
    card = Card(tmp_path, monkeypatch, 6)
    (tmp_path / "tryboot").write_bytes((1).to_bytes(4, "big"))

    with pytest.raises(msu.Refused, match="on trial"):
        msu.fall_back([])
    assert card.ran("mount") == []


@needs_xz
@pytest.mark.parametrize("satellite", [True, False], ids=["satellite", "server"])
def test_a_satellites_new_slot_is_made_a_satellite_by_its_own_conversion(tmp_path, monkeypatch, satellite):
    """The pieces are the image's, a server: left so, the satellite's first boot
    of its new system is a server's, a trial that cannot reboot to convert. Its
    own conversion runs in its chroot, with what the chroot needs mounted, and
    nothing is left mounted after."""
    card = Card(tmp_path, monkeypatch, 5)
    if satellite:
        (card.card / "enabled-units").write_text("ssh.service milo-client.service\n")

    assert msu.install(card.pieces(BOOT_BODY, ROOT_BODY)) == 0

    chroots = card.ran("chroot")
    if not satellite:
        assert chroots == []
        return
    new = card.ran("mount")[0][1]
    assert chroots == [[new, *msu.CLIENT_ROLE]]
    during = (card.card / "chroot-mounts").read_text()
    assert all(f"{new}/{name} bind" in during for name in msu.CHROOT_BINDS)
    assert f"{new}/boot/firmware boot" in during, "config.txt is the new slot's own"
    assert card.mounted_now() == []


@needs_xz
def test_a_conversion_that_fails_wipes_the_slot(tmp_path, monkeypatch):
    card = Card(tmp_path, monkeypatch, 5)
    (card.card / "enabled-units").write_text("milo-client.service\n")
    card.fail("chroot")

    with pytest.raises(msu.Refused, match="could not be made a satellite"):
        msu.install(card.pieces(BOOT_BODY, ROOT_BODY))

    assert card.partition(6)[:1024 * 1024] == bytes(1024 * 1024)
    assert card.mounted_now() == []


def test_the_conversion_the_helper_runs_is_one_milo_first_boot_answers():
    """`apply-client-role` is a word two programs spell: renamed in one, the
    chroot runs the whole first boot (role detection, a reboot) in a slot."""
    first_boot = (REPO / "rootfs" / "usr" / "local" / "bin" / "milo-first-boot").read_text()
    assert msu.CLIENT_ROLE[0] == "/usr/local/bin/milo-first-boot"
    assert f'"${{1:-}}" == "{msu.CLIENT_ROLE[1]}"' in first_boot


@needs_xz
def test_a_write_cut_short_leaves_a_slot_that_does_not_mount(tmp_path, monkeypatch):
    """The head of a piece (its superblock) is written last: a power cut in the
    minutes of a write leaves zeros there, never half a system a fallback could
    take for one."""
    card = Card(tmp_path, monkeypatch, 5)
    pieces = card.pieces(BOOT_BODY, ROOT_BODY)
    real_write = msu._write_all
    calls = []

    def cut(fd, data):
        calls.append(len(data))
        if sum(calls) > MIB // 2:
            raise OSError(5, "power cut")
        real_write(fd, data)

    real_wipe = msu.wipe_head
    wiped = []

    def wipe_before_only(node):
        # A power cut runs no cleanup: only the wipes before the write happen.
        wiped.append(node)
        if len(wiped) <= 2:
            real_wipe(node)

    monkeypatch.setattr(msu, "_write_all", cut)
    monkeypatch.setattr(msu, "wipe_head", wipe_before_only)
    with pytest.raises(OSError):
        msu.install(pieces)

    assert len(wiped) == 4, "two before the write, two in the cleanup a power cut never runs"
    assert card.partition(3)[:msu.HEAD_BYTES] == bytes(msu.HEAD_BYTES)
    assert card.partition(6)[:msu.HEAD_BYTES] == bytes(msu.HEAD_BYTES)
