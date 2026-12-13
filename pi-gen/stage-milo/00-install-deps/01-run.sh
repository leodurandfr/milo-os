#!/bin/bash -e
# Milo pi-gen stage: the milo account's device groups, and the milo-client account

# Note: PulseAudio/PipeWire removal is done after compilation in 01-install-audio/01-run.sh
# because libpulse-dev (needed by roc-toolkit) pulls in pulseaudio as a dependency.

# Add milo user to required groups (pi-gen creates the user via FIRST_USER_NAME).
# Each entry is a device node Milō opens. Raspberry Pi OS already grants all of
# these to the image's first user, so this is belt-and-braces — but stating the
# list is what the appliance needs, rather than trusting what the base image
# happens to grant, is the only reason a rotary encoder ever worked: `gpio` and
# `render` are the two nothing else guarantees, and hardware that lacks them
# fails silently. usermod -aG is additive and idempotent.
on_chroot << 'CHROOT'
usermod -aG audio,video,render,bluetooth,input,cdrom,gpio milo
CHROOT

# The satellite's account, created on every image with the same uid:
# files on an A/B card's data
# partition outlive a slot only if their owner's uid does, and a conversion that
# created it later took whichever uid was free (1000 on one unit, 1001 on
# another). It holds nothing and cannot log in until a conversion gives it its
# groups and the satellite's sudoers policy (milo-first-boot
# _apply_client_filesystem): `useradd` without a password leaves it locked.
on_chroot << 'CHROOT'
id milo-client >/dev/null 2>&1 || useradd -u 1001 -U -m -s /bin/bash milo-client
[ "$(id -u milo-client)" = 1001 ]
CHROOT
