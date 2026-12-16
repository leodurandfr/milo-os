"""Structural guardrail: the server-to-satellite conversion `milo-first-boot` runs.

A flashed card becomes a satellite on its next boot, in `milo-first-boot`, from
a marker the server's `POST /api/setup/become-client` left behind. That script
runs once, as root, on a unit nobody is logged into, and it reboots at the end:
a step it skips leaves no error anywhere, only a speaker that registers and
stays silent. CI cannot boot it, but every command in it is an absolute path,
so its order and its guards can be read from the source.

Doctrine note (as in the other guardrails here): every extractor asserts its own
output is non-trivial first, so a broken parse fails loudly instead of passing on
an empty surface.
"""
import os
import re
import shlex
import subprocess

import pytest

from backend.tests.architecture.test_helper_deployment import REPO_ROOT, _shell_function, _uncommented

FIRST_BOOT = REPO_ROOT / "rootfs" / "usr" / "local" / "bin" / "milo-first-boot"
CLIENT_BIN = REPO_ROOT / "milo-client" / "rootfs" / "usr" / "local" / "bin"
APPLY_HARDWARE = "/usr/local/bin/milo-client-apply-hardware"
MARKER_REMOVAL = 'rm -f "$PENDING_CLIENT_ROLE_FILE"'


def test_wifi_adoption_applies_the_audio_overlay_before_reboot():
    """The WiFi adoption writes `hardware.json` and must also apply it.

    `milo-client-apply-hardware` is the only writer of the `MILO CLIENT AUDIO`
    block in `config.txt`. If the adoption only writes `hardware.json` and
    reboots, the satellite reports `hardware_configured`, the server never
    offers the configure step that runs the helper, and a card without an
    EEPROM gets no overlay: CamillaDSP targets a card that does not exist and
    the room stays silent. The marker may only go once the helper succeeded,
    so a failure exits without rebooting and the next boot retries the adoption.
    """
    body = _shell_function(FIRST_BOOT.read_text(), "configure_client_with_hardware")
    assert body and "_apply_client_filesystem" in body, (
        "could not extract configure_client_with_hardware from milo-first-boot; "
        "the extractor is broken"
    )
    code = _uncommented(body)

    call = re.search(rf"if ! {re.escape(APPLY_HARDWARE)} (\S+); then\n(.*?)\n\s*fi\n", code, re.DOTALL)
    assert call, f"configure_client_with_hardware does not run {APPLY_HARDWARE} under an `if !` guard"
    assert "exit 1" in call.group(2), "a failed overlay apply must exit 1, keeping the marker for a retry"

    helper = CLIENT_BIN / APPLY_HARDWARE.rsplit("/", 1)[1]
    assert helper.is_file(), f"{helper.name} is not shipped by milo-client/rootfs/usr/local/bin"
    flag = call.group(1)
    arms = re.findall(r"^\s*([-\w|]+)\)", helper.read_text(), re.MULTILINE)
    assert arms, f"could not read the argument cases of {helper.name}; the extractor is broken"
    assert any(flag in arm.split("|") for arm in arms), f"{helper.name} does not accept {flag}"

    assert MARKER_REMOVAL in code, "configure_client_with_hardware no longer removes the marker"
    assert "/sbin/reboot" in code, "configure_client_with_hardware no longer reboots"
    assert call.end() <= code.index(MARKER_REMOVAL) < code.index("/sbin/reboot"), (
        "the marker must be removed after the overlay is applied, and before the reboot"
    )
    early = re.findall(
        r"\b(?:remove|unlink)\(|\brm\b[^\n]*PENDING_CLIENT_ROLE_FILE", code[: call.start()]
    )
    assert not early, f"the marker is removed before the overlay is applied: {early}"


HOSTNAME_SET = "set_role_hostname milo-client"
DEFAULT_HARDWARE = "_write_default_client_hardware"
HARDWARE_GUARD = '[[ -s "$MILO_CLIENT_DATA_DIR/hardware.json" ]] ||'


