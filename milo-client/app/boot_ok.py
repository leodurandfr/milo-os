"""The satellite app's half of the boot counter (/usr/local/bin/milo-boot-count).

At every boot of an A/B slot, milo-boot-count counts the boots that never
reached the app and, past three in a row, makes the firmware boot the other
system slot. This app reached it as soon as it listens:
`record_boot_reached` writes this boot's id into OK_FILE, as milo-client, beside
the server's own (backend/core/system/boot_count.py), which the counter reads
too. FELL_BACK_FILE is what the counter leaves here when it fell back:
`report_fallback` says it once in this app's log.

Held equal to milo-boot-count by backend/tests/test_boot_count.py.
"""
import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

OK_FILE = "/var/lib/milo-client/boot-ok"
FELL_BACK_FILE = "/var/lib/milo-client/system-fallback.json"
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"


def record_boot_reached() -> None:
    """Say that this boot reached the app. Blocking."""
    try:
        boot = Path(BOOT_ID_PATH).read_text().strip()
    except OSError as e:
        logger.warning(f"This boot's id could not be read, so it is not recorded as reached: {e}")
        return
    path = Path(OK_FILE)
    temp = path.with_name(f"{path.name}.new")
    try:
        with open(temp, "w") as f:
            f.write(f"{boot}\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as e:
        logger.error(f"This boot could not be recorded as reached ({path}): {e}")


def report_fallback() -> None:
    """Say once that this unit was sent to its other system slot, whose sound
    card overlay and passwords are those of the day it was left. Blocking."""
    path = Path(FELL_BACK_FILE)
    try:
        record = json.loads(path.read_text())
        path.unlink()
    except FileNotFoundError:
        return
    except (OSError, ValueError) as e:
        logger.warning(f"The system fallback record could not be read: {e}")
        return
    logger.error(
        f"{record['failed_boots']} boots in a row did not reach the app on system p{record['from_root']}: "
        f"this speaker runs p{record['to_root']}, with the sound card and the passwords it had when it was left"
    )
