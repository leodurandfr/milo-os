#!/usr/bin/env python3
"""The maintainer's triage of a unit's logs. Run on the unit, from anywhere:

    venv/bin/python .claude/skills/milo-triage/triage.py scan [--since 7d]
    venv/bin/python .claude/skills/milo-triage/triage.py show <id> [--since 7d]

`scan` lists every group of warnings and errors that no verdict accounts for;
`show` gathers the evidence on one of them. Both only read: the journal,
errors.log, each speaker's journal (the logs page's own collection,
`core/system/logs/collect.py`), systemd and the Pi's throttling state.

Judgements live in `verdicts.json`, beside this file. A verdict never hides a
message: it hides the *lines* that meet the condition it states. The line that
falls outside (a refused connection while the server was up) comes back as
REOPENED, and one logged after its fix as REGRESSED.

Lines are read unredacted, on the unit. Only credentials are masked, here,
because what this prints ends up in a conversation.
"""
import argparse
import asyncio
import bisect
import hashlib
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from backend.config.constants import ERROR_LOG_FILE  # noqa: E402
from backend.core.system.diagnostic.satellite import labels_for  # noqa: E402
from backend.core.system.logs import throttling  # noqa: E402
from backend.core.system.logs.collect import Collected, collect  # noqa: E402
from backend.core.system.logs.entries import LEVEL_RANK, LogLine  # noqa: E402
from backend.core.system.logs.grouping import template  # noqa: E402
from backend.core.system.logs.satellites import SatelliteTarget  # noqa: E402

VERDICTS_FILE = Path(__file__).with_name("verdicts.json")
SETTINGS_FILE = Path("/var/lib/milo/settings.json")

# Lines closer than this are one episode: a client that retries every second
# for a minute failed once, not sixty times.
EPISODE_GAP = timedelta(seconds=60)
# A daemon's peers notice its stop and its return a little after systemd says so.
DOWN_MARGIN = timedelta(seconds=5)
# Every level of `milo-*`, for the lifecycle of the units and what surrounds an
# event: far above a week (about 17 000 entries), and a read that reaches it
# is reported.
JOURNAL_CAP = 200_000
# What `show` compares: the seconds around an episode, and the same seconds
# this far away, where the same messages should be rarer if they matter.
NEAR = timedelta(seconds=5)
CONTROL_OFFSETS = tuple(timedelta(minutes=m) for m in (-30, -10, 10, 30))

STATUSES = ("expected", "fixed", "open")
_WINDOW = re.compile(r"^(\d+)([mhd])$")
_LIFECYCLE = re.compile(r"^(Started|Stopping|Stopped) (?P<unit>milo-[\w@.-]+\.service)\b")
_SPEAKER = re.compile(r"^client-\d+/")
_LOGRUS_HEAD = re.compile(r'^time="[^"]*" level=\w+ ')
_CREDENTIAL = re.compile(
    r"(?i)\b([\w-]*(?:password|passwd|passphrase|secret|token|psk|api[_-]?key)\"?\s*[=:]\s*\"?|bearer\s+)([^\s\",;&]+)"
)


# --------------------------------------------------------------------------- #
# Verdicts
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Beside:
    """An event a line is expected beside: at most `seconds` before or after."""
    service: str
    pattern: "re.Pattern[str]"
    seconds: float


@dataclass(frozen=True)
class Verdict:
    id: str
    status: str
    service: str
    pattern: "re.Pattern[str]"
    why: str
    evidence: str
    while_down: Optional[str] = None
    beside: Optional[Beside] = None
    max_episodes_per_day: Optional[int] = None
    fixed_at: Optional[datetime] = None

    def matches(self, line: LogLine) -> bool:
        return (
            fnmatchcase(line.service, self.service)
            and self.pattern.search(line.message.split("\n", 1)[0]) is not None
        )


_KEYS = {"id", "status", "service", "pattern", "why", "evidence",
         "while_down", "beside", "max_episodes_per_day", "fixed_at"}


