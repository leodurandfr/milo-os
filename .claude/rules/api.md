---
paths:
  - "backend/api/**"
  - "backend/**/*routes.py"
  - "backend/core/models/settings_config.py"
  - "milo-client/app/routes/**"
  - "backend/tests/architecture/test_wire_conventions.py"
---

# API conventions and error handling

- **Response format:** success → `"status": "success"`. `/status`-style endpoints return errors as HTTP 200 with `"status": "error"` (resilience pattern). Real errors → `raise HTTPException`. **Never `{"success": bool}`** — that is not an envelope, it is a failure a consumer misses.
- **Verbs:** `PUT` idempotent updates (settings, routing), `PATCH` partial updates (volume, zone, client props), `POST` actions + creation, `DELETE` removals (path param).
- **Paths:** kebab-case segments, never `snake_case`. A resource has **one** spelling — a read and its write share the path and differ only by verb (`GET`+`PUT /api/routing/snapcast/server-config`). Collections are plural and the item hangs off the collection (`POST /api/podcast/subscriptions`, `DELETE /api/podcast/subscriptions/{uuid}`) — no `/add` suffix.
  - **One deliberate exception:** `sources/music_library/routes.py` mirrors **Subsonic/Navidrome** naming, which is where its data comes from — singular items (`/album/{id}`, `/artist/{id}`) and Subsonic verbs (`star`, `unstar`, `starred`, `genre-songs`) sitting next to Milō-native plurals (`/shares/{id}`). This keeps the proxy readable against the Subsonic docs. Not drift — don't "fix" it, don't copy it into a new router.
- **Router placement — three homes, one owner per prefix.** A router lives in `api/`, in `sources/{s}/routes.py`, or in `hardware/{name}_routes.py`. Never under `core/`, which is infrastructure. And no router's prefix may nest inside another's (`/api` itself excepted — the health router sits at the root): `/api/routing` was once served by two routers in two layers, and a quarter of the commits touching either touched both.
- **Pydantic:** all fields `snake_case`, request and response alike. Shared models in `api/models.py`, source-specific in `sources/{s}/models.py`. A settings category's payload shape lives **once**, in `core/models/settings_config.py`, shared by `GET /api/settings/bulk` and its `settings/<name>_changed` event; only the `*Request` (with its validators) is separate.
- **Helpers** ([backend/api/route_helpers.py](../../backend/api/route_helpers.py)): `run_source_command(source, cmd, data, context)`; `api_error_handler(context, log)` (async ctx mgr); `parse_audio_source(name)` (→ `AudioSource` or HTTP 400, for untrusted input).
- **Error-handling doctrine per layer:**

| Layer | Policy | Anti-pattern |
|---|---|---|
| HTTP route | `api_error_handler` or `run_source_command`; no bare try/except in the body; enum via `parse_audio_source`. | `except Exception: raise HTTPException(500, str(e))` per route |
| Service | **Log + raise.** Legitimate fallback → `@handle_errors(default=…, level='error')`. | `except: return False` with no log |
| Background loop | Wrap the **loop body** in `try/except Exception` + error log + `continue`. | `except CancelledError` alone (transient I/O kills the task silently) |
| Best-effort hw/external | Scoped `except SpecificError` + `warning` log + named fallback. | `except Exception: logger.debug(...)` masking failures |

Intentional silent swallow → `contextlib.suppress(Type)`, never bare `except: pass` (trips ruff S110/S112). Examples: `shared/persistence.py`, `sources/radio/shazam.py`; for the loop body, `hardware/fan.py::_monitor_loop`.

Path casing, one-spelling, snake_case fields, router placement, prefix ownership and the envelope rule are all enforced by [backend/tests/architecture/test_wire_conventions.py](../../backend/tests/architecture/test_wire_conventions.py).
