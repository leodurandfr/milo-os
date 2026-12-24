"""Offline contract test: Milō backend ⇄ milo-client (the satellite agent).

`milo-client/app/` is a SECOND FastAPI application in this repository. It is
installed on every multiroom satellite and is the only thing listening on
CLIENT_API_PORT; the server backend drives each satellite's DSP entirely over
that HTTP surface (volume, mute, EQ bands, compressor, loudness, mono, the
master bypass gate, crossover/lowpass, the level trim, snapclient buffer config).

Nothing else guards that surface. It is not versioned, both sides ship in the
same commit, and a mismatch produces no import error and no failing route — it
produces a satellite that silently ignores a command. Reproducing it needs a
second physical unit, which CI does not have and which the manual checklist
lists as its first blind spot. This test closes that gap using only the two
code bases already in the checkout:

  * extract every path the backend calls on a satellite (proxy request /
    try_request, plus raw aiohttp URLs built on CLIENT_API_PORT — under either
    spelling: the update service binds it to `self.satellite_api_port`);
  * extract every route `milo-client/app/routes/` actually serves;
  * assert the first set is a subset of the second;
  * then the same for what crosses the wire in each direction — every key the
    backend puts in a request body is one the handler reads, and every key it
    reads back off a response is one the handler returns;
  * and the one call that goes the other way: the satellite's boot-and-heartbeat
    registration, whose body is checked against the server handler receiving it.

Both extractors assert their own output is non-trivial first: a parse that
breaks must fail loudly, not pass on an empty surface (same doctrine as the
Milo-Mac contract test).

When this fails: either the backend gained a satellite call milo-client does not
serve (add the route there), or milo-client dropped/renamed a route the backend
still calls (restore it, or update the caller). Do not add a compatibility shim.
"""
import ast
import re
from pathlib import Path
from typing import NamedTuple

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = REPO_ROOT / "backend"
CLIENT_ROUTES_DIR = REPO_ROOT / "milo-client" / "app" / "routes"

_HTTP_METHODS = {"GET", "PUT", "POST", "DELETE", "PATCH"}
_PARAM_SEGMENT = re.compile(r"\{[^}]*\}")


def _normalise(path: str) -> str:
    """Collapse every path parameter to a bare `{}` so the two sides compare.

    The backend writes `f"/equalizer/filter/{filter_id}"`, milo-client declares
    `/equalizer/filter/{filter_id}` — same template, but the names need not match
    and only the shape is part of the contract.
    """
    return _PARAM_SEGMENT.sub("{}", path)


def _backend_modules():
    return sorted(
        p for p in BACKEND_ROOT.rglob("*.py")
        if "__pycache__" not in p.parts and "tests" not in p.parts
    )


# --------------------------------------------------------------------------- #
# Side A: what the backend calls on a satellite.
# --------------------------------------------------------------------------- #

def _literal_values_by_param_name(tree):
    """Map parameter name → the string literals THIS module passes to it.

    Two call sites build their path from a variable (`f"/equalizer/{filter_name}"`
    in crossover.py, `f"/equalizer/{setting_type}"` in websocket.py). Resolving
    those needs the values that reach the parameter, and in both cases they are
    literals passed a frame or two up in the same module.

    Deliberately per-module, not repo-wide: parameter names repeat across
    unrelated code (`filter_name` also names CamillaDSP's internal
    "crossover_highpass"/"crossover_lowpass" filters), and pooling them globally
    invents satellite calls that no code makes.
    """
    params_of = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            params_of[node.name] = [a.arg for a in args.posonlyargs + args.args + args.kwonlyargs]

    values = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        fname = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
        declared = params_of.get(fname)
        if not declared:
            continue
        # `self` occupies slot 0 of a method's parameter list but is never
        # passed at a call site, so positional args start one slot later.
        offset = 1 if declared[0] in ("self", "cls") else 0
        for i, arg in enumerate(node.args):
            slot = i + offset
            if slot >= len(declared):
                continue
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                values.setdefault(declared[slot], set()).add(arg.value)
            elif isinstance(arg, ast.JoinedStr):
                values.setdefault(declared[slot], set()).add(_join(arg))
        for kw in node.keywords:
            if kw.arg in declared and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                values.setdefault(kw.arg, set()).add(kw.value.value)
    return values


def _join(node: ast.JoinedStr) -> str:
    """Render an f-string with every interpolation replaced by `{name}`."""
    out = []
    for part in node.values:
        if isinstance(part, ast.Constant):
            out.append(str(part.value))
        elif isinstance(part, ast.FormattedValue):
            inner = part.value
            name = inner.id if isinstance(inner, ast.Name) else (
                inner.attr if isinstance(inner, ast.Attribute) else "?"
            )
            out.append("{" + name + "}")
    return "".join(out)


