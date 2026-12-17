# backend/core/volume/state.py
"""
VolumeStateStore - Single Source of Truth for Volume State

This service is the ONLY place where volume state is stored and mutated.
All volume operations must go through this store to ensure consistency.

Architecture: "Gros" VolumeStateStore (Option A)
- Integrates persistence, validation, and limits inline
- No external dependency but the client registry it reads
- Autonomous, testable, simple

CONSOLIDATED: Includes all persistence logic (formerly VolumeStorageService)

Integration with ClientRegistryService:
- The registry answers who is online and what the zones are; the store keeps
  no copy of either, and reads them when it answers
- Subscribes to registry events only to learn of a client (seeded at the
  startup level) and of its removal (its level is forgotten)
"""

import asyncio
import contextlib
import json
import logging
import math
from pathlib import Path
from typing import Dict, List, Optional, Tuple, TYPE_CHECKING
from dataclasses import dataclass
import aiofiles

from backend.shared.background import BackgroundTaskSet
from backend.shared.persistence import set_aside, write_bytes_atomically

# Use existing domain models
from backend.core.models.volume import VolumeConfig
from backend.core.models.volume_state import VolumeState, ClientVolume, ZoneVolume
from backend.config.constants import DEFAULT_VOLUME_DB, MIN_VOLUME_DB, MAX_VOLUME_DB

if TYPE_CHECKING:
    from backend.core.multiroom.client_registry import ClientRegistryService


@dataclass
class StoredLevel:
    """What the store owns of one client: the level it plays at, and its mute.

    Whether it is online and whether Milo controls its volume are the
    registry's, read when a snapshot is built — never kept here.
    """
    volume_db: float
    mute: bool = False


