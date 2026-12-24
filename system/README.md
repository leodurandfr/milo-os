# Milo Systemd Services

This directory contains all systemd service files for the Milo Audio System. These services are copied to `/etc/systemd/system/` during installation.

## Service Overview

### Core Services (Always Enabled)

#### milo-backend.service
- **Role**: FastAPI backend server (Python)
- **Port**: 8000
- **Type**: notify — started once `main.py` sends `READY=1`, when uvicorn listens; a start not ready within `TimeoutStartSec=180` fails
- **Dependencies**: NetworkManager.service, network-online.target, avahi-daemon.service; ordered `After=` milo-camilladsp, milo-snapserver-multiroom and milo-snapclient-multiroom (ordering only, it pulls none of them in)
- **Startup**: Enabled at boot
- **Restart**: `Restart=always`, each automatic restart waiting longer than the last (`RestartSec=10`, `RestartSteps=10`, `RestartMaxDelaySec=5min`: 10 s, 14 s, 20 s… then 5 min), so a backend that cannot start stops re-reading the card every few seconds; the first two restarts, the ones `milo-update-guard` counts, stay fast. While it is down, nginx answers for it with the rescue page (`frontend/milo-down.html`), which says it is restarting, then that it no longer starts
- **Notes**: Main application logic, WebSocket server, REST API. `ExecStartPre=-/usr/local/bin/milo-update-guard start` runs before every start (as `milo`): it judges a Milō app update from its journal (`backend/core/updates/milo_journal.py`) — an install cut before its reboot is put back at once, a release on trial gets two starts and the third runs the previous release, put back by the guard (checkout, venv, frontend, versioned data, then `milo-deploy-update sync-system-files`). With no journal it does nothing. Its time counts against `TimeoutStartSec`. A unit ordered `After=` this one must never be started with a blocking `systemctl start` before `READY=1`: the start would wait for the backend that issued it

#### milo-update-inhibit.service
- **Role**: Holds a logind block inhibitor (`shutdown:handle-power-key`) while a Milō app update installs
- **Runs as**: root (logind grants a shutdown block only to root or an active session)
- **Dependencies**: `BindsTo=milo-backend.service` (a backend that dies mid-update releases it), no `After=`: ordered after a `Type=notify` backend, a start issued before its `READY=1` would wait for it forever
- **Startup**: Not enabled (no `[Install]`) — started by the updater once its journal is open, stopped just before the update's reboot; `RuntimeMaxSec=30min` if nothing stops it
- **Notes**: While it runs, logind refuses every shutdown and reboot, root's included (systemd ≥ 257, unless `-i`/`--force`), and the power key does nothing; the update stops it before its own reboot and before any restart of the backend (`BindsTo=` restarts it along with one). The backend's power routes also refuse with 409, which names the update, for as long as a journal is open

#### milo-readiness.service
- **Role**: Waits for backend and nginx to be ready before dismissing Plymouth splash
- **Type**: oneshot
- **Dependencies**: `Wants=` milo-backend.service and nginx.service, without `After=`: it polls both, and fails open on its own deadline
- **Startup**: Enabled at boot
- **Notes**: Ensures smooth boot experience with splash screen

#### milo-kiosk.service
- **Role**: Launches Chromium in kiosk mode via Cage (Wayland compositor)
- **Target**: graphical.target
- **Dependencies**: `Wants=` + `After=` milo-readiness.service, `Requires=` seatd.service
- **Startup**: Enabled by the image for a first boot, then enabled or disabled by `milo-apply-hardware` for the screen the unit is given
- **Restart**: `Restart=always`, from 3 s to 2 min over ten steps (`RestartSteps=`, `RestartMaxDelaySec=`), so a screen declared but unplugged no longer restarts cage every 3 s; a restart the backend asks for (a new interface scale) starts over at 3 s
- **Notes**: Controls tty1, conflicts with getty@tty1. Loads `http://localhost`, which shows the rescue page while the backend does not answer. Reads `/var/lib/milo/kiosk.env`, written by the backend: the interface scale (`MILO_UI_SCALE`, applied by `milo-kiosk-zoom`) and the language Chromium hands pages (`MILO_ACCEPT_LANG`, passed to `--accept-lang`: the language the rescue page speaks when no backend came up to say it). Also reads `/var/lib/milo/kiosk-debug.env` when present, written by hand only: `MILO_KIOSK_DEBUG_FLAGS`, extra Chromium switches for measuring the kiosk (its DevTools port)