# The parts `_apply_client_filesystem` runs the conversion through, read as
# its own body: the slot's half (also run alone, in a new slot's chroot, by
# milo-system-update) and the role's lock on data.
CONVERSION_PARTS = ("_apply_client_slot", "_lock_client_role")


def _functions(text: str) -> dict[str, str]:
    names = re.findall(r"^(\w+)\(\) \{$", text, re.MULTILINE)
    bodies = {name: _uncommented(_shell_function(text, name)) for name in names}
    assert len(bodies) >= 3 and all(bodies.values()), (
        f"could not read the functions of milo-first-boot ({sorted(bodies)}); the extractor is broken"
    )
    conversion = bodies["_apply_client_filesystem"]
    for part in CONVERSION_PARTS:
        assert re.search(rf"^\s*{part}$", conversion, re.MULTILINE), f"the conversion no longer runs {part}"
        conversion = re.sub(rf"^\s*{part}$", lambda _m, part=part: bodies[part], conversion, flags=re.MULTILINE)
    bodies["_apply_client_filesystem"] = conversion
    return bodies


def _reached(code: str, functions: dict[str, str]) -> set[str]:
    """Every function `code` calls, directly or through another one."""
    reached: set[str] = set()
    pending = [code]
    while pending:
        body = pending.pop()
        for name, callee in functions.items():
            if name not in reached and re.search(rf"(?<![\w-]){name}(?![\w-])", body):
                reached.add(name)
                pending.append(callee)
    return reached


def test_an_interrupted_client_conversion_is_resumed():
    """A conversion cut by a power loss must finish on the next boot.

    `_apply_client_filesystem` sets the hostname first and locks the role
    (`setup_completed`) last, so a speaker unplugged during those 10-25 s boots
    back as hostname milo-client with setup not completed. If the branch that
    sees a Milō server and that hostname does nothing, every later boot does
    nothing too: the speaker stays for good with server units still enabled, or
    no role at all, or a satellite whose data directory was never handed over.
    That branch is the conversion boot's only way back, so it must reach
    `_apply_client_filesystem` and the reboot, and keep a card already written
    to `hardware.json` rather than reset it to none.
    """
    text = FIRST_BOOT.read_text()
    functions = _functions(text)

    found = re.search(r"^    if \$milo_server_found; then\n(.*?)\n    else\n", text, re.MULTILINE | re.DOTALL)
    assert found, "could not find the server-found branch of milo-first-boot; the extractor is broken"
    arms = re.search(
        r'if \[\[ "\$current_hostname" != "milo-client" \]\]; then\n(.*?)\n\s*else\n(.*?)\n\s*fi\b',
        found.group(1),
        re.DOTALL,
    )
    assert arms, "could not split the server-found branch on the hostname; the extractor is broken"
    already_client = _uncommented(arms.group(2))

    reached = _reached(already_client, functions)
    assert "_apply_client_filesystem" in reached, (
        f"the already-client branch never reaches _apply_client_filesystem (it calls {sorted(reached)})"
    )
    assert any("/sbin/reboot" in functions[name] for name in reached), (
        "the already-client branch resumes the conversion but never reboots into the satellite"
    )

    for name in reached - {DEFAULT_HARDWARE}:
        assert not re.search(r">\s*\S*hardware\.json", functions[name]), (
            f"{name} writes hardware.json directly; the resume path may only write the default when it is missing"
        )
        for line in functions[name].splitlines():
            if DEFAULT_HARDWARE in line:
                assert line.strip().startswith(HARDWARE_GUARD), (
                    f"{name} resets hardware.json unconditionally: {line.strip()!r}"
                )


def test_the_client_hostname_marks_a_conversion_in_progress():
    """The client hostname is set before anything else the conversion changes.

    That hostname, without `setup_completed`, is what tells an interrupted
    conversion apart on the next boot: with a Milō server answering it is resumed,
    without it `configure_server` reverts the unit. Setting it last, as
    `configure_server` does for its own hostname, leaves a unit cut after the
    server units were disabled named milo; with the server off at that boot it
    then stays "a server" with no backend, no wizard and no satellite, for good.
    """
    body = _functions(FIRST_BOOT.read_text())["_apply_client_filesystem"]
    assert HOSTNAME_SET in body, f"_apply_client_filesystem no longer runs `{HOSTNAME_SET}`"
    assert "systemctl disable" in body, "_apply_client_filesystem no longer disables the server units"
    assert body.index(HOSTNAME_SET) < body.index("systemctl disable"), (
        "the client hostname is set after the server units are disabled: an interrupted conversion "
        "with the server off is no longer recovered"
    )