def _path_candidates(node, param_values) -> set[str]:
    """Every concrete path a `path` argument can take at runtime."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if not isinstance(node, ast.JoinedStr):
        return set()
    return _resolve_template(_join(node), param_values)


def _resolve_template(template: str, param_values) -> set[str]:
    """`template` with each `{name}` that names a parameter given literals in
    this module replaced by each of them; any other stays a template."""
    names = re.findall(r"\{([^}]*)\}", template)
    # A single interpolation of a value that is itself a path parameter
    # (`{filter_id}`) stays a template; one carrying a *segment* resolves.
    resolved = {template}
    for name in names:
        literals = param_values.get(name)
        if not literals:
            continue
        resolved = {
            candidate.replace("{" + name + "}", literal)
            for candidate in resolved
            for literal in literals
        }
    return resolved


def _port_markers(tree) -> set[str]:
    """Every f-string spelling of CLIENT_API_PORT this module can produce.

    `SatelliteUpdateService` binds the constant to `self.satellite_api_port` in
    __init__ and builds all six of its URLs from the attribute, so filtering on
    the imported name alone left `GET /status`, `POST /update`,
    `GET /update/status`, `POST /app/update`, `POST /camilladsp/update` and
    `GET /camilladsp/update/status` invisible to this contract — renaming any of
    them in milo-client kept the whole file green. Derived from the assignment
    rather than restated here, so a rename of the attribute follows the code.
    """
    markers = {"{CLIENT_API_PORT}"}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Assign) and isinstance(node.value, ast.Name)):
            continue
        if node.value.id != "CLIENT_API_PORT":
            continue
        for target in node.targets:
            name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", None)
            if name:
                markers.add("{" + name + "}")
    return markers


def _dict_bindings(tree) -> dict:
    """name → the dict literal it is bound to, module-wide; None when ambiguous.

    Two call sites hand the body over a local (`payload = {...}` in crossover.py
    and routing.py) rather than inline. A name bound to two different literals in
    one module resolves to None: an unknown body must not read as an empty one.
    """
    bindings = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Dict):
            continue
        for target in node.targets:
            if not isinstance(target, ast.Name):
                continue
            if target.id in bindings and bindings[target.id] is not node.value:
                bindings[target.id] = None
            else:
                bindings.setdefault(target.id, node.value)
    return bindings


def _literal_dict_keys(node, bindings):
    """Key names of a body written as a dict literal, inline or via a local.

    None when the literal cannot be enumerated — a `**spread`, a computed key, an
    unresolved name, or a body assembled by a `to_dict()`. Those are the bodies
    `_bodies_the_backend_sends()` drives instead; claiming an empty key set for
    them would silently cover nothing.
    """
    if isinstance(node, ast.Name):
        node = bindings.get(node.id)
    if not isinstance(node, ast.Dict):
        return None
    if not all(isinstance(k, ast.Constant) and isinstance(k.value, str) for k in node.keys):
        return None
    return frozenset(k.value for k in node.keys)


def _raw_aiohttp_calls(tree, markers, bindings, param_values):
    """(method, path, body keys) for `session.<verb>(f"http://…:{PORT}/x")` calls.

    A few callers bypass the proxy service and build the URL inline, either
    passing the f-string straight to the verb or binding it to a local first.
    Both forms are resolved here, and a path segment interpolated into the
    URL resolves through the literals this module passes to it (`/{route}`,
    which the satellite update service is called with per program); the
    generic transport in client_proxy.py, whose suffix is a bare `{path}`
    placeholder, is skipped — its concrete paths come from the
    request()/try_request() call sites instead.

    The third slot is the key set of a `json=` body written as a dict literal, or
    None when there is no body or it cannot be enumerated.
    """
    calls = set()
    for scope in ast.walk(tree):
        if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        bound = _url_locals(scope)
        for node in ast.walk(scope):
            endpoint = _satellite_endpoint(node, bound, markers, param_values)
            if endpoint is None:
                continue
            verb, paths = endpoint
            body = next((kw.value for kw in node.keywords if kw.arg == "json"), None)
            keys = _literal_dict_keys(body, bindings) if body is not None else None
            for candidate in paths:
                calls.add((verb, candidate, keys))
    return calls


def _url_locals(scope) -> dict[str, str]:
    """name → the f-string it is bound to in `scope`, rendered by `_join`."""
    return {
        target.id: _join(node.value)
        for node in ast.walk(scope)
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.JoinedStr)
        for target in node.targets
        if isinstance(target, ast.Name)
    }


def _satellite_endpoint(node, bound, markers, param_values):
    """(verb, normalized paths) when `node` is `session.<verb>(url)` on a satellite, else None.

    The URL is the f-string itself or a local bound to one (`bound`); it names a
    satellite when it carries one of the CLIENT_API_PORT `markers`. Its suffix
    resolves through the literals this module passes to the parameters it
    interpolates (`/{route}` becomes `/update` and `/camilladsp/update`). A
    suffix that is a bare `{path}` is the generic transport in client_proxy.py,
    not a concrete endpoint, and reads as None: its paths come from the
    request()/try_request() call sites. Both sides of the contract read a call
    through this one function, so what one resolves the other does.
    """
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return None
    verb = node.func.attr.upper()
    if verb not in _HTTP_METHODS or not node.args:
        return None
    arg = node.args[0]
    url = (
        _join(arg) if isinstance(arg, ast.JoinedStr)
        else bound.get(arg.id, "") if isinstance(arg, ast.Name)
        else ""
    )
    marker = next((m for m in markers if m in url), None)
    if marker is None:
        return None
    suffix = url.split(marker, 1)[1]
    if re.fullmatch(r"\{[^}]*\}", suffix):
        return None
    return verb, {_normalise(c) for c in _resolve_template(suffix, param_values)}


def _proxy_calls(tree, param_values, bindings):
    """(method, path, body keys) for every EqualizerClientProxyService call."""
    calls = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if not (isinstance(fn, ast.Attribute) and fn.attr in ("request", "try_request")):
            continue
        # proxy signature: (hostname, method, path, body=None, ...)
        if len(node.args) < 3:
            continue
        method_node = node.args[1]
        if not (isinstance(method_node, ast.Constant) and method_node.value in _HTTP_METHODS):
            continue
        body = node.args[3] if len(node.args) > 3 else next(
            (kw.value for kw in node.keywords if kw.arg == "body"), None
        )
        keys = _literal_dict_keys(body, bindings) if body is not None else None
        for candidate in _path_candidates(node.args[2], param_values):
            calls.add((method_node.value, _normalise(candidate), keys))
    return calls


def _satellite_surface():
    """(method, path, literal body keys) for every satellite call in backend/."""
    records = set()
    for path in _backend_modules():
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError as exc:  # pragma: no cover - a broken tree is a real failure
            pytest.fail(f"cannot parse {path}: {exc}")
        bindings = _dict_bindings(tree)
        param_values = _literal_values_by_param_name(tree)
        records |= _proxy_calls(tree, param_values, bindings)
        records |= _raw_aiohttp_calls(tree, _port_markers(tree), bindings, param_values)
    return records


# --------------------------------------------------------------------------- #
# Side B: what milo-client serves.
# --------------------------------------------------------------------------- #

def _satellite_routes():
    """(method, normalised path) for every route milo-client declares."""
    routes = set()
    for path in sorted(CLIENT_ROUTES_DIR.glob("*.py")):
        source = path.read_text()
        prefix_match = re.search(r'APIRouter\((?:[^)]*?)prefix\s*=\s*"([^"]*)"', source, re.S)
        prefix = prefix_match.group(1) if prefix_match else ""
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                if dec.func.attr.upper() not in _HTTP_METHODS or not dec.args:
                    continue
                arg = dec.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    routes.add((dec.func.attr.upper(), _normalise(prefix + arg.value)))
    return routes


_SURFACE = _satellite_surface()
_ROUTES = _satellite_routes()
_CALLS = {(method, path) for method, path, _ in _SURFACE}

# Bodies written as a dict literal at the call site — the half
# `_bodies_the_backend_sends()` cannot drive, because their producers are nested
# closures or route handlers rather than a service method. Merged per endpoint:
# two call sites push `/snapclient/config` and only their union is the contract.
_LITERAL_BODIES: dict[tuple[str, str], set[str]] = {}
for _method, _path, _keys in _SURFACE:
    if _keys:
        _LITERAL_BODIES.setdefault((_method, _path), set()).update(_keys)


def test_extractors_are_not_vacuous():
    """A broken parse must fail here, not silently make the contract test pass."""
    assert CLIENT_ROUTES_DIR.is_dir(), f"milo-client routes missing at {CLIENT_ROUTES_DIR}"
    assert len(_ROUTES) >= 20, f"milo-client route extraction looks broken: {sorted(_ROUTES)}"
    assert len(_CALLS) >= 10, f"backend satellite-call extraction looks broken: {sorted(_CALLS)}"
    # The dynamic call sites must have resolved; an unresolved `{name}` segment
    # means _literal_values_by_param_name stopped finding the literals.
    unresolved = {c for c in _CALLS if "{}" in c[1] and c[1].count("{}") > 1}
    assert not unresolved, f"unresolved dynamic satellite paths: {sorted(unresolved)}"


def test_the_update_surface_is_visible_to_the_extractor():
    """The six update endpoints reach the satellite over a second port spelling.

    `SatelliteUpdateService` builds its URLs from `self.satellite_api_port`, not
    from the imported constant, and the extractor used to filter on the literal
    name — so this whole surface was outside the contract. Renaming
    `GET /update/status` in milo-client left all 28 tests green while
    `satellite.py` still called the old path.

    When this fails, the extractor stopped resolving that module (a renamed
    attribute, a URL built another way), not necessarily the routes themselves.
    """
    update_surface = {
        ("GET", "/status"),
        ("POST", "/update"),
        ("GET", "/update/status"),
        ("POST", "/app/update"),
        ("POST", "/camilladsp/update"),
        ("GET", "/camilladsp/update/status"),
    }
    assert update_surface <= _CALLS, (
        f"the satellite update surface fell out of the extractor: "
        f"{sorted(update_surface - _CALLS)}"
    )


@pytest.mark.parametrize("method,path", sorted(_CALLS))
def test_every_satellite_call_is_served_by_milo_client(method, path):
    """The backend must not call a satellite endpoint milo-client does not serve."""
    assert (method, path) in _ROUTES, (
        f"backend calls {method} {path} on a satellite, but milo-client/app/routes/ "
        f"does not serve it. Served: {sorted(p for m, p in _ROUTES if m == method)}"
    )


# --------------------------------------------------------------------------- #
# Payload keys: serving the route is not the same as reading the body.
#
# The route check above passes even when the satellite ignores half of what the
# backend sends — Pydantic drops unknown keys silently, and a handler that reads
# a `List[dict]` reads whichever keys it happens to name. That is how the server
# came to push `filter_type` at a batch endpoint that only ever applied
# id/gain/freq/q: no error, no log, just a band whose type never changed on the
# satellite while the server's record said it had.
# --------------------------------------------------------------------------- #

CLIENT_APP_DIR = REPO_ROOT / "milo-client" / "app"


def _client_model_fields() -> dict[str, set[str]]:
    """Field names of every Pydantic model milo-client declares.

    `models.py` is not the only home: `AudioUpdate` sits in `routes/hardware.py`
    beside its handler, and reading models.py alone resolved that route to an
    empty field set — which reads as "accepts nothing" and covers nothing.
    """
    fields = {}
    for path in [CLIENT_APP_DIR / "models.py", *sorted(CLIENT_ROUTES_DIR.glob("*.py"))]:
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.ClassDef):
                continue
            fields[node.name] = {
                stmt.target.id
                for stmt in node.body
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)
            }
    return fields


def _dict_keys_read_in(fn) -> set[str]:
    """Keys `fn` reads from an item of a list it was handed: `f["g"]`, `f.get("g")`, `"g" in f`.

    Only on the name a `for` or a comprehension binds while iterating one of
    `fn`'s parameters, inside that loop, and only a subscript in Load: the batch
    handler also writes `params["type"]` and reads `params.get("type")` on the
    CamillaDSP config it edits, and neither is a key the item supplies. A loop
    spelled any other way (`enumerate`, a local alias) yields nothing, which the
    non-vacuity test reports rather than letting the contract pass on an empty set.
    """
    args = fn.args
    params = {a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]}

    def over_param(loop) -> bool:
        return (isinstance(loop.target, ast.Name)
                and isinstance(loop.iter, ast.Name) and loop.iter.id in params)

    scopes = []
    for node in ast.walk(fn):
        if isinstance(node, (ast.For, ast.AsyncFor)) and over_param(node):
            scopes.append((node.target.id, node.body))
        elif isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            scopes.extend((gen.target.id, [node]) for gen in node.generators if over_param(gen))

    keys = set()
    for item, body in scopes:
        def on_item(expr) -> bool:
            return isinstance(expr, ast.Name) and expr.id == item

        for sub in (n for stmt in body for n in ast.walk(stmt)):
            if (isinstance(sub, ast.Subscript) and isinstance(sub.ctx, ast.Load)
                    and on_item(sub.value) and isinstance(sub.slice, ast.Constant)):
                if isinstance(sub.slice.value, str):
                    keys.add(sub.slice.value)
            elif (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                  and sub.func.attr == "get" and on_item(sub.func.value) and sub.args
                  and isinstance(sub.args[0], ast.Constant)
                  and isinstance(sub.args[0].value, str)):
                keys.add(sub.args[0].value)
            elif isinstance(sub, ast.Compare) and isinstance(sub.left, ast.Constant):
                if isinstance(sub.left.value, str) and any(
                    isinstance(op, (ast.In, ast.NotIn)) and on_item(right)
                    for op, right in zip(sub.ops, sub.comparators)
                ):
                    keys.add(sub.left.value)
    return keys


def _client_service_functions() -> dict[str, ast.AST]:
    """Every function milo-client's services define, by name."""
    functions = {}
    for path in sorted((CLIENT_APP_DIR / "services").glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions[node.name] = node
    return functions


def _client_body_fields_by_route() -> dict[tuple[str, str], tuple[set[str], set[str]]]:
    """(method, path) → (top-level body keys, keys read inside a `List[dict]`).

    The first set comes from the handler's Pydantic model. The second is for
    fields Pydantic cannot describe: it follows the handler into the service
    functions it calls and collects the keys those read by name — per handler,
    not service-wide, so a key some *other* endpoint happens to read does not
    count as accepted here.
    """
    models = _client_model_fields()
    services = _client_service_functions()
    by_route = {}
    for path in sorted(CLIENT_ROUTES_DIR.glob("*.py")):
        source = path.read_text()
        prefix_match = re.search(r'APIRouter\((?:[^)]*?)prefix\s*=\s*"([^"]*)"', source, re.S)
        prefix = prefix_match.group(1) if prefix_match else ""
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            fields = set()
            for arg in node.args.args:
                name = getattr(arg.annotation, "id", None)
                if name in models:
                    fields |= models[name]

            inner = set()
            for call in ast.walk(node):
                if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute):
                    target = services.get(call.func.attr)
                    if target is not None:
                        inner |= _dict_keys_read_in(target)

            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                if dec.func.attr.upper() not in _HTTP_METHODS or not dec.args:
                    continue
                route = dec.args[0]
                if isinstance(route, ast.Constant) and isinstance(route.value, str):
                    key = (dec.func.attr.upper(), _normalise(prefix + route.value))
                    by_route[key] = (fields, inner)
    return by_route


