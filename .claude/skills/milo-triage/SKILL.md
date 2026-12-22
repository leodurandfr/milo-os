---
name: milo-triage
description: Triage a Milō unit's logs — find the warnings and errors of the server and its speakers that nothing explains yet, prove for each whether it is normal or a bug, make the normal ones quiet, reproduce and fix the bugs. Use when asked to check, analyze or clean up the logs, whether there were errors, whether an error is normal, or whether a fix held.
---

# Milō log triage

The aim is a scan where every line shown deserves attention. There are two ways to miss it: noise nobody judged, and a fault someone called noise. The second is worse, so **a line is a fault until something proves otherwise**, and "it has always done that" proves nothing.

Run this on the unit itself: the journal is there. `hostname` and `systemctl is-active milo-backend` tell you whether you are on one. On a dev host, say so and stop.

```bash
venv/bin/python .claude/skills/milo-triage/triage.py scan --since 7d
venv/bin/python .claude/skills/milo-triage/triage.py show <id> --since 7d
```

Both only read. They print unredacted lines (room names, local addresses), so nothing they print goes into the repository, an issue or a commit without being made generic first.

## 1. Scan

Read the output top to bottom, in this order:

1. **`NOT READ` and `INCOMPLETE`**: what is missing. A speaker that did not answer has not "logged no error". Carry this into the report.
2. **`HEALTH`**: failed units, restarts by systemd, undervoltage. Undervoltage or a restart can explain many groups at once.
3. **REGRESSED**: a fix did not hold. Always first.
4. **REOPENED**: lines outside the condition their verdict states. Either a real fault that looks like the noise, or a condition written too narrowly. Judge the lines, not the verdict; never widen a condition only to make them go away.
5. **NEW**: never judged. The bulk of the work.
6. **OPEN**: known bugs, not fixed.

If there are many NEW groups, take what still happens first (`--since 24h`), then errors before warnings, then what a listener would notice. Several groups are often one event: the same moment, the same count. Judge the event once.

Tell the user the plan when there are more than about ten events: which you take now, which you leave.

## 2. Investigate one event

`show <id>` gives its episodes, which units were down then, which messages surround it more than chance would have it, and every line around the latest one. Then:

- **Read the code that writes the line**, and what calls it. For a third-party daemon, read its source at the version pinned in `dependencies.env`, not from memory.
- **Companions are leads, not causes.** Two messages can share a cause. Order matters: a cause comes before. Check the mechanism in the code.
- **Look at the episodes the lead does not explain.** 85% beside a restart means 15% that are something else.
- **Compare the machines.** The same instant on every speaker points at the server or the source; one speaker alone points at its network, its card or its power.
- **`DIFFERENT ENDS`** means one first line covers several exceptions. Judge each.
- **Check it still applies**: `git log --since=<last occurrence> -- <file>`. The code that logged it may be gone.
- **What did it cost?** Say what a listener heard or saw, or that you do not know. A line with no visible effect can still be a bug, and a retry that succeeds is not automatically fine.

## 3. Judge

Exactly one of these, each with evidence someone else could check again:

| Verdict | It takes |
|---|---|
| **Normal** | The mechanism known, *and* the condition under which it is normal, *and* the counted episodes that meet it |
| **Bug** | The mechanism known, or the fault reproduced |
| **Undetermined** | Anything else. Say what is missing and what would settle it |

Undetermined is a legitimate result. It stays in NEW: write no verdict for it.

## 4a. Normal: make it quiet

In this order; stop at the first that applies.

1. **Remove the cause**, when Milō provokes it: a service stopped in the wrong order, a rule that matches too much, an option missing from a mount.
2. **Fix the level**, when Milō writes the line. Follow the error-handling doctrine in the root `CLAUDE.md`: an expected 404 on an optional asset is `debug`, an ordinary refusal `info`. Lower only the expected case, never the whole call site, and keep the failure beside it at `warning` or `error`. This is the only step that also cleans the Logs page and the live banner.
3. **Write an `expected` verdict**, when the line is a third party's.

Do not silence a daemon with its own log filter: that drops the faults with the noise.

### verdicts.json

Checked in, read by `triage.py`, first match wins. Lines that meet the condition are counted under "Settled", the others come back.

| Key | |
|---|---|
| `id`, `why`, `evidence` | `why` is the mechanism; `evidence` has the date and the numbers |
| `service` | A glob; speakers are `client-*/<unit>` |
| `pattern` | A regex searched in the first line. As narrow as the message allows |
| `status` | `expected`, `fixed` or `open` |

An `expected` verdict states at least one condition. When it states several, all must hold:

| Condition | Normal only… |
|---|---|
| `while_down: "<unit>"` | while that unit of the server is stopped (5 s of margin) |
| `beside: {service, pattern, seconds}` | that close to an event, info lines included. The kernel and system services are only read at warning and above, so their info lines cannot be used |
| `max_episodes_per_day: N` | up to N episodes a day on one machine. The weakest: only when nothing else can be stated, with N taken from what was measured |

`fixed` takes `fixed_at` (ISO, with its offset): when the fix was *running on the unit*, not when it was committed. `open` hides nothing.

No name, address, network or share name in this file: it is published with the repository.

After writing one, scan again over the longest window kept (`--since 15d`) and check two things: it settles the lines you meant, and what it leaves in REOPENED is really something else.

## 4b. Bug: reproduce, fix, verify

1. **Reproduce before you fix.** The reproduction is right when it produces the *same line* (same id in `show`), not merely a failure. Pick the cheapest that can:
   - logic, a payload, an order of events: a failing test, with the outside world modeled as the suite already does (`backend/tests/*_world.py`, `mpv_sim.py`);
   - a daemon, ALSA, a network, a boot: on the unit, by replaying what `show` found just before the episode.
2. **Ask before anything that is heard or felt**: playing or cutting sound, changing the volume, restarting a service, rebooting, touching a speaker. Say what will happen and for how long. Check whether something is playing first (`GET /api/audio/state`). Reading never needs asking.
3. **If it is intermittent, count.** With a fault once in *n* tries, about 3*n* clean tries are needed to say it is gone. Note the rate before the fix.
4. **If it cannot be reproduced**, do not fix it blind. Say what you tried. Adding the one log line that would tell the hypotheses apart is a valid outcome.
5. **Fix the cause**, under the root `CLAUDE.md`: no fallback, no retry laid over it, no level lowered to hide it.
6. **Verify on the unit**, with the fix running there: replay the same trigger, the same number of times, then `scan --since 30m`. A quiet log proves nothing if the trigger was not replayed. An audio-path change also needs the smoke set of `docs/manual/verification-checklist.md`.
7. **Record it** as `fixed`, so that its return is announced. A bug left for later is `open`.

Fix what the user asked to have fixed. When they asked only for an analysis, stop at the diagnosis and propose.

## 5. Report

In the user's language, short, most important first:

- whether the unit is healthy, in one sentence, and what could not be read;
- the bugs: what happens, how often, what it costs, the cause or what is missing to know it, and what was done;
- what was judged normal, one line each, with its condition;
- what is undetermined, or was left for another time. Never let an unjudged group pass for a normal one.

A commit holds one subject: verdicts apart from fixes. `backend/tests/test_milo_triage.py` holds the script and refuses an unbounded or personal verdict; run it after touching either file.
