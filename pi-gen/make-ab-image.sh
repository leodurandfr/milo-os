#!/bin/bash
# make-ab-image.sh IN.img OUT.img [SLOTS_DIR]
#
# Repacks the image pi-gen builds (p1 boot FAT, p2 root ext4) into the A/B
# layout /etc/milo/ab-layout declares (rootfs/etc/milo/ab-layout):
#
#   p1 autoboot  FAT   autoboot.txt: boot p2, try p3
#   p2 boot-a    FAT   pi-gen's boot partition; cmdline.txt names p5, no `resize`
#   p3 boot-b          empty (zeros): written whole by a system update
#   p4 extended
#   p5 root-a    ext4  pi-gen's root, its fstab naming p5 and p2,
#                      /etc/milo/slot-id and /etc/milo/system-epoch written
#
# p5 is only as large as pi-gen's root filesystem, so the image stays the size of
# one system; the unit's first boot grows it and creates p6 and p7 (milo-data).
# Both builders run this after pi-gen (pi-gen/build.sh and build-image.yml), so
# the published image is this one.
#
# With SLOTS_DIR, it also leaves there the two pieces a system update writes into
# a unit's other slot, cut from this same image so the slot a unit installs is
# the slot a card is flashed with: boot.img (boot-a's FAT, as in p2) and root.img
# (root-a's ext4, as in p5, then shrunk to its smallest with resize2fs -M; the
# update grows it to the slot). CI compresses and publishes both beside the image.
#
# No root needed: the partitions are pieces of plain files, the FAT ones edited
# with mtools, the ext4 one with debugfs, the table written by sfdisk on a file.
# Needs sfdisk, mtools, mkfs.vfat (dosfstools), debugfs and e2fsck (e2fsprogs).
set -euo pipefail

