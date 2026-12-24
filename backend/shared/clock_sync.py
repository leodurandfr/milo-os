"""Whether the wall clock has been set since boot.

A Pi has no battery clock: until systemd-timesyncd's first synchronization
(~35 s into a boot) it reads the time the card last saved, or its image's build
date on a first boot. What is dated from it or judged against it fails
meanwhile: APNs refuses a provider token older than its hour, and TLS a
certificate that is "not yet valid".
"""
from pathlib import Path

# timesyncd's mark is a file in here. A host with no timesyncd (a dev host) has
# no directory, and counts as set.
TIMESYNC_DIR = Path("/run/systemd/timesync")


def clock_synchronized(directory: Path = TIMESYNC_DIR) -> bool:
    """Blocking (two stats of a tmpfs)."""
    return not directory.is_dir() or (directory / "synchronized").exists()