SERVER_HOSTNAME_SET = "set_role_hostname milo\n"
AS_MILO_GIT = r'runuser -u milo -- git -C "\$MILO_APP_DIR"'
CHECKOUT_CHOWN = re.compile(r'^\s*chown (?![^\n]*-h\b)[^\n]*"\$MILO_APP_DIR/([^"]+)"', re.MULTILINE)


def test_every_checkout_change_of_the_client_role_is_undone_by_the_revert():
    """`configure_server` hands back to milo whatever the client role took in the checkout.

    `_apply_client_filesystem` gives `milo-client/` to the milo-client user so
    the satellite can update itself, and every app update then rewrites
    `milo-client/app` through the repo link. A unit that reverts to a server
    keeps that subtree as it was left: owned by milo-client, and with
    `git status --porcelain` non-empty, which makes every Milō update answer
    "Local changes detected". The revert must give the subtree back to milo and
    reset it to what git tracks, as milo (a root git rewrites `.git/index` as
    root, and the backend's next checkout, as milo, fails on it), without `-x`,
    which would also wipe the prebuilt, ignored `milo-client/venv`. All of it
    before the hostname flips back to milo, so a revert cut by a power loss is
    retried in full, and inside one `if` condition: under `set -e` a bare
    failure would exit before the hostname and loop the revert on every boot.
    """
    functions = _functions(FIRST_BOOT.read_text())
    taken = CHECKOUT_CHOWN.findall(functions["_apply_client_filesystem"])
    assert taken, (
        "could not find the chown of the checkout in _apply_client_filesystem; the extractor is broken"
    )
    revert = functions["configure_server"]
    assert SERVER_HOSTNAME_SET in revert, "configure_server no longer sets the hostname back to milo"
    hostname_at = revert.index(SERVER_HOSTNAME_SET)

    for path in taken:
        chown = f'chown -R milo:milo "$MILO_APP_DIR/{path}"'
        assert chown in revert, f"configure_server never gives {path} back to milo"
        checkout = re.search(rf"{AS_MILO_GIT} checkout -- {re.escape(path)}(?=[\s;]|$)", revert)
        assert checkout, f"configure_server never restores the tracked content of {path}, as milo"
        clean = re.search(rf"{AS_MILO_GIT} clean -(\w+) -- {re.escape(path)}(?=[\s;]|$)", revert)
        assert clean, f"configure_server never removes what an app update added to {path}, as milo"
        flags = clean.group(1)
        assert {"f", "d"} <= set(flags), f"`git clean -{flags}` does not remove untracked directories"
        assert not {"x", "X"} & set(flags), f"`git clean -{flags}` also wipes ignored files, the prebuilt venv among them"
        guarded = [c for c in re.findall(r"^\s*if (.*?); then$", revert, re.MULTILINE | re.DOTALL) if chown in c]
        assert guarded and checkout.group(0) in guarded[0] and clean.group(0) in guarded[0], (
            f"the chown, checkout and clean of {path} must share one `if` condition, so a failure "
            "warns instead of exiting before the hostname"
        )
        assert revert.index(chown) < checkout.start() < clean.start() < hostname_at, (
            f"configure_server must chown {path}, then check it out, then clean it, before the hostname "
            "flips back to milo"
        )


CLIENT_USER_CREATED = re.compile(r'^\s*if ! id "\$MILO_CLIENT_USER"[^\n]*; then\n.*?^\s*fi$', re.MULTILINE | re.DOTALL)
GROUPS_ADDED = re.compile(r'^\s*usermod -aG (\S+) "\$MILO_CLIENT_USER"\s*$', re.MULTILINE)