def _bodies_the_backend_sends() -> dict[tuple[str, str], list[dict]]:
    """(method, path) → every real body sent there, by driving the producers.

    Driven rather than parsed: the payloads are assembled from dataclass
    `to_dict()`s and comprehensions that no AST walk resolves faithfully, so
    running the producers is both simpler and truer than re-deriving what they
    would send. The whole record is `EqualizerClientProxyService.apply_record`'s;
    a targeted EQ body is built by `MultiroomEqualizerService` and passed on by
    `EqualizerRouter` (which adds `reference_level` to loudness, and builds the
    volume and mute bodies itself), so both run here — a body typed into this
    test would check the test, not what reaches a satellite.

    A list, not one body: two producers write to /equalizer/mono (the record
    push and the targeted setter) and keeping only the last would leave the
    other unchecked.
    """
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from backend.core.equalizer.client_proxy import EqualizerClientProxyService
    from backend.core.equalizer.multiroom_service import MultiroomEqualizerService
    from backend.core.multiroom.equalizer_router import EqualizerRouter
    from backend.core.multiroom.models import (
        EqFilter, EqualizerSettings, FilterType,
    )

    sent = {}

    async def capture(hostname, method, path, body=None, **_):
        if body is not None:
            sent.setdefault((method, _normalise(path)), []).append(body)
        return {"status": "success"}

    record = EqualizerSettings(
        filters=[EqFilter(id="eq_band_00", frequency=100, gain=1.0, q=1.41,
                          filter_type=FilterType.PEAKING, enabled=True)],
    )

    proxy = EqualizerClientProxyService()
    proxy.request = AsyncMock(side_effect=capture)

    client = Mock(is_local=False, online=True, ip="192.168.1.100", volume_control=True,
                  eq_independent=False)
    # `is_local_client` must answer False: a bare Mock is truthy, which makes
    # the service treat the satellite as this unit and drop `headroom_db`.
    registry = Mock(
        get_client=Mock(return_value=client),
        is_local_client=Mock(return_value=False),
        get_client_equalizer=Mock(return_value=record),
        set_clients_equalizer=AsyncMock(),
    )
    router = EqualizerRouter(registry, Mock(), proxy)

    async def drive():
        # Built here so its locks and task set belong to this loop.
        service = MultiroomEqualizerService(
            client_registry_service=registry, proxy_service=proxy, equalizer_router=router,
        )
        await proxy.apply_record("192.168.1.100", record)
        await router.set_volume("mac", -20.0)
        await router.set_mute("mac", True)
        await service.update_filter("client", "mac", "eq_band_00", gain=6.0)
        await service.update_compressor("client", "mac", enabled=True)
        await service.update_loudness("client", "mac", enabled=True)
        await service.update_mono("client", "mac", True)
        await service.cleanup()

    asyncio.run(drive())
    return sent


_SENT = _bodies_the_backend_sends()
_ACCEPTED = _client_body_fields_by_route()


def _match_route(method: str, path: str, table=None):
    """The milo-client entry for a path whose parameters are concrete at runtime.

    The captured path carries a real filter id (`/equalizer/filter/eq_band_00`)
    where milo-client declares a template (`/equalizer/filter/{}`), so match
    segment by segment with `{}` standing for any one segment. `table` selects
    which side is being looked up: accepted body fields, or returned keys.
    """
    table = _ACCEPTED if table is None else table
    if (method, path) in table:
        return table[(method, path)]
    segments = path.strip("/").split("/")
    for (route_method, template), fields in table.items():
        if route_method != method:
            continue
        expected = template.strip("/").split("/")
        if len(expected) == len(segments) and all(
            e == "{}" or e == s for e, s in zip(expected, segments)
        ):
            return fields
    return None


def test_payload_extractors_are_not_vacuous():
    """A broken parse or a producer that sent nothing must fail here."""
    assert len(_SENT) >= 7, f"captured too few satellite bodies: {sorted(_SENT)}"
    assert sum(len(v) for v in _SENT.values()) >= 8, "a producer sent nothing"
    assert len(_ACCEPTED) >= 10, f"milo-client body-field extraction looks broken: {_ACCEPTED}"
    assert any(fields for fields, _ in _ACCEPTED.values()), "no model fields resolved"
    # The nested case is the one the route check cannot see — if it stops being
    # captured, or its handler stops resolving, the check below covers nothing.
    assert ("PUT", "/equalizer/filters") in _SENT
    assert _ACCEPTED[("PUT", "/equalizer/filters")][1], "batch handler's key reads not resolved"
    # A band edit carries the whole curve's headroom; a body without it was not
    # assembled by the service that sends it to a satellite.
    assert "headroom_db" in _SENT.get(("PUT", "/equalizer/filter/eq_band_00"), [{}])[0], (
        "the band body was not built by MultiroomEqualizerService.update_filter"
    )
    # The record push writes these too, so the path alone would not show that
    # the targeted setter reached the satellite.
    for path in ("/equalizer/compressor", "/equalizer/loudness", "/equalizer/mono"):
        assert len(_SENT.get(("PUT", path), [])) == 2, f"targeted {path} body not captured"


def test_the_inner_key_walk_ignores_keys_the_handler_writes():
    """A band key renamed to CamillaDSP's own spelling must fail the contract.

    The batch handler writes `params["type"]` and reads `params.get("type")` on
    the CamillaDSP config it edits, so a walk that counts every key in the
    function accepts a band sent as `type` — which the satellite never reads,
    leaving a Lowshelf band Peaking after every resync with `applied: 1`.
    """
    inner = _ACCEPTED[("PUT", "/equalizer/filters")][1]
    band = dict(_SENT[("PUT", "/equalizer/filters")][0]["filters"][0])
    assert "filter_type" in band, f"the band body no longer carries filter_type: {sorted(band)}"
    band["type"] = band.pop("filter_type")
    assert "type" in set(band) - inner
    assert "parameters" not in inner and "filters" not in inner


@pytest.mark.parametrize("method,path", sorted(_SENT))
def test_every_key_the_backend_sends_is_read_by_milo_client(method, path):
    """A key the satellite drops is a command that silently did nothing."""
    matched = _match_route(method, path)
    assert matched is not None, f"no milo-client handler found for {method} {path}"
    accepted, inner_keys = matched

    for body in _SENT[(method, path)]:
        unread = set(body) - accepted
        assert not unread, (
            f"backend sends {sorted(unread)} to {method} {path}, but milo-client's "
            f"handler only accepts {sorted(accepted)} — Pydantic drops the rest silently"
        )

        for key, value in body.items():
            if not (isinstance(value, list) and value and isinstance(value[0], dict)):
                continue
            # A `List[dict]` field: Pydantic validates nothing inside, so the
            # contract for the inner keys is what this handler reads by name.
            for item in value:
                unread_inner = set(item) - inner_keys
                assert not unread_inner, (
                    f"backend sends {sorted(unread_inner)} inside `{key}` of {method} "
                    f"{path}, but milo-client's handler never reads those keys — they "
                    f"are dropped silently. It reads {sorted(inner_keys)}"
                )


def test_literal_body_extractor_is_not_vacuous():
    """The four bodies no producer can drive must still be captured here."""
    assert len(_LITERAL_BODIES) >= 8, f"literal-body extraction looks broken: {_LITERAL_BODIES}"
    # These four have no drivable producer — a nested closure in routing.py, a
    # private push in websocket.py, and two route handlers in api/multiroom.py —
    # so if the literal walk stops resolving them, nothing else covers them.
    for endpoint in (
        ("PUT", "/snapclient/config"),
        ("PUT", "/equalizer/crossover"),
        ("PUT", "/equalizer/lowpass"),
        ("PUT", "/api/hardware/audio"),
    ):
        assert _LITERAL_BODIES.get(endpoint), f"no literal body captured for {endpoint}"


