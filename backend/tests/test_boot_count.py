"""The boot counter: the fallback of a committed system slot that breaks later.

`milo-boot-count` counts, at each boot of an A/B slot, the boots that never
reached the app, and past MAX_FAILED_BOOTS in a row makes the firmware boot the
other slot (`milo-system-update fall-back`). What breaks when these fail: a
committed slot that stopped starting stays the one the firmware boots, for
good (no fallback); or a unit that works is sent to its other slot (a count
that never resets), or between two broken slots for ever (a fallback that
repeats).
"""
import json
import os
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
COUNTER = REPO / "rootfs" / "usr" / "local" / "bin" / "milo-boot-count"


def _load(path: Path, name: str):
    module = types.ModuleType(name)
    module.__file__ = str(path)
    exec(compile(path.read_text(), str(path), "exec"), module.__dict__)  # noqa: S102 -- our own program
    return module


mbc = _load(COUNTER, "milo_boot_count")


class Unit:
    """An A/B slot booting: its root, its boot id, the firmware's tryboot
    flag, the count on data, and each app's record of the boot it held in."""

    def __init__(self, tmp_path, monkeypatch, root=6):
        self.tmp = tmp_path
        etc = tmp_path / "etc"
        etc.mkdir()
        (etc / "slot-id").write_text("slot\n")
        self.apps = [tmp_path / "var-lib-milo", tmp_path / "var-lib-milo-client"]
        self.apps[0].mkdir()
        self.state = tmp_path / "boot-count.json"
        self.flag = tmp_path / "tryboot"
        self.cmdline = tmp_path / "cmdline"
        self.boot_id = tmp_path / "boot_id"
        self.helper = []
        self.rebooted = []
        self.helper_code = 0
        for name, value in {
            "SLOT_ID_FILE": str(etc / "slot-id"), "STATE_FILE": str(self.state),
            "SATELLITE_IDENTITY": tuple(
                str(self.apps[1] / os.path.basename(p)) for p in mbc.SATELLITE_IDENTITY),
            "OK_FILES": tuple(str(d / mbc.OK_NAME) for d in self.apps),
            "TRYBOOT_FLAG": str(self.flag), "CMDLINE": str(self.cmdline), "BOOT_ID": str(self.boot_id),
        }.items():
            monkeypatch.setattr(mbc, name, value)
        monkeypatch.setattr(mbc.subprocess, "run", self._run)
        monkeypatch.setattr(mbc.os, "execv", lambda path, argv: self.rebooted.append(argv))
        monkeypatch.setattr(mbc.os, "sync", lambda: None)
        monkeypatch.setattr(mbc.os, "chown", lambda *a: None)
        self.boots = 0
        self.on(root)

    def _run(self, argv, **kwargs):
        self.helper.append(list(argv))
        return types.SimpleNamespace(returncode=self.helper_code, stdout="", stderr="p5 holds no system")

    def on(self, root):
        self.cmdline.write_text(f"console=tty1 root=PARTUUID=55607139-{root:02d} rootwait\n")

    def boot(self, *, tryboot=False, holds=False, app=0):
        """One boot: the counter runs, then, if `holds`, the app records it."""
        self.boots += 1
        boot = f"boot-{self.boots}"
        self.boot_id.write_text(f"{boot}\n")
        self.flag.write_bytes((1 if tryboot else 0).to_bytes(4, "big"))
        assert mbc.main() == 0
        if holds:
            (self.apps[app] / mbc.OK_NAME).write_text(f"{boot}\n")
        return boot

    def count(self):
        return json.loads(self.state.read_text()) if self.state.exists() else None


@pytest.fixture
def unit(tmp_path, monkeypatch):
    return Unit(tmp_path, monkeypatch)


def test_boots_that_reach_the_app_never_fall_back(unit):
    for _ in range(6):
        unit.boot(holds=True)
    assert unit.count()["failed"] == 0
    assert unit.helper == [] and unit.rebooted == []


@pytest.mark.parametrize("app", [0, 1], ids=["backend", "satellite"])
def test_three_boots_that_never_reach_the_app_fall_back_to_the_other_slot(unit, app):
    """The third boot in a row that never reached the app is the last one on
    this slot: the firmware is told to boot the other one, and the unit
    reboots into it. Either app's record resets the count."""
    unit.apps[1].mkdir()
    unit.boot(holds=True, app=app)
    unit.boot()
    unit.boot()
    unit.boot()
    assert unit.helper == [], "two failed boots known, the third still running"
    unit.boot()

    assert unit.helper == [[mbc.SYSTEM_HELPER, "fall-back"]]
    assert unit.rebooted == [["systemctl", "reboot", "--no-block"]]
    assert unit.count() == {"root": 5, "boot": None, "failed": 0, "fell_back_from": 6}
    for directory in unit.apps:
        notice = json.loads((directory / mbc.FELL_BACK_NAME).read_text())
        assert (notice["from_root"], notice["to_root"], notice["failed_boots"]) == (6, 5, 3)


