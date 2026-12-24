"""
What tells one Milō server from another, for the "Another Milō detected" takeover.

Two servers on one LAN show the same full-screen takeover, each with the button
that erases it and makes it a speaker (frontend HostnameConflictView). A name and
an address say nothing about which box is which, nor which one the household has
been using. So each unit answers, about itself:

- `in_service_since` — when this card first ran Milō with a synchronized clock
  (`IN_SERVICE_SINCE_FILE`). Not the uptime: every Milō update reboots the unit,
  and after a power cut both units read the same.
- `set_up`, `speakers`, `audio_card` — what erasing it would lose: a unit whose
  setup is done, with satellites attached, is the one in use.
- `ethernet` — whether it can become a speaker at all: role detection probes
  the LAN over a wired link only, so the takeover offers the conversion to a
  unit that has one.

`summary()` is this unit's answer (`GET /api/system/identity`), and
`other_summary()` asks the other server of the conflict for its own, over the
LAN (`GET /api/system/other-milo`), at the address the conflict check browsed.

`ask_other()` relays a setup reset or a shutdown to that same address, so the
owner can act on either unit from whichever screen is in front of them. Only
that address: the browser names an action, never a host, so the relay cannot
be pointed anywhere else.
"""
import asyncio
import contextlib
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import aiohttp

from backend.config.constants import IN_SERVICE_SINCE_FILE
from backend.hardware.registry import AUDIO_CARDS
from backend.shared.background import BackgroundTaskSet

logger = logging.getLogger(__name__)

# Present once systemd-timesyncd has synchronized the clock since boot
# (systemd-timesyncd.service(8)); the Pi has no RTC to trust before that.
TIMESYNC_SYNCHRONIZED = Path("/run/systemd/timesync/synchronized")

# How often the stamp is retried while the clock is not synchronized yet.
STAMP_RETRY_S = 60.0

# The other unit is on the same LAN: an answer slower than this is no answer,
# and the takeover shows the other unit by name and address alone.
OTHER_MILO_TIMEOUT_S = 3.0

# The routes of the other unit a relay may call: the same two its own screen
# has (`api/system.py`), served by every release.
OTHER_MILO_ACTIONS = frozenset({"reset-setup", "shutdown"})


class OtherMiloUnreachable(Exception):
    """No other server to relay to, or it did not accept the action.

    `status_code` is what the relay route answers: 409 with no conflict (or no
    address) to act on, the other unit's own refusal when it refused (its 409
    while a Milō update holds it), 502 when it did not answer.
    """

    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


