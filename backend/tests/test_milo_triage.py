"""The maintainer's log triage (`.claude/skills/milo-triage/`).

What breaks when these fail: the triage hides a fault. It is the one reader of
the logs that is allowed to leave lines out, so what is held here is that a
verdict only covers the lines meeting its condition, that a unit nobody saw
stop excuses nothing, and that a fix that did not hold comes back.
"""
import importlib.util
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.core.system.logs.entries import LogLine

REPO = Path(__file__).resolve().parents[2]
SKILL = REPO / ".claude" / "skills" / "milo-triage"

_spec = importlib.util.spec_from_file_location("milo_triage", SKILL / "triage.py")
triage = importlib.util.module_from_spec(_spec)
sys.modules["milo_triage"] = triage
_spec.loader.exec_module(triage)

SERVER = "milo-snapserver-multiroom.service"
SPEAKER = "client-2/milo-client-snapclient.service"
REFUSED = "(Controller) Error: Connection refused"
T0 = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)
END = T0 + timedelta(hours=8)


def at(minutes: float) -> datetime:
    return T0 + timedelta(minutes=minutes)


def line(minutes: float, message: str, service: str = SPEAKER, level: str = "error") -> LogLine:
    return LogLine(at=at(minutes), level=level, service=service, message=message)


def systemd(minutes: float, verb: str, unit: str = SERVER) -> LogLine:
    return line(minutes, f"{verb} {unit} - A unit.", unit, "info")


def verdict(**changes):
    raw = {"id": "v", "status": "expected", "service": "client-*/milo-client-snapclient.service",
           "pattern": "Connection refused$", "why": "w", "evidence": "e", **changes}
    return triage.parse_verdicts([{k: v for k, v in raw.items() if v is not None}])


def reopened(result):
    return [x.at for _, row in result.reopened for x in row.lines]


def test_a_refusal_is_normal_only_while_the_server_is_down():
    lines = [systemd(10, "Stopping"), systemd(10.1, "Stopped"), line(11, REFUSED),
             systemd(12, "Started"), line(30, REFUSED)]
    down = triage.down_intervals(lines, [(T0 - timedelta(days=1), END)], T0, END)

    result = triage.sort_lines(lines, verdict(while_down=SERVER), down)

    assert reopened(result) == [at(30)]
    assert result.settled["v"] == 1


def test_a_power_cut_takes_its_units_down_until_their_next_start():
    lines = [systemd(1, "Started"), systemd(65, "Started")]
    boots = [(at(0), at(20)), (at(60), END)]

    assert triage.down_intervals(lines, boots, T0, END)[SERVER] == [(at(0), at(1)), (at(20), at(65))]


def test_a_unit_that_starts_only_at_the_next_boot_was_down_all_the_first():
    boots = [(at(0), at(20)), (at(60), END)]

    assert triage.down_intervals([systemd(65, "Started")], boots, T0, END)[SERVER] == [(at(0), at(65))]


def test_a_unit_that_only_stops_in_the_window_was_up_before():
    down = triage.down_intervals([systemd(10, "Stopped")], [(T0 - timedelta(days=1), END)], T0, END)

    assert down[SERVER] == [(at(10), END)]


def test_a_unit_no_line_speaks_of_excuses_nothing():
    lines = [line(5, REFUSED)]
    down = triage.down_intervals(lines, [(T0 - timedelta(days=1), END)], T0, END)

    assert reopened(triage.sort_lines(lines, verdict(while_down=SERVER), down)) == [at(5)]


def test_an_event_excuses_what_is_beside_it_at_any_level():
    lines = [systemd(10, "Stopping"), line(10.01, REFUSED), line(40, REFUSED)]
    beside = {"service": SERVER, "pattern": "^Stopping ", "seconds": 2}

    assert reopened(triage.sort_lines(lines, verdict(beside=beside), {})) == [at(40)]


