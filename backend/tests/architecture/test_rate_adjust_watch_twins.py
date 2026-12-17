"""The server's and the satellite's stuck-rate-adjust detectors stay one code.

Both apps restart their CamillaDSP on the same evidence: the satellite runs the
same build with the same rate adjust settings. Only the module docstring may
differ. If this fails, one side restarts on a reading the other ignores, and
test_rate_adjust_watch.py only proves the server's copy.

Delete with both modules when CAMILLADSP_VERSION moves to 5.0.
"""
import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SERVER = REPO / "backend/core/equalizer/rate_adjust_watch.py"
SATELLITE = REPO / "milo-client/app/services/rate_adjust_watch.py"


def _code_without_docstring(path: Path) -> str:
    tree = ast.parse(path.read_text())
    body = tree.body[1:] if ast.get_docstring(tree) is not None else tree.body
    assert body, f"{path} has no code after its docstring"
    return ast.unparse(ast.Module(body=body, type_ignores=[]))


def test_both_detectors_hold_the_same_code():
    server = _code_without_docstring(SERVER)
    assert "class StuckRateAdjust" in server
    assert _code_without_docstring(SATELLITE) == server