def parse_verdicts(raw: Sequence[dict]) -> List[Verdict]:
    """Refuses a verdict that would hide more than it says: an `expected` with
    no bound, a key nothing reads."""
    verdicts: List[Verdict] = []
    for item in raw:
        name = item.get("id", "?")
        unknown = set(item) - _KEYS
        missing = {"id", "status", "service", "pattern", "why", "evidence"} - {k for k, v in item.items() if v}
        if unknown or missing:
            raise ValueError(f"verdict {name}: unknown keys {sorted(unknown)}, missing {sorted(missing)}")
        if item["status"] not in STATUSES:
            raise ValueError(f"verdict {name}: status {item['status']!r} is none of {STATUSES}")
        bounded = any(item.get(k) for k in ("while_down", "beside", "max_episodes_per_day"))
        if (item["status"] == "expected") != bool(bounded):
            raise ValueError(f"verdict {name}: while_down, beside or max_episodes_per_day "
                             "goes with `expected`, and only with it")
        if (item["status"] == "fixed") != bool(item.get("fixed_at")):
            raise ValueError(f"verdict {name}: fixed_at goes with `fixed`, and only with it")
        fixed_at = datetime.fromisoformat(item["fixed_at"]) if item.get("fixed_at") else None
        if fixed_at is not None and fixed_at.tzinfo is None:
            raise ValueError(f"verdict {name}: fixed_at needs its offset")
        if name in {v.id for v in verdicts}:
            raise ValueError(f"verdict {name}: declared twice")
        beside = item.get("beside")
        if beside:
            beside = Beside(beside["service"], re.compile(beside["pattern"]), float(beside["seconds"]))
        verdicts.append(Verdict(**{
            **item, "pattern": re.compile(item["pattern"]), "fixed_at": fixed_at, "beside": beside,
        }))
    return verdicts


def load_verdicts(path: Path = VERDICTS_FILE) -> List[Verdict]:
    return parse_verdicts(json.loads(path.read_text(encoding="utf-8")))


# --------------------------------------------------------------------------- #
# What happened, from the lines
# --------------------------------------------------------------------------- #

Interval = Tuple[datetime, datetime]


def episodes(times: Iterable[datetime]) -> List[Interval]:
    out: List[Interval] = []
    for at in sorted(times):
        if out and at - out[-1][1] <= EPISODE_GAP:
            out[-1] = (out[-1][0], at)
        else:
            out.append((at, at))
    return out


def down_intervals(
    lines: Iterable[LogLine], boots: Sequence[Interval], since: datetime, until: datetime,
) -> Dict[str, List[Interval]]:
    """When each server unit was down, from systemd's own lines about it.

    A boot starts with every unit down, and its end takes down whatever was
    still up, a power cut that logged no stop included. A unit whose first line
    in the window is a stop was up until then; one with no line at all is
    unknown, and absent from the answer: nothing is excused on its account."""
    changes: Dict[str, List[Tuple[datetime, bool]]] = defaultdict(list)
    for line in lines:
        found = _LIFECYCLE.match(line.message)
        # Only systemd's line about the unit it is filed under.
        if found and found.group("unit") == line.service:
            changes[line.service].append((line.at, line.message.startswith("Started")))
    out: Dict[str, List[Interval]] = {}
    for unit, seen in changes.items():
        events = sorted([
            *seen,
            *((start, False) for start, _ in boots if start >= since),
            *((end, False) for _, end in boots[:-1] if end > since),
        ])
        down_from = since if events[0][1] else None
        spans: List[Interval] = []
        for at, up in events:
            if up and down_from is not None:
                spans.append((down_from, at))
                down_from = None
            elif not up and down_from is None:
                down_from = at
        if down_from is not None:
            spans.append((down_from, until))
        out[unit] = spans
    return out


@dataclass
class Row:
    """One message, every speaker's lines together."""
    id: str
    service: str
    template: str
    lines: List[LogLine] = field(default_factory=list)

    @property
    def level(self) -> str:
        return max((line.level for line in self.lines), key=LEVEL_RANK.__getitem__)