### Audio Source Services (Managed Dynamically)

These services are **NOT enabled at boot** (their `[Install]` section is never applied: `system-manifest.env` does not list them). They are started/stopped by the Milo backend based on active audio source selection. All bind to `milo-backend.service` and stop when backend stops. The one exception is Bluetooth, below.

#### milo-spotify.service
- **Role**: Spotify Connect via go-librespot
- **Device Name**: "Milō"
- **Port**: 3678 (API)
- **Dependencies**: `BindsTo=` milo-backend.service; after network-online.target, sound.target, milo-camilladsp.service
- **ALSA Device**: milo_spotify (dynamic routing via routing.env)
- **Managed By**: SpotifySource

#### milo-bluealsa.service + milo-bluealsa-aplay.service
- **Role**: Bluetooth A2DP sink
- **Device Name**: "Milō · Bluetooth"
- **Dependencies**: milo-bluealsa: `Requires=` dbus.service, `Wants=` bluetooth.service, `BindsTo=` milo-backend.service; milo-bluealsa-aplay: `Requires=` milo-bluealsa.service and sound.target, `BindsTo=` milo-backend.service and milo-bluealsa.service
- **Startup**: **Enabled at boot** (`system-manifest.env`), unlike the other sources: a phone can link at any time, whatever source is selected
- **ALSA Device**: milo_bluetooth (dynamic routing via routing.env)
- **Managed By**: BluetoothSource, which also starts milo-bluealsa-aplay again when BlueALSA dies under it (systemd does not: `BindsTo=` stops it, and nothing starts it back)
- **Notes**: Two services work together (daemon + player)