@pytest.mark.parametrize("method,path", sorted(_LITERAL_BODIES))
def test_every_key_in_a_literal_body_is_read_by_milo_client(method, path):
    """Same rule as above, for the bodies written inline at the call site.

    `PUT /snapclient/config` is the one that already came apart once: the pair it
    carries is restated on both sides because a satellite tarball ships without
    `backend/`. A key renamed on either side is a buffer setting the satellite
    drops in silence, and only a second physical unit shows it.
    """
    matched = _match_route(method, path)
    assert matched is not None, f"no milo-client handler found for {method} {path}"
    accepted, _ = matched

    unread = _LITERAL_BODIES[(method, path)] - accepted
    assert not unread, (
        f"backend sends {sorted(unread)} to {method} {path}, but milo-client's "
        f"handler only accepts {sorted(accepted)} — Pydantic drops the rest silently"
    )


# --------------------------------------------------------------------------- #
# The one body that does not cross as JSON.
#
# `POST /app/update` ships the client tarball as multipart/form-data, so neither
# extractor above sees it: there is no `json=` dict and no Pydantic model. The
# endpoint was covered by the route check alone, which passes while the two
# sides disagree on every field name in it. A rename fails loudly here rather
# than as a 422 the server reports as "Satellite rejected update: HTTP 422" —
# on a second physical unit, after the push that carried it.
# --------------------------------------------------------------------------- #

_FORM_PARAM_FACTORIES = {"File", "Form"}


def _multipart_calls(tree, markers) -> dict[tuple[str, str], set[str]]:
    """(method, path) → the form-field names a multipart call puts on the wire.

    Per function scope: the fields a `FormData()` local collects through
    `add_field("name", …)`, attributed to the satellite endpoint that same scope
    hands it to as `data=`.
    """
    calls = {}
    for scope in ast.walk(tree):
        if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue

        forms: dict[str, set[str]] = {}
        for node in ast.walk(scope):
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and isinstance(node.value, ast.Call)
                    and getattr(node.value.func, "attr", getattr(node.value.func, "id", None))
                    == "FormData"):
                forms[node.targets[0].id] = set()
        for node in ast.walk(scope):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr != "add_field" or not isinstance(node.func.value, ast.Name):
                continue
            if node.func.value.id not in forms or not node.args:
                continue
            if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                forms[node.func.value.id].add(node.args[0].value)
        if not forms:
            continue

        bound = {
            target.id: _join(node.value)
            for node in ast.walk(scope)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.JoinedStr)
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        for node in ast.walk(scope):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            verb = node.func.attr.upper()
            if verb not in _HTTP_METHODS or not node.args:
                continue
            data = next((kw.value for kw in node.keywords if kw.arg == "data"), None)
            if not (isinstance(data, ast.Name) and data.id in forms):
                continue
            arg = node.args[0]
            url = (
                _join(arg) if isinstance(arg, ast.JoinedStr)
                else bound.get(arg.id, "") if isinstance(arg, ast.Name)
                else ""
            )
            marker = next((m for m in markers if m in url), None)
            if marker is None:
                continue
            suffix = _normalise(url.split(marker, 1)[1])
            calls.setdefault((verb, suffix), set()).update(forms[data.id])
    return calls


def _multipart_surface() -> dict[tuple[str, str], set[str]]:
    surface = {}
    for path in _backend_modules():
        tree = ast.parse(path.read_text())
        for endpoint, fields in _multipart_calls(tree, _port_markers(tree)).items():
            surface.setdefault(endpoint, set()).update(fields)
    return surface


class _FormFields(NamedTuple):
    declared: set[str]
    required: set[str]


def _is_required_form_param(default: ast.Call) -> bool:
    """`Form(...)`, `Form()` and `Form(default=...)` are required; `Form(None)` is not."""
    if default.args:
        first = default.args[0]
        return isinstance(first, ast.Constant) and first.value is Ellipsis
    keywords = {kw.arg: kw.value for kw in default.keywords}
    if "default_factory" in keywords:
        return False
    given = keywords.get("default")
    return given is None or (isinstance(given, ast.Constant) and given.value is Ellipsis)


def _client_form_fields_by_route() -> dict[tuple[str, str], _FormFields]:
    """(method, path) → the form parameters milo-client's handler declares, and the required ones.

    A `File(...)` / `Form(...)` default is what makes a parameter part of the
    multipart body rather than a query argument. Only a default with no value
    makes it required — a required field the server does not send is a 422, and
    so is one it renames; `Form(None)` or `Form("")` is simply left at its
    default. Read from parameter defaults only, so a form parameter spelled any
    other way fails `test_every_milo_client_form_parameter_is_read_from_its_default`.
    """
    by_route = {}
    for path in sorted(CLIENT_ROUTES_DIR.glob("*.py")):
        source = path.read_text()
        prefix_match = re.search(r'APIRouter\((?:[^)]*?)prefix\s*=\s*"([^"]*)"', source, re.S)
        prefix = prefix_match.group(1) if prefix_match else ""
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            args = node.args
            pairs = list(zip(args.args[len(args.args) - len(args.defaults):], args.defaults))
            pairs += [
                (arg, default)
                for arg, default in zip(args.kwonlyargs, args.kw_defaults)
                if default is not None
            ]
            form_params = {
                arg.arg: default for arg, default in pairs
                if isinstance(default, ast.Call)
                and getattr(default.func, "id", None) in _FORM_PARAM_FACTORIES
            }
            if not form_params:
                continue
            fields = _FormFields(
                declared=set(form_params),
                required={
                    name for name, default in form_params.items()
                    if _is_required_form_param(default)
                },
            )
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                if dec.func.attr.upper() not in _HTTP_METHODS or not dec.args:
                    continue
                route = dec.args[0]
                if isinstance(route, ast.Constant) and isinstance(route.value, str):
                    by_route[(dec.func.attr.upper(), _normalise(prefix + route.value))] = fields
    return by_route


_MULTIPART_SENT = _multipart_surface()
_MULTIPART_ACCEPTED = _client_form_fields_by_route()


def test_multipart_extractors_are_not_vacuous():
    """Either half going quiet must fail here, not shrink the check to nothing."""
    endpoint = ("POST", "/app/update")
    assert _MULTIPART_SENT.get(endpoint), (
        "the client-app push's form fields were not captured — the backend stopped "
        f"building a FormData for a satellite endpoint, or the walk broke: {_MULTIPART_SENT}"
    )
    declared, required = _MULTIPART_ACCEPTED.get(endpoint, _FormFields(set(), set()))
    assert declared, (
        "milo-client's app-update handler declares no File()/Form() parameter — "
        f"either it stopped taking a multipart body, or the walk broke: {_MULTIPART_ACCEPTED}"
    )
    assert required, (
        "milo-client's app-update handler requires no File()/Form() parameter — "
        f"either every field became optional, or the required-field read broke: {_MULTIPART_ACCEPTED}"
    )


