"""Structural guardrail: the unit's own AAC build of BlueALSA stays the image's build plus AAC.

The image builds BlueALSA without AAC, because fdk-aac is not Milō's to
redistribute (b8177b3d). `milo-bluealsa-aac`, run once as root by
`milo-bluealsa-aac.service`, builds it again on the unit with AAC and replaces
`/usr/bin/bluealsad`. That second build lives in a file nothing else reads, so it
drifts in silence: a flag the pi-gen stage gains (a codec, the storage path
17cca736 fixed) and the AAC build lacks is lost on every unit the moment the
AAC binary lands, with no error, because the image's binary is the one that
was tested. And the build is on the system slot while its marker is on data:
gated by it, the unit skipped the build on every slot an update or a repair
wrote, and AAC was gone for good with no error.

So this holds: the AAC build's configure flags are the stage's plus
`--enable-aac` and nothing else; the build unit has no condition; BlueALSA pulls the
build in without waiting for it (`Wants=`, no `After=`), so a phone links over
SBC while it compiles; the build unit has no `[Install]`, so the only thing that
starts it is BlueALSA, which runs on a server only; and the image carries no
fdk-aac.

Doctrine note: every extractor asserts its own output is non-trivial first.
"""
import configparser
import re
import shlex
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "rootfs/usr/local/bin/milo-bluealsa-aac"
BUILD_UNIT = REPO_ROOT / "system/milo-bluealsa-aac.service"
BLUEALSA_UNIT = REPO_ROOT / "system/milo-bluealsa.service"
STAGE = REPO_ROOT / "pi-gen/stage-milo/01-install-audio/01-run.sh"
INSPECT = REPO_ROOT / "pi-gen/inspect-image.sh"


def _stage_configure_flags() -> list[str]:
    """The flags of the stage's `../configure` line for bluez-alsa, continuations joined."""
    text = STAGE.read_text()
    start = text.index("cd bluez-alsa")
    block = text[start:text.index("make install", start)]
    joined = re.sub(r"\\\n", " ", block)
    line = next(line for line in joined.splitlines() if line.strip().startswith("../configure"))
    flags = shlex.split(line)[1:]
    assert "--localstatedir=/var" in flags and "--enable-aptx" in flags, flags
    return flags


def _script_configure_flags() -> list[str]:
    """The script's CONFIGURE_FLAGS array."""
    text = SCRIPT.read_text()
    match = re.search(r"^CONFIGURE_FLAGS=\((.*?)^\)", text, re.S | re.M)
    assert match, "CONFIGURE_FLAGS=( … ) not found in milo-bluealsa-aac"
    flags = shlex.split(match.group(1), comments=True)
    assert "--enable-aac" in flags and "--prefix=/usr" in flags, flags
    return flags