def test_the_client_account_can_read_the_whole_journal():
    """The account the satellite app runs as is put in `adm`, even when it already exists.

    Outside `adm` an account reads only its own journal file, and journalctl
    still exits 0: `GET /diagnostic` then returns each unit's block without its
    systemd[1] lines (Started/Stopped/Failed — 89 lines of 204 measured on a
    satellite) and no kernel block at all, so a CamillaDSP stuck failing or a
    USB/DMA error no longer says why. The group must be added outside the
    `if ! id` guard, so a unit whose account was created before the change is
    corrected by the next conversion too.
    """
    body = _functions(FIRST_BOOT.read_text())["_apply_client_filesystem"]
    created = CLIENT_USER_CREATED.search(body)
    assert created, (
        "could not find the creation of $MILO_CLIENT_USER in _apply_client_filesystem; "
        "the extractor is broken"
    )
    outside = body[: created.start()] + body[created.end():]
    added = [groups.split(",") for groups in GROUPS_ADDED.findall(outside)]
    assert any("adm" in groups for groups in added), (
        "_apply_client_filesystem never adds $MILO_CLIENT_USER to adm outside its creation guard: "
        "the satellite's /diagnostic journal then misses every systemd and kernel line"
    )


CONVERSIONS = {
    "configure_client": "server",
    "resume_client_conversion": "server",
    "configure_client_with_hardware": "server",
    "configure_server": "client",
}


def test_every_role_change_clears_the_config_txt_blocks_of_the_role_left():
    """Each way into a role removes the other role's managed blocks from config.txt.

    Each apply helper removes only its own blocks, so a unit that ran the
    server wizard and is then adopted as a satellite kept the server's screen,
    IR and power LED blocks for good, and booted the server's card until a
    satellite apply swept that overlay line; the revert booted the satellite's
    card the same way. Fails when one of the three conversion paths, or the revert,
    reaches no `clear_role_blocks` of the role it leaves, or when that function
    stops handing its role to `remove_role_blocks`.
    """
    text = FIRST_BOOT.read_text()
    functions = _functions(text)
    assert "clear_role_blocks" in functions, "milo-first-boot defines no clear_role_blocks"
    assert re.search(r'^\s*remove_role_blocks "\$1"$', functions["clear_role_blocks"], re.MULTILINE), (
        "clear_role_blocks no longer hands its role to remove_role_blocks"
    )
    for entry, leaving in CONVERSIONS.items():
        reached = _reached(functions[entry], functions) | {entry}
        calls = [
            name for name in reached
            if re.search(rf"^\s*clear_role_blocks {leaving}$", functions[name], re.MULTILINE)
        ]
        assert calls, f"{entry} never clears the {leaving} role's blocks from config.txt"


# A write, wherever it sits on its line (`if ! hostnamectl …` included): the
# flags, then `hostname NAME`. A bare `hostnamectl --pretty` is a read.
HOSTNAME_WRITE = re.compile(r"\bhostnamectl((?:\s+--[\w-]+)*)\s+(?:set-)?hostname\s+[\"$\w]")
BLUETOOTH_NAME_REPAIR = "repair_bluetooth_name"


def test_the_role_hostname_never_rewrites_the_bluetooth_name():
    """Every hostname write leaves the pretty hostname alone, but the one that
    puts it back.

    The pretty hostname is the name the unit advertises over Bluetooth
    (`PRETTY_HOSTNAME` in /etc/machine-info). A `hostnamectl hostname` naming
    neither `--static` nor `--transient` sets all three, so a satellite that
    reverted to a server came back calling itself "milo" to every phone. Fails
    when a role write sets all three, or the pretty one, when /etc/hostname is
    written behind hostnamed's back, or when the repair of a name an Imager
    customisation cleared writes anything but the pretty one, or a value other
    than the checkout's machine-info.
    """
    text = FIRST_BOOT.read_text()
    code = _uncommented(text)
    repair = _functions(text)[BLUETOOTH_NAME_REPAIR]
    writes, restores = HOSTNAME_WRITE.findall(code), HOSTNAME_WRITE.findall(repair)
    assert len(writes) >= 2 and restores, (
        f"found hostnamectl writes {writes}, {restores} in {BLUETOOTH_NAME_REPAIR}; the extractor is broken"
    )
    for flags in restores:
        assert flags.split() == ["--pretty"], f"{BLUETOOTH_NAME_REPAIR} runs `hostnamectl{flags} hostname`"
        writes.remove(flags)
    assert "rootfs/etc/machine-info" in repair, f"{BLUETOOTH_NAME_REPAIR} no longer reads the checkout's name"
    for flags in writes:
        flags = set(flags.split())
        assert flags & {"--static", "--transient"} and "--pretty" not in flags, (
            f"`hostnamectl {' '.join(sorted(flags))} hostname` rewrites the pretty hostname, which is the Bluetooth name"
        )
    assert not re.search(r">\s*/etc/hostname\b", code), "milo-first-boot writes /etc/hostname directly"