def test_every_milo_client_form_parameter_is_read_from_its_default():
    """A form parameter the extractor cannot see is a required field no check covers.

    FastAPI also takes a body part from `Annotated[str, Form()]` and from a bare
    `UploadFile` annotation; both would vanish from the declared and required
    sets, and every multipart check above would pass on a handler answering 422.
    """
    unread = []
    for path in sorted(CLIENT_ROUTES_DIR.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            args = node.args
            defaults = dict(zip(
                [a.arg for a in args.args[len(args.args) - len(args.defaults):]], args.defaults,
            ))
            defaults.update(
                (a.arg, d) for a, d in zip(args.kwonlyargs, args.kw_defaults) if d is not None
            )
            for arg in args.args + args.kwonlyargs:
                default = defaults.get(arg.arg)
                if (
                    isinstance(default, ast.Call)
                    and getattr(default.func, "id", None) in _FORM_PARAM_FACTORIES
                ) or arg.annotation is None:
                    continue
                names = {
                    n.id if isinstance(n, ast.Name) else n.attr
                    for n in ast.walk(arg.annotation)
                    if isinstance(n, (ast.Name, ast.Attribute))
                }
                if "UploadFile" in names or ("Annotated" in names and names & _FORM_PARAM_FACTORIES):
                    unread.append(f"{path.name}:{node.name}({arg.arg})")
    assert not unread, (
        f"milo-client declares form parameters outside a File()/Form() default: {unread} — "
        "write them as `name: T = Form(...)`, or teach _client_form_fields_by_route the new shape"
    )


@pytest.mark.parametrize("method,path", sorted(_MULTIPART_SENT))
def test_every_form_field_the_backend_sends_is_declared_by_milo_client(method, path):
    """A form field the handler does not declare is ignored in silence: a field that did nothing."""
    accepted = _MULTIPART_ACCEPTED.get((method, path))
    assert accepted is not None, f"no milo-client multipart handler found for {method} {path}"
    declared = accepted.declared

    unread = _MULTIPART_SENT[(method, path)] - declared
    assert not unread, (
        f"backend sends the form field(s) {sorted(unread)} to {method} {path}, but "
        f"milo-client's handler declares {sorted(declared)} — FastAPI drops the "
        "undeclared part and answers 200, so whatever it carried never reaches the satellite"
    )


@pytest.mark.parametrize("method,path", sorted(_MULTIPART_ACCEPTED))
def test_every_form_field_milo_client_requires_is_sent_by_the_backend(method, path):
    """A required form field the server does not send is a 422 on every satellite."""
    required = _MULTIPART_ACCEPTED[(method, path)].required
    sent = _MULTIPART_SENT.get((method, path))
    assert sent is not None, (
        f"milo-client's {method} {path} handler takes a multipart body, but no backend "
        "FormData call to it was found — the server stopped calling it, or calls it in "
        "a shape _multipart_calls cannot read"
    )

    missing = required - sent
    assert not missing, (
        f"milo-client's {method} {path} handler requires the form field(s) "
        f"{sorted(missing)}, but the backend sends {sorted(sent)} — the handler "
        "answers 422 \"Field required\" to every server that does not send them"
    )


# --------------------------------------------------------------------------- #
# The one surface where the two halves are NEVER the same commit.
#
# Everything else in this file rests on "both sides ship in one commit", and for
# every other endpoint that is true. `POST /app/update` is the exception, and it
# is structural rather than incidental: this endpoint exists to *carry* the new
# commit, so the server pushing it is by construction ahead of the satellite
# whose handler receives it. A satellite is always one release behind at the
# moment it is spoken to.
#
# So the two checks above pass on a rename applied to both sides at once — which
# is exactly the change that strands every satellite in the field. Measured:
# renaming `version`/`release` to `payload`/`version` in one commit left this
# file green, and both units answered
#   HTTP 422 {"loc": ["body", "release"], "msg": "Field required"}
# to a server that had just updated itself. Nothing else could have caught it —
# no version negotiation exists, and by doctrine none should.
#
# Hence: these names are frozen, and the rule is append-only. *Sending* a new
# field is safe, because FastAPI binds multipart parts by name and ignores the
# ones no parameter declares — a satellite one release behind simply does not
# see it. A new *required* field on the handler is never safe: retracting the
# release that added it offers every server the one before, which does not send
# it. It is declared optional, and joins the frozen set only once no published
# release that omits it can be offered again.
# Renaming or removing one is a 422 on every unit, after the push that carried
# it, with no way back except a reflash.
#
# This restates the names on purpose, which the suite's own rules otherwise
# forbid. The justification is the sudoers one: here the names ARE the contract,
# with units that are not in this checkout.
#
# `server_secret`, the satellite's secret (milo-client/app/server_secret.py), is
# frozen the same way, and it is the one field that breaks the append-only rule,
# on purpose: optional on the form, so it never answers 422, it is refused with
# 403 when absent — by the owner's decision a push without the secret is refused
# whoever sends it, a retracted release's server included. Renamed, it strands
# every satellite that pinned a secret, with a 403 rather than a 422. So does a
# change to the secret itself: the satellite compares what it pinned, so the
# derivation is frozen by a known answer, and the header the relays carry and
# the hand-over the relays probe with are frozen beside it. Added by
# `SatelliteSecret.sign` rather than written in the form, so the extractor below
# does not see the field; tests/architecture/test_satellite_secret.py holds the
# call that adds it.
# --------------------------------------------------------------------------- #

FROZEN_APP_UPDATE_FIELDS = {"tarball", "payload", "version"}

FROZEN_SECRET_FIELD = "server_secret"
FROZEN_SECRET_HEADER = "X-Milo-Server-Secret"
FROZEN_SECRET_HAND_OVER = ("PUT", "/api/system/server-secret")
# (key file, identity, the secret a satellite with that identity pinned). The
# identity is spelled in capitals on purpose: the derivation lowercases it.
FROZEN_SECRET_ANSWER = (
    bytes(range(32)).hex(),
    "D8:3A:DD:68:E7:E4",
    "1ecd946d96b927d97192158b25d761824c8ec742014ee4b8b567d0e0504555df",
)
SATELLITE_SECRET_MODULE = REPO_ROOT / "milo-client" / "app" / "server_secret.py"
# The satellite's state files. Each is written by the release that stops and
# read by the one that starts, one push apart.
FROZEN_SECRET_STATE = {
    "SECRET_FILE": "/var/lib/milo-client/server-secret",
    "CLEAN_STOP_FILE": "/var/lib/milo-client/clean-stop",
    "BOOT_FILE": "/var/lib/milo-client/started-boot",
}


def test_the_app_update_form_fields_are_frozen():
    """Renaming one strands every deployed satellite; adding one is free.

    The set the backend sends must stay a superset of what a satellite from any
    earlier release declares as required — and the only such set this checkout
    can name is the one written above.
    """
    sent = _MULTIPART_SENT.get(("POST", "/app/update"))
    assert sent, "the client-app push builds no form at all — see the vacuity check above"

    dropped = FROZEN_APP_UPDATE_FIELDS - sent
    assert not dropped, (
        f"the backend no longer sends {sorted(dropped)} to POST /app/update. Every "
        "satellite already in the field declares it as a required Form() parameter, "
        "so this push answers 422 on all of them — after the release that carried "
        "the change, which is the moment it can no longer be taken back. Add a "
        "field instead of renaming one; if the rename is truly wanted, it costs a "
        "reflash of every unit."
    )


def test_every_required_app_update_field_is_frozen():
    """A required field outside the frozen set is a 422 fleet-wide once a release is retracted.

    Retracting a release offers every unit the server before it, which never
    sends the new field. The frozen set is what every server a unit can be
    offered sends, so a required field has to be in it.
    """
    required = _MULTIPART_ACCEPTED.get(("POST", "/app/update"), _FormFields(set(), set())).required
    assert required, "the app-update handler requires nothing — see the vacuity check above"

    unfrozen = required - FROZEN_APP_UPDATE_FIELDS
    assert not unfrozen, (
        f"milo-client's POST /app/update handler requires {sorted(unfrozen)}, which "
        "FROZEN_APP_UPDATE_FIELDS does not hold. A server from an earlier release "
        "never sends it, so once this release is retracted the push answers 422 on "
        "every satellite that took it. Declare it optional (`Form(None)`); it joins "
        "the frozen set only once no release that omits it can be offered again."
    )


def _satellite_secret_constants() -> dict:
    """The module-level string constants of milo-client's server_secret.py, read as source.

    The one reader of that file: tests/architecture/test_satellite_secret.py
    imports it for the state files' places, so a new spelling of a constant is
    taught here once.
    """
    found = {}
    for node in ast.parse(SATELLITE_SECRET_MODULE.read_text()).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            value = node.value
            if isinstance(value, ast.Call) and value.args:  # re.compile("…"), Path("…")
                value = value.args[0]
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                found[node.targets[0].id] = value.value
    assert {"SECRET_FIELD", "SECRET_HEADER", "_SECRET_SHAPE"} <= set(found), (
        f"the satellite's secret constants were not found — the read broke: {sorted(found)}"
    )
    return found


def test_the_app_update_secret_field_is_frozen():
    """Renamed on both sides at once, every satellite still on the release before
    reads no secret in the push that would update it and answers 403 — for good,
    since that push is the only way its handler changes."""
    from backend.core.multiroom.satellite_http import SATELLITE_SECRET_FIELD

    satellite = _satellite_secret_constants()
    declared, required = _MULTIPART_ACCEPTED.get(("POST", "/app/update"), _FormFields(set(), set()))

    assert SATELLITE_SECRET_FIELD == satellite["SECRET_FIELD"] == FROZEN_SECRET_FIELD, (
        "the app push's secret field moved. Every satellite already in the field reads "
        f"{FROZEN_SECRET_FIELD!r} and refuses a push without it, so this release could "
        "never reach one of them; the rename costs a reflash of every unit"
    )
    assert FROZEN_SECRET_FIELD in declared - required, (
        f"POST /app/update no longer declares {FROZEN_SECRET_FIELD!r} as an optional Form() "
        f"parameter (declared {sorted(declared)}, required {sorted(required)})"
    )


def test_the_secret_header_and_hand_over_are_frozen():
    """The relays reach a satellite one push behind as well. With the header
    renamed, every reboot, SSH switch and password relay to it answers 403 until
    a push lands; with the hand-over moved, the relays' probe reads it as an app
    from before the secret, and a speaker that pinned another server is found
    out only after its trim was dropped and its card written."""
    from backend.core.multiroom.satellite_http import SATELLITE_SECRET_HEADER

    satellite = _satellite_secret_constants()

    assert SATELLITE_SECRET_HEADER == satellite["SECRET_HEADER"] == FROZEN_SECRET_HEADER
    assert FROZEN_SECRET_HAND_OVER in _CALLS, "the server no longer hands a satellite its secret there"
    assert FROZEN_SECRET_HAND_OVER in _ROUTES, "milo-client no longer takes its secret there"


def test_the_secret_state_files_are_frozen():
    """Both fail open. The pin renamed, the release a push lands reads none,
    and the next host to hand the satellite a secret is the server it pins.
    The trace of the last stop renamed, the start that follows the push reads
    no clean stop on a boot it never saw: every satellite follows the first
    server that hands it a secret for minutes, after every push."""
    satellite = _satellite_secret_constants()

    assert {name: satellite.get(name) for name in FROZEN_SECRET_STATE} == FROZEN_SECRET_STATE


async def test_the_secret_derivation_is_frozen(tmp_path):
    """Every satellite compares what it pinned. A derivation that moves — its
    label, its case rule, its hash, its encoding — is a secret no satellite
    pinned: every update push, relay and hand-over answers 403 on every unit,
    and only a reflash brings one back."""
    from backend.core.multiroom.satellite_http import SATELLITE_SECRET_HEADER, SatelliteSecret

    key, identity, pinned = FROZEN_SECRET_ANSWER
    key_file = tmp_path / "satellite-key"
    key_file.write_text(f"{key}\n")

    headers = await SatelliteSecret(key_file=key_file).headers(identity)

    assert headers == {SATELLITE_SECRET_HEADER: pinned}
    assert re.fullmatch(_satellite_secret_constants()["_SECRET_SHAPE"], pinned), (
        "the satellite would refuse the secret's shape before comparing it"
    )


# --------------------------------------------------------------------------- #
# Side D: the answer, not just the question.
#
# The two checks above cover what the backend SENDS. Nothing covered what it
# READS back, and a key the satellite stops answering is no error on the server:
# `.get()` reads None. Renamed `started` on POST /update, an install the
# satellite began is reported `rejected` with the text "Update started: x -> y";
# renamed `update_in_progress` on GET /update/status, the wait reads the install
# as over at its first poll and reports `rolled_back` for one that lands; renamed
# `last_result`, the cause of a failure is lost. None of it reproduces without a
# second physical unit.
#
# Scope: the responses read off a raw aiohttp call — inline in its `async with`
# block, through a local the function reads after the block, or through
# `self._json_of(session.<verb>(url))`, which parses one answer for its caller.
# The proxy service returns parsed JSON to its caller, far from the URL that
# produced it, so a proxy response's keys cannot be attributed to an endpoint by
# reading the code — those stay uncovered here rather than covered vaguely.
# --------------------------------------------------------------------------- #

def _json_read_path(node, resolve, roots):
    """Dotted path of a read rooted at one satellite answer, else None.

    `roots` holds the ids of the `await` nodes that ARE that answer: `await
    <resp>.json()` and `await _satellite_reply(<resp>, …)` inside its `async
    with` block, or `await self._json_of(session.<verb>(url))`. A local is
    followed through `resolve`, which answers the path it holds where it is
    read. Resolves the three forms the backend uses, through any depth of
    chaining: the root itself, `.get("k")` (with or without a default) and
    `["k"]`. So `data.get("app", {}).get("payload")` reads as `app.payload`.
    """
    if isinstance(node, ast.Await):
        return "" if id(node) in roots else None
    if isinstance(node, ast.Name):
        return resolve(node) if isinstance(node.ctx, ast.Load) else None
    if isinstance(node, ast.Call):
        fn = node.func
        if (isinstance(fn, ast.Attribute) and fn.attr == "get" and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)):
            base = _json_read_path(fn.value, resolve, roots)
            return None if base is None else f"{base}.{node.args[0].value}".lstrip(".")
        return None
    if (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)):
        base = _json_read_path(node.value, resolve, roots)
        return None if base is None else f"{base}.{node.slice.value}".lstrip(".")
    return None


