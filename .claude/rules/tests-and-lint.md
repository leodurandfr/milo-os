---
paths:
  - "backend/tests/**"
  - "frontend/tests/**"
  - "milo-client/app/tests/**"
  - "pyproject.toml"
  - "frontend/eslint.config.mjs"
  - "frontend/.stylelintrc.cjs"
  - ".github/workflows/lint.yml"
---

# Tests and lint

Both suites are blocking. Neither buys coverage; they buy leverage over the surface CI genuinely owns. The behaviours that matter most here — ALSA, CamillaDSP, snapcast, D-Bus, hardware — **cannot run in CI at all** and are covered on a real unit by the manual checklist.

**Backend** (`backend/tests/`), four kinds earn their keep:
1. **Contract guardrails** — `tests/contracts/`, `tests/architecture/`, `test_ws_events.py`, `test_command_contract.py`. They derive expectations from the typed models and enums, never from hand-written fixtures. The highest-value files in the suite: extend them, don't delete them.
2. **Pure logic** — parsing, merging, curves, maths (disc merge, version compare, volume clamp, IR scancode decode). Deterministic, no mocks.
3. **Service behaviour across a mocked boundary** — the mock stands for the **outside world** (CamillaDSP, snapserver, Navidrome, systemd, D-Bus, mpv, HTTP) and the assertion is what the service *did* to it: which call, in which order, under which failure. [backend/tests/test_spotify_sessions.py](../../backend/tests/test_spotify_sessions.py) is the reference — go-librespot as it was measured to behave (`tests/spotify_world.py`), and assertions on what Milō sent it: after a long pause, exactly one `POST /player/stop`, and still one a delay later, because a second request would hit whatever session came next.
4. **Persistence and state transitions** — settings round-trips on `tmp_path`, the set-aside of an unreadable file, `AudioStateMachine` transition guards and the drop-during-transition rule.

**Frontend** (`frontend/tests/`), four kinds: **structural guardrails** (`tests/i18n/`, `tests/schemas/`, `tests/architecture/` — mount nothing, and two of them read the *backend* models directly so backend drift surfaces on the frontend build); **store logic** (WS deltas, derived state, guards — drive the real stores through their own handlers, never mock a sibling store); **pure functions** (`tests/pure/`) and composable logic (`tests/composables/` — a host component may be mounted, but nothing about the DOM is asserted); **schema contracts** (`schemas/api.js` are *resilience* schemas with `.catch()` defaults — assert the coercion, not rejection). This UI is refactored often, so **a test that mounts a component and asserts rendered markup or CSS classes is not written here.**

**The rule that decides the rest: never assert on a value the test itself wrote.** A test that builds a dict, hands it to a passthrough and checks the keys it just typed cannot fail; a test that re-implements the production expression in its own body asserts the language, not Milō. Corollaries:
- **Mock the outside world, never the unit's own internals.** `patch.object(service, "_private")` pins a method name. Mocking a *collaborator's* public API is fine — that is kind 3. On the frontend the same rule reads: HTTP goes through the [frontend/tests/helpers/apiCallMock.js](../../frontend/tests/helpers/apiCallMock.js) mock, **never mock `axios`** — it is a layer the stores don't own, and mocking it is what rotted the previous suite.
- **Every extractor asserts its own output is non-trivial first.** A broken parse must **fail loudly, not pass on an empty surface**. When adding a guardrail, verify it goes red against a simulated drift before trusting it green.
- **No wall-clock budgets.** Latency measured on an all-mock path measures the mock. Timing belongs in the manual checklist.
- **Don't restate a constant.** `assert DEFAULT_X["k"] == 120` only fails when someone changes it on purpose — assert the behaviour that reads it. Argv is worth asserting only when argv *is* the contract (`sudo systemctl restart --no-block …` is pinned by sudoers, so `test_systemd.py` asserting it is right).
- **Don't re-check what a guardrail already proves**, and assert an endpoint only where the store *chooses* it (target/zone resolution, local-vs-MAC) — not on straight pass-throughs.
- **No coverage threshold in CI.** Coverage as a target rewards exactly the tests these rules exclude.

Docstrings say what breaks when the test fails and name the consumer — no story/AC/ticket references, there is nothing in the repo to resolve them against.

CI ([.github/workflows/lint.yml](../../.github/workflows/lint.yml)) blocks merge on: `ruff check backend/ milo-client/`, `pytest backend/`, `pytest milo-client/`, `npm run lint:js`, `npm run lint:css`, `npm run test:run`, and the `secrets` job (gitleaks, pinned by sha256, over what a push or a pull request adds, with `.gitleaks.toml` as its only allowlist).

**Both halves of the appliance are gated.** `milo-client/` sits in the same job as the backend, not a separate one — the two ship in the same commit, so a satellite regression is a regression of this commit. It was excluded from ruff and never tested until 2026-08-13; the excluding is what let a stale test and an `except: pass` sit red in the tree.

- **eslint:** `no-restricted-imports` (axios outside `apiCall.js`), `no-restricted-syntax` (`console.*`), `no-restricted-globals` (bare timers).
- **ruff:** `F` (pyflakes — undefined name, redefinition, unused import/variable) + `S110`/`S112`. `F` is selected as a **family**, not rule by rule: `F401` alone is its least valuable member, and enabling it while `F821`/`F811`/`F841` stay off is what kept individual unused imports coming back as findings. `E4`/`E7`/`E9` stay out on purpose — the `E402`s (imports after code in `api/models.py`, `main.py`) and the `E731` lambdas in tests are deliberate, and they are style rather than faults. `BLE001` stays out too: several hundred broad catches here are legitimately logged-and-handled (best-effort hardware, route translators, background-loop bodies), and the layered doctrine ([api.md](api.md)) already governs them — activating it would force a mass refactor for no safety gain. One `per-file-ignores` entry: `F821` in `sources/bluetooth/agent.py`, where `dbus-next` declares D-Bus signatures as string annotations (`'o'`, `'s'`, `'u'`) that read as unresolvable forward references.
- **stylelint:** `color-no-hex`, no `rgba|hsla` on color properties, no typography redefinition in scoped CSS.

Bypass a rule only with a per-line directive + reason (`# noqa: S110 -- <why>`, `// eslint-disable-next-line <rule> -- <why>`); no file-level or repo-level disables. History + deferred items (TypeScript, pyright strict, husky): [docs/development.md](../../docs/development.md).
