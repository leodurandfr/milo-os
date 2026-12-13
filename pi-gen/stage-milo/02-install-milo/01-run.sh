#!/bin/bash -e
# Milo pi-gen stage: Deploy rootfs files, systemd services, and configurations

# ── Data directories ─────────────────────────────────────────────────────────

on_chroot << 'CHROOT'
mkdir -p /var/lib/milo
chown -R milo:milo /var/lib/milo
CHROOT

# ── Systemd services ─────────────────────────────────────────────────────────

on_chroot << 'CHROOT'
for service_file in /home/milo/milo/system/*.service /home/milo/milo/system/*.timer; do
    if [ -f "$service_file" ]; then
        cp "$service_file" /etc/systemd/system/
    fi
done

# Avahi override
mkdir -p /etc/systemd/system/avahi-daemon.service.d
cp /home/milo/milo/system/avahi-daemon-override.conf \
    /etc/systemd/system/avahi-daemon.service.d/milo-override.conf

# milo-client services
for service_file in /home/milo/milo/milo-client/system/*.service; do
    if [ -f "$service_file" ]; then
        cp "$service_file" /etc/systemd/system/
    fi
done

# milo-client Avahi override
if [ -f /home/milo/milo/milo-client/system/avahi-daemon-override.conf ]; then
    cp /home/milo/milo/milo-client/system/avahi-daemon-override.conf \
        /etc/systemd/system/avahi-daemon.service.d/milo-client-override.conf
fi

systemctl daemon-reload
CHROOT

# ── ALSA configuration ───────────────────────────────────────────────────────

on_chroot << 'CHROOT'
# The ALSA loopback cards and their options, from rootfs/ (see the files): an
# update installs them too, where an `echo` here reached new cards only.
cp /home/milo/milo/rootfs/etc/modules-load.d/snd-aloop.conf /etc/modules-load.d/snd-aloop.conf
cp /home/milo/milo/rootfs/etc/modprobe.d/snd-aloop.conf /etc/modprobe.d/snd-aloop.conf

# ALSA routing + env files (asound.conf, routing.env, snapclient.env, mac.env).
# Reuse provisioning/alsa.sh::configure_alsa_complete rather than restating it here —
# single source of truth. Inline-writing only routing.env (the old behaviour)
# left snapclient.env and mac.env missing on the image.
cd /home/milo/milo
source provisioning/common.sh
source provisioning/alsa.sh
configure_alsa_complete
CHROOT

# ── CamillaDSP configuration ─────────────────────────────────────────────────

on_chroot << 'CHROOT'
mkdir -p /var/lib/milo/camilladsp/configs /var/lib/milo/camilladsp/coeffs
cp /home/milo/milo/rootfs/var/lib/milo/camilladsp/config.yml /var/lib/milo/camilladsp/config.yml
chown -R milo:milo /var/lib/milo/camilladsp
CHROOT

# ── go-librespot configuration ───────────────────────────────────────────────
# Reuse provisioning/go-librespot.sh::configure_go_librespot rather than restating the
# config.yml here — single source of truth. Inline-writing it is what shipped the
# image without `zeroconf_backend: avahi`, letting
# go-librespot's embedded mDNS responder broadcast milo._spotify-connect on wlan0
# and race Avahi into the milo.local → milo-2.local rename (HostnameConflict popup).

on_chroot << 'CHROOT'
cd /home/milo/milo
source provisioning/common.sh
source provisioning/go-librespot.sh
configure_go_librespot
CHROOT

# ── qobuz-proxy (Qobuz Connect) ──────────────────────────────────────────────
# Not in the image: qobuz-proxy is an unofficial client of a streaming service,
# which a unit installs itself into /var/lib/milo/qobuz/venv once its link is up
# (backend/core/installs/). provisioning/qobuz-proxy.sh::prepare_qobuz_proxy
# makes what is Milō's: the private directory, the launcher, the
# single-speaker config. The one-time Qobuz login is done by the
# operator later (settings screen / :8689) and cached in credentials.json — it
# is user-specific and intentionally NOT baked into the image.

on_chroot << 'CHROOT'
cd /home/milo/milo
source provisioning/common.sh
source provisioning/qobuz-proxy.sh
prepare_qobuz_proxy
CHROOT

# ── Tidal Connect ────────────────────────────────────────────────────────────
# Not in the image: the daemon is Tidal's proprietary SDK with iFi's device
# certificate, which a release is not ours to redistribute. A unit builds its
# own runtime tree under /opt/milo/tidal-connect once online with Tidal in the
# Dock (backend/core/installs/, milo-deploy-update install-tidal-runtime);
# its launcher and unit come from rootfs/ and system/ like every other one.
# pi-gen/inspect-image.sh refuses an image that carries the tree.

# ── Navidrome (Music Library catalog engine) ─────────────────────────────────
# The binary is downloaded in the audio stage (01-install-audio); here we only
# write its config + prepare dirs, reusing provisioning/navidrome.sh::configure_navidrome
# rather than restating navidrome.toml here — single source of truth (same pattern
# as go-librespot). The per-device service-account password
# is NOT baked: milo-navidrome-provision generates it on first boot.

on_chroot << 'CHROOT'
cd /home/milo/milo
source provisioning/common.sh
source provisioning/navidrome.sh
configure_navidrome
CHROOT

# ── Snapserver configuration ─────────────────────────────────────────────────
# Reuse provisioning/snapcast.sh::configure_snapserver to keep a single source of truth
# for /etc/snapserver.conf rather than restating it here.

on_chroot << 'CHROOT'
cd /home/milo/milo
source provisioning/common.sh
source provisioning/snapcast.sh
configure_snapserver
CHROOT

# ── shairport-sync configuration ─────────────────────────────────────────────

# Both files come from rootfs/ — inlining them here is what let this image ship
# an AirPlay config without the S32_LE capture format rootfs/etc/shairport-sync.conf
# sets to match what CamillaDSP captures.
on_chroot << 'CHROOT'
cp /home/milo/milo/rootfs/etc/shairport-sync.conf /etc/shairport-sync.conf
mkdir -p /etc/dbus-1/system.d
cp /home/milo/milo/rootfs/etc/dbus-1/system.d/shairport-sync-dbus.conf \
    /etc/dbus-1/system.d/shairport-sync-dbus.conf
CHROOT

# ── Nginx configuration ──────────────────────────────────────────────────────
# The site is a rootfs/ file, so every Milō update installs it too: written by
# the image alone, a fix to it (the adoption's 150 s read timeout) reached new
# cards and no running unit. No reload here: first boot starts nginx.

on_chroot << 'CHROOT'
cp /home/milo/milo/rootfs/etc/nginx/sites-enabled/milo /etc/nginx/sites-enabled/milo
# Debian's default site answers every request made by address rather than by
# name. The package puts it in place at its first install only.
rm -f /etc/nginx/sites-enabled/default
CHROOT

# ── Nginx permissions ────────────────────────────────────────────────────────

on_chroot << 'CHROOT'
chmod 755 /home/milo
chmod 755 /home/milo/milo
chmod 755 /home/milo/milo/frontend
chmod -R 755 /home/milo/milo/frontend/dist
chown -R milo:milo /home/milo/milo/frontend/dist
CHROOT

# ── Avahi configuration ──────────────────────────────────────────────────────
# Both from rootfs/. The service file is the server's announcement, `_milo._tcp`
# included; milo-first-boot installs or removes it again for the role it
# detects (apply_avahi_role), before avahi-daemon starts.

on_chroot << 'CHROOT'
cp /home/milo/milo/rootfs/etc/avahi/avahi-daemon.conf /etc/avahi/avahi-daemon.conf
mkdir -p /etc/avahi/services
cp /home/milo/milo/rootfs/etc/avahi/services/milo.service /etc/avahi/services/milo.service
CHROOT

# ── NetworkManager dispatcher ────────────────────────────────────────────────

on_chroot << 'CHROOT'
cp /home/milo/milo/rootfs/etc/NetworkManager/dispatcher.d/90-milo-network /etc/NetworkManager/dispatcher.d/
chmod 755 /etc/NetworkManager/dispatcher.d/90-milo-network

# Captive portal DNS redirect for hotspot mode
mkdir -p /etc/NetworkManager/dnsmasq-shared.d
cp /home/milo/milo/rootfs/etc/NetworkManager/dnsmasq-shared.d/milo-captive.conf /etc/NetworkManager/dnsmasq-shared.d/

# Disable WiFi power saving (replaces the old one-shot iw unit)
mkdir -p /etc/NetworkManager/conf.d
cp /home/milo/milo/rootfs/etc/NetworkManager/conf.d/90-milo-wifi-powersave.conf /etc/NetworkManager/conf.d/

# A wired link counts as up once it has IPv4, not on IPv6 alone (see the file):
# what waits for the network, milo.local included, then uses the cable.
cp /home/milo/milo/rootfs/etc/NetworkManager/conf.d/90-milo-ethernet-ipv4.conf /etc/NetworkManager/conf.d/

# NetworkManager connectivity check — drop-in read by the backend connectivity
# D-Bus subscriber (backend/core/connectivity/service.py).
cp /home/milo/milo/rootfs/etc/NetworkManager/conf.d/99-milo-connectivity.conf /etc/NetworkManager/conf.d/
CHROOT

# ── PolicyKit rules ───────────────────────────────────────────────────────────

on_chroot << 'CHROOT'
mkdir -p /etc/polkit-1/rules.d
cp /home/milo/milo/rootfs/etc/polkit-1/rules.d/50-milo-networkmanager.rules \
    /etc/polkit-1/rules.d/50-milo-networkmanager.rules
chmod 0644 /etc/polkit-1/rules.d/50-milo-networkmanager.rules
CHROOT

# ── sshd: no shell over the recovery access point ────────────────────────────

on_chroot << 'CHROOT'
mkdir -p /etc/ssh/sshd_config.d
cp /home/milo/milo/rootfs/etc/ssh/sshd_config.d/milo-recovery-ap.conf \
    /etc/ssh/sshd_config.d/milo-recovery-ap.conf
chmod 0644 /etc/ssh/sshd_config.d/milo-recovery-ap.conf
CHROOT

# ── Bluetooth device name ────────────────────────────────────────────────────

on_chroot << 'CHROOT'
cp /home/milo/milo/rootfs/etc/machine-info /etc/machine-info
CHROOT

# ── Scripts and tools ─────────────────────────────────────────────────────────

on_chroot << 'CHROOT'
# Shared hardware helpers library (used by both server and client apply scripts)
mkdir -p /usr/local/lib/milo
cp /home/milo/milo/rootfs/usr/local/lib/milo/hardware-helpers.sh /usr/local/lib/milo/
chmod +x /usr/local/lib/milo/hardware-helpers.sh

# Deploy ALL server scripts from rootfs/usr/local/bin in one loop. A hand-maintained
# per-file allowlist silently drops newly-added scripts — that is exactly how
# milo-apply-avahi-iface, milo-apply-ir-keymap and milo-ir-keytable-setup went
# missing from the image (avahi-daemon then failed 203/EXEC on the missing helper).
for script in /home/milo/milo/rootfs/usr/local/bin/*; do
    if [ -f "$script" ]; then
        cp "$script" /usr/local/bin/
        chmod +x "/usr/local/bin/$(basename "$script")"
    fi
done

# milo-client scripts (universal image supports both server and client roles)
if [ -d /home/milo/milo/milo-client/rootfs/usr/local/bin ]; then
    for script in /home/milo/milo/milo-client/rootfs/usr/local/bin/*; do
        if [ -f "$script" ]; then
            cp "$script" /usr/local/bin/
            chmod +x "/usr/local/bin/$(basename "$script")"
        fi
    done
fi
CHROOT

# ── Hardware configuration ───────────────────────────────────────────────────
# Intentionally NOT seeded. /var/lib/milo/hardware.json is created by the backend
# (save_versioned_json, which always stamps the current schema_version) when the
# user picks hardware in the setup wizard. A bash-seeded file cannot be kept in
# sync with the schema: it shipped a stale, unversioned file that crash-looped the
# backend on a schema mismatch (today the backend would set it aside at the first
# boot). Absent file → backend uses its in-code defaults (see
# backend/hardware/registry.py).