def _own_nodes(fn) -> list:
    """Every node of `fn` but those of the functions it defines.

    A router factory defines every handler inside itself, each with its own
    `resp` and its own `data`; walked as one function, they would read each
    other's answers.
    """
    out, stack = [], list(fn.body)
    while stack:
        node = stack.pop()
        out.append(node)
        stack.extend(
            child for child in ast.iter_child_nodes(node)
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        )
    return out


def _parses(node, resp_var) -> bool:
    """`await <resp_var>.json()`, or `await _satellite_reply(<resp_var>, …)` —
    the same JSON once the satellite's refusal has been told apart from it."""
    if not isinstance(node, ast.Await) or not isinstance(node.value, ast.Call):
        return False
    call = node.value
    if (isinstance(call.func, ast.Attribute) and call.func.attr == "json"
            and isinstance(call.func.value, ast.Name) and call.func.value.id == resp_var):
        return True
    return (isinstance(call.func, ast.Name) and call.func.id == "_satellite_reply"
            and bool(call.args) and isinstance(call.args[0], ast.Name)
            and call.args[0].id == resp_var)


def _json_of_request(node):
    """The `session.<verb>(url)` call of `await self._json_of(<it>)`, else None."""
    if not (isinstance(node, ast.Await) and isinstance(node.value, ast.Call)):
        return None
    call = node.value
    name = call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", None)
    return call.args[0] if name == "_json_of" and call.args else None


def _reads_in_function(nodes, roots) -> set[str]:
    """Every key one function reads off one answer (`roots`).

    A local holds the path of its LATEST assignment before the read, so
    `data = await response.json()` inside the block and `data.get("started")`
    after it are one read of `started`, and a local rebound to another answer,
    or to anything else, stops carrying the first. Position is where the
    assignment ends: the right-hand side of `data = data.get("x")` reads the
    `data` bound before it.
    """
    stores = {}
    plain = set()
    for node in nodes:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            plain.add(id(node.targets[0]))
            stores.setdefault(node.targets[0].id, []).append(
                ((node.end_lineno, node.end_col_offset), node.value)
            )
    for node in nodes:
        # Any other binding (a loop target, an unpacking, `as`) rebinds to
        # something that is not this answer.
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and id(node) not in plain:
            stores.setdefault(node.id, []).append(((node.end_lineno, node.end_col_offset), None))

    memo = {}

    def resolve(name_node):
        here = (name_node.lineno, name_node.col_offset)
        earlier = [s for s in stores.get(name_node.id, ()) if s[0] <= here]
        if not earlier:
            return None
        _, value = max(earlier, key=lambda s: s[0])
        if value is None:
            return None
        if id(value) not in memo:
            memo[id(value)] = _json_read_path(value, resolve, roots)
        return memo[id(value)]

    reads = set()
    for node in nodes:
        path = _json_read_path(node, resolve, roots)
        if path:
            reads.add(path)
    return reads


def _response_reads() -> dict[tuple[str, str], set[str]]:
    """(method, path) → the response keys the backend reads off that endpoint."""
    out = {}
    for module in _backend_modules():
        tree = ast.parse(module.read_text())
        markers = _port_markers(tree)
        param_values = _literal_values_by_param_name(tree)
        for scope in ast.walk(tree):
            if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            bound = _url_locals(scope)
            nodes = _own_nodes(scope)
            answers = []  # (endpoint, the ids of the awaits that are its JSON)
            for node in nodes:
                if isinstance(node, ast.AsyncWith):
                    for item in node.items:
                        endpoint = _satellite_endpoint(item.context_expr, bound, markers, param_values)
                        if endpoint is None or not isinstance(item.optional_vars, ast.Name):
                            continue
                        var = item.optional_vars.id
                        answers.append((endpoint, {id(n) for n in ast.walk(node) if _parses(n, var)}))
                request = _json_of_request(node)
                if request is not None:
                    endpoint = _satellite_endpoint(request, bound, markers, param_values)
                    if endpoint is not None:
                        answers.append((endpoint, {id(node)}))
            for (verb, paths), roots in answers:
                reads = _reads_in_function(nodes, roots)
                if reads:
                    for path in paths:
                        out.setdefault((verb, path), set()).update(reads)
    return out


def _flatten_returned(dict_node, prefix, keys, opaque) -> bool:
    """Dotted keys of a returned dict literal; False when it cannot be enumerated.

    A `**spread` or a computed key leaves the shape open, and a value that is not
    itself a literal (a name, a call) is recorded as opaque: the key exists, but
    nothing below it can be checked from the source.
    """
    for key, value in zip(dict_node.keys, dict_node.values):
        if not (isinstance(key, ast.Constant) and isinstance(key.value, str)):
            return False
        path = prefix + key.value
        keys.add(path)
        if isinstance(value, ast.Dict):
            if not _flatten_returned(value, path + ".", keys, opaque):
                return False
        else:
            opaque.add(path)
    return True


def _client_response_shapes() -> dict[tuple[str, str], tuple[set[str], set[str], bool]]:
    """(method, path) → (returned keys, opaque keys, enumerable).

    The union of every `return {...}` in the handler, deliberately: a handler
    may answer a key on one branch only, and the backend read it only after a
    key that names that branch. Per-branch would report a false mismatch, and
    which branch a read follows is not knowable from the source. So a key every
    branch dropped fails here; one a single branch dropped does not.
    """
    shapes = {}
    for path in sorted(CLIENT_ROUTES_DIR.glob("*.py")):
        source = path.read_text()
        prefix_match = re.search(r'APIRouter\((?:[^)]*?)prefix\s*=\s*"([^"]*)"', source, re.S)
        prefix = prefix_match.group(1) if prefix_match else ""
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            keys, opaque, enumerable = set(), set(), True
            for sub in ast.walk(node):
                if not (isinstance(sub, ast.Return) and sub.value is not None):
                    continue
                if isinstance(sub.value, ast.Dict):
                    enumerable &= _flatten_returned(sub.value, "", keys, opaque)
                else:
                    enumerable = False
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
                    continue
                if dec.func.attr.upper() not in _HTTP_METHODS or not dec.args:
                    continue
                route = dec.args[0]
                if isinstance(route, ast.Constant) and isinstance(route.value, str):
                    shapes[(dec.func.attr.upper(), _normalise(prefix + route.value))] = (
                        keys, opaque, enumerable
                    )
    return shapes


_RESPONSE_READS = _response_reads()
_RESPONSE_SHAPES = _client_response_shapes()

# `GET /api/hardware` returns hardware.json verbatim, so its shape is a file's,
# not the handler's, and no source read can enumerate it. Named here so a SECOND
# route going unenumerable — a handler rewritten to return a variable — surfaces
# as a failure instead of quietly leaving the check.
_UNENUMERABLE = {("GET", "/api/hardware")}
_CHECKED_RESPONSES = sorted(
    endpoint for endpoint in _RESPONSE_READS
    if (_match_route(*endpoint, table=_RESPONSE_SHAPES) or (None, None, False))[2]
)


