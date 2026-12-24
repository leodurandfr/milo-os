# CLAUDE.md

Guidance for Claude Code (claude.ai/code) in this repository. This file holds what every session needs. The detail lives in `.claude/rules/`, one file per area, and in `docs/`.

## Status: in development, unpublished

Milō is published nowhere and its owner is its **only user**: there is no installed base, and every unit is reflashed before any public release. That is why work is committed straight to `main` (see [Git](#git)), why the conversation follows the owner's language, and why no compatibility or migration code is ever owed to a unit already in the field. **These rules change at publication.**

## Project

Milō is a **multiroom audio appliance** for Raspberry Pi: Spotify Connect, Qobuz Connect, Tidal Connect, AirPlay 2, Bluetooth, Internet Radio, Podcasts, CD, a local Music Library, and Mac streaming over ROC. FastAPI (Python 3.13) backend + Vue 3 frontend, **ALSA only**: no PipeWire/PulseAudio (HiFiBerry compatibility).

## Read the rule file before changing an area

Claude Code loads a rule file by itself when a file its `paths` match is opened with Read, Edit, Write or `cat`. `grep`, `sed` and scripts load nothing: **when you work that way, or plan a change before opening its files, read the rule first.** Each one records measured decisions that look like mistakes until read.

| Before touching | Read |
|---|---|
| `milo-client/`, multiroom, equalizer, anything a satellite receives | [satellites.md](.claude/rules/satellites.md) |
| a REST route, a WS event or an audio-state field (rename, removal) | [client-apps.md](.claude/rules/client-apps.md) |
| a source, the state machine, sessions, mpv | [audio-sources.md](.claude/rules/audio-sources.md), and [bluetooth.md](.claude/rules/bluetooth.md) for Bluetooth |
| any backend Python | [backend-core.md](.claude/rules/backend-core.md) |
| routes, request models, error handling | [api.md](.claude/rules/api.md) |
| logs page, diagnostic, log levels | [system-logs.md](.claude/rules/system-logs.md) |
| the frontend | [frontend.md](.claude/rules/frontend.md), and [players.md](.claude/rules/players.md) for the player views |
| a file under `/var/lib/milo` | [persistence.md](.claude/rules/persistence.md) |
| `rootfs/`, `system/`, `provisioning/`, `pi-gen/`, sudo, systemd units, snapcast's lifecycle | [system-privileges.md](.claude/rules/system-privileges.md) |
| a dependency version, an update, a release | [releases-and-versions.md](.claude/rules/releases-and-versions.md) |
| a test or a lint rule | [tests-and-lint.md](.claude/rules/tests-and-lint.md) |
| a string the user reads | [locales.md](.claude/rules/locales.md) |

**Keeping it this way:** a rule every session needs goes here, in one or two sentences; its reasons, measurements and exceptions go in the area's rule file; how something works goes in `docs/`. A new rule file gets a `paths` list and a row above. Held by [backend/tests/architecture/test_claude_rules.py](backend/tests/architecture/test_claude_rules.py).

## Commands

```bash
# Backend (from backend/)
python main.py                                   # dev server on :8000
python -m pytest                                 # full suite (asyncio_mode=auto, -v by default)
python -m pytest tests/test_radio_source.py      # one file
python -m pytest -k "test_start_success"         # one test by substring

# Frontend (from frontend/)
npm run dev                                      # :5173, proxies /api to the backend
npm run build                                    # → dist/ (runs lint:css first)
npm run lint                                     # eslint + stylelint
npm run test:run                                 # vitest — needs the WHOLE repo (guardrails read backend/)
npm run test:run -- tests/stores/radioStore.test.js   # one file

# Satellite (from the repo root): a separate pytest run. A combined
# `pytest backend/ milo-client/` drops backend/pytest.ini and its asyncio_mode.
pytest milo-client/

# Lint floor (what CI blocks on)
ruff check backend/ milo-client/ && pytest backend/ && pytest milo-client/
cd frontend && npm run lint:js && npm run lint:css && npm run test:run

# On a unit
sudo journalctl -u milo-backend -f
sudo systemctl restart milo-backend
```

pytest and ruff come from `requirements-dev.txt`; a unit's own venv has neither.

## Two applications ship from this checkout

1. **`backend/`**: the server. Runs on the main unit, owns all state.
2. **`milo-client/app/`**: a second, separate FastAPI app on every multiroom **satellite**, never on the server. It is the only listener on `CLIENT_API_PORT` (8001), and the server drives each satellite entirely over that HTTP surface.

Both ship in the same commit, so there is no versioning and no shim between them. The exception is what an update carries from one release to the next: the form fields of `POST /app/update`, the satellite's secret, the names of its state files and of the update trial are **frozen and append-only**. Renaming one strands every satellite in the field.

## External API clients — Milo-Mac and Milo-iOS (read before deleting any route or WS event)

The REST + WebSocket API has two consumers outside this checkout. **A route or WS event with no caller in `frontend/src/` is NOT necessarily dead.** Before removing or renaming a route, a WS event or an audio-state field, read **both** manifests: [milo_mac_contract.json](backend/tests/contracts/milo_mac_contract.json) and [milo_ios_contract.json](backend/tests/contracts/milo_ios_contract.json). A manifest and its vendored Swift snapshot are refreshed together, in one commit. Milo-Android is a web view with no API call of its own.

## Backend architecture

State flow: **backend change → `state_machine.broadcast(WsEvent)` → WS → Pinia store → reactive UI.**

- `core/` — infrastructure: `state.py` (`AudioStateMachine`, single source of truth), `audio_source.py` (`BaseAudioSource` ABC), `settings.py`, `systemd.py`, `log_handler.py`; subpackages `models/ volume/ equalizer/ multiroom/ connectivity/ network/ system/ updates/ installs/ lyrics/ push/ mac_link/` (`installs/` = what the image leaves to the unit: the components a Dock app needs, installed one at a time once the link is up; `push/` = the Now Playing card and widget of the iOS app, through APNs).
- `sources/` — one self-contained subpackage per source.
- `api/` — REST routers + shared Pydantic `models.py` + `route_helpers.py` + `source_dependency.py`.
- `hardware/` (rotary, IR, BT remote, screen, fan + their `*_routes.py`, over `registry.py` = the supported card/screen table, `service.py` = `hardware.json`, `playback_dispatch.py` = the multi-click→command mapping the rotary and the BT remote share), `ws/`, `shared/` (`MpvController`, `BackgroundTaskSet`, `persistence`, decorators, `artwork` = dimension decoding + `artwork_resolver` = iTunes cover lookup, `fanout` = the "which speaker refused" line, `network` = error classification, journalctl), `config/constants.py`, `dependencies.py`.

### Audio sources

- Three families: **A** mute receiver (Mac), **B** passive player (AirPlay, Qobuz), **C** active player (Spotify, Tidal, Bluetooth, Radio, Podcast, CD, Music Library). Pick the family first and follow only its shape.
- Each source is an actor with one mailbox. A callback from another task never touches the source: it posts.
- A session is opened and ended only by `open_session()` / `end_session(EndReason)`. Its phase is what the player or daemon announces, never what a command guessed.
- One publisher: the base's `_publish()`. A source never builds a payload or broadcasts a state itself. `controls` lists exactly the commands it takes now.
- Commands go through `POST /api/audio/control/{source}`, for every family. No `GET /<source>/status`, no `POST /<source>/restart`.

## Core code rules (backend)

- **Never mutate state directly**: a source publishes its view, the state machine alone composes the state.
- **Broadcast every state change** with a `WsEvent` subclass from [ws_events.py](backend/core/models/ws_events.py). No dict-based emission.
- **All settings via `SettingsService`**; a default is declared once, in `SettingsService.defaults`.
- **Background tasks**: `BackgroundTaskSet` in a service, `BackgroundTasks` in a route, never a fire-and-forget `asyncio.create_task`.
- **Encapsulation**: never touch another service's `_private` members.
- **Error-handling doctrine:** a route uses `api_error_handler` or `run_source_command`; a service logs and raises; a background loop wraps its body in `try/except Exception`, logs and continues; best-effort hardware catches a specific error, warns and names its fallback. A failure is never swallowed in silence: a deliberate one is `contextlib.suppress(Type)`. An expected 404 on an optional asset is `debug`.
- Fail open when D-Bus or a service is absent, so a dev host runs without hardware.
- Read the docstring of `dependencies.py::initialize_services()` before reordering anything in it.

## API conventions

Success is `"status": "success"`, never `{"success": bool}`; a real error raises `HTTPException`. `PUT` idempotent updates, `PATCH` partial ones, `POST` actions and creation, `DELETE` removals. Kebab-case paths, plural collections, one spelling per resource, `snake_case` fields. A router lives in `api/`, `sources/{s}/routes.py` or `hardware/{name}_routes.py`, never in `core/`. `sources/music_library/routes.py` mirrors Subsonic's naming on purpose.

## Frontend architecture & conventions

`frontend/src/`: Vue 3 Composition API + Pinia. `unifiedAudioStore.js` is the central audio mirror. Two player shells, `AudioPlayerFull.vue` and `AudioPlayer.vue`, draw one body, `PlayerBody.vue`.

- **HTTP** through `apiCall.*` only, **logs** through `logger.*` only, **timers** through `useTimer()` only.
- **WS events** are subscribed in `App.vue` only and dispatched into stores; state kept by deltas is also refetched in `resyncStores()`.
- **i18n**: `const { t } = useI18n()`; every key exists in `english.json` first. A value with a unit goes through `formatUnit` / `formatDuration` / `formatNumber`.
- **CSS**: design tokens picked by role, typography by utility class, one mobile condition (`MOBILE_QUERY`), no inline `stylelint-disable`.

## Persistence & the schema-version protocol

Persistent data lives in `/var/lib/milo/`. A versioned JSON goes through `load_versioned_json` / `save_versioned_json` ([persistence.py](backend/shared/persistence.py)). **An unreadable file, or one at another `schema_version`, is set aside, its section starts from the defaults, and the unit always starts. Never a migration.**

## Invariants

Code and tests cite these by number: keep the numbering.

1. **Privileged exec is centralized, never ad hoc.** systemd and power go through `SystemdServiceManager`, privileged file work through the `milo-*` helpers of `/usr/local/bin`. No bare `sudo` anywhere else. Each sudoers policy is authored once, under `rootfs/etc/sudoers.d/` and `milo-client/rootfs/etc/sudoers.d/`.
2. **A `rootfs/` script may not source a file its own tree omits.** `rootfs/`, `milo-client/rootfs/` and `pi-gen/stage-milo/` are three independent deployment trees. What an image installs, an update installs too.
3. **ALSA only**: no PipeWire/PulseAudio.
4. **Async everywhere**: all file, network and subprocess I/O is async; shared state under `asyncio.Lock()`.
5. **Runs as the `milo` user**, root by construction on the server through its grants. **The boundary is the LAN**: nothing on the API authenticates, by the owner's decision.
6. **Local network only**: CORS restricted to `milo.local` + `localhost:5173`.
7. **CamillaDSP is always in the audio path** and is the **only** attenuation stage; the card's own mixer is pinned at unity. Both units start muted at the same `--gain` floor. **Any path that could play louder than asked, even briefly, is the most serious defect here.**
8. **A dependency version is declared once, in `dependencies.env`**, with its sha256 or commit beside it.
9. **What is offered is what installs, and it is built once**: a signed GitHub Release, installed as a trial that rolls back. No branch is ever pulled and a unit never builds a frontend. The names one release writes and the next reads are frozen and append-only.

Systemd units live in `system/`: source units use `BindsTo=milo-backend`, the four backend-owned daemons `PartOf=`. Do not swap one for the other. The two snapcast units and `milo-navidrome` have no `WantedBy`, on purpose.

## No legacy / migration code

Milō is a fixed-purpose appliance with no legacy fleet to protect. Keep a **single optimized code path**:
- No migration/fallback paths, compatibility shims, or legacy feature flags.
- No `data.get("old") or data.get("new")` chains to absorb old payload/stored shapes — fix the producer to one canonical key. Same on the frontend: no `event.data?.x ?? event.data?.y`.
- No version detection on persisted files, and no `data.setdefault(...)` in a loader to create a missing top-level key: name it in `required=`, and a file without it is set aside.
- Remove dead code on sight — but check both contract manifests first for routes/WS events.

## Dev-only artifacts vs production bugs

End users run the **pre-built** frontend served by nginx from `dist/`. Classify a bug met while developing before writing code: *"reproducible from a clean prod boot, or only from dev-session state?"*

- **Dev-only artifact** (stale chunk after a dev rebuild, `localhost:5173`, Vite HMR, stale browser storage, anything a hard refresh clears) → **diagnose and explain, do NOT add code.**
- **Real bug** (clean prod boot, kiosk, appliance action, trace in `journalctl` or `errors.log`, anything hardware) → **fix it.** That includes a tab left open across an in-app Milō update, which has the bundle's one reload guard.

Full telltale lists: [docs/development.md](docs/development.md).

**CI cannot see the appliance.** Any change touching the audio path, a source, or hardware is not done until the ~10-minute smoke subset of [docs/manual/verification-checklist.md](docs/manual/verification-checklist.md) has been run on a unit against the prod build. State in the commit which set was run, and say so explicitly if it was cut short.

## Tests — what earns one

- Four kinds earn their keep: contract guardrails, pure logic, behavior across a mocked **outside world**, persistence and state transitions. On the frontend, a test never asserts rendered markup or CSS classes.
- **Never assert on a value the test itself wrote.** Never mock the unit's own internals, never restate a constant, no wall-clock budgets, no coverage threshold.
- A guardrail must be seen red against a simulated drift before it is trusted green.
- Docstrings say what breaks when the test fails. No story, AC or ticket references.

## Lint floor

CI blocks on `ruff check`, both pytest runs, `lint:js`, `lint:css`, `test:run` and the secrets scan. Bypass a rule only per line, with a reason (`# noqa: S110 -- <why>`); never per file or repo.

## Language

- **Everything that lands in the repo is in English**: code, comments, docs, commit messages, test names, log messages. The only French is user-facing i18n content under `frontend/src/locales/`.
- **Conversation with the user follows the user's language** (French).
- New prose is **American English**. Existing British spellings stay: that is the accepted state, not drift to fix.
- A string that addresses the user is formal in all 8 locales; an action label carries no register.

## Git

Never create a branch unless explicitly asked — commit to the current branch, `main` included. This overrides the default "branch first on the default branch" behavior.

## Reference docs

- [docs/architecture.md](docs/architecture.md) — technologies per source, ALSA routing + loopback layout, persistence inventory, systemd, security.
- [docs/development.md](docs/development.md) — setup, adding a source (full checklist), testing, debugging, lint history, dev-vs-prod detail.
- [docs/api-overview.md](docs/api-overview.md) — REST + WS surface at a glance.
- [tools/codemap/CLAUDE.md](tools/codemap/CLAUDE.md) — the call-graph tool's own rules (exact-by-construction, never guess an edge).