def test_every_condition_stated_must_hold():
    lines = [systemd(10, "Stopped"), line(10.01, REFUSED), line(20, REFUSED)]
    down = {SERVER: [(at(10), at(30))]}
    beside = {"service": SERVER, "pattern": "^Stopped ", "seconds": 2}

    result = triage.sort_lines(lines, verdict(while_down=SERVER, beside=beside), down)

    assert reopened(result) == [at(20)]


def test_a_daily_bound_counts_episodes_of_one_machine():
    burst = [line(5 + i / 60, REFUSED) for i in range(30)]
    other = [line(m, REFUSED, "client-3/milo-client-snapclient.service") for m in (5, 60, 120)]

    result = triage.sort_lines([*burst, *other], verdict(max_episodes_per_day=2), {})

    assert reopened(result) == [at(5), at(60), at(120)]
    assert result.settled["v"] == 30


def test_a_line_after_its_fix_is_a_regression_and_one_before_is_not():
    fixed = verdict(status="fixed", fixed_at=at(20).isoformat())

    result = triage.sort_lines([line(10, REFUSED), line(30, REFUSED)], fixed, {})

    assert [x.at for _, row in result.regressed for x in row.lines] == [at(30)]


def test_an_open_bug_and_an_unjudged_line_are_both_shown():
    lines = [line(1, REFUSED), line(2, "Something else"), line(3, "Fine", level="info")]

    result = triage.sort_lines(lines, verdict(status="open"), {})

    assert [row.lines[0].message for _, row in result.open] == [REFUSED]
    assert [row.lines[0].message for row in result.new] == ["Something else"]


@pytest.mark.parametrize("changes", [
    {},                                                     # expected, with no bound
    {"status": "fixed"},                                    # fixed, since nobody knows when
    {"status": "fixed", "fixed_at": "2026-12-01T12:00:00"},  # a time in no zone
    {"status": "open", "while_down": SERVER},
    {"max_episodes_per_day": 1, "while_donw": SERVER},      # a condition nothing reads
    {"max_episodes_per_day": 1, "evidence": ""},
    {"max_episodes_per_day": 1, "status": "ignored"},
])
def test_a_verdict_that_hides_more_than_it_says_is_refused(changes):
    with pytest.raises(ValueError):
        verdict(**changes)


def test_the_cause_stands_out_from_what_the_unit_always_says():
    lines = [line(m, "tick", "milo-backend.service", "info") for m in range(0, 480)]
    for start in (100, 200, 300):
        lines += [line(start - 0.02, "switching stream", SERVER, "info"), line(start, "XRUN")]
    row = next(r for r in triage.rows(lines) if r.template == "XRUN")

    found = triage.companions(row, lines)

    assert [(c.template, c.near, c.elsewhere) for c in found] == [("switching stream", 1.0, 0.0)]
    assert found[0].delay < 0


def test_one_message_of_two_speakers_is_one_group():
    lines = [line(1, REFUSED), line(2, REFUSED, "client-3/milo-client-snapclient.service")]

    assert len(triage.rows(lines)) == 1


def test_credentials_are_not_printed(capsys):
    row = triage.rows([line(1, 'msg="Creating initial admin user." password=Hunter2abc user=admin')])[0]

    triage.print_row(row)
    triage.print_show(row, triage.Collected(lines=row.lines), {}, None, T0, END)

    printed = capsys.readouterr().out
    assert "Creating initial admin user." in printed
    assert "Hunter2abc" not in printed


def test_the_shipped_verdicts_load_name_real_units_and_nobody():
    text = (SKILL / "verdicts.json").read_text(encoding="utf-8")
    verdicts = triage.parse_verdicts(json.loads(text))
    assert verdicts

    for found in verdicts:
        for unit in filter(None, (found.while_down, found.beside and found.beside.service)):
            assert (REPO / "system" / unit).is_file(), f"{found.id}: {unit} is no unit of the server"
    # The file is published: no address, no MAC, no tailnet or mail host.
    assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b|\b([0-9a-f]{2}:){5}[0-9a-f]{2}\b|\.ts\.net|@", text, re.I)