die() { echo "make-ab-image: $*" >&2; exit 1; }
[[ $# -eq 2 || $# -eq 3 ]] || die "usage: make-ab-image.sh IN.img OUT.img [SLOTS_DIR]"
IN=$1 OUT=$2 SLOTS=${3:-}
[[ -z "$SLOTS" || -d "$SLOTS" ]] || die "no such directory: $SLOTS"
[[ -f "$IN" ]] || die "no such image: $IN"
[[ "$IN" -ef "$OUT" ]] && die "OUT must be another file than IN"

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck source=../rootfs/etc/milo/ab-layout
. "$REPO/rootfs/etc/milo/ab-layout"
SYSTEM_EPOCH=$(bash -c ". '$REPO/system-manifest.env'; echo \"\$SYSTEM_EPOCH\"")
[[ "$SYSTEM_EPOCH" =~ ^[0-9]+$ ]] || die "system-manifest.env declares no SYSTEM_EPOCH"
for tool in sfdisk mcopy mtype mkfs.vfat debugfs e2fsck resize2fs; do
    command -v "$tool" >/dev/null || die "$tool is missing"
done
export MTOOLS_SKIP_CHECK=1

MIB=2048  # sectors
# The pieces are as large as the partitions: work beside OUT, never in a /tmp
# that may be a small tmpfs.
WORK=$(mktemp -d "$(dirname "$OUT")/.make-ab-image.XXXXXX")
trap 'rm -rf "$WORK"' EXIT

# ── Read pi-gen's table ─────────────────────────────────────────────────────
read -r ID P1_START P1_SIZE P2_START P2_SIZE < <(sfdisk --json "$IN" | python3 -c '
import json, sys
t = json.load(sys.stdin)["partitiontable"]
assert t["label"] == "dos" and t.get("sectorsize", 512) == 512, "not a 512-byte MBR image"
p = t["partitions"]
assert len(p) == 2 and p[0]["type"] == "c" and p[1]["type"] == "83", "not pi-gen'"'"'s p1 FAT + p2 ext4"
print(t["id"][2:].lower(), p[0]["start"], p[0]["size"], p[1]["start"], p[1]["size"])
')
[[ $P1_SIZE -le $((BOOT_MIB * MIB)) ]] || die "pi-gen's boot partition is larger than BOOT_MIB"
[[ $((P2_SIZE % MIB)) -eq 0 ]] || die "pi-gen's root partition is not a whole number of MiB"
[[ $P2_SIZE -le $((SLOT_MIB * MIB)) ]] || die "pi-gen's root is larger than a slot"
echo "pi-gen image: disk $ID, boot $((P1_SIZE / MIB)) MiB, root $((P2_SIZE / MIB)) MiB"

dd if="$IN" of="$WORK/boot.img" bs=512 skip="$P1_START" count="$P1_SIZE" conv=sparse status=none
dd if="$IN" of="$WORK/root.img" bs=512 skip="$P2_START" count="$P2_SIZE" conv=sparse status=none

# ── boot-a: cmdline.txt names p5 and drops `resize` ─────────────────────────
# `resize` is Raspberry Pi OS's first-boot growth (its initramfs grows p2 and
# re-randomises the disk id, only when the root is p2): on this layout the
# growth is milo-data's, so the token goes.
mtype -i "$WORK/boot.img" ::cmdline.txt | tr -d '\n' > "$WORK/cmdline.txt"
grep -q "root=PARTUUID=$ID-02 " "$WORK/cmdline.txt" || die "cmdline.txt does not name root=PARTUUID=$ID-02"
sed -i -e "s/root=PARTUUID=$ID-02 /root=PARTUUID=$ID-05 /" -e 's/ resize\b//g' "$WORK/cmdline.txt"
grep -q ' panic=10\b' "$WORK/cmdline.txt" || die "cmdline.txt lacks panic=10 (system-manifest.env SYSTEM_CMDLINE)"
echo >> "$WORK/cmdline.txt"
mcopy -o -i "$WORK/boot.img" "$WORK/cmdline.txt" ::cmdline.txt

# ── root-a: fstab, slot id, system epoch ─────────────────────────────────────
debugfs -R "cat /etc/fstab" "$WORK/root.img" 2>/dev/null > "$WORK/fstab"
[[ $(grep -c "^PARTUUID=$ID-02 \+/ " "$WORK/fstab") -eq 1 ]] || die "fstab does not mount p2 at /"
[[ $(grep -c "^PARTUUID=$ID-01 \+/boot/firmware " "$WORK/fstab") -eq 1 ]] || die "fstab does not mount p1 at /boot/firmware"
sed -i -e "s/^PARTUUID=$ID-02 /PARTUUID=$ID-05 /" -e "s/^PARTUUID=$ID-01 /PARTUUID=$ID-02 /" "$WORK/fstab"
cat /proc/sys/kernel/random/uuid > "$WORK/slot-id"
echo "$SYSTEM_EPOCH" > "$WORK/system-epoch"

put() {  # put LOCAL PATH: replace PATH in root.img by LOCAL, root:root 0644
    debugfs -w -f - "$WORK/root.img" >/dev/null 2>"$WORK/debugfs.err" <<EOF
rm $2
write $1 $2
sif $2 uid 0
sif $2 gid 0
sif $2 mode 0100644
EOF
    [[ "$(debugfs -R "cat $2" "$WORK/root.img" 2>/dev/null)" == "$(cat "$1")" ]] \
        || { cat "$WORK/debugfs.err" >&2; die "writing $2 into the root failed"; }
}
put "$WORK/fstab" /etc/fstab
put "$WORK/slot-id" /etc/milo/slot-id
put "$WORK/system-epoch" /etc/milo/system-epoch
e2fsck -fn "$WORK/root.img" >"$WORK/e2fsck.out" 2>&1 || { cat "$WORK/e2fsck.out" >&2; die "the root filesystem does not check clean"; }

# ── autoboot ─────────────────────────────────────────────────────────────────
truncate -s "${AUTOBOOT_MIB}M" "$WORK/autoboot.img"
mkfs.vfat -F 32 -n AUTOBOOT "$WORK/autoboot.img" >/dev/null
printf '[all]\ntryboot_a_b=1\nboot_partition=2\n[tryboot]\nboot_partition=3\n' > "$WORK/autoboot.txt"
mcopy -i "$WORK/autoboot.img" "$WORK/autoboot.txt" ::autoboot.txt

# ── Assemble ─────────────────────────────────────────────────────────────────
AT1=$((FIRST_MIB * MIB))
AT2=$((AT1 + AUTOBOOT_MIB * MIB))
AT3=$((AT2 + BOOT_MIB * MIB))
AT4=$((AT3 + BOOT_MIB * MIB))
AT5=$((AT4 + EBR_GAP_MIB * MIB))
END=$((AT5 + P2_SIZE))
rm -f "$OUT"
truncate -s $((END * 512)) "$OUT"
sfdisk --quiet --wipe never "$OUT" <<EOF
label: dos
label-id: 0x$ID
unit: sectors

start=$AT1, size=$((AUTOBOOT_MIB * MIB)), type=c
start=$AT2, size=$((BOOT_MIB * MIB)), type=c
start=$AT3, size=$((BOOT_MIB * MIB)), type=c
start=$AT4, size=$((END - AT4)), type=5
start=$AT5, size=$P2_SIZE, type=83
EOF
dd if="$WORK/autoboot.img" of="$OUT" bs=512 seek="$AT1" conv=notrunc,sparse status=none
dd if="$WORK/boot.img" of="$OUT" bs=512 seek="$AT2" conv=notrunc,sparse status=none
dd if="$WORK/root.img" of="$OUT" bs=512 seek="$AT5" conv=notrunc,sparse status=none

echo "A/B image: $OUT ($((END / MIB)) MiB), slot A $(cat "$WORK/slot-id"), system epoch $SYSTEM_EPOCH"
sfdisk --dump "$OUT" | sed -n '/^start\|^\//p'

# ── The slot pieces ──────────────────────────────────────────────────────────
if [[ -n "$SLOTS" ]]; then
    mv "$WORK/boot.img" "$SLOTS/boot.img"
    mv "$WORK/root.img" "$SLOTS/root.img"
    # resize2fs -M wants a filesystem just checked; it was, read-only, above.
    e2fsck -fy "$SLOTS/root.img" >"$WORK/e2fsck.out" 2>&1 || { cat "$WORK/e2fsck.out" >&2; die "the slot root does not check clean"; }
    resize2fs -M "$SLOTS/root.img" >"$WORK/resize.out" 2>&1 || { cat "$WORK/resize.out" >&2; die "resize2fs -M failed"; }
    BLOCKS=$(debugfs -R stats "$SLOTS/root.img" 2>/dev/null | sed -n 's/^Block count: *//p')
    BSIZE=$(debugfs -R stats "$SLOTS/root.img" 2>/dev/null | sed -n 's/^Block size: *//p')
    [[ "$BLOCKS" =~ ^[0-9]+$ && "$BSIZE" =~ ^[0-9]+$ ]] || die "cannot read the shrunk root's size"
    truncate -s $((BLOCKS * BSIZE)) "$SLOTS/root.img"
    e2fsck -fn "$SLOTS/root.img" >"$WORK/e2fsck.out" 2>&1 || { cat "$WORK/e2fsck.out" >&2; die "the shrunk slot root does not check clean"; }
    echo "slot pieces: boot.img $(( $(stat -c %s "$SLOTS/boot.img") / 1048576 )) MiB, root.img $(( $(stat -c %s "$SLOTS/root.img") / 1048576 )) MiB, in $SLOTS"
fi
