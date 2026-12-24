"""The A/B card's data partition: laid out, mounted and filled by the unit itself.

Three programs share one geometry (`rootfs/etc/milo/ab-layout`) and one list of
paths (`rootfs/etc/milo/data-paths`): `pi-gen/make-ab-image.sh` builds the image
slot A boots from, `milo-data prepare` grows the card at its first boot (slot A
to a whole slot, slot B and data created), `milo-data-generator` mounts the data
partition and binds every listed path from it, and `milo-data seed` fills it once
from the slot. If they disagree, a unit boots with its settings, its WiFi
networks and its journal on a root the next system update replaces, or holds its
boot for a partition that will never exist.

The outside world here is real where it can run unprivileged: sfdisk on a sparse
file, the generator against a fake sysfs and mount table, mtools and debugfs on a
synthetic pi-gen image. What needs root on a block device (partx, resize2fs,
mkfs on a loop device, the mounts) is measured on a card in a unit instead.
"""
import json
import os
import shutil
import subprocess
import types
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
LAYOUT = REPO / "rootfs" / "etc" / "milo" / "ab-layout"
PATHS = REPO / "rootfs" / "etc" / "milo" / "data-paths"
GENERATOR = REPO / "rootfs" / "usr" / "lib" / "systemd" / "system-generators" / "milo-data-generator"
MAKE_AB = REPO / "pi-gen" / "make-ab-image.sh"
MIB = 2048  # sectors

SFDISK = shutil.which("sfdisk") or shutil.which("sfdisk", path="/usr/sbin:/sbin")


def _load_milo_data():
    """The program as a module, compiled in memory: an import would leave a
    __pycache__ in rootfs/, which deploys every file it holds."""
    path = REPO / "rootfs" / "usr" / "local" / "bin" / "milo-data"
    module = types.ModuleType("milo_data")
    module.__file__ = str(path)
    exec(compile(path.read_text(), str(path), "exec"), module.__dict__)  # noqa: S102 -- our own program
    return module


md = _load_milo_data()
LAYOUT_VALUES = md.read_layout(str(LAYOUT))


def _shipped_root_size():
    return 5416 * MIB  # the v0.1.6 image's root, measured by gate G3


def _shipped_table_script(root_sectors=None):
    """The table make-ab-image.sh writes, from the same geometry."""
    lay = LAYOUT_VALUES
    root_sectors = root_sectors or _shipped_root_size()
    at1 = lay["FIRST_MIB"] * MIB
    at2 = at1 + lay["AUTOBOOT_MIB"] * MIB
    at3 = at2 + lay["BOOT_MIB"] * MIB
    at4 = at3 + lay["BOOT_MIB"] * MIB
    at5 = at4 + lay["EBR_GAP_MIB"] * MIB
    return "\n".join([
        "label: dos", "label-id: 0xde1d092f", "unit: sectors", "",
        f"start={at1}, size={lay['AUTOBOOT_MIB'] * MIB}, type=c",
        f"start={at2}, size={lay['BOOT_MIB'] * MIB}, type=c",
        f"start={at3}, size={lay['BOOT_MIB'] * MIB}, type=c",
        f"start={at4}, size={at5 + root_sectors - at4}, type=5",
        f"start={at5}, size={root_sectors}, type=83",
    ]) + "\n"


def _card(tmp_path, mib, name="card.img"):
    card = tmp_path / name
    with open(card, "wb") as f:
        f.truncate(mib * 1024 * 1024)
    subprocess.run([SFDISK, "--quiet", str(card)], input=_shipped_table_script(),
                   text=True, check=True)
    return card


def _partitions(card):
    table = md.read_table(str(card))
    return table, {int(p["node"][len(table["device"]):]): p for p in table["partitions"]}


needs_sfdisk = pytest.mark.skipif(SFDISK is None, reason="sfdisk is not installed")
if SFDISK:
    os.environ["PATH"] = os.path.dirname(SFDISK) + os.pathsep + os.environ.get("PATH", "")


