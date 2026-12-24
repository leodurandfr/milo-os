# backend/dependencies.py
"""
Service Registry for Milo - Feature-based architecture.

Replaces dependency-injector with a simple dict-based registry.
Supports lazy singleton creation and circular dependency resolution.
"""
import asyncio
import logging
from typing import Any, Dict, Optional

from backend.config.constants import SPOTIFY_HISTORY_FILE, SPOTIFY_PROFILES_FILE

logger = logging.getLogger(__name__)

# Service registry - singleton instances
_services: Dict[str, Any] = {}

_init_task: Optional[asyncio.Task] = None


def get_service(name: str) -> Any:
    """
    Get a service by name, creating it if needed.

    Services are created lazily on first access.
    """
    if name not in _services:
        _services[name] = _create_service(name)
    return _services[name]


def get_init_task() -> Optional[asyncio.Task]:
    """Get the initialization task for awaiting in lifespan."""
    return _init_task


# =============================================================================
# Service Factory
# =============================================================================

def _import(module: str, attr: str):
    """Import a single attribute from a module (lazy per-service import)."""
    from importlib import import_module
    return getattr(import_module(module), attr)


def _create_rotary_controller():
    """Create RotaryVolumeController with GPIO pins from hardware.json."""
    hardware_service = get_service("hardware_service")
    if not hardware_service.get_rotary_enabled():
        logging.getLogger(__name__).info("Rotary encoder disabled in hardware config")
        return None
    clk, dt, sw = hardware_service.get_rotary_pins()
    return _import("backend.hardware.rotary", "RotaryVolumeController")(
        volume_service=get_service("volume_service"),
        state_machine=get_service("audio_state_machine"),
        screen_controller=get_service("screen_controller"),
        clk_pin=clk, dt_pin=dt, sw_pin=sw
    )