def _unit(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(strict=False, interpolation=None)
    parser.optionxform = str
    parser.read_string(path.read_text())
    assert parser.has_section("Unit") and parser.has_section("Service"), path
    return parser


def _unit_values(path: Path, section: str, key: str) -> list[str]:
    """Every value of a repeated systemd key, each split on whitespace."""
    values = []
    in_section = False
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_section = line == f"[{section}]"
        elif in_section and line.startswith(f"{key}="):
            values += line.split("=", 1)[1].split()
    return values


def test_the_aac_build_is_the_image_build_plus_aac():
    """A flag the image's BlueALSA gains must reach the AAC build too, or the
    binary that replaces it on every unit silently lacks it."""
    stage = _stage_configure_flags()
    script = _script_configure_flags()
    assert sorted(script) == sorted(stage + ["--enable-aac"])
    assert "--enable-aac" not in stage, "the image must not build AAC: fdk-aac is not redistributable"


# A codec configure flag and the name `bluealsad -c` takes for it. SBC and AAC
# are enabled by BlueALSA itself; every other decoder is built and then offered
# to no sender unless the unit names it.
_CODEC_ENABLED_BY_DEFAULT = {"--enable-aac"}
_CODEC_FLAGS = {
    "--enable-aptx": "aptX",
    "--enable-aptx-hd": "aptX-HD",
    "--enable-faststream": "FastStream",
    "--enable-lc3plus": "LC3plus",
    "--enable-ldac": "LDAC",
    "--enable-lhdc": "LHDC",
    "--enable-mp3lame": "MP3",
    "--enable-mpg123": "MP3",
    "--enable-opus": "Opus",
}
# Configure flags that build no A2DP decoder.
_NOT_A_CODEC = {"--enable-ctl", "--disable-systemd"}


def test_every_codec_the_image_builds_is_enabled():
    """aptX and aptX HD were built into every image and enabled on none: the
    daemon offers only SBC and AAC unless `-c` names a codec, so an aptX phone
    streamed SBC and nothing said so (found 2026-12-07)."""
    stage = _stage_configure_flags()
    exec_start = _unit(BLUEALSA_UNIT)["Service"]["ExecStart"].split()
    assert exec_start[0] == "/usr/bin/bluealsad", exec_start
    enabled = {exec_start[i + 1] for i, arg in enumerate(exec_start[:-1]) if arg == "-c"}
    built = [f for f in stage if f.startswith("--enable-") and f not in _NOT_A_CODEC]
    assert built, stage
    for flag in built:
        if flag in _CODEC_ENABLED_BY_DEFAULT:
            continue
        assert flag in _CODEC_FLAGS, f"{flag}: say which `-c` name it builds, or that it builds no codec"
        assert _CODEC_FLAGS[flag] in enabled, f"{flag} is built but milo-bluealsa.service never enables it"


def test_the_update_managers_build_is_the_aac_build():
    """The Update Manager builds bluez-alsa on the unit too (catalog.py), always
    with AAC since it replaces the AAC binary: its flags are the AAC build's, so
    an updated unit runs what the unit's first build installed."""
    from backend.core.updates.catalog import PROGRAMS
    catalog = PROGRAMS["bluez-alsa"]["configure_flags"]
    assert sorted(catalog) == sorted(_script_configure_flags())


def test_the_build_is_skipped_by_the_binary_and_never_by_a_file():
    """What the unit would test is on data and outlives the slot it describes:
    a slot written by a system update then never builds AAC. The script reads
    the installed bluealsad instead, before it builds anything."""
    keys = [line.split("=", 1)[0].strip() for line in BUILD_UNIT.read_text().splitlines() if "=" in line]
    assert "ExecStart" in keys
    assert not [key for key in keys if key.startswith(("Condition", "Assert"))]
    text = SCRIPT.read_text()
    assert text.index('if [ -x "$BLUEALSA" ] && has_aac "$BLUEALSA"') < text.index('WORK="$(mktemp')


def test_the_update_manager_reads_the_marker_the_script_writes():
    """A rename on one side alone refuses every BlueALSA update."""
    from backend.core.updates.update import BLUEALSA_AAC_MARKER
    match = re.search(r'^MARKER="([^"]+)"', SCRIPT.read_text(), re.M)
    assert match, "MARKER= not found in milo-bluealsa-aac"
    assert match.group(1) == BLUEALSA_AAC_MARKER


def test_bluealsa_pulls_the_build_in_without_waiting_for_it():
    """Wants= starts the build with BlueALSA; an After= would hold Bluetooth
    back for the whole compile."""
    assert "milo-bluealsa-aac.service" in _unit_values(BLUEALSA_UNIT, "Unit", "Wants")
    assert "milo-bluealsa-aac.service" not in _unit_values(BLUEALSA_UNIT, "Unit", "After")


def test_the_build_runs_the_script_and_only_bluealsa_starts_it():
    """No [Install]: enabled, it would run on a satellite too, where no BlueALSA runs."""
    unit = _unit(BUILD_UNIT)
    assert not unit.has_section("Install")
    assert unit["Service"]["Type"] == "oneshot"
    exec_start = unit["Service"]["ExecStart"]
    assert exec_start == "/usr/local/bin/milo-bluealsa-aac"
    assert (REPO_ROOT / "rootfs" / exec_start.lstrip("/")).is_file()


# Past any pipe buffer, so a reader quitting early leaves the writer blocked.
_FILLER = "".join(f"symbol_{i}\n" for i in range(400_000))
assert len(_FILLER) > 4 * 1024 * 1024


def _has_aac(tmp_path: Path, ldd_out: str, strings_out: str) -> int:
    """Run the script's own has_aac() under its own `set -euo pipefail`, with
    ldd and strings stubbed to print the given text."""
    text = SCRIPT.read_text()
    match = re.search(r"^has_aac\(\) \{\n.*?^\}\n", text, re.S | re.M)
    assert match and "strings" in match.group(0), "has_aac() not found in milo-bluealsa-aac"
    assert "set -euo pipefail" in text
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, out in (("ldd", ldd_out), ("strings", strings_out)):
        (tmp_path / f"{name}.out").write_text(out)
        stub = stubs / name
        stub.write_text(f'#!/bin/sh\ncat "{tmp_path}/{name}.out"\n')
        stub.chmod(0o755)
    probe = f'set -euo pipefail\n{match.group(0)}has_aac /usr/bin/bluealsad\n'
    env = {"PATH": f"{stubs}:/usr/bin:/bin"}
    return subprocess.run(["bash", "-c", probe], env=env, check=False).returncode


def test_has_aac_answers_yes_for_an_aac_build_under_pipefail(tmp_path):
    """A `grep -q` exits at the match, the writer still holding output dies of
    SIGPIPE, pipefail says no, and the unit rebuilds at every BlueALSA start
    (measured on the server's AAC build, 2026-11-30). The real strings writes
    as it scans; the stub writes at once, so it must hold more than a pipe
    does (256 kB with the Pi 5's 16 kB pages, 1 MB with 64 kB ones)."""
    strings_out = "/var/lib/bluealsa\n" + _FILLER
    ldd_out = "\tlibfdk-aac.so.2 => /lib/aarch64-linux-gnu/libfdk-aac.so.2 (0x0)\n"
    assert _has_aac(tmp_path, ldd_out, strings_out) == 0


def test_has_aac_answers_no_without_fdk_or_with_the_old_storage_path(tmp_path):
    filler = _FILLER
    fdk = "\tlibfdk-aac.so.2 => /lib/aarch64-linux-gnu/libfdk-aac.so.2 (0x0)\n"
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    assert _has_aac(tmp_path / "a", "\tlibsbc.so.1 => /lib/libsbc.so.1 (0x0)\n",
                    "/var/lib/bluealsa\n" + filler) != 0
    assert _has_aac(tmp_path / "b", fdk, "/usr/var/lib/bluealsa\n" + filler) != 0


_STRINGS_INTO_GREP_Q = re.compile(r"\bstrings\b[^\n|]*\|\s*!?\s*grep\s+-[A-Za-z]*q")


def test_no_strings_output_is_cut_short_by_grep_q():
    """Both files run under pipefail, and strings writes as it scans: a grep -q
    after it answers by SIGPIPE, not by what the binary holds. inspect-image.sh
    then failed a right bluealsa and passed one storing under /usr/var."""
    for path in (SCRIPT, INSPECT):
        text = path.read_text()
        assert "pipefail" in text and "strings -a" in text, path
        assert not _STRINGS_INTO_GREP_Q.findall(text), path


def test_the_image_carries_no_fdk_aac_and_no_marker():
    """An image holding fdk-aac redistributes it; one holding the marker
    lets the Update Manager build BlueALSA before the unit has."""
    text = INSPECT.read_text()
    assert "libfdk-aac.so" in text
    marker = re.search(r'^MARKER="([^"]+)"', SCRIPT.read_text(), re.M).group(1)
    assert marker in text, "inspect-image.sh must refuse an image that carries the AAC marker"