#### milo-bluealsa-aac.service
- **Role**: Builds BlueALSA with the AAC decoder on the unit, once (`/usr/local/bin/milo-bluealsa-aac`), because the image cannot redistribute fdk-aac
- **Runs as**: root (`apt-get install libfdk-aac-dev`, then replaces `/usr/bin/bluealsad`)
- **Type**: oneshot, `Nice=19`, `IOSchedulingClass=idle`, `CPUQuota=200%`, `TimeoutStartSec=45min`
- **Startup**: no `[Install]` — pulled in by `milo-bluealsa.service` (`Wants=`, no `After=`, so Bluetooth starts on the image's build meanwhile); the script leaves at once when the installed `bluealsad` has AAC (never read off a file: `/var/lib/milo` outlives the slot the build is on), and a failed run is tried at BlueALSA's next start
- **Notes**: The new binary serves from BlueALSA's next start. A satellite runs no BlueALSA, so it never builds

#### milo-mac.service
- **Role**: Mac audio receiver via ROC toolkit
- **Ports**: 10001-10003 (RTP, RS8M, RTCP)
- **Dependencies**: `BindsTo=` milo-backend.service, `Requires=` sound.target; after network.target, milo-camilladsp.service
- **ALSA Device**: milo_roc (dynamic routing via routing.env)
- **Managed By**: MacSource

The four mpv units (radio, podcast, CD, music library) carry no audio filter.
The loudness normalization (`loudnorm`) is a per-source setting,
`audio.normalization` — on for radio and podcasts, off for CD and the music
library by default — which `MpvAudioSource` sets as mpv's `af` over IPC before
every load and whenever the setting changes.

#### milo-radio.service
- **Role**: Internet radio player via mpv
- **IPC Socket**: /run/milo/radio-ipc.sock
- **Dependencies**: `BindsTo=` milo-backend.service, `Requires=` sound.target; after milo-camilladsp.service
- **ALSA Device**: milo_radio (dynamic routing via routing.env)
- **Managed By**: RadioSource
- **Notes**: mpv runs in daemon mode, controlled via JSON-IPC

#### milo-podcast.service
- **Role**: Podcast player via mpv (separate instance from radio)
- **IPC Socket**: /run/milo/podcast-ipc.sock
- **Dependencies**: `BindsTo=` milo-backend.service, `Requires=` sound.target; after milo-camilladsp.service
- **ALSA Device**: milo_podcast (dynamic routing via routing.env)
- **Managed By**: PodcastSource
- **Notes**: Independent mpv instance for podcast playback with progress tracking

#### milo-airplay.service
- **Role**: AirPlay 2 receiver via shairport-sync
- **Dependencies**: milo-backend.service, network-online.target, sound.target, nqptp.service (PTP clock sync, required via `Requires=`), milo-camilladsp.service
- **ALSA Device**: milo_airplay (dynamic routing via routing.env)
- **Managed By**: AirPlaySource
- **Notes**: Config comes from `rootfs/etc/shairport-sync.conf` at image-build time, not runtime-managed by the backend

#### nqptp.service
- **Role**: NQPTP, the PTP clock AirPlay 2 needs (enabled at boot, always running)
- **Notes**: Upstream's unit, shipped by Milō so the port capability lives in the unit (`AmbientCapabilities=`) rather than on the binary — the shairport-sync update replaces that binary whenever the two must move together (they share one shared memory interface version)

#### milo-cd.service
- **Role**: CD player via mpv, fed raw PCM over a FIFO from the ioctl disc reader
- **IPC Socket**: /run/milo/cd-ipc.sock
- **Dependencies**: sound.target, milo-backend.service, milo-camilladsp.service
- **ALSA Device**: milo_cd (dynamic routing via routing.env)
- **Managed By**: CdSource
- **Notes**: `RuntimeDirectoryPreserve=yes` — shares `/run/milo` with the other mpv-based source units and milo-camilladsp; must not be dropped by a restart

#### milo-music-library.service
- **Role**: Music Library player via mpv (local USB/SMB/NFS library, served through Navidrome)
- **IPC Socket**: /run/milo/music_library-ipc.sock
- **Dependencies**: sound.target, milo-backend.service, milo-camilladsp.service
- **ALSA Device**: milo_music_library (dynamic routing via routing.env)
- **Managed By**: MusicLibrarySource
- **Notes**: `--gapless-audio=yes`. Volume/EQ handled downstream by CamillaDSP. Depends on milo-navidrome.service being up to browse/stream, but has no unit-level dependency on it — the backend only reaches Navidrome lazily when the source activates.

#### milo-qobuz.service
- **Role**: Qobuz Connect via the qobuz-proxy sidecar
- **Dependencies**: milo-backend.service, network-online.target, sound.target, milo-camilladsp.service
- **ALSA Device**: milo_qobuz (dynamic routing via routing.env)
- **Managed By**: QobuzSource
- **Notes**: `QOBUZPROXY_DATA_DIR=/var/lib/milo/qobuz` holds the venv, `config.yaml`, and the OAuth `credentials.json` written on first login (per-user, not baked into the image)

#### milo-tidal.service
- **Role**: Tidal Connect via Tidal's Connect Device SDK daemon
- **Controller Socket**: /run/milo/tidal-controller.sock
- **Dependencies**: milo-backend.service, network-online.target, sound.target, milo-camilladsp.service
- **ALSA Device**: milo_tidal (dynamic routing via routing.env)
- **Managed By**: TidalSource
- **Notes**: 32-bit armhf binary run through its own loader out of `/opt/milo/tidal-connect`, which the image does not carry: TidalSource has the unit build it (`milo-deploy-update install-tidal-runtime`) before the first start; no containers. `BindReadOnlyPaths=` maps the armhf ALSA rate converter onto the path `libasound` has baked in, without which nothing is resampled and no stream opens at all. `Group=milo` like every unit sharing `/run/milo` — systemd applies the declaring unit's group to that directory on each start.

### Multiroom Services (Managed Dynamically)

Both have no `[Install]` section and use `PartOf=milo-backend.service`. Their only start and stop are `AudioRoutingService._start_snapcast` / `_stop_snapcast` (`backend/core/multiroom/routing.py`), called by the boot reconcile (`_sync_snapcast_state`) and the multiroom toggle, so snapcast never holds the loopback while the backend believes it is in direct mode.

#### milo-snapserver-multiroom.service
- **Role**: Snapcast server for multiroom audio synchronization
- **Port**: 1704 (streaming, on the LAN), 1780 (JSON-RPC over HTTP and WebSocket, on 127.0.0.1 for the backend alone)
- **Config**: /etc/snapserver.conf
- **Dependencies**: network-online.target; `PartOf=` milo-backend.service
- **Managed By**: AudioRoutingService
- **Notes**: Started only when multiroom mode is enabled

#### milo-snapclient-multiroom.service
- **Role**: Snapcast client (local playback in multiroom mode)
- **Port**: 1704 (connects to local snapserver)
- **Dependencies**: network-online.target; after milo-snapserver-multiroom.service and milo-camilladsp.service; `PartOf=` milo-backend.service
- **Managed By**: AudioRoutingService
- **Notes**: Plays synchronized audio from snapserver

### Infrastructure Services (backend-linked)

Unlike the per-source units above (`BindsTo=milo-backend.service`, started/stopped on demand by the backend's source lifecycle), these are always-on daemons other sources depend on (Navidrome: always-on while the dock enables Music Library, and started by the backend rather than at boot). They use `PartOf=milo-backend.service`, which — unlike `BindsTo=` — propagates both stop **and** restart, so a backend crash/restart doesn't leave them running stale. `PartOf=` orders nothing, though: the backend is `After=` CamillaDSP and the two snapcast units, so at a restart or a shutdown it stops before the daemons it is connected to instead of watching them go down under its running process (Navidrome is the other way round, `After=` the backend that starts it).

#### milo-camilladsp.service
- **Role**: CamillaDSP audio processor (volume control + EQ/compressor/loudness, always in the audio path)
- **Port**: 1234 (WebSocket control, localhost only)
- **Dependencies**: sound.target (`Requires=`)
- **Startup**: Enabled at boot
- **Notes**: Starts muted (`-m`) and waits for a valid config (`-w`) at safe startup volume (`--gain=-80.0`, the appliance's technical minimum); the backend unmutes and restores volume after init. Runs with real-time FIFO scheduling (`CPUSchedulingPolicy=fifo`, priority 15) and locked memory. `RuntimeDirectoryPreserve=yes` on `/run/milo`, shared with the mpv-based source units.

#### milo-navidrome.service
- **Role**: Navidrome catalog engine for the Music Library source (Subsonic API, localhost-only, indexes `/media/milo`)
- **Dependencies**: local-fs.target, milo-backend.service; `Wants=milo-navidrome-config.service` (re-applies the baked TOML ahead of every start)
- **Startup**: Not enabled (no `[Install]`) — started by the backend at init and by the dock toggle, only while the dock enables Music Library; stopped when it is disabled
- **Notes**: `ExecStartPre` runs `milo-navidrome-provision` to generate the per-device service-account credential on first boot. `After=milo-backend.service` only orders it behind the backend that starts it; the backend's clients (library reconcile, scan watcher, browse routes) wait for its port rather than for the unit.

#### milo-navidrome-config.service
- **Role**: Oneshot that reconciles the Navidrome catalog TOML (album-grouping persistent ID) from the single source of truth (`provisioning/navidrome.sh`) before Navidrome starts
- **Type**: oneshot (`RemainAfterExit=yes`)
- **Dependencies**: local-fs.target; `Before=milo-navidrome.service`
- **Startup**: Not enabled directly — pulled in on every start (boot or on-demand) via `Wants=milo-navidrome-config.service` from milo-navidrome.service
- **Notes**: Needed because the TOML is written once into `/var/lib/milo` (device data), so a normal app update never refreshes it. Idempotent — an unchanged rewrite is a no-op, and Navidrome only rescans when the PID value actually changes.

### Boot-Time Oneshot Services

#### milo-first-boot.service
- **Role**: Detects server vs. multiroom-client mode on first boot and applies the corresponding setup
- **Type**: oneshot
- **Dependencies**: After NetworkManager.service; Before avahi-daemon.service, milo-backend.service, milo-readiness.service
- **Startup**: Enabled at boot (`system-manifest.env`)
- **Notes**: `TimeoutStartSec=180` to allow for network wait + multi-attempt mDNS probe + client setup. Ordered before `avahi-daemon.service` only (never `avahi-daemon.socket` — see the unit file comment on the ordering-cycle risk that can otherwise strand NetworkManager).

#### milo-ir-keytable.service
- **Role**: Enables NEC IR decoding on the kernel's rc-core, before the backend's IR controller starts
- **Type**: oneshot (`RemainAfterExit=yes`)
- **Dependencies**: `ConditionPathExists=/sys/class/rc`; After systemd-modules-load.service; Before milo-backend.service
- **Startup**: Enabled at boot (`system-manifest.env`)

#### milo-data-prepare.service / milo-data-seed.service
- **Role**: On an A/B card, lay out the card at its first boot (`milo-data prepare`: slot A grown to a whole slot, slot B and the data partition created, the root grown) and fill the data partition once from the slot (`milo-data seed`: each path of `/etc/milo/data-paths` copied to `/data/state<path>`, or created with its declared owner and mode)
- **Type**: oneshot (`RemainAfterExit=yes`), run as root, no sudoers entry
- **Dependencies**: no `[Install]` — pulled in by the units `milo-data-generator` writes at each boot: `data.mount` (`/dev/<disk>7` at `/data`) `Requires=` prepare, and each bind mount `Requires=` `data.mount` and seed, all wanted (never required) by `local-fs.target`
- **Startup**: Only on an A/B card (`/etc/milo/slot-id` present, the root on partition 5 or 6, the card large enough): elsewhere the generator writes nothing and neither unit runs
- **Notes**: Both are idempotent: prepare stops at a card that already has partition 7, seed at a path already on data. A data partition that cannot be mounted leaves the slot running on its own copies, never in emergency mode. The partition table is written once, after p7 was formatted through a loop device over its future extent: a partition already in the table is never formatted.

#### milo-system-trial.timer / milo-system-trial.service
- **Role**: The deadline of a system update's trial: 15 minutes into every boot, `milo-system-update deadline` reboots a boot the firmware made as a tryboot (`/proc/device-tree/chosen/bootloader/tryboot`) in which no commit landed (the marker `milo-system-update commit` leaves in `/run`), so the firmware brings back the slot the update left. It never reads the journal to decide: that is on data, which a slot on trial may fail to mount, and a normal boot of a slot whose journal still says "rebooting" is a commit whose journal write was cut, which a reboot would only repeat
- **Type**: oneshot from a timer, run as root, no sudoers entry
- **Dependencies**: the timer is in `SYSTEM_UNITS_ENABLED` (`timers.target`)
- **Startup**: Every boot; does nothing unless this boot is an uncommitted trial
- **Notes**: The guard counts the backend's starts and reboots at the third; this catches the trial that never gets that far. A hang short of a crash is the hardware watchdog's

#### milo-boot-count.service
- **Role**: The fallback of a committed slot that breaks later (a security fix, a file the card corrupted). At every boot that is not a tryboot, `milo-boot-count` counts it on data (`/data/boot-count.json`) unless the boot before reached the app: the backend, or a satellite's app, writes that boot's id into its own `boot-ok` (`/var/lib/milo/boot-ok`, `/var/lib/milo-client/boot-ok`) as soon as it listens. At 3 boots in a row that never reached the app, `milo-system-update fall-back` points `autoboot.txt` at the other slot if that slot holds a system, and the unit reboots; `system-fallback.json` beside each `boot-ok` tells the app, which offers Repair. It falls back once: a slot fallen back to that fails too keeps running
- **Type**: oneshot, run as root, no sudoers entry
- **Dependencies**: `RequiresMountsFor=/data /var/lib/milo`, `Before=` milo-backend and milo-client; `ConditionPathExists=/etc/milo/slot-id`
- **Startup**: Enabled at boot (`SYSTEM_UNITS_ENABLED`), in both roles
- **Notes**: Three power-ons in a row each cut before the app listens (about 15 s) count as three failures too: the other slot then runs, with the same data, and Repair puts this one back

### Utility Services (Always Enabled)

#### milo-cpu-governor.service
- **Role**: Sets the CPU frequency governor to schedutil (idle heat reduction)
- **Type**: oneshot
- **Dependencies**: multi-user.target
- **Startup**: Enabled at boot
- **Notes**: WiFi power saving is disabled via NetworkManager config (rootfs/etc/NetworkManager/conf.d/90-milo-wifi-powersave.conf), not a unit

## Service Dependencies Graph

```
graphical.target (the default target)
  └─ milo-kiosk.service (seeded by the image, then milo-apply-hardware)
       ├─ milo-readiness.service (Wants= + After=)
       └─ seatd.service (Requires=)

timers.target
  └─ milo-system-trial.timer (OnBootSec=15min → milo-system-trial.service)

multi-user.target
  └─ milo-boot-count.service (A/B card only; before milo-backend / milo-client)

local-fs.target (A/B card only — written each boot by milo-data-generator)
  ├─ data.mount (/data, Requires= milo-data-prepare.service)
  └─ one bind .mount per path of /etc/milo/data-paths (Requires= data.mount, milo-data-seed.service)

multi-user.target (system-manifest.env: SYSTEM_UNITS_ENABLED)
  ├─ milo-first-boot.service (oneshot, before avahi-daemon, the backend and the readiness)
  ├─ milo-ir-keytable.service (oneshot, before the backend)
  ├─ milo-backend.service
  │    └─ milo-update-inhibit.service (BindsTo=, started by the updater only)
  ├─ milo-readiness.service (Wants= milo-backend, nginx)
  ├─ milo-camilladsp.service (PartOf= milo-backend)
  ├─ milo-bluealsa.service (BindsTo= milo-backend)
  │    └─ milo-bluealsa-aplay.service (BindsTo= milo-backend, milo-bluealsa)
  ├─ milo-cpu-governor.service
  ├─ nqptp.service
  └─ nginx, avahi-daemon, seatd, nftables, unattended-upgrades (Debian's units)

(started by the backend — never enabled)
  ├─ milo-spotify.service        (BindsTo= milo-backend, like each source below)
  ├─ milo-mac.service
  ├─ milo-radio.service
  ├─ milo-podcast.service
  ├─ milo-airplay.service
  ├─ milo-cd.service
  ├─ milo-music-library.service
  ├─ milo-qobuz.service
  ├─ milo-tidal.service
  ├─ milo-navidrome.service (PartOf=, while the dock enables Music Library)
  │    └─ milo-navidrome-config.service (Wants=, reconciles TOML before each start)
  └─ (multiroom mode only, PartOf=)
       ├─ milo-snapserver-multiroom.service
       └─ milo-snapclient-multiroom.service
```

## Dynamic ALSA Routing

Three environment files split by consumer (a var lives in `routing.env` only if multiple services consume it; otherwise it lives in a dedicated file owned by its consumer):

- **`/var/lib/milo/routing.env`** — `MILO_MODE` (`direct` or `multiroom`). Loaded by every audio source service for ALSA `getenv` resolution.
- **`/var/lib/milo/mac.env`** — `ROC_TARGET_LATENCY`, `ROC_LATENCY_PROFILE`, `ROC_FRAME_LENGTH`. Loaded only by `milo-mac.service`.
- **`/var/lib/milo/snapclient.env`** — `MILO_SNAPCLIENT_BUFFER_TIME`, `MILO_SNAPCLIENT_FRAGMENTS`. Loaded only by `milo-snapclient-multiroom.service`.

All three files are auto-generated from `settings.json` by the backend (`RoutingEnv` / `MacEnv` / `SnapclientEnv` in `backend/core/multiroom/routing.py`); never edit them manually.

ALSA device names are dynamically resolved via `MILO_MODE`:
- `milo_spotify` → `milo_spotify_direct` or `milo_spotify_multiroom`

This allows runtime switching between:
- **Direct mode**: Audio goes through CamillaDSP to amplifier
- **Multiroom mode**: Audio routed through Snapcast for synchronization (each client applies CamillaDSP locally)

CamillaDSP is always in the audio path for volume control. DSP effects (EQ, compressor, loudness) are toggled within CamillaDSP via bypass/restore, not via ALSA routing.

## Installation

Services are installed by the pi-gen image build (`pi-gen/stage-milo/02-install-milo/01-run.sh`), and again by every Milō update (`milo-deploy-update sync-system-files`), which copies `system/*.service` the same way.

Which units are enabled at boot (and which are masked) is declared once, in `system-manifest.env` (`SYSTEM_UNITS_ENABLED`, `SYSTEM_UNITS_MASKED`), and applied by both paths through `milo-deploy-update`. One unit is a seed instead: `milo-kiosk.service`, enabled by the image for a first boot, then enabled or disabled by `milo-apply-hardware` for the screen the unit is given.

Audio source services (every `milo-<source>.service` but Bluetooth's two), Navidrome and the multiroom services (snapcast) are **NOT enabled** - they are managed dynamically by the backend.

## Manual Service Control

```bash
# View backend logs
sudo journalctl -u milo-backend -f

# Restart backend (will stop all audio services)
sudo systemctl restart milo-backend

# Check service status
sudo systemctl status milo-spotify

# Manually start/stop audio service (not recommended)
sudo systemctl start milo-radio
sudo systemctl stop milo-radio
```

**⚠️ Warning**: Manually starting/stopping audio services may conflict with backend state management. Let the backend manage these services.

## Configuration Files

- `/var/lib/milo/routing.env` - ALSA routing environment variables (auto-generated)
- `/var/lib/milo/go-librespot/config.yml` - Spotify Connect configuration
- `/etc/snapserver.conf` - Snapcast server configuration
- `/etc/asound.conf` - ALSA device definitions

## Troubleshooting

### Service fails to start
```bash
# Check service status and logs
sudo systemctl status milo-backend
sudo journalctl -u milo-backend -n 50

# Verify service file syntax
systemd-analyze verify /etc/systemd/system/milo-backend.service
```

### Audio not working
```bash
# Check if audio service is running
sudo systemctl status milo-radio

# Verify ALSA routing
cat /var/lib/milo/routing.env

# Test ALSA device directly
aplay -D milo_radio_direct /usr/share/sounds/alsa/Front_Center.wav
```

### Multiroom sync issues
```bash
# Check snapserver status
sudo systemctl status milo-snapserver-multiroom

# View snapserver logs
sudo journalctl -u milo-snapserver-multiroom -f

# Check snapclient connection
sudo journalctl -u milo-snapclient-multiroom -f
```

## Development

When modifying service files:

1. Edit the `.service` file in this directory
2. Copy to systemd: `sudo cp system/milo-backend.service /etc/systemd/system/`
3. Reload daemon: `sudo systemctl daemon-reload`
4. Restart service: `sudo systemctl restart milo-backend`
5. Verify: `sudo systemctl status milo-backend`

## Security Notes

- Every service that is not a root oneshot runs as the `milo` user, which on the server is root by construction through the backend's sudo grants (see `rootfs/etc/sudoers.d/milo-backend`). Every `User=milo` unit but `milo-backend` therefore sets `NoNewPrivileges=true`, and every source unit also sets `ProtectHome=read-only`; both are pinned by `backend/tests/architecture/test_unit_hardening.py` and `test_source_service_units.py`
- Audio services use group `audio` for ALSA access
- Kiosk Chromium runs with its sandbox, the user-namespace one: `NoNewPrivileges` keeps the setuid `chrome-sandbox` helper from running, so a host that refuses unprivileged user namespaces leaves the kiosk without a browser. Never add `--no-sandbox`
- Sensitive credentials stored in `/var/lib/milo/settings.json` (not in Git)

## Additional Resources

- [systemd service documentation](https://www.freedesktop.org/software/systemd/man/systemd.service.html)
- [Milo Architecture Documentation](../docs/architecture.md)
- [Milo Development Guide](../docs/development.md)