def _create_service(name: str) -> Any:
    """
    Factory for creating service instances.

    Services are created with their direct dependencies only.
    Circular dependencies are resolved in initialize_services().

    Each creator imports only the modules it needs to avoid loading
    all 20+ modules on every lazy service creation call.
    """
    creators = {
        # Core services (no dependencies or simple deps)
        "systemd_manager": lambda: _import("backend.core.systemd", "SystemdServiceManager")(),
        "settings_service": lambda: _import("backend.core.settings", "SettingsService")(),
        "hardware_service": lambda: _import("backend.hardware.service", "HardwareService")(),
        "snapcast_service": lambda: _import("backend.core.multiroom.snapcast", "SnapcastService")(
            host=_import("backend.core.multiroom.snapcast", "SNAPSERVER_CONTROL_ADDRESS"),
            port=_import("backend.core.multiroom.snapcast", "SNAPSERVER_CONTROL_PORT"),
        ),
        "websocket_manager": lambda: _import("backend.ws", "WebSocketManager")(),

        # Services with dependencies
        "audio_state_machine": lambda: _import("backend.core.state", "AudioStateMachine")(),
        "client_registry_service": lambda: _import("backend.core.multiroom.client_registry", "ClientRegistryService")(
            settings_service=get_service("settings_service")
        ),

        # The analysis only reads: it measures the fleet and broadcasts a
        # proposal. Applying it stays with PUT /api/routing/snapcast/server-config
        # so the snapserver config keeps exactly one writer.
        "calibration_service": lambda: _import(
            "backend.core.multiroom.calibration_service", "CalibrationService"
        )(
            state_machine=get_service("audio_state_machine"),
            probe_service=_import(
                "backend.core.multiroom.calibration_probe", "CalibrationProbeService"
            )(
                client_registry=get_service("client_registry_service"),
                network_service=get_service("network_service"),
            ),
        ),
        "camilladsp_service": lambda: _import("backend.core.equalizer", "CamillaDSPService")(
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager"),
        ),
        "audio_routing_service": lambda: _import("backend.core.multiroom", "AudioRoutingService")(
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager"),
            snapcast_service=get_service("snapcast_service"),
            camilladsp_service=get_service("camilladsp_service")
        ),
        "snapcast_websocket_service": lambda: _import("backend.core.multiroom.websocket", "SnapcastWebSocketService")(
            state_machine=get_service("audio_state_machine"),
            routing_service=get_service("audio_routing_service"),
            settings_service=get_service("settings_service"),
            host=_import("backend.core.multiroom.snapcast", "SNAPSERVER_CONTROL_ADDRESS"),
            port=_import("backend.core.multiroom.snapcast", "SNAPSERVER_CONTROL_PORT"),
            snapcast_service=get_service("snapcast_service"),
            crossover_service=get_service("crossover_service"),
            equalizer_client_proxy_service=get_service("equalizer_client_proxy_service"),
            pending_clients_service=get_service("pending_clients_service"),
            satellite_wifi_service=get_service("satellite_wifi_service"),
            satellite_timezone_service=get_service("satellite_timezone_service"),
            satellite_secret=get_service("satellite_secret"),
            satellite_update_service=get_service("satellite_update_service"),
        ),
        "equalizer_client_proxy_service": lambda: _import("backend.core.equalizer", "EqualizerClientProxyService")(
            routing_service=get_service("audio_routing_service")
        ),
        "volume_service": lambda: _import("backend.core.volume", "VolumeService")(
            state_machine=get_service("audio_state_machine"),
            snapcast_service=get_service("snapcast_service"),
            settings_service=get_service("settings_service"),
            camilladsp_service=get_service("camilladsp_service"),
            equalizer_client_proxy_service=get_service("equalizer_client_proxy_service"),
            hardware_service=get_service("hardware_service"),
            equalizer_router=get_service("equalizer_router")
        ),
        "rotary_controller": lambda: _create_rotary_controller(),
        "screen_controller": lambda: _import("backend.hardware.screen", "ScreenController")(
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            hardware_service=get_service("hardware_service"),
            systemd_manager=get_service("systemd_manager")
        ),
        "bt_remote_controller": lambda: _import("backend.hardware.bt_remote", "BtRemoteController")(
            volume_service=get_service("volume_service"),
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager"),
            bluetooth_service=get_service("bluetooth_source").bluetooth_service,
            screen_controller=get_service("screen_controller")
        ),
        "ir_remote_controller": lambda: _import("backend.hardware.ir_remote", "IrRemoteController")(
            volume_service=get_service("volume_service"),
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            screen_controller=get_service("screen_controller")
        ),
        "fan_controller": lambda: _import("backend.hardware.fan", "FanController")(
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service")
        ),
        "pending_clients_service": lambda: _import("backend.core.multiroom.pending_clients", "PendingClientsService")(
            state_machine=get_service("audio_state_machine")
        ),
        "crossover_service": lambda: _import("backend.core.multiroom.crossover", "CrossoverService")(
            settings_service=get_service("settings_service"),
            camilladsp_service=get_service("camilladsp_service"),
            state_machine=get_service("audio_state_machine"),
            volume_service=get_service("volume_service"),
            proxy_service=get_service("equalizer_client_proxy_service")
        ),
        "multiroom_equalizer_service": lambda: _import("backend.core.equalizer", "MultiroomEqualizerService")(
            client_registry_service=get_service("client_registry_service"),
            camilladsp_service=get_service("camilladsp_service"),
            proxy_service=get_service("equalizer_client_proxy_service"),
            routing_service=get_service("audio_routing_service"),
            equalizer_router=get_service("equalizer_router"),
            state_machine=get_service("audio_state_machine")
        ),
        "equalizer_router": lambda: _create_equalizer_router(),
        "levels_monitor": lambda: _import("backend.core.equalizer", "LevelsMonitor")(
            state_machine=get_service("audio_state_machine"),
            equalizer_router=get_service("equalizer_router"),
            camilladsp_service=get_service("camilladsp_service")
        ),

        # Network service (Ethernet + WiFi)
        "network_service": lambda: _import("backend.core.network.service", "NetworkService")(
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service")
        ),
        "satellite_wifi_service": lambda: _import("backend.core.multiroom.satellite_wifi", "SatelliteWifiService")(
            network_service=get_service("network_service"),
            client_registry_service=get_service("client_registry_service"),
        ),
        "satellite_timezone_service": lambda: _import("backend.core.multiroom.satellite_timezone", "SatelliteTimezoneService")(
            client_registry_service=get_service("client_registry_service"),
        ),
        # What a satellite's paths to root require of this server: handed over
        # at every admission, carried by the update push and the relays. Each
        # satellite's answer lands where Multiroom reads it.
        "satellite_secret": lambda: _import("backend.core.multiroom.satellite_http", "SatelliteSecret")(
            client_registry_service=get_service("client_registry_service"),
            pending_clients_service=get_service("pending_clients_service"),
        ),
        "wifi_adoption_service": lambda: _import("backend.core.multiroom.wifi_adoption", "WifiAdoptionService")(
            network_service=get_service("network_service")
        ),

        # System utilities
        # The files set aside because they could not be read, kept until the
        # owner acknowledges the banner that names them.
        "notice_service": lambda: _import("backend.core.system.notices", "SetAsideNotices")(
            state_machine=get_service("audio_state_machine"),
        ),
        # How long the journal is kept: the one caller of milo-set-journal-retention,
        # and the reconcile of its drop-in with the setting at each start.
        "journal_retention_service": lambda: _import(
            "backend.core.system.journal_retention", "JournalRetentionService"
        )(settings_service=get_service("settings_service")),
        "hostname_conflict_service": lambda: _import("backend.core.system", "HostnameConflictService")(systemd_manager=get_service("systemd_manager")),
        # What tells this server from another on the "Another Milō detected"
        # takeover: its in-service date and what it holds, and the other's.
        "unit_identity_service": lambda: _import("backend.core.system.identity", "UnitIdentityService")(
            settings_service=get_service("settings_service"),
            hardware_service=get_service("hardware_service"),
            client_registry_service=get_service("client_registry_service"),
            hostname_conflict_service=get_service("hostname_conflict_service"),
            network_service=get_service("network_service"),
        ),
        "connectivity_service": lambda: _import("backend.core.connectivity", "ConnectivityService")(),

        # Diagnostic report (Settings › Device › Diagnostic). Reads only; holds
        # no state, spawns no task, and every dependency below is optional at
        # the collector level — the report has to be produced by a backend that
        # is partly dead, which is when it is asked for.
        "diagnostic_service": lambda: _import("backend.core.system.diagnostic", "DiagnosticService")(
            settings_service=get_service("settings_service"),
            hardware_service=get_service("hardware_service"),
            state_machine=get_service("audio_state_machine"),
            routing_service=get_service("audio_routing_service"),
            camilladsp_service=get_service("camilladsp_service"),
            snapcast_service=get_service("snapcast_service"),
            registry_service=get_service("client_registry_service"),
            # UpdateService extends VersionService: the installed-version reads
            # this needs are the same object the update manager uses.
            version_service=get_service("satellite_update_service"),
            connectivity_service=get_service("connectivity_service"),
            hostname_conflict_service=get_service("hostname_conflict_service"),
            # The WiFi networks NetworkManager holds, which the report must not name.
            network_service=get_service("network_service"),
        ),

        # The logs page (Settings › System › Logs). Reads on demand, through
        # the diagnostic's Redactor and its speaker reads; no state, no task.
        "log_service": lambda: _import("backend.core.system.logs", "LogService")(
            diagnostic_service=get_service("diagnostic_service"),
            version_service=get_service("satellite_update_service"),
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
        ),

        # Lyrics (transverse Lyrics app — LRCLIB lookup + disk cache; no source, no boot init)
        "lyrics_service": lambda: _import("backend.core.lyrics", "LyricsService")(),
        "push_token_registry": lambda: _import("backend.core.push", "PushTokenRegistry")(),
        "apns_client": lambda: _import("backend.core.push", "ApnsClient")(),
        "push_service": lambda: _import("backend.core.push", "PushService")(
            token_registry=get_service("push_token_registry"),
            apns_client=get_service("apns_client"),
            volume_service=get_service("volume_service"),
            client_registry_service=get_service("client_registry_service"),
        ),

        # Update services
        "update_service": lambda: _import("backend.core.updates", "UpdateService")(
            systemd_manager=get_service("systemd_manager"),
            satellite_update_service=get_service("satellite_update_service"),
            settings_service=get_service("settings_service")
        ),
        "update_availability_service": lambda: _import("backend.core.updates", "UpdateAvailabilityService")(
            update_service=get_service("update_service"),
            satellite_update_service=get_service("satellite_update_service"),
            state_machine=get_service("audio_state_machine"),
        ),
        # What the image leaves to the unit: the components a Dock app needs,
        # installed one at a time once the link is up (core/installs/).
        "install_service": lambda: _import("backend.core.installs", "InstallService")(
            settings_service=get_service("settings_service"),
            update_service=get_service("update_service"),
            connectivity_service=get_service("connectivity_service"),
        ),
        "satellite_update_service": lambda: _import("backend.core.updates", "SatelliteUpdateService")(
            snapcast_service=get_service("snapcast_service"),
            client_registry_service=get_service("client_registry_service"),
            settings_service=get_service("settings_service"),
            satellite_secret=get_service("satellite_secret"),
        ),

        # Audio sources
        "spotify_source": lambda: _import("backend.sources.spotify", "SpotifySource")(
            config={
                "config_path": "/var/lib/milo/go-librespot/config.yml",
                "profiles_path": str(SPOTIFY_PROFILES_FILE),
                "history_path": str(SPOTIFY_HISTORY_FILE),
                # Who is in the account's Spotify Jam, from Spotify (jam.py).
                "follow_jam": True,
            },
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager")
        ),
        "mac_source": lambda: _import("backend.sources.mac", "MacSource")(
            config={},
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager")
        ),
        # Reads only, like the Snapcast analysis: it proposes both halves of the
        # Mac link and PUT /api/settings/mac-roc stays their one writer.
        "mac_link_calibration_service": lambda: _import("backend.core.mac_link.calibration_service", "MacLinkCalibrationService")(
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager"),
            mac_source=get_service("mac_source"),
        ),
        "bluetooth_source": lambda: _import("backend.sources.bluetooth", "BluetoothSource")(
            config={
                "bluetooth_service": "bluetooth.service",
                "stop_bluetooth_on_exit": True,
                "auto_agent": True
            },
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager")
        ),
        "radio_source": lambda: _import("backend.sources.radio", "RadioSource")(
            config={"mpv_socket": "/run/milo/radio-ipc.sock"},
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager")
        ),
        "podcast_source": lambda: _import("backend.sources.podcast", "PodcastSource")(
            config={"mpv_socket": "/run/milo/podcast-ipc.sock"},
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager")
        ),
        "airplay_source": lambda: _import("backend.sources.airplay", "AirPlaySource")(
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager")
        ),
        "cd_source": lambda: _import("backend.sources.cd", "CdSource")(
            config={"mpv_socket": "/run/milo/cd-ipc.sock"},
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager")
        ),
        "qobuz_source": lambda: _import("backend.sources.qobuz", "QobuzSource")(
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager")
        ),
        "tidal_source": lambda: _import("backend.sources.tidal", "TidalSource")(
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager")
        ),
        "music_library_source": lambda: _import("backend.sources.music_library", "MusicLibrarySource")(
            config={"mpv_socket": "/run/milo/music_library-ipc.sock"},
            state_machine=get_service("audio_state_machine"),
            settings_service=get_service("settings_service"),
            systemd_manager=get_service("systemd_manager")
        ),
    }

    if name not in creators:
        raise ValueError(f"Unknown service: {name}")

    return creators[name]()