@dataclass
class Sorted:
    new: List[Row]
    reopened: List[Tuple[Verdict, Row]]
    regressed: List[Tuple[Verdict, Row]]
    open: List[Tuple[Verdict, Row]]
    # Lines a verdict accounts for, by verdict id.
    settled: Counter
    unmatched: List[str]


def faults(lines: Iterable[LogLine]) -> List[LogLine]:
    return [line for line in lines if LEVEL_RANK[line.level] >= LEVEL_RANK["warning"]]


def row_key(line: LogLine) -> Tuple[str, str]:
    return _SPEAKER.sub("client-*/", line.service), template(line.message)


def row_id(key: Tuple[str, str]) -> str:
    return hashlib.sha256("\n".join(key).encode()).hexdigest()[:8]


def rows(lines: Iterable[LogLine]) -> List[Row]:
    out: Dict[Tuple[str, str], Row] = {}
    for line in lines:
        key = row_key(line)
        out.setdefault(key, Row(row_id(key), *key)).lines.append(line)
    for row in out.values():
        row.lines.sort(key=lambda line: line.at)
    return sorted(out.values(), key=lambda r: (LEVEL_RANK[r.level], r.lines[-1].at), reverse=True)


def outside(
    verdict: Verdict, lines: List[LogLine], down: Dict[str, List[Interval]], everything: Sequence[LogLine],
) -> List[LogLine]:
    """The lines an `expected` verdict does not cover: every condition it
    states must hold. `everything` is every line, at every level."""
    out: List[LogLine] = []
    if verdict.beside:
        event, reach = verdict.beside, timedelta(seconds=verdict.beside.seconds)
        moments = sorted(
            x.at for x in everything
            if fnmatchcase(x.service, event.service) and event.pattern.search(x.message)
        )
        out += [
            line for line in lines
            if bisect.bisect_left(moments, line.at - reach) == bisect.bisect_right(moments, line.at + reach)
        ]
    if verdict.while_down:
        spans = down.get(verdict.while_down, [])
        out += [
            line for line in lines
            if not any(a - DOWN_MARGIN <= line.at <= b + DOWN_MARGIN for a, b in spans)
        ]
    if verdict.max_episodes_per_day:
        # Per machine: three speakers restarted together are not one that restarts
        # three times. A day over its bound comes back whole, not its tail.
        days: Dict[Tuple[str, object], List[LogLine]] = defaultdict(list)
        for line in lines:
            days[line.service, line.at.astimezone().date()].append(line)
        out += [
            line for day in days.values()
            if len(episodes(x.at for x in day)) > verdict.max_episodes_per_day
            for line in day
        ]
    return list({id(line): line for line in out}.values())


def sort_lines(
    everything: Sequence[LogLine], verdicts: Sequence[Verdict], down: Dict[str, List[Interval]],
) -> Sorted:
    """Each warning and error under the first verdict that matches it, or none."""
    claimed: Dict[str, List[LogLine]] = defaultdict(list)
    free: List[LogLine] = []
    for line in faults(everything):
        verdict = next((v for v in verdicts if v.matches(line)), None)
        (free if verdict is None else claimed[verdict.id]).append(line)
    result = Sorted(rows(free), [], [], [], Counter(), [v.id for v in verdicts if v.id not in claimed])
    for verdict in verdicts:
        mine = claimed.get(verdict.id, [])
        if verdict.status == "open":
            result.open += [(verdict, row) for row in rows(mine)]
            continue
        if verdict.status == "fixed":
            back, target = [x for x in mine if x.at > verdict.fixed_at], result.regressed
        else:
            back, target = outside(verdict, mine, down, everything), result.reopened
        target += [(verdict, row) for row in rows(back)]
        if len(mine) > len(back):
            result.settled[verdict.id] = len(mine) - len(back)
    return result


