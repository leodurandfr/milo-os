# backend/core/updates/catalog.py
"""
Declares every program Milo ships: where its installed version is read from,
which upstream repo it comes from, and where its files live on the unit.

One entry per program, read by both VersionService (the version-discovery keys)
and UpdateService (the install-layout keys). It used to be two parallel dicts in
two files keyed by the same names, so adding a program meant editing both and
forgetting the second failed silently as "Update not supported".

Keys, per program:

  Version discovery
    name             UI label shown in the update manager.
    description       i18n key for the one-line subtitle.
    commands          how to read the installed version, per component.
    repo              GitHub "owner/name" the latest release is fetched from.
    version_regex     extracts the version out of both of the above.
    validated_version_key
                      which line of the repo's `dependencies.env` holds this
                      program's validated version — the only place the number is
                      declared, shared with both install trees and pi-gen.
                      `apply_validated_versions` resolves it below into
                      "validated_version", which is what the update flow offers
                      and installs whatever upstream has released since (see
                      get_latest_github_version). `milo` alone declares none: it
                      is the app, not a dependency.
    validated_sha256_keys
                      {asset: line} — which line of `dependencies.env` holds the
                      sha256 of each file the validated version downloads, keyed
                      by the component it installs ("main" for a program with
                      one, as in `commands`). Resolved into "validated_sha256";
                      every install flow checks its download against it, and the
                      root helper checks it again on its own copy. A version past
                      the manifest has none: see UpdateService.declared_sha256.
    validated_commit_key
                      in place of digests, for a program built from a git clone
                      of its tag (bluez-alsa): the `*_COMMIT` line the clone's
                      HEAD must equal, as the image build checks its own.
                      Resolved into "validated_commit".
    upstream          "tags" for a repo that publishes git tags and no GitHub
                      Release (bluez-alsa): the latest version and the trial list
                      are then read from its tags.

  Install layout
    log_name          the program's own name, for log lines and error strings.
                      Not always `name`: Navidrome's UI label is "Music Library".
    binary_path       installed binary: the target of install-release-binary, or
                      of install-binary for a program built on the unit. A
                      release archive's member of the same basename is the one
                      unpacked, and the only one (Navidrome's ships README and
                      LICENSE beside it).
    service_name      systemd unit stopped and restarted around the swap.
    backup_path       where the rollback copy is kept.
    asset_url         release asset to download, "{version}" substituted.
                      Its presence is what routes a program to the shared
                      _update_binary_program flow, which hands the checked
                      archive itself to the deploy wrapper.
    frontend_asset_url
                      `milo` alone: the built frontend published with the
                      release, "{tag}" substituted. The unit installs that
                      artefact instead of building one, so what a release was
                      tested with is what every unit runs.
    release_manifest_url
                      `milo` alone: the manifest the owner signs, "{tag}"
                      substituted, its signature beside it
                      (release_signature.py).
    release_signing_key
                      `milo` alone: the allowed-signers file a release is
                      verified with.
    state_path        `milo` alone: where the update journal and the
                      outcome of the last update live (milo_journal.STATE_DIR).
    data_files        `milo` alone: the versioned user data the update keeps a
                      copy of (data_snapshot.VERSIONED_DATA_FILES).
    inhibit_service_name
                      `milo` alone: the unit holding a logind shutdown
                      inhibitor while the app update installs.
    always_on         stop and restart the service unconditionally instead of
                      preserving whatever state it was in.
    config_path       config file backed up alongside the binary.
"""
from backend.config.constants import NAVIDROME_SERVICE
from backend.core.updates.data_snapshot import VERSIONED_DATA_FILES
from backend.core.updates.dependency_versions import apply_validated_versions
from backend.core.updates.milo_journal import BACKUP_DIR, STATE_DIR