class UnitIdentityService:
    """This unit's identity summary, and the other conflicting server's."""

    def __init__(
        self,
        settings_service,
        hardware_service,
        client_registry_service,
        hostname_conflict_service,
        network_service=None,
        marker: Path = IN_SERVICE_SINCE_FILE,
        synchronized: Path = TIMESYNC_SYNCHRONIZED,
    ):
        self._settings = settings_service
        self._hardware = hardware_service
        self._registry = client_registry_service
        self._conflict = hostname_conflict_service
        self._network = network_service
        self._marker = Path(marker)
        self._synchronized = Path(synchronized)
        self._bg = BackgroundTaskSet(logger, "unit_identity")

    async def initialize(self) -> bool:
        """Stamp the in-service date, now or once the clock is synchronized."""
        if not await asyncio.to_thread(self._marker.exists):
            self._bg.spawn(self._stamp_when_synchronized(), label="in_service_stamp")
        return True

    async def cleanup(self) -> None:
        await self._bg.cancel_all()

    async def _stamp_when_synchronized(self) -> None:
        while True:
            try:
                if await self._try_stamp():
                    return
            except Exception as exc:
                logger.error("Could not record the in-service date: %s", exc)
            await asyncio.sleep(STAMP_RETRY_S)

    async def _try_stamp(self) -> bool:
        """True once the marker exists — written here or found there."""
        if not await asyncio.to_thread(self._synchronized.exists):
            return False
        stamp = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

        def write() -> bool:
            # On the card before it has its name: a power cut right after the
            # first synchronization would otherwise leave an empty file, which
            # is never written again. `link`: never over a stamp already there.
            tmp = self._marker.with_name(self._marker.name + ".tmp")
            try:
                with open(tmp, "w") as f:
                    f.write(stamp + "\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.link(tmp, self._marker)
            except FileExistsError:
                return False
            finally:
                tmp.unlink(missing_ok=True)
            return True

        if await asyncio.to_thread(write):
            logger.info("In service since %s (first start with a synchronized clock)", stamp)
        return True

    async def in_service_since(self) -> Optional[str]:
        """The stamp, or None before it is written or when it does not parse."""
        try:
            text = (await asyncio.to_thread(self._marker.read_text)).strip()
        except FileNotFoundError:
            return None
        except OSError as exc:
            logger.warning("Could not read %s: %s", self._marker, exc)
            return None
        try:
            datetime.fromisoformat(text)
        except ValueError:
            # Left in place: rewriting it would date the unit from today.
            logger.warning("%s holds no date (%r); the in-service date is not shown", self._marker, text[:40])
            return None
        return text

    async def summary(self) -> Dict[str, Any]:
        """What this unit holds: when it went into service, whether its setup
        is done, how many speakers it drives, its audio card, and whether it
        has the wired link a conversion to a speaker needs."""
        audio_id = self._hardware.get_audio_id() if self._hardware is not None else None
        card = AUDIO_CARDS.get(audio_id) if audio_id and audio_id != "none" else None
        speakers = 0
        if self._registry is not None:
            speakers = sum(1 for c in self._registry.get_all_clients().values() if not c.is_local)
        return {
            "in_service_since": await self.in_service_since(),
            "set_up": bool(await self._settings.get_setting("setup_completed")),
            "speakers": speakers,
            "audio_card": card["label"] if card else None,
            "ethernet": await self._ethernet_connected(),
        }

    async def _ethernet_connected(self) -> bool:
        """False when the link cannot be read: the takeover then offers no
        conversion, rather than one that would leave the unit a server."""
        if self._network is None:
            return False
        try:
            status = await self._network.get_network_status()
        except Exception as exc:
            logger.warning("Could not read the Ethernet link for the identity: %s", exc)
            return False
        return bool(status.ethernet.connected)

    async def other_summary(self) -> Optional[Dict[str, Any]]:
        """The other server of a hostname conflict: its name and address as
        browsed, and its own summary when it answers. None outside a conflict."""
        other = self._conflict.other_milo if self._conflict is not None else None
        if other is None:
            return None
        name, address = other
        return {"name": name, "ip": address, "identity": await self._ask(address) if address else None}

    async def _ask(self, address: str) -> Optional[Dict[str, Any]]:
        url = f"http://{address}/api/system/identity"
        timeout = aiohttp.ClientTimeout(total=OTHER_MILO_TIMEOUT_S)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session, session.get(url) as response:
                if response.status != 200:
                    # A release before this route answers 404: shown by name only.
                    logger.info("The other Milō at %s answered %s to its identity", address, response.status)
                    return None
                body = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            logger.warning("The other Milō at %s did not say what it holds: %s", address, exc)
            return None
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            return None
        with contextlib.suppress(TypeError, ValueError):
            return {
                "in_service_since": data.get("in_service_since"),
                "set_up": bool(data.get("set_up")),
                "speakers": int(data.get("speakers") or 0),
                "audio_card": data.get("audio_card"),
                # A release before the field says nothing: no conversion offered.
                "ethernet": data.get("ethernet") is True,
            }
        return None

    async def ask_other(self, action: str) -> None:
        """Send `POST /api/system/<action>` to the other server of the conflict.

        Raises OtherMiloUnreachable when there is none to ask, or it did not
        accept: the caller says so, and nothing was done here either way.
        """
        if action not in OTHER_MILO_ACTIONS:
            raise ValueError(f"not a relayed action: {action}")
        other = self._conflict.other_milo if self._conflict is not None else None
        if other is None or not other[1]:
            raise OtherMiloUnreachable("No other Milō to reach on this network", 409)
        name, address = other
        url = f"http://{address}/api/system/{action}"
        timeout = aiohttp.ClientTimeout(total=OTHER_MILO_TIMEOUT_S)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session, session.post(url) as response:
                if response.status == 200:
                    logger.info("Asked the other Milō %s (%s) for %s", name, address, action)
                    return
                detail = await self._refusal(response)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise OtherMiloUnreachable(f"{name} ({address}) did not answer: {exc or type(exc).__name__}", 502) from exc
        status = response.status if 400 <= response.status < 500 else 502
        raise OtherMiloUnreachable(f"{name} ({address}) refused {action}: {detail}", status)

    @staticmethod
    async def _refusal(response) -> str:
        """The other unit's own words for a refusal, else its status."""
        with contextlib.suppress(aiohttp.ClientError, ValueError):
            body = await response.json(content_type=None)
            if isinstance(body, dict) and isinstance(body.get("detail"), str):
                return body["detail"]
        return f"HTTP {response.status}"