SERVER_ONLY_REPAIRS = ("repair_first_user", "repair_default_target", BLUETOOTH_NAME_REPAIR)
ROLE_GUARD = re.compile(r"^if ! client_role_enabled; then\n(.*?)^fi$", re.MULTILINE | re.DOTALL)


def test_the_imager_repairs_never_run_on_a_satellite():
    """The account and default-target repairs are reached only on a server.

    A satellite's first user may legitimately be milo-client (a unit whose
    image created it first), which the account repair would rename to milo
    under the running app, and a satellite may boot to multi-user.target. The
    repairs must therefore sit under the guard on the client unit, and that
    unit must be the one the conversion enables and the revert disables. The
    Bluetooth name is read from the checkout, so it is repaired after the
    account that puts the checkout back.
    """
    text = FIRST_BOOT.read_text()
    functions = _functions(text)
    main = _uncommented(text[text.rindex("\n}\n"):])
    guarded = "".join(ROLE_GUARD.findall(main))
    assert guarded, "could not find the client-role guard in milo-first-boot's main; the extractor is broken"
    outside = ROLE_GUARD.sub("", main)
    for name in SERVER_ONLY_REPAIRS:
        assert name in functions, f"milo-first-boot defines no {name}"
        callers = {n for n, body in functions.items() if n != name and re.search(rf"\b{name}\b", body)}
        assert not callers, f"{name} is called from {sorted(callers)}, outside the client-role guard"
        assert name in guarded and not re.search(rf"\b{name}\b", outside), (
            f"{name} runs outside `if ! client_role_enabled`, so a satellite reaches it too"
        )
    assert guarded.index("repair_first_user") < guarded.index(BLUETOOTH_NAME_REPAIR), (
        f"{BLUETOOTH_NAME_REPAIR} runs before repair_first_user, which puts back the checkout it reads"
    )

    unit = re.search(r"is-enabled (\S+)\.service", functions["client_role_enabled"])
    assert unit, "client_role_enabled no longer reads a unit's enablement"
    for entry, verb in (("_apply_client_filesystem", "enable"), ("configure_server", "disable")):
        listed = re.search(r"local client_services=\((.*?)\)", functions[entry], re.DOTALL)
        assert listed and re.search(rf'systemctl {verb} "\$svc\.service"', functions[entry]), (
            f"could not read the client units {entry} {verb}s; the extractor is broken"
        )
        assert unit.group(1) in listed.group(1).split(), (
            f"client_role_enabled reads {unit.group(1)}, which {entry} does not {verb}"
        )


# Each refuses what a repair asks of it; `getent` answers as on a card whose
# customisation renamed the first user to pi, home and checkout included.
_REFUSING = {
    "getent": 'case "$1 $2" in "passwd 1000") echo "pi:x:1000:1000::$CARD_HOME/pi:/bin/bash";;'
              ' "group 1000") echo "pi:x:1000:";; *) exit 2;; esac',
    "usermod": 'echo "usermod: user pi is currently used by process 812" >&2; exit 8',
    "groupmod": "exit 10",
    "systemctl": 'case "$1" in get-default) echo multi-user.target;; *) exit 1;; esac',
    "hostnamectl": '[ "$*" = --pretty ] || exit 1',
}