PROGRAMS = {
    "milo": {
        "name": "Milō",
        "description": "updates.miloApp",
        "commands": {
            "main": ["git", "-C", "/home/milo/milo", "describe", "--tags", "--always"]
        },
        # Renamed from leodurandfr/Milo on 2026-12-02. Every release published
        # before asks the old name, which GitHub redirects here (API, release
        # downloads, git fetch) only while no repository named "Milo" exists on
        # the account again: creating one strands those units. Held by
        # tests/architecture/test_release_channel.py.
        "repo": "leodurandfr/milo-os",
        "version_regex": r"v?(\d+\.\d+\.\d+)",
        "git_path": "/home/milo/milo",
        "service_name": "milo-backend.service",
        "backup_path": BACKUP_DIR,
        "state_path": STATE_DIR,
        "data_files": tuple(VERSIONED_DATA_FILES.values()),
        "inhibit_service_name": "milo-update-inhibit.service",
        # The frontend the release was built with, published beside the image by
        # .github/workflows/build-image.yml. "{tag}" is the release tag, not the
        # bare version: it is what `git checkout` is given, so one spelling
        # serves both. The sidecar holds its sha256, for the releases installed
        # before signing; a signed release reads the digest from its manifest.
        "frontend_asset_url":
            "https://github.com/leodurandfr/milo-os/releases/download/{tag}/milo-frontend-{tag}.tar.gz",
        # The manifest CI writes and the owner signs off GitHub, published beside
        # the frontend; its signature is this URL + `release_signature.SIGNATURE_SUFFIX`.
        "release_manifest_url":
            "https://github.com/leodurandfr/milo-os/releases/download/{tag}/milo-release-{tag}.manifest",
        # The keys a release is verified with: the running release's
        # rootfs/etc/milo/release-signing.pub, which every update installs.
        "release_signing_key": "/etc/milo/release-signing.pub",
    },
    "go-librespot": {
        "name": "go-librespot",
        "description": "updates.spotifyConnect",
        "commands": {
            # Version is embedded in binary as "B0.6.1" pattern (since v0.6.1+)
            "main": ["sh", "-c", "strings /usr/local/bin/go-librespot 2>/dev/null | grep -oE '^B[0-9]+\\.[0-9]+\\.[0-9]+$' | sed 's/^B//'"]
        },
        "repo": "devgianlu/go-librespot",
        "version_regex": r"(\d+\.\d+\.\d+)",
        "validated_version_key": "GO_LIBRESPOT_VERSION",
        "validated_sha256_keys": {"main": "GO_LIBRESPOT_SHA256"},
        "log_name": "go-librespot",
        "binary_path": "/usr/local/bin/go-librespot",
        "config_path": "/var/lib/milo/go-librespot/config.yml",
        "service_name": "milo-spotify.service",
        "backup_path": "/var/lib/milo/backups/go-librespot",
        "asset_url": "https://github.com/devgianlu/go-librespot/releases/download/v{version}/go-librespot_linux_arm64.tar.gz"
    },
    "shairport-sync": {
        "name": "AirPlay",
        "description": "updates.airplay",
        "commands": {
            "main": ["sh", "-c", "cat /var/lib/milo/shairport-sync-version 2>/dev/null || shairport-sync --version 2>&1"]
        },
        "repo": "mikebrady/shairport-sync",
        "version_regex": r"(\d+\.\d+(?:\.\d+)?)",
        "validated_version_key": "SHAIRPORT_SYNC_VERSION",
        "validated_sha256_keys": {"main": "SHAIRPORT_SYNC_SHA256"},
        "binary_path": "/usr/local/bin/shairport-sync",
        "service_name": "milo-airplay.service",
        "backup_path": "/var/lib/milo/backups/shairport-sync",
        "configure_flags": [
            "--sysconfdir=/etc", "--with-alsa", "--with-avahi",
            "--with-ssl=openssl", "--with-soxr", "--with-metadata",
            # --with-metadata already implies the pipe on 5.2.x, but the pipe
            # is the channel Milo reads the AirPlay session from — name it
            # rather than inherit it. The D-Bus interface carries the rest.
            "--with-metadata-pipe",
            "--with-airplay-2", "--with-dbus-interface"
        ],
        # The AirPlay 2 clock. It shares an ABI with the shairport-sync build
        # (the shared memory interface), so it is installed by the same update
        # and never on its own: no row, one version line.
        "nqptp": {
            "repo": "mikebrady/nqptp",
            "validated_version_key": "NQPTP_VERSION",
            "validated_sha256_keys": {"main": "NQPTP_SHA256"},
            "binary_path": "/usr/local/bin/nqptp",
            "service_name": "nqptp.service",
        },
    },
    "multiroom": {
        "name": "Multiroom",
        "description": "updates.multiroom",
        "commands": {
            "snapserver": ["snapserver", "--version"],
            "snapclient": ["snapclient", "--version"]
        },
        "repo": "badaix/snapcast",
        "version_regex": r"v(\d+\.\d+\.\d+)",
        "validated_version_key": "SNAPCAST_VERSION",
        # One .deb per binary; the satellites install the same snapclient file.
        "validated_sha256_keys": {"snapserver": "SNAPSERVER_SHA256", "snapclient": "SNAPCLIENT_SHA256"},
        "services": [
            "milo-snapserver-multiroom.service",
            "milo-snapclient-multiroom.service"
        ],
        "backup_path": "/var/lib/milo/backups/multiroom"
    },
    "camilladsp": {
        "name": "CamillaDSP",
        "description": "updates.audioProcessor",
        "commands": {
            "main": ["/usr/local/bin/camilladsp", "--version"]
        },
        "repo": "HEnquist/camilladsp",
        "version_regex": r"(\d+\.\d+\.\d+)",
        "validated_version_key": "CAMILLADSP_VERSION",
        # The satellites install the same asset.
        "validated_sha256_keys": {"main": "CAMILLADSP_SHA256"},
        "log_name": "CamillaDSP",
        "binary_path": "/usr/local/bin/camilladsp",
        "service_name": "milo-camilladsp.service",
        "backup_path": "/var/lib/milo/backups/camilladsp",
        "asset_url": "https://github.com/HEnquist/camilladsp/releases/download/v{version}/camilladsp-linux-aarch64.tar.gz",
        "always_on": True
    },
    "qobuz-proxy": {
        "name": "Qobuz",
        "description": "updates.qobuz",
        "commands": {
            # Installed by pip from the tag's archive into a venv (no --version CLI);
            # read the distribution metadata via the venv's own Python. Missing
            # venv → FileNotFoundError → status "not_installed" (no update offered).
            "main": ["/var/lib/milo/qobuz/venv/bin/python", "-c",
                     "import importlib.metadata as m; print(m.version('qobuz-proxy'))"]
        },
        "repo": "leolobato/qobuz-proxy",
        "version_regex": r"v?(\d+\.\d+\.\d+)",
        "validated_version_key": "QOBUZ_PROXY_VERSION",
        "validated_sha256_keys": {"main": "QOBUZ_PROXY_SHA256"},
        "service_name": "milo-qobuz.service",
        "venv_path": "/var/lib/milo/qobuz/venv",
        "backup_path": "/var/lib/milo/backups/qobuz"
    },
    "bluez-alsa": {
        # The Bluetooth receiver: bluealsad, bluealsactl and bluealsa-aplay,
        # built on the unit from a clone of the tag, with AAC (see
        # UpdateService._update_bluez_alsa). Upstream publishes tags only.
        "name": "Bluetooth",
        "description": "updates.bluetooth",
        "commands": {
            "main": ["/usr/bin/bluealsad", "--version"]
        },
        "repo": "arkq/bluez-alsa",
        "upstream": "tags",
        "version_regex": r"v(\d+\.\d+\.\d+)",
        "validated_version_key": "BLUEZ_ALSA_VERSION",
        "validated_commit_key": "BLUEZ_ALSA_COMMIT",
        "log_name": "BlueALSA",
        "binary_path": "/usr/bin/bluealsad",
        # Stopped writer first: milo-bluealsa-aplay BindsTo= the daemon.
        "services": ["milo-bluealsa-aplay.service", "milo-bluealsa.service"],
        "backup_path": "/var/lib/milo/backups/bluez-alsa",
        # pi-gen's configure line plus --enable-aac, as milo-bluealsa-aac builds
        # it: held equal to both by test_bluealsa_aac.py.
        "configure_flags": [
            "--prefix=/usr", "--localstatedir=/var", "--disable-systemd",
            "--with-alsaplugindir=/usr/lib/aarch64-linux-gnu/alsa-lib",
            "--with-bluealsaduser=milo", "--with-bluealsaaplayuser=milo",
            "--enable-ctl",
            "--enable-aac",
            "--enable-aptx", "--enable-aptx-hd", "--with-libfreeaptx",
        ],
    },
    "navidrome": {
        # Catalog engine behind the Music Library source. `navidrome --version`
        # prints "0.63.2 (hash)"; missing binary → FileNotFoundError → status
        # "not_installed" (no update offered).
        "name": "Music Library",
        "description": "updates.musicLibrary",
        "commands": {
            "main": ["/usr/local/bin/navidrome", "--version"]
        },
        "repo": "navidrome/navidrome",
        "version_regex": r"(\d+\.\d+\.\d+)",
        "validated_version_key": "NAVIDROME_VERSION",
        "validated_sha256_keys": {"main": "NAVIDROME_SHA256"},
        "log_name": "Navidrome",
        "binary_path": "/usr/local/bin/navidrome",
        "service_name": NAVIDROME_SERVICE,
        "backup_path": "/var/lib/milo/backups/navidrome",
        "asset_url": "https://github.com/navidrome/navidrome/releases/download/v{version}/navidrome_{version}_linux_arm64.tar.gz",
        # Not always_on: it runs only while the dock enables Music Library, so an
        # update keeps whatever state it found rather than starting it.
    }
}

# Resolve every "validated_version_key" and "validated_sha256_keys" against
# dependencies.env. Kept out of the literals above so the association (which
# line) and the value (which version, which digest) stay separate: the line a
# program reads is code, the value is the manifest's.
apply_validated_versions(PROGRAMS)
