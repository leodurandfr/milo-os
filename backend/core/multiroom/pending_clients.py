# backend/core/multiroom/pending_clients.py
"""
PendingClientsService — Storage for client devices that have registered
via API but are not yet visible in Snapcast.

Clients register at boot time with their MAC, IP, and hardware status.
They stay in pending storage until:
1. User configures them (name, speaker_type, audio_id)
2. Client reboots with audio configured
3. Snapclient connects → SnapcastWebSocketService transfers pending
   data to ClientRegistryService → entry removed from pending
4. Heartbeat expires → client stops sending registration POSTs;
   background task removes the entry after STALE_TIMEOUT seconds

Each entry also carries `other_server` once the satellite answered this
server's hand-over (core/multiroom/satellite_http.py): True when it refuses
this server's secret, because it answers another server (this one reflashed),
which Multiroom announces with the gesture that moves it. Absent until it was
asked, which is what tells the registration route to ask a configured speaker
met ahead of its admission: an entry loaded from disk, or met at a new address,
has not been asked by this process. A speaker waiting to be configured is
asked only by the reboot that configures it, or when its heartbeat says it
would follow a new server.

Persistence: /var/lib/milo/pending_clients.json
"""
import asyncio
import contextlib
import json
import logging
import os
import time
from typing import Any, Dict, Optional

import aiofiles

from backend.config.constants import MILO_DATA_DIR
from backend.core.models.ws_events import MultiroomPendingClientChanged

logger = logging.getLogger(__name__)

PENDING_CLIENTS_FILE = MILO_DATA_DIR / "pending_clients.json"

# Clients that haven't sent a heartbeat within this window are considered offline
STALE_TIMEOUT = 45  # seconds
CLEANUP_INTERVAL = 15  # seconds

# A configure+reboot cycle (hardware apply, config.txt rewrite, full boot) routinely
# outlasts STALE_TIMEOUT, and this entry holds the only copy of the name and speaker
# type the user just chose — purging it mid-reboot silently discards them, and the
# client comes back registered under its Snapcast host name instead. Protect the
# entry for one reboot's worth of time; it is removed for real when the snapclient
# connects and the registry takes over.
CONFIGURING_GRACE = 300  # seconds