@pytest.mark.parametrize("checkout_in_place, refusal", [
    (False, "could not rename the first user pi to milo"),
    (True, "could not set the Bluetooth name back"),
])
def test_a_refused_imager_repair_never_ends_the_boot(tmp_path, checkout_in_place, refusal):
    """A repair the system refuses is logged, and the boot goes on.

    usermod refuses an account that runs a process (an SSH login the
    customisation enabled, a lingering user manager). Under the script's
    `set -euo pipefail` that refusal ended milo-first-boot on every boot,
    before the hostname, the reset marker and role detection ever ran, and a
    server whose account is not named milo starts none of its units. Runs the
    script's own repairs and main guard against commands that refuse.
    """
    text = FIRST_BOOT.read_text()
    strict = re.search(r"^set -euo pipefail$", text, re.MULTILINE)
    log = re.search(r"^log\(\) \{.*\}$", text, re.MULTILINE)
    guard = ROLE_GUARD.search(_uncommented(text[text.rindex("\n}\n"):]))
    functions = {name: _shell_function(text, name) for name in ("client_role_enabled", *SERVER_ONLY_REPAIRS)}
    assert strict and log and guard and all(functions.values()), (
        "could not read milo-first-boot's strict mode, log, role guard and repairs; the extractor is broken"
    )

    card = tmp_path / "home"
    (card / "pi" / "milo").mkdir(parents=True)
    if checkout_in_place:
        machine_info = card / "milo" / "milo" / "rootfs" / "etc" / "machine-info"
        machine_info.parent.mkdir(parents=True)
        machine_info.write_text((REPO_ROOT / "rootfs" / "etc" / "machine-info").read_text())
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in _REFUSING.items():
        (stubs / name).write_text(f"#!/bin/bash\n{body}\n")
        (stubs / name).chmod(0o755)

    script = "\n".join([
        strict.group(0),
        f"MILO_HOME={shlex.quote(str(card / 'milo'))}",
        'MILO_APP_DIR="$MILO_HOME/milo"',
        log.group(0),
        *(f"{name}() {{\n{body}}}" for name, body in functions.items()),
        guard.group(0),
        "echo 'boot went on'",
    ])
    env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}", "CARD_HOME": str(card)}
    result = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)

    assert result.returncode == 0 and "boot went on" in result.stdout, (
        f"a refused repair ended milo-first-boot (rc={result.returncode}):\n{result.stdout}{result.stderr}"
    )
    assert refusal in result.stdout, f"the refusal was not logged:\n{result.stdout}"
    assert "could not set the default target back" in result.stdout, f"the refusal was not logged:\n{result.stdout}"


SYSTEM_DIR = REPO_ROOT / "system"
FIRST_BOOT_UNIT = "milo-first-boot.service"


def _directive(text: str, key: str) -> list[str]:
    return [v for line in re.findall(rf"^{key}=(.*)$", text, re.MULTILINE) for v in line.split()]


def test_every_boot_unit_running_as_milo_waits_for_first_boot():
    """No unit running as milo starts at boot before milo-first-boot has finished.

    milo-first-boot may rename the first user back to milo (an Imager
    customisation renames it), and usermod refuses an account that runs a
    process; it also moves the checkout every such unit runs from. A unit with
    an [Install] section and `User=milo` must be ordered after it, through the
    After=/Before= edges of system/. Units with no [Install] are started by the
    backend, which is itself ordered after.
    """
    units = {path.name: path.read_text() for path in SYSTEM_DIR.glob("*.service")}
    assert FIRST_BOOT_UNIT in units and len(units) > 10, "could not read system/*.service; the extractor is broken"
    after = {name: set(_directive(text, "After")) for name, text in units.items()}
    for name, text in units.items():
        for target in _directive(text, "Before"):
            after.setdefault(target, set()).add(name)

    def waits(name: str, seen: set[str]) -> bool:
        if FIRST_BOOT_UNIT in after.get(name, ()):
            return True
        seen.add(name)
        return any(waits(dep, seen) for dep in after.get(name, ()) if dep not in seen)

    at_boot = [
        name for name, text in units.items()
        if re.search(r"^User=milo$", text, re.MULTILINE) and re.search(r"^WantedBy=", text, re.MULTILINE)
    ]
    assert len(at_boot) >= 5, f"found only {at_boot} as boot units running as milo; the extractor is broken"
    late = sorted(name for name in at_boot if not waits(name, set()))
    assert not late, f"{late} run as milo at boot without waiting for {FIRST_BOOT_UNIT}"


