"""The satellite app's half of the boot counter (/usr/local/bin/milo-boot-count).

At every boot of an A/B slot, milo-boot-count counts the boots that never
reached the app and, past three in a row, makes the firmware boot the other
system slot. This app reached it once it has held HOLD_S after listening:
`record_boot_held` writes this boot's id into OK_FILE, as milo-client, beside
the server's own (backend/core/system/boot_count.py), which the counter reads
too. FELL_BACK_FILE is what the counter leaves here when it fell back; the
server reads it through /status.

Held equal to milo-boot-count by backend/tests/test_boot_count.py.
"""
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

OK_FILE = "/var/lib/milo-client/boot-ok"
FELL_BACK_FILE = "/var/lib/milo-client/system-fallback.json"
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"


def record_boot_held() -> None:
    """Say that this boot reached the app. Blocking."""
    try:
        boot = Path(BOOT_ID_PATH).read_text().strip()
    except OSError as e:
        logger.warning(f"This boot's id could not be read, so it is not recorded as held: {e}")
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
        logger.error(f"This boot could not be recorded as held ({path}): {e}")
