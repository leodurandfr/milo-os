# backend/hardware/bt_remote.py
"""
Bluetooth HID remote controller for volume and playback control.

Supports ANTICATER VK-01 and similar BT HID devices that send
standard Consumer Control keycodes (KEY_VOLUMEUP, KEY_VOLUMEDOWN, KEY_MUTE).
Independent from the Bluetooth A2DP audio source in code, but not on the air:
both share hci0, so anything here that pages or scans steals slots from a
stream in progress. Reaching the adapter is therefore bounded or manual.

Features:
- Automatic detection of BT HID devices via evdev
- Bluetooth discovery and pairing at startup, then on demand from the settings
- Configurable key mapping (keycodes to actions)
- Multi-click playback dispatch via PlaybackDispatcher (1=play/pause, 2=next, 3=prev)
- Volume control via VolumeService
- Playback control via state_machine sources
"""
import asyncio
import contextlib
import logging
import re
from typing import Dict, Optional, Set, Union

from backend.core.models.ws_events import (
    BtRemoteConfig,
    BtRemoteConfigChanged,
    BtRemoteStatusChanged,
)
from backend.hardware.playback_dispatch import PlaybackDispatcher
from backend.hardware.volume_accumulator import VolumeAccumulator

try:
    import evdev
    EVDEV_AVAILABLE = True
except ImportError:
    EVDEV_AVAILABLE = False

try:
    from dbus_next.aio import MessageBus
    from dbus_next.constants import BusType, MessageType
    from dbus_next import Message
    DBUS_AVAILABLE = True
except ImportError:
    DBUS_AVAILABLE = False

logger = logging.getLogger(__name__)

SCAN_INTERVAL = 30.0        # Fallback interval — D-Bus listener handles instant reconnect
BOOT_ATTEMPTS = 3           # Startup reconnect/pair tries, then the adapter is left alone
BOOT_RETRY_INTERVAL = 15.0  # Seconds between them — BlueZ is often not ready yet
DISCOVERY_DURATION = 5      # Seconds to run BT scan
DBUS_RECONNECT_DELAY = 5.0  # Seconds before reconnecting a dropped D-Bus listener
DBUS_EVDEV_SETTLE = 1.0     # Seconds to wait for evdev nodes after BLE reconnect signal
# Seconds a remote whose evdev nodes died is still reported connected, waiting
# for a new node at the same address. Measured on a unit (2026-11-25): after a
# wake, BlueZ recreated the uhid node of a connected remote every 12 s for 90 s,
# the new node adopted ~1 s after the old one's ENODEV — announced at once,
# each recreation blinked the Settings › Remotes panel to "not connected"
# and back.
NODE_LOSS_GRACE = 2.0

_MAC_PATTERN = re.compile(r'^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$')

# D-Bus match rule: only PropertiesChanged signals from BlueZ Device1 interfaces
_DBUS_MATCH_RULE = (
    "type='signal',"
    "interface='org.freedesktop.DBus.Properties',"
    "member='PropertiesChanged',"
    "arg0='org.bluez.Device1'"
)