# --------------------------------------------------------------------------- #
# What surrounds it
# --------------------------------------------------------------------------- #

@dataclass
class Companion:
    service: str
    template: str
    near: float
    elsewhere: float
    # Seconds from the episode's start to the companion, median.
    delay: float


def companions(row: Row, lines: Sequence[LogLine]) -> List[Companion]:
    """The messages found around the episodes of `row` more than around the
    same clock moments minutes away: what a cause, or a common cause, looks
    like. A message as frequent elsewhere is only what a unit always says."""
    starts = [start for start, _ in episodes(line.at for line in row.lines)]
    ordered = sorted(lines, key=lambda line: line.at)
    times = [line.at for line in ordered]
    own = (row.service, row.template)

    def around(moments: Sequence[datetime]) -> Dict[Tuple[str, str], List[float]]:
        seen: Dict[Tuple[str, str], List[float]] = defaultdict(list)
        for moment in moments:
            here: Dict[Tuple[str, str], float] = {}
            first, last = bisect.bisect_left(times, moment - NEAR), bisect.bisect_right(times, moment + NEAR)
            for line in ordered[first:last]:
                key = row_key(line)
                if key != own:
                    here.setdefault(key, (line.at - moment).total_seconds())
            for key, delay in here.items():
                seen[key].append(delay)
        return seen

    near = around(starts)
    # A control moment inside another episode would count the cause against itself.
    controls = [
        moment for start in starts for offset in CONTROL_OFFSETS
        if all(abs((moment := start + offset) - other) > 2 * NEAR for other in starts)
    ]
    far = around(controls)
    out = [
        Companion(
            *key, near=len(delays) / len(starts),
            elsewhere=len(far.get(key, ())) / len(controls) if controls else 0.0,
            delay=sorted(delays)[len(delays) // 2],
        )
        for key, delays in near.items()
    ]
    return sorted(
        (c for c in out if c.near > 2 * c.elsewhere), key=lambda c: c.near - c.elsewhere, reverse=True,
    )


# --------------------------------------------------------------------------- #
# Reading the unit
# --------------------------------------------------------------------------- #

def speakers(settings: dict) -> Tuple[List[SatelliteTarget], Dict[str, str]]:
    """Every speaker of the registry, asked whether or not it shows online
    (one that is off costs the 2 s connect timeout), and its room name."""
    clients = [
        SimpleNamespace(mac_id=mac, ip=c.get("ip"), name=c.get("name") or mac, is_local=c.get("ip") == "127.0.0.1")
        for mac, c in (settings.get("multiroom", {}).get("clients") or {}).items()
    ]
    # The same call as the logs page's, on the same clients: the labels agree.
    labels = labels_for(clients)
    remote = [c for c in clients if not c.is_local and c.ip]
    return (
        [SatelliteTarget(label=labels[c.mac_id], mac_id=c.mac_id, ip=c.ip) for c in remote],
        {labels[c.mac_id]: c.name for c in remote},
    )


async def run(*args: str) -> str:
    proc = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    if proc.returncode:
        raise RuntimeError(f"{args[0]} exited {proc.returncode}: {err.decode(errors='replace').strip()}")
    return out.decode(errors="replace")


async def read_boots() -> List[Interval]:
    return [
        tuple(datetime.fromtimestamp(b[k] / 1e6, timezone.utc) for k in ("first_entry", "last_entry"))
        for b in json.loads(await run("journalctl", "--list-boots", "-o", "json"))
    ]


async def down_all_along(units: Iterable[str]) -> List[str]:
    """Of units that logged no start and no stop in the window, those that are
    down now, and so were from its first second to its last."""
    async def state(unit: str) -> str:
        return (await run("systemctl", "show", unit, "-p", "ActiveState", "--value")).strip()
    units = list(units)
    states = await asyncio.gather(*(state(unit) for unit in units))
    return [unit for unit, now in zip(units, states) if now in ("inactive", "failed")]


async def health() -> List[str]:
    """What a unit can be suffering from without a line in its logs saying so."""
    found = []
    failed = await run("systemctl", "list-units", "--failed", "--plain", "--no-legend")
    found += [f"failed unit: {line.split()[0]}" for line in failed.splitlines() if line.strip()]
    shown = await run("systemctl", "show", "milo-*", "-p", "Id,NRestarts")
    for block in shown.split("\n\n"):
        values = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if int(values.get("NRestarts") or 0):
            found.append(f"{values['Id']} restarted by systemd {values['NRestarts']} times since it was last started")
    power = await throttling.read()
    if isinstance(power, str):
        found.append(f"throttling state unread: {power}")
    else:
        found += [
            f"Pi {c.name}: {'now' if c.now else 'since boot'}"
            for c in power.conditions if c.now or c.since_boot
        ]
    return found


async def read_unit(since: datetime, until: datetime) -> Tuple[Collected, Dict[str, str], List[Interval]]:
    targets, names = speakers(json.loads(SETTINGS_FILE.read_text(encoding="utf-8")))
    collected, boots = await asyncio.gather(
        collect(since=since, until=until, level=None, cap=JOURNAL_CAP,
                error_log=ERROR_LOG_FILE, speakers=targets),
        read_boots(),
    )
    return collected, names, boots


# --------------------------------------------------------------------------- #
# Printing
# --------------------------------------------------------------------------- #

def mask(text: str) -> str:
    return _CREDENTIAL.sub(r"\1<masked>", text)


def cut(text: str, width: int) -> str:
    text = mask(_LOGRUS_HEAD.sub("", text)).replace("\n", " ⏎ ")
    return text if len(text) <= width else text[:width - 1] + "…"


def when(at: datetime) -> str:
    return at.astimezone().strftime("%m-%d %H:%M:%S")


def print_row(row: Row, note: str = "") -> None:
    places = Counter(line.service.split("/", 1)[0] for line in row.lines if "/" in line.service)
    where = f"  ({', '.join(f'{k} ×{n}' for k, n in sorted(places.items()))})" if places else ""
    print(f"[{row.id}] {row.level.upper()} {row.service}  ×{len(row.lines)} in "
          f"{len(episodes(x.at for x in row.lines))} episode(s){where}")
    print(f"    {when(row.lines[0].at)} → {when(row.lines[-1].at)}   {note}".rstrip())
    print(f"    {cut(row.lines[-1].message, 260)}")


def print_coverage(collected: Collected, names: Dict[str, str], since: datetime, until: datetime) -> None:
    print(f"Window {when(since)} → {when(until)}, {len(collected.lines)} lines at every level.")
    if names:
        print("Speakers: " + ", ".join(f"{k} = {v}" for k, v in sorted(names.items())))
    if collected.truncated:
        print("INCOMPLETE: a journal read reached its cap; use a shorter --since.")
    for item in collected.not_collected:
        print(f"NOT READ: {item.source}: {item.reason}")


def print_scan(result: Sorted, verdicts: Sequence[Verdict], found: Sequence[str]) -> None:
    for line in found:
        print(f"HEALTH: {line}")
    for title, pairs in (
        ("REGRESSED: logged again after its fix", result.regressed),
        ("REOPENED: outside the condition its verdict states", result.reopened),
        ("NEW: no verdict", [(None, row) for row in result.new]),
        ("OPEN: known, not fixed", result.open),
    ):
        print(f"\n## {title} ({len(pairs)})")
        for verdict, row in pairs:
            print_row(row, f"verdict {verdict.id}" if verdict else "")
    print(f"\n## Settled: {sum(result.settled.values())} lines hidden by {len(result.settled)} verdict(s)")
    for name, count in result.settled.most_common():
        print(f"    {name} ×{count}")
    if result.unmatched:
        print(f"Verdicts nothing matched in this window: {', '.join(result.unmatched)}")


def print_show(
    row: Row, collected: Collected, down: Dict[str, List[Interval]], verdict: Optional[Verdict],
    since: datetime, until: datetime,
) -> None:
    spans = episodes(line.at for line in row.lines)
    print_row(row, f"verdict {verdict.id} ({verdict.status}): {verdict.why}" if verdict else "no verdict")
    print(f"\nWhole newest line:\n{mask(row.lines[-1].message)}")
    ends = Counter(cut(x.message.rsplit("\n", 1)[-1], 200) for x in row.lines if "\n" in x.message)
    if len(ends) > 1:
        print("\nDIFFERENT ENDS under one first line, likely different faults:")
        for text, count in ends.most_common():
            print(f"    ×{count} {text}")
    days = Counter(start.astimezone().strftime("%m-%d") for start, _ in spans)
    print("\nEpisodes per day: " + ", ".join(f"{d} ×{n}" for d, n in sorted(days.items())))
    # A unit started on demand (a source, a oneshot) is down most of the time,
    # and says nothing by being down at that moment.
    usually_up = {
        unit: gaps for unit, gaps in down.items()
        if sum((b - a for a, b in gaps), timedelta()) < (until - since) / 2
    }
    print("Latest episodes:")
    for start, end in spans[-12:]:
        inside = [u for u, s in sorted(usually_up.items())
                  if any(a - DOWN_MARGIN <= start <= b + DOWN_MARGIN for a, b in s)]
        lasted = (end - start).total_seconds()
        print(f"    {when(start)}" + (f" for {lasted:.0f} s" if lasted else "")
              + (f"   while down: {', '.join(inside)}" if inside else ""))
    print(f"\nWhat is found within {NEAR.seconds} s of an episode more than minutes away "
          "(share of episodes | share elsewhere | delay). A lead, not a proof:")
    for c in companions(row, collected.lines)[:20]:
        print(f"    {c.near:4.0%} | {c.elsewhere:4.0%} | {c.delay:+5.1f} s  {c.service}: {cut(c.template, 150)}")
    start = spans[-1][0]
    print("\nAround the latest episode, every service:")
    around = [x for x in collected.lines if start - 2 * NEAR <= x.at <= start + 2 * NEAR]
    for line in around[:80]:
        print(f"    {when(line.at)}.{line.at.microsecond // 1000:03d} {line.level[0].upper()} "
              f"{line.service}: {cut(line.message, 200)}")
    if len(around) > 80:
        print(f"    … {len(around) - 80} more")


def window(text: str) -> timedelta:
    found = _WINDOW.match(text)
    if not found or not int(found.group(1)):
        raise argparse.ArgumentTypeError("a number and m, h or d: 30m, 24h, 7d")
    return timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[found.group(2)]: int(found.group(1))})


