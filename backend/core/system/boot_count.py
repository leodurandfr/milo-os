# backend/core/system/boot_count.py
"""The backend's half of the boot counter (rootfs/usr/local/bin/milo-boot-count).

At every boot of an A/B slot, milo-boot-count counts the boots that never
reached the app and, at MAX_FAILED_BOOTS in a row, makes the firmware boot the
other slot. A boot reached the app when the app wrote that boot's id into its
own file once it had held HOLD_S after listening: `record_boot_held`, called
by main.py, as the backend's own user, so no grant is needed. A satellite's app
writes its own (milo-client/app/boot_ok.py).

When the counter fell back, it leaves FELL_BACK_FILE here, owned by milo: the
banner reads it (`read_fallback`) and offers Repair, until it is closed
(`dismiss_fallback`) or the slot it names is no longer the one that runs.

The names are restated in milo-boot-count, held equal by tests/test_boot_count.py.
"""
import json
import logging
import os
from pathlib import Path
from typing import Optional

from backend.core.updates.helpers import fsync_directory

logger = logging.getLogger(__name__)

OK_FILE = "/var/lib/milo/boot-ok"
FELL_BACK_FILE = "/var/lib/milo/system-fallback.json"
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
        fsync_directory(path.parent)
    except OSError as e:
        # The next boot then counts this one as failed: three in a row and the
        # other slot runs. Said at error, since it can only be a full card.
        logger.error(f"This boot could not be recorded as held ({path}): {e}")


def read_fallback(running_root: Optional[int]) -> Optional[dict]:
    """`{"from_root", "to_root", "failed_boots", "at"}` while the slot the
    counter fell back to runs, else None — a record about another slot is
    dropped. Blocking."""
    path = Path(FELL_BACK_FILE)
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        logger.warning(f"The system fallback record could not be read: {e}")
        return None
    if not isinstance(record, dict) or record.get("to_root") != running_root:
        dismiss_fallback()
        return None
    return {key: record.get(key) for key in ("from_root", "to_root", "failed_boots", "at")}


def dismiss_fallback() -> bool:
    """Drop the record; True when there was one. Blocking."""
    try:
        Path(FELL_BACK_FILE).unlink()
    except FileNotFoundError:
        return False
    except OSError as e:
        logger.warning(f"The system fallback record could not be removed: {e}")
        return False
    return True
