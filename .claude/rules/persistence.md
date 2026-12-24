---
paths:
  - "backend/shared/persistence.py"
  - "backend/core/settings.py"
  - "backend/**/data.py"
  - "backend/core/volume/**"
  - "backend/core/equalizer/**"
  - "backend/core/multiroom/client_registry.py"
  - "backend/core/push/token_registry.py"
  - "backend/hardware/service.py"
  - "backend/tests/test_unreadable_files.py"
---

# Persistence and the schema-version protocol

Persistent data lives in `/var/lib/milo/` (settings, hardware, radio/podcast/cd/music-library data + image caches, equalizer, `routing.env`/`mac.env`/`snapclient.env`, `camilladsp/`, `go-librespot/`, `qobuz/`, `navidrome/`, `lyrics/`, `shares/`, `errors.log`, `backups/`). Full inventory with per-file durable/disposable classification: [docs/architecture.md](../../docs/architecture.md).

**Unified per-client EQ:** one EQ record per client behind `MultiroomEqualizerService.get/set_client_eq(mac)` — the local client's in `equalizer.json`, remote clients' in `settings.json: multiroom.client_equalizer[mac]`; a zone holds no EQ (it derives from its members). One HTTP surface, no exceptions: `GET/PUT/POST /api/equalizer/target/{target}[/…]` with `target ∈ local · <mac> · zone:<id>`. Crossover is zone-only and still goes through it (`PUT /target/zone:<id>/crossover`, 400 on a non-zone target) — a second noun for the same resource is how the grammar rots. Bands carry **tuning only**; per-band pipeline membership belongs to the master toggle (`PUT /equalizer/enabled`, applied last, after the effects it gates), on a satellite exactly as locally.

**An unreadable file is set aside, its section starts from the defaults, and the unit always starts — never a migration.** Each versioned JSON carries `"schema_version": N`; the owning service declares `SCHEMA_VERSION` and uses `load_versioned_json`/`save_versioned_json` ([backend/shared/persistence.py](../../backend/shared/persistence.py)), naming the top-level keys every file it writes holds in `required=`. A file the loader cannot use — not JSON, not an object, another `schema_version` (older *or* newer: a rollback meets the latter), a required key missing — is renamed `<name>.<UTC stamp>.bad` beside itself and read as absent, so the owner seeds its defaults exactly as on a fresh install. A value only the owner can refuse (an EQ gain that is not a number, a token record missing a field, a `settings.json` value `_validate_and_merge` raises on) goes the same way through `set_aside()` (or its blocking twin, for the boot's sync read of settings), and so does `last_volume.json`, which is outside the versioned API. Nothing reads the old shape back; its bytes are kept, by a rename (mode included — the Spotify files are 0600), so the next boot meets nothing to set aside again. An `OSError` on the read, or a file that cannot be renamed aside, is not a set-aside: it says nothing about the bytes, which stay where they are; the owner degrades as for any failed init, and nothing it holds in memory is written over a file it could not take in (the volume store and the EQ hold their writes until the next start). **One function reports every set-aside, with one ERROR: `report_set_aside`** — and it is the only place a lasting notice of it may hang from: the live banner (`WebSocketLogHandler`) is lost at boot, when no client listens. There is no `SystemExit` and no refused write on any of it. Disposable derived caches (`lyrics/`, `cd_data.json`, `cd_covers/`, `artist_images/`, `album_covers/`, `radio_logos/`) carry no `schema_version` — wipe them instead. Every versioned owner is driven through each kind of unreadable file by [backend/tests/test_unreadable_files.py](../../backend/tests/test_unreadable_files.py), whose owner list is held equal to `VERSIONED_DATA_FILES`.