class VolumeStateStore:
    """
    Single Source of Truth for all volume state.

    Responsibilities:
    - Track client volumes and mutes — the one thing it owns
    - Calculate zone averages over the members the registry reports online
    - Validate volume limits
    - Persist state to disk (CONSOLIDATED - no separate storage service)
    - Thread-safe with async locks
    """

    # Persistence
    STORAGE_PATH = Path("/var/lib/milo/last_volume.json")

    def __init__(self):
        self.logger = logging.getLogger(__name__)

        # Client registry reference (set via set_registry after construction)
        self._registry: Optional["ClientRegistryService"] = None

        self._clients: Dict[str, StoredLevel] = {}

        # Local client mac_id. Loaded from disk at init (if previously persisted)
        # so _clients[_local_mac_id].volume_db can serve as SSOT immediately;
        # otherwise set by the registry CLIENT_CONNECTED event (ip=127.0.0.1).
        self._local_mac_id: Optional[str] = None

        # VolumeConfig reference (set via set_volume_config from VolumeService)
        self._volume_config: Optional[VolumeConfig] = None

        # Volume control flag (False = DAC mode, external amp manages volume)
        self._volume_control: bool = True

        # Debounced persistence (prevent rapid disk writes during volume sweeps)
        self._persist_debounce_task: Optional[asyncio.Task] = None
        self._bg = BackgroundTaskSet(self.logger, "volume")
        self._PERSIST_DEBOUNCE_S = 2.0
        self._persist_lock = asyncio.Lock()
        # The bytes last_volume.json holds, as read at load or last written:
        # a persist that would write them again writes nothing. Every
        # admission sets the level it read from here, and the reconcile sweep
        # readmits a refusing speaker every 30 s — a rewrite of the same file
        # on the card each time. Compared with the file, not with memory: a
        # client seeded in memory alone, or the levels a restore_last_volume
        # off reset at load, are still written by the next persist.
        self._on_disk: Optional[bytes] = None
        # Set when the load could neither read the file nor set it aside: its
        # bytes are still at STORAGE_PATH, unread, and no persist of this run
        # writes over them — the next start reads them again.
        self._file_unread = False

        # Concurrency control
        self._lock = asyncio.Lock()

        self.logger.info("VolumeStateStore initialized (SSOT for volume)")

    def set_volume_config(self, config: VolumeConfig) -> None:
        """Set VolumeConfig reference for clamping (called by VolumeService after config load)."""
        self._volume_config = config
        self.logger.debug(f"VolumeConfig set: limits={config.limit_min_db:.1f}/{config.limit_max_db:.1f} dB")

    def set_volume_control(self, enabled: bool) -> None:
        """Set volume control flag (False = DAC mode, external amp manages volume)."""
        self._volume_control = enabled

    def set_registry(self, registry: "ClientRegistryService") -> None:
        """
        Set the client registry and subscribe to availability events.

        Args:
            registry: ClientRegistryService instance
        """
        self._registry = registry
        registry.subscribe(self._handle_registry_event)
        self.logger.info("VolumeStateStore subscribed to ClientRegistryService events")

    async def _handle_registry_event(self, event_type: str, data: dict) -> None:
        """Handle events from ClientRegistryService."""
        from backend.core.multiroom.models import RegistryEventType

        if event_type in (RegistryEventType.CLIENT_CONNECTED, RegistryEventType.CLIENT_UPDATED):
            mac_id = data.get("mac_id")
            if not mac_id:
                return
            if data.get("client", {}).get("ip") == "127.0.0.1":
                self._local_mac_id = mac_id
            if mac_id not in self._clients:
                # Seed at the configured startup level, never at
                # DEFAULT_VOLUME_DB: _resolve_target_volume reads this store
                # to decide what a client comes back at, so a fabricated -45
                # here *is* the level the speaker gets — and it shadowed the
                # startup_volume_db branch that exists for exactly this case.
                await self.register_client(mac_id, volume_db=self._seed_volume_db())

        elif event_type == RegistryEventType.CLIENT_DISCONNECTED:
            # Offline is the registry's to say; only a client removed from the
            # registry takes its level with it.
            mac_id = data.get("mac_id")
            if mac_id in self._clients and not (self._registry and self._registry.get_client(mac_id)):
                async with self._lock:
                    del self._clients[mac_id]
                    self._schedule_persist()
                self.logger.info(f"Deleted client {mac_id} from volume state")

    # ========== Lifecycle ==========

    async def cleanup(self) -> None:
        """Flush pending volume state to disk on shutdown."""
        pending = self._persist_debounce_task
        if pending and not pending.done():
            pending.cancel()
            await asyncio.wait({pending})
            await self._persist_state_async()
            self.logger.info("Flushed pending volume state on shutdown")
        await self._bg.cancel_all()

    async def initialize(self) -> None:
        """
        Initialize store from settings and persistent storage.

        Must be called after construction. Volume config (and thus clamping limits)
        is already set via set_volume_config() before this is called.
        """
        async with self._lock:
            await self._load_persisted_state()

            limits_info = (f"{self._volume_config.limit_min_db:.1f}/{self._volume_config.limit_max_db:.1f}"
                          if self._volume_config else "not set")
            self.logger.info(f"VolumeStateStore initialized: clients={len(self._clients)}, "
                           f"local_volume={self.local_volume_db:.1f}dB, "
                           f"limits={limits_info}dB")

    def set_local_volume(self, volume_db: float) -> None:
        """
        Set local client volume in memory with debounced persistence.
        Used for direct mode where volume changes are frequent.
        """
        local_mac_id = self._local_mac_id
        if not local_mac_id:
            self.logger.warning(
                "set_local_volume called before local mac_id is known; ignored"
            )
            return

        volume_db = self._clamp_db(volume_db)
        if local_mac_id in self._clients:
            self._clients[local_mac_id].volume_db = volume_db
        else:
            self._clients[local_mac_id] = StoredLevel(volume_db=volume_db, mute=False)
        self._schedule_persist()

    def ensure_local_client(self, mac_id: str, volume_db: float) -> None:
        """Seed the local client identity + volume when not yet resolved.

        On a fresh direct-mode boot the local client is known via neither Snapcast
        (multiroom off) nor persistence (no prior session), so _local_mac_id stays
        None and set_local_volume() silently drops writes — leaving direct-mode
        volume tracking pinned at DEFAULT. Seeding from the system MAC (which equals
        the snapclient --hostID, so it stays consistent if multiroom is later
        enabled) fixes tracking from the first boot. Idempotent: never overrides an
        already-resolved local mac or an existing client entry.
        """
        if self._local_mac_id or not mac_id:
            return
        self._local_mac_id = mac_id
        if mac_id not in self._clients:
            self._clients[mac_id] = StoredLevel(volume_db=self._clamp_db(volume_db), mute=False)
        self.logger.info(f"Seeded local client {mac_id} at {self.local_volume_db:.1f}dB")

    async def _load_persisted_state(self) -> None:
        """
        Load persisted volume state from disk.

        Format: {"local_mac_id": str | null, "clients": {mac: {"volume_db":
        float, "mute": bool}}}, every key always written. A file that does not
        hold that — not JSON, a key missing, a level that is not a finite
        number — is set aside (``shared/persistence.py::set_aside``) and the
        store starts empty: each room comes back at the startup level, unmuted.
        Nothing is filled in, since a level made up here is the level a room is
        sent; and the bytes are kept, since the next persist rewrites the file.
        A card that cannot be read at all, or a file that cannot be moved
        aside, is logged and left where it is: the store starts empty and
        writes nothing over it until the next start.
        """
        try:
            async with aiofiles.open(self.STORAGE_PATH, 'rb') as f:
                raw = await f.read()
        except FileNotFoundError:
            self.logger.debug("No persisted volume state found")
            return
        except OSError as e:
            self._file_unread = True
            self.logger.error(
                f"Cannot read the persisted volume state {self.STORAGE_PATH}: {e}. Every room "
                "comes back at the startup level, and no level of this run is written over it"
            )
            return

        try:
            local_mac_id, levels = self._decode_persisted_state(json.loads(raw))
        # Never raised from here: the volume service is critical at boot, and a
        # store that could not load must start empty, not stop it. OverflowError:
        # a level too large for a float; RecursionError: nesting deeper than the
        # decoder's stack.
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError) as e:
            try:
                await set_aside(self.STORAGE_PATH, f"{type(e).__name__}: {e}")
            except OSError as move_error:
                self._file_unread = True
                self.logger.error(
                    f"Cannot set {self.STORAGE_PATH} aside ({type(e).__name__}: {e}): "
                    f"{move_error}. Every room comes back at the startup level, and no "
                    "level of this run is written over it"
                )
            return

        self._on_disk = raw
        # Restore local mac_id so local_volume_db property works before the
        # registry CLIENT_CONNECTED event fires.
        if local_mac_id:
            self._local_mac_id = local_mac_id
        self._clients.update(levels)
        self.logger.info(f"Restored volume state: local={self.local_volume_db:.1f}dB, {len(self._clients)} clients")

    def _decode_persisted_state(self, data: dict) -> Tuple[Optional[str], Dict[str, StoredLevel]]:
        """The local MAC and the levels a file holds; raises on any other shape.

        With restore_last_volume off, the levels of the previous run are
        forgotten here, once: this *is* the startup, and every later reader —
        a satellite coming back after an update or a reboot — then gets the
        level it was left at in this run rather than being sent back to the
        startup level.
        """
        local_mac_id = data["local_mac_id"]
        if local_mac_id is not None and not isinstance(local_mac_id, str):
            raise TypeError(f"local_mac_id is a {type(local_mac_id).__name__}")
        forget = self._volume_config is not None and not self._volume_config.restore_last_volume
        levels = {}
        for mac_id, client_data in data["clients"].items():
            saved_db = client_data["volume_db"]
            # bool is an int to Python, and NaN would clamp to the upper limit.
            if type(saved_db) not in (int, float) or not math.isfinite(saved_db):
                raise TypeError(f"the level of {mac_id} is {saved_db!r}, not a finite number")
            mute = client_data["mute"]
            if not isinstance(mute, bool):
                raise TypeError(f"the mute of {mac_id} is a {type(mute).__name__}")
            volume_db = self._volume_config.startup_volume_db if forget else saved_db
            levels[mac_id] = StoredLevel(volume_db=self._clamp_db(float(volume_db)), mute=mute)
        return local_mac_id, levels

    def _schedule_persist(self) -> None:
        """Schedule a debounced persist (2s after last change). Safe to call rapidly."""
        if self._persist_debounce_task and not self._persist_debounce_task.done():
            self._persist_debounce_task.cancel()

        async def _debounced():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(self._PERSIST_DEBOUNCE_S)
                await self._persist_state_async()

        self._persist_debounce_task = self._bg.spawn(_debounced(), label="persist_state")

    async def _persist_state_async(self) -> None:
        """Persist current volume state to disk using async I/O.

        The write runs in a worker thread, which a cancellation does not stop:
        a cancelled persist still waits for its file to land, and the lock
        keeps every later write behind it, so the newest state is the last
        one renamed into place. Nothing is written over a file the load could
        neither read nor set aside (``_file_unread``).
        """
        if self._file_unread:
            self.logger.debug(f"Not persisting over the unread {self.STORAGE_PATH}")
            return
        cancelled = False
        try:
            async with self._persist_lock:
                data = {
                    "local_mac_id": self._local_mac_id,
                    "clients": {
                        mac_id: {
                            "volume_db": client.volume_db,
                            "mute": client.mute
                        }
                        for mac_id, client in self._clients.items()
                    }
                }
                payload = json.dumps(data, indent=2).encode()
                if payload == self._on_disk:
                    return
                write = asyncio.create_task(write_bytes_atomically(self.STORAGE_PATH, payload))
                while not write.done():
                    try:
                        await asyncio.wait({write})
                    except asyncio.CancelledError:
                        cancelled = True
                write.result()
                self._on_disk = payload
            self.logger.debug(f"Persisted volume state: local={self.local_volume_db:.1f}dB, {len(self._clients)} clients")

        except Exception as e:
            self.logger.error(f"Error persisting volume state: {e}", exc_info=True)
        if cancelled:
            raise asyncio.CancelledError

    # ========== Client Management ==========

    def _seed_volume_db(self) -> float:
        """The level a client the store did not hold is seeded at: the
        configured startup level, the one its admission would give it."""
        return self._volume_config.startup_volume_db if self._volume_config else DEFAULT_VOLUME_DB

    async def register_client(self, mac_id: str, volume_db: Optional[float] = None) -> None:
        """
        Register a client, or update its level.

        Args:
            mac_id: Client MAC identifier
            volume_db: Volume in dB (None = keep existing or use default)
        """
        async with self._lock:
            if mac_id in self._clients:
                if volume_db is not None:
                    self._clients[mac_id].volume_db = self._clamp_db(volume_db)
                    self._schedule_persist()
                self.logger.debug(f"Updated client: {mac_id} -> volume_db={self._clients[mac_id].volume_db:.1f}dB")
            else:
                if volume_db is None:
                    volume_db = DEFAULT_VOLUME_DB

                volume_db = self._clamp_db(volume_db)

                self._clients[mac_id] = StoredLevel(volume_db=volume_db)

                self.logger.info(f"Registered client: {mac_id} at {volume_db:.1f}dB")

    async def set_client_mute(self, mac_id: str, mute: bool) -> None:
        """
        Set client mute state.

        A client the store does not hold yet is registered with it, as
        `set_client_volume` registers one: the route answers 200 for an offline
        client because the mute is *recorded* and its admission applies it
        (`get_client_mute`). Dropped here, that speaker came back unmuted. Its
        level is the one an unknown client is seeded at, the startup level.

        Args:
            mac_id: Client MAC identifier
            mute: New mute state
        """
        async with self._lock:
            stored = self._clients.get(mac_id)
            if stored is None:
                volume_db = self._clamp_db(self._seed_volume_db())
                stored = self._clients[mac_id] = StoredLevel(volume_db=volume_db)
                self.logger.info(f"Auto-registered client: {mac_id} at {volume_db:.1f}dB")
            stored.mute = mute
            self._schedule_persist()
            self.logger.debug(f"Client mute: {mac_id} -> {mute}")

    async def set_client_volume(self, mac_id: str, volume_db: float) -> float:
        """
        Set individual client volume.

        Args:
            mac_id: Client MAC address identifier
            volume_db: New volume in dB

        Returns:
            Clamped volume that was actually set
        """
        async with self._lock:
            volume_db = self._clamp_db(volume_db)

            if mac_id in self._clients:
                self._clients[mac_id].volume_db = volume_db
                self.logger.debug(f"Client volume: {mac_id} -> {volume_db:.1f}dB")
            else:
                # Auto-register client inline (avoid deadlock with register_client's lock)
                self._clients[mac_id] = StoredLevel(volume_db=volume_db, mute=False)
                self.logger.info(f"Auto-registered client: {mac_id} at {volume_db:.1f}dB")
            # Persisted either way: a level asked of a client the store did not
            # hold is the one its admission plays, and survives a restart too.
            self._schedule_persist()

        return volume_db

    def get_client_volume(self, mac_id: str) -> Optional[float]:
        """Get persisted volume for a client, or None if not registered."""
        if mac_id in self._clients:
            return self._clients[mac_id].volume_db
        return None

    def get_client_mute(self, mac_id: str) -> bool:
        """Get mute state for a client. Returns False if not registered."""
        client = self._clients.get(mac_id)
        return client.mute if client else False

    def has_client(self, mac_id: str) -> bool:
        """Check if a client is registered in the volume state."""
        return mac_id in self._clients

    def is_client_available(self, mac_id: str, multiroom: bool = True) -> bool:
        """Whether a client plays now — the one rule the snapshot, the zones
        and the moves all count by.

        Multiroom: online in the registry (without one, a store built on its
        own, no client is). Direct: the local speaker alone, whatever the
        registry says — no snapclient runs, and the registry holds every
        client offline in direct mode, the local one too, after a switch from
        multiroom as after a boot.
        """
        if not multiroom:
            return mac_id == self._local_mac_id
        return self._registry is not None and self._registry.is_client_online(mac_id)

    @property
    def local_volume_db(self) -> float:
        """Current local volume in dB (direct mode).

        SSOT is _clients[_local_mac_id].volume_db. Returns DEFAULT_VOLUME_DB
        only at first-ever boot, before any persisted state exists and before
        the local client has registered with snapcast.
        """
        if self._local_mac_id and self._local_mac_id in self._clients:
            return self._clients[self._local_mac_id].volume_db
        return DEFAULT_VOLUME_DB

    @property
    def local_mac_id(self) -> Optional[str]:
        """Cached local client MAC ID (set when local client connects)."""
        return self._local_mac_id

    # ========== Zone Operations ==========

    def has_volume_control(self, mac_id: str) -> bool:
        """Check if a client has volume control (not a DAC with external amp).

        This unit's own answer is the hardware flag VolumeService sets here, the
        one the router drives the local DSP by — never the registry's copy,
        which nothing resyncs in direct mode (a card swap left it stale until a
        multiroom admission), so the published flag would contradict the DSP.
        """
        if mac_id == self._local_mac_id:
            return self._volume_control
        if not self._registry:
            return True
        client = self._registry.get_client(mac_id)
        return client.volume_control if client else True

    def _zone_client_ids(self, zone_id: str) -> Optional[List[str]]:
        """A zone's members as the registry holds them; None for an unknown zone."""
        zone = self._registry.get_zone(zone_id) if self._registry else None
        return None if zone is None else list(zone.client_ids)

    def zone_clients(self, zone_id: str) -> List[str]:
        """The zone's members the volume state holds a record for.

        Raises:
            ValueError: If zone not found
        """
        client_ids = self._zone_client_ids(zone_id)
        if client_ids is None:
            raise ValueError(f"Unknown zone: {zone_id}")
        return [client_id for client_id in client_ids if client_id in self._clients]

    def zone_members(self, zone_id: str) -> List[str]:
        """The zone's members a level moves: those with volume control.

        Raises:
            ValueError: If zone not found
        """
        return [c for c in self.zone_clients(zone_id) if self.has_volume_control(c)]

    def _zone_playing(self, zone_id: str, multiroom: bool) -> Dict[str, StoredLevel]:
        """The records of a zone's members that play now, by mac."""
        return {
            client_id: self._clients[client_id]
            for client_id in self._zone_client_ids(zone_id) or []
            if client_id in self._clients and self.is_client_available(client_id, multiroom)
        }

    def set_levels(self, levels: Dict[str, float]) -> None:
        """Write the levels of several known clients in one step.

        Synchronous, and that is the point: a volume move reads the levels,
        computes, and writes here with no await in between, so a second move
        can never read what the first has not written yet. The previous shape
        wrote after the hardware fan-out, and ten +2 dB steps in flight together
        landed as one.
        """
        for mac_id, volume_db in levels.items():
            client = self._clients.get(mac_id)
            if client is not None:
                client.volume_db = self._clamp_db(volume_db)
        if levels:
            self._schedule_persist()

    def client_ids(self) -> List[str]:
        """Every client the volume state holds a level for, reachable or not."""
        return list(self._clients)

    def zone_average_or_none(self, zone_id: str, multiroom: bool = True) -> Optional[float]:
        """Average level of a zone's playing members with volume control.

        None when there is none (or the zone is unknown): a level asked of such
        a zone has nothing to be measured against, and answering a default here
        would move every member off a number nobody set.
        """
        volumes = [
            client.volume_db for mac_id, client in self._zone_playing(zone_id, multiroom).items()
            if self.has_volume_control(mac_id)
        ]
        return sum(volumes) / len(volumes) if volumes else None

    def compute_zone_average(self, zone_id: str, multiroom: bool = True) -> float:
        """The zone's figure: the average of its playing members.

        With no member playing in multiroom, the zone is counted as direct mode
        counts it — the local speaker alone, when it is a member — and only
        then DEFAULT_VOLUME_DB. Enabling multiroom flips the mode before any
        room is admitted (the registry holds every client offline in direct
        mode), so the fallback alone was published in that gap: measured on
        the unit, a zone at -72.5 dB read -45 for 150 ms on its way back to
        -72.5. Only the figure: a move still aims at the playing members and
        moves nothing without one (`zone_average_or_none`).
        """
        average = self.zone_average_or_none(zone_id, multiroom)
        if average is None and multiroom:
            average = self.zone_average_or_none(zone_id, multiroom=False)
        return DEFAULT_VOLUME_DB if average is None else average

    def _zone_all_muted(self, zone_id: str, multiroom: bool) -> bool:
        """Every playing member muted — a DAC member included: a zone mute
        mutes it too, since a mute is not a level."""
        playing = self._zone_playing(zone_id, multiroom)
        if not playing and multiroom:
            # Counted as `compute_zone_average` counts it: as direct mode does.
            playing = self._zone_playing(zone_id, multiroom=False)
        return bool(playing) and all(client.mute for client in playing.values())

    # ========== State Retrieval ==========

    async def get_complete_state(self, multiroom: bool) -> VolumeState:
        """
        Get complete volume state snapshot.

        Args:
            multiroom: The routing mode now — the caller's, read where the
                moves read it, so the figure published and the group a move
                acts on can never be of two different modes.

        Returns:
            VolumeState with all clients and zones
        """
        async with self._lock:
            # One entry per client, `available` and `volume_control` as the
            # moves read them: they are already the filters the averages below apply,
            # and publishing them means a reader can build the same set instead
            # of guessing which speakers Milo counted (the lock screen draws a
            # slider for exactly those).
            clients = {
                mac_id: ClientVolume(
                    volume_db=client.volume_db,
                    mute=client.mute,
                    available=self.is_client_available(mac_id, multiroom),
                    volume_control=self.has_volume_control(mac_id)
                )
                for mac_id, client in self._clients.items()
            }

            zones = self._registry.get_all_zones() if self._registry else {}
            zone_states = {
                zone_id: ZoneVolume(
                    id=zone_id,
                    name=zone.name,
                    client_ids=list(zone.client_ids),
                    average_volume_db=self.compute_zone_average(zone_id, multiroom),
                    all_muted=self._zone_all_muted(zone_id, multiroom)
                )
                for zone_id, zone in zones.items()
            }

            # The rooms the figures count: those that play now — and, in
            # multiroom with none, the ones direct mode counts (the local
            # speaker alone), never none. Enabling multiroom publishes a state
            # before any room is admitted (the registry holds every client
            # offline in direct mode): measured on the unit, the level went
            # -72.5 -> -45 -> -72.5 within 150 ms, and every state listener (an
            # AirPlay sender's slider) was handed the -45 too. The mute is
            # counted over the same rooms, or a speaker muted in direct would
            # read unmuted in that gap beside its own level.
            online = [c for c in clients.values() if c.available]
            counted = online
            if multiroom and not online and self._local_mac_id in clients:
                counted = [clients[self._local_mac_id]]

            # The average of the counted rooms with volume control (a DAC is
            # excluded); with none, the local speaker's own level, which is
            # also what direct mode always shows.
            all_volumes = [c.volume_db for c in counted if c.volume_control] if multiroom else []
            if all_volumes:
                global_volume = sum(all_volumes) / len(all_volumes)
            else:
                global_volume = self.local_volume_db

            global_mute = all(c.mute for c in counted) if counted else False

            # any_volume_control: True if at least one device manages volume via Milo
            if self._volume_control:
                any_vol_ctrl = True
            elif multiroom:
                any_vol_ctrl = any(c.volume_control for c in online)
            else:
                any_vol_ctrl = False

            # The span every normalized level in this snapshot is measured
            # over. In production the config is set before any read
            # (`VolumeService._load_volume_config` assigns it in a `finally`);
            # the fallback is for a store built without a service, and the
            # model's own docstring reserves its field defaults for exactly that.
            config = self._volume_config or VolumeConfig()

            return VolumeState(
                mode="multiroom" if multiroom else "direct",
                global_volume_db=global_volume,
                global_mute=global_mute,
                limit_min_db=config.limit_min_db,
                limit_max_db=config.limit_max_db,
                clients=clients,
                zones=zone_states,
                volume_control=self._volume_control,
                any_volume_control=any_vol_ctrl
            )

    # ========== Utilities ==========

    def _clamp_db(self, volume_db: float) -> float:
        """
        Clamp volume using VolumeConfig (user limits + technical hard limits).

        Delegates to VolumeConfig.clamp() which enforces both user-configurable
        limits and technical hard limits. Falls back to simple technical clamping
        if config is not yet set (safety during early init).

        Args:
            volume_db: Volume in dB

        Returns:
            Clamped volume within safe bounds
        """
        if self._volume_config:
            return self._volume_config.clamp(volume_db)
        # Fallback before config is set
        return max(MIN_VOLUME_DB, min(MAX_VOLUME_DB, volume_db))