async def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    commands = parser.add_subparsers(dest="command", required=True)
    scan = commands.add_parser("scan", help="what no verdict accounts for")
    show = commands.add_parser("show", help="the evidence on one group")
    show.add_argument("id")
    for command in (scan, show):
        command.add_argument("--since", type=window, default=timedelta(days=7), help="default 7d")
    args = parser.parse_args(argv)

    verdicts = load_verdicts()
    until = datetime.now(timezone.utc)
    since = until - args.since
    collected, names, boots = await read_unit(since, until)
    # Before the journal begins nothing is known, up or down.
    since = max(since, boots[0][0]) if boots else since
    down = down_intervals(collected.lines, boots, since, until)
    silent = {v.while_down for v in verdicts if v.while_down and v.while_down not in down}
    down.update({unit: [(since, until)] for unit in await down_all_along(silent)})
    print_coverage(collected, names, since, until)
    if args.command == "scan":
        print_scan(sort_lines(collected.lines, verdicts, down), verdicts, await health())
        return 0
    row = next((r for r in rows(faults(collected.lines)) if r.id == args.id), None)
    if row is None:
        print(f"No warning or error {args.id} in this window.")
        return 1
    print_show(row, collected, down, next((v for v in verdicts if v.matches(row.lines[-1])), None),
               since, until)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