def _create_equalizer_router():
    """Create EqualizerRouter with dependencies."""
    from backend.core.multiroom.equalizer_router import EqualizerRouter

    return EqualizerRouter(
        client_registry=get_service("client_registry_service"),
        camilladsp_service=get_service("camilladsp_service"),
        proxy_service=get_service("equalizer_client_proxy_service")
    )


# =============================================================================
# Service Initialization
# =============================================================================

async def initialize_services() -> None:
    """
    Initialize services after creation.

    STEPS:
    1. Retrieve instances (triggers lazy creation)
    2. Resolve circular dependencies via setters
    3. Register sources in state machine
    4. Start parallel async initialization

    The steps run in this order, but within STEP 2 only one thing is actually
    order-sensitive: the registry-subscription block at the end (subscribers are
    notified in subscription order). Every other STEP 2 line is a plain
    assignment and commutes. The cross-step constraints are STEP 3 before the
    async init, and STEP 3b writing the env files before any source unit starts
    — both stated where they apply.
    """
    from backend.core.models.audio_state import AudioSource

    # =========================================================================
    # STEP 1: Retrieve instances (triggers lazy creation)
    # =========================================================================
    settings_service = get_service("settings_service")
    hardware_service = get_service("hardware_service")
    state_machine = get_service("audio_state_machine")
    routing_service = get_service("audio_routing_service")
    volume_service = get_service("volume_service")
    rotary_controller = get_service("rotary_controller")
    screen_controller = get_service("screen_controller")
    bt_remote_controller = get_service("bt_remote_controller")
    ir_remote_controller = get_service("ir_remote_controller")
    fan_controller = get_service("fan_controller")
    snapcast_websocket_service = get_service("snapcast_websocket_service")
    camilladsp_service = get_service("camilladsp_service")
    crossover_service = get_service("crossover_service")
    client_registry_service = get_service("client_registry_service")
    websocket_manager = get_service("websocket_manager")
    pending_clients_service = get_service("pending_clients_service")
    # Created at boot for API access; all deps are constructor-injected, so no
    # STEP 2 wiring and no local handle is needed.
    get_service("multiroom_equalizer_service")
    hostname_conflict_service = get_service("hostname_conflict_service")
    connectivity_service = get_service("connectivity_service")
    network_service = get_service("network_service")
    push_token_registry = get_service("push_token_registry")
    apns_client = get_service("apns_client")
    push_service = get_service("push_service")
    satellite_secret = get_service("satellite_secret")
    notice_service = get_service("notice_service")

    state_machine.ws_manager = websocket_manager
    hostname_conflict_service.set_state_machine(state_machine)
    # Cycle: state_machine ↔ connectivity_service
    #   state_machine reads the NM level to derive each source's availability;
    #   connectivity broadcasts its own event through the state machine and
    #   asks it to republish the state.
    connectivity_service.set_state_machine(state_machine)
    state_machine.connectivity_service = connectivity_service
    # network_service → connectivity_service, one direction only. NM emits a
    # connectivity change solely when its own family-agnostic verdict moves, and
    # measurement showed it does not move when an uplink dies while IPv6 keeps
    # answering. A link change is the only other signal the appliance gets.
    network_service.set_connectivity_service(connectivity_service)

    # Cycle: state_machine ↔ install_service
    #   the state machine reads a component's install into the availability and
    #   asks for it at a start; the install service publishes the state when
    #   an install moves, and selects its source again once it lands.
    install_service = get_service("install_service")
    install_service.set_state_machine(state_machine)
    state_machine.install_service = install_service
    # Cycle: network_service ↔ satellite_wifi_service
    #   the satellites are handed the server's WiFi credentials, which this
    #   service reads; it is also the one that sees that WiFi come up.
    network_service.set_satellite_wifi_service(get_service("satellite_wifi_service"))
    # Plain assignment, like its three siblings above: broadcast() calls into
    # it synchronously, and the service needs the machine back to read the
    # state it publishes. Both directions are set here, nothing else reads them.
    state_machine.push_service = push_service
    push_service.set_state_machine(state_machine)

    # =========================================================================
    # STEP 2: Wire the dependencies that CANNOT be constructor-injected.
    # =========================================================================
    # Acyclic deps are injected in _create_service (lazy get_service() guarantees
    # creation order). What remains here breaks a genuine A↔B cycle, or enforces a
    # subscription ordering — each block says which. Adding a new acyclic dep goes
    # in the factory, NOT here.

    # Cycle: routing_service ↔ state_machine
    #   routing carries the active source through state_machine.reroute_active_source()
    #   and broadcasts through it; state_machine reads back
    #   routing.multiroom_enabled for composing the state, and has routing point
    #   the rooms at a source's stream before starting it (point_multiroom_at) —
    #   never for a transition decision.
    routing_service.set_state_machine(state_machine)
    state_machine.routing_service = routing_service

    # Cycle: routing_service ↔ snapcast_websocket_service
    #   snapcast_ws is constructed with routing_service; routing needs it back to
    #   start/stop the control WS on a multiroom toggle.
    routing_service.set_snapcast_websocket_service(snapcast_websocket_service)

    # snapcast_service sends every JSON-RPC request over the control WebSocket
    # snapcast_ws holds, which is constructed with snapcast_service.
    get_service("snapcast_service").set_control_channel(snapcast_websocket_service)

    # Cycle: state_machine ↔ camilladsp_service
    #   state_machine reads effects_enabled when composing the state;
    #   camilladsp needs state_machine to broadcast.
    state_machine.camilladsp_service = camilladsp_service
    camilladsp_service.set_state_machine(state_machine)

    # Cycle: camilladsp_service ↔ volume_service
    #   volume is constructed with camilladsp; camilladsp calls back to re-apply
    #   the current volume after a reconnection.
    camilladsp_service.set_on_reconnect_callback(volume_service.reapply_current_volume)

    # Cycle: volume_service ↔ snapcast_websocket_service
    volume_service.set_snapcast_websocket_service(snapcast_websocket_service)
    snapcast_websocket_service.set_volume_service(volume_service)

    # Cycle: volume_service ↔ routing_service
    #   volume reads routing for multiroom-mode detection; routing pushes volume
    #   on mode changes.
    volume_service.set_routing_service(routing_service)
    routing_service.set_volume_service(volume_service)

    # Cycle: volume_service ↔ equalizer_router
    #   volume is constructed with the router; the router reads back the local
    #   DAC flag, whose one home is the volume service, to decide whether this
    #   unit's daemon gets the level or unity, and the MAC the volume service
    #   keys the local level by, to recognize this unit in a target the
    #   registry does not hold.
    equalizer_router = get_service("equalizer_router")
    equalizer_router.set_local_volume_control_source(
        lambda: volume_service.volume_control
    )
    equalizer_router.set_local_mac_source(
        lambda: volume_service.state_store.local_mac_id
    )

    # Cycle: airplay_source / spotify_source ↔ volume_service
    #   the sender's slider sets Milō's volume, and every volume state that goes
    #   out moves the sender's slider back (Spotify's only while the settings
    #   allow its app's slider). Not a factory dep: a source's constructor is
    #   the same four arguments for every source.
    get_service("airplay_source").set_volume_service(volume_service)
    get_service("spotify_source").set_volume_service(volume_service)

    # Fail loud on a missing state back-reference. state() reads
    # multiroom_enabled / equalizer_effects_enabled / the connectivity level
    # (and a component's install) through these four and falls back to the
    # benign value when one is unset —
    # indistinguishable on the wire from "multiroom off, effects off, network
    # fine", so a wiring regression would ship as a silent UI lie rather than a
    # crash.
    for attr in ("routing_service", "camilladsp_service", "connectivity_service", "install_service"):
        if getattr(state_machine, attr) is None:
            raise RuntimeError(
                f"state_machine.{attr} not wired — the state would report its "
                f"global flag as False for every client."
            )

    # Ordered registry subscriptions (NOT cycles — ClientRegistryService holds no
    # back-reference; the constraint is subscription order, not construction).
    # The volume state store MUST subscribe before the snapcast WS broadcaster,
    # so volume state is current when a registry event fires a multiroom broadcast.
    volume_service.attach_registry(client_registry_service)
    crossover_service.set_registry(client_registry_service)
    snapcast_websocket_service.set_registry(client_registry_service)

    # =========================================================================
    # STEP 3: Register sources (MUST be done BEFORE init_async)
    # =========================================================================
    state_machine.register_source(AudioSource.SPOTIFY, get_service("spotify_source"))
    state_machine.register_source(AudioSource.BLUETOOTH, get_service("bluetooth_source"))
    state_machine.register_source(AudioSource.MAC, get_service("mac_source"))
    state_machine.register_source(AudioSource.RADIO, get_service("radio_source"))
    state_machine.register_source(AudioSource.PODCAST, get_service("podcast_source"))
    state_machine.register_source(AudioSource.AIRPLAY, get_service("airplay_source"))
    state_machine.register_source(AudioSource.CD, get_service("cd_source"))
    state_machine.register_source(AudioSource.QOBUZ, get_service("qobuz_source"))
    state_machine.register_source(AudioSource.TIDAL, get_service("tidal_source"))
    state_machine.register_source(AudioSource.MUSIC_LIBRARY, get_service("music_library_source"))

    # =========================================================================
    # STEP 3b: Write routing.env / mac.env / snapclient.env synchronously BEFORE async init
    # =========================================================================
    # Audio source systemd services read their EnvironmentFiles at start.
    # If they start before routing_service.initialize() completes (which runs
    # in async init_async), they would read stale values. Pre-writing here
    # guarantees the three env files match settings.json before any service starts.
    #
    # This is also the boot's first read of settings.json, through the sync
    # reader — so an unreadable file is set aside here, and the env files are
    # derived from the defaults rather than from a shape nobody validated.
    #
    # A card that refuses the write must not cost the whole unit: without this,
    # the backend never starts, and nothing is left to say why.
    try:
        await routing_service.regenerate_env_files()
    except Exception as e:
        logger.error(f"Env files not brought up to date, sources may start with their previous settings: {e}")

    # =========================================================================
    # STEP 4: Parallel async initialization
    # =========================================================================
    global _init_task

    # Get sources that need early init
    radio_source = get_service("radio_source")
    cd_source = get_service("cd_source")
    podcast_source = get_service("podcast_source")
    music_library_source = get_service("music_library_source")
    qobuz_source = get_service("qobuz_source")
    spotify_source = get_service("spotify_source")
    bluetooth_source = get_service("bluetooth_source")

    async def init_async():
        """Async initialization with error handling."""
        async def first_hostname_check() -> None:
            # check() answers whether the name is taken, not whether it ran: its
            # False is the healthy boot, never an initialization that failed.
            await hostname_conflict_service.check()

        services = [
            # SettingsService + HardwareService come first in this list, but
            # that buys no ordering: gather() below starts every entry at once,
            # so routing_service.initialize() reads settings concurrently with
            # settings_service.initialize(). That is fine, and reordering this
            # list would not have made it otherwise: every reader of
            # settings.json goes through the same loader — the sync bootstrap
            # one included — so STEP 3b above is where an unreadable file is
            # set aside, before any artifact is derived from it.
            ("settings_service", settings_service.initialize()),
            ("hardware_service", hardware_service.initialize()),
            ("client_registry_service", client_registry_service.initialize()),
            ("routing_service", routing_service.initialize()),
            ("volume_service", volume_service.initialize()),
            *([("rotary_controller", rotary_controller.initialize())] if rotary_controller else []),
            ("screen_controller", screen_controller.initialize()),
            ("bt_remote_controller", bt_remote_controller.initialize()),
            ("ir_remote_controller", ir_remote_controller.initialize()),
            ("fan_controller", fan_controller.initialize()),
            ("snapcast_websocket_service", snapcast_websocket_service.initialize()),
            ("camilladsp_service", camilladsp_service.initialize()),
            ("crossover_service", crossover_service.initialize()),
            ("pending_clients_service", pending_clients_service.initialize()),
            # Radio station data needs early init for API access
            ("radio_source", radio_source.initialize()),
            # CD disc watcher needs early init for auto-detection
            ("cd_source", cd_source.initialize()),
            # Podcast persistence (an unreadable file is set aside, never refused)
            ("podcast_source", podcast_source.initialize()),
            # USB storage watcher (pyudev) — mounts a plugged-in key under
            # /media/milo + triggers a Navidrome rescan, independent of playback.
            ("music_library_source", music_library_source.initialize()),
            # The account cache: `availability.qobuz` answers from it from boot,
            # not from the first time Qobuz is selected.
            ("qobuz_source", qobuz_source.initialize()),
            # The kept Spotify profiles and history (an unreadable file is set aside)
            ("spotify_source", spotify_source.initialize()),
            # The exposure a backend killed outright left open (fail-open
            # without bluetoothd)
            ("bluetooth_source", bluetooth_source.initialize()),
            # mDNS hostname conflict detection (fail-open, never raises)
            ("hostname_conflict_service", first_hostname_check()),
            # The in-service date, stamped once the clock is synchronized
            # (a background wait, never awaited here)
            ("unit_identity_service", get_service("unit_identity_service").initialize()),
            # Internet connectivity monitoring (D-Bus subscription, fail-open)
            ("connectivity_service", connectivity_service.initialize()),
            # The components the image leaves to the unit: which are there, and
            # the queue of the missing ones a Dock app wants (never awaits one)
            ("install_service", install_service.initialize()),
            # Network status live updates (Ethernet + WiFi, NM D-Bus, fail-open)
            ("network_service", network_service.initialize()),
            ("push_token_registry", push_token_registry.initialize()),
            ("apns_client", apns_client.initialize()),
            ("push_service", push_service.initialize()),
            # The satellites' key, made at the first start (fail-open: without
            # it every satellite refuses this server's paths to root, nothing else)
            ("satellite_secret", satellite_secret.initialize()),
            # The set-asides kept from earlier boots, and this boot's so far
            # (STEP 3b's among them)
            ("notice_service", notice_service.initialize()),
            # The journal's retention put back in step with the setting, in the
            # background (fail-open without the helper, on a dev host)
            ("journal_retention_service", get_service("journal_retention_service").initialize()),
        ]

        results = await asyncio.gather(
            *[coro for _, coro in services],
            return_exceptions=True
        )

        # Nothing retries a volume service that answered False: its registry
        # subscriber stays off for the life of the process. Routing's False is
        # retried by its next caller, so it degrades like the fail-open rest.
        fatal_when_false = {"volume_service"}
        for (service_name, _), result in zip(services, results):
            if isinstance(result, Exception):
                logger.error("%s initialization failed: %s", service_name, result)
            elif result is False and service_name in fatal_when_false:
                logger.critical(
                    "Critical service %s failed to initialize: initialize() returned False",
                    service_name,
                )
            elif result is False:
                # A fail-open service that came up without its job; the reason
                # is its own log line, this one only keeps the boot log honest.
                logger.warning("%s initialization did not complete", service_name)
            else:
                logger.info("%s initialized successfully", service_name)

        # Check critical services
        critical_services = ["routing_service", "volume_service"]
        for (service_name, _), result in zip(services, results):
            if service_name in critical_services and isinstance(result, Exception):
                logger.critical("Critical service %s failed to initialize", service_name)
                raise result
            if service_name in fatal_when_false and result is False:
                raise RuntimeError(
                    f"{service_name} initialization failed: initialize() returned False"
                )

        # Start periodic hostname conflict re-check after the boot check completed
        hostname_conflict_service.start_periodic()
        # The update check, whose first read waits for the boot to settle
        get_service("update_availability_service").start()

    _init_task = asyncio.create_task(init_async())