def test_every_settings_key_first_boot_spells_is_one_the_backend_declares():
    """`milo-first-boot` reads settings.json by hand, in inline Python: its keys
    are strings no import ties to `SettingsService.defaults`. One renamed on the
    backend alone reads as absent there, in silence — `setup_completed` as never
    set up (role detection on every boot of a set-up unit), and
    `setup_awaiting_network` as not waiting (a unit set up over its AP, then
    cabled to a LAN where another Milō answers, converted to a satellite).
    """
    from backend.core.settings import SettingsService

    text = FIRST_BOOT.read_text()
    read = set(re.findall(r"\bd\.get\('(\w+)'\)", text))
    written = set(re.findall(r'\bdata\["(\w+)"\]', text))
    spelled = read | written
    assert {"setup_completed", "setup_awaiting_network"} <= spelled, (
        f"could not read the settings keys milo-first-boot spells ({sorted(spelled)}); "
        "the extractor is broken"
    )

    declared = SettingsService().defaults
    undeclared = sorted(spelled - declared.keys())
    assert not undeclared, f"milo-first-boot reads settings keys the backend does not declare: {undeclared}"


def test_a_setup_reset_runs_role_detection_again():
    """`POST /api/system/reset-setup` only drops a marker and reboots; the reset is
    milo-first-boot's, and it must reach role detection.

    It is the way the "Another Milō detected" takeover makes a unit a speaker of
    the server that holds milo.local (HostnameConflictView, useSetupReset): the
    marker deletes settings.json, so the `setup_completed` fast path is not
    taken, and the probe that finds the other server's `_milo._tcp` converts
    the card. A marker path spelled differently on the two sides, or consumed
    after the fast path, is a reboot that changes nothing: the unit comes back a
    server, on the same screen.
    """
    from backend.config.constants import MILO_DATA_DIR, RESET_SETUP_MARKER

    text = FIRST_BOOT.read_text()
    data_dir = re.search(r'^MILO_DATA_DIR="([^"]+)"$', text, re.MULTILINE)
    marker = re.search(r'^RESET_SETUP_MARKER="\$MILO_DATA_DIR/([^"]+)"$', text, re.MULTILINE)
    main = _uncommented(text[text.rindex("\n}\n"):])
    consumed = re.search(r'if \[\[ -f "\$RESET_SETUP_MARKER" \]\]; then\n(.*?)\nfi\n', main, re.DOTALL)
    fast_path = main.find("d.get('setup_completed')")
    assert data_dir and marker and consumed and fast_path > 0, (
        "could not read milo-first-boot's marker, its consumption and the setup_completed "
        "fast path; the extractor is broken"
    )

    assert data_dir.group(1) == str(MILO_DATA_DIR) and marker.group(1) == RESET_SETUP_MARKER.name, (
        f"milo-first-boot looks for {data_dir.group(1)}/{marker.group(1)}, "
        f"the backend drops {RESET_SETUP_MARKER}"
    )
    assert re.search(r'rm -f [^\n]*"\$MILO_DATA_DIR/settings\.json"[^\n]*"\$RESET_SETUP_MARKER"', consumed.group(1)), (
        "the reset branch no longer deletes settings.json together with its marker"
    )
    assert consumed.start() < fast_path, (
        "the reset marker is read after the setup_completed fast path, which exits before it"
    )
    detection = main[fast_path:]
    probe = detection.find("milo-mdns-probe")
    assert probe > 0 and re.search(r"\bconfigure_client\b", detection[probe:]), (
        "role detection after the fast path no longer converts the card when the probe finds a Milō server"
    )