# Every satellite answer the backend reads, and every key it reads there, as
# the walk above must find them. Named rather than counted, and per key rather
# than per endpoint: when a refactor moved the program updates' reads out of
# their `async with` block and behind `self._json_of`, the walk lost four
# endpoints and a `>= 5` floor stayed green on the six left; a set of endpoints
# alone would stay green the same way on an endpoint that lost `started` but
# kept `message`. A read the backend starts making is added here; one it stops
# making is removed here, in the commit that stops.
_EXPECTED_RESPONSE_READS = {
    ("GET", "/status"): {
        "app", "app.last_update", "app.payload", "app.started_at", "app.trial",
        "app.version", "camilladsp", "camilladsp.version", "snapclient",
        "snapclient.running", "snapclient.version", "system", "uptime",
    },
    ("GET", "/api/system/slots"): {"data"},
    ("GET", "/diagnostic"): {"hostname", "text", "unavailable"},
    ("GET", "/diagnostic/journal"): {"reads", "journal_readable"},
    ("GET", "/api/hardware"): {"audio", "audio.id", "audio.overlay", "running_audio"},
    ("POST", "/update"): {"started", "current_version", "message"},
    ("GET", "/update/status"): {
        "update_in_progress", "last_result", "last_result.error",
        "last_result.target_version",
    },
    ("POST", "/camilladsp/update"): {"started", "current_version", "message"},
    ("GET", "/camilladsp/update/status"): {
        "update_in_progress", "last_result", "last_result.error",
        "last_result.target_version",
    },
    ("PUT", "/api/system/server-secret"): {"data", "data.changed"},
    ("PUT", "/api/system/timezone"): {"data", "data.changed"},
    ("PUT", "/api/system/wifi"): {"data", "data.changed"},
}


def test_response_extractors_are_not_vacuous():
    """A read the walk stops resolving must fail here, not shrink the contract."""
    found = {endpoint: set(reads) for endpoint, reads in _RESPONSE_READS.items()}
    moved = {
        endpoint: {
            "no longer found": sorted(_EXPECTED_RESPONSE_READS.get(endpoint, set()) - reads),
            "newly found": sorted(reads - _EXPECTED_RESPONSE_READS.get(endpoint, set())),
        }
        for endpoint in sorted(set(found) | set(_EXPECTED_RESPONSE_READS))
        for reads in [found.get(endpoint, set())]
        if reads != _EXPECTED_RESPONSE_READS.get(endpoint, set())
    }
    assert not moved, (
        f"the satellite answers the backend is seen reading moved: {moved}. A lost "
        "key is an extractor that stopped following a read (a new call shape, a "
        "helper it does not know) — teach it, do not drop the entry; a new one is "
        "named in _EXPECTED_RESPONSE_READS"
    )
    # The nested form is the fragile one: every version the update path compares
    # is read two levels down (`app.version`, `snapclient.version`).
    nested = {k for reads in _RESPONSE_READS.values() for k in reads if "." in k}
    assert nested, "no nested response read resolved — _json_read_path stopped chaining"
    unenumerable = {
        endpoint for endpoint in _RESPONSE_READS
        if not (_match_route(*endpoint, table=_RESPONSE_SHAPES) or (None, None, False))[2]
    }
    assert unenumerable == _UNENUMERABLE, (
        f"the set of satellite responses this check cannot verify moved: {sorted(unenumerable)}"
    )


@pytest.mark.parametrize("method,path", _CHECKED_RESPONSES)
def test_every_response_key_the_backend_reads_is_returned_by_milo_client(method, path):
    """A key the satellite stopped answering is a KeyError reported as a timeout."""
    returned, opaque, _ = _match_route(method, path, table=_RESPONSE_SHAPES)

    for read in sorted(_RESPONSE_READS[(method, path)]):
        # A key whose value is not a literal on the satellite side ends the
        # chain: `current_version` holds whatever the service returned, so
        # nothing under it is knowable from the source.
        if any(read.startswith(o + ".") for o in opaque):
            continue
        assert read in returned, (
            f"backend reads `{read}` from the {method} {path} response, but "
            f"milo-client's handler never returns it. It returns {sorted(returned)}"
        )


# --------------------------------------------------------------------------- #
# Side C: a value both trees bound, and must bound identically.
# --------------------------------------------------------------------------- #

def _satellite_snapclient_bounds() -> dict:
    """field → (ge, le) as milo-client's SnapclientConfigUpdate declares them."""
    tree = ast.parse((CLIENT_APP_DIR / "models.py").read_text())
    bounds = {}
    for node in ast.walk(tree):
        if not (isinstance(node, ast.ClassDef) and node.name == "SnapclientConfigUpdate"):
            continue
        for stmt in node.body:
            if not (isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name)):
                continue
            call = stmt.value
            if not (isinstance(call, ast.Call) and getattr(call.func, "id", None) == "Field"):
                continue
            limits = {
                kw.arg: kw.value.value
                for kw in call.keywords
                if kw.arg in ("ge", "le") and isinstance(kw.value, ast.Constant)
            }
            if {"ge", "le"} <= set(limits):
                bounds[stmt.target.id] = (limits["ge"], limits["le"])
    return bounds


def test_snapclient_bounds_agree_across_the_two_trees():
    """The ALSA buffer pair is bounded on both sides, and the two must be one range.

    A satellite tarball ships without `backend/`, so milo-client cannot import
    SNAPCLIENT_LIMITS and restates it — which is exactly how the two came apart:
    the server clamped buffer_time to 200 ms while the satellites accepted 300,
    so a single write left the local speaker on a different ALSA buffer than
    every other room, with nothing anywhere reporting a disagreement.

    When this fails, move both declarations together — do not widen one side to
    absorb the other.
    """
    from backend.core.multiroom.routing import SNAPCLIENT_LIMITS

    bounds = _satellite_snapclient_bounds()
    assert set(bounds) == {"buffer_time", "fragments"}, (
        f"SnapclientConfigUpdate no longer declares a bounded pair: {bounds}. "
        "Either the model moved, or a field lost its Field(ge=…, le=…) — in which "
        "case the satellite accepts anything the server sends and this check is blind."
    )
    assert bounds == {k: tuple(v) for k, v in SNAPCLIENT_LIMITS.items()}


# --------------------------------------------------------------------------- #
# Side E: the one call that goes the other way.
#
# Everything above is the server driving a satellite. The satellite calls back
# exactly once — `POST /api/multiroom/register-client`, at boot and then every
# 15 s as its heartbeat — and that call is what decides whether a speaker is
# ever seen at all. It fails silently in both directions. A key the server's
# model does not declare is dropped by Pydantic and replaced by the field
# default: a DAC satellite whose `volume_control` never lands registers as
# volume-capable, so the server attenuates a card that must stay at unity, with
# nothing logged on either side. A field the model requires and the satellite
# stops sending is a 422 the satellite logs as one warning and then retries
# forever, so the fleet simply never gains that speaker.
#
# Measured 2026-08-18 before this section existed: renaming `volume_control` in
# the satellite's payload left the whole gate green — 3543 backend + 86
# satellite tests, ruff clean.
# --------------------------------------------------------------------------- #

REGISTRATION_MODULE = CLIENT_APP_DIR / "services" / "registration.py"
SERVER_MULTIROOM = BACKEND_ROOT / "api" / "multiroom.py"
_BODY_VERBS = {"post", "put", "patch"}


def _payload_keys(tree, var: str) -> tuple[set[str], set[str]]:
    """Keys of the body dict `var`: those in the literal, those added under a test.

    The two are kept apart because only the first are always on the wire. The
    identity pair is written by `milo-first-boot` when it applies a wifi-adoption
    marker and is absent on every other satellite, so a server field made
    required over one of them would 422 each registration a plain install sends.
    """
    always, conditional = set(), set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if (isinstance(target, ast.Name) and target.id == var
                    and isinstance(node.value, ast.Dict)):
                always |= {
                    k.value for k in node.value.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)
                }
            elif (isinstance(target, ast.Subscript)
                  and isinstance(target.value, ast.Name) and target.value.id == var
                  and isinstance(target.slice, ast.Constant)
                  and isinstance(target.slice.value, str)):
                conditional.add(target.slice.value)
    return always, conditional


def _registration_call() -> tuple[str, str, set[str], set[str]]:
    """(METHOD, path, keys always sent, keys sent conditionally).

    Derived from the call, not restated beside it: the verb is the aiohttp
    method invoked, the body is whatever variable it hands to `json=`, and the
    path is the constant interpolated into the URL that call posts to. A
    satellite that starts posting somewhere else therefore fails the route check
    below instead of silently having its keys checked against the old endpoint.
    """
    tree = ast.parse(REGISTRATION_MODULE.read_text())
    constants = {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    # `url = f"http://{milo_ip}:{PORT}{REGISTER_ENDPOINT}"` → the names it interpolates.
    interpolated = {}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Assign) and isinstance(node.value, ast.JoinedStr)
                and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)):
            interpolated[node.targets[0].id] = {
                part.value.id for part in node.value.values
                if isinstance(part, ast.FormattedValue) and isinstance(part.value, ast.Name)
            }

    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        if node.func.attr not in _BODY_VERBS or not node.args:
            continue
        body = next((kw.value for kw in node.keywords if kw.arg == "json"), None)
        if not (isinstance(body, ast.Name) and isinstance(node.args[0], ast.Name)):
            continue
        paths = {
            constants[name] for name in interpolated.get(node.args[0].id, set())
            if constants.get(name, "").startswith("/")
        }
        always, conditional = _payload_keys(tree, body.id)
        return node.func.attr.upper(), (paths.pop() if len(paths) == 1 else ""), always, conditional
    return "", "", set(), set()  # the vacuity test below is what reports this


