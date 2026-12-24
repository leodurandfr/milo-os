---
paths:
  - "backend/core/system/logs/**"
  - "backend/core/system/diagnostic/**"
  - "backend/core/log_handler.py"
  - "frontend/src/views/LogsView.vue"
  - ".claude/skills/milo-triage/**"
  - "backend/tests/test_system_logs.py"
---

# The logs page

**The logs page reads on demand and redacts every line.** `GET /api/system/logs` and `/logs/context` (`core/system/logs/`) read errors.log and its rotations, the `milo-*` journal (and at warning and above only the system services of `LOGS_PAGE_SYSTEM_UNITS` and the kernel; a severity is asked of journalctl, before the cap), each online speaker's own journal over the same window at warning and above (its `GET /diagnostic/journal`) and the Pi's throttling state when asked — one collection (`collect.py`), which the maintainer's triage (`.claude/skills/milo-triage/`, tracked, like `.claude/rules/`) reads too —, nothing in the background, a place that could not be read listed as `not_collected`; every line goes through the diagnostic's Redactor (`DiagnosticService.build_redactor`, told the line's unit) and `strip_public_ipv4` before it is filtered or grouped, because the API is not authenticated and the page is meant to stay publishable. Never a fallback to an unredacted line. The parsing, redaction and grouping run off the event loop, one answer at a time. Held by `tests/test_system_logs.py` and the redaction contract (`tests/contracts/test_diagnostic_redaction.py`).