# ── milo-data prepare: the table ─────────────────────────────────────────────

@needs_sfdisk
def test_a_flashed_card_is_laid_out_into_two_slots_and_data(tmp_path):
    """The first boot's one table write: slot A grown to a slot, slot B a slot
    after it, data the rest of the card, the boot partitions and the disk id
    untouched — the firmware and both cmdline.txt name partitions by that id."""
    card = _card(tmp_path, 29800)  # a 32 GB card, as the satellites carry
    before, old = _partitions(card)
    script, reason = md.plan_table(before, os.path.getsize(card) // 512, LAYOUT_VALUES)
    assert script and reason is None
    md.write_table(str(card), script)

    after, new = _partitions(card)
    slot = LAYOUT_VALUES["SLOT_MIB"] * MIB
    assert sorted(new) == [1, 2, 3, 4, 5, 6, 7]
    assert after["id"] == before["id"]
    for n in (1, 2, 3):
        assert (new[n]["start"], new[n]["size"], new[n]["type"]) == \
            (old[n]["start"], old[n]["size"], old[n]["type"])
    assert new[5]["start"] == old[5]["start"] and new[5]["size"] == slot
    assert new[6]["size"] == slot and new[6]["start"] > new[5]["start"] + slot
    assert new[7]["start"] > new[6]["start"] + slot
    card_end = os.path.getsize(card) // 512
    assert new[7]["start"] + new[7]["size"] <= card_end < new[7]["start"] + new[7]["size"] + MIB
    assert new[4]["start"] + new[4]["size"] == new[7]["start"] + new[7]["size"]
    assert new[7]["size"] >= LAYOUT_VALUES["DATA_MIN_MIB"] * MIB


@needs_sfdisk
def test_a_laid_out_card_is_never_laid_out_again(tmp_path):
    """Every boot after the first finds p7 and stops: the one guarantee that a
    unit's data partition is never rewritten under it."""
    card = _card(tmp_path, 29800)
    table, _ = _partitions(card)
    md.write_table(str(card), md.plan_table(table, os.path.getsize(card) // 512, LAYOUT_VALUES)[0])
    table, _ = _partitions(card)
    script, reason = md.plan_table(table, os.path.getsize(card) // 512, LAYOUT_VALUES)
    assert script is None and "already" in reason


@needs_sfdisk
def test_a_card_too_small_is_left_as_flashed(tmp_path):
    """A 16 GB card cannot hold two slots and data: slot A keeps running on it,
    unpartitioned further, rather than on a data partition too small to stage
    a download."""
    card = _card(tmp_path, 15000)
    table, _ = _partitions(card)
    script, reason = md.plan_table(table, os.path.getsize(card) // 512, LAYOUT_VALUES)
    assert script is None and "too small" in reason


@needs_sfdisk
def test_a_table_that_is_not_the_shipped_one_is_left_alone(tmp_path):
    """A card someone repartitioned is not guessed at."""
    card = tmp_path / "other.img"
    with open(card, "wb") as f:
        f.truncate(29800 * 1024 * 1024)
    subprocess.run([SFDISK, "--quiet", str(card)], text=True, check=True,
                   input="label: dos\nstart=8192, size=1048576, type=c\nstart=1056768, type=83\n")
    table, _ = _partitions(card)
    script, reason = md.plan_table(table, os.path.getsize(card) // 512, LAYOUT_VALUES)
    assert script is None and "unexpected" in reason


# ── milo-data-generator ──────────────────────────────────────────────────────

def _fake_unit(tmp_path, *, disk="mmcblk0", root=5, disk_mib=29800, slot_id=True,
               root_start=None):
    sysroot = tmp_path / "root"
    (sysroot / "etc" / "milo").mkdir(parents=True)
    shutil.copy(LAYOUT, sysroot / "etc" / "milo" / "ab-layout")
    shutil.copy(PATHS, sysroot / "etc" / "milo" / "data-paths")
    if slot_id:
        (sysroot / "etc" / "milo" / "slot-id").write_text(str(uuid.uuid4()) + "\n")
    part = disk + ("p" if disk[-1].isdigit() else "")
    lay = LAYOUT_VALUES
    p5_start = root_start or (lay["FIRST_MIB"] + lay["AUTOBOOT_MIB"] + 2 * lay["BOOT_MIB"]
                              + lay["EBR_GAP_MIB"]) * MIB
    sysfs = tmp_path / "sys"
    disk_dir = sysfs / "class" / "block" / disk
    starts = {2: lay["FIRST_MIB"] * MIB, 5: p5_start,
              6: p5_start + (lay["SLOT_MIB"] + lay["EBR_GAP_MIB"]) * MIB}
    for n, start in starts.items():
        d = disk_dir / f"{part}{n}"
        d.mkdir(parents=True)
        (d / "partition").write_text(f"{n}\n")
        (d / "start").write_text(f"{start}\n")
        (sysfs / "class" / "block" / f"{part}{n}").symlink_to(d)
    (disk_dir / "size").write_text(f"{disk_mib * MIB}\n")
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(f"22 1 179:{root} / / rw,noatime shared:1 - ext4 /dev/{part}{root} rw\n")
    out = tmp_path / "out"
    out.mkdir()
    env = dict(os.environ, MILO_DATA_SYSROOT=str(sysroot), MILO_DATA_MOUNTINFO=str(mountinfo),
               MILO_DATA_SYSFS=str(sysfs))
    subprocess.run(["sh", str(GENERATOR), str(out)], env=env, check=True)
    return out


def _unit(path):
    sections, current = {}, None
    for line in path.read_text().splitlines():
        if line.startswith("["):
            current = sections.setdefault(line.strip("[]"), {})
        elif "=" in line and current is not None:
            key, _, value = line.partition("=")
            current[key] = value
    return sections


def test_the_generator_mounts_data_and_binds_every_listed_path(tmp_path):
    """Every path of data-paths is bound from /data/state, after data and the
    seed, before local-fs.target, and only wanted by it — so a data partition
    that cannot mount leaves the slot on its own copies, never in emergency
    mode."""
    out = _fake_unit(tmp_path)
    data = _unit(out / "data.mount")
    assert data["Mount"]["What"] == "/dev/mmcblk0p7"
    assert data["Mount"]["Where"] == "/data"
    assert "milo-data-prepare.service" in data["Unit"]["Requires"]
    listed = [entry[0] for entry in md.read_data_paths(str(PATHS))]
    assert len(listed) >= 5
    for path in listed:
        name = subprocess.run(["systemd-escape", "--path", "--suffix=mount", path],
                              capture_output=True, text=True, check=True).stdout.strip()
        unit = _unit(out / name)
        assert unit["Mount"]["What"] == "/data/state" + path
        assert unit["Mount"]["Where"] == path
        assert unit["Mount"]["Options"] == "bind"
        assert set(unit["Unit"]["Requires"].split()) == {"data.mount", "milo-data-seed.service"}
        assert set(unit["Unit"]["After"].split()) == {"data.mount", "milo-data-seed.service"}
        assert (out / "local-fs.target.wants" / name).is_symlink()
    wanted = sorted(p.name for p in (out / "local-fs.target.wants").iterdir())
    assert len(wanted) == len(listed) + 1 and "data.mount" in wanted
    assert not (out / "local-fs.target.requires").exists()


def test_the_data_partition_is_p7_of_the_roots_own_disk(tmp_path):
    """A slot booted from USB is on sda: its data is sda7, not mmcblk0p7. And
    slot B (root p6) mounts the same data."""
    assert _unit(_fake_unit(tmp_path / "usb", disk="sda") / "data.mount")["Mount"]["What"] == "/dev/sda7"
    assert _unit(_fake_unit(tmp_path / "b", root=6) / "data.mount")["Mount"]["What"] == "/dev/mmcblk0p7"


@pytest.mark.parametrize("case", [{"root": 2}, {"slot_id": False}, {"disk_mib": 15000}],
                         ids=["old layout, root on p2", "not a slot", "card too small"])
def test_the_generator_does_nothing_off_an_ab_card(tmp_path, case):
    """Every Milō update installs this file on units of the old layout too
    (p1 boot, p2 root): there it must emit nothing, or the next boot of the
    server would wait on a partition it does not have."""
    assert list(_fake_unit(tmp_path, **case).iterdir()) == []


@needs_sfdisk
@pytest.mark.parametrize("spare_mib", [0, -1])
def test_the_generator_and_the_layout_agree_on_the_smallest_card(tmp_path, spare_mib):
    """The generator mounts p7 exactly when milo-data creates it: a card one
    MiB short of the minimum gets neither, a card of exactly the minimum gets
    both. Two spellings of one arithmetic, held equal at the edge."""
    lay = LAYOUT_VALUES
    p5 = (lay["FIRST_MIB"] + lay["AUTOBOOT_MIB"] + 2 * lay["BOOT_MIB"] + lay["EBR_GAP_MIB"])
    minimum = p5 + 2 * (lay["SLOT_MIB"] + lay["EBR_GAP_MIB"]) + lay["DATA_MIN_MIB"]
    card_mib = minimum + spare_mib
    card = _card(tmp_path, card_mib)
    table, _ = _partitions(card)
    planned = md.plan_table(table, card_mib * MIB, lay)[0] is not None
    generated = (_fake_unit(tmp_path / "unit", disk_mib=card_mib) / "data.mount").exists()
    assert planned == generated == (spare_mib >= 0)


# ── milo-data seed ───────────────────────────────────────────────────────────

def test_seed_copies_the_slots_copy_once_and_creates_what_is_missing(tmp_path, monkeypatch):
    """What the image put under a listed path (the camilladsp configs, the
    Navidrome settings) is what the unit starts with; a path the slot lacks is
    created with its declared owner and mode; and a path already on data is
    never touched again — the next slot's copy is the one hidden."""
    me = os.getuid()
    user = subprocess.run(["id", "-un"], capture_output=True, text=True, check=True).stdout.strip()
    group = subprocess.run(["id", "-gn"], capture_output=True, text=True, check=True).stdout.strip()
    slot = tmp_path / "slot"
    (slot / "present" / "camilladsp").mkdir(parents=True)
    (slot / "present" / "camilladsp" / "config.yml").write_text("from the image\n")
    (slot / "present").chmod(0o700)
    (slot / "kept").mkdir()
    (slot / "kept" / "file").write_text("new slot\n")
    paths = tmp_path / "data-paths"
    paths.write_text(
        f"{slot / 'present'}  {user} {group} 0755\n"
        f"{slot / 'absent'}   {user} {group} 0700\n"
        f"{slot / 'kept'}     {user} {group} 0755\n")
    state = tmp_path / "data" / "state"
    already = Path(str(state) + str(slot / "kept"))
    already.mkdir(parents=True)
    (already / "file").write_text("the unit's own\n")
    monkeypatch.setattr(md, "PATHS_FILE", str(paths))
    monkeypatch.setattr(md, "STATE_DIR", str(state))

    assert md.seed() == 0

    copied = Path(str(state) + str(slot / "present"))
    assert (copied / "camilladsp" / "config.yml").read_text() == "from the image\n"
    assert oct(copied.stat().st_mode & 0o7777) == "0o755", "the declared mode, not the slot's"
    created = Path(str(state) + str(slot / "absent"))
    assert created.is_dir() and created.stat().st_uid == me
    assert oct(created.stat().st_mode & 0o7777) == "0o700"
    assert (already / "file").read_text() == "the unit's own\n"
    assert not list(state.rglob("*.seeding"))


def test_every_data_path_is_owned_by_an_account_every_image_has():
    """seed creates a missing path for its declared owner: an owner the image
    does not create would leave that path off data on every unit. The image's
    accounts are root, pi-gen's first user, the system groups, and the ones the
    stage creates."""
    config = (REPO / "pi-gen" / "config").read_text()
    first_user = next(line.split("=", 1)[1].strip('"') for line in config.splitlines()
                      if line.startswith("FIRST_USER_NAME="))
    stage = "\n".join(p.read_text() for p in (REPO / "pi-gen" / "stage-milo").glob("*/*.sh"))
    created = {line.split()[-1] for line in stage.splitlines() if "useradd" in line}
    accounts = {"root", first_user, *created}
    entries = md.read_data_paths(str(PATHS))
    assert len(entries) >= 5
    for path, owner, group, mode in entries:
        assert path.startswith("/") and not path.endswith("/")
        assert owner in accounts, f"{path}: {owner} is not an account the image creates"
        assert group in accounts | {"systemd-journal"}, f"{path}: {group}"
        assert 0 < mode <= 0o7777
    assert len({e[0] for e in entries}) == len(entries)


# ── make-ab-image.sh ─────────────────────────────────────────────────────────

IMAGE_TOOLS = ("sfdisk", "mcopy", "mtype", "mkfs.vfat", "debugfs", "e2fsck", "mke2fs", "resize2fs")


def _tool_path():
    return os.pathsep.join([os.environ.get("PATH", ""), "/usr/sbin", "/sbin"])


def _missing_tools():
    return [t for t in IMAGE_TOOLS if shutil.which(t, path=_tool_path()) is None]


def _pigen_image(tmp_path, cmdline_tail="resize cgroup_enable=memory panic=10"):
    """A stand-in for pi-gen's output: p1 FAT with cmdline.txt, p2 ext4 with fstab."""
    env = dict(os.environ, PATH=_tool_path(), MTOOLS_SKIP_CHECK="1")
    rootdir = tmp_path / "rootdir"
    (rootdir / "etc" / "milo").mkdir(parents=True)
    (rootdir / "etc" / "fstab").write_text(
        "proc /proc proc defaults 0 0\n"
        "PARTUUID=abcd1234-01  /boot/firmware  vfat    defaults          0       2\n"
        "PARTUUID=abcd1234-02  /               ext4    defaults,noatime  0       1\n")
    boot, root = tmp_path / "boot.img", tmp_path / "root.img"
    with open(boot, "wb") as f:
        f.truncate(64 * 1024 * 1024)
    subprocess.run(["mkfs.vfat", "-F", "32", "-n", "BOOTFS", str(boot)], env=env, check=True,
                   capture_output=True)
    cmdline = tmp_path / "cmdline.txt"
    cmdline.write_text("console=tty1 root=PARTUUID=abcd1234-02 rootfstype=ext4 fsck.repair=yes "
                       f"rootwait {cmdline_tail}\n")
    subprocess.run(["mcopy", "-i", str(boot), str(cmdline), "::cmdline.txt"], env=env, check=True)
    with open(root, "wb") as f:
        f.truncate(64 * 1024 * 1024)
    subprocess.run(["mke2fs", "-q", "-t", "ext4", "-d", str(rootdir), str(root)], env=env, check=True)
    image = tmp_path / "pigen.img"
    with open(image, "wb") as f:
        f.truncate((8 + 64 + 64) * 1024 * 1024)
    subprocess.run(["sfdisk", "--quiet", str(image)], env=env, text=True, check=True,
                   input="label: dos\nlabel-id: 0xabcd1234\n"
                         "start=16384, size=131072, type=c\nstart=147456, size=131072, type=83\n")
    for piece, seek in ((boot, 16384), (root, 147456)):
        subprocess.run(["dd", f"if={piece}", f"of={image}", "bs=512", f"seek={seek}",
                        "conv=notrunc,sparse", "status=none"], check=True)
    return image, env


@pytest.fixture
def image_tools():
    missing = _missing_tools()
    if missing:
        if os.environ.get("CI"):
            pytest.fail(f"CI must install {missing} (lint.yml)")
        pytest.skip(f"not installed here: {missing}")


def _extract(image, start, count, dest):
    subprocess.run(["dd", f"if={image}", f"of={dest}", "bs=512", f"skip={start}",
                    f"count={count}", "conv=sparse", "status=none"], check=True)
    return dest


def test_make_ab_image_lays_out_what_slot_a_boots(tmp_path, image_tools):
    """The published image: autoboot.txt booting p2 and trying p3, boot-a's
    cmdline naming root p5 without `resize`, slot A's fstab naming p5 and p2,
    and the slot's identity and system epoch — the firmware, the initramfs and
    systemd each read one of these, and none can be fixed on a unit that does
    not boot."""
    image, env = _pigen_image(tmp_path)
    out = tmp_path / "ab.img"
    subprocess.run(["bash", str(MAKE_AB), str(image), str(out)], env=env, check=True,
                   capture_output=True)

    table = json.loads(subprocess.run(["sfdisk", "--json", str(out)], env=env, capture_output=True,
                                      text=True, check=True).stdout)["partitiontable"]
    parts = {int(p["node"][len(table["device"]):]): p for p in table["partitions"]}
    lay = LAYOUT_VALUES
    assert table["id"] == "0xabcd1234"
    assert sorted(parts) == [1, 2, 3, 4, 5]
    assert parts[1]["start"] == lay["FIRST_MIB"] * MIB
    assert parts[1]["size"] == lay["AUTOBOOT_MIB"] * MIB
    assert parts[2]["size"] == parts[3]["size"] == lay["BOOT_MIB"] * MIB
    assert parts[4]["type"] == "5" and parts[5]["size"] == 64 * MIB
    assert parts[5]["start"] == parts[4]["start"] + lay["EBR_GAP_MIB"] * MIB

    p1 = _extract(out, parts[1]["start"], parts[1]["size"], tmp_path / "p1.img")
    autoboot = subprocess.run(["mtype", "-i", str(p1), "::autoboot.txt"], env=env,
                              capture_output=True, text=True, check=True).stdout
    assert autoboot.split() == ["[all]", "tryboot_a_b=1", "boot_partition=2",
                                "[tryboot]", "boot_partition=3"]
    p2 = _extract(out, parts[2]["start"], parts[2]["size"], tmp_path / "p2.img")
    cmdline = subprocess.run(["mtype", "-i", str(p2), "::cmdline.txt"], env=env,
                             capture_output=True, text=True, check=True).stdout.split()
    assert "root=PARTUUID=abcd1234-05" in cmdline and "resize" not in cmdline
    assert "panic=10" in cmdline

    p5 = _extract(out, parts[5]["start"], parts[5]["size"], tmp_path / "p5.img")

    def cat(path):
        return subprocess.run(["debugfs", "-R", f"cat {path}", str(p5)], env=env,
                              capture_output=True, text=True, check=True).stdout

    mounts = {line.split()[1]: line.split()[0] for line in cat("/etc/fstab").splitlines()}
    assert mounts["/"] == "PARTUUID=abcd1234-05"
    assert mounts["/boot/firmware"] == "PARTUUID=abcd1234-02"
    assert uuid.UUID(cat("/etc/milo/slot-id").strip())
    epoch = subprocess.run(["bash", "-c", f". '{REPO / 'system-manifest.env'}'; echo $SYSTEM_EPOCH"],
                           capture_output=True, text=True, check=True).stdout.strip()
    assert cat("/etc/milo/system-epoch").strip() == epoch and epoch.isdigit()


def test_make_ab_image_refuses_a_cmdline_without_panic(tmp_path, image_tools):
    """Without panic=10 (system-manifest.env), a slot whose root does not come
    up waits in an initramfs shell instead of rebooting into the slot that
    worked: the image is refused, never published."""
    image, env = _pigen_image(tmp_path, cmdline_tail="resize cgroup_enable=memory")
    result = subprocess.run(["bash", str(MAKE_AB), str(image), str(tmp_path / "ab.img")],
                            env=env, capture_output=True, text=True)
    assert result.returncode != 0 and "panic=10" in result.stderr


def test_the_slot_pieces_are_the_slot_the_image_boots(tmp_path, image_tools):
    """What a system update writes into a unit's other slot is cut from the image
    a card is flashed with: boot-a byte for byte, and root-a's filesystem — the
    same one, with its slot id, shrunk to its smallest so the download and the
    write carry no empty blocks. A piece that differed from the image would be a
    system no card was ever tested with, installed by the update alone."""
    image, env = _pigen_image(tmp_path)
    out, slots = tmp_path / "ab.img", tmp_path / "slots"
    slots.mkdir()
    subprocess.run(["bash", str(MAKE_AB), str(image), str(out), str(slots)], env=env, check=True,
                   capture_output=True)

    table = json.loads(subprocess.run(["sfdisk", "--json", str(out)], env=env, capture_output=True,
                                      text=True, check=True).stdout)["partitiontable"]
    parts = {int(p["node"][len(table["device"]):]): p for p in table["partitions"]}
    boot = (slots / "boot.img").read_bytes()
    p2 = _extract(out, parts[2]["start"], parts[2]["size"], tmp_path / "p2.img").read_bytes()
    assert len(boot) >= 1024 * 1024 and p2[:len(boot)] == boot

    piece = slots / "root.img"
    p5 = _extract(out, parts[5]["start"], parts[5]["size"], tmp_path / "p5.img")
    assert subprocess.run(["e2fsck", "-fn", str(piece)], env=env, capture_output=True).returncode == 0
    assert piece.stat().st_size < p5.stat().st_size

    def read(fs, what):
        return subprocess.run(["debugfs", "-R", what, str(fs)], env=env, capture_output=True,
                              text=True, check=True).stdout

    def uuid_of(fs):
        return next(line.split()[-1] for line in read(fs, "stats").splitlines()
                    if line.startswith("Filesystem UUID"))

    assert uuid_of(piece) == uuid_of(p5)
    for path in ("/etc/milo/slot-id", "/etc/milo/system-epoch", "/etc/fstab"):
        assert read(piece, f"cat {path}") == read(p5, f"cat {path}") != ""


# ── milo-data prepare: the factory reset ────────────────────────────────────

@pytest.fixture
def reset_slot(tmp_path, monkeypatch):
    """A slot a factory reset wrote: its marker, the firmware's tryboot flag,
    and every program it runs recorded instead of run."""
    etc = tmp_path / "etc"
    etc.mkdir()
    marker = etc / "factory-reset"
    marker.write_text("format\n")
    flag = tmp_path / "tryboot"
    calls = []

    def run(argv, **kwargs):
        calls.append((list(argv), marker.exists()))
        return subprocess.CompletedProcess(argv, run.code, "", "refused" if run.code else "")

    run.code = 0
    monkeypatch.setattr(md, "ETC", str(etc))
    monkeypatch.setattr(md, "FACTORY_RESET_MARKER", str(marker))
    monkeypatch.setattr(md, "TRYBOOT_FLAG", str(flag))
    monkeypatch.setattr(md.subprocess, "run", run)
    monkeypatch.setattr(md.os, "sync", lambda: None)

    def tryboot(value):
        if value is None:
            flag.unlink(missing_ok=True)
        else:
            flag.write_bytes(value.to_bytes(4, "big"))

    return types.SimpleNamespace(marker=marker, calls=calls, tryboot=tryboot, run=run)


def _programs(slot):
    return ["commit" if argv[0] == md.SYSTEM_HELPER else argv[0] for argv, _ in slot.calls]


def test_a_factory_reset_commits_its_slot_then_formats_data(reset_slot):
    """The marker outlives the format and goes right after it: a slot booted
    for good must never meet it again, or every boot would format the unit's
    data."""
    reset_slot.tryboot(1)

    assert md.factory_reset("mmcblk0") == 0

    assert _programs(reset_slot) == ["commit", "mkfs.ext4"]
    mkfs, marked = reset_slot.calls[1]
    assert mkfs[-1] == "/dev/mmcblk0p7" and "-L" in mkfs and md.DATA_LABEL in mkfs
    assert marked, "a cut here must find the marker at the next boot"
    assert not reset_slot.marker.exists()


@pytest.mark.parametrize("cut_at", ["mkfs.ext4", "commit"])
def test_a_reset_cut_by_the_mains_is_finished_or_never_happened(reset_slot, cut_at):
    """Cut in the format, p7 has no filesystem and nothing else ever makes one:
    the slot must be booted again and format again. Cut before the commit, the
    slot that asked for the reset runs, and its data must be whole."""
    reset_slot.tryboot(1)
    real_run = md.subprocess.run

    def cut(argv, **kwargs):
        if cut_at in argv:
            raise KeyboardInterrupt
        return real_run(argv, **kwargs)

    md.subprocess.run = cut
    with pytest.raises(KeyboardInterrupt):
        md.factory_reset("mmcblk0")
    md.subprocess.run = real_run
    assert reset_slot.marker.exists()
    if cut_at == "commit":
        assert _programs(reset_slot) == []
        return

    assert _programs(reset_slot) == ["commit"]
    reset_slot.tryboot(0)
    assert md.factory_reset("mmcblk0") == 0
    assert _programs(reset_slot) == ["commit", "mkfs.ext4"]
    assert not reset_slot.marker.exists()


@pytest.mark.parametrize("flag", [0, None], ids=["committed-slot", "firmware-silent"])
def test_a_marker_met_outside_the_trial_formats_nothing(reset_slot, flag):
    """Only the reset's own trial may begin it: a boot the firmware does not
    call a trial is a slot booted for good, whose data is the unit's."""
    reset_slot.tryboot(flag)

    assert md.factory_reset("mmcblk0") == 0

    assert reset_slot.calls == []
    assert reset_slot.marker.exists()


def test_a_commit_refused_leaves_data_whole(reset_slot):
    """The deadline then sends the firmware back to the slot that asked."""
    reset_slot.tryboot(1)
    reset_slot.run.code = 1

    assert md.factory_reset("mmcblk0") == 1
    assert _programs(reset_slot) == ["commit"]


def test_a_root_that_cannot_be_written_formats_nothing(reset_slot, monkeypatch):
    """Its marker could never be dropped: data would be formatted at every boot."""
    reset_slot.tryboot(0)
    reset_slot.marker.write_text(md.RESET_BEGUN)

    def read_only(*_args):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(md.os, "replace", read_only)
    with pytest.raises(OSError):
        md.factory_reset("mmcblk0")
    assert reset_slot.calls == []


# ── milo-data prepare: a first boot cut before the root filesystem grew ─────

@pytest.mark.parametrize("filled, grows", [(0.4, True), (0.97, False)], ids=["cut", "at size"])
def test_a_root_left_small_by_a_cut_first_boot_is_grown_at_the_next(tmp_path, monkeypatch, filled, grows):
    """The table is written before resize2fs runs: the next boot read it as laid
    out, and slot A stayed at the image's size for good. A root already at its
    size (statvfs leaves out what ext4 keeps) starts no program at each boot."""
    partition = 8 << 30
    size = tmp_path / "class" / "block" / "mmcblk0p5" / "size"
    size.parent.mkdir(parents=True)
    size.write_text(f"{partition // 512}\n")
    monkeypatch.setattr(md.os, "statvfs", lambda path: types.SimpleNamespace(
        f_blocks=int(partition * filled) // 4096, f_frsize=4096))
    calls = []
    monkeypatch.setattr(md.subprocess, "run", lambda argv, **kwargs: calls.append(argv) or
                        subprocess.CompletedProcess(argv, 1, "", "refused"))

    md.grow_root("mmcblk0p5", str(tmp_path))

    assert calls == ([["resize2fs", "/dev/mmcblk0p5"]] if grows else [])