def _server_registration_handler(method: str, path: str) -> tuple[str | None, set[str], str]:
    """(request-model name, the body fields the handler actually reads, why not).

    The handler is read as well as the model on purpose: a field the model
    declares and the handler never touches is a value the satellite computes,
    sends and watches be discarded — the same silent class the request-body
    check above catches in the other direction.

    Returns a note instead of raising when it finds nothing: a route the backend
    renamed is a failure of the tests below, not a collection error that takes
    every other check in this file down with it.
    """
    source = SERVER_MULTIROOM.read_text()
    prefix_match = re.search(r'APIRouter\((?:[^)]*?)prefix\s*=\s*"([^"]*)"', source, re.S)
    prefix = prefix_match.group(1) if prefix_match else ""
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.args):
                continue
            if dec.func.attr.upper() != method or not isinstance(dec.args[0], ast.Constant):
                continue
            if prefix + dec.args[0].value != path:
                continue
            # Two parameters here are annotated `*Request`: the Pydantic body
            # and Starlette's own `raw_request: Request`, which the handler
            # reads for the caller IP. The bare name is the framework's.
            candidates = [
                (getattr(arg.annotation, "id", None), arg.arg) for arg in node.args.args
                if getattr(arg.annotation, "id", "").endswith("Request")
                and getattr(arg.annotation, "id", None) != "Request"
            ]
            if len(candidates) != 1:
                return None, set(), f"{method} {path} takes {len(candidates)} body models: {candidates}"
            model_name, param = candidates[0]
            reads = {
                sub.attr for sub in ast.walk(node)
                if isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name)
                and sub.value.id == param
            }
            return model_name, reads, ""
    return None, set(), f"no {method} {path} handler in {SERVER_MULTIROOM.name}"


_REG_METHOD, _REG_PATH, _REG_ALWAYS, _REG_CONDITIONAL = _registration_call()
_REG_SENT = _REG_ALWAYS | _REG_CONDITIONAL
_REG_MODEL_NAME, _REG_READS, _REG_NOTE = _server_registration_handler(_REG_METHOD, _REG_PATH)


def _registration_model():
    """The server's request model for the registration route, by the name it uses."""
    from backend.api import models

    assert _REG_MODEL_NAME, _REG_NOTE
    return getattr(models, _REG_MODEL_NAME)


def test_registration_extractors_are_not_vacuous():
    """A payload the walk stops resolving must fail here, not shrink to nothing."""
    assert _REG_PATH.startswith("/api/"), (
        f"the registration URL no longer interpolates exactly one path constant: {_REG_PATH!r}"
    )
    assert len(_REG_ALWAYS) >= 5, f"registration payload extraction looks broken: {_REG_ALWAYS}"
    assert "mac_id" in _REG_ALWAYS, (
        f"the dict resolved is not the registration payload — no mac_id in {_REG_ALWAYS}"
    )
    assert not _REG_NOTE, _REG_NOTE
    assert _REG_READS, (
        f"nothing read off the {_REG_MODEL_NAME} body in the {_REG_METHOD} {_REG_PATH} handler"
    )


def test_the_registration_endpoint_is_served_by_the_backend():
    """The satellite retries a 404 forever, in silence, at 15 s intervals.

    Nothing else pins this path: no frontend code and no Milo-Mac manifest entry
    calls it, so renaming the route breaks the whole fleet's arrival path while
    every other test in the repo stays green.
    """
    from backend.main import app

    served = {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
        if method.upper() in _HTTP_METHODS
    }
    assert (_REG_METHOD, _REG_PATH) in served, (
        f"the satellite posts its registration to {_REG_METHOD} {_REG_PATH}, "
        f"which the backend does not serve"
    )


@pytest.mark.parametrize("key", sorted(_REG_SENT))
def test_every_key_the_satellite_registers_with_is_read_by_the_server(key):
    """A key the server does not name is dropped, and its default is used instead."""
    fields = _registration_model().model_fields
    assert key in fields, (
        f"the satellite sends `{key}` when it registers, but {_REG_MODEL_NAME} does "
        f"not declare it — Pydantic drops it and the server uses the field default. "
        f"It declares {sorted(fields)}"
    )
    assert key in _REG_READS, (
        f"{_REG_MODEL_NAME} declares `{key}` but the {_REG_METHOD} {_REG_PATH} handler "
        f"never reads it: the satellite computes and sends a value nothing consumes"
    )


def test_every_field_the_server_requires_is_always_sent():
    """A required field the satellite omits is a 422 logged once, then retried forever.

    Measured against `_REG_ALWAYS` alone: a key added under an `if` is on the
    wire only for a wifi-adopted unit, so making one required strands every
    satellite installed by script or flashed from pi-gen.
    """
    required = {
        name for name, field in _registration_model().model_fields.items()
        if field.is_required()
    }
    assert required, f"{_REG_MODEL_NAME} declares no required field — the check is blind"
    assert required <= _REG_ALWAYS, (
        f"{_REG_MODEL_NAME} requires {sorted(required - _REG_ALWAYS)}, which the satellite "
        f"does not send unconditionally. It always sends {sorted(_REG_ALWAYS)}"
    )


def test_the_server_declares_no_registration_field_the_satellite_never_sends():
    """The satellite is the only producer of this body — a field it never fills is dead.

    Not a style rule: the route exists for `milo-client` and nothing else calls
    it, so a field added here without the matching send is a value the server
    reads as its default on every unit in the fleet, forever.
    """
    declared = set(_registration_model().model_fields)
    assert declared <= _REG_SENT, (
        f"{_REG_MODEL_NAME} declares {sorted(declared - _REG_SENT)}, which no satellite "
        f"ever sends. Fill it in milo-client/app/services/registration.py or drop it"
    )


def _registration_answer_reads() -> set[str]:
    """Keys the satellite reads off the registration answer.

    The answer is handed whole to a module function (`f(await resp.json())`);
    the keys are that function's subscripts and `.get`s on its first parameter.
    A read made inline on the awaited payload is collected too.
    """
    tree = ast.parse(REGISTRATION_MODULE.read_text())
    functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}

    def awaited_json(node):
        return (isinstance(node, ast.Await) and isinstance(node.value, ast.Call)
                and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "json")

    reads = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Subscript) and awaited_json(node.value) \
                and isinstance(node.slice, ast.Constant):
            reads.add(node.slice.value)
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if not any(awaited_json(arg) for arg in node.args):
            continue
        handler = functions.get(node.func.id)
        assert handler and handler.args.args, f"{node.func.id} is not a module function of registration.py"
        param = handler.args.args[0].arg
        for sub in ast.walk(handler):
            if (isinstance(sub, ast.Subscript) and isinstance(sub.value, ast.Name)
                    and sub.value.id == param and isinstance(sub.slice, ast.Constant)):
                reads.add(sub.slice.value)
            if (isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "get" and isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id == param and sub.args
                    and isinstance(sub.args[0], ast.Constant)):
                reads.add(sub.args[0].value)
    return reads


def _registration_answers() -> tuple[str | None, list[set[str]]]:
    """(response-model name, the keys of each dict the handler returns)."""
    source = SERVER_MULTIROOM.read_text()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if not (isinstance(dec, ast.Call) and dec.args and isinstance(dec.args[0], ast.Constant)
                    and _REG_PATH.endswith(dec.args[0].value)):
                continue
            model = next((kw.value.id for kw in dec.keywords
                          if kw.arg == "response_model" and isinstance(kw.value, ast.Name)), None)
            returns = [
                {k.value for k in ret.value.keys if isinstance(k, ast.Constant)}
                for ret in ast.walk(node)
                if isinstance(ret, ast.Return) and isinstance(ret.value, ast.Dict)
            ]
            return model, returns
    return None, []


def test_every_key_the_satellite_reads_off_its_registration_answer_is_always_there():
    """Side D, for the one answer a satellite reads.

    The satellite keeps the server's addresses from each heartbeat answer and
    dials the next one when the stream's own goes silent. A key it reads that a
    branch of the handler leaves out raises inside the heartbeat's `try:`, which
    logs at debug and keeps the satellite unregistered — so each read key must
    be a required field of the response model and a key of every dict the
    handler returns.
    """
    from backend.api import responses

    reads = _registration_answer_reads()
    assert reads, "registration.py reads nothing off the answer — the extractor is blind"
    model_name, returns = _registration_answers()
    assert model_name and returns, f"no response model or return dict found for {_REG_PATH}"
    fields = getattr(responses, model_name).model_fields
    for key in sorted(reads):
        assert key in fields and fields[key].is_required(), (
            f"the satellite reads `{key}` off its registration answer, but {model_name} "
            f"does not declare it as required — exclude_none can drop it"
        )
        missing = [sorted(keys) for keys in returns if key not in keys]
        assert not missing, f"`{key}` is absent from the handler's answers {missing}"