class BtRemoteController:
    """
    Bluetooth HID remote controller.

    Detects BT HID input devices (e.g. ANTICATER VK-01), reads evdev
    events, and dispatches volume/playback actions. At startup it tries
    BOOT_ATTEMPTS times to reconnect a bonded remote, or to discover and pair
    a matching one; past that, pairing is the Search button's
    (POST /api/bt-remote/discover). Relies on BlueZ auto-connect for trusted
    devices — no reconnect polling, allowing the remote to deep-sleep and
    preserve battery.
    """

    def __init__(self, volume_service, state_machine, settings_service, *,
                 systemd_manager, bluetooth_service, screen_controller):
        self.volume_service = volume_service
        # A key of the remote lights the screen, as a touch does.
        self.screen_controller = screen_controller
        self.state_machine = state_machine
        self.settings_service = settings_service
        # The Bluetooth source stops bluetoothd on its way out whenever the
        # remote is disabled, so the remote starts it again on its way in.
        self._systemd_manager = systemd_manager
        self._bluetooth_service = bluetooth_service

        # Until initialize() reads settings.json: the declared defaults, so a
        # controller never holds a filter or a key map nobody declared.
        defaults = settings_service.defaults['hardware']['bt_remote']
        self.running = False
        self.enabled = False
        self.device_name_filter: str = defaults['device_name_filter']
        self.key_map: Dict[str, str] = dict(defaults['key_map'])

        # Tracked devices: path -> task/info
        self._monitored_paths: Set[str] = set()
        self._monitor_tasks: Dict[str, asyncio.Task] = {}
        self._device_info: Dict[str, dict] = {}  # path -> {name, address}
        # MAC -> the NODE_LOSS_GRACE wait before its loss is announced;
        # adopting a node at that MAC cancels it.
        self._pending_losses: Dict[str, asyncio.Task] = {}
        self._scan_task: Optional[asyncio.Task] = None
        self._discovery_task: Optional[asyncio.Task] = None
        self._dbus_listener_task: Optional[asyncio.Task] = None
        # The Search button's run, held here rather than in the request's task
        # so that disabling the remote stops it like the background tasks.
        self._manual_discovery_task: Optional[asyncio.Task] = None
        self._dbus_reconnect_queue: asyncio.Queue = asyncio.Queue(maxsize=1)

        # Volume accumulator (shared with rotary encoder)
        self._volume = VolumeAccumulator(volume_service, display="panel")

        # Playback dispatch (multi-click → play/pause, next, prev)
        self._dispatcher = PlaybackDispatcher(state_machine, device="bt_remote")

        self._config_lock = asyncio.Lock()
        self._scan_lock = asyncio.Lock()
        self._discovering = False

    async def initialize(self) -> bool:
        """Initialize the BT remote controller."""
        if not EVDEV_AVAILABLE:
            logger.info("evdev not installed — BT remote controller disabled")
            return True  # Not a failure, just unavailable

        await self._load_config_from_settings()

        if not self.enabled:
            logger.info("BT remote controller disabled in settings")
            await self._disconnect_matching_devices()
            return True

        await self._ensure_bluetoothd()
        self._start_scanning()
        logger.info("BT remote controller initialized (filter=%s)", self.device_name_filter)
        return True

    async def _ensure_bluetoothd(self):
        """Start bluetoothd, which bluetoothctl does not D-Bus-activate.

        Fails open: the manager has already logged the refusal at error, and
        scanning still starts in case the daemon comes back on its own.
        """
        if not await self._systemd_manager.start(self._bluetooth_service):
            logger.warning(
                "%s did not start: the BT remote cannot pair or reconnect until it runs",
                self._bluetooth_service,
            )

    def _start_scanning(self):
        """Start evdev scan, BT discovery, and D-Bus reconnect listener."""
        self.running = True
        # _stop_scanning() stopped the previous accumulator for good: once
        # stopped it drops every delta, so an enable after a disable needs a
        # new one or every volume key is swallowed without a log line.
        self._volume = VolumeAccumulator(self.volume_service, display="panel")
        self._scan_task = asyncio.create_task(self._periodic_scan())
        self._discovery_task = asyncio.create_task(self._startup_discovery())
        if DBUS_AVAILABLE:
            self._dbus_listener_task = asyncio.create_task(self._run_dbus_listener())

    async def _stop_scanning(self):
        """Stop all scanning, monitoring, and D-Bus listener."""
        self.running = False

        await self._dispatcher.cleanup()
        await self._volume.cleanup()

        manual = self._manual_discovery_task
        for task_ref in (self._scan_task, self._discovery_task, self._dbus_listener_task, manual):
            if task_ref and not task_ref.done():
                task_ref.cancel()
        self._scan_task = None
        self._discovery_task = None
        self._dbus_listener_task = None
        self._manual_discovery_task = None
        if manual:
            # Let its teardown kill bluetoothctl and drop `_discovering` before
            # the caller disconnects, or a re-enabled Search finds it still set.
            await asyncio.wait([manual])

        # Drain pending reconnect events
        while not self._dbus_reconnect_queue.empty():
            try:
                self._dbus_reconnect_queue.get_nowait()
            except asyncio.QueueEmpty:
                break

        for task in self._monitor_tasks.values():
            if not task.done():
                task.cancel()
        self._monitor_tasks.clear()
        for task in self._pending_losses.values():
            task.cancel()
        self._pending_losses.clear()
        self._monitored_paths.clear()
        self._device_info.clear()

    async def cleanup(self):
        """Clean up resources."""
        await self._stop_scanning()
        logger.info("BT remote controller cleaned up")

    # ========================================================================
    # CONFIGURATION
    # ========================================================================

    async def _load_config_from_settings(self):
        """Load configuration from settings.json.

        Read directly: the settings validator emits the section whole, with a
        non-empty key map, so there is no default to restate here.
        """
        config = await self.settings_service.get_setting('hardware.bt_remote')
        self.enabled = config['enabled']
        self.device_name_filter = config['device_name_filter']
        self.key_map = config['key_map']

    async def update_config(self, partial_config: dict):
        """Update configuration partially and persist."""
        async with self._config_lock:
            config = {
                'enabled': self.enabled,
                'device_name_filter': self.device_name_filter,
                'key_map': self.key_map
            }
            if 'enabled' in partial_config:
                config['enabled'] = bool(partial_config['enabled'])
            if 'device_name_filter' in partial_config:
                config['device_name_filter'] = str(partial_config['device_name_filter'])
            if 'key_map' in partial_config and isinstance(partial_config['key_map'], dict):
                config['key_map'] = partial_config['key_map']

            # Written before the controller takes it: a refused write raises
            # here, leaving memory, the scanner and every screen on the config
            # the next boot will load.
            await self.settings_service.set_setting_strict('hardware.bt_remote', config)
            self.enabled = config['enabled']
            self.device_name_filter = config['device_name_filter']
            self.key_map = config['key_map']

            # Handle enable/disable transitions
            transitioned = False
            if self.enabled and not self.running:
                await self._ensure_bluetoothd()
                self._start_scanning()
                transitioned = True
            elif not self.enabled and self.running:
                # Stop before disconnecting: _stop_scanning() clears `running`,
                # so the monitor tasks that die when BlueZ drops the evdev nodes
                # cannot race a half-broadcast against the explicit one below.
                await self._stop_scanning()
                await self._disconnect_matching_devices()
                transitioned = True

        await self.state_machine.broadcast(
            BtRemoteConfigChanged(config=BtRemoteConfig(**config))
        )
        if transitioned:
            # The transition changed the monitored set, and _stop_scanning()
            # notifies nobody. The UI set `discovering`/`connected` optimistically
            # when it called us and has no other way to learn the real state.
            await self._broadcast_status()

    def get_status(self) -> dict:
        """Return current controller status (one entry per physical device)."""
        seen_macs = set()
        connected = []
        for path in self._monitored_paths:
            info = self._device_info.get(path, {"name": "unknown", "address": ""})
            mac = info.get("address", "").upper()
            if mac and mac in seen_macs:
                continue
            seen_macs.add(mac)
            connected.append({"path": path, **info})

        return {
            "available": EVDEV_AVAILABLE,
            "enabled": self.enabled,
            "running": self.running,
            "discovering": self._discovering,
            "connected_devices": connected,
            "device_name_filter": self.device_name_filter,
            "key_map": self.key_map
        }

    def get_device_info(self) -> list[dict]:
        """Return monitored devices (one entry per unique MAC) for battery polling."""
        seen_macs = set()
        devices = []
        for path in list(self._monitored_paths):
            info = self._device_info.get(path, {})
            address = info.get("address", "")
            if not address or address.upper() in seen_macs:
                continue
            seen_macs.add(address.upper())
            devices.append({
                "path": path,
                "address": address,
                "name": info.get("name", ""),
            })
        return devices

    async def _broadcast_status(self):
        """Broadcast current connection status via WebSocket."""
        status = self.get_status()
        paired = await self.is_paired()
        await self.state_machine.broadcast(BtRemoteStatusChanged(
            connected_devices=status["connected_devices"],
            discovering=status["discovering"],
            paired=paired,
        ))

    # ========================================================================
    # BATTERY (on-demand D-Bus read)
    # ========================================================================

    @staticmethod
    def _mac_to_dbus_path(address: str) -> str:
        """Convert MAC address to BlueZ D-Bus object path."""
        return "/org/bluez/hci0/dev_" + address.upper().replace(":", "_")

    async def read_battery_level(self, address: str) -> Optional[int]:
        """Read battery level for a connected device via D-Bus (one-shot).

        Called on-demand from the API, not continuously in the background.
        """
        if not DBUS_AVAILABLE:
            return None

        mac = address.upper()
        dev_path = self._mac_to_dbus_path(mac)
        bus = None
        try:
            bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
            introspection = await bus.introspect("org.bluez", dev_path)
            obj = bus.get_proxy_object("org.bluez", dev_path, introspection)
            props = obj.get_interface("org.freedesktop.DBus.Properties")
            variant = await props.call_get("org.bluez.Battery1", "Percentage")
            return variant.value
        except Exception as e:
            logger.debug("Battery read failed for %s: %s", mac, e)
            return None
        finally:
            if bus:
                with contextlib.suppress(Exception):
                    bus.disconnect()

    # ========================================================================
    # D-BUS RECONNECT LISTENER
    # ========================================================================

    async def _run_dbus_listener(self):
        """Maintain a persistent D-Bus connection to detect BLE reconnections instantly.

        Listens for PropertiesChanged signals on org.bluez.Device1 interfaces.
        When a device's Connected property becomes True, triggers an immediate
        evdev scan (after a short settle delay for kernel node creation).
        Auto-reconnects if the D-Bus connection drops.
        """
        while self.running:
            try:
                await self._connect_dbus_listener()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.info("D-Bus listener error: %s — reconnecting in %.0fs", e, DBUS_RECONNECT_DELAY)
                await asyncio.sleep(DBUS_RECONNECT_DELAY)

    async def _connect_dbus_listener(self):
        """Run a single D-Bus listener session until the bus disconnects."""
        bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        try:
            # Register match rule for BlueZ device property changes
            reply = await bus.call(Message(
                destination="org.freedesktop.DBus",
                path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus",
                member="AddMatch",
                signature="s",
                body=[_DBUS_MATCH_RULE],
            ))
            if reply.message_type == MessageType.ERROR:
                raise RuntimeError(f"D-Bus AddMatch failed: {reply.body}")

            bus.add_message_handler(self._on_dbus_message)
            logger.info("D-Bus PropertiesChanged listener active")

            disconnect_task = asyncio.create_task(bus.wait_for_disconnect())
            get_task = None
            try:
                while self.running:
                    get_task = asyncio.create_task(self._dbus_reconnect_queue.get())
                    done, _ = await asyncio.wait(
                        {disconnect_task, get_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if disconnect_task in done:
                        get_task.cancel()
                        return  # Bus dropped — outer loop will reconnect
                    # Reconnect event received — scan for new evdev nodes
                    get_task.result()
                    await asyncio.sleep(DBUS_EVDEV_SETTLE)
                    if self.running:
                        await self._scan_devices()
            finally:
                disconnect_task.cancel()
                if get_task and not get_task.done():
                    get_task.cancel()
        finally:
            with contextlib.suppress(Exception):
                bus.disconnect()

    def _on_dbus_message(self, msg):
        """Handle incoming D-Bus messages (synchronous callback).

        Filters for PropertiesChanged signals where Connected becomes True
        on BlueZ device objects, then enqueues a reconnect event.
        """
        if msg.message_type != MessageType.SIGNAL:
            return
        if msg.member != "PropertiesChanged":
            return
        if not msg.path or not msg.path.startswith("/org/bluez/hci0/dev_"):
            return

        body = msg.body
        if not body or len(body) < 2:
            return
        if body[0] != "org.bluez.Device1":
            return

        changed_props = body[1]
        connected_variant = changed_props.get("Connected")
        if connected_variant is None or not connected_variant.value:
            return

        logger.debug("D-Bus: BLE device connected at %s", msg.path)
        with contextlib.suppress(asyncio.QueueFull):
            self._dbus_reconnect_queue.put_nowait(msg.path)

    # ========================================================================
    # BLUETOOTHCTL HELPERS
    # ========================================================================

    async def _get_matching_devices(self, *device_args) -> list[tuple[str, str]]:
        """Return (address, name) pairs for BT devices matching the name filter.

        Args:
            *device_args: Arguments for `bluetoothctl devices` (e.g. "Connected", "Paired", "Blocked").
                          If empty, lists all known devices.
        """
        output = await self._run_bluetoothctl("devices", *device_args, capture_stdout=True)
        matches = []
        for line in output.splitlines():
            if not line.startswith("Device "):
                continue
            parts = line.split(" ", 2)
            if len(parts) < 3:
                continue
            address, name = parts[1], parts[2]
            if not _MAC_PATTERN.match(address):
                continue
            # An empty filter means "match nothing", never "match everything":
            # every consumer of this list is destructive (disconnect, remove bond,
            # trust+pair), so a filter that went blank must strand them, not aim
            # them at the A2DP phone.
            if not self.device_name_filter or self.device_name_filter.upper() not in name.upper():
                continue
            matches.append((address, name))
        return matches

    async def is_paired(self) -> bool:
        """Whether a matching remote is bonded in BlueZ.

        This is the durable "a remote is set up" signal: it stays true while
        the remote sleeps and disconnects (unlike the transient connected
        state), so the UI uses it to offer the "unpair" action.

        Not asked of a bluetoothd known to be stopped: the Bluetooth source
        stops it while the remote is disabled, bluetoothctl does not
        D-Bus-activate it, and every call would wait out its 10 s timeout to
        answer the same False — on each GET /api/bt-remote/status. A probe that
        cannot tell (None) still asks BlueZ.
        """
        if await self._systemd_manager.probe_active(self._bluetooth_service) is False:
            return False
        return bool(await self._get_matching_devices("Paired"))

    async def _disconnect_matching_devices(self):
        """Disconnect BT remote devices matching the name filter, KEEPING their
        BlueZ bond so they reconnect automatically later (e.g. after the
        controller is disabled then re-enabled). Bond removal is done only by
        forget_remote() — the explicit "unpair" action.

        Only affects devices whose name matches self.device_name_filter,
        leaving other BT connections (e.g. A2DP audio sources) untouched.

        A bluetoothd known to be stopped holds no connection, and is not asked,
        as in is_paired: at startup that wait held the whole API for 10 s.
        """
        if await self._systemd_manager.probe_active(self._bluetooth_service) is False:
            return
        for address, name in await self._get_matching_devices("Connected"):
            logger.info("Disconnecting BT remote device: %s (%s)", name, address)
            await self._run_bluetoothctl("disconnect", address)

    async def _remove_matching_bonds(self) -> list:
        """Remove all paired matching devices from BlueZ; returns the names of
        those whose `bluetoothctl remove` failed (the bond is still there)."""
        kept = []
        for address, name in await self._get_matching_devices("Paired"):
            logger.info("Removing bond: %s (%s)", name, address)
            if not await self._run_bluetoothctl("remove", address):
                kept.append(f"{name} ({address})")
        return kept

    async def _is_bt_connected(self, address: str) -> bool:
        """Check if a BT address is currently connected in BlueZ."""
        output = await self._run_bluetoothctl("devices", "Connected", capture_stdout=True)
        return address.upper() in output.upper()

    @staticmethod
    async def _run_bluetoothctl(
        *args,
        stdin_cmds: Optional[str] = None,
        capture_stdout: bool = False,
        timeout: int = 10,
    ) -> Union[str, bool]:
        """Execute a bluetoothctl command. Returns stdout (str) or success (bool)."""
        proc = await asyncio.create_subprocess_exec(
            "bluetoothctl", *args,
            stdin=asyncio.subprocess.PIPE if stdin_cmds else None,
            stdout=asyncio.subprocess.PIPE if capture_stdout else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await asyncio.wait_for(
                proc.communicate(input=stdin_cmds.encode() if stdin_cmds else None),
                timeout=timeout,
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            return "" if capture_stdout else False
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        return stdout.decode() if capture_stdout else proc.returncode == 0

    # ========================================================================
    # DEVICE SCANNING (evdev)
    # ========================================================================

    async def _periodic_scan(self):
        """Periodically scan for new BT HID devices in /dev/input/."""
        # Initial delay to let stale kernel evdev nodes disappear after re-enable
        await asyncio.sleep(2)
        while self.running:
            try:
                await self._scan_devices()
            except Exception as e:
                logger.error("Error scanning BT HID devices: %s", e)
            await asyncio.sleep(SCAN_INTERVAL)

    async def _scan_devices(self):
        """Scan /dev/input/ for matching BT HID devices.

        Uses a lock to prevent concurrent scans (e.g. from _run_discovery and _periodic_scan).
        BLE HID devices create multiple evdev nodes per connection — we monitor all of them
        (since only one carries the volume key events) but report a single device in status.
        """
        async with self._scan_lock:
            if not EVDEV_AVAILABLE or not self.running:
                return

            try:
                all_paths = evdev.list_devices()
            except OSError as e:
                # /dev/input unreadable or gone — expected on a dev host.
                logger.debug("Error listing input devices: %s", e)
                return
            except Exception as e:
                logger.warning("Unexpected error listing input devices: %s", e)
                return

            # Clean up disconnected devices
            active_paths = set(all_paths)
            for path in list(self._monitored_paths):
                if path not in active_paths:
                    info = self._device_info.get(path, {})
                    mac = info.get("address", "").upper()
                    self._drop_node(path)
                    logger.debug("BT HID node gone from the kernel table: %s", path)
                    if mac:
                        self._announce_loss(mac, info.get("name", ""))

            # Track which MACs we already monitor (for status broadcast dedup)
            macs_before = self._monitored_macs()

            # MAC -> name of each remote whose pending loss a node adopted here
            # cancelled: BlueZ recreating its nodes, all of them at once.
            recovered: Dict[str, str] = {}

            # Check for new matching devices
            for path in all_paths:
                if path in self._monitored_paths:
                    continue

                try:
                    device = evdev.InputDevice(path)
                except OSError as e:
                    # The node vanished between list_devices() and here, or we
                    # may not open it — both are ordinary, both are frequent.
                    logger.debug("Error opening device %s: %s", path, e)
                    continue
                except Exception as e:
                    logger.warning("Unexpected error opening device %s: %s", path, e)
                    continue

                try:
                    if not self._is_bt_hid_device(device):
                        device.close()
                        continue
                    # Verify the device is actually connected in BlueZ
                    if device.uniq and not await self._is_bt_connected(device.uniq):
                        logger.debug("Ignoring stale evdev node: %s (%s)", device.name, device.uniq)
                        device.close()
                        continue
                    self._monitored_paths.add(device.path)
                    self._device_info[device.path] = {"name": device.name, "address": device.uniq or ""}
                    task = asyncio.create_task(self._monitor_device(device))
                    self._monitor_tasks[device.path] = task
                    logger.debug("BT HID device found: %s (%s) at %s", device.name, device.uniq, device.path)
                    pending = self._pending_losses.pop(device.uniq.upper(), None)
                    if pending:
                        pending.cancel()
                        recovered[device.uniq.upper()] = device.name
                except OSError as e:
                    device.close()
                    logger.debug("Error checking device %s: %s", path, e)
                except Exception as e:
                    # Anything else is a fault in our own matching, not a device
                    # that went away — at debug it silently ignored every remote.
                    device.close()
                    logger.warning("Unexpected error checking device %s: %s", path, e)

            # Said once per remote, not per node: a remote publishes several
            # nodes, and a recreation (every node of it) is no news at info.
            new_macs = self._monitored_macs() - macs_before
            for address, device_name in recovered.items():
                logger.debug(
                    "BT HID device found: %s (%s), within %.0fs of losing its nodes: "
                    "no disconnection announced", device_name, address, NODE_LOSS_GRACE,
                )
            for address in sorted(new_macs - recovered.keys()):
                device_name = self._name_of(address)
                logger.info("BT HID device found: %s (%s)", device_name, address)

            # Broadcast only if a new MAC appeared (not for each additional evdev node)
            if new_macs:
                await self._broadcast_status()

    def _monitored_macs(self) -> set:
        """Return set of unique MAC addresses currently monitored."""
        return {
            info["address"].upper()
            for info in self._device_info.values()
            if info.get("address")
        }

    def _name_of(self, mac: str) -> str:
        """The device name of a monitored MAC (its nodes all carry the same)."""
        return next(
            (info.get("name", "") for info in self._device_info.values()
             if info.get("address", "").upper() == mac),
            "",
        )

    def _drop_node(self, path: str):
        """Forget one evdev node: clear its bookkeeping and cancel its monitor task.

        Not usable from _monitor_device's own teardown, where the task being
        dropped is the caller and cancelling it would abort that teardown.
        """
        self._device_info.pop(path, None)
        self._monitored_paths.discard(path)
        task = self._monitor_tasks.pop(path, None)
        if task and not task.done():
            task.cancel()

    def _announce_loss(self, mac: str, name: str):
        """Announce that the remote at `mac` lost its nodes, once NODE_LOSS_GRACE
        has passed without a new one.

        BlueZ recreates the uhid node of a remote that stays connected (ENODEV
        on the old node, a new one a second later), so a loss announced at once
        is a disconnection the panel draws and takes back. A second loss of the
        same remote during the wait joins the one already pending.
        """
        if not self.running or mac in self._pending_losses:
            return
        self._pending_losses[mac] = asyncio.create_task(self._announce_loss_after_grace(mac, name))

    async def _announce_loss_after_grace(self, mac: str, name: str):
        """The NODE_LOSS_GRACE wait of _announce_loss: cancelled by an adoption."""
        try:
            await asyncio.sleep(NODE_LOSS_GRACE)
            if self._pending_losses.get(mac) is asyncio.current_task():
                del self._pending_losses[mac]
            if not self.running:
                return
            if mac not in self._monitored_macs():
                logger.info("BT HID device disconnected: %s (no new node within %.0fs)", name, NODE_LOSS_GRACE)
            await self._broadcast_status()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Error announcing the loss of a BT HID device: %s", e)

    def _cancel_all_for_mac(self, address: str):
        """Cancel all monitor tasks for a given MAC (BLE HID has multiple evdev nodes)."""
        mac = address.upper()
        for path in list(self._monitored_paths):
            info = self._device_info.get(path, {})
            if info.get("address", "").upper() == mac:
                self._drop_node(path)

    def _is_bt_hid_device(self, device) -> bool:
        """Check if a device is a matching BT HID device."""
        capabilities = device.capabilities(verbose=False)
        if evdev.ecodes.EV_KEY not in capabilities:
            return False

        if not device.uniq:
            return False

        if self.device_name_filter:
            if self.device_name_filter.upper() not in device.name.upper():
                return False

        supported_keys = set(capabilities.get(evdev.ecodes.EV_KEY, []))
        configured_keycodes = {int(k) for k in self.key_map.keys()}
        if not supported_keys & configured_keycodes:
            return False

        return True

    # ========================================================================
    # AUTO-DISCOVERY + AUTO-PAIR (bluetoothctl)
    # ========================================================================

    async def trigger_discovery(self) -> dict:
        """Trigger an immediate reconnect or discovery + pair attempt."""
        if not EVDEV_AVAILABLE:
            return {"status": "error", "message": "evdev not available"}
        if not self.enabled:
            return {"status": "error", "message": "BT remote is disabled"}
        if self._monitored_paths:
            # Nothing else broadcasts on this path, and the UI is waiting on a
            # status to clear the `discovering` it set before calling.
            await self._broadcast_status()
            return {"status": "already_connected", "message": "Device already connected"}

        # A second press waits on the run in progress: a run of its own would
        # be one the off does not cancel.
        task = self._manual_discovery_task
        if task is None or task.done():
            task = self._manual_discovery_task = asyncio.create_task(self._run_manual_discovery())
        try:
            # Shielded: a caller that goes away must not stop the run for another.
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return {"status": "cancelled", "message": "BT remote stopped during discovery"}

    async def _run_manual_discovery(self) -> dict:
        """The Search button's run: reconnect a bonded remote, else scan and pair."""
        logger.info("Manual BT discovery triggered")

        # Try lightweight reconnect first for paired devices
        for address, name in await self._get_matching_devices("Paired"):
            if await self._run_bluetoothctl("connect", address, timeout=8):
                logger.info("Reconnected paired device: %s (%s)", name, address)
                await asyncio.sleep(1)
                await self._scan_devices()
                if self._monitored_paths:
                    return {"status": "success", "message": "Device reconnected"}

        # No paired device responded — run full discovery
        await self._auto_discover_and_pair()

        if self._monitored_paths:
            return {"status": "success", "message": "Device found and connected"}
        return {"status": "not_found", "message": "No matching device found"}

    async def forget_remote(self) -> dict:
        """Disconnect and remove the BlueZ bond for all matching remotes.

        Clears the durable pairing so a different remote can be paired on the
        next discovery. Safe to call whether or not a remote is currently
        connected (a sleeping remote keeps its bond until removed here).
        """
        if not EVDEV_AVAILABLE:
            return {"status": "error", "message": "evdev not available"}

        logger.info("Unpairing BT remote (disconnect + remove bond)")
        await self._disconnect_matching_devices()
        kept = await self._remove_matching_bonds()
        # Refresh evdev monitoring so a now-disconnected device leaves the
        # status, then broadcast the new state — covers both the connected case
        # (scan drops the node) and the asleep case (no node, explicit
        # broadcast still reflects the bond BlueZ now reports).
        if self.running:
            await self._scan_devices()
        await self._broadcast_status()
        if kept:
            # The route answers this as a failure, so the panel keeps its
            # "Unpair" button over a bond that would reconnect the remote.
            return {"status": "error", "message": f"BlueZ kept the bond of {', '.join(kept)}"}
        return {"status": "success", "message": "Remote unpaired"}

    async def _startup_discovery(self):
        """Bring a remote back at startup, then stop touching the adapter.

        BOOT_ATTEMPTS tries, because BlueZ is often not ready when the backend
        comes up. Nothing here reaches the adapter again afterwards: a bonded
        remote reconnects itself — it advertises when used, BlueZ auto-connects a
        trusted device, and _run_dbus_listener adopts the evdev node that appears
        — and pairing a new one is a manual act behind POST /api/bt-remote/discover.

        This used to retry forever, every 300 s. The attempt is only reachable
        while the remote is *not* connected, so it only ever fired at one that was
        asleep, off or out of range, and each try paged it on the adapter carrying
        A2DP audio. Measured on a unit: 40 s of the incoming stream at a third of
        its packet rate, every 308 s, for a reconnect the remote performs itself.
        """
        await asyncio.sleep(6)

        for attempt in range(BOOT_ATTEMPTS):
            if not self.running or self._monitored_paths:
                return
            try:
                paired = await self._get_matching_devices("Paired")
                if paired:
                    address, name = paired[0]
                    if await self._run_bluetoothctl("connect", address, timeout=8):
                        logger.info("Reconnected paired device: %s (%s)", name, address)
                        await asyncio.sleep(1)
                        await self._scan_devices()
                else:
                    await self._auto_discover_and_pair()
            except Exception as e:
                logger.error("Error in BT auto-discovery: %s", e)

            if attempt < BOOT_ATTEMPTS - 1:
                await asyncio.sleep(BOOT_RETRY_INTERVAL)

    async def _auto_discover_and_pair(self):
        """Scan for matching BT devices and auto-pair them."""
        if self._discovering:
            return
        self._discovering = True
        await self._broadcast_status()
        try:
            await self._run_discovery()
        finally:
            self._discovering = False
            await self._broadcast_status()

    async def _run_discovery(self):
        """Discover and pair a new matching BT device via full scan+pair sequence.

        Called at startup when no matching device is bonded, and by the Search
        button when no bonded one answered a reconnect — reconnecting bonded
        devices is the callers' (_startup_discovery, _run_manual_discovery).
        """
        logger.debug("Starting BT discovery for '%s' devices...", self.device_name_filter)

        # Phase 1: BT scan (separate session is fine, populates daemon cache)
        scan_proc = await asyncio.create_subprocess_exec(
            "bluetoothctl",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            scan_proc.stdin.write(b"scan on\n")
            await scan_proc.stdin.drain()
            await asyncio.sleep(DISCOVERY_DURATION)
            scan_proc.stdin.write(b"scan off\nquit\n")
            await scan_proc.stdin.drain()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(scan_proc.wait(), timeout=5)
        except asyncio.CancelledError:
            raise
        finally:
            if scan_proc.returncode is None:
                scan_proc.kill()
                await scan_proc.wait()

        if self._monitored_paths:
            return  # Device found by periodic_scan during discovery

        # Phase 2: find matching device from daemon cache
        matches = await self._get_matching_devices()
        if not matches:
            logger.debug("No matching BT device found during discovery")
            return
        address, name = matches[0]
        logger.info("Discovered matching BT device: %s (%s)", name, address)

        # Phase 3: trust + pair + connect in single session.
        # BLE devices may become unavailable between separate bluetoothctl calls,
        # so all pairing commands must run in the same process.
        pair_proc = await asyncio.create_subprocess_exec(
            "bluetoothctl",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            pair_proc.stdin.write(f"trust {address}\n".encode())
            await pair_proc.stdin.drain()
            await asyncio.sleep(1)

            pair_proc.stdin.write(f"pair {address}\n".encode())
            await pair_proc.stdin.drain()
            await asyncio.sleep(10)  # Wait for BLE pairing to complete

            pair_proc.stdin.write(f"connect {address}\nquit\n".encode())
            await pair_proc.stdin.drain()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(pair_proc.wait(), timeout=10)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Error in BT pairing: %s", e)
        finally:
            if pair_proc.returncode is None:
                pair_proc.kill()
                await pair_proc.wait()

        # Verify result using BlueZ daemon state
        if await self._is_bt_connected(address):
            logger.info("Auto-paired BT device: %s (%s)", name, address)
            await asyncio.sleep(1)
            await self._scan_devices()
        else:
            logger.warning("Pairing/connect failed for %s (%s)", name, address)

    # ========================================================================
    # EVENT MONITORING
    # ========================================================================

    async def _monitor_device(self, device):
        """Monitor a single evdev device for key events."""
        device_name = device.name
        device_path = device.path
        device_mac = (self._device_info.get(device_path, {}).get("address", "") or device.uniq or "").upper()
        device_disconnected = False
        logger.debug("Monitoring BT HID device: %s", device_name)

        try:
            async for event in device.async_read_loop():
                if not self.running:
                    break

                # Only process key press events (value==1)
                if event.type != evdev.ecodes.EV_KEY or event.value != 1:
                    continue

                keycode_str = str(event.code)
                action = self.key_map.get(keycode_str)
                if not action:
                    continue

                logger.debug("BT HID key: code=%d -> action=%s", event.code, action)
                self.screen_controller.on_local_control()

                if action == "click":
                    await self._dispatcher.on_click()
                else:
                    await self._dispatch_action(action)

        except OSError as e:
            # Often BlueZ recreating the node of a remote still connected: the
            # disconnection is _announce_loss's to say, after its grace.
            logger.debug("BT HID node lost at %s (%s)", device_path, e)
            device_disconnected = True
        except asyncio.CancelledError:
            logger.debug("Monitor cancelled for %s", device_name)
        except Exception as e:
            logger.error("Error monitoring BT HID device %s: %s", device_name, e)
            device_disconnected = True
        finally:
            info = self._device_info.pop(device_path, {})
            address = info.get("address", "")
            mac = (address or device_mac).upper()
            self._monitored_paths.discard(device_path)
            self._monitor_tasks.pop(device_path, None)
            with contextlib.suppress(Exception):
                device.close()

            if device_disconnected and mac:
                # BLE HID creates multiple evdev nodes per connection.
                # When one dies, the others are stale — cancel them all.
                # Their own teardown announces nothing: whoever cancels a
                # monitor (this, the scan, the off) reports the change itself.
                self._cancel_all_for_mac(mac)
                self._announce_loss(mac, device_name)

    # ========================================================================
    # ACTION DISPATCH
    # ========================================================================

    async def _dispatch_action(self, action: str):
        """Dispatch a non-click action (volume only)."""
        try:
            if action in ("volume_up", "volume_down"):
                step = self.volume_service.volume_config.step_bt_remote_db
                self._volume.accumulate(step if action == "volume_up" else -step)
            else:
                logger.debug("Unknown BT remote action: %s", action)

        except Exception as e:
            logger.error("Error dispatching BT remote action '%s': %s", action, e)