class PendingClientsService:
    """
    Manages pending client registrations before they appear in Snapcast.

    Thread-safe via asyncio.Lock. All mutations persist to disk
    and broadcast a WebSocket event. A background task removes
    clients that stop sending heartbeats (powered off / disconnected).
    """

    def __init__(self, state_machine=None):
        self._clients: Dict[str, Dict[str, Any]] = {}
        # When each one was last heard, and when its configure+reboot began.
        # Monotonic: the Pi boots on the time it was unplugged at, and the
        # step to the real one would age every entry past its timeout. In
        # memory only, since such a value means nothing to another boot.
        self._heard_at: Dict[str, float] = {}
        self._configuring_since: Dict[str, float] = {}
        self._lock = asyncio.Lock()
        self._state_machine = state_machine
        self._cleanup_task: Optional[asyncio.Task] = None

    async def initialize(self) -> bool:
        """Load persisted pending clients from disk and start cleanup task."""
        try:
            if os.path.exists(PENDING_CLIENTS_FILE):
                async with aiofiles.open(PENDING_CLIENTS_FILE, "r") as f:
                    content = await f.read()
                self._clients = json.loads(content) if content.strip() else {}
                logger.info(f"Loaded {len(self._clients)} pending client(s)")
            else:
                self._clients = {}
                logger.info("No pending clients file, starting fresh")
        except Exception as e:
            logger.error(f"Failed to load pending clients: {e}")
            self._clients = {}

        # The file does not carry the last heartbeat (`_heard_at` is in memory),
        # so a loaded entry says nothing about whether its satellite is still
        # alive. Each one gets a full STALE_TIMEOUT from boot: a live satellite heartbeats within it and keeps its entry — a
        # purge here would drop it, and its next heartbeat would come back as a
        # brand-new speaker that wakes the screen — while a dead one expires at
        # the sweep after.
        # One being configured gets its whole grace again, for the same reason.
        now = time.monotonic()
        for mac_id, client in self._clients.items():
            self._heard_at[mac_id] = now
            if client.get("configuring"):
                self._configuring_since[mac_id] = now
            # An answer from before this start says nothing of the satellite
            # now: its first heartbeat asks again.
            client.pop("other_server", None)

        self._cleanup_task = asyncio.create_task(self._cleanup_loop())
        return True

    async def shutdown(self) -> None:
        """Cancel the background cleanup task."""
        if self._cleanup_task:
            self._cleanup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._cleanup_task

    # === CRUD ===

    async def register_client(
        self,
        mac_id: str,
        ip: str,
        hardware_configured: bool,
        audio_id: str,
        volume_control: bool = True,
    ) -> Dict[str, Any]:
        """
        Register or update a pending client.

        Called when a client POSTs to /api/multiroom/register-client.
        Upserts by MAC address — preserves user-set name/speaker_type on re-registration.

        A satellite re-registers every 15 s. A heartbeat that changes nothing
        only refreshes when it was heard, in memory: no write of the file, no
        event, no info line. `initialize` restarts every loaded entry's clock,
        so a live satellite keeps its entry across a backend restart and a dead
        one expires STALE_TIMEOUT after it.
        """
        async with self._lock:
            existing = self._clients.get(mac_id)
            self._heard_at[mac_id] = time.monotonic()

            if existing:
                connection = {
                    "ip": ip,
                    "hardware_configured": hardware_configured,
                    "audio_id": audio_id,
                    "volume_control": volume_control,
                }
                # The configure grace ends the moment the client reports the card
                # it was rebooted for: the cycle is over, normal staleness resumes.
                ends_grace = (hardware_configured and not existing.get("hardware_configured")
                              and existing.get("configuring"))
                if not ends_grace and all(existing.get(k) == v for k, v in connection.items()):
                    logger.debug(f"Pending client heartbeat: {mac_id}")
                    return dict(existing)
                if ends_grace:
                    existing.pop("configuring")
                    self._configuring_since.pop(mac_id, None)
                if existing.get("ip") != ip:
                    # Another host at that identity, as far as this server knows.
                    existing.pop("other_server", None)
                # Update connection info, preserve user-set fields
                existing.update(connection)
                client = existing
            else:
                client = {
                    "mac_id": mac_id,
                    "ip": ip,
                    "hardware_configured": hardware_configured,
                    "audio_id": audio_id,
                    "volume_control": volume_control,
                    "name": None,
                    "speaker_type": "bookshelf",
                }
                self._clients[mac_id] = client

            client_snapshot = dict(client)
            await self._persist()

        await self._broadcast(MultiroomPendingClientChanged(
            action="registered", client=client_snapshot,
        ))

        logger.info(f"Pending client {'updated' if existing else 'registered'}: {mac_id} (ip={ip}, audio={audio_id})")
        return client_snapshot

    async def update_client(
        self,
        mac_id: str,
        name: Optional[str] = None,
        speaker_type: Optional[str] = None,
        audio_id: Optional[str] = None,
        volume_control: Optional[bool] = None,
    ) -> Optional[Dict[str, Any]]:
        """Partial update of a pending client. Returns None if not found.

        An update that changes nothing — an adopted satellite's heartbeat
        carries its identity every 15 s — is neither written nor broadcast.
        """
        async with self._lock:
            client = self._clients.get(mac_id)
            if not client:
                return None

            fields = {
                "name": name,
                "speaker_type": speaker_type,
                "audio_id": audio_id,
                "volume_control": volume_control,
            }
            changes = {k: v for k, v in fields.items() if v is not None and client.get(k) != v}
            if not changes:
                return dict(client)
            client.update(changes)

            client_snapshot = dict(client)
            await self._persist()

        await self._broadcast(MultiroomPendingClientChanged(
            action="updated", client=client_snapshot,
        ))
        return client_snapshot

    async def set_other_server(self, mac_id: str, other_server: bool) -> None:
        """Record whether a pending satellite refuses this server's secret,
        from its answer to the hand-over. Broadcast only when it moves, and a
        no-op for a mac_id that is not pending (the registry holds it)."""
        async with self._lock:
            client = self._clients.get(mac_id)
            if client is None or client.get("other_server") == other_server:
                return
            client["other_server"] = other_server
            client_snapshot = dict(client)
            await self._persist()

        if other_server:
            logger.warning(f"Pending client {mac_id} answers another server")
        await self._broadcast(MultiroomPendingClientChanged(
            action="updated", client=client_snapshot,
        ))

    async def mark_configuring(self, mac_id: str) -> bool:
        """Shield a client from heartbeat expiry while it applies config + reboots.

        Server-side bookkeeping only — no broadcast: the UI tracks its own
        'rebooting' state, and nothing in the payload changes for consumers.
        """
        async with self._lock:
            client = self._clients.get(mac_id)
            if not client:
                return False
            client["configuring"] = True
            self._configuring_since[mac_id] = time.monotonic()
            await self._persist()
        return True

    def get_client(self, mac_id: str) -> Optional[Dict[str, Any]]:
        """Get a single pending client by MAC. Returns None if not found."""
        client = self._clients.get(mac_id)
        return dict(client) if client else None

    def get_all_clients(self) -> Dict[str, Dict[str, Any]]:
        """Get all pending clients (returns copies to prevent external mutation)."""
        return {mac_id: dict(client) for mac_id, client in self._clients.items()}

    async def remove_client(self, mac_id: str) -> bool:
        """Remove a client from pending storage. Returns True if removed."""
        async with self._lock:
            if mac_id not in self._clients:
                return False
            self._forget(mac_id)
            await self._persist()

        await self._broadcast(MultiroomPendingClientChanged(
            action="removed", mac_id=mac_id,
        ))

        logger.info(f"Pending client removed: {mac_id}")
        return True

    def _forget(self, mac_id: str) -> None:
        del self._clients[mac_id]
        self._heard_at.pop(mac_id, None)
        self._configuring_since.pop(mac_id, None)

    # === PERSISTENCE ===

    async def _persist(self) -> None:
        """Atomic write pending clients to disk."""
        try:
            tmp_path = str(PENDING_CLIENTS_FILE) + ".tmp"
            content = json.dumps(self._clients, indent=2)

            async with aiofiles.open(tmp_path, "w") as f:
                await f.write(content)

            os.replace(tmp_path, str(PENDING_CLIENTS_FILE))
        except Exception as e:
            logger.error(f"Failed to persist pending clients: {e}")

    # === HEARTBEAT CLEANUP ===

    async def _cleanup_loop(self) -> None:
        """Periodically remove clients that stopped sending heartbeats."""
        while True:
            await asyncio.sleep(CLEANUP_INTERVAL)
            await self._purge_stale()

    async def _purge_stale(self) -> None:
        """Remove clients whose last heartbeat is older than STALE_TIMEOUT seconds."""
        now = time.monotonic()
        stale_ids = []

        async with self._lock:
            for mac_id in self._clients:
                configuring_since = self._configuring_since.get(mac_id)
                if configuring_since is not None and now - configuring_since < CONFIGURING_GRACE:
                    continue
                if now - self._heard_at[mac_id] > STALE_TIMEOUT:
                    stale_ids.append(mac_id)

            if not stale_ids:
                return

            for mac_id in stale_ids:
                self._forget(mac_id)
            await self._persist()

        for mac_id in stale_ids:
            logger.info(f"Pending client expired (no heartbeat): {mac_id}")
            await self._broadcast(MultiroomPendingClientChanged(
                action="removed", mac_id=mac_id,
            ))

    # === BROADCASTING ===

    async def _broadcast(self, event: MultiroomPendingClientChanged) -> None:
        """Broadcast event via state machine."""
        if self._state_machine:
            try:
                await self._state_machine.broadcast(event)
            except Exception as e:
                logger.error(f"Failed to broadcast pending client event: {e}")
