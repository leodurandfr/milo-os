"""Structural guardrail: `backend/main.py` must be imported exactly once.

`milo-backend.service` runs the file directly (`python3 backend/main.py`), so
the module executes as `__main__`. Hand uvicorn the string `"backend.main:app"`
and it imports the module a *second* time under its real name: everything at
module level runs twice in the one process — `logging.basicConfig`, the
`RotatingFileHandler` on `errors.log`, the `WebSocketLogHandler` on the
`backend` logger, and the whole `get_service(...)` block.

Measured on a unit before the fix: every warning landed in `errors.log` as two
identical lines, same millisecond, halving the effective size of a 2 MB x 3
rotating log — and every ERROR was broadcast to the frontend twice, since the
WS handler was attached twice too. The service graph itself was unharmed
(`dependencies._services` memoises and that module is imported once), which is
exactly why nothing ever failed and the duplication went unnoticed.

Nothing else catches it: both forms start a working server, no test imports the
`__main__` block, and the damage is only visible by counting lines in a log
file on the running appliance.

Since the backend is Type=notify the second import would also cost READY=1: the
lifespan of the module uvicorn imported waits on its own `_listening` event,
which the `__main__` module's `_Server` never sets — every start would fail on
TimeoutStartSec. The app is handed to `uvicorn.Config` now (the server is
`main._Server`), and either spelling is read here.
"""
import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MAIN_PY = REPO_ROOT / "backend" / "main.py"


def _uvicorn_app_calls(tree):
    """`uvicorn.run(app, …)` and `uvicorn.Config(app, …)`: the calls handed the app."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in ("run", "Config"):
            if isinstance(func.value, ast.Name) and func.value.id == "uvicorn":
                yield node


def test_uvicorn_is_handed_the_app_object_not_an_import_string():
    tree = ast.parse(MAIN_PY.read_text())
    calls = list(_uvicorn_app_calls(tree))

    # The extractor must not pass by finding nothing.
    assert calls, (
        f"no uvicorn.run(...) or uvicorn.Config(...) call found in {MAIN_PY} — "
        "did the entrypoint move?"
    )

    for call in calls:
        name = f"uvicorn.{call.func.attr}()"
        assert call.args, f"{name} called with no positional app argument"
        target = call.args[0]
        assert not isinstance(target, ast.Constant), (
            f"{name} was handed the import string "
            f"{target.value!r}: that re-imports backend.main and runs every "
            "module-level statement a second time. Pass the app object."
        )
        assert isinstance(target, ast.Name), (
            f"unexpected first argument to {name}: {ast.dump(target)}"
        )


SATELLITE_MAIN_PY = REPO_ROOT / "milo-client" / "app" / "main.py"
STOPS = {
    MAIN_PY: REPO_ROOT / "system" / "milo-backend.service",
    SATELLITE_MAIN_PY: REPO_ROOT / "milo-client" / "system" / "milo-client.service",
}


@pytest.mark.parametrize("main_py", STOPS, ids=["server", "satellite"])
def test_the_shutdown_runs_before_systemd_kills_the_process(main_py):
    """uvicorn waits for every running request and background task before the
    lifespan's shutdown, without a bound unless it is given one. An update that
    outlasts TimeoutStopSec then ended every stop in SIGKILL: no pending volume
    written, the fan not handed back, and on a satellite no clean-stop marker,
    which its next start reads as a power cut."""
    configs = [c for c in _uvicorn_app_calls(ast.parse(main_py.read_text())) if c.func.attr == "Config"]
    assert len(configs) == 1, f"uvicorn.Config not found once in {main_py}"
    graces = [k.value.value for k in configs[0].keywords if k.arg == "timeout_graceful_shutdown"]
    stop = re.search(r"^TimeoutStopSec=(\d+)$", STOPS[main_py].read_text(), re.MULTILINE)
    assert stop, f"no TimeoutStopSec in {STOPS[main_py].name}"

    assert graces, f"{main_py} waits for running tasks without a bound"
    assert graces[0] <= int(stop.group(1)) / 2, "too little of the stop is left to the shutdown"