def test_a_satellite_that_falls_back_no_longer_names_the_app_it_left(unit):
    """The app is on the slot, its identity on data: kept, the server reads its
    own payload on a satellite running an older app, and never pushes it."""
    unit.apps[1].mkdir()
    for name in ("app-payload", "app-version"):
        (unit.apps[1] / name).write_text("newest\n")
    for _ in range(3):
        unit.boot()
    assert (unit.apps[1] / "app-payload").exists()
    unit.boot()
    assert unit.rebooted
    assert not (unit.apps[1] / "app-payload").exists()
    assert not (unit.apps[1] / "app-version").exists()


def test_a_boot_that_holds_starts_the_count_over(unit):
    unit.boot()
    unit.boot()
    unit.boot(holds=True)
    unit.boot()
    unit.boot()
    assert unit.helper == []


def test_a_trial_is_not_counted(unit):
    """A trial's way back is its own (the guard, the deadline, the firmware):
    counted, three trials of updates that fail would also send the unit to a
    slot it was never meant to leave."""
    unit.boot(holds=True)
    for _ in range(5):
        unit.boot(tryboot=True)
    assert unit.count()["failed"] == 0
    assert unit.helper == []


def test_another_slot_starts_the_count_over(unit):
    """A system update, a repair: the slot that runs is not the one counted."""
    unit.boot()
    unit.boot()
    unit.on(5)
    unit.boot()
    assert unit.count() == {"root": 5, "boot": "boot-3", "failed": 0}


def test_the_slot_fallen_back_to_is_never_left_for_the_broken_one(unit):
    """Falling back once: a slot fallen back to that fails as well keeps
    running, rather than sending the unit back and forth for ever."""
    unit.boot()
    unit.boot()
    unit.boot()
    unit.boot()
    unit.on(5)
    for _ in range(5):
        unit.boot()

    assert unit.helper == [[mbc.SYSTEM_HELPER, "fall-back"]]
    assert unit.count()["fell_back_from"] == 6


def test_a_slot_fallen_back_to_that_holds_may_fall_back_again_later(unit):
    unit.boot()
    unit.boot()
    unit.boot()
    unit.boot()
    unit.on(5)
    unit.boot(holds=True)
    unit.boot()
    assert "fell_back_from" not in unit.count()


def test_no_system_in_the_other_slot_keeps_this_one(unit):
    unit.helper_code = 1
    for _ in range(4):
        unit.boot()
    assert unit.rebooted == []
    assert not (unit.apps[0] / mbc.FELL_BACK_NAME).exists()


def test_a_card_with_one_system_is_never_counted(unit):
    (unit.tmp / "etc" / "slot-id").unlink()
    unit.boot()
    assert unit.count() is None


def test_the_counter_reads_the_files_the_apps_write():
    """Two programs and an app spell each path: one renamed on a side is an app
    that holds every boot while the counter reads every boot as failed, and a
    working unit sent to its other slot at its third boot."""
    from backend.core.system import boot_count

    satellite = _load(REPO / "milo-client" / "app" / "boot_ok.py", "boot_ok")
    assert mbc.OK_FILES == (boot_count.OK_FILE, satellite.OK_FILE)
    assert all(os.path.basename(path) == mbc.OK_NAME for path in mbc.OK_FILES)
    assert os.path.join(os.path.dirname(boot_count.OK_FILE), mbc.FELL_BACK_NAME) == boot_count.FELL_BACK_FILE
    assert os.path.join(os.path.dirname(satellite.OK_FILE), mbc.FELL_BACK_NAME) == satellite.FELL_BACK_FILE
    assert mbc.BOOT_ID == boot_count.BOOT_ID_PATH == satellite.BOOT_ID_PATH
    updater = (REPO / "milo-client" / "app" / "services" / "app_update.py").read_text()
    for path in mbc.SATELLITE_IDENTITY:
        assert os.path.dirname(path) == os.path.dirname(satellite.OK_FILE)
        assert f'_NAME = "{os.path.basename(path)}"' in updater


# ── the backend's half ───────────────────────────────────────────────────────

@pytest.fixture
def backend(tmp_path, monkeypatch):
    from backend.core.system import boot_count

    monkeypatch.setattr(boot_count, "OK_FILE", str(tmp_path / "boot-ok"))
    monkeypatch.setattr(boot_count, "FELL_BACK_FILE", str(tmp_path / "system-fallback.json"))
    monkeypatch.setattr(boot_count, "BOOT_ID_PATH", str(tmp_path / "boot_id"))
    (tmp_path / "boot_id").write_text("abc-123\n")
    return boot_count


def test_the_backend_records_the_boot_it_held_in(backend, tmp_path):
    backend.record_boot_reached()
    assert (tmp_path / "boot-ok").read_text() == "abc-123\n"


def test_the_fallback_is_shown_while_its_slot_runs_and_dropped_after(backend, tmp_path):
    """Once a repair or an update moved the unit to another slot, the notice
    names a fallback that is over: it goes, rather than offering a repair of a
    system that now runs fine."""
    record = {"from_root": 6, "to_root": 5, "failed_boots": 3, "at": "2026-12-16T10:00:00Z"}
    (tmp_path / "system-fallback.json").write_text(json.dumps(record))

    assert backend.read_fallback(5) == record
    assert backend.read_fallback(6) is None
    assert not (tmp_path / "system-fallback.json").exists()
